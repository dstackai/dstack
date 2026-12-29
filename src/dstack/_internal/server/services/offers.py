import asyncio
import hashlib
import heapq
import itertools
import json
import time
from collections import deque
from collections.abc import Callable, Collection, Container, Hashable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from typing import List, Literal, Optional, Tuple, TypeVar, Union

import gpuhunt
from cachetools import TLRUCache

from dstack._internal.core.backends.base.backend import Backend
from dstack._internal.core.backends.base.compute import ComputeWithPlacementGroupSupport
from dstack._internal.core.backends.features import (
    BACKENDS_WITH_CREATE_INSTANCE_SUPPORT,
    BACKENDS_WITH_INSTANCE_VOLUMES_SUPPORT,
    BACKENDS_WITH_MULTINODE_SUPPORT,
    BACKENDS_WITH_PRIVILEGED_SUPPORT,
    BACKENDS_WITH_RESERVATION_SUPPORT,
)
from dstack._internal.core.errors import (
    BackendError,
)
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.instances import (
    InstanceOfferWithAvailability,
    InstanceType,
    Resources,
)
from dstack._internal.core.models.placement import PlacementGroup
from dstack._internal.core.models.profiles import Profile
from dstack._internal.core.models.runs import JobProvisioningData, Requirements
from dstack._internal.core.models.volumes import Volume, VolumeConfigurationWithRegion
from dstack._internal.server import settings
from dstack._internal.server.models import ProjectModel
from dstack._internal.server.services.backends import cache as backends_cache
from dstack._internal.server.utils.otel import record_plan_offers_cache_event
from dstack._internal.utils.common import run_async
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


async def get_offers_by_requirements(
    backends: List[Backend],
    profile: Profile,
    requirements: Requirements,
    exclude_not_available=False,
    multinode: bool = False,
    master_job_provisioning_data: Optional[JobProvisioningData] = None,
    volumes: Optional[List[List[Volume]]] = None,
    privileged: bool = False,
    instance_mounts: bool = False,
    create_instance_support: bool = False,
    placement_group: Optional[PlacementGroup] = None,
    blocks: Union[int, Literal["auto"]] = 1,
    max_offers: Optional[int] = None,
    full_offers: bool = False,
    unallocated_resources: bool = False,
) -> List[Tuple[Backend, InstanceOfferWithAvailability]]:
    """
    Returns offers of `backends` matching the requirements. The caller must lease `backends`
    (see `services.backends.cache.lease_project_backends()`) and must not use the returned backends
    after the lease is released.
    """
    result = await _get_offers_by_requirements(
        backends=backends,
        profile=profile,
        requirements=requirements,
        exclude_not_available=exclude_not_available,
        multinode=multinode,
        master_job_provisioning_data=master_job_provisioning_data,
        volumes=volumes,
        privileged=privileged,
        instance_mounts=instance_mounts,
        create_instance_support=create_instance_support,
        placement_group=placement_group,
        blocks=blocks,
        max_offers=max_offers,
        full_offers=full_offers,
        unallocated_resources=unallocated_resources,
    )
    return result.offers


@dataclass
class _OffersResult:
    offers: List[Tuple[Backend, InstanceOfferWithAvailability]]
    complete: bool
    """`False` if some backends failed to return offers and their offers are missing."""


async def _get_offers_by_requirements(
    backends: List[Backend],
    profile: Profile,
    requirements: Requirements,
    exclude_not_available=False,
    multinode: bool = False,
    master_job_provisioning_data: Optional[JobProvisioningData] = None,
    volumes: Optional[List[List[Volume]]] = None,
    privileged: bool = False,
    instance_mounts: bool = False,
    create_instance_support: bool = False,
    placement_group: Optional[PlacementGroup] = None,
    blocks: Union[int, Literal["auto"]] = 1,
    max_offers: Optional[int] = None,
    full_offers: bool = False,
    unallocated_resources: bool = False,
) -> _OffersResult:
    filters = _get_offer_filters(
        profile=profile,
        requirements=requirements,
        multinode=multinode,
        master_job_provisioning_data=master_job_provisioning_data,
        volumes=volumes,
        privileged=privileged,
        instance_mounts=instance_mounts,
        create_instance_support=create_instance_support,
    )
    if filters.backend_types is not None:
        backends = [
            b for b in backends if b.TYPE in filters.backend_types or b.TYPE == BackendType.DSTACK
        ]

    offers, complete = await get_backend_offers(
        backends=backends,
        requirements=requirements,
        full_offers=full_offers,
        unallocated_resources=unallocated_resources,
        exclude_not_available=exclude_not_available,
    )

    offers = _filter_offers(
        offers=offers,
        # Double filtering by backends if backend returns offers for other backend.
        backend_types=filters.backend_types,
        regions=filters.regions,
        availability_zones=filters.availability_zones,
        instance_types=filters.instance_types,
        placement_group=placement_group,
        volumes_locations=filters.volumes_locations,
    )

    if blocks != 1:
        offers = _get_shareable_offers(offers, blocks)

    if max_offers is not None:
        offers = itertools.islice(offers, max_offers)

    # Sorting consumes the lazy offers chain, which is CPU-bound,
    # so it must not run on the event loop.
    sorted_offers = await run_async(_sort_offers_by_availability, offers)
    return _OffersResult(offers=sorted_offers, complete=complete)


async def get_plan_offers_by_requirements(
    project: ProjectModel,
    profile: Profile,
    requirements: Requirements,
    multinode: bool = False,
    master_job_provisioning_data: Optional[JobProvisioningData] = None,
    volumes: Optional[List[List[Volume]]] = None,
    privileged: bool = False,
    instance_mounts: bool = False,
    create_instance_support: bool = False,
    blocks: Union[int, Literal["auto"]] = 1,
    max_offers: Optional[int] = None,
    full_offers: bool = False,
    unallocated_resources: bool = False,
) -> Sequence[InstanceOfferWithAvailability]:
    """
    Returns offers of `project`'s backends for showing in plans. Unlike
    `get_offers_by_requirements()`, leases the backends itself and returns offers without
    backends.

    Results are cached for `_PLAN_OFFERS_TTL` seconds (`_PLAN_OFFERS_INCOMPLETE_TTL` if some
    backends failed), so repeated plans with the same requirements do not process every offer
    again. Use it only where slightly stale offers are fine, i.e. not for provisioning.
    The returned offers are shared between callers and must not be modified.

    `project` must be the project that owns the backends, e.g. the fleet's project for
    imported fleets.
    """
    cache = _plan_offers_cache
    key: Optional[Hashable] = None
    if cache is not None:
        key = _get_plan_offers_cache_key(
            project=project,
            filters=_get_offer_filters(
                profile=profile,
                requirements=requirements,
                multinode=multinode,
                master_job_provisioning_data=master_job_provisioning_data,
                volumes=volumes,
                privileged=privileged,
                instance_mounts=instance_mounts,
                create_instance_support=create_instance_support,
            ),
            requirements=requirements,
            blocks=blocks,
            max_offers=max_offers,
            full_offers=full_offers,
            unallocated_resources=unallocated_resources,
        )
        entry = cache.get(key)
        if entry is not None:
            record_plan_offers_cache_event("hit")
            return entry.offers
        record_plan_offers_cache_event("miss")

    async with backends_cache.lease_project_backends(project) as backends:
        result = await _get_offers_by_requirements(
            backends=backends,
            profile=profile,
            requirements=requirements,
            multinode=multinode,
            master_job_provisioning_data=master_job_provisioning_data,
            volumes=volumes,
            privileged=privileged,
            instance_mounts=instance_mounts,
            create_instance_support=create_instance_support,
            blocks=blocks,
            max_offers=max_offers,
            full_offers=full_offers,
            unallocated_resources=unallocated_resources,
        )
    offers = [offer for _, offer in result.offers]

    if cache is not None:
        _put_plan_offers(
            cache, key, _PlanOffersCacheEntry(offers=offers, complete=result.complete)
        )
    return offers


def _put_plan_offers(
    cache: "_PlanOffersCache", key: Hashable, entry: "_PlanOffersCacheEntry"
) -> None:
    if _get_plan_offers_cache_entry_size(entry) > cache.maxsize:
        record_plan_offers_cache_event("too_large")
        return
    if not entry.complete:
        current_entry = cache.get(key)
        if current_entry is not None and current_entry.complete:
            # A concurrent request for the same key got all offers while some backends failed
            # for this one, so keep its complete offers.
            return
    cache[key] = entry
    record_plan_offers_cache_event("cached" if entry.complete else "cached_incomplete")


_PLAN_OFFERS_TTL = 60
_PLAN_OFFERS_INCOMPLETE_TTL = 10
"""
Incomplete results are cached briefly: a transient backend failure stops showing soon,
and a persistent one still does not make every plan process all offers again.
"""


@dataclass(frozen=True)
class _PlanOffersCacheEntry:
    offers: List[InstanceOfferWithAvailability]
    complete: bool


def _get_plan_offers_cache_entry_size(entry: _PlanOffersCacheEntry) -> int:
    # Empty results still take space, so they must count against the limit.
    return max(1, len(entry.offers))


def _get_plan_offers_cache_entry_expiry(
    key: Hashable, entry: _PlanOffersCacheEntry, now: float
) -> float:
    return now + (_PLAN_OFFERS_TTL if entry.complete else _PLAN_OFFERS_INCOMPLETE_TTL)


class _PlanOffersCache(TLRUCache[Hashable, _PlanOffersCacheEntry]):
    """
    Plan offers by key, limited by the total number of offers. Not thread-safe:
    accessed only from the event loop.
    """

    def popitem(self) -> tuple[Hashable, _PlanOffersCacheEntry]:
        # Called only to make room for a new entry once expired entries are removed.
        item = super().popitem()
        record_plan_offers_cache_event("evicted")
        return item


def _create_plan_offers_cache(
    limit: int, timer: Callable[[], float] = time.monotonic
) -> Optional[_PlanOffersCache]:
    if limit <= 0:
        return None
    return _PlanOffersCache(
        maxsize=limit,
        ttu=_get_plan_offers_cache_entry_expiry,
        timer=timer,
        getsizeof=_get_plan_offers_cache_entry_size,
    )


_plan_offers_cache = _create_plan_offers_cache(settings.SERVER_PLAN_OFFERS_CACHE_LIMIT)


def _get_plan_offers_cache_key(
    project: ProjectModel,
    filters: "_OfferFilters",
    requirements: Requirements,
    blocks: Union[int, Literal["auto"]],
    max_offers: Optional[int],
    full_offers: bool,
    unallocated_resources: bool,
) -> Hashable:
    return (
        project.id,
        _get_backends_fingerprint(project),
        filters,
        requirements.model_dump_json(),
        blocks,
        max_offers,
        full_offers,
        unallocated_resources,
    )


def _get_backends_fingerprint(project: ProjectModel) -> str:
    """
    Returns a digest of the project's backend configs, so that adding, removing, or changing
    a backend changes the plan offers cache key. Covers the same fields that make
    `services.backends.cache` replace a cached backend. Credentials go only into the digest.
    """
    digest = hashlib.sha256()
    for backend_model in sorted(project.backends, key=lambda b: str(b.id)):
        auth = (
            backend_model.auth.get_plaintext_or_error() if backend_model.auth.decrypted else None
        )
        digest.update(
            json.dumps(
                [str(backend_model.id), backend_model.type.value, backend_model.config, auth]
            ).encode()
        )
    return digest.hexdigest()


def _sort_offers_by_availability(
    offers: Iterable[Tuple[Backend, InstanceOfferWithAvailability]],
) -> List[Tuple[Backend, InstanceOfferWithAvailability]]:
    # Put NOT_AVAILABLE and NO_QUOTA offers at the end.
    # We have to do this after taking max_offers to avoid processing all offers
    # if all/most offers are unavailable.
    return sorted(offers, key=lambda i: not i[1].availability.is_available())


T = TypeVar("T")


def merge_offer_iterables(
    *iterables: Iterable[tuple[T, InstanceOfferWithAvailability]],
) -> Iterable[tuple[T, InstanceOfferWithAvailability]]:
    """
    Merge offers from different sources (e.g., different backends, different fleets).

    Some backends produce offers that are not sorted by price (e.g., `vastai` sorts by pod score).
    That backend-specific order is preserved.
    """
    return heapq.merge(*iterables, key=lambda i: i[1].price)


def pop_next_offer(
    offers: deque[tuple[T, InstanceOfferWithAvailability]],
    deferred_offers: list[tuple[T, InstanceOfferWithAvailability]],
    new_offers_allowed: bool,
) -> Optional[tuple[T, InstanceOfferWithAvailability]]:
    """
    Pops the offer to try next: the cheapest of `deferred_offers` if it costs no more than
    the first of `offers`, otherwise the first of `offers`. `deferred_offers` are the offers
    to try again at a higher price, see `NoCapacityAtPriceError`.
    If `new_offers_allowed` is `False`, only `deferred_offers` are popped.
    Returns `None` if no offer is left to try.
    """
    deferred_offers.sort(key=lambda i: i[1].price)
    new_offer = offers[0] if new_offers_allowed and len(offers) > 0 else None
    if len(deferred_offers) > 0 and (
        new_offer is None or deferred_offers[0][1].price <= new_offer[1].price
    ):
        return deferred_offers.pop(0)
    if new_offer is not None:
        return offers.popleft()
    return None


def is_divisible_into_blocks(
    cpu_count: int, gpu_count: int, blocks: Union[int, Literal["auto"]]
) -> tuple[bool, int]:
    """
    Returns `True` and number of blocks the instance can be split into or `False` and `0` if
    is not divisible.
    Requested number of blocks can be `auto`, which means as many as possible.
    """
    if blocks == "auto":
        if gpu_count == 0:
            blocks = cpu_count
        else:
            blocks = min(cpu_count, gpu_count)
    if blocks < 1 or cpu_count % blocks or gpu_count % blocks:
        return False, 0
    return True, blocks


def generate_shared_offer(
    offer: InstanceOfferWithAvailability, blocks: int, total_blocks: int
) -> InstanceOfferWithAvailability:
    return InstanceOfferWithAvailability(
        backend=offer.backend,
        instance=get_shared_instance_type(offer.instance, blocks, total_blocks),
        region=offer.region,
        price=offer.price,
        backend_data=offer.backend_data,
        availability=offer.availability,
        blocks=blocks,
        total_blocks=total_blocks,
    )


def get_shared_instance_type(
    instance_type: InstanceType, blocks: int, total_blocks: int
) -> InstanceType:
    """
    Returns the share of `blocks` out of `total_blocks` of the instance type's resources.
    """
    full_resources = instance_type.resources
    resources = Resources(
        cpu_arch=full_resources.cpu_arch,
        cpus=full_resources.cpus // total_blocks * blocks,
        memory_mib=full_resources.memory_mib // total_blocks * blocks,
        gpus=full_resources.gpus[: len(full_resources.gpus) // total_blocks * blocks],
        spot=full_resources.spot,
        disk=full_resources.disk,
    )
    return InstanceType(name=instance_type.name, resources=resources)


def get_instance_offer_with_restricted_az(
    instance_offer: InstanceOfferWithAvailability,
    master_job_provisioning_data: Optional[JobProvisioningData],
) -> InstanceOfferWithAvailability:
    instance_offer = instance_offer.model_copy()
    if (
        master_job_provisioning_data is not None
        and master_job_provisioning_data.availability_zone is not None
    ):
        if instance_offer.availability_zones is None:
            instance_offer.availability_zones = [master_job_provisioning_data.availability_zone]
        instance_offer.availability_zones = [
            z
            for z in instance_offer.availability_zones
            if z == master_job_provisioning_data.availability_zone
        ]
    return instance_offer


@dataclass(frozen=True)
class _OfferFilters:
    """
    Effective filters for offers, derived from the profile and the job's needs.
    `None` means no filter. Collections are sorted and deduplicated, so equal filters compare
    and hash equal regardless of the order they were specified in.
    """

    backend_types: Optional[tuple[BackendType, ...]]
    regions: Optional[tuple[str, ...]]
    availability_zones: Optional[tuple[str, ...]]
    instance_types: Optional[tuple[str, ...]]
    volumes_locations: Optional[frozenset[tuple[BackendType, Optional[str]]]]
    """(BackendType, region.lower() | None). None means any region."""


def _get_offer_filters(
    profile: Profile,
    requirements: Requirements,
    multinode: bool,
    master_job_provisioning_data: Optional[JobProvisioningData],
    volumes: Optional[List[List[Volume]]],
    privileged: bool,
    instance_mounts: bool,
    create_instance_support: bool,
) -> _OfferFilters:
    backend_types: Optional[list[BackendType]] = profile.backends
    regions: Optional[list[str]] = profile.regions
    availability_zones: Optional[list[str]] = profile.availability_zones
    instance_types: Optional[list[str]] = profile.instance_types
    volumes_locations: Optional[frozenset[tuple[BackendType, Optional[str]]]] = None

    if volumes:
        volumes_locations = frozenset(
            (
                v.get_backend(),
                v.get_region().lower()
                if isinstance(v.configuration, VolumeConfigurationWithRegion)
                else None,
            )
            for v in volumes[0]
        )

    if multinode:
        if backend_types is None:
            backend_types = BACKENDS_WITH_MULTINODE_SUPPORT
        backend_types = [b for b in backend_types if b in BACKENDS_WITH_MULTINODE_SUPPORT]

    if privileged:
        if backend_types is None:
            backend_types = BACKENDS_WITH_PRIVILEGED_SUPPORT
        backend_types = [b for b in backend_types if b in BACKENDS_WITH_PRIVILEGED_SUPPORT]

    if instance_mounts:
        if backend_types is None:
            backend_types = BACKENDS_WITH_INSTANCE_VOLUMES_SUPPORT
        backend_types = [b for b in backend_types if b in BACKENDS_WITH_INSTANCE_VOLUMES_SUPPORT]

    if create_instance_support:
        if backend_types is None:
            backend_types = BACKENDS_WITH_CREATE_INSTANCE_SUPPORT
        backend_types = [b for b in backend_types if b in BACKENDS_WITH_CREATE_INSTANCE_SUPPORT]

    if requirements.reservation is not None:
        if backend_types is None:
            backend_types = BACKENDS_WITH_RESERVATION_SUPPORT
        backend_types = [b for b in backend_types if b in BACKENDS_WITH_RESERVATION_SUPPORT]

    # For multi-node, restrict backend and region.
    # The default behavior is to provision all nodes in the same backend and region.
    if master_job_provisioning_data is not None:
        if backend_types is None:
            backend_types = [master_job_provisioning_data.get_base_backend()]
        if regions is None:
            regions = [master_job_provisioning_data.region]
        backend_types = [
            b for b in backend_types if b == master_job_provisioning_data.get_base_backend()
        ]
        regions = [r for r in regions if r == master_job_provisioning_data.region]

    return _OfferFilters(
        backend_types=_sorted_or_none(backend_types),
        regions=_sorted_or_none(regions),
        availability_zones=_sorted_or_none(availability_zones),
        instance_types=_sorted_or_none(instance_types),
        volumes_locations=volumes_locations,
    )


_StrT = TypeVar("_StrT", bound=str)


def _sorted_or_none(values: Optional[Iterable[_StrT]]) -> Optional[tuple[_StrT, ...]]:
    if values is None:
        return None
    return tuple(sorted(set(values)))


def _filter_offers(
    offers: Iterable[Tuple[Backend, InstanceOfferWithAvailability]],
    backend_types: Optional[Collection[BackendType]] = None,
    regions: Optional[Collection[str]] = None,
    availability_zones: Optional[Collection[str]] = None,
    instance_types: Optional[Collection[str]] = None,
    placement_group: Optional[PlacementGroup] = None,
    volumes_locations: Optional[Container[tuple[BackendType, Optional[str]]]] = None,
) -> Iterator[Tuple[Backend, InstanceOfferWithAvailability]]:
    """
    Yields filtered offers. May return modified offers to match the filters.
    """
    if regions is not None:
        regions = [r.lower() for r in regions]
    if instance_types is not None:
        instance_types = [i.lower() for i in instance_types]
    if availability_zones is not None:
        availability_zones = [z.lower() for z in availability_zones]

    for b, offer in offers:
        if backend_types is not None and offer.backend not in backend_types:
            continue
        if regions is not None and offer.region.lower() not in regions:
            continue
        if instance_types is not None and offer.instance.name.lower() not in instance_types:
            continue
        if placement_group is not None:
            compute = b.compute()
            if not isinstance(
                compute, ComputeWithPlacementGroupSupport
            ) or not compute.is_suitable_placement_group(placement_group, offer):
                continue
        if availability_zones is not None:
            if offer.availability_zones is None:
                continue
            new_offer = offer.model_copy()
            new_offer.availability_zones = [
                z for z in offer.availability_zones if z.lower() in availability_zones
            ]
            if not new_offer.availability_zones:
                continue
            # If the price depends on the zone, `price` may now be lower than the price of
            # any zone left. The backend then has nothing to try at `price` and reports
            # the offer's next price, see `NoCapacityAtPriceError`.
            offer = new_offer
        # Offer is futher filtered against volumes AZs in Compute implementation, see
        # ComputeWithCreateInstanceSupport._restrict_instance_offer_az_to_volumes_az()
        if (
            volumes_locations is not None
            and (offer.backend, offer.region.lower()) not in volumes_locations
            and (offer.backend, None) not in volumes_locations
        ):
            continue
        yield (b, offer)


def _get_shareable_offers(
    offers: Iterable[Tuple[Backend, InstanceOfferWithAvailability]],
    blocks: Union[int, Literal["auto"]],
) -> Iterator[Tuple[Backend, InstanceOfferWithAvailability]]:
    """
    Yields offers that can be shared with `total_blocks` set.
    """
    for backend, offer in offers:
        resources = offer.instance.resources
        cpu_count = resources.cpus
        gpu_count = len(resources.gpus)
        if gpu_count > 0 and resources.gpus[0].vendor == gpuhunt.AcceleratorVendor.GOOGLE:
            # TPUs cannot be shared
            gpu_count = 1
        divisible, total_blocks = is_divisible_into_blocks(cpu_count, gpu_count, blocks)
        if not divisible:
            continue
        new_offer = offer.model_copy()
        new_offer.total_blocks = total_blocks
        yield (backend, new_offer)


async def get_backend_offers(
    backends: List[Backend],
    requirements: Requirements,
    full_offers: bool,
    unallocated_resources: bool,
    exclude_not_available: bool = False,
) -> Tuple[Iterable[Tuple[Backend, InstanceOfferWithAvailability]], bool]:
    """
    Returns a lazy iterable of backend offers satisfying `requirements` sorted by price,
    and `False` if some backends failed to return offers (they are logged and skipped).
    """

    def get_filtered_offers_with_backends(
        backend: Backend,
        offers: Iterable[InstanceOfferWithAvailability],
    ) -> Iterator[Tuple[Backend, InstanceOfferWithAvailability]]:
        for offer in offers:
            if not exclude_not_available or offer.availability.is_available():
                yield (backend, offer)

    logger.debug("Requesting instance offers from backends: %s", [b.TYPE.value for b in backends])
    tasks = [
        run_async(get_offers_tracked, backend, requirements, full_offers, unallocated_resources)
        for backend in backends
    ]
    offers_by_backend: list[Iterable[tuple[Backend, InstanceOfferWithAvailability]]] = []
    complete = True
    for backend, result in zip(backends, await asyncio.gather(*tasks, return_exceptions=True)):
        if isinstance(result, BackendError):
            logger.warning(
                "Failed to get offers from backend %s: %s",
                backend.TYPE,
                repr(result),
            )
            complete = False
            continue
        elif isinstance(result, BaseException):
            logger.error(
                "Got exception when requesting offers from backend %s",
                backend.TYPE,
                exc_info=result,
            )
            complete = False
            continue
        offers_by_backend.append(get_filtered_offers_with_backends(backend, result))
    return merge_offer_iterables(*offers_by_backend), complete


def get_offers_tracked(
    backend: Backend, requirements: Requirements, full_offers: bool, unallocated_resources: bool
) -> Iterator[InstanceOfferWithAvailability]:
    start = time.time()
    res = backend.compute().get_offers(requirements, full_offers, unallocated_resources)
    duration = time.time() - start
    logger.debug("Got offers from %s in %.6fs", backend.TYPE.value, duration)
    return res
