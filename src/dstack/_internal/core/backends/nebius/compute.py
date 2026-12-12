import json
import random
import shlex
import time
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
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
from dstack._internal.utils.common import get_or_error
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)
CONFIGURABLE_DISK_SIZE = Range[Memory](
    min=Memory.parse("40GB"),  # min for the ubuntu24.04-cuda13.0 image
    max=Memory.parse("8192GB"),  # max for the NETWORK_SSD disk type
)
RESOURCE_ADVICE_CACHE_TTL = 600
"""Seconds to cache tenant advice across offer refreshes; matches AWS's quota cache."""
WAIT_FOR_DISK_TIMEOUT = 20
WAIT_FOR_PRICING_POLICY_TIMEOUT = 120
WAIT_FOR_INSTANCE_TIMEOUT = 30
WAIT_FOR_INSTANCE_UPDATE_INTERVAL = 2.5
DELETE_INSTANCE_TIMEOUT = 25
DELETE_PRICING_POLICY_TIMEOUT = 30
DELETE_PRICING_POLICY_RETRY_INTERVAL = 2.5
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
the disk, the pricing policy, and the instance share. Unlike the name itself, it survives
renaming the resource.
"""


class NebiusCompute(
    ComputeWithAllOffersCached,
    ComputeWithCreateInstanceSupport,
    ComputeWithPrivilegedSupport,
    ComputeWithInstanceVolumesSupport,
    ComputeWithMultinodeSupport,
    ComputeWithPlacementGroupSupport,
    ComputeWithResourceListingSupport,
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
        # NOTE: This method can block for a long time as it waits for the boot disk to be created
        # and the instance to enter the STARTING state. This has to be done in create_instance so
        # that we can handle quota and availability errors that may occur even after creating an
        # instance.
        # The disk, the pricing policy, and the instance share this name. Pricing policies
        # don't keep labels, so orphan cleanup finds them by `provider_ref` in the name.
        instance_name = generate_unique_instance_name(instance_config, with_provider_ref=True)
        platform, preset = instance_offer.instance.name.split()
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
        create_disk_op = resources.create_disk(
            sdk=self._sdk,
            name=instance_name,
            project_id=self._region_to_project_id[instance_offer.region],
            size_mib=instance_offer.instance.resources.disk.size_mib,
            image_family="ubuntu24.04-cuda13.0",
            labels=labels,
        )
        create_instance_op = None
        create_pricing_policy_op = None
        try:
            logger.debug("Blocking until disk %s is created", create_disk_op.resource_id)
            resources.wait_for_operation(create_disk_op, timeout=WAIT_FOR_DISK_TIMEOUT)
            if not create_disk_op.successful():
                raise ProvisioningError(
                    "Create disk operation failed."
                    f" {resources.get_operation_error(create_disk_op)}"
                )
            if (
                instance_offer.instance.resources.spot
                and not offer_backend_data.is_preemptible_flat_rate
            ):
                create_pricing_policy_op = resources.create_pricing_policy(
                    sdk=self._sdk,
                    name=instance_name,
                    project_id=self._region_to_project_id[instance_offer.region],
                    platform=platform,
                    # Prevent the spot price from growing above what dstack shows
                    max_price=str(_get_pricing_policy_max_price(instance_offer)),
                )
                logger.debug(
                    "Blocking until pricing policy %s is created",
                    create_pricing_policy_op.resource_id,
                )
                resources.wait_for_operation(
                    create_pricing_policy_op, timeout=WAIT_FOR_PRICING_POLICY_TIMEOUT
                )
                if not create_pricing_policy_op.successful():
                    raise ProvisioningError(
                        "Create pricing policy operation failed."
                        f" {resources.get_operation_error(create_pricing_policy_op)}"
                    )
            create_instance_op = resources.create_instance(
                sdk=self._sdk,
                name=instance_name,
                project_id=self._region_to_project_id[instance_offer.region],
                user_data=get_user_data(
                    instance_config.get_public_keys(),
                    backend_specific_commands=SETUP_COMMANDS,
                ),
                platform=platform,
                preset=preset,
                cluster_id=cluster_id,
                disk_id=create_disk_op.resource_id,
                subnet_id=self._get_subnet_id(instance_offer.region),
                preemptible=instance_offer.instance.resources.spot,
                pricing_policy_id=(
                    create_pricing_policy_op.resource_id
                    if create_pricing_policy_op is not None
                    else None
                ),
                labels=labels,
            )
            _wait_for_instance(self._sdk, create_instance_op)
        except BaseException:
            # Best-effort rollback. It may leave resources behind, e.g. the boot disk if
            # the instance is not deleted within DELETE_INSTANCE_TIMEOUT, or a pricing policy
            # still creating after DELETE_PRICING_POLICY_TIMEOUT. This is accepted:
            # leftovers carry provider_ref in labels or names and are handled by orphan cleanup.
            instance_deleted = True
            if create_instance_op is not None:
                instance_deleted = False
                try:
                    with resources.ignore_errors([StatusCode.NOT_FOUND]):
                        delete_instance_op = resources.delete_instance(
                            self._sdk, create_instance_op.resource_id
                        )
                        resources.wait_for_operation(
                            delete_instance_op, timeout=DELETE_INSTANCE_TIMEOUT
                        )
                        if not delete_instance_op.successful():
                            raise ComputeError(
                                "Delete instance operation failed."
                                f" {resources.get_operation_error(delete_instance_op)}"
                            )
                    instance_deleted = True
                except Exception as e:
                    logger.exception(
                        "Could not delete instance %s: %s", create_instance_op.resource_id, e
                    )
            try:
                with resources.ignore_errors([StatusCode.NOT_FOUND]):
                    resources.delete_disk(self._sdk, create_disk_op.resource_id)
            except Exception as e:
                logger.exception(
                    "Could not delete boot disk %s: %s", create_disk_op.resource_id, e
                )
            if create_pricing_policy_op is not None:
                try:
                    _delete_pricing_policy_on_rollback(
                        self._sdk,
                        create_pricing_policy_op,
                        timeout=DELETE_PRICING_POLICY_TIMEOUT if instance_deleted else 0,
                    )
                except Exception as e:
                    logger.exception(
                        "Could not delete pricing policy %s: %s",
                        create_pricing_policy_op.resource_id,
                        e,
                    )
            raise
        return JobProvisioningData(
            backend=instance_offer.backend,
            instance_type=instance_offer.instance,
            instance_id=create_instance_op.resource_id,
            hostname=None,
            region=instance_offer.region,
            price=instance_offer.price,
            ssh_port=22,
            username="ubuntu",
            dockerized=True,
            backend_data=NebiusInstanceBackendData(
                boot_disk_id=create_disk_op.resource_id,
                pricing_policy_id=(
                    create_pricing_policy_op.resource_id
                    if create_pricing_policy_op is not None
                    else None
                ),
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
            raise ProvisioningError(f"Instance failed to start. Instance state: {state.name}")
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
    boot_disk_id: str
    pricing_policy_id: str | None = None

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
    return offer.with_availability(
        availability=availability,
        price=_get_price_adjusted_for_pricing_policy(offer),
        backend_data=backend_data,
    )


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
            raise ProvisioningError(
                f"Create instance operation failed. {resources.get_operation_error(op)}"
            )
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


def _delete_pricing_policy_on_rollback(
    sdk: SDK, create_op: resources.NebiusOperation, timeout: float
) -> None:
    """
    Deletes a pricing policy created during a failed launch. Waits for creation to finish
    and retries while Nebius rejects deletion with FAILED_PRECONDITION (e.g. still CREATING).
    """
    deadline = time.monotonic() + timeout
    if not create_op.done():
        if timeout <= 0:
            logger.warning(
                "Pricing policy %s is still being created; leaving it for orphan cleanup",
                create_op.resource_id,
            )
            return
        try:
            resources.wait_for_operation(create_op, timeout=timeout)
        except TimeoutError:
            logger.warning(
                "Pricing policy %s is still being created; leaving it for orphan cleanup",
                create_op.resource_id,
            )
            return
    while True:
        try:
            with resources.ignore_errors([StatusCode.NOT_FOUND]):
                resources.delete_pricing_policy(sdk, create_op.resource_id)
            return
        except RequestError as e:
            if e.status.code != StatusCode.FAILED_PRECONDITION:
                raise
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                logger.warning(
                    "Pricing policy %s could not be deleted yet (%s);"
                    " leaving it for orphan cleanup",
                    create_op.resource_id,
                    e.status.message,
                )
                return
            time.sleep(min(DELETE_PRICING_POLICY_RETRY_INTERVAL, remaining))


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
    # Disks and pricing policies are created before their instance and deleted after it,
    # so listing them first ensures the instance of a listed disk or pricing policy
    # is listed too unless it's gone or created after the instances are listed.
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
    Resources created by one `create_instance()` call.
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
        # so there are no duplicates.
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


def _supported_instances(offer: InstanceOffer) -> bool:
    platform, _ = offer.instance.name.split()
    return platform in SUPPORTED_PLATFORMS


def _get_price_adjusted_for_pricing_policy(offer: InstanceOffer) -> float:
    if (
        not offer.instance.resources.spot
        or validate_extra_ignore(
            NebiusOfferBackendData, offer.backend_data
        ).is_preemptible_flat_rate
    ):
        return offer.price
    max_price = _get_pricing_policy_max_price(offer)
    return float(max_price * _get_pricing_policy_price_units(offer))


def _get_pricing_policy_max_price(offer: InstanceOffer) -> Decimal:
    # Pricing policies allow at most 3 decimal places. Round upward.
    price = Decimal(str(offer.price)) / _get_pricing_policy_price_units(offer)
    return price.quantize(Decimal("0.001"), rounding=ROUND_CEILING)


def _get_pricing_policy_price_units(offer: InstanceOffer) -> int:
    return len(offer.instance.resources.gpus) or 1
