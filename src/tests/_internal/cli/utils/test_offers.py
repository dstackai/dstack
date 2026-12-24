from dstack._internal.cli.utils.offers import format_offer_price
from dstack._internal.server.testing.common import (
    get_instance_offer_with_availability,
    get_instance_offer_with_zone_prices,
)


class TestFormatOfferPrice:
    def test_formats_price(self):
        offer = get_instance_offer_with_availability(price=1.5)
        assert format_offer_price(offer) == "$1.5"

    def test_formats_range_if_price_depends_on_zone(self):
        offer = get_instance_offer_with_zone_prices({"a": 2.0563, "b": 1.17, "c": 2.1143})
        assert format_offer_price(offer) == "$1.17..2.1143"
