import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Callable, Optional
from unittest.mock import Mock

import pytest
from cachetools import TTLCache
from grpc import StatusCode
from nebius.aio.service_error import RequestError, RequestStatusExtended
from nebius.api.nebius.billing.v1 import PricingPolicy, PricingPolicyStatus
from nebius.api.nebius.capacity.v1 import (
    ComputeInstanceDetails,
    ResourceAdvice,
    ResourceAdviceSpec,
    ResourceAdviceStatus,
)
from nebius.api.nebius.common.v1 import ResourceMetadata
from nebius.api.nebius.compute.v1 import (
    Disk,
    DiskStatus,
    Instance,
    InstanceSpec,
    InstanceStatus,
    IPAddressStatus,
    NetworkInterfaceStatus,
    PublicIPAddressStatus,
    ResourcesSpec,
)

from dstack._internal.core.backends.base.compute import ComputeTTLCache
from dstack._internal.core.backends.nebius import compute as compute_module
from dstack._internal.core.backends.nebius.compute import NebiusCompute
from dstack._internal.core.backends.nebius.models import (
    NebiusConfig,
    NebiusOfferBackendData,
    NebiusServiceAccountCreds,
)
from dstack._internal.core.errors import NoCapacityError, NotYetTerminated, ProvisioningError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import ListedResourceGroup, OwnerType
from dstack._internal.core.models.instances import (
    Gpu,
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOffer,
    InstanceType,
    Resources,
    SSHKey,
)
from dstack._internal.core.models.placement import (
    PlacementGroup,
    PlacementGroupConfiguration,
    PlacementGroupProvisioningData,
    PlacementStrategy,
)
from dstack._internal.core.models.runs import JobProvisioningData

CapacityAvailability = ResourceAdviceStatus.Availability
CAPACITY_LEVELS = CapacityAvailability.AvailabilityLevel
CAPACITY_DATA_STATES = CapacityAvailability.DataState


def make_compute(resource_advice_cache: Optional[ComputeTTLCache] = None) -> NebiusCompute:
    return NebiusCompute(
        NebiusConfig(
            creds=NebiusServiceAccountCreds(
                service_account_id="service-account-id",
                public_key_id="public-key-id",
                private_key_content="private-key",
            ),
        ),
        resource_advice_cache=resource_advice_cache,
    )


def make_offer(
    price: float, spot: bool, is_preemptible_flat_rate: bool, gpu_count: int = 8
) -> InstanceOffer:
    return InstanceOffer(
        backend=BackendType.NEBIUS,
        instance=InstanceType(
            name=f"gpu-h100-sxm {gpu_count}gpu-128vcpu-1600gb",
            resources=Resources(
                cpus=128,
                memory_mib=1600 * 1024,
                gpus=[Gpu(name="H100", memory_mib=80 * 1024)] * gpu_count,
                spot=spot,
            ),
        ),
        region="eu-north1",
        price=price,
        backend_data={
            "fabrics": ["fabric-2"],
            "is_preemptible_flat_rate": is_preemptible_flat_rate,
        },
    )


def make_capacity_status(
    available: int = 0,
    level: CapacityAvailability.AvailabilityLevel = CAPACITY_LEVELS.AVAILABILITY_LEVEL_LOW,
    data_state: CapacityAvailability.DataState = CAPACITY_DATA_STATES.DATA_STATE_FRESH,
) -> CapacityAvailability:
    return CapacityAvailability(
        available=available, availability_level=level, data_state=data_state
    )


def make_resource_advice(
    on_demand: Optional[CapacityAvailability] = None,
    preemptible: Optional[CapacityAvailability] = None,
    fabric: str = "fabric-2",
    region: str = "eu-north1",
    platform: str = "gpu-h100-sxm",
    gpu_count: int = 8,
    reserved: Optional[CapacityAvailability] = None,
) -> ResourceAdvice:
    return ResourceAdvice(
        spec=ResourceAdviceSpec(
            region=region,
            fabric=fabric,
            compute_instance=ComputeInstanceDetails(
                platform=platform,
                preset=ComputeInstanceDetails.Preset(name=f"{gpu_count}gpu-128vcpu-1600gb"),
            ),
        ),
        status=ResourceAdviceStatus(
            on_demand=on_demand,
            preemptible=preemptible,
            reserved=reserved
            if reserved is not None
            else make_capacity_status(level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_LIMIT_REACHED),
        ),
    )


class TestOfferCache:
    @pytest.mark.parametrize("identity", ["tenant_id", "service_account_id", "public_key_id"])
    def test_shared_advice_cache_is_scoped_to_tenant_and_credentials(self, mocker, identity):
        mocker.patch.object(NebiusCompute, "_sdk", Mock())
        mocker.patch.object(NebiusCompute, "_tenant_id", "tenant-id")
        list_advice = mocker.patch.object(
            compute_module.resources,
            "list_resource_advice",
            return_value=[make_resource_advice(on_demand=make_capacity_status(1))],
        )
        cache = ComputeTTLCache(
            cache=TTLCache(maxsize=10, ttl=compute_module.RESOURCE_ADVICE_CACHE_TTL)
        )
        first = make_compute(resource_advice_cache=cache)
        second = make_compute(resource_advice_cache=cache)

        advice = first._get_resource_advice()
        assert second._get_resource_advice() is advice
        list_advice.assert_called_once()

        if identity == "tenant_id":
            mocker.patch.object(second, "_tenant_id", "other-tenant-id")
        else:
            setattr(second.config.creds, identity, "other-id")
        list_advice.return_value = []

        assert second._get_resource_advice() == []
        assert first._get_resource_advice() is advice
        assert list_advice.call_count == 2

    def test_reuses_tenant_and_capacity_across_offer_refreshes(self, mocker):
        mocker.patch.object(NebiusCompute, "_sdk", Mock())
        get_tenant_id = mocker.patch.object(
            compute_module.resources, "get_tenant_id", return_value="tenant-id"
        )
        get_projects = mocker.patch.object(
            compute_module.resources,
            "get_region_to_project_id_map",
            return_value={"eu-north1": "project-id"},
        )
        list_advice = mocker.patch.object(
            compute_module.resources,
            "list_resource_advice",
            return_value=[make_resource_advice(on_demand=make_capacity_status(1))],
        )
        get_catalog_offers = mocker.patch.object(
            compute_module,
            "get_catalog_offers",
            return_value=[make_offer(1, spot=False, is_preemptible_flat_rate=False)],
        )
        compute = make_compute()
        timer = Mock(return_value=0)
        compute._offers_cache = TTLCache(maxsize=1, ttl=compute._offers_cache.ttl, timer=timer)
        compute._resource_advice_cache.cache = TTLCache(
            maxsize=1, ttl=compute._resource_advice_cache.cache.ttl, timer=timer
        )

        first = compute._get_all_offers_with_availability_cached(False)
        assert first[0].availability == InstanceAvailability.AVAILABLE
        list_advice.return_value = [make_resource_advice(on_demand=make_capacity_status(0))]

        timer.return_value = 179
        assert compute._get_all_offers_with_availability_cached(False) is first
        get_catalog_offers.assert_called_once()

        for now in (180, 360, 540):
            timer.return_value = now
            offers = compute._get_all_offers_with_availability_cached(False)
            assert offers[0].availability == InstanceAvailability.AVAILABLE
            list_advice.assert_called_once()
        assert get_catalog_offers.call_count == 4

        timer.return_value = 720
        offers = compute._get_all_offers_with_availability_cached(False)
        assert offers[0].availability == InstanceAvailability.NOT_AVAILABLE

        get_tenant_id.assert_called_once()
        assert get_projects.call_args.kwargs["tenant_id"] == "tenant-id"
        assert list_advice.call_count == 2
        assert all(call.args[1] == "tenant-id" for call in list_advice.call_args_list)


class TestGetAllOffersWithAvailability:
    @pytest.fixture(autouse=True)
    def _mock_region_to_project_id(self, mocker):
        mocker.patch.object(NebiusCompute, "_region_to_project_id", {"eu-north1": "project-id"})
        mocker.patch.object(NebiusCompute, "_tenant_id", "tenant-id")

    @pytest.fixture(autouse=True)
    def mock_capacity_advice(self, mocker):
        mocker.patch.object(NebiusCompute, "_sdk", Mock())
        return mocker.patch.object(
            compute_module.resources, "list_resource_advice", return_value=[]
        )

    def test_capacity_advisor_can_be_disabled(self, mocker, mock_capacity_advice):
        mocker.patch.object(
            compute_module,
            "get_catalog_offers",
            return_value=[make_offer(1, spot=False, is_preemptible_flat_rate=False)],
        )
        compute = make_compute()
        compute.config = NebiusConfig(
            creds=compute.config.creds, fabrics=["fabric-2"], capacity_advisor=False
        )

        offers = compute.get_all_offers_with_availability(unallocated_resources=False)

        assert offers[0].availability == InstanceAvailability.UNKNOWN
        mock_capacity_advice.assert_not_called()
        assert compute._get_eligible_fabrics(
            NebiusOfferBackendData(
                fabrics={"fabric-2", "fabric-3"},
                fabric_availability={"fabric-2": InstanceAvailability.NOT_AVAILABLE},
            )
        ) == {"fabric-2"}

    @pytest.mark.parametrize(
        ("price", "gpu_count", "expected_price"),
        [
            (1.23, 1, 1.23),
            (1.2, 1, 1.2),
            (1.2341, 1, 1.235),
            (1.2349, 1, 1.235),
            (1.2350001, 1, 1.236),
            (0.0001, 1, 0.001),
            (2.007, 1, 2.007),
            (9.84, 8, 9.84),
            (1.23, 8, 1.232),
            (1.2341, 0, 1.235),
        ],
    )
    def test_rounds_spot_price_up_to_3_decimal_places_per_gpu(
        self, mocker, price, gpu_count, expected_price
    ):
        mocker.patch.object(
            compute_module,
            "get_catalog_offers",
            return_value=[
                make_offer(price, spot=True, is_preemptible_flat_rate=False, gpu_count=gpu_count)
            ],
        )

        offers = make_compute().get_all_offers_with_availability(unallocated_resources=False)

        assert len(offers) == 1
        assert offers[0].price == expected_price
        assert offers[0].availability == InstanceAvailability.UNKNOWN

    def test_keeps_on_demand_price_as_is(self, mocker):
        mocker.patch.object(
            compute_module,
            "get_catalog_offers",
            return_value=[make_offer(1.2341, spot=False, is_preemptible_flat_rate=False)],
        )

        offers = make_compute().get_all_offers_with_availability(unallocated_resources=False)

        assert offers[0].price == 1.2341

    def test_keeps_flat_rate_spot_price_as_is(self, mocker):
        mocker.patch.object(
            compute_module,
            "get_catalog_offers",
            return_value=[make_offer(1.2341, spot=True, is_preemptible_flat_rate=True)],
        )

        offers = make_compute().get_all_offers_with_availability(unallocated_resources=False)

        assert offers[0].price == 1.2341

    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            (make_capacity_status(1), InstanceAvailability.AVAILABLE),
            (
                make_capacity_status(4, level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_HIGH),
                InstanceAvailability.AVAILABLE,
            ),
            (
                make_capacity_status(2, level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_MEDIUM),
                InstanceAvailability.AVAILABLE,
            ),
            (make_capacity_status(0), InstanceAvailability.NOT_AVAILABLE),
            (
                make_capacity_status(level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_LIMIT_REACHED),
                InstanceAvailability.NO_QUOTA,
            ),
            (CapacityAvailability(), InstanceAvailability.UNKNOWN),
            (
                make_capacity_status(1, level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_UNKNOWN),
                InstanceAvailability.UNKNOWN,
            ),
            (
                make_capacity_status(level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_UNSPECIFIED),
                InstanceAvailability.UNKNOWN,
            ),
            (
                make_capacity_status(1, data_state=CAPACITY_DATA_STATES.DATA_STATE_STALE),
                InstanceAvailability.UNKNOWN,
            ),
            (
                make_capacity_status(
                    level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_LIMIT_REACHED,
                    data_state=CAPACITY_DATA_STATES.DATA_STATE_UNKNOWN,
                ),
                InstanceAvailability.UNKNOWN,
            ),
        ],
    )
    def test_capacity_status(self, mocker, mock_capacity_advice, status, expected):
        mocker.patch.object(
            compute_module,
            "get_catalog_offers",
            return_value=[make_offer(1, spot=False, is_preemptible_flat_rate=False)],
        )
        mock_capacity_advice.return_value = [make_resource_advice(on_demand=status)]

        offers = make_compute().get_all_offers_with_availability(unallocated_resources=False)

        assert offers[0].availability == expected
        assert offers[0].backend_data["fabrics"] == ["fabric-2"]

    def test_distinguishes_on_demand_and_preemptible(self, mocker, mock_capacity_advice):
        mocker.patch.object(
            compute_module,
            "get_catalog_offers",
            return_value=[
                make_offer(1, spot=False, is_preemptible_flat_rate=False),
                make_offer(0.5, spot=True, is_preemptible_flat_rate=False),
            ],
        )
        mock_capacity_advice.return_value = [
            make_resource_advice(
                on_demand=make_capacity_status(
                    level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_LIMIT_REACHED
                ),
                preemptible=make_capacity_status(1),
            )
        ]

        offers = make_compute().get_all_offers_with_availability(unallocated_resources=False)

        assert [o.availability for o in offers] == [
            InstanceAvailability.NO_QUOTA,
            InstanceAvailability.AVAILABLE,
        ]
        mock_capacity_advice.assert_called_once()

    @pytest.mark.parametrize(
        ("shared", "reserved", "expected"),
        [
            (
                make_capacity_status(level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_LIMIT_REACHED),
                make_capacity_status(1),
                InstanceAvailability.UNKNOWN,
            ),
            (make_capacity_status(0), make_capacity_status(1), InstanceAvailability.UNKNOWN),
            (make_capacity_status(1), make_capacity_status(1), InstanceAvailability.AVAILABLE),
            (make_capacity_status(0), CapacityAvailability(), InstanceAvailability.UNKNOWN),
            (
                make_capacity_status(0),
                make_capacity_status(1, data_state=CAPACITY_DATA_STATES.DATA_STATE_STALE),
                InstanceAvailability.UNKNOWN,
            ),
        ],
    )
    def test_reservations_keep_only_on_demand_eligible(
        self, mocker, mock_capacity_advice, shared, reserved, expected
    ):
        mocker.patch.object(
            compute_module,
            "get_catalog_offers",
            return_value=[
                make_offer(1, spot=False, is_preemptible_flat_rate=False),
                make_offer(0.5, spot=True, is_preemptible_flat_rate=False),
            ],
        )
        mock_capacity_advice.return_value = [
            make_resource_advice(
                on_demand=shared, preemptible=make_capacity_status(0), reserved=reserved
            )
        ]

        offers = make_compute().get_all_offers_with_availability(unallocated_resources=False)

        assert [offer.availability for offer in offers] == [
            expected,
            InstanceAvailability.NOT_AVAILABLE,
        ]
        assert offers[0].backend_data["fabric_availability"] == {"fabric-2": expected.value}
        assert offers[1].backend_data["fabric_availability"] == {"fabric-2": "not_available"}
        mock_capacity_advice.assert_called_once()

    def test_matches_exact_region_platform_and_preset(self, mocker, mock_capacity_advice):
        one_gpu = make_offer(1, spot=False, is_preemptible_flat_rate=False, gpu_count=1)
        one_gpu.instance.name = "gpu-h200-sxm 1gpu-128vcpu-1600gb"
        one_gpu.backend_data["fabrics"] = []
        eight_gpus = make_offer(8, spot=False, is_preemptible_flat_rate=False)
        eight_gpus.instance.name = "gpu-h200-sxm 8gpu-128vcpu-1600gb"
        mocker.patch.object(
            compute_module, "get_catalog_offers", return_value=[one_gpu, eight_gpus]
        )
        mock_capacity_advice.return_value = [
            ResourceAdvice(),
            make_resource_advice(
                on_demand=make_capacity_status(13), platform="gpu-h200-sxm", gpu_count=1
            ),
            make_resource_advice(on_demand=make_capacity_status(0), platform="gpu-h200-sxm"),
            # Available H100s or H200s in another region do not make H200:8 available here.
            make_resource_advice(on_demand=make_capacity_status(4)),
            make_resource_advice(
                on_demand=make_capacity_status(2), platform="gpu-h200-sxm", region="eu-west1"
            ),
        ]

        offers = make_compute().get_all_offers_with_availability(unallocated_resources=False)

        assert [o.availability for o in offers] == [
            InstanceAvailability.AVAILABLE,
            InstanceAvailability.NOT_AVAILABLE,
        ]

    @pytest.mark.parametrize(
        ("fabrics", "expected"),
        [
            (["fabric-2"], InstanceAvailability.NOT_AVAILABLE),
            (["fabric-2", "fabric-3"], InstanceAvailability.AVAILABLE),
        ],
    )
    def test_matches_compatible_fabrics(self, mocker, mock_capacity_advice, fabrics, expected):
        original = make_offer(1, spot=False, is_preemptible_flat_rate=False)
        original.backend_data["fabrics"] = fabrics
        mocker.patch.object(compute_module, "get_catalog_offers", return_value=[original])
        mock_capacity_advice.return_value = [
            make_resource_advice(on_demand=make_capacity_status(0), fabric="fabric-2"),
            make_resource_advice(on_demand=make_capacity_status(4), fabric="fabric-3"),
        ]
        compute = make_compute()
        compute.config.fabrics = ["fabric-2"]

        offers = compute.get_all_offers_with_availability(unallocated_resources=False)

        assert offers[0].availability == expected
        assert offers[0].backend_data["fabrics"] == original.backend_data["fabrics"]
        assert original.backend_data["fabrics"] == fabrics
        assert "fabric_availability" not in original.backend_data

    @pytest.mark.parametrize(
        ("allowed_fabrics", "status", "reserved", "expected_fabric", "existing_suitable"),
        [
            (None, make_capacity_status(0), None, "fabric-3", False),
            (["fabric-2"], make_capacity_status(0), None, None, False),
            (
                ["fabric-2"],
                make_capacity_status(level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_LIMIT_REACHED),
                None,
                None,
                False,
            ),
            (["fabric-2"], None, None, "fabric-2", True),
            (["fabric-3"], make_capacity_status(1), None, "fabric-3", False),
            (["fabric-2"], make_capacity_status(0), make_capacity_status(1), "fabric-2", True),
            (["fabric-3"], make_capacity_status(0), make_capacity_status(1), "fabric-3", False),
        ],
    )
    def test_capacity_advice_respects_cluster_fabric(
        self,
        mocker,
        mock_capacity_advice,
        allowed_fabrics,
        status,
        reserved,
        expected_fabric,
        existing_suitable,
    ):
        original = make_offer(1, spot=False, is_preemptible_flat_rate=False)
        original.backend_data["fabrics"] = ["fabric-2", "fabric-3"]
        mocker.patch.object(compute_module, "get_catalog_offers", return_value=[original])
        mock_capacity_advice.return_value = [
            make_resource_advice(on_demand=make_capacity_status(4), fabric="fabric-3"),
        ]
        if status is not None:
            mock_capacity_advice.return_value.append(
                make_resource_advice(on_demand=status, reserved=reserved, fabric="fabric-2")
            )
        create_cluster = mocker.patch.object(
            compute_module.resources,
            "create_cluster",
            return_value=SimpleNamespace(resource_id="cluster-id"),
        )
        compute = make_compute()
        compute.config.fabrics = allowed_fabrics
        offer = compute.get_all_offers_with_availability(unallocated_resources=False)[0]
        group = PlacementGroup(
            name="cluster",
            project_name="main",
            configuration=PlacementGroupConfiguration(
                backend=BackendType.NEBIUS,
                region="eu-north1",
                placement_strategy=PlacementStrategy.CLUSTER,
            ),
            provisioning_data=PlacementGroupProvisioningData(
                backend=BackendType.NEBIUS,
                backend_data=json.dumps({"cluster": {"id": "cluster-id", "fabric": "fabric-2"}}),
            ),
        )

        assert offer.backend_data["fabrics"] == ["fabric-2", "fabric-3"]
        assert "fabric_availability" not in original.backend_data
        assert compute.is_suitable_placement_group(group, offer) is existing_suitable
        if expected_fabric is None:
            with pytest.raises(NoCapacityError):
                compute.create_placement_group(group, offer)
            create_cluster.assert_not_called()
        else:
            group.provisioning_data = compute.create_placement_group(group, offer)
            assert create_cluster.call_args.kwargs["fabric"] == expected_fabric
            assert compute.is_suitable_placement_group(group, offer)

    @pytest.mark.parametrize(
        ("second_status", "expected"),
        [
            (None, InstanceAvailability.UNKNOWN),
            (
                make_capacity_status(0),
                InstanceAvailability.NOT_AVAILABLE,
            ),
            (
                make_capacity_status(level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_LIMIT_REACHED),
                InstanceAvailability.NO_QUOTA,
            ),
        ],
    )
    def test_aggregates_fabric_statuses(
        self, mocker, mock_capacity_advice, second_status, expected
    ):
        original = make_offer(1, spot=False, is_preemptible_flat_rate=False)
        original.backend_data["fabrics"] = ["fabric-2", "fabric-3"]
        mocker.patch.object(compute_module, "get_catalog_offers", return_value=[original])
        mock_capacity_advice.return_value = [
            make_resource_advice(
                on_demand=make_capacity_status(
                    level=CAPACITY_LEVELS.AVAILABILITY_LEVEL_LIMIT_REACHED
                ),
                fabric="fabric-2",
            )
        ]
        if second_status is not None:
            mock_capacity_advice.return_value.append(
                make_resource_advice(on_demand=second_status, fabric="fabric-3")
            )

        offers = make_compute().get_all_offers_with_availability(unallocated_resources=False)

        assert offers[0].availability == expected
        assert offers[0].backend_data["fabrics"] == original.backend_data["fabrics"]
        assert "fabric_availability" not in original.backend_data

    def test_preserves_offers_when_advice_fails(self, mocker, mock_capacity_advice):
        mocker.patch.object(
            compute_module,
            "get_catalog_offers",
            return_value=[make_offer(1, spot=False, is_preemptible_flat_rate=False)],
        )
        mock_capacity_advice.side_effect = make_request_error(StatusCode.PERMISSION_DENIED)

        offers = make_compute().get_all_offers_with_availability(unallocated_resources=False)

        assert len(offers) == 1
        assert offers[0].availability == InstanceAvailability.UNKNOWN

    def test_skips_advice_for_cpu_offers(self, mocker, mock_capacity_advice):
        mocker.patch.object(
            compute_module,
            "get_catalog_offers",
            return_value=[make_offer(1, spot=False, is_preemptible_flat_rate=False, gpu_count=0)],
        )

        offers = make_compute().get_all_offers_with_availability(unallocated_resources=False)

        assert offers[0].availability == InstanceAvailability.UNKNOWN
        mock_capacity_advice.assert_not_called()

    def test_nonclustered_preset_can_use_any_fabric(self, mocker, mock_capacity_advice):
        original = make_offer(1, spot=False, is_preemptible_flat_rate=False, gpu_count=1)
        original.backend_data["fabrics"] = []
        mocker.patch.object(compute_module, "get_catalog_offers", return_value=[original])
        mock_capacity_advice.return_value = [
            make_resource_advice(
                on_demand=make_capacity_status(0), fabric="fabric-2", gpu_count=1
            ),
            make_resource_advice(
                on_demand=make_capacity_status(1), fabric="fabric-3", gpu_count=1
            ),
        ]
        compute = make_compute()
        # The fabric setting restricts InfiniBand clusters, not nonclustered VMs.
        compute.config.fabrics = ["fabric-2"]

        offers = compute.get_all_offers_with_availability(unallocated_resources=False)

        assert offers[0].availability == InstanceAvailability.AVAILABLE
        assert offers[0].backend_data["fabrics"] == []


PROVIDER_REF = "abcdef123456"
CREATED_AT = datetime(2026, 10, 1, tzinfo=timezone.utc)


def make_name(provider_ref: str = PROVIDER_REF, suffix: str = "a1b2") -> str:
    return f"dstack-main-fleet-0-{provider_ref}{suffix}"


def make_labels(name: str, provider_ref: str = PROVIDER_REF) -> dict[str, str]:
    return {
        "owner": "dstack",
        "dstack_provider_ref": provider_ref,
        "dstack_provider_name": name,
    }


def make_metadata(
    resource_id: str, name: str, labels: Optional[dict[str, str]], created_at: datetime
) -> ResourceMetadata:
    return ResourceMetadata(id=resource_id, name=name, labels=labels or {}, created_at=created_at)


def make_disk(
    disk_id: str = "disk-1",
    name: Optional[str] = None,
    labels: Optional[dict[str, str]] = None,
    state: DiskStatus.State = DiskStatus.State.READY,
    created_at: datetime = CREATED_AT,
) -> Disk:
    name = name or make_name()
    return Disk(
        metadata=make_metadata(disk_id, name, labels, created_at),
        status=DiskStatus(state=state),
    )


def make_pricing_policy(
    pricing_policy_id: str = "pricingpolicy-1",
    name: Optional[str] = None,
    state: PricingPolicyStatus.State = PricingPolicyStatus.State.STATE_ACTIVE,
    created_at: datetime = CREATED_AT,
) -> PricingPolicy:
    # Nebius drops labels of pricing policies
    return PricingPolicy(
        metadata=make_metadata(pricing_policy_id, name or make_name(), None, created_at),
        status=PricingPolicyStatus(state=state),
    )


def make_instance(
    instance_id: str = "instance-1",
    name: Optional[str] = None,
    labels: Optional[dict[str, str]] = None,
    state: InstanceStatus.InstanceState = InstanceStatus.InstanceState.RUNNING,
    created_at: datetime = CREATED_AT,
) -> Instance:
    name = name or make_name()
    return Instance(
        metadata=make_metadata(instance_id, name, labels, created_at),
        spec=InstanceSpec(resources=ResourcesSpec(platform="cpu-d3", preset="2vcpu-8gb")),
        status=InstanceStatus(state=state),
    )


def make_request_error(code: StatusCode) -> RequestError:
    return RequestError(
        RequestStatusExtended(
            code=code,
            message="error",
            details=[],
            service_errors=[],
            request_id="",
            trace_id="",
        )
    )


def make_resource_group(
    instance_id: Optional[str] = None,
    disk_id: Optional[str] = None,
    pricing_policy_id: Optional[str] = None,
    instance_is_owner: bool = True,
) -> ListedResourceGroup:
    return ListedResourceGroup(
        backend=BackendType.NEBIUS,
        owner_type=OwnerType.INSTANCE,
        provider_ref=PROVIDER_REF,
        primary_id=instance_id if instance_is_owner else None,
        region="eu-north1",
        created_at=CREATED_AT,
        description="",
        backend_data=json.dumps(
            {
                "instance_id": instance_id,
                "disk_id": disk_id,
                "pricing_policy_id": pricing_policy_id,
            }
        ),
    )


def make_provisioning_data() -> JobProvisioningData:
    return JobProvisioningData(
        backend=BackendType.NEBIUS,
        instance_type=make_offer(1, spot=False, is_preemptible_flat_rate=False).instance,
        instance_id="instance-1",
        hostname=None,
        region="eu-north1",
        price=1,
        username="ubuntu",
        ssh_port=22,
        dockerized=True,
    )


class TestCreateInstance:
    @pytest.fixture(autouse=True)
    def _mock_compute_deps(self, mocker):
        mocker.patch.object(NebiusCompute, "_sdk", Mock())
        mocker.patch.object(NebiusCompute, "_region_to_project_id", {"eu-north1": "project-id"})
        mocker.patch.object(NebiusCompute, "_get_subnet_id", return_value="subnet-1")

    @pytest.fixture
    def clock(self, mocker):
        now = 0.0

        def monotonic() -> float:
            return now

        def sleep(seconds: float) -> None:
            nonlocal now
            now += seconds

        mocker.patch.object(time, "monotonic", side_effect=monotonic)
        mocker.patch.object(time, "sleep", side_effect=sleep)
        return lambda: now

    @staticmethod
    def _make_op(
        resource_id: str,
        *,
        clock: Callable[[], float],
        ready_at: float = 0.0,
        succeeds: bool = True,
    ) -> Mock:
        op = Mock()
        op.id = f"op-{resource_id}"
        op.resource_id = resource_id
        op.done.side_effect = lambda: clock() >= ready_at
        op.successful.side_effect = lambda: clock() >= ready_at and succeeds
        op.status.side_effect = lambda: "done" if clock() >= ready_at else "running"
        return op

    @staticmethod
    def _make_spot_offer():
        return make_offer(
            price=1.5, spot=True, is_preemptible_flat_rate=False, gpu_count=1
        ).with_availability(availability=InstanceAvailability.AVAILABLE)

    @staticmethod
    def _make_instance_config() -> InstanceConfiguration:
        return InstanceConfiguration(
            project_name="main",
            instance_name="fleet-0",
            user="admin",
            ssh_keys=[SSHKey(public="ssh-rsa AAAA")],
            provider_ref=PROVIDER_REF,
        )

    def test_waits_for_slow_spot_pricing_policy_and_creates_instance(self, mocker, clock):
        disk_op = self._make_op("disk-1", clock=clock, ready_at=0.0)
        policy_ready_at = 64.5
        policy_op = self._make_op("pricingpolicy-1", clock=clock, ready_at=policy_ready_at)
        instance_op = self._make_op("instance-1", clock=clock, ready_at=0.0)

        mocker.patch.object(compute_module.resources, "create_disk", return_value=disk_op)
        mocker.patch.object(
            compute_module.resources, "create_pricing_policy", return_value=policy_op
        )
        create_instance = mocker.patch.object(
            compute_module.resources, "create_instance", return_value=instance_op
        )
        mocker.patch.object(
            compute_module.resources,
            "get_instance",
            return_value=make_instance(state=InstanceStatus.InstanceState.STARTING),
        )
        delete_pricing_policy = mocker.patch.object(
            compute_module.resources,
            "delete_pricing_policy",
            side_effect=lambda sdk, policy_id: (
                (_ for _ in ()).throw(make_request_error(StatusCode.FAILED_PRECONDITION))
                if clock() < policy_ready_at
                else None
            ),
        )
        delete_disk = mocker.patch.object(compute_module.resources, "delete_disk")

        provisioning_data = make_compute().create_instance(
            self._make_spot_offer(), self._make_instance_config(), placement_group=None
        )

        assert provisioning_data.instance_id == "instance-1"
        assert json.loads(provisioning_data.backend_data or "") == {
            "boot_disk_id": "disk-1",
            "pricing_policy_id": "pricingpolicy-1",
        }
        create_instance.assert_called_once()
        assert create_instance.call_args.kwargs["pricing_policy_id"] == "pricingpolicy-1"
        delete_pricing_policy.assert_not_called()
        delete_disk.assert_not_called()

    def test_rollback_waits_for_creating_pricing_policy_and_deletes_it(self, mocker, clock):
        disk_op = self._make_op("disk-1", clock=clock, ready_at=0.0)
        policy_ready_at = compute_module.WAIT_FOR_PRICING_POLICY_TIMEOUT + 15.0
        policy_op = self._make_op("pricingpolicy-1", clock=clock, ready_at=policy_ready_at)

        mocker.patch.object(compute_module.resources, "create_disk", return_value=disk_op)
        mocker.patch.object(
            compute_module.resources, "create_pricing_policy", return_value=policy_op
        )
        create_instance = mocker.patch.object(compute_module.resources, "create_instance")
        deleted_policies: list[str] = []

        def delete_pricing_policy(sdk, policy_id: str) -> None:
            if clock() < policy_ready_at:
                raise make_request_error(StatusCode.FAILED_PRECONDITION)
            deleted_policies.append(policy_id)

        delete_policy_mock = mocker.patch.object(
            compute_module.resources,
            "delete_pricing_policy",
            side_effect=delete_pricing_policy,
        )
        delete_disk = mocker.patch.object(compute_module.resources, "delete_disk")

        with pytest.raises(TimeoutError):
            make_compute().create_instance(
                self._make_spot_offer(), self._make_instance_config(), placement_group=None
            )

        create_instance.assert_not_called()
        delete_disk.assert_called_once_with(NebiusCompute._sdk, "disk-1")
        delete_policy_mock.assert_called_once_with(NebiusCompute._sdk, "pricingpolicy-1")
        assert deleted_policies == ["pricingpolicy-1"]

    def test_rollback_retries_pricing_policy_deletion_on_failed_precondition(self, mocker, clock):
        disk_op = self._make_op("disk-1", clock=clock, ready_at=0.0)
        policy_op = self._make_op("pricingpolicy-1", clock=clock, ready_at=0.0)

        mocker.patch.object(compute_module.resources, "create_disk", return_value=disk_op)
        mocker.patch.object(
            compute_module.resources, "create_pricing_policy", return_value=policy_op
        )
        mocker.patch.object(
            compute_module.resources, "create_instance", side_effect=NoCapacityError("no capacity")
        )
        delete_policy = mocker.patch.object(
            compute_module.resources,
            "delete_pricing_policy",
            side_effect=[
                make_request_error(StatusCode.FAILED_PRECONDITION),
                make_request_error(StatusCode.FAILED_PRECONDITION),
                None,
            ],
        )
        delete_disk = mocker.patch.object(compute_module.resources, "delete_disk")

        with pytest.raises(NoCapacityError):
            make_compute().create_instance(
                self._make_spot_offer(), self._make_instance_config(), placement_group=None
            )

        delete_disk.assert_called_once_with(NebiusCompute._sdk, "disk-1")
        assert delete_policy.call_count == 3

    def test_rollback_leaves_still_creating_pricing_policy_for_orphan_cleanup(self, mocker, clock):
        disk_op = self._make_op("disk-1", clock=clock, ready_at=0.0)
        policy_op = self._make_op("pricingpolicy-1", clock=clock, ready_at=300.0)

        mocker.patch.object(compute_module.resources, "create_disk", return_value=disk_op)
        mocker.patch.object(
            compute_module.resources, "create_pricing_policy", return_value=policy_op
        )
        delete_policy = mocker.patch.object(compute_module.resources, "delete_pricing_policy")
        delete_disk = mocker.patch.object(compute_module.resources, "delete_disk")

        with pytest.raises(TimeoutError):
            make_compute().create_instance(
                self._make_spot_offer(), self._make_instance_config(), placement_group=None
            )

        delete_disk.assert_called_once_with(NebiusCompute._sdk, "disk-1")
        delete_policy.assert_not_called()

    def test_rollback_does_not_retry_non_precondition_error_on_pricing_policy_delete(
        self, mocker, clock
    ):
        disk_op = self._make_op("disk-1", clock=clock, ready_at=0.0)
        policy_op = self._make_op("pricingpolicy-1", clock=clock, ready_at=0.0)

        mocker.patch.object(compute_module.resources, "create_disk", return_value=disk_op)
        mocker.patch.object(
            compute_module.resources, "create_pricing_policy", return_value=policy_op
        )
        mocker.patch.object(
            compute_module.resources, "create_instance", side_effect=NoCapacityError("no capacity")
        )
        delete_policy = mocker.patch.object(
            compute_module.resources,
            "delete_pricing_policy",
            side_effect=make_request_error(StatusCode.PERMISSION_DENIED),
        )
        delete_disk = mocker.patch.object(compute_module.resources, "delete_disk")

        with pytest.raises(NoCapacityError):
            make_compute().create_instance(
                self._make_spot_offer(), self._make_instance_config(), placement_group=None
            )

        delete_disk.assert_called_once_with(NebiusCompute._sdk, "disk-1")
        delete_policy.assert_called_once_with(NebiusCompute._sdk, "pricingpolicy-1")
        assert clock() == 0.0

    @pytest.mark.parametrize(
        ("delete_outcome", "expected_policy_delete_calls"),
        [("timeout", 1), ("failed", 1), ("deleted", 2), ("not_found", 2)],
    )
    def test_rollback_retries_policy_only_after_instance_is_deleted(
        self, mocker, clock, delete_outcome, expected_policy_delete_calls
    ):
        disk_op = self._make_op("disk-1", clock=clock, ready_at=0.0)
        policy_op = self._make_op("pricingpolicy-1", clock=clock, ready_at=0.0)
        instance_op = self._make_op("instance-1", clock=clock, ready_at=0.0)
        delete_instance_op = self._make_op(
            "instance-1",
            clock=clock,
            ready_at=300.0 if delete_outcome == "timeout" else 0.0,
            succeeds=delete_outcome != "failed",
        )

        mocker.patch.object(compute_module.resources, "create_disk", return_value=disk_op)
        mocker.patch.object(
            compute_module.resources, "create_pricing_policy", return_value=policy_op
        )
        mocker.patch.object(compute_module.resources, "create_instance", return_value=instance_op)
        mocker.patch.object(
            compute_module.resources,
            "get_instance",
            return_value=make_instance(state=InstanceStatus.InstanceState.CREATING),
        )
        mocker.patch.object(
            compute_module.resources,
            "delete_instance",
            return_value=delete_instance_op,
            side_effect=(
                make_request_error(StatusCode.NOT_FOUND) if delete_outcome == "not_found" else None
            ),
        )
        delete_policy = mocker.patch.object(
            compute_module.resources,
            "delete_pricing_policy",
            side_effect=[make_request_error(StatusCode.FAILED_PRECONDITION), None],
        )
        delete_disk = mocker.patch.object(compute_module.resources, "delete_disk")

        with pytest.raises(compute_module.BackendError):
            make_compute().create_instance(
                self._make_spot_offer(), self._make_instance_config(), placement_group=None
            )

        delete_disk.assert_called_once_with(NebiusCompute._sdk, "disk-1")
        assert delete_policy.call_count == expected_policy_delete_calls
        assert all(
            call.args == (NebiusCompute._sdk, "pricingpolicy-1")
            for call in delete_policy.call_args_list
        )


class TestUpdateProvisioningData:
    @pytest.fixture(autouse=True)
    def _mock_sdk(self, mocker):
        mocker.patch.object(NebiusCompute, "_sdk", Mock())

    @pytest.fixture
    def mock_instance(self, mocker):
        def mock(state: InstanceStatus.InstanceState, reconciling: bool = False) -> None:
            instance = make_instance(state=state)
            instance.status.reconciling = reconciling
            instance.status.network_interfaces = [
                NetworkInterfaceStatus(
                    ip_address=IPAddressStatus(address="10.0.0.5/32"),
                    public_ip_address=PublicIPAddressStatus(address="203.0.113.5/32"),
                )
            ]
            mocker.patch.object(compute_module.resources, "get_instance", return_value=instance)

        return mock

    @pytest.mark.parametrize(
        ("state", "reconciling", "expected_hostname"),
        [
            # A new instance is stopped before it starts
            (InstanceStatus.InstanceState.STOPPED, True, None),
            (InstanceStatus.InstanceState.STARTING, True, None),
            (InstanceStatus.InstanceState.RUNNING, False, "203.0.113.5"),
        ],
    )
    def test_sets_hostname_only_when_running(
        self, mock_instance, state, reconciling, expected_hostname
    ):
        mock_instance(state, reconciling)
        provisioning_data = make_provisioning_data()

        make_compute().update_provisioning_data(provisioning_data, "public-key", "private-key")

        assert provisioning_data.hostname == expected_hostname

    @pytest.mark.parametrize(
        "state",
        [
            InstanceStatus.InstanceState.STOPPED,
            InstanceStatus.InstanceState.DELETING,
            InstanceStatus.InstanceState.ERROR,
        ],
    )
    def test_raises_if_instance_will_not_run(self, mock_instance, state):
        mock_instance(state)

        with pytest.raises(ProvisioningError, match=state.name):
            make_compute().update_provisioning_data(
                make_provisioning_data(), "public-key", "private-key"
            )


class TestListResourceGroups:
    @pytest.fixture(autouse=True)
    def _mock_sdk(self, mocker):
        mocker.patch.object(NebiusCompute, "_sdk", Mock())
        mocker.patch.object(NebiusCompute, "_region_to_project_id", {"eu-north1": "project-id"})

    @pytest.fixture
    def mock_listings(self, mocker):
        def mock(
            disks: Optional[list[Disk]] = None,
            pricing_policies: Optional[list[PricingPolicy]] = None,
            instances: Optional[list[Instance]] = None,
            instances_side_effect: Optional[Callable[..., list[Instance]]] = None,
        ) -> None:
            resources = compute_module.resources
            mocker.patch.object(resources, "list_disks", return_value=disks or [])
            mocker.patch.object(
                resources, "list_pricing_policies", return_value=pricing_policies or []
            )
            mocker.patch.object(
                resources,
                "list_instances",
                return_value=instances or [],
                side_effect=instances_side_effect,
            )

        return mock

    def test_groups_instance_with_its_disk_and_pricing_policy(self, mock_listings):
        name = make_name()
        mock_listings(
            disks=[make_disk(name=name, labels=make_labels(name))],
            pricing_policies=[make_pricing_policy(name=name)],
            instances=[make_instance(name=name, labels=make_labels(name))],
        )

        listing = make_compute().list_resource_groups()

        assert listing.failures == []
        assert len(listing.resource_groups) == 1
        group = listing.resource_groups[0]
        assert group.provider_ref == PROVIDER_REF
        assert group.primary_id == "instance-1"
        assert group.region == "eu-north1"
        assert group.created_at == CREATED_AT
        assert json.loads(group.backend_data or "") == {
            "instance_id": "instance-1",
            "disk_id": "disk-1",
            "pricing_policy_id": "pricingpolicy-1",
        }

    def test_lists_leftovers_without_owner(self, mock_listings):
        name = make_name()
        mock_listings(
            disks=[make_disk(name=name, labels=make_labels(name), created_at=CREATED_AT)],
            pricing_policies=[
                make_pricing_policy(
                    name=name, created_at=datetime(2026, 10, 2, tzinfo=timezone.utc)
                )
            ],
        )

        listing = make_compute().list_resource_groups()

        assert len(listing.resource_groups) == 1
        group = listing.resource_groups[0]
        assert group.primary_id is None
        assert group.created_at == CREATED_AT
        assert json.loads(group.backend_data or "") == {
            "instance_id": None,
            "disk_id": "disk-1",
            "pricing_policy_id": "pricingpolicy-1",
        }

    def test_keeps_id_of_instance_being_deleted_without_owner(self, mock_listings):
        name = make_name()
        mock_listings(
            disks=[make_disk(name=name, labels=make_labels(name))],
            instances=[
                make_instance(
                    name=name,
                    labels=make_labels(name),
                    state=InstanceStatus.InstanceState.DELETING,
                )
            ],
        )

        listing = make_compute().list_resource_groups()

        assert len(listing.resource_groups) == 1
        group = listing.resource_groups[0]
        assert group.primary_id is None
        assert json.loads(group.backend_data or "")["instance_id"] == "instance-1"

    @pytest.mark.parametrize("kind", ["disk", "pricing_policy", "instance", "all"])
    def test_keeps_resources_being_deleted(self, mock_listings, kind):
        name = make_name()
        mock_listings(
            disks=[make_disk(name=name, labels=make_labels(name), state=DiskStatus.State.DELETING)]
            if kind in ("disk", "all")
            else [],
            pricing_policies=[
                make_pricing_policy(name=name, state=PricingPolicyStatus.State.STATE_DELETING)
            ]
            if kind in ("pricing_policy", "all")
            else [],
            instances=[
                make_instance(
                    name=name,
                    labels=make_labels(name),
                    state=InstanceStatus.InstanceState.DELETING,
                )
            ]
            if kind in ("instance", "all")
            else [],
        )

        listing = make_compute().list_resource_groups()

        assert len(listing.resource_groups) == 1
        group = listing.resource_groups[0]
        assert group.primary_id is None
        assert group.provider_ref == PROVIDER_REF
        assert group.created_at == CREATED_AT
        assert json.loads(group.backend_data or "") == {
            "instance_id": "instance-1" if kind in ("instance", "all") else None,
            "disk_id": "disk-1" if kind in ("disk", "all") else None,
            "pricing_policy_id": "pricingpolicy-1" if kind in ("pricing_policy", "all") else None,
        }

    def test_groups_attempts_with_same_provider_ref_separately(self, mock_listings):
        name_1 = make_name(suffix="aaaa")
        name_2 = make_name(suffix="bbbb")
        mock_listings(
            disks=[
                make_disk("disk-1", name=name_1, labels=make_labels(name_1)),
                make_disk("disk-2", name=name_2, labels=make_labels(name_2)),
            ],
            instances=[make_instance(name=name_2, labels=make_labels(name_2))],
        )

        listing = make_compute().list_resource_groups()

        groups = {g.primary_id: g for g in listing.resource_groups}
        assert set(groups) == {None, "instance-1"}
        assert json.loads(groups[None].backend_data or "")["disk_id"] == "disk-1"
        assert json.loads(groups["instance-1"].backend_data or "")["disk_id"] == "disk-2"

    def test_skips_resources_without_valid_provider_ref(self, mock_listings):
        name = make_name()
        mock_listings(
            disks=[
                make_disk("disk-unlabeled", name=name, labels={"owner": "dstack"}),
                make_disk(
                    "disk-invalid",
                    name=name,
                    labels=make_labels(name, provider_ref="INVALID"),
                ),
                make_disk(
                    "disk-without-name",
                    name=name,
                    labels={"dstack_provider_ref": PROVIDER_REF},
                ),
            ],
            pricing_policies=[
                make_pricing_policy("pricingpolicy-old", name="dstack-main-fleet-0-ab12cd34"),
                make_pricing_policy("pricingpolicy-foreign", name="my-policy"),
            ],
        )

        listing = make_compute().list_resource_groups()

        assert listing.resource_groups == []

    def test_reports_failed_region(self, mocker, mock_listings):
        mocker.patch.object(
            NebiusCompute,
            "_region_to_project_id",
            {"eu-north1": "project-1", "us-central1": "project-2"},
        )

        def list_instances(sdk, project_id: str) -> list[Instance]:
            if project_id == "project-2":
                raise make_request_error(StatusCode.UNAVAILABLE)
            return []

        name = make_name()
        mock_listings(
            disks=[make_disk(name=name, labels=make_labels(name))],
            instances_side_effect=list_instances,
        )

        listing = make_compute().list_resource_groups()

        assert [g.region for g in listing.resource_groups] == ["eu-north1"]
        assert [f.region for f in listing.failures] == ["us-central1"]


class TestDeleteResourceGroup:
    @pytest.fixture(autouse=True)
    def _mock_sdk(self, mocker):
        mocker.patch.object(NebiusCompute, "_sdk", Mock())

    @pytest.fixture
    def resources(self, mocker):
        resources = SimpleNamespace(
            **{
                name: mocker.patch.object(compute_module.resources, name)
                for name in [
                    "get_instance",
                    "delete_instance",
                    "get_disk",
                    "delete_disk",
                    "get_pricing_policy",
                    "delete_pricing_policy",
                ]
            }
        )
        resources.get_instance.side_effect = make_request_error(StatusCode.NOT_FOUND)
        resources.get_disk.return_value = make_disk()
        resources.get_pricing_policy.return_value = make_pricing_policy()
        return resources

    def test_deletes_instance_first(self, resources):
        resources.get_instance.side_effect = None
        resources.get_instance.return_value = make_instance()
        group = make_resource_group("instance-1", "disk-1", "pricingpolicy-1")

        with pytest.raises(NotYetTerminated):
            make_compute().delete_resource_group(group)

        resources.delete_instance.assert_called_once()
        resources.delete_disk.assert_not_called()
        resources.delete_pricing_policy.assert_not_called()

    def test_waits_for_instance_being_deleted(self, resources):
        resources.get_instance.side_effect = None
        resources.get_instance.return_value = make_instance(
            state=InstanceStatus.InstanceState.DELETING
        )
        group = make_resource_group(
            "instance-1", "disk-1", "pricingpolicy-1", instance_is_owner=False
        )

        with pytest.raises(NotYetTerminated):
            make_compute().delete_resource_group(group)

        resources.delete_instance.assert_not_called()
        resources.delete_disk.assert_not_called()

    def test_requests_disk_and_policy_deletion_once_instance_is_gone(self, resources):
        group = make_resource_group("instance-1", "disk-1", "pricingpolicy-1")

        with pytest.raises(NotYetTerminated):
            make_compute().delete_resource_group(group)

        resources.delete_disk.assert_called_once_with(NebiusCompute._sdk, "disk-1")
        resources.delete_pricing_policy.assert_called_once_with(
            NebiusCompute._sdk, "pricingpolicy-1"
        )

    @pytest.mark.parametrize(
        "state",
        [PricingPolicyStatus.State.STATE_CREATING, PricingPolicyStatus.State.STATE_DELETING],
    )
    def test_waits_for_pricing_policy(self, resources, state):
        resources.get_pricing_policy.return_value = make_pricing_policy(state=state)
        group = make_resource_group(None, None, "pricingpolicy-1")

        with pytest.raises(NotYetTerminated):
            make_compute().delete_resource_group(group)

        resources.delete_pricing_policy.assert_not_called()

    def test_waits_for_disk_deletion_without_delaying_policy_deletion(self, resources):
        resources.get_disk.return_value = make_disk(state=DiskStatus.State.DELETING)

        with pytest.raises(NotYetTerminated):
            make_compute().delete_resource_group(make_resource_group(None, "disk-1", "policy-1"))

        resources.delete_disk.assert_not_called()
        resources.delete_pricing_policy.assert_called_once_with(NebiusCompute._sdk, "policy-1")

    def test_completes_only_when_all_resources_are_absent(self, resources):
        resources.get_disk.side_effect = make_request_error(StatusCode.NOT_FOUND)
        resources.get_pricing_policy.side_effect = make_request_error(StatusCode.NOT_FOUND)

        make_compute().delete_resource_group(
            make_resource_group("instance-1", "disk-1", "policy-1")
        )

        resources.delete_instance.assert_not_called()
        resources.delete_disk.assert_not_called()
        resources.delete_pricing_policy.assert_not_called()

    def test_accepts_resources_disappearing_before_delete_request(self, resources):
        resources.delete_disk.side_effect = make_request_error(StatusCode.NOT_FOUND)
        resources.delete_pricing_policy.side_effect = make_request_error(StatusCode.NOT_FOUND)

        make_compute().delete_resource_group(make_resource_group(None, "disk-1", "policy-1"))

    @pytest.mark.parametrize("resource", ["disk", "pricing_policy"])
    def test_does_not_treat_get_errors_as_absence(self, resources, resource):
        getattr(resources, f"get_{resource}").side_effect = make_request_error(
            StatusCode.PERMISSION_DENIED
        )

        with pytest.raises(compute_module.ComputeError):
            make_compute().delete_resource_group(
                make_resource_group(
                    disk_id="disk-1" if resource == "disk" else None,
                    pricing_policy_id="policy-1" if resource == "pricing_policy" else None,
                )
            )

        getattr(resources, f"delete_{resource}").assert_not_called()


class TestClose:
    def test_closes_created_sdk_once(self, mocker):
        sdk = Mock()
        mocker.patch.object(compute_module.resources, "make_sdk", return_value=sdk)
        compute = make_compute()
        assert compute._sdk is sdk
        compute.close()
        compute.close()
        sdk.sync_close.assert_called_once_with(timeout=compute_module.resources.SDK_CLOSE_TIMEOUT)

    def test_does_not_create_sdk(self, mocker):
        make_sdk = mocker.patch.object(compute_module.resources, "make_sdk")
        make_compute().close()
        make_sdk.assert_not_called()

    def test_does_not_raise_if_sdk_fails_to_close(self, mocker):
        sdk = Mock()
        sdk.sync_close.side_effect = TimeoutError()
        mocker.patch.object(compute_module.resources, "make_sdk", return_value=sdk)
        compute = make_compute()
        assert compute._sdk is sdk
        compute.close()
