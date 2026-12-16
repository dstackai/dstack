from dstack._internal.cli.commands.offer import _print_offers_table
from dstack._internal.cli.utils.common import console
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.instances import (
    InstanceAvailability,
    InstanceOfferWithAvailability,
    InstanceType,
    Resources,
)

_FLEET_HINT_START = "Hint: Existing fleets are ignored"


def _get_offer(index: int) -> InstanceOfferWithAvailability:
    return InstanceOfferWithAvailability(
        backend=BackendType.AWS,
        instance=InstanceType(
            name=f"instance-{index}",
            resources=Resources(cpus=2, memory_mib=8192, spot=False, gpus=[]),
        ),
        region="us-east-1",
        price=float(index),
        availability=InstanceAvailability.AVAILABLE,
    )


def _get_max_price(offers: list[InstanceOfferWithAvailability]) -> float:
    return max((offer.price for offer in offers), default=0.0)


class TestPrintOffersTableFooter:
    def test_formats_max_price(self):
        offers = [_get_offer(1)]

        with console.capture() as capture:
            _print_offers_table(
                offers=offers,
                total_offers=10,
                max_price=16.94678,
                show_fleet_hint=False,
            )

        assert "Shown 1 of 10 offers, $16.9468 max" in capture.get()
