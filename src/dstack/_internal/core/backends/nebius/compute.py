import json
import random
import shlex
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal, InvalidOperation
from functools import cached_property
from typing import List, Optional

from cachetools import TTLCache, cachedmethod
from cachetools.keys import hashkey
from grpc import StatusCode
from nebius.aio.service_error import RequestError
from nebius.api.nebius.billing.v1 import PricingPolicy, PricingPolicyStatus
from nebius.api.nebius.capacity.v1 import ResourceAdvice, ResourceAdviceStatus
from nebius.api.nebius.common.v1 import ResourceMetadata
from nebius.api.nebius.compute.v1 import Disk, DiskStatus, Instance, InstanceStatus
from nebius.sdk import SDK

from dstack._internal.core.backends.base.backend import Compute
from dstack._internal.core.backends.base.compute import (
    PROVIDER_REF_TAG_KEY,
    ComputeTTLCache,
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithMultinodeSupport,
    ComputeWithPlacementGroupSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithResourceListingSupport,
    ComputeWithSpotPriceHistorySupport,
    generate_unique_instance_name,
    get_user_data,
    is_valid_provider_ref,
    merge_tags,
    parse_provider_ref_from_name,
)
from dstack._internal.core.backends.base.offers import get_catalog_offers
from dstack._internal.core.backends.nebius import resources
from dstack._internal.core.backends.nebius.models import (
    NebiusConfig,
    NebiusOfferBackendData,
    NebiusServiceAccountCreds,
)
from dstack._internal.core.errors import (
    BackendError,
    ComputeError,
    NoCapacityError,
    NotYetTerminated,
    ProvisioningError,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import (
    ListedResourceGroup,
    OwnerType,
    ResourceListing,
    ResourceListingFailure,
)
from dstack._internal.core.models.backends.spot_prices import SpotInstancePeriod, SpotPrice
from dstack._internal.core.models.common import (
    CoreModel,
    validate_extra_ignore,
    validate_json_extra_ignore,
)
from dstack._internal.core.models.instances import (
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOffer,
    InstanceOfferWithAvailability,
)
from dstack._internal.core.models.placement import (
    PlacementGroup,
    PlacementGroupProvisioningData,
    PlacementStrategy,
)
from dstack._internal.core.models.resources import Memory, Range
from dstack._internal.core.models.runs import JobProvisioningData
from dstack._internal.utils.common import get_current_datetime, get_or_error
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)
CONFIGURABLE_DISK_SIZE = Range[Memory](
    min=Memory.parse("40GB"),  # min for the ubuntu24.04-cuda13.0 image
    max=Memory.parse("8192GB"),  # max for the NETWORK_SSD disk type
)
RESOURCE_ADVICE_CACHE_TTL = 600
"""Seconds to cache tenant advice across offer refreshes; matches AWS's quota cache."""
WAIT_FOR_PRICING_POLICY_TIMEOUT = 30
WAIT_FOR_PRICING_POLICY_UPDATE_INTERVAL = 1
WAIT_FOR_INSTANCE_TIMEOUT = 30
WAIT_FOR_INSTANCE_UPDATE_INTERVAL = 2.5
DOCKER_DAEMON_CONFIG = {
    "runtimes": {"nvidia": {"args": [], "path": "nvidia-container-runtime"}},
    # Workaround for https://github.com/NVIDIA/nvidia-container-toolkit/issues/48
    "exec-opts": ["native.cgroupdriver=cgroupfs"],
}
SETUP_COMMANDS = [
    'sed -i "s/.*AllowTcpForwarding.*/AllowTcpForwarding yes/g" /etc/ssh/sshd_config',
    "service ssh restart",
    f"echo {shlex.quote(json.dumps(DOCKER_DAEMON_CONFIG))} > /etc/docker/daemon.json",
    "service docker restart",
]
SUPPORTED_PLATFORMS = [
    "gpu-h100-sxm",
    "gpu-h200-sxm",
    "gpu-b200-sxm",
    "gpu-b200-sxm-a",
    "gpu-b300-sxm",
    "gpu-l40s-a",
    "gpu-l40s-d",
    "gpu-rtx6000",
    "gpu-rtx6000-a",
    "cpu-d3",
    "cpu-e2",
]
PROVIDER_NAME_LABEL_KEY = "dstack_provider_name"
"""
The label that groups resources created by one `create_instance()` call for orphan cleanup.
Its value is the provider resource name that dstack generated for the call and that
the boot disk and the instance share. Unlike the name itself, it survives
renaming the resource.
"""
PRICING_POLICY_NAME_PREFIX = "dstack-spot"
"""
The name prefix of pricing policies that spot instances share. Their names have no
`provider_ref`, so orphan cleanup ignores them.
"""
UNUSED_PRICING_POLICY_MIN_AGE = timedelta(hours=1)
"""
How long a pricing policy is kept after its creation even if no instance references it.
Instances are launched with different max prices, and a policy is not referenced until
its instance is created, so a launch that creates a policy would delete the policy
another launch still needs.
"""
SPOT_PRICE_STEP = timedelta(minutes=15)
"""
Nebius's price history has one price for each quarter of an hour.
"""
SPOT_PRICE_REQUEST_PERIOD = timedelta(days=7)
"""
Nebius returns the spot prices of at most 7 days per request.
"""
SPOT_PRICE_HISTORY_PERIOD = timedelta(days=30) - timedelta(hours=1)
"""
Nebius keeps the spot prices of the last 30 days and rejects a request that starts earlier.
An hour less, so that a request stays within them.
"""


class NebiusCompute(
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithMultinodeSupport,
    ComputeWithPlacementGroupSupport,
    ComputeWithResourceListingSupport,
    ComputeWithSpotPriceHistorySupport,
    Compute,
):
    def __init__(
        self, config: NebiusConfig, resource_advice_cache: Optional[ComputeTTLCache] = None
    ):
        super().__init__()
        self.config = config
        self._subnet_id_cache: dict[str, str] = {}
        if resource_advice_cache is None:
            resource_advice_cache = ComputeTTLCache(
                cache=TTLCache(maxsize=1, ttl=RESOURCE_ADVICE_CACHE_TTL)
            )
        self._resource_advice_cache = resource_advice_cache

    @cached_property
    def _sdk(self) -> SDK:
        assert isinstance(self.config.creds, NebiusServiceAccountCreds)
        return resources.make_sdk(self.config.creds)

    def close(self) -> None:
        # `_sdk` is created on first use. Close only an existing SDK and only once
        if "_sdk" in self.__dict__:
            sdk = self._sdk
            del self._sdk
            resources.close_sdk(sdk)

    @cached_property
    def _tenant_id(self) -> str:
        return resources.get_tenant_id(self._sdk)

    @cached_property
    def _region_to_project_id(self) -> dict[str, str]:
        return resources.get_region_to_project_id_map(
            self._sdk,
            configured_regions=self.config.regions,
            configured_project_ids=self.config.projects,
            tenant_id=self._tenant_id,
        )

    def _get_subnet_id(self, region: str) -> str:
        if region not in self._subnet_id_cache:
            self._subnet_id_cache[region] = resources.get_default_subnet(
                self._sdk, self._region_to_project_id[region]
            ).metadata.id
        return self._subnet_id_cache[region]

    def get_all_offers_with_availability(
        self, unallocated_resources: bool
    ) -> List[InstanceOfferWithAvailability]:
        offers = get_catalog_offers(
            backend=BackendType.NEBIUS,
            locations=list(self._region_to_project_id),
            extra_filter=_supported_instances,
        )
        # Capacity Advisor batches GPU advice; prices stay in the offline catalog.
        advice_by_offer: dict[tuple[str, str, bool], dict[str, InstanceAvailability]] = (
            defaultdict(dict)
        )
        if self.config.capacity_advisor and any(offer.instance.resources.gpus for offer in offers):
            try:
                advice = self._get_resource_advice()
            except Exception:
                # Missing permissions or a Capacity Advisor outage must not hide catalog offers.
                logger.warning("Failed to get Nebius capacity advice", exc_info=True)
            else:
                for item in advice:
                    instance = item.spec.compute_instance
                    if instance is None:
                        continue
                    name = f"{instance.platform} {instance.preset.name}"
                    # AUTO reservation policy can use reserved capacity before the shared pool.
                    # Advice is tenant-wide; project reservation limits remain unchecked, so
                    # reserved capacity keeps offers eligible as UNKNOWN, not AVAILABLE.
                    reserved = _get_capacity_availability(item.status.reserved)
                    if reserved == InstanceAvailability.AVAILABLE:
                        reserved = InstanceAvailability.UNKNOWN
                    on_demand = _get_best_availability(
                        (_get_capacity_availability(item.status.on_demand), reserved)
                    )
                    for spot, availability in (
                        (False, on_demand),
                        (True, _get_capacity_availability(item.status.preemptible)),
                    ):
                        key = (item.spec.region, name, spot)
                        advice_by_offer[key][item.spec.fabric] = availability
        return [
            _apply_resource_advice(
                offer,
                advice_by_offer.get(
                    (offer.region, offer.instance.name, offer.instance.resources.spot), {}
                ),
            )
            for offer in offers
        ]

    def _get_resource_advice_key(self) -> tuple:
        return hashkey(
            self._tenant_id,
            self.config.creds.service_account_id,
            self.config.creds.public_key_id,
        )

    @cachedmethod(
        cache=lambda self: self._resource_advice_cache.cache,
        key=_get_resource_advice_key,
        lock=lambda self: self._resource_advice_cache.lock,
    )
    def _get_resource_advice(self) -> list[ResourceAdvice]:
        """Return advice for offer collection; fetch on cache miss and propagate API errors."""
        return resources.list_resource_advice(self._sdk, self._tenant_id)

    def get_offer_disk_size_range(
        self, offer: InstanceOfferWithAvailability
    ) -> Optional[Range[Memory]]:
        return CONFIGURABLE_DISK_SIZE

    def create_instance(
        self,
        instance_offer: InstanceOfferWithAvailability,
        instance_config: InstanceConfiguration,
        placement_group: Optional[PlacementGroup],
    ) -> JobProvisioningData:
        # NOTE: This method can block for a long time as it waits for the instance to enter
        # the STARTING state. This has to be done in create_instance so that we can handle quota
        # and availability errors that may occur even after creating an instance.
        # The boot disk and the instance share this name.
        instance_name = generate_unique_instance_name(instance_config, with_provider_ref=True)
        platform, preset = instance_offer.instance.name.split()
        project_id = self._region_to_project_id[instance_offer.region]
        offer_backend_data = validate_extra_ignore(
            NebiusOfferBackendData, instance_offer.backend_data
        )
        cluster_id = None
        if placement_group:
            assert placement_group.provisioning_data is not None
            backend_data = NebiusPlacementGroupBackendData.load(
                placement_group.provisioning_data.backend_data
            )
            if backend_data.cluster is not None:
                cluster_id = backend_data.cluster.id

        labels = {
            "owner": "dstack",
            "dstack_project": instance_config.project_name.lower(),
            "dstack_name": instance_config.instance_name,
            "dstack_user": instance_config.user.lower(),
        }
        labels = merge_tags(
            base_tags=labels,
            backend_tags=self.config.tags,
            resource_tags=instance_config.tags,
        )
        labels = resources.filter_invalid_labels(labels)
        if instance_config.provider_ref is not None:
            labels[PROVIDER_REF_TAG_KEY] = instance_config.provider_ref
            labels[PROVIDER_NAME_LABEL_KEY] = instance_name
        pricing_policy_id = None
        max_price = None
        if (
            instance_offer.instance.resources.spot
            and not offer_backend_data.is_preemptible_flat_rate
            and instance_config.max_price is not None
        ):
            pricing_policy_max_price = _get_pricing_policy_max_price(
                instance_offer, instance_config.max_price
            )
            pricing_policy_id = _get_or_create_pricing_policy(
                self._sdk,
                project_id=project_id,
                platform=platform,
                # Nebius stops the instance when the spot price grows above the max price
                max_price=pricing_policy_max_price,
            )
            max_price = float(
                pricing_policy_max_price * _get_pricing_policy_price_units(instance_offer)
            )
        create_instance_op = resources.create_instance(
            sdk=self._sdk,
            name=instance_name,
            project_id=project_id,
            user_data=get_user_data(
                instance_config.get_public_keys(),
                backend_specific_commands=SETUP_COMMANDS,
            ),
            platform=platform,
            preset=preset,
            cluster_id=cluster_id,
            disk_size_mib=instance_offer.instance.resources.disk.size_mib,
            image_family="ubuntu24.04-cuda13.0",
            subnet_id=self._get_subnet_id(instance_offer.region),
            preemptible=instance_offer.instance.resources.spot,
            pricing_policy_id=pricing_policy_id,
            labels=labels,
        )
        try:
            _wait_for_instance(self._sdk, create_instance_op)
        except BaseException:
            # Nebius deletes the boot disk with the instance. If the request fails, the instance
            # carries provider_ref in labels and is handled by orphan cleanup.
            try:
                with resources.ignore_errors([StatusCode.NOT_FOUND]):
                    resources.delete_instance(self._sdk, create_instance_op.resource_id)
            except Exception as e:
                logger.exception(
                    "Could not delete instance %s: %s", create_instance_op.resource_id, e
                )
            raise
        return JobProvisioningData(
            backend=instance_offer.backend,
            instance_type=instance_offer.instance,
            instance_id=create_instance_op.resource_id,
            hostname=None,
            region=instance_offer.region,
            price=instance_offer.price,
            max_price=max_price,
            ssh_port=22,
            username="ubuntu",
            dockerized=True,
            backend_data=NebiusInstanceBackendData(
                create_operation_id=create_instance_op.id,
                is_preemptible_flat_rate=offer_backend_data.is_preemptible_flat_rate,
            ).model_dump_json(),
        )

    def update_provisioning_data(
        self, provisioning_data, project_ssh_public_key, project_ssh_private_key
    ):
        instance = resources.get_instance(self._sdk, provisioning_data.instance_id)
        state = instance.status.state
        # A new instance is `STOPPED` before it starts, with `reconciling` set. `STOPPED`
        # is final once Nebius has no operation left to run on the instance.
        is_stopped = (
            state == InstanceStatus.InstanceState.STOPPED and not instance.status.reconciling
        )
        if is_stopped or state in [
            InstanceStatus.InstanceState.DELETING,
            InstanceStatus.InstanceState.ERROR,
        ]:
            backend_data = NebiusInstanceBackendData.load(provisioning_data.backend_data)
            raise _get_instance_start_error(self._sdk, instance, backend_data.create_operation_id)
        # Nebius assigns addresses to an instance that is still starting, and this method
        # is no longer called once the hostname is set. So the hostname is set only when
        # the instance is running. Otherwise, a failed start would go unnoticed.
        if state != InstanceStatus.InstanceState.RUNNING:
            return
        if not instance.status.network_interfaces:
            return
        interface = instance.status.network_interfaces[0]
        provisioning_data.hostname, _ = interface.public_ip_address.address.split("/")
        provisioning_data.internal_ip, _ = interface.ip_address.address.split("/")
        boot_disk_id = _get_managed_boot_disk_id(instance)
        if boot_disk_id is not None:
            backend_data = NebiusInstanceBackendData.load(provisioning_data.backend_data)
            backend_data.boot_disk_id = boot_disk_id
            provisioning_data.backend_data = backend_data.model_dump_json()

    def terminate_instance(
        self, instance_id: str, region: str, backend_data: Optional[str] = None
    ):
        backend_data_parsed = NebiusInstanceBackendData.load(backend_data)
        _delete_resources(
            self._sdk,
            instance_id=instance_id,
            disk_id=backend_data_parsed.boot_disk_id,
            pricing_policy_id=backend_data_parsed.pricing_policy_id,
        )

    def list_resource_groups(self) -> ResourceListing:
        listing = ResourceListing(resource_groups=[])
        for region, project_id in self._region_to_project_id.items():
            try:
                listing.resource_groups.extend(
                    _list_resource_groups(self._sdk, region=region, project_id=project_id)
                )
            except RequestError as e:
                listing.failures.append(
                    ResourceListingFailure(
                        backend=BackendType.NEBIUS, region=region, message=str(e)
                    )
                )
        if len(listing.failures) == len(self._region_to_project_id):
            raise ComputeError(f"Failed to list resources in all regions: {listing.failures}")
        return listing

    def delete_resource_group(self, group: ListedResourceGroup) -> None:
        backend_data = validate_json_extra_ignore(
            NebiusResourceGroupBackendData, get_or_error(group.backend_data)
        )
        try:
            _delete_resources(
                self._sdk,
                instance_id=backend_data.instance_id,
                disk_id=backend_data.disk_id,
                pricing_policy_id=backend_data.pricing_policy_id,
            )
        except RequestError as e:
            raise ComputeError(f"Failed to delete resource group {group.provider_ref}: {e}") from e

    def get_spot_price_history(
        self, periods: list[SpotInstancePeriod]
    ) -> list[Optional[list[SpotPrice]]]:
        if len(periods) == 0:
            return []
        history_start_time = _get_quarter_start(get_current_datetime() - SPOT_PRICE_HISTORY_PERIOD)
        start_time = max(
            _get_quarter_start(min(period.start for period in periods)), history_start_time
        )
        end_time = _get_quarter_end(max(period.end for period in periods))
        try:
            platform_spot_prices = _get_platform_spot_prices(self._sdk, start_time, end_time)
        except RequestError as e:
            logger.warning("Failed to get spot prices: %s", e)
            return [None for _ in periods]
        return [
            _get_instance_spot_prices(period, platform_spot_prices, history_start_time)
            for period in periods
        ]

    def create_placement_group(
        self,
        placement_group: PlacementGroup,
        master_instance_offer: InstanceOffer,
    ) -> PlacementGroupProvisioningData:
        assert placement_group.configuration.placement_strategy == PlacementStrategy.CLUSTER
        master_instance_offer_backend_data = validate_extra_ignore(
            NebiusOfferBackendData, master_instance_offer.backend_data
        )
        fabrics = self._get_eligible_fabrics(master_instance_offer_backend_data)
        if master_instance_offer_backend_data.fabrics and not fabrics:
            raise NoCapacityError("No eligible InfiniBand fabrics for the instance offer")
        placement_group_backend_data = NebiusPlacementGroupBackendData(cluster=None)
        # Only create a Nebius cluster if the instance supports it.
        # For other instances, return dummy PlacementGroupProvisioningData.
        if fabrics:
            fabric = random.choice(list(fabrics))
            op = resources.create_cluster(
                self._sdk,
                name=placement_group.name,
                project_id=self._region_to_project_id[placement_group.configuration.region],
                fabric=fabric,
            )
            placement_group_backend_data.cluster = NebiusClusterBackendData(
                id=op.resource_id,
                fabric=fabric,
            )
        return PlacementGroupProvisioningData(
            backend=BackendType.NEBIUS,
            backend_data=placement_group_backend_data.model_dump_json(),
        )

    def delete_placement_group(self, placement_group: PlacementGroup) -> None:
        assert placement_group.provisioning_data is not None
        backend_data = NebiusPlacementGroupBackendData.load(
            placement_group.provisioning_data.backend_data
        )
        if backend_data.cluster is not None:
            with resources.ignore_errors([StatusCode.NOT_FOUND]):
                resources.delete_cluster(self._sdk, backend_data.cluster.id)

    def is_suitable_placement_group(
        self,
        placement_group: PlacementGroup,
        instance_offer: InstanceOffer,
    ) -> bool:
        if placement_group.configuration.region != instance_offer.region:
            return False
        assert placement_group.provisioning_data is not None
        placement_group_backend_data = NebiusPlacementGroupBackendData.load(
            placement_group.provisioning_data.backend_data
        )
        instance_offer_backend_data = validate_extra_ignore(
            NebiusOfferBackendData, instance_offer.backend_data
        )
        return (
            placement_group_backend_data.cluster is None
            or placement_group_backend_data.cluster.fabric
            in self._get_eligible_fabrics(instance_offer_backend_data)
        )

    def _get_eligible_fabrics(self, data: NebiusOfferBackendData) -> set[str]:
        """Return compatible, allowed cluster fabrics, applying capacity advice when enabled."""
        return {
            fabric
            for fabric in data.fabrics
            if (self.config.fabrics is None or fabric in self.config.fabrics)
            and (
                not self.config.capacity_advisor
                or data.fabric_availability.get(
                    fabric, InstanceAvailability.UNKNOWN
                ).is_available()
            )
        }


class NebiusInstanceBackendData(CoreModel):
    boot_disk_id: Optional[str] = None
    """Nebius deletes a managed boot disk with its instance and reports the disk's ID only
    once the instance is running. The ID is stored then because earlier versions require it
    to terminate an instance. They find the disk already gone."""
    pricing_policy_id: Optional[str] = None
    """Set only for instances created before spot instances started to share pricing policies."""
    create_operation_id: Optional[str] = None
    """The create instance operation. If the instance fails to start, the operation
    tells whether Nebius had no capacity."""
    is_preemptible_flat_rate: bool = False
    """`NebiusOfferBackendData.is_preemptible_flat_rate` of the instance's offer.
    Not set for instances created before the spot price history was added."""

    @classmethod
    def load(cls, raw: Optional[str]) -> "NebiusInstanceBackendData":
        assert raw is not None
        return validate_json_extra_ignore(cls, raw)


class NebiusResourceGroupBackendData(CoreModel):
    instance_id: Optional[str] = None
    """The group's instance. It's set without `ListedResourceGroup.primary_id`
    if the instance is being deleted."""
    disk_id: Optional[str] = None
    pricing_policy_id: Optional[str] = None


class NebiusClusterBackendData(CoreModel):
    id: str
    fabric: str


class NebiusPlacementGroupBackendData(CoreModel):
    cluster: Optional[NebiusClusterBackendData] = None

    @classmethod
    def load(cls, raw: Optional[str]) -> "NebiusPlacementGroupBackendData":
        assert raw is not None
        return validate_json_extra_ignore(cls, raw)


def _get_capacity_availability(
    status: ResourceAdviceStatus.Availability,
) -> InstanceAvailability:
    """Convert fresh Nebius advice to offer status; stale or unknown data returns UNKNOWN."""
    if status.data_state != ResourceAdviceStatus.Availability.DataState.DATA_STATE_FRESH:
        return InstanceAvailability.UNKNOWN
    level = status.availability_level
    levels = ResourceAdviceStatus.Availability.AvailabilityLevel
    # Nebius defines LIMIT_REACHED as a customer quota or capacity-block limit.
    # `limit` is the maximum quota, not the remaining quota; zero `available` alone
    # does not mean quota exhaustion.
    if level == levels.AVAILABILITY_LEVEL_LIMIT_REACHED:
        return InstanceAvailability.NO_QUOTA
    if level not in (
        levels.AVAILABILITY_LEVEL_HIGH,
        levels.AVAILABILITY_LEVEL_MEDIUM,
        levels.AVAILABILITY_LEVEL_LOW,
    ):
        return InstanceAvailability.UNKNOWN
    if status.available > 0:
        return InstanceAvailability.AVAILABLE
    return InstanceAvailability.NOT_AVAILABLE


def _apply_resource_advice(
    offer: InstanceOffer,
    advice_by_fabric: dict[str, InstanceAvailability],
) -> InstanceOfferWithAvailability:
    """Set offer status across compatible fabrics; keep per-fabric advice for cluster placement."""
    availability = InstanceAvailability.UNKNOWN
    backend_data = offer.backend_data
    if offer.instance.resources.gpus:
        data = validate_extra_ignore(NebiusOfferBackendData, offer.backend_data)
        if data.fabrics:
            fabrics = data.fabrics
            fabric_availability = {
                f: advice_by_fabric.get(f, InstanceAvailability.UNKNOWN) for f in fabrics
            }
            availability = _get_best_availability(fabric_availability.values())
            backend_data = {
                **offer.backend_data,
                "fabric_availability": {
                    fabric: status.value for fabric, status in fabric_availability.items()
                },
            }
        else:
            # Presets without GPU clustering can use any fabric in the region.
            availability = _get_best_availability(advice_by_fabric.values())
    return offer.with_availability(availability=availability, backend_data=backend_data)


def _get_best_availability(availabilities: Iterable[InstanceAvailability]) -> InstanceAvailability:
    """Prefer AVAILABLE, UNKNOWN, NOT_AVAILABLE, then NO_QUOTA; no advice means UNKNOWN."""
    statuses = set(availabilities)
    # Report NO_QUOTA only when every allocation option explicitly reports a limit.
    for availability in (
        InstanceAvailability.AVAILABLE,
        InstanceAvailability.UNKNOWN,
        InstanceAvailability.NOT_AVAILABLE,
        InstanceAvailability.NO_QUOTA,
    ):
        if availability in statuses:
            return availability
    return InstanceAvailability.UNKNOWN


def _wait_for_instance(sdk: SDK, op: resources.NebiusOperation) -> None:
    start = time.monotonic()
    while True:
        if op.done() and not op.successful():
            message = f"Create instance operation failed. {resources.get_operation_error(op)}"
            if _is_resource_exhausted(op):
                raise NoCapacityError(message)
            raise ProvisioningError(message)
        instance = resources.get_instance(sdk, op.resource_id)
        if instance.status.state in [
            instance.status.InstanceState.STARTING,
            instance.status.InstanceState.RUNNING,
        ]:
            break
        if time.monotonic() - start > WAIT_FOR_INSTANCE_TIMEOUT:
            raise BackendError(
                f"Instance {instance.metadata.id} did not start booting in time."
                f" Status: {instance.status.state.name}"
            )
        logger.debug(
            "Waiting for instance %s. Status: %s. Operation status: %s",
            instance.metadata.name,
            instance.status.state.name,
            op.status(),
        )
        time.sleep(WAIT_FOR_INSTANCE_UPDATE_INTERVAL)
        op.sync_update(
            per_retry_timeout=resources.REQUEST_TIMEOUT,
            auth_options=resources.REQUEST_AUTH_OPTIONS,
        )


def _get_managed_boot_disk_id(instance: Instance) -> Optional[str]:
    for disk_attachment in instance.status.disk_attachments:
        if disk_attachment.is_managed:
            return disk_attachment.id
    return None


def _get_instance_start_error(
    sdk: SDK, instance: Instance, create_operation_id: Optional[str]
) -> ComputeError:
    """
    Returns `NoCapacityError` if the instance failed to start because Nebius had no capacity
    or the spot price rose above the max price of the instance's pricing policy.
    Nebius can accept a request, start the instance, and stop it later.
    """
    message = f"Instance failed to start. Instance state: {instance.status.state.name}"
    if create_operation_id is None:
        return ProvisioningError(message)
    try:
        op = resources.get_instance_operation(sdk, create_operation_id)
    except RequestError as e:
        logger.warning("Could not get create instance operation %s: %s", create_operation_id, e)
        return ProvisioningError(message)
    if op.done() and not op.successful():
        message = f"{message}. {resources.get_operation_error(op)}"
        if _is_resource_exhausted(op) or _is_spot_price_above_max_price(sdk, instance):
            return NoCapacityError(message)
    return ProvisioningError(message)


def _is_resource_exhausted(op: resources.NebiusOperation) -> bool:
    status = op.status()
    return status is not None and status.code == StatusCode.RESOURCE_EXHAUSTED


def _is_spot_price_above_max_price(sdk: SDK, instance: Instance) -> bool:
    # Nebius stops such an instance and fails its create operation with `INTERNAL`,
    # so the reason is read from the instance's pricing policy
    if instance.spec.spot_pricing_policy is None:
        return False
    try:
        pricing_policy = resources.get_pricing_policy(sdk, instance.spec.spot_pricing_policy.id)
    except RequestError as e:
        logger.warning("Could not get pricing policy of instance %s: %s", instance.metadata.id, e)
        return False
    return _is_scheduling_blocked(pricing_policy)


def _is_scheduling_blocked(pricing_policy: PricingPolicy) -> bool:
    return (
        pricing_policy.status.scheduling_state
        == PricingPolicyStatus.SchedulingState.SCHEDULING_STATE_BLOCKED
    )


def _get_or_create_pricing_policy(
    sdk: SDK, project_id: str, platform: str, max_price: Decimal
) -> str:
    """
    Returns the ID of the project's active pricing policy for the platform and `max_price`.
    Spot instances launched with the same max price share one policy. Creates the policy
    if it doesn't exist and waits until it's active.
    """
    name = _get_pricing_policy_name(platform, max_price)
    try:
        pricing_policy = resources.get_pricing_policy_by_name(sdk, project_id, name)
    except RequestError as e:
        if e.status.code != StatusCode.NOT_FOUND:
            raise
        try:
            op = resources.create_pricing_policy(
                sdk=sdk,
                name=name,
                project_id=project_id,
                platform=platform,
                max_price=str(max_price),
            )
        except RequestError as e:
            # Another `create_instance()` call created the policy concurrently
            if e.status.code != StatusCode.ALREADY_EXISTS:
                raise
            pricing_policy = resources.get_pricing_policy_by_name(sdk, project_id, name)
        else:
            _delete_unused_pricing_policies(sdk, project_id, platform, keep_name=name)
            pricing_policy = resources.get_pricing_policy(sdk, op.resource_id)
    pricing_policy = _wait_for_pricing_policy(sdk, pricing_policy)
    if not _is_shared_pricing_policy(pricing_policy, platform):
        # The max price keeps the spot price from growing above the instance's `max_price`
        raise BackendError(
            f"Pricing policy {name} was changed: its platform or max price doesn't match its name"
        )
    if _is_scheduling_blocked(pricing_policy):
        raise NoCapacityError(
            f"The spot price is above the max price of pricing policy {pricing_policy.metadata.id}"
        )
    return pricing_policy.metadata.id


def _wait_for_pricing_policy(sdk: SDK, pricing_policy: PricingPolicy) -> PricingPolicy:
    start = time.monotonic()
    while pricing_policy.status.state != PricingPolicyStatus.State.STATE_ACTIVE:
        if pricing_policy.status.state == PricingPolicyStatus.State.STATE_DELETING:
            raise BackendError(f"Pricing policy {pricing_policy.metadata.id} is being deleted")
        # The policy stays for the next `create_instance()` calls, so there is nothing to roll back
        if (
            time.monotonic() + WAIT_FOR_PRICING_POLICY_UPDATE_INTERVAL - start
            > WAIT_FOR_PRICING_POLICY_TIMEOUT
        ):
            raise BackendError(
                f"Pricing policy {pricing_policy.metadata.id} did not become active in time."
                f" State: {pricing_policy.status.state.name}"
            )
        logger.debug(
            "Waiting for pricing policy %s. State: %s",
            pricing_policy.metadata.id,
            pricing_policy.status.state.name,
        )
        time.sleep(WAIT_FOR_PRICING_POLICY_UPDATE_INTERVAL)
        pricing_policy = resources.get_pricing_policy(sdk, pricing_policy.metadata.id)
    return pricing_policy


def _delete_unused_pricing_policies(
    sdk: SDK, project_id: str, platform: str, keep_name: str
) -> None:
    """
    Deletes the platform's pricing policies of other max prices that no instance references.
    Each max price gets its own policy, so policies no longer in use are deleted
    when a policy of a new max price is created. Nebius refuses to delete
    a policy that an instance references. Policies younger than
    `UNUSED_PRICING_POLICY_MIN_AGE` are kept.
    """
    try:
        pricing_policies = resources.list_pricing_policies(sdk, project_id)
    except RequestError as e:
        logger.warning("Could not list pricing policies in %s: %s", project_id, e)
        return
    now = get_current_datetime()
    for pricing_policy in pricing_policies:
        name = pricing_policy.metadata.name
        if name == keep_name or not _is_shared_pricing_policy(pricing_policy, platform):
            continue
        if pricing_policy.status.state != PricingPolicyStatus.State.STATE_ACTIVE:
            continue
        created_at = pricing_policy.metadata.created_at
        if created_at is None or now - created_at < UNUSED_PRICING_POLICY_MIN_AGE:
            continue
        try:
            with resources.ignore_errors([StatusCode.NOT_FOUND, StatusCode.FAILED_PRECONDITION]):
                resources.delete_pricing_policy(sdk, pricing_policy.metadata.id)
        except RequestError as e:
            logger.warning("Could not delete pricing policy %s: %s", pricing_policy.metadata.id, e)


def _is_shared_pricing_policy(pricing_policy: PricingPolicy, platform: str) -> bool:
    """Checks that the name is the one `_get_pricing_policy_name()` gives for the policy's spec."""
    spec = pricing_policy.spec
    if spec.compute_instance_spec.v1 is None or spec.pricing.max_price_v1 is None:
        return False
    if spec.compute_instance_spec.v1.platform != platform:
        return False
    try:
        max_price = Decimal(spec.pricing.max_price_v1.max_price)
    except InvalidOperation:
        return False
    return pricing_policy.metadata.name == _get_pricing_policy_name(platform, max_price)


def _get_pricing_policy_name(platform: str, max_price: Decimal) -> str:
    # Names allow no dots. `max_price` always has 3 decimal places
    return f"{PRICING_POLICY_NAME_PREFIX}-{platform}-{max_price:.3f}".replace(".", "-")


def _delete_resources(
    sdk: SDK,
    instance_id: Optional[str],
    disk_id: Optional[str],
    pricing_policy_id: Optional[str],
) -> None:
    """
    Deletes the instance, then its boot disk and pricing policy.
    Raises `NotYetTerminated` until all resources are confirmed absent. Accepted deletion
    requests may still be running or fail later, so subsequent calls check the resources again.
    """
    if instance_id is not None:
        try:
            instance = resources.get_instance(sdk, instance_id)
        except RequestError as e:
            if e.status.code != StatusCode.NOT_FOUND:
                raise
            instance = None
        if instance is not None:
            if instance.status.state != InstanceStatus.InstanceState.DELETING:
                resources.delete_instance(sdk, instance_id)
                raise NotYetTerminated(
                    "Requested instance deletion."
                    " Will wait for deletion before deleting the boot disk."
                    f" Instance state was: {instance.status.state.name}"
                )
            raise NotYetTerminated(
                "Waiting for instance deletion before deleting the boot disk."
                f" Instance state: {instance.status.state.name}"
            )
    disk_deleted = disk_id is None or _delete_disk(sdk, disk_id)
    pricing_policy_deleted = pricing_policy_id is None or _delete_pricing_policy(
        sdk, pricing_policy_id
    )
    if not disk_deleted or not pricing_policy_deleted:
        raise NotYetTerminated("Waiting for boot disk and pricing policy deletion")


def _delete_disk(sdk: SDK, disk_id: str) -> bool:
    """Requests deletion if needed. Returns True only when the disk is absent."""
    try:
        disk = resources.get_disk(sdk, disk_id)
        if disk.status.state == DiskStatus.State.DELETING:
            return False
        resources.delete_disk(sdk, disk_id)
    except RequestError as e:
        if e.status.code == StatusCode.NOT_FOUND:
            return True
        raise
    return False


def _delete_pricing_policy(sdk: SDK, pricing_policy_id: str) -> bool:
    """Requests deletion when allowed. Returns True only when the policy is absent."""
    try:
        pricing_policy = resources.get_pricing_policy(sdk, pricing_policy_id)
        if pricing_policy.status.state in (
            PricingPolicyStatus.State.STATE_CREATING,
            PricingPolicyStatus.State.STATE_DELETING,
        ):
            return False
        resources.delete_pricing_policy(sdk, pricing_policy_id)
    except RequestError as e:
        if e.status.code == StatusCode.NOT_FOUND:
            return True
        raise
    return False


def _list_resource_groups(sdk: SDK, region: str, project_id: str) -> list[ListedResourceGroup]:
    """
    Lists the resources of `create_instance()` calls, grouped by the name they share.
    Resources being deleted remain in their groups until absent, so cleanup keeps checking
    them. A deleting instance is not a primary resource, but its id is kept to ensure that
    its disk and pricing policy are deleted only after it is gone.
    """
    # Disks and pricing policies are listed before instances. So the instance of a listed
    # disk or pricing policy is listed too unless it's gone or, for resources that older
    # versions created before their instance, created after the instances are listed.
    # The latter is a provisioning in progress, which the server skips.
    disks = resources.list_disks(sdk, project_id)
    pricing_policies = resources.list_pricing_policies(sdk, project_id)
    instances = resources.list_instances(sdk, project_id)

    collector = _ProvisioningAttemptCollector()
    for disk in disks:
        collector.add_disk(disk)
    for pricing_policy in pricing_policies:
        collector.add_pricing_policy(pricing_policy)
    for instance in instances:
        collector.add_instance(instance)

    resource_groups = []
    for attempt in collector.attempts():
        resource_group = _get_resource_group(attempt, region)
        if resource_group is not None:
            resource_groups.append(resource_group)
    return resource_groups


@dataclass
class _ProvisioningAttempt:
    """
    Resources created by one `create_instance()` call. Only an older version's call
    has a pricing policy: it created one per instance.
    """

    provider_ref: str
    instance: Optional[Instance] = None
    disk: Optional[Disk] = None
    pricing_policy: Optional[PricingPolicy] = None


class _ProvisioningAttemptCollector:
    """
    Groups resources into `create_instance()` calls by the name these resources share.
    Resources without a valid `provider_ref` are ignored. If labels were copied to another
    disk or instance, only the first one listed is kept in the attempt.
    """

    def __init__(self) -> None:
        self._attempts: dict[str, _ProvisioningAttempt] = {}

    def attempts(self) -> list[_ProvisioningAttempt]:
        return list(self._attempts.values())

    def add_disk(self, disk: Disk) -> None:
        attempt = self._get_or_add(disk.metadata, _get_attempt_key_from_labels(disk.metadata))
        if attempt is None:
            return
        if attempt.disk is not None:
            _log_duplicate_resource(disk.metadata, attempt.disk.metadata)
            return
        attempt.disk = disk

    def add_pricing_policy(self, pricing_policy: PricingPolicy) -> None:
        # Pricing policies don't keep labels. Their names are unique within the project,
        # so there are no duplicates. Pricing policies that spot instances share
        # have no `provider_ref` in their names and are skipped.
        attempt = self._get_or_add(
            pricing_policy.metadata, _get_attempt_key_from_name(pricing_policy.metadata)
        )
        if attempt is not None:
            attempt.pricing_policy = pricing_policy

    def add_instance(self, instance: Instance) -> None:
        attempt = self._get_or_add(
            instance.metadata, _get_attempt_key_from_labels(instance.metadata)
        )
        if attempt is None:
            return
        if attempt.instance is not None:
            _log_duplicate_resource(instance.metadata, attempt.instance.metadata)
            return
        attempt.instance = instance

    def _get_or_add(
        self, metadata: ResourceMetadata, key: Optional[tuple[str, str]]
    ) -> Optional[_ProvisioningAttempt]:
        if key is None:
            return None
        name, provider_ref = key
        attempt = self._attempts.setdefault(name, _ProvisioningAttempt(provider_ref=provider_ref))
        if attempt.provider_ref != provider_ref:
            logger.warning(
                "Skipping Nebius resource %s of %s with provider_ref %s, expected %s",
                metadata.id,
                name,
                provider_ref,
                attempt.provider_ref,
            )
            return None
        return attempt


def _log_duplicate_resource(metadata: ResourceMetadata, kept_metadata: ResourceMetadata) -> None:
    logger.warning(
        "Skipping Nebius resource %s labeled with the same %s as %s",
        metadata.id,
        PROVIDER_NAME_LABEL_KEY,
        kept_metadata.id,
    )


def _get_attempt_key_from_labels(metadata: ResourceMetadata) -> Optional[tuple[str, str]]:
    """
    Returns the attempt's name and `provider_ref` from the resource's labels,
    or `None` if the resource has no valid `provider_ref` label.
    """
    provider_ref = metadata.labels.get(PROVIDER_REF_TAG_KEY)
    if provider_ref is None:
        return None
    if not is_valid_provider_ref(provider_ref):
        logger.warning(
            "Skipping Nebius resource %s with invalid %s label value %r",
            metadata.id,
            PROVIDER_REF_TAG_KEY,
            provider_ref,
        )
        return None
    name = metadata.labels.get(PROVIDER_NAME_LABEL_KEY)
    if name is None:
        logger.warning(
            "Skipping Nebius resource %s with %s label but without %s label",
            metadata.id,
            PROVIDER_REF_TAG_KEY,
            PROVIDER_NAME_LABEL_KEY,
        )
        return None
    return name, provider_ref


def _get_attempt_key_from_name(metadata: ResourceMetadata) -> Optional[tuple[str, str]]:
    """
    Returns the attempt's name and `provider_ref` from the resource's name,
    or `None` if the name has no `provider_ref`.
    """
    provider_ref = parse_provider_ref_from_name(metadata.name)
    if provider_ref is None:
        return None
    return metadata.name, provider_ref


def _get_resource_group(
    attempt: _ProvisioningAttempt, region: str
) -> Optional[ListedResourceGroup]:
    instance = attempt.instance
    owner = None
    if instance is not None and instance.status.state != InstanceStatus.InstanceState.DELETING:
        owner = instance
    internal_resources = [r for r in (attempt.disk, attempt.pricing_policy) if r is not None]
    if instance is None and not internal_resources:
        return None
    descriptions = []
    if instance is not None:
        descriptions.append(
            f"instance {instance.metadata.id} ({instance.spec.resources.platform}"
            f" {instance.spec.resources.preset}, {instance.status.state.name})"
        )
    if attempt.disk is not None:
        descriptions.append(f"boot disk {attempt.disk.metadata.id}")
    if attempt.pricing_policy is not None:
        descriptions.append(f"pricing policy {attempt.pricing_policy.metadata.id}")
    if instance is not None:
        created_at = instance.metadata.created_at
    else:
        created_at = min(
            (r.metadata.created_at for r in internal_resources if r.metadata.created_at),
            default=None,
        )
    return ListedResourceGroup(
        backend=BackendType.NEBIUS,
        owner_type=OwnerType.INSTANCE,
        provider_ref=attempt.provider_ref,
        primary_id=owner.metadata.id if owner is not None else None,
        region=region,
        created_at=created_at,
        description=", ".join(descriptions),
        backend_data=NebiusResourceGroupBackendData(
            instance_id=instance.metadata.id if instance is not None else None,
            disk_id=attempt.disk.metadata.id if attempt.disk is not None else None,
            pricing_policy_id=(
                attempt.pricing_policy.metadata.id if attempt.pricing_policy is not None else None
            ),
        ).model_dump_json(),
    )


def _get_quarter_start(timestamp: datetime) -> datetime:
    return timestamp.replace(minute=timestamp.minute // 15 * 15, second=0, microsecond=0)


def _get_quarter_end(timestamp: datetime) -> datetime:
    quarter_start = _get_quarter_start(timestamp)
    return quarter_start if quarter_start == timestamp else quarter_start + SPOT_PRICE_STEP


def _get_platform_spot_prices(
    sdk: SDK, start_time: datetime, end_time: datetime
) -> dict[tuple[str, str], dict[datetime, float]]:
    """
    Returns the spot prices per GPU hour in effect at each quarter of an hour
    from `start_time` to `end_time`, by region and platform.
    """
    platform_spot_prices: dict[tuple[str, str], dict[datetime, float]] = defaultdict(dict)
    platform_sku_ids: dict[tuple[str, str], set[str]] = defaultdict(set)
    # A point's timestamp is the end of its step
    request_start_time = start_time - SPOT_PRICE_STEP
    while request_start_time < end_time:
        request_end_time = min(request_start_time + SPOT_PRICE_REQUEST_PERIOD, end_time)
        # A request returns the prices of all platforms in all regions
        for series in resources.list_spot_price_series(
            sdk, start_time=request_start_time, end_time=request_end_time
        ):
            platform = (series.region, series.compute_instance.platform)
            platform_sku_ids[platform].add(series.sku_id)
            for point in series.points:
                timestamp = get_or_error(point.timestamp).astimezone(timezone.utc)
                platform_spot_prices[platform][timestamp] = float(point.value)
        request_start_time = request_end_time
    for (region, platform), sku_ids in platform_sku_ids.items():
        if len(sku_ids) > 1:
            # Which of the series its instances are charged by is not known
            logger.warning(
                "Nebius returned %s spot price series of %s in %s", len(sku_ids), platform, region
            )
            platform_spot_prices.pop((region, platform), None)
    return dict(platform_spot_prices)


def _get_instance_spot_prices(
    period: SpotInstancePeriod,
    platform_spot_prices: dict[tuple[str, str], dict[datetime, float]],
    history_start_time: datetime,
) -> Optional[list[SpotPrice]]:
    """
    Returns the prices of the instance in `period`, or `None`
    if `platform_spot_prices` lack some of them. `platform_spot_prices` are the spot prices
    per GPU hour in effect at each quarter of an hour since `history_start_time`,
    by region and platform.

    Nebius charges a running instance a new spot price from the minute the price changes.
    The history has no such minute, only the price at each quarter of an hour, so the instance's
    time within a quarter is priced at the higher of the prices at the quarter's start and end.
    """
    provisioning_data = period.provisioning_data
    backend_data = NebiusInstanceBackendData.load(provisioning_data.backend_data)
    if backend_data.is_preemptible_flat_rate:
        return [SpotPrice(timestamp=period.start, price=provisioning_data.price)]
    platform, _ = provisioning_data.instance_type.name.split()
    spot_prices = platform_spot_prices.get((provisioning_data.region, platform), {})
    gpus = len(provisioning_data.instance_type.resources.gpus) or 1
    instance_spot_prices: list[SpotPrice] = []
    quarter_start = max(_get_quarter_start(period.start), history_start_time)
    while quarter_start < period.end:
        quarter_end = quarter_start + SPOT_PRICE_STEP
        if quarter_start not in spot_prices or quarter_end not in spot_prices:
            logger.warning(
                "Nebius returned no spot price of %s in %s at %s or %s",
                platform,
                provisioning_data.region,
                quarter_start,
                quarter_end,
            )
            return None
        prices = [spot_prices[quarter_start] * gpus, spot_prices[quarter_end] * gpus]
        price = max(prices)
        max_price = provisioning_data.max_price
        if max_price is not None and price > max_price:
            # Nebius stops the instance when the spot price grows above the max price,
            # so the instance was not charged the higher price
            price = min(prices)
        if len(instance_spot_prices) == 0 or instance_spot_prices[-1].price != price:
            instance_spot_prices.append(
                SpotPrice(timestamp=max(quarter_start, period.start), price=price)
            )
        quarter_start = quarter_end
    return instance_spot_prices


def _supported_instances(offer: InstanceOffer) -> bool:
    platform, _ = offer.instance.name.split()
    return platform in SUPPORTED_PLATFORMS


def _get_pricing_policy_max_price(offer: InstanceOffer, max_price: float) -> Decimal:
    """
    Returns the max price of a pricing policy that keeps the price per hour of an instance
    of `offer` within `max_price`.
    """
    # Pricing policies allow at most 3 decimal places. Round downward.
    price = Decimal(str(max_price)) / _get_pricing_policy_price_units(offer)
    return price.quantize(Decimal("0.001"), rounding=ROUND_FLOOR)


def _get_pricing_policy_price_units(offer: InstanceOffer) -> int:
    return len(offer.instance.resources.gpus) or 1
