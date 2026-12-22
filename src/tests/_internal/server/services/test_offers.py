from typing import Optional
from unittest.mock import Mock

import gpuhunt
import pytest

from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.instances import (
    Disk,
    Gpu,
    InstanceAvailability,
    InstanceOfferWithAvailability,
    InstanceType,
    Resources,
)
from dstack._internal.core.models.profiles import Profile
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import Requirements
from dstack._internal.core.models.volumes import DaytonaVolumeConfiguration
from dstack._internal.server.services.offers import (
    OffersToTry,
    get_offer_max_price,
    get_offers_by_requirements,
    get_shared_instance_type,
)
from dstack._internal.server.testing.common import (
    get_instance_offer_with_availability,
    get_instance_offer_with_zone_prices,
    get_kubernetes_volume_configuration,
    get_volume,
    get_volume_configuration,
)


class TestGetOffersByRequirements:
    @pytest.mark.asyncio
    async def test_returns_all_offers(self):
        profile = Profile(name="test")
        requirements = Requirements(resources=ResourcesSpec())
        aws_backend_mock = Mock()
        aws_backend_mock.TYPE = BackendType.AWS
        aws_offer = get_instance_offer_with_availability(backend=BackendType.AWS)
        aws_backend_mock.compute.return_value.get_offers.return_value = [aws_offer]
        runpod_backend_mock = Mock()
        runpod_backend_mock.TYPE = BackendType.RUNPOD
        runpod_offer = get_instance_offer_with_availability(backend=BackendType.RUNPOD)
        runpod_backend_mock.compute.return_value.get_offers.return_value = [runpod_offer]
        res = await get_offers_by_requirements(
            backends=[aws_backend_mock, runpod_backend_mock],
            profile=profile,
            requirements=requirements,
        )
        assert res == [(aws_backend_mock, aws_offer), (runpod_backend_mock, runpod_offer)]

    @pytest.mark.asyncio
    async def test_returns_multinode_offers(self):
        profile = Profile(name="test")
        requirements = Requirements(resources=ResourcesSpec())
        aws_backend_mock = Mock()
        aws_backend_mock.TYPE = BackendType.AWS
        aws_offer = get_instance_offer_with_availability(backend=BackendType.AWS)
        aws_backend_mock.compute.return_value.get_offers.return_value = [aws_offer]
        vastai_backend_mock = Mock()
        vastai_backend_mock.TYPE = BackendType.VASTAI
        vastai_offer = get_instance_offer_with_availability(backend=BackendType.VASTAI)
        vastai_backend_mock.compute.return_value.get_offers.return_value = [vastai_offer]
        res = await get_offers_by_requirements(
            backends=[aws_backend_mock, vastai_backend_mock],
            profile=profile,
            requirements=requirements,
            multinode=True,
        )
        assert res == [(aws_backend_mock, aws_offer)]

    @pytest.mark.asyncio
    async def test_returns_create_instance_support_offers(self):
        profile = Profile(name="test")
        requirements = Requirements(resources=ResourcesSpec())
        aws_backend_mock = Mock()
        aws_backend_mock.TYPE = BackendType.AWS
        aws_offer = get_instance_offer_with_availability(backend=BackendType.AWS, price=1)
        aws_backend_mock.compute.return_value.get_offers.return_value = [aws_offer]
        runpod_backend_mock = Mock()
        runpod_backend_mock.TYPE = BackendType.RUNPOD
        runpod_offer = get_instance_offer_with_availability(backend=BackendType.RUNPOD, price=2)
        runpod_backend_mock.compute.return_value.get_offers.return_value = [runpod_offer]
        # Wrapper backends are kept, and their offers are filtered by base backend.
        dstack_backend_mock = Mock()
        dstack_backend_mock.TYPE = BackendType.DSTACK
        dstack_gcp_offer = get_instance_offer_with_availability(backend=BackendType.GCP, price=3)
        dstack_vastai_offer = get_instance_offer_with_availability(
            backend=BackendType.VASTAI, price=4
        )
        dstack_backend_mock.compute.return_value.get_offers.return_value = [
            dstack_gcp_offer,
            dstack_vastai_offer,
        ]
        res = await get_offers_by_requirements(
            backends=[aws_backend_mock, runpod_backend_mock, dstack_backend_mock],
            profile=profile,
            requirements=requirements,
            create_instance_support=True,
        )
        assert res == [(aws_backend_mock, aws_offer), (dstack_backend_mock, dstack_gcp_offer)]

    @pytest.mark.asyncio
    async def test_returns_volume_offers(self):
        profile = Profile(name="test")
        requirements = Requirements(resources=ResourcesSpec())
        aws_backend_mock = Mock()
        aws_backend_mock.TYPE = BackendType.AWS
        aws_offer = get_instance_offer_with_availability(backend=BackendType.AWS)
        aws_backend_mock.compute.return_value.get_offers.return_value = [aws_offer]
        runpod_backend_mock = Mock()
        runpod_backend_mock.TYPE = BackendType.RUNPOD
        runpod_offer1 = get_instance_offer_with_availability(
            backend=BackendType.RUNPOD, region="eu"
        )
        runpod_offer2 = get_instance_offer_with_availability(
            backend=BackendType.RUNPOD, region="us"
        )
        runpod_backend_mock.compute.return_value.get_offers.return_value = [
            runpod_offer1,
            runpod_offer2,
        ]
        res = await get_offers_by_requirements(
            backends=[aws_backend_mock, runpod_backend_mock],
            profile=profile,
            requirements=requirements,
            volumes=[
                [
                    get_volume(
                        configuration=get_volume_configuration(
                            backend=BackendType.RUNPOD, region="us"
                        )
                    )
                ]
            ],
        )
        assert res == [(runpod_backend_mock, runpod_offer2)]

    @pytest.mark.asyncio
    async def test_global_volume_matches_cpu_and_gpu_regions(self):
        daytona_backend = Mock(TYPE=BackendType.DAYTONA)
        cpu_offer = get_instance_offer_with_availability(backend=BackendType.DAYTONA, region="us")
        gpu_offer = get_instance_offer_with_availability(
            backend=BackendType.DAYTONA, region="earth", gpu_count=1
        )
        daytona_backend.compute.return_value.get_offers.return_value = [cpu_offer, gpu_offer]
        aws_backend = Mock(TYPE=BackendType.AWS)
        aws_offer = get_instance_offer_with_availability(backend=BackendType.AWS, region="us")
        aws_backend.compute.return_value.get_offers.return_value = [aws_offer]

        offers = await get_offers_by_requirements(
            backends=[daytona_backend, aws_backend],
            profile=Profile(),
            requirements=Requirements(resources=ResourcesSpec()),
            volumes=[[get_volume(configuration=DaytonaVolumeConfiguration())]],
        )

        assert offers == [(daytona_backend, cpu_offer), (daytona_backend, gpu_offer)]

    @pytest.mark.asyncio
    async def test_returns_volume_offers_without_region(self):
        profile = Profile(name="test")
        requirements = Requirements(resources=ResourcesSpec())
        aws_backend_mock = Mock()
        aws_backend_mock.TYPE = BackendType.AWS
        aws_offer = get_instance_offer_with_availability(backend=BackendType.AWS)
        aws_backend_mock.compute.return_value.get_offers.return_value = [aws_offer]
        kubernetes_backend_mock = Mock()
        kubernetes_backend_mock.TYPE = BackendType.KUBERNETES
        kubernetes_offer = get_instance_offer_with_availability(
            backend=BackendType.KUBERNETES,
            region="",
            availability_zones=None,
        )
        kubernetes_backend_mock.compute.return_value.get_offers.return_value = [
            kubernetes_offer,
            get_instance_offer_with_availability(
                backend=BackendType.KUBERNETES, region="other-cluster"
            ),
        ]
        res = await get_offers_by_requirements(
            backends=[aws_backend_mock, kubernetes_backend_mock],
            profile=profile,
            requirements=requirements,
            volumes=[[get_volume(configuration=get_kubernetes_volume_configuration())]],
        )
        assert res == [(kubernetes_backend_mock, kubernetes_offer)]

    @pytest.mark.asyncio
    async def test_returns_az_offers(self):
        profile = Profile(name="test", availability_zones=["az1", "az3"])
        requirements = Requirements(resources=ResourcesSpec())
        aws_backend_mock = Mock()
        aws_backend_mock.TYPE = BackendType.AWS
        aws_offer1 = get_instance_offer_with_availability(
            backend=BackendType.AWS, availability_zones=["az1"]
        )
        aws_offer2 = get_instance_offer_with_availability(
            backend=BackendType.AWS, availability_zones=["az2"]
        )
        aws_offer3 = get_instance_offer_with_availability(
            backend=BackendType.AWS, availability_zones=["az2", "az3"]
        )
        expected_aws_offer3 = aws_offer3.model_copy()
        expected_aws_offer3.availability_zones = ["az3"]
        aws_offer4 = get_instance_offer_with_availability(
            backend=BackendType.AWS, availability_zones=None
        )
        aws_backend_mock.compute.return_value.get_offers.return_value = [
            aws_offer1,
            aws_offer2,
            aws_offer3,
            aws_offer4,
        ]
        res = await get_offers_by_requirements(
            backends=[aws_backend_mock],
            profile=profile,
            requirements=requirements,
        )
        assert res == [(aws_backend_mock, aws_offer1), (aws_backend_mock, expected_aws_offer3)]

    @pytest.mark.asyncio
    async def test_returns_az_offers_ignoring_case(self):
        profile = Profile(name="test", availability_zones=["AZ1"])
        requirements = Requirements(resources=ResourcesSpec())
        aws_backend_mock = Mock()
        aws_backend_mock.TYPE = BackendType.AWS
        aws_offer = get_instance_offer_with_availability(
            backend=BackendType.AWS, availability_zones=["az1", "az2"]
        )
        # The offer keeps the zone spelling reported by the backend.
        expected_aws_offer = aws_offer.model_copy()
        expected_aws_offer.availability_zones = ["az1"]
        aws_backend_mock.compute.return_value.get_offers.return_value = [aws_offer]
        res = await get_offers_by_requirements(
            backends=[aws_backend_mock],
            profile=profile,
            requirements=requirements,
        )
        assert res == [(aws_backend_mock, expected_aws_offer)]

    @pytest.mark.asyncio
    async def test_returns_no_offers_for_multinode_instance_mounts_and_non_multinode_backend(self):
        # Regression test for https://github.com/dstackai/dstack/issues/2211
        profile = Profile(name="test", backends=[BackendType.RUNPOD])
        requirements = Requirements(resources=ResourcesSpec())
        aws_backend_mock = Mock()
        aws_backend_mock.TYPE = BackendType.AWS
        aws_offer = get_instance_offer_with_availability(backend=BackendType.AWS)
        aws_backend_mock.compute.return_value.get_offers.return_value = [aws_offer]
        runpod_backend_mock = Mock()
        runpod_backend_mock.TYPE = BackendType.RUNPOD
        runpod_offer = get_instance_offer_with_availability(backend=BackendType.RUNPOD)
        runpod_backend_mock.compute.return_value.get_offers.return_value = [runpod_offer]
        res = await get_offers_by_requirements(
            backends=[aws_backend_mock, runpod_backend_mock],
            profile=profile,
            requirements=requirements,
            multinode=True,
            instance_mounts=True,
        )
        assert res == []

    @pytest.mark.asyncio
    async def test_restricts_offer_to_zones_within_max_price(self):
        profile = Profile(name="test")
        requirements = Requirements(resources=ResourcesSpec(), max_price=2.0)
        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_zone_prices({"a": 1.0, "b": 2.0, "c": 3.0})
        ]
        res = await get_offers_by_requirements(
            backends=[backend_mock],
            profile=profile,
            requirements=requirements,
        )
        assert len(res) == 1
        offer = res[0][1]
        assert offer.price == 1.0
        assert offer.availability_zones == ["a", "b"]
        assert offer.availability_zone_prices == {"a": 1.0, "b": 2.0}

    @pytest.mark.asyncio
    async def test_offer_has_lowest_price_of_selected_zones_and_offers_stay_sorted_by_price(self):
        profile = Profile(name="test", availability_zones=["b", "c"])
        requirements = Requirements(resources=ResourcesSpec())
        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_zone_prices({"a": 1.0, "b": 3.0}, region="region-1"),
            get_instance_offer_with_zone_prices({"c": 2.0}, region="region-2"),
        ]
        res = await get_offers_by_requirements(
            backends=[backend_mock],
            profile=profile,
            requirements=requirements,
        )
        assert [(o.region, o.price, o.availability_zone_prices) for _, o in res] == [
            ("region-2", 2.0, {"c": 2.0}),
            ("region-1", 3.0, {"b": 3.0}),
        ]

    @pytest.mark.asyncio
    async def test_excludes_offer_with_no_selected_zone_within_max_price(self):
        profile = Profile(name="test", availability_zones=["b"])
        requirements = Requirements(resources=ResourcesSpec(), max_price=2.0)
        backend_mock = Mock()
        backend_mock.TYPE = BackendType.AWS
        backend_mock.compute.return_value.get_offers.return_value = [
            get_instance_offer_with_zone_prices({"a": 1.0, "b": 3.0})
        ]
        res = await get_offers_by_requirements(
            backends=[backend_mock],
            profile=profile,
            requirements=requirements,
        )
        assert res == []


class TestGetSharedInstanceType:
    def test_returns_share_of_resources(self):
        instance_type = InstanceType(
            name="arm-instance",
            resources=Resources(
                cpu_arch=gpuhunt.CPUArchitecture.ARM,
                cpus=72,
                memory_mib=480 * 1024,
                gpus=[Gpu(name="GH200", memory_mib=96 * 1024)] * 4,
                spot=True,
                disk=Disk(size_mib=500 * 1024),
            ),
        )

        shared_instance_type = get_shared_instance_type(instance_type, blocks=2, total_blocks=4)

        assert shared_instance_type == InstanceType(
            name="arm-instance",
            resources=Resources(
                cpu_arch=gpuhunt.CPUArchitecture.ARM,
                cpus=36,
                memory_mib=240 * 1024,
                gpus=[Gpu(name="GH200", memory_mib=96 * 1024)] * 2,
                spot=True,
                disk=Disk(size_mib=500 * 1024),
            ),
        )


def _get_tried(
    offers_to_try: OffersToTry[str],
) -> list[tuple[str, float, Optional[list[str]]]]:
    return [(source, o.price, o.availability_zones) for source, o in offers_to_try]


def _keep_zones(zones: list[str]):
    def restrict_zones(offer: InstanceOfferWithAvailability) -> InstanceOfferWithAvailability:
        offer = offer.model_copy()
        offer.availability_zones = [z for z in offer.availability_zones or [] if z in zones]
        return offer

    return restrict_zones


class TestOffersToTry:
    def test_returns_zone_prices_of_all_offers_in_price_order(self):
        offers = [
            ("A", get_instance_offer_with_zone_prices({"a": 1.0, "b": 4.0, "c": 4.0})),
            ("B", get_instance_offer_with_zone_prices({"d": 2.0, "e": 3.0})),
            ("C", get_instance_offer_with_availability(price=5.0)),
        ]
        offers_to_try = OffersToTry(offers, max_offers=25)
        tried_offers = list(offers_to_try)
        assert [(s, o.price, o.availability_zones) for s, o in tried_offers] == [
            ("A", 1.0, ["a"]),
            ("B", 2.0, ["d"]),
            ("B", 3.0, ["e"]),
            ("A", 4.0, ["b", "c"]),
            ("C", 5.0, None),
        ]
        # Each is the offer with only the zones of that price
        assert [o.availability_zone_prices for _, o in tried_offers] == [
            {"a": 1.0},
            {"d": 2.0},
            {"e": 3.0},
            {"b": 4.0, "c": 4.0},
            None,
        ]
        assert offers_to_try.offers_tried == 3
        assert not offers_to_try.limit_reached

    def test_counts_offer_once_and_returns_all_zone_prices_of_offers_within_limit(self):
        offers = [
            ("A", get_instance_offer_with_zone_prices({"a": 1.0, "b": 4.0})),
            ("B", get_instance_offer_with_zone_prices({"c": 2.0})),
            ("C", get_instance_offer_with_zone_prices({"d": 3.0})),
        ]
        offers_to_try = OffersToTry(offers, max_offers=2)
        assert _get_tried(offers_to_try) == [
            ("A", 1.0, ["a"]),
            ("B", 2.0, ["c"]),
            ("A", 4.0, ["b"]),
        ]
        assert offers_to_try.offers_tried == 2
        assert offers_to_try.limit_reached

    def test_skipped_offer_does_not_count_and_its_other_prices_are_not_returned(self):
        offers = [
            ("A", get_instance_offer_with_zone_prices({"a": 1.0, "b": 4.0})),
            ("B", get_instance_offer_with_zone_prices({"c": 2.0})),
            ("C", get_instance_offer_with_zone_prices({"d": 3.0})),
        ]
        offers_to_try = OffersToTry(offers, max_offers=2)
        source, offer = next(offers_to_try)
        assert (source, offer.price) == ("A", 1.0)
        offers_to_try.skip()
        assert [(source, offer.price) for source, offer in offers_to_try] == [
            ("B", 2.0),
            ("C", 3.0),
        ]
        assert offers_to_try.offers_tried == 2
        assert not offers_to_try.limit_reached

    def test_offer_skipped_after_it_was_tried_still_counts(self):
        offers = [
            ("A", get_instance_offer_with_zone_prices({"a": 1.0, "b": 4.0})),
            ("B", get_instance_offer_with_zone_prices({"c": 5.0})),
        ]
        offers_to_try = OffersToTry(offers, max_offers=1)
        assert next(offers_to_try)[1].price == 1.0
        assert next(offers_to_try)[1].price == 4.0
        offers_to_try.skip()
        assert next(offers_to_try, None) is None
        assert offers_to_try.offers_tried == 1
        assert offers_to_try.limit_reached

    def test_restricts_zones_of_offers_within_limit_only(self):
        offers = [
            ("A", get_instance_offer_with_zone_prices({"a": 1.0, "b": 4.0})),
            ("B", get_instance_offer_with_zone_prices({"c": 2.0, "d": 2.5})),
            ("C", get_instance_offer_with_zone_prices({"e": 3.0})),
        ]
        restrict_zones = Mock(side_effect=_keep_zones(["b", "d", "e"]))
        offers_to_try = OffersToTry(offers, max_offers=2, restrict_zones=restrict_zones)
        # The first two offers are tried, as if each were tried in all its zones at once.
        assert _get_tried(offers_to_try) == [("B", 2.5, ["d"]), ("A", 4.0, ["b"])]
        assert offers_to_try.offers_tried == 2
        assert offers_to_try.limit_reached
        assert [c.args[0].availability_zones for c in restrict_zones.call_args_list] == [
            ["a", "b"],
            ["c", "d"],
        ]

    def test_returns_offers_whose_price_does_not_depend_on_zone_as_they_are(self):
        offer = get_instance_offer_with_availability(price=1.0, availability_zones=["a", "b"])
        restrict_zones = Mock(side_effect=_keep_zones(["b"]))
        offers_to_try = OffersToTry([("A", offer)], max_offers=1, restrict_zones=restrict_zones)
        assert next(offers_to_try)[1] is offer
        restrict_zones.assert_not_called()

    @pytest.mark.parametrize("zones", [[], ["zone-with-no-price"]])
    def test_returns_offer_left_with_no_zone_with_no_zones(self, zones: list[str]):
        offer = get_instance_offer_with_zone_prices({"a": 1.0})

        def restrict_zones(offer: InstanceOfferWithAvailability) -> InstanceOfferWithAvailability:
            offer = offer.model_copy()
            offer.availability_zones = zones
            return offer

        offers_to_try = OffersToTry([("A", offer)], max_offers=25, restrict_zones=restrict_zones)
        assert _get_tried(offers_to_try) == [("A", 1.0, [])]
        assert offers_to_try.offers_tried == 1

    def test_returns_available_offers_before_not_available_ones(self):
        offers = [
            ("A", get_instance_offer_with_zone_prices({"a": 1.0, "b": 3.0})),
            (
                "B",
                get_instance_offer_with_availability(
                    price=2.0, availability=InstanceAvailability.NO_QUOTA
                ),
            ),
        ]
        prices = [offer.price for _, offer in OffersToTry(offers, max_offers=25)]
        assert prices == [1.0, 3.0, 2.0]

    def test_keeps_order_of_offers_whose_price_does_not_depend_on_zone(self):
        offers = [
            ("A", get_instance_offer_with_availability(price=3.0)),
            ("B", get_instance_offer_with_availability(price=1.0)),
            ("C", get_instance_offer_with_availability(price=2.0)),
        ]
        prices = [offer.price for _, offer in OffersToTry(offers, max_offers=25)]
        assert prices == [3.0, 1.0, 2.0]


class TestGetOfferMaxPrice:
    def test_returns_highest_zone_price(self):
        offer = get_instance_offer_with_zone_prices({"a": 1.0, "b": 3.0})
        assert get_offer_max_price(offer) == 3.0

    def test_returns_price_if_it_does_not_depend_on_zone(self):
        offer = get_instance_offer_with_availability(price=2.0)
        assert get_offer_max_price(offer) == 2.0
