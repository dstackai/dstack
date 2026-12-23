from collections.abc import Container, Generator
from contextlib import ExitStack, contextmanager
from typing import Any, Optional
from unittest.mock import Mock, patch

import botocore.exceptions

from dstack._internal.core.backends.aws.compute import AWSCompute
from dstack._internal.core.backends.aws.models import AWSAccessKeyCreds, AWSConfig
from dstack._internal.core.errors import SkipOffer
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.instances import InstanceOffer
from dstack._internal.server.testing.common import get_instance_offer_with_availability


class ZonePriceAws:
    """
    The AWS backend with AWS itself replaced, to test the server with spot prices per zone.

    `AWSCompute` is the real one: it makes the offers, restricts them to `max_price`,
    and picks the zones to launch in. The catalog has one spot offer per region
    of `zone_prices`, and the instance launches only in `zones_with_capacity`.
    """

    def __init__(
        self,
        zone_prices: dict[str, dict[str, float]],
        zones_with_capacity: Container[str],
        on_demand_prices: Optional[dict[str, float]] = None,
        skipped_regions: Container[str] = (),
    ):
        self.zone_prices = zone_prices
        self.zones_with_capacity = zones_with_capacity
        self.on_demand_prices = on_demand_prices or {}
        self.skipped_regions = skipped_regions
        self.attempts: list[tuple[str, float]] = []
        """The zone of every instance launch, and the price the offer was tried at"""
        self.create_instance_prices: list[float] = []
        """The price of the offer in every `create_instance()` call"""
        self.compute = AWSCompute(
            AWSConfig(
                creds=AWSAccessKeyCreds(access_key="test", secret_key="test"),
                regions=list(zone_prices),
            )
        )
        self.compute.session = Mock()
        self.compute.session.resource.return_value.create_instances.side_effect = (
            self._create_instances
        )
        self.backend = Mock()
        self.backend.TYPE = BackendType.AWS
        self.backend.compute.return_value = self.compute
        self._create_instance = self.compute.create_instance
        self._price: Optional[float] = None

    @contextmanager
    def patched(self) -> Generator[None]:
        compute = self.compute
        regions = list(self.zone_prices)
        compute_patches: list[tuple[str, dict[str, Any]]] = [
            ("_get_regions_to_quotas", {"return_value": dict.fromkeys(regions, {})}),
            (
                "_get_regions_to_zones",
                {
                    "return_value": {
                        region: {_get_zone_id(zone): zone for zone in zones}
                        for region, zones in self.zone_prices.items()
                    }
                },
            ),
            ("_get_maximum_efa_interfaces", {"return_value": 0}),
            (
                "_get_subnets_availability_zones",
                {
                    "side_effect": lambda subnets_ids, **kwargs: {
                        subnet_id: subnet_id.removeprefix("subnet-") for subnet_id in subnets_ids
                    }
                },
            ),
            ("_get_image_id_and_username", {"return_value": ("ami-1", "ubuntu")}),
            ("_create_security_group", {"return_value": "sg-1"}),
            ("create_instance", {"side_effect": self._create_instance_recorded}),
        ]
        with ExitStack() as stack:
            for target, kwargs in compute_patches:
                stack.enter_context(patch.object(compute, target, **kwargs))
            stack.enter_context(
                patch(
                    "dstack._internal.core.backends.aws.compute.get_catalog_offers",
                    return_value=self._get_catalog_offers(),
                )
            )
            stack.enter_context(
                patch(
                    "dstack._internal.core.backends.aws.compute.get_vpc_id_subnets_ids_or_error",
                    side_effect=lambda availability_zones, **kwargs: (
                        "vpc-1",
                        [f"subnet-{zone}" for zone in availability_zones],
                    ),
                )
            )
            yield

    def _get_catalog_offers(self) -> list[InstanceOffer]:
        offers = []
        for region, zone_prices in self.zone_prices.items():
            offers.append(
                _get_catalog_offer(
                    region=region,
                    price=min(zone_prices.values()),
                    spot=True,
                    backend_data={
                        "zone_prices": {
                            _get_zone_id(zone): price for zone, price in zone_prices.items()
                        }
                    },
                )
            )
            if region in self.on_demand_prices:
                offers.append(
                    _get_catalog_offer(
                        region=region,
                        price=self.on_demand_prices[region],
                        spot=False,
                        backend_data={},
                    )
                )
        # As the catalog: sorted by price
        return sorted(offers, key=lambda offer: offer.price)

    def _create_instance_recorded(self, instance_offer, *args, **kwargs):
        self.create_instance_prices.append(instance_offer.price)
        if instance_offer.region in self.skipped_regions:
            raise SkipOffer("region is skipped")
        self._price = instance_offer.price
        return self._create_instance(instance_offer, *args, **kwargs)

    def _create_instances(self, **kwargs):
        zone = kwargs["NetworkInterfaces"][0]["SubnetId"].removeprefix("subnet-")
        assert self._price is not None
        self.attempts.append((zone, self._price))
        if zone not in self.zones_with_capacity:
            raise botocore.exceptions.ClientError(
                {"Error": {"Code": "InsufficientInstanceCapacity", "Message": "No capacity"}},
                "RunInstances",
            )
        return [Mock(instance_id="i-1", capacity_reservation_id=None)]


def _get_zone_id(zone: str) -> str:
    return f"{zone}-id"


def _get_catalog_offer(region: str, price: float, spot: bool, backend_data: dict) -> InstanceOffer:
    offer = get_instance_offer_with_availability(
        backend=BackendType.AWS, region=region, price=price, spot=spot
    )
    return InstanceOffer(
        backend=offer.backend,
        instance=offer.instance,
        region=offer.region,
        price=offer.price,
        backend_data=backend_data,
    )
