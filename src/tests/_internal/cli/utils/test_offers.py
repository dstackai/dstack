import os
from unittest.mock import patch

import pytest
from rich.console import Console

from dstack._internal.cli.utils.offers import format_offer_price, print_offers_table
from dstack._internal.server.testing.common import (
    get_instance_offer_with_availability,
    get_instance_offer_with_zone_prices,
)


class TestFormatOfferPrice:
    def test_formats_price(self):
        offer = get_instance_offer_with_availability(price=1.17)
        assert format_offer_price(offer) == "$1.17"

    def test_formats_range_if_price_depends_on_zone(self):
        offer = get_instance_offer_with_zone_prices({"a": 2.0563, "b": 1.17, "c": 2.1143})
        assert format_offer_price(offer) == "$1.17..2.1143"

    def test_formats_price_if_all_zones_have_one_price(self):
        offer = get_instance_offer_with_zone_prices({"a": 1.17, "b": 1.17})
        assert format_offer_price(offer) == "$1.17"

    def test_formats_prices_of_the_zones_left_in_the_offer(self):
        # E.g. the offer is restricted to the zones of the profile
        offer = get_instance_offer_with_zone_prices({"a": 1.17, "b": 2.0563, "c": 2.1143})
        offer.availability_zones = ["b"]
        assert format_offer_price(offer) == "$2.0563"
        offer.availability_zones = ["c", "b"]
        assert format_offer_price(offer) == "$2.0563..2.1143"


class TestPrintOffersTable:
    @pytest.mark.parametrize("columns", [80, 110, 120])
    def test_prints_whole_price_range(self, columns: int):
        offers = [
            get_instance_offer_with_zone_prices({"a": 1.1793, "b": 2.1143}),
            get_instance_offer_with_availability(price=13.85),
        ]
        console = Console(width=columns, color_system=None)
        with (
            patch("dstack._internal.cli.utils.offers.console", console),
            patch(
                "dstack._internal.cli.utils.offers.shutil.get_terminal_size",
                return_value=os.terminal_size((columns, 40)),
            ),
            console.capture() as capture,
        ):
            print_offers_table(offers, total_offers=2, max_price=13.85, mute_tail_rows=False)
        output = capture.get()
        assert "$1.1793..2.1143 " in output
        assert "$13.85 " in output
