from gpuhunt import AcceleratorVendor

from dstack._internal.core.models.instances import Gpu
from dstack._internal.server.testing.common import (
    get_instance_offer_with_availability,
    get_instance_offer_with_zone_prices,
)


class TestGpu:
    def test_no_vendor_nvidia(self):
        gpu = Gpu.model_validate(
            {
                "name": "T4",
                "memory_mib": 16,
            }
        )
        assert gpu.vendor == AcceleratorVendor.NVIDIA
        assert gpu.name == "T4"

    def test_no_vendor_tpu(self):
        gpu = Gpu.model_validate(
            {
                "name": "tpu-v3",
                "memory_mib": 0,
            }
        )
        assert gpu.vendor == AcceleratorVendor.GOOGLE
        assert gpu.name == "v3"

    def test_vendor_cast_to_enum(self):
        gpu = Gpu.model_validate(
            {
                "vendor": "AMD",
                "name": "MI300X",
                "memory_mib": 192,
            }
        )
        assert gpu.vendor == AcceleratorVendor.AMD
        assert gpu.name == "MI300X"


class TestInstanceOfferWithAvailabilityGetPriceRange:
    def test_returns_price_if_it_does_not_depend_on_zone(self):
        offer = get_instance_offer_with_availability(price=1.5, availability_zones=["a", "b"])
        assert offer.get_price_range() == (1.5, 1.5)

    def test_returns_lowest_and_highest_zone_price(self):
        offer = get_instance_offer_with_zone_prices({"a": 2.0, "b": 1.0, "c": 3.0})
        assert offer.get_price_range() == (1.0, 3.0)

    def test_returns_prices_of_the_zones_left_in_the_offer(self):
        offer = get_instance_offer_with_zone_prices({"a": 2.0, "b": 1.0, "c": 3.0})
        offer.availability_zones = ["a", "c"]
        assert offer.get_price_range() == (2.0, 3.0)

    def test_returns_price_if_no_zone_with_a_price_is_left(self):
        offer = get_instance_offer_with_zone_prices({"a": 2.0, "b": 1.0})
        offer.availability_zones = []
        assert offer.get_price_range() == (1.0, 1.0)
