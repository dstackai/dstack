import asyncio
import heapq
import itertools
import time
from collections import deque
from collections.abc import Callable, Container, Iterable, Iterator, Sequence
from typing import List, Literal, Optional, Tuple, TypeVar, Union

import gpuhunt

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
    backend_types: Optional[list[BackendType]] = profile.backends
    regions: Optional[list[str]] = profile.regions
    availability_zones: Optional[list[str]] = profile.availability_zones
    instance_types: Optional[list[str]] = profile.instance_types
    # (BackendType, region.lower() | None). None means any region.
    volumes_locations: Optional[set[tuple[BackendType, Optional[str]]]] = None

    if volumes:
        volumes_locations = {
            (
                v.get_backend(),
                v.get_region().lower()
                if isinstance(v.configuration, VolumeConfigurationWithRegion)
                else None,
            )
            for v in volumes[0]
        }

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

    if backend_types is not None:
        backends = [b for b in backends if b.TYPE in backend_types or b.TYPE == BackendType.DSTACK]

    offers = await get_backend_offers(
        backends=backends,
        requirements=requirements,
        full_offers=full_offers,
        unallocated_resources=unallocated_resources,
        exclude_not_available=exclude_not_available,
    )

    offers = _filter_offers(
        offers=offers,
        # Double filtering by backends if backend returns offers for other backend.
        backend_types=backend_types,
        regions=regions,
        availability_zones=availability_zones,
        instance_types=instance_types,
        placement_group=placement_group,
        volumes_locations=volumes_locations,
    )
    offers = _restrict_offers_zone_prices(offers, max_price=requirements.max_price)

    if blocks != 1:
        offers = _get_shareable_offers(offers, blocks)

    if max_offers is not None:
        offers = itertools.islice(offers, max_offers)

    # Sorting consumes the lazy offers chain, which is CPU-bound,
    # so it must not run on the event loop.
    return await run_async(_sort_offers_by_availability, offers)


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


class OffersToTry(Iterator[tuple[T, InstanceOfferWithAvailability]]):
    """
    Iterates `offers` in the order to try them, until `max_offers` offers are tried.

    An offer whose price depends on the availability zone is returned once per price,
    each time with the zones that cost `offer.price`. Its cheapest zones are returned in its
    place, and the more expensive ones once the following offers are not cheaper, so offers
    sorted by price are tried in price order. However many times it is returned, it counts
    as one offer: the same offers are tried as if each were tried in all its zones at once.

    `restrict_zones` narrows the zones of such an offer when its turn comes, so that only
    the zones it can be provisioned in are tried. Other offers are returned as they are.
    Call `skip()` if the offer returned last is not tried.
    """

    def __init__(
        self,
        offers: Sequence[tuple[T, InstanceOfferWithAvailability]],
        max_offers: int,
        restrict_zones: Optional[
            Callable[[InstanceOfferWithAvailability], InstanceOfferWithAvailability]
        ] = None,
    ) -> None:
        self._offers = offers
        self._max_offers = max_offers
        self._restrict_zones = restrict_zones
        self._next_offer = 0
        # What is left to return of the offer taken last, and of the offers taken before it
        self._ready: deque[tuple[int, tuple[T, InstanceOfferWithAvailability]]] = deque()
        self._held: list[
            tuple[tuple[bool, float], int, int, tuple[T, InstanceOfferWithAvailability]]
        ] = []
        self._held_counter = itertools.count()
        self._tried: set[int] = set()
        self._skipped: set[int] = set()
        self._times_returned: dict[int, int] = {}
        self._returned_last: Optional[int] = None

    @property
    def offers_tried(self) -> int:
        return len(self._tried)

    @property
    def limit_reached(self) -> bool:
        """Whether `max_offers`, not the end of `offers`, ended the iteration."""
        return self._next_offer < len(self._offers)

    def skip(self) -> None:
        """
        Tells that the offer returned last is not tried. Its other prices are not returned,
        and it does not count unless it was tried at another price before.
        """
        number = self._returned_last
        if number is None:
            return
        self._skipped.add(number)
        if self._times_returned[number] == 1:
            self._tried.discard(number)

    def __next__(self) -> tuple[T, InstanceOfferWithAvailability]:
        while True:
            number, offer = self._get_next()
            if number in self._skipped:
                continue
            self._times_returned[number] = self._times_returned.get(number, 0) + 1
            self._returned_last = number
            return offer

    def _get_next(self) -> tuple[int, tuple[T, InstanceOfferWithAvailability]]:
        while len(self._ready) == 0:
            next_offer_key = None
            if self._next_offer < len(self._offers) and len(self._tried) < self._max_offers:
                next_offer_key = _get_offer_sort_key(self._offers[self._next_offer][1])
            if len(self._held) > 0 and (
                next_offer_key is None or self._held[0][0] <= next_offer_key
            ):
                _, _, number, offer = heapq.heappop(self._held)
                return number, offer
            if next_offer_key is None:
                raise StopIteration
            self._take_next_offer()
        return self._ready.popleft()

    def _take_next_offer(self) -> None:
        number = self._next_offer
        self._next_offer += 1
        self._tried.add(number)
        source, offer = self._offers[number]
        zone_offers = [offer]
        if offer.availability_zone_prices is not None:
            if self._restrict_zones is not None:
                offer = self._restrict_zones(offer)
            zone_offers = _split_offer_by_zone_price(offer)
        key = _get_offer_sort_key(offer)
        for zone_offer in zone_offers:
            zone_key = _get_offer_sort_key(zone_offer)
            if zone_key <= key:
                self._ready.append((number, (source, zone_offer)))
            else:
                heapq.heappush(
                    self._held, (zone_key, next(self._held_counter), number, (source, zone_offer))
                )


def _restrict_offer_zone_prices(
    offer: InstanceOfferWithAvailability, max_price: Optional[float] = None
) -> Optional[InstanceOfferWithAvailability]:
    """
    Returns the offer with only the availability zones it can be provisioned in: the zones left
    in `availability_zones` that are within `max_price`. Its price is the lowest of their prices.
    Returns `None` if no zone is left, and the offer itself if its price does not depend
    on the zone.
    """
    if offer.availability_zone_prices is None:
        return offer
    zone_prices = {
        zone: price
        for zone in offer.availability_zones or []
        if (price := offer.availability_zone_prices.get(zone)) is not None
        and (max_price is None or price <= max_price)
    }
    if len(zone_prices) == 0:
        return None
    price = min(zone_prices.values())
    if (
        len(zone_prices) == len(offer.availability_zone_prices)
        and len(zone_prices) == len(offer.availability_zones or [])
        and price == offer.price
    ):
        return offer
    offer = offer.model_copy()
    offer.price = price
    offer.availability_zones = list(zone_prices)
    offer.availability_zone_prices = zone_prices
    return offer


def get_offer_max_price(offer: InstanceOfferWithAvailability) -> float:
    """
    Returns the highest price the offer can cost: `offer.price`, unless the price depends
    on the availability zone.
    """
    if not offer.availability_zone_prices:
        return offer.price
    return max(offer.availability_zone_prices.values())


def _restrict_offers_zone_prices(
    offers: Iterable[Tuple[Backend, InstanceOfferWithAvailability]],
    max_price: Optional[float],
) -> Iterator[Tuple[Backend, InstanceOfferWithAvailability]]:
    """
    Yields the offers with each restricted by `_restrict_offer_zone_prices()`.
    An offer whose cheapest zones cannot be used gets a higher price, and is moved after
    the cheaper offers that follow it, so offers sorted by price stay sorted.
    """
    held: list[tuple[float, int, Tuple[Backend, InstanceOfferWithAvailability]]] = []
    held_counter = itertools.count()
    for backend, offer in offers:
        while held and held[0][0] <= offer.price:
            yield heapq.heappop(held)[2]
        restricted_offer = _restrict_offer_zone_prices(offer, max_price)
        if restricted_offer is None:
            continue
        if restricted_offer.price > offer.price:
            heapq.heappush(
                held, (restricted_offer.price, next(held_counter), (backend, restricted_offer))
            )
        else:
            yield (backend, restricted_offer)
    while held:
        yield heapq.heappop(held)[2]


def _get_offer_sort_key(offer: InstanceOfferWithAvailability) -> tuple[bool, float]:
    return (not offer.availability.is_available(), offer.price)


def _split_offer_by_zone_price(
    offer: InstanceOfferWithAvailability,
) -> list[InstanceOfferWithAvailability]:
    """
    Returns the offer once per price of its availability zones, cheapest first, each time
    with the zones of that price. If no zone is left, returns the offer with no zones,
    for the backend to report it.
    """
    zone_prices = offer.availability_zone_prices or {}
    price_to_zones: dict[float, list[str]] = {}
    for zone in offer.availability_zones or []:
        price = zone_prices.get(zone)
        if price is not None:
            price_to_zones.setdefault(price, []).append(zone)
    zone_offers = []
    for price in sorted(price_to_zones) or [offer.price]:
        zone_offer = offer.model_copy()
        zone_offer.price = price
        zone_offer.availability_zones = price_to_zones.get(price, [])
        zone_offer.availability_zone_prices = dict.fromkeys(zone_offer.availability_zones, price)
        zone_offers.append(zone_offer)
    return zone_offers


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


def _filter_offers(
    offers: Iterable[Tuple[Backend, InstanceOfferWithAvailability]],
    backend_types: Optional[List[BackendType]] = None,
    regions: Optional[List[str]] = None,
    availability_zones: Optional[List[str]] = None,
    instance_types: Optional[List[str]] = None,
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
) -> Iterable[Tuple[Backend, InstanceOfferWithAvailability]]:
    """
    Returns a lazy iterable of backend offers satisfying `requirements` sorted by price.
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
    for backend, result in zip(backends, await asyncio.gather(*tasks, return_exceptions=True)):
        if isinstance(result, BackendError):
            logger.warning(
                "Failed to get offers from backend %s: %s",
                backend.TYPE,
                repr(result),
            )
            continue
        elif isinstance(result, BaseException):
            logger.error(
                "Got exception when requesting offers from backend %s",
                backend.TYPE,
                exc_info=result,
            )
            continue
        offers_by_backend.append(get_filtered_offers_with_backends(backend, result))
    return merge_offer_iterables(*offers_by_backend)


def get_offers_tracked(
    backend: Backend, requirements: Requirements, full_offers: bool, unallocated_resources: bool
) -> Iterator[InstanceOfferWithAvailability]:
    start = time.time()
    res = backend.compute().get_offers(requirements, full_offers, unallocated_resources)
    duration = time.time() - start
    logger.debug("Got offers from %s in %.6fs", backend.TYPE.value, duration)
    return res


def get_instance_offer_with_volumes_az(
    instance_offer: InstanceOfferWithAvailability,
    volumes: List[Volume],
) -> InstanceOfferWithAvailability:
    """
    Narrows the offer's zones to the zone of `volumes`, as `Compute.run_job()` does.
    Done before the offer is split by zone price, so that only the volumes' zone is tried.
    """
    if len(volumes) == 0:
        return instance_offer
    provisioning_data = volumes[0].provisioning_data
    if provisioning_data is None or provisioning_data.availability_zone is None:
        return instance_offer
    instance_offer = instance_offer.model_copy()
    if instance_offer.availability_zones is None:
        instance_offer.availability_zones = [provisioning_data.availability_zone]
    instance_offer.availability_zones = [
        z for z in instance_offer.availability_zones if z == provisioning_data.availability_zone
    ]
    return instance_offer
