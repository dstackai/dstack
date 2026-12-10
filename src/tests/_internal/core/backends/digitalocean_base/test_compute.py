from datetime import datetime, timezone
from typing import Optional
from unittest.mock import Mock, patch

import gpuhunt
import pytest

from dstack._internal.core.backends.digitalocean_base.api_client import MissingTagPermissionError
from dstack._internal.core.backends.digitalocean_base.compute import BaseDigitalOceanCompute
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import ListedResourceGroup, OwnerType
from dstack._internal.core.models.instances import (
    Gpu,
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOffer,
    InstanceOfferWithAvailability,
    InstanceType,
    Resources,
    SSHKey,
)

pytestmark = pytest.mark.windows


def _offer(gpus: list[Gpu]) -> InstanceOffer:
    return InstanceOffer(
        backend=BackendType.AMDDEVCLOUD,
        instance=InstanceType(
            name="test-instance",
            resources=Resources(cpus=8, memory_mib=65536, spot=False, gpus=gpus),
        ),
        region="atl1",
        price=1.99,
    )


@pytest.fixture
def compute() -> BaseDigitalOceanCompute:
    with patch("dstack._internal.core.backends.digitalocean_base.compute.DigitalOceanAPIClient"):
        return BaseDigitalOceanCompute(
            config=Mock(creds=Mock(api_key="key"), regions=None, project_name=None),
            api_url="https://api.devcloud.amd.com",
            type=BackendType.AMDDEVCLOUD,
        )


class TestGetImageForInstance:
    def test_amd_gpu_image_ships_no_docker(self, compute):
        gpu = Gpu(vendor=gpuhunt.AcceleratorVendor.AMD, name="MI300X", memory_mib=196608)

        image = compute._get_image_for_instance(_offer([gpu]))

        assert image.slug == "gpu-amd-base"
        assert image.ships_docker is False

    def test_nvidia_gpu_images_ship_docker(self, compute):
        gpu = Gpu(vendor=gpuhunt.AcceleratorVendor.NVIDIA, name="H100", memory_mib=81920)

        single = compute._get_image_for_instance(_offer([gpu]))
        eight = compute._get_image_for_instance(_offer([gpu] * 8))

        assert single.slug == "gpu-h100x1-base"
        assert eight.slug == "gpu-h100x8-base"
        assert single.ships_docker is True
        assert eight.ships_docker is True

    def test_cpu_image_ships_no_docker(self, compute):
        image = compute._get_image_for_instance(_offer([]))

        assert image.slug == "ubuntu-24-04-x64"
        assert image.ships_docker is False


TAG = "dstack_provider_ref:abcdef123456"


def _instance_config(provider_ref: Optional[str]) -> InstanceConfiguration:
    return InstanceConfiguration(
        project_name="main",
        instance_name="test-instance",
        user="admin",
        ssh_keys=[SSHKey(public="ssh-ed25519 AAAA project")],
        provider_ref=provider_ref,
    )


def _create_instance(compute, provider_ref: Optional[str]):
    compute.api_client.create_droplet.return_value = {"id": 42}
    offer = InstanceOfferWithAvailability(
        **_offer(gpus=[]).model_dump(), availability=InstanceAvailability.AVAILABLE
    )
    return compute.create_instance(offer, _instance_config(provider_ref), placement_group=None)


class TestCreateInstance:
    def test_tags_droplet_with_provider_ref(self, compute):
        _create_instance(compute, "abcdef123456")

        droplet_config = compute.api_client.create_droplet.call_args.args[0]
        assert droplet_config["tags"] == [TAG]

    def test_no_provider_ref(self, compute):
        _create_instance(compute, None)

        droplet_config = compute.api_client.create_droplet.call_args.args[0]
        assert droplet_config["tags"] == []

    def test_creates_untagged_droplet_without_tag_permission(self, compute, caplog):
        compute.api_client.create_droplet.side_effect = [MissingTagPermissionError(""), {"id": 42}]

        provisioning_data = _create_instance(compute, "abcdef123456")

        first, second = [c.args[0] for c in compute.api_client.create_droplet.call_args_list]
        assert first["tags"] == [TAG]
        assert second["tags"] == []
        assert provisioning_data.instance_id == "42"
        assert "not covered by orphan cleanup" in caplog.text

    def test_reraises_missing_tag_permission_for_untagged_droplet(self, compute):
        compute.api_client.create_droplet.side_effect = MissingTagPermissionError("")

        with pytest.raises(MissingTagPermissionError):
            _create_instance(compute, None)

        assert compute.api_client.create_droplet.call_count == 1


def _droplet(droplet_id: int, tags: list[str]) -> dict:
    return {
        "id": droplet_id,
        "tags": tags,
        "region": {"slug": "atl1"},
        "created_at": "2026-12-03T10:00:00Z",
    }


class TestListResourceGroups:
    def test_lists_droplets_with_provider_ref_tag(self, compute):
        compute.api_client.list_droplets.return_value = [_droplet(42, ["web", TAG])]

        listing = compute.list_resource_groups()

        assert listing.failures == []
        assert listing.resource_groups == [
            ListedResourceGroup(
                backend=BackendType.AMDDEVCLOUD,
                owner_type=OwnerType.INSTANCE,
                provider_ref="abcdef123456",
                primary_id="42",
                region="atl1",
                created_at=datetime(2026, 12, 3, 10, 0, tzinfo=timezone.utc),
                description="droplet 42",
                backend_data=None,
            )
        ]

    @pytest.mark.parametrize(
        "tags",
        [[], ["web"], ["dstack_provider_ref:not-a-ref"]],
        ids=["no-tags", "foreign-tags", "unparsable-provider-ref"],
    )
    def test_skips_droplets_without_provider_ref(self, compute, tags: list[str]):
        compute.api_client.list_droplets.return_value = [_droplet(42, tags)]

        assert compute.list_resource_groups().resource_groups == []

    def test_unparsable_created_at(self, compute):
        droplet = _droplet(42, [TAG])
        droplet["created_at"] = "invalid"
        compute.api_client.list_droplets.return_value = [droplet]

        [group] = compute.list_resource_groups().resource_groups

        assert group.created_at is None


class TestDeleteResourceGroup:
    def _group(self, primary_id: Optional[str]) -> ListedResourceGroup:
        return ListedResourceGroup(
            backend=BackendType.AMDDEVCLOUD,
            owner_type=OwnerType.INSTANCE,
            provider_ref="abcdef123456",
            primary_id=primary_id,
            region="atl1",
            created_at=None,
            description="droplet 42",
            backend_data=None,
        )

    def test_deletes_droplet_and_keeps_tag(self, compute):
        compute.delete_resource_group(self._group("42"))

        compute.api_client.delete_droplet.assert_called_once_with("42")
        assert not compute.api_client.delete_tag.called

    def test_no_droplet(self, compute):
        compute.delete_resource_group(self._group(None))

        compute.api_client.delete_droplet.assert_not_called()
