from datetime import datetime, timezone
from typing import Optional
from unittest.mock import MagicMock, patch

import pytest

from dstack._internal.core.backends.base.compute import parse_provider_ref_from_name
from dstack._internal.core.backends.vastai.api_client import VastAIRateLimitError
from dstack._internal.core.backends.vastai.compute import VastAICompute
from dstack._internal.core.backends.vastai.models import VastAIConfig, VastAICreds
from dstack._internal.core.errors import ComputeError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import ListedResourceGroup, OwnerType
from dstack._internal.core.models.instances import (
    Disk,
    Gpu,
    InstanceAvailability,
    InstanceOfferWithAvailability,
    InstanceType,
    Resources,
)
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import JobProvisioningData, Requirements
from dstack._internal.server.testing.common import get_job_provisioning_data


def _config(community_cloud=None) -> VastAIConfig:
    return VastAIConfig(creds=VastAICreds(api_key="test"), community_cloud=community_cloud)


def _requirements() -> Requirements:
    return Requirements(resources=ResourcesSpec())


def _offer(
    *, spot: bool, price: float = 0.5, min_bid: float | None = None
) -> InstanceOfferWithAvailability:
    return InstanceOfferWithAvailability(
        backend=BackendType.VASTAI,
        instance=InstanceType(
            name="12345",
            resources=Resources(
                cpus=8,
                memory_mib=32 * 1024,
                gpus=[Gpu(name="RTX4090", memory_mib=24 * 1024)],
                spot=spot,
                disk=Disk(size_mib=100 * 1024),
            ),
        ),
        region="Hong Kong, HK",
        price=price,
        availability=InstanceAvailability.AVAILABLE,
        backend_data={
            **({"min_bid": min_bid} if min_bid is not None else {}),
        },
    )


# build_authorized_keys() rejects the project key unless it actually parses
PROJECT_SSH_PUBLIC_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINOmx0T+hBRaJ6jCi21ZYe2NW3EZS8e0Mdwl+yZJt+kD project"
)


def _run_job(compute: VastAICompute, offer: InstanceOfferWithAvailability):
    run = MagicMock()
    job = MagicMock()
    job.job_spec.image_name = "dstackai/base:latest"
    job.job_spec.registry_auth = None
    with (
        patch(
            "dstack._internal.core.backends.vastai.compute.generate_unique_instance_name_for_job",
            return_value="dstack-test",
        ),
        patch(
            "dstack._internal.core.backends.vastai.compute.get_docker_commands",
            return_value=["echo hi"],
        ),
    ):
        compute.run_job(
            run=run,
            job=job,
            instance_offer=offer,
            project_name="main",
            project_ssh_public_key=PROJECT_SSH_PUBLIC_KEY,
            project_ssh_private_key="private-key",
            volumes=[],
            placement_group=None,
            requirements=_requirements(),
            extra_authorized_keys=[],
        )


def test_vastai_compute_enables_community_cloud_by_default():
    with (
        patch("dstack._internal.core.backends.vastai.compute.VastAIProvider") as vast_provider_cls,
        patch("dstack._internal.core.backends.vastai.compute.gpuhunt.Catalog") as catalog_cls,
        patch("dstack._internal.core.backends.vastai.compute.get_catalog_offers", return_value=[]),
    ):
        catalog_instance = catalog_cls.return_value
        compute = VastAICompute(_config())
        list(compute.get_offers(_requirements(), full_offers=False, unallocated_resources=False))
        vast_provider_cls.assert_called_once()
        assert vast_provider_cls.call_args.kwargs["community_cloud"] is True
        catalog_instance.add_provider.assert_called_once()


def test_vastai_compute_can_disable_community_cloud():
    with (
        patch("dstack._internal.core.backends.vastai.compute.VastAIProvider") as vast_provider_cls,
        patch("dstack._internal.core.backends.vastai.compute.gpuhunt.Catalog") as catalog_cls,
        patch("dstack._internal.core.backends.vastai.compute.get_catalog_offers", return_value=[]),
    ):
        catalog_instance = catalog_cls.return_value
        compute = VastAICompute(_config(community_cloud=False))
        list(compute.get_offers(_requirements(), full_offers=False, unallocated_resources=False))
        vast_provider_cls.assert_called_once()
        assert vast_provider_cls.call_args.kwargs["community_cloud"] is False
        catalog_instance.add_provider.assert_called_once()


def test_vastai_run_job_bids_on_spot_offer():
    compute = VastAICompute(_config())
    compute.api_client = MagicMock()
    compute.api_client.create_instance.return_value = 123

    _run_job(compute, _offer(spot=True, price=0.14, min_bid=0.1244444))

    assert compute.api_client.create_instance.call_args.kwargs["bid"] == 0.1244444


def test_vastai_run_job_does_not_bid_on_ondemand_offer():
    compute = VastAICompute(_config())
    compute.api_client = MagicMock()
    compute.api_client.create_instance.return_value = 123

    _run_job(compute, _offer(spot=False, price=0.24))

    assert compute.api_client.create_instance.call_args.kwargs["bid"] is None


def test_vastai_run_job_encodes_provider_ref_in_label():
    compute = VastAICompute(_config())
    compute.api_client = MagicMock()
    compute.api_client.create_instance.return_value = 123
    run = MagicMock()
    job = MagicMock()
    job.job_spec.job_name = "test-job-0"
    job.job_spec.image_name = "dstackai/base:latest"
    job.job_spec.registry_auth = None
    job.job_submissions = [MagicMock(provider_ref="abcdef123456")]

    with patch(
        "dstack._internal.core.backends.vastai.compute.get_docker_commands",
        return_value=["echo hi"],
    ):
        compute.run_job(
            run=run,
            job=job,
            instance_offer=_offer(spot=False),
            project_name="main",
            project_ssh_public_key=PROJECT_SSH_PUBLIC_KEY,
            project_ssh_private_key="private-key",
            volumes=[],
            placement_group=None,
            requirements=_requirements(),
            extra_authorized_keys=[],
        )

    label = compute.api_client.create_instance.call_args.kwargs["instance_name"]
    assert len(label) <= 60
    assert parse_provider_ref_from_name(label) == "abcdef123456"


def _listed_instance(
    instance_id: int, label: Optional[str], start_date: Optional[float] = 1795000000.0
) -> dict:
    return {"id": instance_id, "label": label, "start_date": start_date}


class TestVastAIComputeListResourceGroups:
    def test_lists_instances_with_provider_ref(self):
        compute = VastAICompute(_config())
        compute.api_client = MagicMock()
        compute.api_client.list_instances.return_value = [
            _listed_instance(123, "dstack-main-test-job-0-abcdef123456wxyz"),
        ]

        listing = compute.list_resource_groups()

        assert listing.failures == []
        assert listing.resource_groups == [
            ListedResourceGroup(
                backend=BackendType.VASTAI,
                owner_type=OwnerType.INSTANCE,
                provider_ref="abcdef123456",
                primary_id="123",
                region=None,
                created_at=datetime(2026, 11, 18, 11, 6, 40, tzinfo=timezone.utc),
                description="instance 123",
                backend_data=None,
            )
        ]

    @pytest.mark.parametrize(
        "label",
        [None, "", "my-instance", "dstack-main-test-job-0-abcdefgh"],
        ids=["no-label", "empty-label", "foreign-label", "label-without-provider-ref"],
    )
    def test_skips_instances_without_provider_ref(self, label: Optional[str]):
        compute = VastAICompute(_config())
        compute.api_client = MagicMock()
        compute.api_client.list_instances.return_value = [_listed_instance(123, label)]

        assert compute.list_resource_groups().resource_groups == []

    def test_missing_start_date(self):
        compute = VastAICompute(_config())
        compute.api_client = MagicMock()
        compute.api_client.list_instances.return_value = [
            _listed_instance(123, "dstack-main-test-job-0-abcdef123456wxyz", start_date=None),
        ]

        [group] = compute.list_resource_groups().resource_groups

        assert group.created_at is None


class TestVastAIComputeDeleteResourceGroup:
    def _group(self, primary_id: Optional[str]) -> ListedResourceGroup:
        return ListedResourceGroup(
            backend=BackendType.VASTAI,
            owner_type=OwnerType.INSTANCE,
            provider_ref="abcdef123456",
            primary_id=primary_id,
            region=None,
            created_at=None,
            description="instance 123",
            backend_data=None,
        )

    def test_destroys_instance(self):
        compute = VastAICompute(_config())
        compute.api_client = MagicMock()

        compute.delete_resource_group(self._group("123"))

        compute.api_client.destroy_instance.assert_called_once_with("123")

    def test_rate_limit_is_a_compute_error(self):
        compute = VastAICompute(_config())
        compute.api_client = MagicMock()
        compute.api_client.destroy_instance.side_effect = VastAIRateLimitError()

        with pytest.raises(ComputeError):
            compute.delete_resource_group(self._group("123"))

    def test_no_instance(self):
        compute = VastAICompute(_config())
        compute.api_client = MagicMock()

        compute.delete_resource_group(self._group(None))

        compute.api_client.destroy_instance.assert_not_called()


class TestVastAIComputeUpdateProvisioningData:
    def _update(self, instance: dict) -> JobProvisioningData:
        compute = VastAICompute(_config())
        compute.api_client = MagicMock()
        compute.api_client.get_instance.return_value = instance
        jpd = get_job_provisioning_data(backend=BackendType.VASTAI, hostname=None)
        compute.update_provisioning_data(
            provisioning_data=jpd,
            project_ssh_public_key=PROJECT_SSH_PUBLIC_KEY,
            project_ssh_private_key="private-key",
        )
        return jpd

    def test_sets_hostname_and_ssh_port(self):
        jpd = self._update(
            {
                "actual_status": "running",
                "public_ipaddr": "203.0.113.10",
                "ports": {"10022/tcp": [{"HostIp": "0.0.0.0", "HostPort": "40022"}]},
            }
        )

        assert jpd.hostname == "203.0.113.10"
        assert jpd.ssh_port == 40022

    def test_waits_for_port_mappings(self):
        jpd = self._update({"actual_status": "running", "public_ipaddr": "203.0.113.10"})

        assert jpd.hostname is None
