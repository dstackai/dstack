import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Callable, Iterator, Optional
from unittest.mock import Mock

import pytest
import time_machine
from cachetools import TTLCache
from grpc import StatusCode
from nebius.aio.service_error import RequestError, RequestStatusExtended
from nebius.api.nebius.billing.v1 import (
    ComputeInstanceSpec,
    ComputeInstanceSpecV1,
    MaxPriceV1,
    PricingMethod,
    PricingPolicy,
    PricingPolicySpec,
    PricingPolicyStatus,
)
from nebius.api.nebius.billing.v1alpha1 import (
    SpotPriceComputeInstance,
    SpotPricePoint,
    SpotPriceSeries,
)
from nebius.api.nebius.capacity.v1 import (
    ComputeInstanceDetails,
    ResourceAdvice,
    ResourceAdviceSpec,
    ResourceAdviceStatus,
)
from nebius.api.nebius.common.v1 import ResourceMetadata
from nebius.api.nebius.compute.v1 import (
    Disk,
    DiskAttachmentStatus,
    DiskStatus,
    Instance,
    InstanceSpec,
    InstanceStatus,
    IPAddressStatus,
    NetworkInterfaceStatus,
    PublicIPAddressStatus,
    ResourcesSpec,
    SpotPricingPolicySpec,
)

from dstack._internal.core.backends.base.compute import ComputeTTLCache
from dstack._internal.core.backends.nebius import compute as compute_module
from dstack._internal.core.backends.nebius.compute import (
    NebiusCompute,
    NebiusInstanceBackendData,
)
from dstack._internal.core.backends.nebius.models import (
    NebiusConfig,
    NebiusOfferBackendData,
    NebiusServiceAccountCreds,
)
from dstack._internal.core.errors import NoCapacityError, NotYetTerminated, ProvisioningError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import ListedResourceGroup, OwnerType
from dstack._internal.core.models.backends.spot_prices import (
    SpotInstancePeriod,
    SpotPrice,
    SpotPriceHistory,
)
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


SHARED_PRICING_POLICY_NAME = "dstack-spot-gpu-h100-sxm-1-500"


def make_shared_pricing_policy(
    pricing_policy_id: str = "pricingpolicy-1",
    name: Optional[str] = None,
    platform: str = "gpu-h100-sxm",
    max_price: str = "1.500",
    state: PricingPolicyStatus.State = PricingPolicyStatus.State.STATE_ACTIVE,
    scheduling_state: PricingPolicyStatus.SchedulingState = (
        PricingPolicyStatus.SchedulingState.SCHEDULING_STATE_ALLOWED
    ),
    created_at: datetime = CREATED_AT,
) -> PricingPolicy:
    """A pricing policy that spot instances of one platform and max price share."""
    name = name or f"dstack-spot-{platform}-{max_price.replace('.', '-')}"
    return PricingPolicy(
        metadata=make_metadata(pricing_policy_id, name, None, created_at),
        spec=PricingPolicySpec(
            compute_instance_spec=ComputeInstanceSpec(v1=ComputeInstanceSpecV1(platform=platform)),
            pricing=PricingMethod(max_price_v1=MaxPriceV1(max_price=max_price)),
        ),
        status=PricingPolicyStatus(state=state, scheduling_state=scheduling_state),
    )


def make_operation(
    resource_id: str, status_code: Callable[[], Optional[StatusCode]] = lambda: StatusCode.OK
) -> Mock:
    op = Mock()
    op.id = f"op-{resource_id}"
    op.resource_id = resource_id
    op.done.side_effect = lambda: status_code() is not None
    op.successful.side_effect = lambda: status_code() == StatusCode.OK
    op.status.side_effect = lambda: (
        None if status_code() is None else SimpleNamespace(code=status_code())
    )
    return op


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


def make_provisioning_data(
    create_operation_id: Optional[str] = "op-instance-1",
) -> JobProvisioningData:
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
        backend_data=json.dumps({"create_operation_id": create_operation_id}),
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
        status_code: StatusCode = StatusCode.OK,
    ) -> Mock:
        return make_operation(
            resource_id, status_code=lambda: status_code if clock() >= ready_at else None
        )

    @staticmethod
    def _make_spot_offer(is_preemptible_flat_rate: bool = False, gpu_count: int = 1):
        return make_offer(
            price=1.2,
            spot=True,
            is_preemptible_flat_rate=is_preemptible_flat_rate,
            gpu_count=gpu_count,
        ).with_availability(availability=InstanceAvailability.AVAILABLE)

    @staticmethod
    def _make_instance_config() -> InstanceConfiguration:
        return InstanceConfiguration(
            project_name="main",
            instance_name="fleet-0",
            user="admin",
            ssh_keys=[SSHKey(public="ssh-rsa AAAA")],
            max_price=1.5,
            provider_ref=PROVIDER_REF,
        )

    @pytest.fixture
    def resources(self, mocker, clock):
        resources = SimpleNamespace(
            **{
                name: mocker.patch.object(compute_module.resources, name)
                for name in [
                    "get_pricing_policy_by_name",
                    "create_pricing_policy",
                    "get_pricing_policy",
                    "list_pricing_policies",
                    "delete_pricing_policy",
                    "create_instance",
                    "get_instance",
                    "delete_instance",
                ]
            }
        )
        resources.get_pricing_policy_by_name.return_value = make_shared_pricing_policy()
        resources.create_pricing_policy.return_value = self._make_op(
            "pricingpolicy-1", clock=clock
        )
        resources.list_pricing_policies.return_value = []
        resources.create_instance.return_value = self._make_op("instance-1", clock=clock)
        resources.get_instance.return_value = make_instance(
            state=InstanceStatus.InstanceState.STARTING
        )
        return resources

    def _create_instance(
        self,
        instance_config: Optional[InstanceConfiguration] = None,
        offer: Optional[InstanceOfferWithAvailability] = None,
    ) -> JobProvisioningData:
        return make_compute().create_instance(
            offer or self._make_spot_offer(),
            instance_config or self._make_instance_config(),
            placement_group=None,
        )

    @pytest.mark.parametrize(
        ("is_preemptible_flat_rate", "max_price"),
        [
            pytest.param(False, None, id="no-max-price"),
            pytest.param(True, 1.5, id="flat-rate"),
        ],
    )
    def test_spot_instance_has_no_pricing_policy(
        self, resources, is_preemptible_flat_rate, max_price
    ):
        instance_config = self._make_instance_config()
        instance_config.max_price = max_price

        provisioning_data = self._create_instance(
            instance_config, self._make_spot_offer(is_preemptible_flat_rate)
        )

        resources.get_pricing_policy_by_name.assert_not_called()
        resources.create_pricing_policy.assert_not_called()
        assert resources.create_instance.call_args.kwargs["pricing_policy_id"] is None
        assert provisioning_data.max_price is None
        backend_data = NebiusInstanceBackendData.load(provisioning_data.backend_data)
        assert backend_data.is_preemptible_flat_rate == is_preemptible_flat_rate

    @pytest.mark.parametrize(
        ("max_price", "gpu_count", "expected_max_price", "expected_instance_max_price"),
        [
            (1.2359, 1, "1.235", 1.235),
            (9.85, 8, "1.231", 9.848),
            # Nebius rejects a higher one
            (100, 1, "89.999", 89.999),
        ],
    )
    def test_sets_pricing_policy_max_price_that_nebius_accepts(
        self, resources, max_price, gpu_count, expected_max_price, expected_instance_max_price
    ):
        resources.get_pricing_policy_by_name.side_effect = make_request_error(StatusCode.NOT_FOUND)
        resources.get_pricing_policy.return_value = make_shared_pricing_policy(
            max_price=expected_max_price
        )
        instance_config = self._make_instance_config()
        instance_config.max_price = max_price

        provisioning_data = self._create_instance(
            instance_config, self._make_spot_offer(gpu_count=gpu_count)
        )

        assert resources.create_pricing_policy.call_args.kwargs["max_price"] == expected_max_price
        assert provisioning_data.max_price == expected_instance_max_price

    def test_spot_instance_uses_existing_pricing_policy(self, resources, clock):
        provisioning_data = self._create_instance()

        resources.get_pricing_policy_by_name.assert_called_once_with(
            NebiusCompute._sdk, "project-id", SHARED_PRICING_POLICY_NAME
        )
        resources.create_pricing_policy.assert_not_called()
        create_instance_kwargs = resources.create_instance.call_args.kwargs
        assert create_instance_kwargs["pricing_policy_id"] == "pricingpolicy-1"
        assert create_instance_kwargs["disk_size_mib"] == 100 * 1024
        assert json.loads(provisioning_data.backend_data or "") == {
            "boot_disk_id": None,
            "pricing_policy_id": None,
            "create_operation_id": "op-instance-1",
            "is_preemptible_flat_rate": False,
        }
        assert clock() == 0.0

    def test_creates_missing_pricing_policy_and_waits_until_it_is_active(self, resources, clock):
        resources.get_pricing_policy_by_name.side_effect = make_request_error(StatusCode.NOT_FOUND)
        resources.get_pricing_policy.side_effect = lambda *_: make_shared_pricing_policy(
            state=(
                PricingPolicyStatus.State.STATE_ACTIVE
                if clock() >= 10
                else PricingPolicyStatus.State.STATE_CREATING
            )
        )

        self._create_instance()

        assert resources.create_pricing_policy.call_args.kwargs["name"] == (
            SHARED_PRICING_POLICY_NAME
        )
        assert resources.create_pricing_policy.call_args.kwargs["max_price"] == "1.500"
        assert resources.create_instance.call_args.kwargs["pricing_policy_id"] == (
            "pricingpolicy-1"
        )
        assert clock() == 10.0

    def test_uses_pricing_policy_created_by_concurrent_call(self, resources):
        resources.get_pricing_policy_by_name.side_effect = [
            make_request_error(StatusCode.NOT_FOUND),
            make_shared_pricing_policy("pricingpolicy-2"),
        ]
        resources.create_pricing_policy.side_effect = make_request_error(StatusCode.ALREADY_EXISTS)

        self._create_instance()

        assert resources.create_instance.call_args.kwargs["pricing_policy_id"] == (
            "pricingpolicy-2"
        )
        resources.list_pricing_policies.assert_not_called()

    def test_keeps_pricing_policy_that_is_not_active_in_time(self, resources, clock):
        # Nebius finished creating policies after 64.5 and 63.7 seconds in #4601
        policy = make_shared_pricing_policy(state=PricingPolicyStatus.State.STATE_CREATING)
        resources.get_pricing_policy_by_name.return_value = policy
        resources.get_pricing_policy.return_value = policy

        with pytest.raises(compute_module.BackendError, match="did not become active"):
            self._create_instance()

        resources.create_instance.assert_not_called()
        resources.delete_pricing_policy.assert_not_called()
        assert clock() == 30.0

    def test_raises_no_capacity_if_spot_price_is_above_max_price(self, resources):
        resources.get_pricing_policy_by_name.return_value = make_shared_pricing_policy(
            scheduling_state=PricingPolicyStatus.SchedulingState.SCHEDULING_STATE_BLOCKED
        )

        with pytest.raises(NoCapacityError):
            self._create_instance()

        resources.create_instance.assert_not_called()

    def test_does_not_use_pricing_policy_with_changed_max_price(self, resources):
        # The policy's name says 1.500, the instance's max price
        resources.get_pricing_policy_by_name.return_value = make_shared_pricing_policy(
            name=SHARED_PRICING_POLICY_NAME, max_price="3.000"
        )

        with pytest.raises(compute_module.BackendError, match="was changed"):
            self._create_instance()

        resources.create_instance.assert_not_called()

    def test_deletes_unused_pricing_policies_of_other_max_prices(self, mocker, resources):
        now = CREATED_AT + timedelta(hours=2)
        mocker.patch.object(compute_module, "get_current_datetime", return_value=now)
        resources.get_pricing_policy_by_name.side_effect = make_request_error(StatusCode.NOT_FOUND)
        resources.get_pricing_policy.return_value = make_shared_pricing_policy()
        resources.list_pricing_policies.return_value = [
            make_shared_pricing_policy("pricingpolicy-1"),
            make_shared_pricing_policy("pricingpolicy-unused", max_price="1.400"),
            make_shared_pricing_policy("pricingpolicy-used", max_price="1.300"),
            # Another launch may be about to reference this policy
            make_shared_pricing_policy(
                "pricingpolicy-recent", max_price="1.100", created_at=now - timedelta(minutes=59)
            ),
            make_shared_pricing_policy(
                "pricingpolicy-creating",
                max_price="1.200",
                state=PricingPolicyStatus.State.STATE_CREATING,
            ),
            make_shared_pricing_policy(
                "pricingpolicy-other-platform", platform="gpu-h200-sxm", max_price="1.400"
            ),
            make_shared_pricing_policy(
                "pricingpolicy-renamed", name="my-policy", max_price="1.400"
            ),
            make_pricing_policy("pricingpolicy-of-instance"),
        ]
        resources.delete_pricing_policy.side_effect = lambda _, pricing_policy_id: (
            # Nebius refuses to delete a policy that an instance references
            (_ for _ in ()).throw(make_request_error(StatusCode.FAILED_PRECONDITION))
            if pricing_policy_id == "pricingpolicy-used"
            else None
        )

        self._create_instance()

        assert [call.args[1] for call in resources.delete_pricing_policy.call_args_list] == [
            "pricingpolicy-unused",
            "pricingpolicy-used",
        ]
        resources.create_instance.assert_called_once()

    def test_on_demand_instance_needs_no_pricing_policy(self, resources):
        offer = make_offer(
            price=1.5, spot=False, is_preemptible_flat_rate=False, gpu_count=1
        ).with_availability(availability=InstanceAvailability.AVAILABLE)

        make_compute().create_instance(offer, self._make_instance_config(), placement_group=None)

        resources.get_pricing_policy_by_name.assert_not_called()
        assert resources.create_instance.call_args.kwargs["pricing_policy_id"] is None

    def test_requests_instance_deletion_without_waiting_if_instance_does_not_start(
        self, resources, clock
    ):
        resources.get_instance.return_value = make_instance(
            state=InstanceStatus.InstanceState.CREATING
        )
        resources.delete_instance.return_value = self._make_op(
            "instance-1", clock=clock, ready_at=300.0
        )

        with pytest.raises(compute_module.BackendError, match="did not start booting"):
            self._create_instance()

        resources.delete_instance.assert_called_once_with(NebiusCompute._sdk, "instance-1")
        resources.delete_pricing_policy.assert_not_called()
        # WAIT_FOR_INSTANCE_TIMEOUT, checked every WAIT_FOR_INSTANCE_UPDATE_INTERVAL
        assert clock() == 32.5

    def test_raises_no_capacity_if_create_operation_fails_with_resource_exhausted(
        self, resources, clock
    ):
        resources.create_instance.return_value = self._make_op(
            "instance-1", clock=clock, status_code=StatusCode.RESOURCE_EXHAUSTED
        )

        with pytest.raises(NoCapacityError):
            self._create_instance()

        resources.delete_instance.assert_called_once()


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

    def test_stores_managed_boot_disk_id_for_earlier_versions(self, mocker):
        instance = make_instance(state=InstanceStatus.InstanceState.RUNNING)
        instance.status.network_interfaces = [
            NetworkInterfaceStatus(
                ip_address=IPAddressStatus(address="10.0.0.5/32"),
                public_ip_address=PublicIPAddressStatus(address="203.0.113.5/32"),
            )
        ]
        instance.status.disk_attachments = [
            DiskAttachmentStatus(id="disk-1", name=make_name(), is_managed=True)
        ]
        mocker.patch.object(compute_module.resources, "get_instance", return_value=instance)
        provisioning_data = make_provisioning_data()

        make_compute().update_provisioning_data(provisioning_data, "public-key", "private-key")

        assert provisioning_data.backend_data is not None
        assert json.loads(provisioning_data.backend_data) == {
            "boot_disk_id": "disk-1",
            "pricing_policy_id": None,
            "create_operation_id": "op-instance-1",
            "is_preemptible_flat_rate": False,
        }

    def test_keeps_backend_data_if_boot_disk_is_not_reported(self, mock_instance):
        mock_instance(InstanceStatus.InstanceState.RUNNING)
        provisioning_data = make_provisioning_data()
        backend_data = provisioning_data.backend_data

        make_compute().update_provisioning_data(provisioning_data, "public-key", "private-key")

        assert provisioning_data.hostname == "203.0.113.5"
        assert provisioning_data.backend_data == backend_data

    @pytest.mark.parametrize(
        "state",
        [
            InstanceStatus.InstanceState.STOPPED,
            InstanceStatus.InstanceState.DELETING,
            InstanceStatus.InstanceState.ERROR,
        ],
    )
    def test_raises_if_instance_will_not_run(self, mocker, mock_instance, state):
        mock_instance(state)
        mocker.patch.object(
            compute_module.resources,
            "get_instance_operation",
            return_value=make_operation("instance-1", lambda: StatusCode.FAILED_PRECONDITION),
        )

        with pytest.raises(ProvisioningError, match=state.name):
            make_compute().update_provisioning_data(
                make_provisioning_data(), "public-key", "private-key"
            )

    def test_raises_no_capacity_if_create_operation_failed_with_resource_exhausted(
        self, mocker, mock_instance
    ):
        # Nebius stopped the instance of #4525 five minutes after it started
        mock_instance(InstanceStatus.InstanceState.STOPPED)
        get_instance_operation = mocker.patch.object(
            compute_module.resources,
            "get_instance_operation",
            return_value=make_operation("instance-1", lambda: StatusCode.RESOURCE_EXHAUSTED),
        )

        with pytest.raises(NoCapacityError):
            make_compute().update_provisioning_data(
                make_provisioning_data(), "public-key", "private-key"
            )

        get_instance_operation.assert_called_once_with(NebiusCompute._sdk, "op-instance-1")

    def test_raises_no_capacity_if_spot_price_rose_above_max_price(self, mocker):
        # Nebius stopped two starting instances this way 30 seconds after the request
        instance = make_instance(state=InstanceStatus.InstanceState.STOPPED)
        instance.spec.spot_pricing_policy = SpotPricingPolicySpec(id="pricingpolicy-1")
        mocker.patch.object(compute_module.resources, "get_instance", return_value=instance)
        mocker.patch.object(
            compute_module.resources,
            "get_instance_operation",
            return_value=make_operation("instance-1", lambda: StatusCode.INTERNAL),
        )
        get_pricing_policy = mocker.patch.object(
            compute_module.resources,
            "get_pricing_policy",
            return_value=make_shared_pricing_policy(
                scheduling_state=PricingPolicyStatus.SchedulingState.SCHEDULING_STATE_BLOCKED
            ),
        )

        with pytest.raises(NoCapacityError):
            make_compute().update_provisioning_data(
                make_provisioning_data(), "public-key", "private-key"
            )

        get_pricing_policy.assert_called_once_with(NebiusCompute._sdk, "pricingpolicy-1")

    def test_raises_provisioning_error_for_instance_without_create_operation(
        self, mocker, mock_instance
    ):
        mock_instance(InstanceStatus.InstanceState.STOPPED)
        get_instance_operation = mocker.patch.object(
            compute_module.resources, "get_instance_operation"
        )

        with pytest.raises(ProvisioningError) as exc_info:
            make_compute().update_provisioning_data(
                make_provisioning_data(create_operation_id=None), "public-key", "private-key"
            )

        assert not isinstance(exc_info.value, NoCapacityError)
        get_instance_operation.assert_not_called()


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
                make_shared_pricing_policy("pricingpolicy-shared"),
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


def _dt(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, 1, hour, minute, tzinfo=timezone.utc)


def make_spot_price_series(
    points: dict[datetime, str],
    region: str = "eu-north1",
    platform: str = "gpu-h100-sxm",
    sku_id: str = "sku-1",
) -> SpotPriceSeries:
    return SpotPriceSeries(
        sku_id=sku_id,
        region=region,
        compute_instance=SpotPriceComputeInstance(platform=platform),
        points=[SpotPricePoint(timestamp=t, value=value) for t, value in points.items()],
    )


def make_spot_instance_period(
    start: datetime,
    end: datetime,
    instance_id: str = "instance-1",
    gpu_count: int = 8,
    region: str = "eu-north1",
    is_preemptible_flat_rate: bool = False,
    max_price: Optional[float] = None,
) -> SpotInstancePeriod:
    provisioning_data = make_provisioning_data()
    provisioning_data.instance_id = instance_id
    provisioning_data.instance_type = make_offer(
        20, spot=True, is_preemptible_flat_rate=is_preemptible_flat_rate, gpu_count=gpu_count
    ).instance
    provisioning_data.region = region
    provisioning_data.price = 20
    provisioning_data.max_price = max_price
    provisioning_data.backend_data = json.dumps(
        {"is_preemptible_flat_rate": is_preemptible_flat_rate}
    )
    return SpotInstancePeriod(
        provisioning_data=provisioning_data, started_at=_dt(9, 10), start=start, end=end
    )


class TestGetSpotPriceHistory:
    @pytest.fixture(autouse=True)
    def _mock_sdk(self, mocker):
        mocker.patch.object(NebiusCompute, "_sdk", Mock())

    @pytest.fixture(autouse=True)
    def now(self) -> Iterator[None]:
        with time_machine.travel(_dt(12, 15), tick=False):
            yield

    def test_charges_each_quarter_of_an_hour_at_the_higher_of_its_two_prices(self, mocker):
        list_spot_price_series = mocker.patch.object(
            compute_module.resources,
            "list_spot_price_series",
            return_value=[
                make_spot_price_series(
                    {
                        _dt(10): "2.5",
                        _dt(10, 15): "2.4",
                        _dt(10, 30): "2.4",
                        _dt(10, 45): "2.61",
                        _dt(11): "2.3",
                        _dt(11, 15): "2.3",
                    }
                ),
            ],
        )
        compute = make_compute()
        periods = [
            make_spot_instance_period(start=_dt(10, 5), end=_dt(10, 44), max_price=20.4),
            make_spot_instance_period(
                start=_dt(10, 15), end=_dt(11, 10), instance_id="instance-2", gpu_count=1
            ),
        ]
        assert compute.get_spot_price_history(periods) == [
            SpotPriceHistory(
                instance_id="instance-1",
                prices=[
                    # The price per GPU hour for each of the 8 GPUs
                    SpotPrice(timestamp=_dt(10, 5), price=20),
                    SpotPrice(timestamp=_dt(10, 15), price=19.2),
                    # The price at 10:45 is above the max price, so the lower one applies
                    SpotPrice(timestamp=_dt(10, 30), price=19.2),
                ],
            ),
            SpotPriceHistory(
                instance_id="instance-2",
                prices=[
                    SpotPrice(timestamp=_dt(10, 15), price=2.4),
                    SpotPrice(timestamp=_dt(10, 30), price=2.61),
                    SpotPrice(timestamp=_dt(10, 45), price=2.61),
                    SpotPrice(timestamp=_dt(11), price=2.3),
                ],
            ),
        ]
        list_spot_price_series.assert_called_once_with(
            compute._sdk, start_time=_dt(10), end_time=_dt(11, 15)
        )

    def test_returns_the_prices_nebius_still_has(self, mocker):
        history_start_time = _dt(13, 15) - timedelta(days=30)
        list_spot_price_series = mocker.patch.object(
            compute_module.resources,
            "list_spot_price_series",
            return_value=[
                make_spot_price_series(
                    {history_start_time + timedelta(minutes=15 * n): "2.5" for n in range(3)}
                )
            ],
        )
        period = make_spot_instance_period(
            start=history_start_time - timedelta(days=10),
            end=history_start_time + timedelta(minutes=20),
            gpu_count=1,
        )
        assert make_compute().get_spot_price_history([period]) == [
            SpotPriceHistory(
                instance_id="instance-1",
                prices=[
                    SpotPrice(timestamp=history_start_time, price=2.5),
                    SpotPrice(timestamp=history_start_time + timedelta(minutes=15), price=2.5),
                ],
            )
        ]
        assert list_spot_price_series.call_args.kwargs["start_time"] == history_start_time

    def test_returns_the_offer_price_of_a_flat_rate_instance(self, mocker):
        mocker.patch.object(compute_module.resources, "list_spot_price_series", return_value=[])
        period = make_spot_instance_period(
            start=_dt(10, 10), end=_dt(11), is_preemptible_flat_rate=True
        )
        assert make_compute().get_spot_price_history([period]) == [
            SpotPriceHistory(
                instance_id="instance-1", prices=[SpotPrice(timestamp=_dt(10, 10), price=20)]
            )
        ]

    def test_leaves_out_instances_if_nebius_returned_no_price_of_a_quarter(self, mocker):
        mocker.patch.object(
            compute_module.resources,
            "list_spot_price_series",
            return_value=[
                # Not reported yet from 10:30
                make_spot_price_series({_dt(10): "2.5", _dt(10, 15): "2.5"}),
                # Two SKUs of one platform
                make_spot_price_series({_dt(10): "2.5", _dt(10, 15): "2.5"}, region="eu-west1"),
                make_spot_price_series(
                    {_dt(10): "9", _dt(10, 15): "9"}, region="eu-west1", sku_id="sku-2"
                ),
            ],
        )
        periods = [
            make_spot_instance_period(start=_dt(10), end=_dt(10, 15)),
            make_spot_instance_period(start=_dt(10), end=_dt(10, 20), instance_id="not-reported"),
            make_spot_instance_period(
                start=_dt(10), end=_dt(10, 15), instance_id="two-skus", region="eu-west1"
            ),
        ]
        assert make_compute().get_spot_price_history(periods) == [
            SpotPriceHistory(
                instance_id="instance-1", prices=[SpotPrice(timestamp=_dt(10), price=20)]
            )
        ]
