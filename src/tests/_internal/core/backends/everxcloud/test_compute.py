import json
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from dstack._internal.core.backends.base.compute import parse_provider_ref_from_name
from dstack._internal.core.backends.everxcloud.api_client import (
    EverXCloudApiError,
    EverXCloudCapacityError,
)
from dstack._internal.core.backends.everxcloud.compute import EverXCloudCompute
from dstack._internal.core.backends.everxcloud.models import EverXCloudConfig, EverXCloudCreds
from dstack._internal.core.errors import (
    BackendInvalidCredentialsError,
    NoCapacityError,
    ProvisioningError,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import ListedResourceGroup, OwnerType
from dstack._internal.core.models.instances import (
    Disk,
    Gpu,
    InstanceAvailability,
    InstanceOfferWithAvailability,
    InstanceRuntime,
    InstanceType,
    Resources,
)
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import JobProvisioningData, Requirements

# build_authorized_keys() rejects the project key unless it actually parses
PROJECT_SSH_PUBLIC_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAINOmx0T+hBRaJ6jCi21ZYe2NW3EZS8e0Mdwl+yZJt+kD project"
)

USER_SSH_PUBLIC_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIGvh32SOEmycpDxp9h4W/H9p4+BLlFN98GT8Jpwe0Yop user"
)


def _compute() -> EverXCloudCompute:
    compute = EverXCloudCompute(EverXCloudConfig(creds=EverXCloudCreds(api_key="test")))
    compute.api_client = MagicMock()
    return compute


def _offer(spot: bool = False) -> InstanceOfferWithAvailability:
    return InstanceOfferWithAvailability(
        backend=BackendType.EVERXCLOUD,
        instance=InstanceType(
            name="offer-1",
            resources=Resources(
                cpus=7,
                memory_mib=14 * 1024,
                gpus=[Gpu(name="RTXPRO6000", memory_mib=24 * 1024)],
                spot=spot,
                disk=Disk(size_mib=203 * 1024),
            ),
        ),
        region="sg",
        price=0.45,
        availability=InstanceAvailability.AVAILABLE,
        backend_data={"gpu_model": "rtx-pro-6000-96gb-mig-1g-24gb", "price_micro": 450000},
    )


def _run_job(compute: EverXCloudCompute, offer=None, image="dstackai/base:0.1-base-ubuntu22.04"):
    job = MagicMock()
    job.job_spec.job_name = "test-job-0"
    job.job_spec.image_name = image
    job.job_submissions = [MagicMock(provider_ref="abcdef123456")]
    return compute.run_job(
        run=MagicMock(),
        job=job,
        instance_offer=offer or _offer(),
        project_name="main",
        project_ssh_public_key=PROJECT_SSH_PUBLIC_KEY,
        project_ssh_private_key="private-key",
        volumes=[],
        placement_group=None,
        requirements=Requirements(resources=ResourcesSpec()),
        extra_authorized_keys=[],
    )


class TestOffers:
    def test_offers_are_available_and_run_the_runner_directly(self):
        compute = _compute()
        item_offer = _offer()
        with patch(
            "dstack._internal.core.backends.everxcloud.compute.get_catalog_offers",
            return_value=[item_offer],
        ):
            offers = compute.get_all_offers_with_availability(unallocated_resources=False)

        assert len(offers) == 1
        assert offers[0].availability == InstanceAvailability.AVAILABLE
        assert offers[0].instance_runtime == InstanceRuntime.RUNNER


class TestRunJob:
    def test_scratch_image_runs_on_the_ubuntu_cuda_template(self):
        compute = _compute()
        compute.api_client.ensure_ssh_key.return_value = "key-1"
        compute.api_client.create_instance.return_value = {"id": "inst-1"}

        jpd = _run_job(compute, image="scratch")

        kwargs = compute.api_client.create_instance.call_args.kwargs
        assert kwargs["offer_id"] == "offer-1"
        assert kwargs["price_micro"] == 450000
        assert kwargs["ssh_key_id"] == "key-1"
        assert kwargs["template_id"] == "ubuntu-cuda"
        assert kwargs["custom_image"] is None
        assert kwargs["interruptible"] is False
        assert parse_provider_ref_from_name(kwargs["name"]) == "abcdef123456"
        assert len(kwargs["name"]) <= 60
        compute.api_client.ensure_ssh_key.assert_called_once_with(PROJECT_SSH_PUBLIC_KEY)
        assert isinstance(jpd, JobProvisioningData)
        assert jpd.instance_id == "inst-1"
        assert jpd.username == "ubuntu"
        assert jpd.dockerized is False
        assert jpd.hostname is None

    def test_default_dstack_image_is_a_custom_image(self):
        compute = _compute()
        compute.api_client.create_instance.return_value = {"id": "inst-1"}

        _run_job(compute)

        kwargs = compute.api_client.create_instance.call_args.kwargs
        assert kwargs["custom_image"] == "dstackai/base:0.1-base-ubuntu22.04"
        assert kwargs["template_id"] is None

    def test_startup_script_starts_runner_without_root(self):
        compute = _compute()
        compute.api_client.create_instance.return_value = {"id": "inst-1"}

        _run_job(compute, image="scratch")

        script = compute.api_client.create_instance.call_args.kwargs["startup_script"]
        assert "dstack-runner" in script
        assert "--external-sshd" in script
        assert "--ssh-authorized-key" in script
        assert PROJECT_SSH_PUBLIC_KEY in script
        assert "sudo" not in script
        assert "apt-get" not in script

    def test_custom_image_is_passed_through(self):
        compute = _compute()
        compute.api_client.create_instance.return_value = {"id": "inst-1"}

        _run_job(compute, image="ghcr.io/acme/train:1")

        kwargs = compute.api_client.create_instance.call_args.kwargs
        assert kwargs["custom_image"] == "ghcr.io/acme/train:1"
        assert kwargs["template_id"] is None

    def test_spot_offer_is_interruptible(self):
        compute = _compute()
        compute.api_client.create_instance.return_value = {"id": "inst-1"}

        _run_job(compute, offer=_offer(spot=True))

        assert compute.api_client.create_instance.call_args.kwargs["interruptible"] is True

    def test_price_falls_back_to_offer_price(self):
        compute = _compute()
        compute.api_client.create_instance.return_value = {"id": "inst-1"}
        offer = _offer()
        offer.backend_data = None

        _run_job(compute, offer=offer)

        assert compute.api_client.create_instance.call_args.kwargs["price_micro"] == 450000

    def test_gone_offer_is_no_capacity(self):
        compute = _compute()
        compute.api_client.create_instance.side_effect = EverXCloudCapacityError("gone")

        with pytest.raises(NoCapacityError):
            _run_job(compute)

    def test_other_api_errors_propagate(self):
        compute = _compute()
        compute.api_client.create_instance.side_effect = EverXCloudApiError("no funds")

        with pytest.raises(EverXCloudApiError):
            _run_job(compute)


class TestUpdateProvisioningData:
    def _jpd(self) -> JobProvisioningData:
        return JobProvisioningData(
            backend=BackendType.EVERXCLOUD,
            instance_type=_offer().instance,
            instance_id="inst-1",
            hostname=None,
            internal_ip=None,
            region="sg",
            price=0.45,
            username="ubuntu",
            ssh_port=None,
            dockerized=False,
            backend_data=None,
        )

    def test_waits_until_running(self):
        compute = _compute()
        compute.api_client.get_instance.return_value = {"state": "provisioning", "ssh": None}
        jpd = self._jpd()

        compute.update_provisioning_data(jpd, "pub", "priv")

        assert jpd.hostname is None

    def test_sets_relay_address_when_running(self):
        compute = _compute()
        compute.api_client.get_instance.return_value = {
            "state": "running",
            "ssh": {"host": "ssh-eu-central.everxcloud.ai", "port": 21047, "user": "ubuntu"},
        }
        jpd = self._jpd()

        compute.update_provisioning_data(jpd, "pub", "priv")

        assert jpd.hostname == "ssh-eu-central.everxcloud.ai"
        assert jpd.ssh_port == 21047
        assert jpd.username == "ubuntu"

    def _running(self):
        return {
            "state": "running",
            "ssh": {"host": "ssh-eu-central.everxcloud.ai", "port": 21047, "user": "ubuntu"},
        }

    def test_attaches_user_keys_once_running(self):
        compute = _compute()
        compute.api_client.get_instance.return_value = self._running()
        compute.api_client.ensure_ssh_key.return_value = "user-key-id"
        compute.api_client.create_instance.return_value = {"id": "inst-1"}
        job = MagicMock()
        job.job_spec.job_name = "test-job-0"
        job.job_spec.image_name = "scratch"
        job.job_submissions = []
        jpd = compute.run_job(
            run=MagicMock(),
            job=job,
            instance_offer=_offer(),
            project_name="main",
            project_ssh_public_key=PROJECT_SSH_PUBLIC_KEY,
            project_ssh_private_key="private-key",
            volumes=[],
            placement_group=None,
            requirements=Requirements(resources=ResourcesSpec()),
            extra_authorized_keys=[USER_SSH_PUBLIC_KEY],
        )
        compute.api_client.ensure_ssh_key.reset_mock()

        compute.update_provisioning_data(jpd, "pub", "priv")

        compute.api_client.ensure_ssh_key.assert_called_once_with(USER_SSH_PUBLIC_KEY)
        compute.api_client.add_instance_ssh_key.assert_called_once_with("inst-1", "user-key-id")
        assert jpd.hostname == "ssh-eu-central.everxcloud.ai"

    def test_does_not_attach_before_running(self):
        compute = _compute()
        compute.api_client.get_instance.return_value = {"state": "provisioning", "ssh": None}
        jpd = self._jpd()
        jpd.backend_data = json.dumps({"user_keys": [USER_SSH_PUBLIC_KEY]})

        compute.update_provisioning_data(jpd, "pub", "priv")

        compute.api_client.add_instance_ssh_key.assert_not_called()

    @pytest.mark.parametrize(
        "error",
        [
            EverXCloudApiError("ssh_key_unsupported", code="ssh_key_unsupported", status_code=409),
            BackendInvalidCredentialsError("forbidden"),
        ],
    )
    def test_attach_failure_is_not_fatal(self, error):
        compute = _compute()
        compute.api_client.get_instance.return_value = self._running()
        compute.api_client.add_instance_ssh_key.side_effect = error
        jpd = self._jpd()
        jpd.backend_data = json.dumps({"user_keys": [USER_SSH_PUBLIC_KEY]})

        compute.update_provisioning_data(jpd, "pub", "priv")

        assert jpd.hostname == "ssh-eu-central.everxcloud.ai"

    def test_failed_instance_raises(self):
        compute = _compute()
        compute.api_client.get_instance.return_value = {
            "state": "failed",
            "failure_reason": "image pull failed",
        }

        with pytest.raises(ProvisioningError, match="image pull failed"):
            compute.update_provisioning_data(self._jpd(), "pub", "priv")

    def test_missing_instance_raises(self):
        compute = _compute()
        compute.api_client.get_instance.return_value = None

        with pytest.raises(ProvisioningError):
            compute.update_provisioning_data(self._jpd(), "pub", "priv")


class TestTerminate:
    def test_deletes_instance(self):
        compute = _compute()

        compute.terminate_instance("inst-1", "sg")

        compute.api_client.delete_instance.assert_called_once_with("inst-1")


class TestResourceListing:
    def test_lists_instances_with_provider_ref(self):
        compute = _compute()
        compute.api_client.list_instances.return_value = [
            {
                "id": "1",
                "name": "dstack-main-test-job-0-abcdef123456wxyz",
                "state": "running",
                "region": "sg",
                "created_at": "2026-12-12T16:58:12.586691+00:00",
            },
            {"id": "2", "name": "dstack-manual", "state": "running", "region": "sg"},
            {
                "id": "3",
                "name": "dstack-main-test-job-0-abcdef123456wxyz",
                "state": "terminated",
                "region": "sg",
            },
        ]

        listing = compute.list_resource_groups()

        assert listing.resource_groups == [
            ListedResourceGroup(
                backend=BackendType.EVERXCLOUD,
                owner_type=OwnerType.INSTANCE,
                provider_ref="abcdef123456",
                primary_id="1",
                region="sg",
                created_at=datetime(2026, 12, 12, 16, 58, 12, 586691, tzinfo=timezone.utc),
                description="instance 1",
                backend_data=None,
            )
        ]
        compute.api_client.list_instances.assert_called_once_with(name_prefix="dstack-")

    def test_delete_resource_group(self):
        compute = _compute()
        group = ListedResourceGroup(
            backend=BackendType.EVERXCLOUD,
            owner_type=OwnerType.INSTANCE,
            provider_ref="abcdef123456",
            primary_id="1",
            region="sg",
            created_at=None,
            description="instance 1",
            backend_data=None,
        )

        compute.delete_resource_group(group)

        compute.api_client.delete_instance.assert_called_once_with("1")
