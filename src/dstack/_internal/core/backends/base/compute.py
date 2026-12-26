import importlib.resources
import os
import random
import re
import shlex
import string
import threading
from abc import ABC, abstractmethod
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from enum import Enum
from functools import lru_cache
from pathlib import Path
from typing import Callable, ClassVar, Dict, List, Optional, Union

import git
import yaml
from cachetools import Cache, TTLCache, cachedmethod
from gpuhunt import CPUArchitecture

from dstack._internal import settings
from dstack._internal.core.backends.base.models import JobConfiguration
from dstack._internal.core.backends.base.offers import (
    OfferDiskFitter,
    OfferMatcher,
    OfferModifier,
)
from dstack._internal.core.consts import (
    DSTACK_RUNNER_HTTP_PORT,
    DSTACK_RUNNER_SSH_PORT,
    DSTACK_SHIM_HTTP_PORT,
)
from dstack._internal.core.models.backends.orphans import ListedResourceGroup, ResourceListing
from dstack._internal.core.models.backends.spot_prices import SpotInstancePeriod, SpotPrice
from dstack._internal.core.models.compute_groups import ComputeGroup, ComputeGroupProvisioningData
from dstack._internal.core.models.gateways import (
    GatewayLoadBalancerConfiguration,
    GatewayLoadBalancerData,
    GatewayReplicaConfiguration,
    GatewayReplicaProvisioningData,
)
from dstack._internal.core.models.instances import (
    InstanceConfiguration,
    InstanceOffer,
    InstanceOfferWithAvailability,
    SSHKey,
)
from dstack._internal.core.models.placement import PlacementGroup, PlacementGroupProvisioningData
from dstack._internal.core.models.resources import Memory, Range
from dstack._internal.core.models.runs import Job, JobProvisioningData, Requirements, Run
from dstack._internal.core.models.volumes import (
    Volume,
    VolumeAttachmentData,
    VolumeProvisioningData,
)
from dstack._internal.core.services import is_valid_dstack_resource_name
from dstack._internal.utils.http import HTTPClient
from dstack._internal.utils.logging import get_logger
from dstack._internal.utils.path import PathLike

logger = get_logger(__name__)

DSTACK_SHIM_BINARY_NAME = "dstack-shim"
DSTACK_SHIM_RESTART_INTERVAL_SECONDS = 3
DSTACK_RUNNER_BINARY_NAME = "dstack-runner"
DEFAULT_PRIVATE_SUBNETS = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
NVIDIA_GPUS_REQUIRING_PROPRIETARY_KERNEL_MODULES = frozenset(
    # All NVIDIA architectures prior to Turing do not support Open Kernel Modules and require
    # proprietary modules. This list is incomplete, update when necessary.
    [
        "v100",
        "p100",
        "p40",
        "p4",
        "m60",
        "m40",
        "m4",
        "k80",
        "k40",
        "k20",
    ]
)


class GoArchType(str, Enum):
    """
    A subset of GOARCH values
    """

    AMD64 = "amd64"
    ARM64 = "arm64"

    def to_cpu_architecture(self) -> CPUArchitecture:
        if self == self.AMD64:
            return CPUArchitecture.X86
        if self == self.ARM64:
            return CPUArchitecture.ARM
        assert False, self


@dataclass
class ComputeCache:
    cache: Cache
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class ComputeTTLCache:
    cache: TTLCache
    lock: threading.Lock = field(default_factory=threading.Lock)


class Compute(ABC):
    """
    A base class for all compute implementations with minimal features.
    If a compute supports additional features, it must also subclass `ComputeWith*` classes.
    """

    @abstractmethod
    def get_offers(
        self, requirements: Requirements, full_offers: bool, unallocated_resources: bool
    ) -> Iterator[InstanceOfferWithAvailability]:
        """
        Returns offers with availability matching `requirements`.
        If the provider is added to gpuhunt, typically gets offers using
        `base.offers.get_catalog_offers()` and extends them with availability info.
        It is called from async code in executor. It can block on call but not between yields.

        if `full_offers` set to `True`, the method should not adjust offer's resources according to
        `requirements`. For most backends, this flag has no meaning, as they work with predefined
        provider offers (even configurable disk size reflects the actual disk created once the
        instance is provisioned), but some backends such as Kubernetes and Slurm allocate flexible
        slices of instances (nodes) according to the requested resources; such Computes usually
        generate synthetic offers from discovered nodes on the fly; these synthetic offers should
        reflect either resources that would be allocated based on `requirements`
        (`full_offers=False`) or full allocatable node resources (`full_offers=True`).

        if `unallocated_resources` set to `True`, the method should exclude (subtract) already
        allocated resources from offer's resources. As with `full_offers`, this flag has no meaning
        for most backends and is intended for backends such as Kubernetes and Slurm where many jobs
        can coexist on a single node. With such backends, the method should return full allocatable
        node resources if `unallocated_resources=False` and only unallocated (available) resources
        if `unallocated_resources=True`.
        """
        pass

    @abstractmethod
    def run_job(
        self,
        run: Run,
        job: Job,
        instance_offer: InstanceOfferWithAvailability,
        project_name: str,
        project_ssh_public_key: str,
        project_ssh_private_key: str,
        volumes: List[Volume],
        placement_group: Optional[PlacementGroup],
        requirements: Requirements,
        extra_authorized_keys: list[str],
    ) -> JobProvisioningData:
        """
        Launches a new instance for the job. It should return `JobProvisioningData` ASAP.
        If required to wait to get the IP address or SSH port, return partially filled `JobProvisioningData`
        and implement `update_provisioning_data()`.

        `project_name`, `project_ssh_public_key`, and `project_ssh_private_key` belong to the
        project that will own the provisioned resources -- the project of the job's fleet. It
        differs from `run.project_name` if the fleet is imported from another project, so name
        and tag the resources using `project_name`, not `run.project_name`.

        `extra_authorized_keys` are the public keys to authorize on the job container in addition
        to `project_ssh_public_key`, as decided by the caller -- typically the user key, or
        nothing if the server does not let the user connect to the container directly. The project
        key is never among them, and the keys are not validated; pass them to
        `base.authorized_keys.build_authorized_keys()` to get the complete, validated list to
        authorize. Only Computes that add the keys themselves need this argument; VM-based
        (shim-based) Computes ignore it, as the server submits the keys to the shim once the
        instance is up.
        """
        pass

    @abstractmethod
    def terminate_instance(
        self,
        instance_id: str,
        region: str,
        backend_data: Optional[str] = None,
    ) -> None:
        """
        Terminates an instance by `instance_id`.
        If the instance does not exist, it should not raise errors but return silently.

        Should return ASAP. If required to wait for some operation, raise `NotYetTerminated`.
        In this case, the method will be called again after a few seconds.
        """
        pass

    def update_provisioning_data(
        self,
        provisioning_data: JobProvisioningData,
        project_ssh_public_key: str,
        project_ssh_private_key: str,
    ):
        """
        This method is called if `JobProvisioningData` returned from `run_job()`/`create_instance()`
        is not complete, e.g. missing `hostname` or `ssh_port`.
        It can be used if getting complete provisioning data takes a long of time.
        It should not wait but return immediately.
        Raise `NoCapacityError` for a confirmed capacity failure or `InstancePreemptedError`
        for a confirmed preemption so the server can apply the job's retry policy.
        Other terminal provisioning failures should raise `ProvisioningError`.
        """
        pass

    def close(self) -> None:
        """
        Releases resources that are not freed by garbage collection, e.g. SDK clients that run
        background threads. The compute must not be used after `close()`.
        It is called from async code in executor, so it can block. Must be idempotent.
        """
        pass


class ComputeWithAllOffersCached(ABC):
    """
    Provides common `get_offers()` implementation for backends
    whose offers do not depend on requirements.
    It caches all offers with availability and post-filters by requirements.
    """

    unallocated_resources_argument_has_effect: ClassVar[bool] = False
    """
    Set to `True` if `get_all_offers_with_availability()` produces different results based on
    the `unallocated_resources` value. Doubles the amount of cached data.
    """

    def __init__(self) -> None:
        super().__init__()
        self._offers_cache_lock = threading.Lock()
        self._offers_cache_execution_lock = threading.Lock()
        self._offers_cache = TTLCache(
            maxsize=(2 if self.unallocated_resources_argument_has_effect else 1),
            ttl=180,
        )

    @abstractmethod
    def get_all_offers_with_availability(
        self, unallocated_resources: bool
    ) -> List[InstanceOfferWithAvailability]:
        """
        Returns all backend offers with availability.

        See `Compute.get_offers()` for the `unallocated_resources` argument description.
        """
        pass

    def get_offers_modifiers(
        self, requirements: Requirements, full_offers: bool
    ) -> Iterable[OfferModifier]:
        """
        Returns functions that modify offers before they are filtered by requirements.
        A modifier function can return `None` to exclude the offer.
        E.g. can be used to fit node resources to the requested resources.
        A modifier must not modify the offer passed to it, since it is a cached offer.

        Modifiers run on every cached offer, so prefer `get_offer_disk_size_range()`
        and `get_offers_post_filter()` when they are enough.

        See `Compute.get_offers()` for the `full_offers` argument description.
        """
        return []

    def get_offer_disk_size_range(
        self, offer: InstanceOfferWithAvailability
    ) -> Optional[Range[Memory]]:
        """
        Returns disk sizes the offer can be provisioned with, or `None` if the offer's disk is fixed.
        `get_offers()` sets the offer's disk to the smallest size that satisfies requirements.
        """
        return None

    def get_offers_post_filter(
        self, requirements: Requirements
    ) -> Optional[Callable[[InstanceOfferWithAvailability], bool]]:
        """
        Returns a filter function to apply to offers based on requirements.
        This allows backends to implement custom post-filtering logic for specific requirements.
        """
        return None

    def get_offers(
        self, requirements: Requirements, full_offers: bool, unallocated_resources: bool
    ) -> Iterator[InstanceOfferWithAvailability]:
        with self._offers_cache_execution_lock:
            # Cache lock does not prevent concurrent execution.
            # We use a separate lock to avoid requesting offers in parallel, re-doing the work and hitting rate limits.
            cached_offers = self._get_all_offers_with_availability_cached(unallocated_resources)
        offers = self.__apply_modifiers(
            cached_offers, self.get_offers_modifiers(requirements, full_offers)
        )
        matcher = OfferMatcher(requirements, check_disk=False)
        offers = (o for o in offers if matcher.matches(o))
        offers = self.__fit_disk_size(offers, requirements)
        post_filter = self.get_offers_post_filter(requirements)
        if post_filter is not None:
            offers = (o for o in offers if post_filter(o))
        return offers

    def _get_all_offers_with_availability_cached_key(self, unallocated_resources: bool) -> int:
        if self.unallocated_resources_argument_has_effect:
            return hash(unallocated_resources)
        return hash(None)

    @cachedmethod(
        cache=lambda self: self._offers_cache,
        key=_get_all_offers_with_availability_cached_key,
        lock=lambda self: self._offers_cache_lock,
    )
    def _get_all_offers_with_availability_cached(
        self, unallocated_resources: bool
    ) -> List[InstanceOfferWithAvailability]:
        return self.get_all_offers_with_availability(unallocated_resources)

    @staticmethod
    def __apply_modifiers(
        offers: Iterable[InstanceOfferWithAvailability], modifiers: Iterable[OfferModifier]
    ) -> Iterator[InstanceOfferWithAvailability]:
        for offer in offers:
            for modifier in modifiers:
                offer = modifier(offer)
                if offer is None:
                    break
            else:
                yield offer

    def __fit_disk_size(
        self, offers: Iterable[InstanceOfferWithAvailability], requirements: Requirements
    ) -> Iterator[InstanceOfferWithAvailability]:
        disk_fitter = OfferDiskFitter(requirements)
        for offer in offers:
            fitted_offer = disk_fitter.fit(offer, self.get_offer_disk_size_range(offer))
            if fitted_offer is not None:
                yield fitted_offer


class ComputeWithFilteredOffersCached(ABC):
    """
    Provides common `get_offers()` implementation for backends
    whose offers depend on requirements.
    It caches offers using requirements as key.
    """

    full_offers_argument_has_effect: ClassVar[bool] = False
    """
    Set to `True` if `get_offers_by_requirements()` produces different results based on
    the `full_offers` value. Doubles the amount of cached data.
    """

    unallocated_resources_argument_has_effect: ClassVar[bool] = False
    """
    Set to `True` if `get_offers_by_requirements()` produces different results based on
    the `unallocated_resources` value. Doubles the amount of cached data.
    """

    def __init__(self) -> None:
        super().__init__()
        self._offers_cache_lock = threading.Lock()
        self._offers_cache = TTLCache(maxsize=10, ttl=180)

    @abstractmethod
    def get_offers_by_requirements(
        self,
        requirements: Requirements,
        full_offers: bool,
        unallocated_resources: bool,
    ) -> List[InstanceOfferWithAvailability]:
        """
        Returns backend offers with availability for requirements.

        The offers are matched against `requirements` with `OfferMatcher` afterwards, so this
        method may use `requirements` only to narrow down or shape the offers, e.g. to query
        the provider or to size offers.

        See `Compute.get_offers()` for the `full_offers` argument description.
        Set the class variable `full_offers_argument_has_effect` to `True` if the `full_offers`
        value has an effect on the offers produced by this method.

        See `Compute.get_offers()` for the `unallocated_resources` argument description.
        Set the class variable `unallocated_resources_argument_has_effect` to `True` if
        the `unallocated_resources` value has an effect on the offers produced by this method.
        """
        pass

    def get_offers(
        self, requirements: Requirements, full_offers: bool, unallocated_resources: bool
    ) -> Iterator[InstanceOfferWithAvailability]:
        offers = self._get_offers_cached(requirements, full_offers, unallocated_resources)
        matcher = OfferMatcher(requirements)
        return (o for o in offers if matcher.matches(o))

    def _get_offers_cached_key(
        self, requirements: Requirements, full_offers: bool, unallocated_resources: bool
    ) -> int:
        hash_items: list[Union[str, bool]] = []
        # Requirements is not hashable, so we use a hack to get arguments hash
        hash_items.append(requirements.model_dump_json())
        if self.full_offers_argument_has_effect:
            hash_items.append(full_offers)
        if self.unallocated_resources_argument_has_effect:
            hash_items.append(unallocated_resources)
        return hash(tuple(hash_items))

    @cachedmethod(
        cache=lambda self: self._offers_cache,
        key=_get_offers_cached_key,
        lock=lambda self: self._offers_cache_lock,
    )
    def _get_offers_cached(
        self, requirements: Requirements, full_offers: bool, unallocated_resources: bool
    ) -> List[InstanceOfferWithAvailability]:
        return self.get_offers_by_requirements(requirements, full_offers, unallocated_resources)


class ComputeWithCreateInstanceSupport(ABC):
    """
    Must be subclassed and implemented to support fleets (instance creation without running a job).
    Typically, a compute that runs VMs would implement it,
    and a compute that runs containers would not.
    """

    @abstractmethod
    def create_instance(
        self,
        instance_offer: InstanceOfferWithAvailability,
        instance_config: InstanceConfiguration,
        placement_group: Optional[PlacementGroup],
    ) -> JobProvisioningData:
        """
        Launches a new instance. It should return `JobProvisioningData` ASAP.
        If required to wait to get the IP address or SSH port, return partially filled `JobProvisioningData`
        and implement `update_provisioning_data()`.
        """
        pass

    def run_job(
        self,
        run: Run,
        job: Job,
        instance_offer: InstanceOfferWithAvailability,
        project_name: str,
        project_ssh_public_key: str,
        project_ssh_private_key: str,
        volumes: List[Volume],
        placement_group: Optional[PlacementGroup],
        requirements: Requirements,
        extra_authorized_keys: list[str],
    ) -> JobProvisioningData:
        """
        The default `run_job()` implementation for all backends that support `create_instance()`.
        Override only if custom `run_job()` behavior is required.

        `extra_authorized_keys` is ignored -- all such backends are VM-based, and the server
        submits the keys to the shim later, see `Compute.run_job()`.
        """
        instance_config = InstanceConfiguration(
            project_name=project_name,
            instance_name=get_job_instance_name(run, job),
            user=run.user,
            ssh_keys=[SSHKey(public=project_ssh_public_key.strip())],
            volumes=volumes,
            reservation=requirements.reservation,
            max_price=requirements.max_price,
            tags=run.run_spec.merged_profile.tags,
            provider_ref=get_job_provider_ref(job),
        )
        instance_offer = instance_offer.model_copy()
        self._restrict_instance_offer_az_to_volumes_az(instance_offer, volumes)
        return self.create_instance(
            instance_offer, instance_config, placement_group=placement_group
        )

    def _restrict_instance_offer_az_to_volumes_az(
        self,
        instance_offer: InstanceOfferWithAvailability,
        volumes: List[Volume],
    ):
        if len(volumes) == 0:
            return
        volume = volumes[0]
        if (
            volume.provisioning_data is not None
            and volume.provisioning_data.availability_zone is not None
        ):
            if instance_offer.availability_zones is None:
                instance_offer.availability_zones = [volume.provisioning_data.availability_zone]
            instance_offer.availability_zones = [
                z
                for z in instance_offer.availability_zones
                if z == volume.provisioning_data.availability_zone
            ]


class ComputeWithResourceListingSupport(ABC):
    """
    Implement this mixin for automatic cleanup of orphaned resources.
    """

    @abstractmethod
    def list_resource_groups(self) -> ResourceListing:
        """
        Lists all groups carrying a dstack `provider_ref` across the configured backend regions.

        Resources without `provider_ref` must be skipped. Resources whose `provider_ref`
        is present but unparsable must be skipped and logged as a warning with the resource id.
        Owner resources whose deletion is in progress (e.g. a VM that is shutting down)
        must be skipped, while their internal resources are listed as usual.

        Resources of a backend region are listed all or nothing: if any listing in a region
        fails, return no groups of the region and report it in `ResourceListing.failures`.
        Otherwise, `primary_id=None` may be reported for resources of a tracked owner
        whose owner resource was not listed, and they would be deleted.
        Internal resources that the backend lacks permissions to list may be skipped with
        a warning instead, if deleting their group deletes them anyway.
        Raise if nothing could be listed.
        """
        pass

    @abstractmethod
    def delete_resource_group(self, group: ListedResourceGroup) -> None:
        """
        Deletes everything in the group in the order the provider requires.
        Must be idempotent.

        If the deletion takes several steps, request the deletion of the owner resource first
        and raise `NotYetTerminated` instead of waiting, e.g. for the VM to be gone before
        its disk can be deleted. The server reports the owner resource as being deleted.
        Next cleanups list the remaining internal resources without the owner resource and
        call the method again until it returns.
        """
        pass


class ComputeWithGroupProvisioningSupport(ABC):
    @abstractmethod
    def run_jobs(
        self,
        run: Run,
        job_configurations: List[JobConfiguration],
        instance_offer: InstanceOfferWithAvailability,
        project_name: str,
        project_ssh_public_key: str,
        project_ssh_private_key: str,
        placement_group: Optional[PlacementGroup],
        requirements: Requirements,
        extra_authorized_keys: list[str],
    ) -> ComputeGroupProvisioningData:
        """
        Launches a compute group -- instances created all at once via the provider API -- running
        one job per instance. See `Compute.run_job()` for the arguments shared with it, including
        `extra_authorized_keys`.
        """
        pass

    @abstractmethod
    def terminate_compute_group(self, compute_group: ComputeGroup):
        pass


class ComputeWithPrivilegedSupport:
    """
    Must be subclassed to support runs with `privileged: true`.
    All VM-based Computes (that is, Computes that use the shim) should subclass this mixin.
    """

    pass


class ComputeWithInstanceVolumesSupport:
    """
    Must be subclassed to support runs with `/host/path:/container/path` volumes.
    All VM-based Computes (that is, Computes that use the shim) should subclass this mixin.
    """

    pass


class ComputeWithMultinodeSupport:
    """
    Must be subclassed to support multinode tasks and cluster fleets.
    Instances provisioned in the same project/region must be interconnected.
    """

    pass


class ComputeWithReservationSupport:
    """
    Must be subclassed to support provisioning from reservations.

    The following is expected from a backend that supports reservations:

    - `get_offers` respects `Requirements.reservation` if set, and only returns
      offers that can be provisioned in the configured reservation. It can
      adjust some offer properties such as `availability` and
      `availability_zones` if necessary.
    - `create_instance` respects `InstanceConfig.reservation` if set, and
      provisions the instance in the configured reservation.
    """

    pass


class ComputeWithSpotPriceHistorySupport(ABC):
    """
    Must be subclassed and implemented to get the prices that the provider charged
    spot instances after they had started. Without it, a spot instance is known
    only by the price of its offer.
    """

    @abstractmethod
    def get_spot_price_history(
        self, periods: list[SpotInstancePeriod]
    ) -> list[Optional[list[SpotPrice]]]:
        """
        Returns the prices of the spot instances in `periods`: one list per period,
        in the order of `periods`.

        A list has the prices the provider charged the instance between `start` and `end`,
        for the whole instance, ordered by `timestamp`. A price applies from its `timestamp`,
        or from `start` if the `timestamp` is earlier, until the next price, or until `end`.
        If the provider does not report the exact time of a price change, the higher price
        applies while it is not known which one was charged.
        If the provider no longer has the price at `start`, e.g. it keeps its history
        for a limited time, the first `timestamp` is later than `start`, or the list is empty.

        `None` instead of a list if the prices could not be read, e.g. a request has failed
        or the provider has not reported them yet. Log the reason and return the prices
        of the periods it does not affect. The caller reads the period again later.
        """
        pass


class ComputeWithPlacementGroupSupport(ABC):
    """
    Must be subclassed and implemented to support placement groups.
    """

    @abstractmethod
    def create_placement_group(
        self,
        placement_group: PlacementGroup,
        master_instance_offer: InstanceOffer,
    ) -> PlacementGroupProvisioningData:
        """
        Creates a placement group.

        Args:
            placement_group: details about the placement group to be created
            master_instance_offer: the first instance dstack will attempt to add
                                   to the placement group
        """
        pass

    @abstractmethod
    def delete_placement_group(
        self,
        placement_group: PlacementGroup,
    ):
        """
        Deletes a placement group.
        If the group does not exist, it should not raise errors but return silently.
        """
        pass

    @abstractmethod
    def is_suitable_placement_group(
        self,
        placement_group: PlacementGroup,
        instance_offer: InstanceOffer,
    ) -> bool:
        """
        Checks if the instance offer can be provisioned in the placement group.

        Should return immediately, without performing API calls.
        """
        pass

    def are_placement_groups_compatible_with_reservation(
        self,
        instance_offer: InstanceOffer,
        reservation: str,
    ) -> bool:
        """
        Whether a placement group can be used for an instance provisioned in the reservation.

        May perform API calls.

        Arguments:
            instance_offer: the offer to provision. Its backend matches the backend type of this
                compute, unless this compute is a proxy for other backends (dstack Sky)
            reservation: the reservation to provision the instance in
        """
        return True


class ComputeWithGatewaySupport(ABC):
    """
    Must be subclassed and implemented to support gateways.
    """

    @abstractmethod
    def create_gateway_replica(
        self,
        configuration: GatewayReplicaConfiguration,
        gateway_backend_data: Optional[str] = None,
    ) -> GatewayReplicaProvisioningData:
        """
        Creates a gateway replica instance.
        """
        pass

    @abstractmethod
    def terminate_gateway_replica(
        self,
        instance_id: str,
        configuration: GatewayReplicaConfiguration,
        backend_data: Optional[str] = None,
    ):
        """
        Terminates a gateway replica instance. Generally, it passes the call to
        `terminate_instance()`, but may perform additional work if necessary.
        """
        pass


class ComputeWithGatewayLoadBalancerSupport(ABC):
    """
    Must be subclassed and implemented to support gateways with a load balancer that fronts
    all replica instances.

    Backends implementing this mixin must also implement `ComputeWithGatewaySupport`.
    """

    @abstractmethod
    def create_gateway_load_balancer(
        self,
        configuration: GatewayLoadBalancerConfiguration,
    ) -> GatewayLoadBalancerData:
        """Creates the load balancer for a gateway."""
        pass

    @abstractmethod
    def terminate_gateway_load_balancer(
        self,
        configuration: GatewayLoadBalancerConfiguration,
        backend_data: Optional[str],
    ) -> None:
        """Deletes the load balancer."""
        pass

    @abstractmethod
    def register_gateway_replica_with_load_balancer(
        self,
        instance_id: str,
        configuration: GatewayLoadBalancerConfiguration,
        gateway_backend_data: Optional[str],
    ) -> None:
        """Registers a gateway replica instance as a target of the load balancer."""
        pass

    @abstractmethod
    def deregister_gateway_replica_from_load_balancer(
        self,
        instance_id: str,
        configuration: GatewayLoadBalancerConfiguration,
        gateway_backend_data: Optional[str],
    ) -> None:
        """Deregisters a gateway replica instance from the load balancer.

        If the replica is not registered, it should not raise errors but return silently.
        """
        pass


class ComputeWithPrivateGatewaySupport:
    """
    Must be subclassed to support private gateways.
    `create_gateway_replica()` must be able to create private gateways.
    """

    pass


class ComputeWithVolumeSupport(ABC):
    """
    Must be subclassed and implemented to support volumes.
    """

    @abstractmethod
    def register_volume(self, volume: Volume) -> VolumeProvisioningData:
        """
        Returns VolumeProvisioningData for an existing volume.
        Used to add external volumes to dstack.
        """
        pass

    @abstractmethod
    def create_volume(self, volume: Volume) -> VolumeProvisioningData:
        """
        Creates a new volume.
        """
        raise NotImplementedError()

    @abstractmethod
    def delete_volume(self, volume: Volume):
        """
        Deletes a volume.
        """
        raise NotImplementedError()

    def attach_volume(
        self, volume: Volume, provisioning_data: JobProvisioningData
    ) -> VolumeAttachmentData:
        """
        Attaches a volume to the instance.
        If the volume is not found, it should raise `ComputeError()`.
        Implement only if compute may return `VolumeProvisioningData.attachable`.
        Otherwise, volumes should be attached by `run_job()`.
        """
        raise NotImplementedError()

    def detach_volume(
        self, volume: Volume, provisioning_data: JobProvisioningData, force: bool = False
    ):
        """
        Detaches a volume from the instance.
        Implement only if compute may return `VolumeProvisioningData.detachable`.
        Otherwise, volumes should be detached on instance termination.
        """
        raise NotImplementedError()

    def is_volume_detached(self, volume: Volume, provisioning_data: JobProvisioningData) -> bool:
        """
        Checks if a volume was detached from the instance.
        If `detach_volume()` may fail to detach volume,
        this method should be overridden to check the volume status.
        The caller will trigger force detach if the volume gets stuck detaching.
        """
        return True


def get_dstack_working_dir(base_path: Optional[PathLike] = None) -> str:
    if base_path is None:
        base_path = "/root"
    return str(Path(base_path, ".dstack"))


def get_dstack_shim_binary_path(bin_path: Optional[PathLike] = None) -> str:
    if bin_path is None:
        bin_path = "/usr/local/bin"
    return str(Path(bin_path, DSTACK_SHIM_BINARY_NAME))


def get_dstack_runner_binary_path(bin_path: Optional[PathLike] = None) -> str:
    if bin_path is None:
        bin_path = "/usr/local/bin"
    return str(Path(bin_path, DSTACK_RUNNER_BINARY_NAME))


def get_job_instance_name(run: Run, job: Job) -> str:
    return job.job_spec.job_name


_DEFAULT_MAX_RESOURCE_NAME_LEN = 60
_CLOUD_RESOURCE_SUFFIX_LEN = 8


def generate_unique_instance_name(
    instance_configuration: InstanceConfiguration,
    max_length: int = _DEFAULT_MAX_RESOURCE_NAME_LEN,
    with_provider_ref: bool = False,
) -> str:
    """
    Generates a unique instance name valid across all backends.

    Backends that cannot set `PROVIDER_REF_TAG_KEY` on resources pass `with_provider_ref=True`
    to encode `provider_ref` in the name. See `generate_unique_backend_name()`.
    """
    return generate_unique_backend_name(
        resource_name=instance_configuration.instance_name,
        project_name=instance_configuration.project_name,
        max_length=max_length,
        provider_ref=instance_configuration.provider_ref if with_provider_ref else None,
    )


def generate_unique_instance_name_for_job(
    run: Run,
    job: Job,
    project_name: str,
    max_length: int = _DEFAULT_MAX_RESOURCE_NAME_LEN,
    with_provider_ref: bool = False,
) -> str:
    """
    Generates a unique instance name for a job valid across all backends.

    Backends that cannot set `PROVIDER_REF_TAG_KEY` on resources pass `with_provider_ref=True`
    to encode `provider_ref` in the name. See `generate_unique_backend_name()`.
    """
    return generate_unique_backend_name(
        resource_name=get_job_instance_name(run, job),
        project_name=project_name,
        max_length=max_length,
        provider_ref=get_job_provider_ref(job) if with_provider_ref else None,
    )


def generate_unique_gateway_instance_name(
    gateway_replica_configuration: GatewayReplicaConfiguration,
    max_length: int = _DEFAULT_MAX_RESOURCE_NAME_LEN,
) -> str:
    """
    Generates a unique gateway instance name valid across all backends.
    """
    return generate_unique_backend_name(
        resource_name=gateway_replica_configuration.instance_name,
        project_name=gateway_replica_configuration.project_name,
        max_length=max_length,
    )


def generate_unique_volume_name(
    volume: Volume,
    max_length: int = _DEFAULT_MAX_RESOURCE_NAME_LEN,
) -> str:
    """
    Generates a unique volume name valid across all backends.
    """
    return generate_unique_backend_name(
        resource_name=volume.name,
        project_name=volume.project_name,
        max_length=max_length,
    )


def generate_unique_placement_group_name(
    project_name: str,
    fleet_name: str,
    max_length: int = _DEFAULT_MAX_RESOURCE_NAME_LEN,
) -> str:
    """
    Generates a unique placement group name valid across all backends.
    """
    return generate_unique_backend_name(
        resource_name=fleet_name,
        project_name=project_name,
        max_length=max_length,
    )


def generate_unique_backend_name(
    resource_name: str,
    project_name: Optional[str],
    max_length: int,
    provider_ref: Optional[str] = None,
) -> str:
    """
    Generates a unique resource name valid across all backends.
    Backend resource names must be unique on every provisioning so that
    resource re-submission/re-creation doesn't lead to conflicts
    on backends that require unique names (e.g. Azure, GCP).

    If `provider_ref` is set, the name ends with `provider_ref` followed by fewer random
    characters, so that `parse_provider_ref_from_name()` can get it back. Only the prefix
    is truncated to fit `max_length`.
    """
    # resource_name is guaranteed to be valid in all backends
    prefix = f"dstack-{resource_name}"
    if project_name is not None and is_valid_dstack_resource_name(project_name):
        # project_name is not guaranteed to be valid in all backends,
        # so we add it only if it passes the validation
        prefix = f"dstack-{project_name}-{resource_name}"
    if provider_ref is None:
        return generate_unique_name(
            prefix=prefix,
            max_length=max_length,
        )
    return generate_unique_name(
        prefix=prefix,
        fixed_suffix=provider_ref,
        random_suffix_length=_PROVIDER_REF_NAME_RANDOM_SUFFIX_LEN,
        max_length=max_length,
    )


def generate_unique_short_backend_name() -> str:
    """
    Generates a unique 15-char resource name of the form "dstack-12345xyz".
    Can be used for resources that have a very small length limit like AWS LBs.
    """
    return generate_unique_name(prefix="dstack")


def generate_unique_name(
    *,
    prefix: Optional[str] = None,
    fixed_suffix: str = "",
    random_suffix_length: Optional[int] = None,
    max_length: Optional[int] = None,
) -> str:
    """
    Generates a name of the form `{prefix}-{fixed_suffix}{random_suffix}`,
    where `random_suffix` has `random_suffix_length` characters.
    Only the prefix is truncated to fit `max_length`.
    """
    if random_suffix_length is None:
        random_suffix_length = _CLOUD_RESOURCE_SUFFIX_LEN
    full_suffix_length = len(fixed_suffix) + random_suffix_length
    if max_length is not None:
        assert max_length >= full_suffix_length
        if prefix is not None:
            prefix_len = max_length - full_suffix_length - 1
            assert prefix_len > 0
            # Avoid a double hyphen if the prefix is cut right after a hyphen
            prefix = prefix[:prefix_len].rstrip("-")
    suffix = fixed_suffix + "".join(
        random.choice(string.ascii_lowercase + string.digits) for _ in range(random_suffix_length)
    )
    if prefix is None:
        return suffix
    return f"{prefix}-{suffix}"


PROVIDER_REF_LEN = 12

PROVIDER_REF_TAG_KEY = "dstack_provider_ref"
"""
The tag (label) key for `provider_ref` on backends that support tags.
Backends whose tag keys cannot contain `_` define their own key.
"""

_PROVIDER_REF_NAME_RANDOM_SUFFIX_LEN = 4
"""
Random characters after `provider_ref` in names. They keep names unique across provisioning
attempts with the same `provider_ref`.
"""

_PROVIDER_REF_REGEX = re.compile(rf"[0-9a-z]{{{PROVIDER_REF_LEN}}}")

_PROVIDER_REF_NAME_SUFFIX_REGEX = re.compile(
    rf"[0-9a-z]{{{PROVIDER_REF_LEN + _PROVIDER_REF_NAME_RANDOM_SUFFIX_LEN}}}"
)


def generate_provider_ref() -> str:
    """
    Generates a `provider_ref` that is set on provider resources for orphan cleanup.
    Uses lowercase letters and digits only, so it's valid in resource names and tags
    on all backends.
    """
    return "".join(
        random.choice(string.ascii_lowercase + string.digits) for _ in range(PROVIDER_REF_LEN)
    )


def is_valid_provider_ref(value: str) -> bool:
    """
    Checks a `provider_ref` read from a provider resource, e.g. from a tag.
    """
    return _PROVIDER_REF_REGEX.fullmatch(value) is not None


def parse_provider_ref_from_name(name: str) -> Optional[str]:
    """
    Parses `provider_ref` from a name generated by `generate_unique_backend_name()`
    with `provider_ref`. Returns `None` if the name does not contain `provider_ref`.

    Backends that derive names of internal resources from the instance name
    (e.g. by appending `-data`) must strip such suffixes before calling it.
    """
    if not name.startswith("dstack-"):
        return None
    suffix = name.rsplit("-", 1)[-1]
    if _PROVIDER_REF_NAME_SUFFIX_REGEX.fullmatch(suffix) is None:
        return None
    return suffix[:PROVIDER_REF_LEN]


def get_job_provider_ref(job: Job) -> Optional[str]:
    """
    Returns the `provider_ref` of the job's latest submission.
    """
    if len(job.job_submissions) == 0:
        return None
    return job.job_submissions[-1].provider_ref


def get_cloud_config(**config) -> str:
    return "#cloud-config\n" + yaml.dump(config, default_flow_style=False)


def get_user_data(
    authorized_keys: List[str],
    backend_specific_commands: Optional[List[str]] = None,
    base_path: Optional[PathLike] = None,
    bin_path: Optional[PathLike] = None,
    backend_shim_env: Optional[Dict[str, str]] = None,
    skip_firewall_setup: bool = False,
    firewall_allow_from_subnets: Iterable[str] = DEFAULT_PRIVATE_SUBNETS,
) -> str:
    shim_commands = get_shim_commands(
        base_path=base_path,
        bin_path=bin_path,
        backend_shim_env=backend_shim_env,
        skip_firewall_setup=skip_firewall_setup,
        firewall_allow_from_subnets=firewall_allow_from_subnets,
    )
    commands = (backend_specific_commands or []) + shim_commands
    return get_cloud_config(
        runcmd=[["sh", "-c", " && ".join(commands)]],
        ssh_authorized_keys=authorized_keys,
    )


def get_shim_env(
    base_path: Optional[PathLike] = None,
    bin_path: Optional[PathLike] = None,
    backend_shim_env: Optional[Dict[str, str]] = None,
    arch: Optional[str] = None,
) -> Dict[str, str]:
    log_level = "5"  # Debug
    envs = {
        "DSTACK_SHIM_HOME": get_dstack_working_dir(base_path),
        "DSTACK_SHIM_HTTP_PORT": str(DSTACK_SHIM_HTTP_PORT),
        "DSTACK_SHIM_LOG_LEVEL": log_level,
        "DSTACK_RUNNER_DOWNLOAD_URL": get_dstack_runner_download_url(arch),
        "DSTACK_RUNNER_BINARY_PATH": get_dstack_runner_binary_path(bin_path),
        "DSTACK_RUNNER_HTTP_PORT": str(DSTACK_RUNNER_HTTP_PORT),
        "DSTACK_RUNNER_SSH_PORT": str(DSTACK_RUNNER_SSH_PORT),
        "DSTACK_RUNNER_LOG_LEVEL": log_level,
    }
    if backend_shim_env is not None:
        envs |= backend_shim_env
    return envs


def get_shim_commands(
    *,
    is_privileged: bool = False,
    pjrt_device: Optional[str] = None,
    base_path: Optional[PathLike] = None,
    bin_path: Optional[PathLike] = None,
    backend_shim_env: Optional[Dict[str, str]] = None,
    arch: Optional[str] = None,
    skip_firewall_setup: bool = False,
    firewall_allow_from_subnets: Iterable[str] = DEFAULT_PRIVATE_SUBNETS,
) -> List[str]:
    commands = get_setup_cloud_instance_commands(
        skip_firewall_setup=skip_firewall_setup,
        firewall_allow_from_subnets=firewall_allow_from_subnets,
    )
    commands += get_shim_pre_start_commands(
        base_path=base_path,
        bin_path=bin_path,
        arch=arch,
    )
    shim_env = get_shim_env(
        base_path=base_path,
        bin_path=bin_path,
        backend_shim_env=backend_shim_env,
        arch=arch,
    )
    for k, v in shim_env.items():
        commands += [f'export "{k}={v}"']
    commands += get_run_shim_script(
        is_privileged=is_privileged,
        pjrt_device=pjrt_device,
        bin_path=bin_path,
    )
    return commands


def get_dstack_runner_version() -> Optional[str]:
    if version := settings.DSTACK_VERSION:
        return version
    if version := settings.DSTACK_RUNNER_VERSION:
        return version
    if version_url := settings.DSTACK_RUNNER_VERSION_URL:
        return _fetch_version(version_url)
    if settings.DSTACK_USE_LATEST_FROM_BRANCH:
        return get_latest_runner_build()
    return None


def get_dstack_shim_version() -> Optional[str]:
    if version := settings.DSTACK_VERSION:
        return version
    if version := settings.DSTACK_SHIM_VERSION:
        return version
    if version_url := settings.DSTACK_SHIM_VERSION_URL:
        return _fetch_version(version_url)
    if settings.DSTACK_USE_LATEST_FROM_BRANCH:
        return get_latest_runner_build()
    return None


def normalize_arch(arch: Optional[str] = None) -> GoArchType:
    """
    Converts the given free-form architecture string to the Go GOARCH format.
    Only 64-bit x86 and ARM are supported. If the word size is not specified (e.g., `x86`, `arm`),
    64-bit is implied.
    If the arch is not specified, falls back to `amd64`.
    """
    if not arch:
        return GoArchType.AMD64
    arch_lower = arch.lower()
    if "32" in arch_lower or arch_lower in ["i386", "i686"]:
        raise ValueError(f"32-bit architectures are not supported: {arch}")
    if arch_lower.startswith("x86") or arch_lower.startswith("amd"):
        return GoArchType.AMD64
    if arch_lower.startswith("arm") or arch_lower.startswith("aarch"):
        return GoArchType.ARM64
    raise ValueError(f"Unsupported architecture: {arch}")


def get_dstack_runner_download_url(
    arch: Optional[str] = None, version: Optional[str] = None
) -> str:
    url_template = settings.DSTACK_RUNNER_DOWNLOAD_URL
    if not url_template:
        if settings.DSTACK_VERSION is not None:
            bucket = "dstack-runner-downloads"
        else:
            bucket = "dstack-runner-downloads-stgn"
        url_template = (
            f"https://{bucket}.s3.eu-west-1.amazonaws.com"
            "/{version}/binaries/dstack-runner-linux-{arch}"
        )
    if version is None:
        version = get_dstack_runner_version() or "latest"
    return _format_download_url(url_template, version, arch)


def get_dstack_shim_download_url(arch: Optional[str] = None, version: Optional[str] = None) -> str:
    url_template = settings.DSTACK_SHIM_DOWNLOAD_URL
    if not url_template:
        if settings.DSTACK_VERSION is not None:
            bucket = "dstack-runner-downloads"
        else:
            bucket = "dstack-runner-downloads-stgn"
        url_template = (
            f"https://{bucket}.s3.eu-west-1.amazonaws.com"
            "/{version}/binaries/dstack-shim-linux-{arch}"
        )
    if version is None:
        version = get_dstack_shim_version() or "latest"
    return _format_download_url(url_template, version, arch)


def get_setup_cloud_instance_commands(
    skip_firewall_setup: bool,
    firewall_allow_from_subnets: Iterable[str],
) -> list[str]:
    commands = [
        # Workaround for https://github.com/NVIDIA/nvidia-container-toolkit/issues/48
        # Attempts to patch /etc/docker/daemon.json while keeping any custom settings it may have.
        (
            "/bin/sh -c '"  # wrap in /bin/sh to avoid interfering with other cloud init commands
            " grep -q nvidia /etc/docker/daemon.json"
            " && ! grep -q native.cgroupdriver /etc/docker/daemon.json"
            " && jq '\\''.\"exec-opts\" = ((.\"exec-opts\" // []) + [\"native.cgroupdriver=cgroupfs\"])'\\'' /etc/docker/daemon.json > /tmp/daemon.json"
            " && sudo mv /tmp/daemon.json /etc/docker/daemon.json"
            " && sudo service docker restart"
            " || true"
            "'"
        ),
    ]
    if not skip_firewall_setup:
        commands += [
            "ufw --force reset",  # Some OS images have default rules like `allow 80`. Delete them
            "ufw default deny incoming",
            "ufw default allow outgoing",
            "ufw allow ssh",
        ]
        for subnet in firewall_allow_from_subnets:
            commands.append(f"ufw allow from {subnet}")
        commands += [
            "ufw --force enable",
        ]
    return commands


def get_shim_pre_start_commands(
    base_path: Optional[PathLike] = None,
    bin_path: Optional[PathLike] = None,
    arch: Optional[str] = None,
) -> List[str]:
    url = get_dstack_shim_download_url(arch)
    dstack_shim_binary_path = get_dstack_shim_binary_path(bin_path)
    dstack_working_dir = get_dstack_working_dir(base_path)
    return [
        f"dlpath=$(sudo mktemp -t {DSTACK_SHIM_BINARY_NAME}.XXXXXXXXXX)",
        # -sS -- disable progress meter and warnings, but still show errors (unlike bare -s)
        f'sudo curl -sS --compressed --connect-timeout 60 --max-time 240 --retry 1 --output "$dlpath" "{url}"',
        f'sudo mv "$dlpath" {dstack_shim_binary_path}',
        f"sudo chmod +x {dstack_shim_binary_path}",
        f"{{ sudo chcon system_u:object_r:bin_t:s0 {dstack_shim_binary_path} 2>/dev/null || true; }}",
        f"sudo mkdir {dstack_working_dir} -p",
    ]


def get_run_shim_script(
    is_privileged: bool,
    pjrt_device: Optional[str],
    bin_path: Optional[PathLike] = None,
) -> List[str]:
    dstack_shim_binary_path = get_dstack_shim_binary_path(bin_path)
    privileged_flag = "--privileged" if is_privileged else ""
    pjrt_device_env = f"--pjrt-device={pjrt_device}" if pjrt_device else ""
    # TODO: Use a proper process supervisor?
    return [
        f"""
        nohup sh -c '
            while true; do
                {dstack_shim_binary_path} {privileged_flag} {pjrt_device_env}
                sleep {DSTACK_SHIM_RESTART_INTERVAL_SECONDS}
            done
        ' &
        """,
    ]


def get_gateway_user_data(authorized_key: str) -> str:
    return get_cloud_config(
        package_update=True,
        packages=[
            "nginx",
            "wget",
        ],
        snap={"commands": [["install", "--classic", "certbot"]]},
        runcmd=[
            ["ln", "-s", "/snap/bin/certbot", "/usr/bin/certbot"],
            ["su", "ubuntu", "-c", get_dstack_gateway_install_command()],
        ],
        ssh_authorized_keys=[authorized_key],
    )


def get_docker_commands(
    authorized_keys: list[str],
    bin_path: Optional[PathLike] = None,
    pre_runner_commands: Optional[Iterable[str]] = None,
) -> list[str]:
    dstack_runner_binary_path = get_dstack_runner_binary_path(bin_path)
    commands = [
        "( :",
        # See https://github.com/dstackai/dstack/issues/1769
        "unset LD_LIBRARY_PATH && unset LD_PRELOAD",
        # common functions
        'exists() { command -v "$1" > /dev/null 2>&1; }',
        # package manager detection/abstraction
        "install_pkg() { NAME=Distribution; test -f /etc/os-release && . /etc/os-release; echo $NAME not supported; exit 11; }",
        'if exists apt-get; then install_pkg() { apt-get update && DEBIAN_FRONTEND=noninteractive apt-get install -y "$1"; }; fi',
        'if exists yum; then install_pkg() { yum install -y "$1"; }; fi',
        'if exists apk; then install_pkg() { apk add -U "$1"; }; fi',
        # check in sshd is here, install if not
        "if ! exists sshd; then install_pkg openssh-server; fi",
        # install curl if necessary
        "if ! exists curl; then install_pkg curl; fi",
        ": )",
    ]

    if pre_runner_commands is not None:
        commands.extend(pre_runner_commands)

    runner_command = [
        dstack_runner_binary_path,
        "--log-level",
        "6",
        "start",
        "--temp-dir",
        "/tmp/runner",
        "--http-port",
        str(DSTACK_RUNNER_HTTP_PORT),
        "--ssh-port",
        str(DSTACK_RUNNER_SSH_PORT),
    ]
    for authorized_key in authorized_keys:
        runner_command += ["--ssh-authorized-key", authorized_key]

    url = get_dstack_runner_download_url()
    commands += [
        f"curl --connect-timeout 60 --max-time 240 --retry 1 --output {dstack_runner_binary_path} {url}",
        f"chmod +x {dstack_runner_binary_path}",
        shlex.join(runner_command),
    ]

    return commands


@lru_cache()  # Restart the server to find the latest build
def get_latest_runner_build() -> Optional[str]:
    owner_repo = "dstackai/dstack"
    workflow_id = "build.yml"
    version_offset = 150

    try:
        repo = git.Repo(os.path.abspath(os.path.dirname(__file__)), search_parent_directories=True)
    except git.InvalidGitRepositoryError:
        return None
    for remote in repo.remotes:
        if re.search(rf"[@/]github\.com[:/]{owner_repo}\.", remote.url):
            break
    else:
        return None

    with HTTPClient(timeout=10, follow_redirects=True) as client:
        resp = client.get(
            f"https://api.github.com/repos/{owner_repo}/actions/workflows/{workflow_id}/runs",
            headers={
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            params={
                "status": "success",
            },
        )
    resp.raise_for_status()

    head = repo.head.commit
    for run in resp.json()["workflow_runs"]:
        try:
            if repo.is_ancestor(run["head_sha"], head):
                ver = str(run["run_number"] + version_offset)
                logger.debug("Found the latest runner build: %s", ver)
                return ver
        except git.GitCommandError as e:
            if "Not a valid commit name" not in e.stderr:
                raise
    return None


def get_dstack_gateway_package_and_target_version() -> tuple[str, str | None]:
    if settings.DSTACK_GATEWAY_PACKAGE_URL:
        return f"dstack[gateway] @ {settings.DSTACK_GATEWAY_PACKAGE_URL}", None
    if settings.DSTACK_VERSION is not None:
        return f"dstack[gateway]=={settings.DSTACK_VERSION}", settings.DSTACK_VERSION
    package = "dstack[gateway] @ https://github.com/dstackai/dstack/archive/refs/heads/master.zip"
    return package, None


def get_dstack_gateway_install_command() -> str:
    """
    Returns a shell command that installs the gateway app on a fresh gateway host or updates it
    on an existing one. Must be run as the `ubuntu` user.
    """
    gateway_package, target_version = get_dstack_gateway_package_and_target_version()
    return shlex.join(
        [
            "/bin/sh",
            "-c",
            _get_dstack_gateway_install_script(),
            "sh",  # $0
            gateway_package,
            target_version or "",
        ]
    )


def _get_dstack_gateway_install_script() -> str:
    return (
        importlib.resources.files("dstack._internal.core.backends.base")
        .joinpath("resources/gateway_install.sh")
        .read_text()
    )


def merge_tags(
    base_tags: Dict[str, str],
    backend_tags: Optional[Dict[str, str]] = None,
    resource_tags: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    res = base_tags.copy()
    # backend_tags have priority over resource_tags
    # so that regular users do not override the tags set by admins
    if backend_tags is not None:
        for k, v in backend_tags.items():
            res.setdefault(k, v)
    if resource_tags is not None:
        for k, v in resource_tags.items():
            res.setdefault(k, v)
    return res


def requires_nvidia_proprietary_kernel_modules(gpu_name: str) -> bool:
    """
    Returns:
        Whether this NVIDIA GPU requires NVIDIA proprietary kernel modules
        instead of open kernel modules.
    """
    return gpu_name.lower() in NVIDIA_GPUS_REQUIRING_PROPRIETARY_KERNEL_MODULES


def _fetch_version(url: str) -> Optional[str]:
    with HTTPClient(timeout=5, follow_redirects=True) as client:
        r = client.get(url)
    r.raise_for_status()
    version = r.text.strip()
    if not version:
        logger.warning("Empty version response from URL: %s", url)
        return None
    return version


def _format_download_url(template: str, version: str, arch: Optional[str]) -> str:
    return template.format(version=version, arch=normalize_arch(arch).value)
