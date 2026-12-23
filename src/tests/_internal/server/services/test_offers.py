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
    get_offers_by_requirements,
    get_shared_instance_type,
)
from dstack._internal.server.testing.common import (
    get_instance_offer_with_availability,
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


def _get_offers(*prices: float, **kwargs) -> list[tuple[str, InstanceOfferWithAvailability]]:
    return [
        (f"offer-{number}", get_instance_offer_with_availability(price=price, **kwargs))
        for number, price in enumerate(prices)
    ]


def _take(offers_to_try: OffersToTry) -> tuple[str, float]:
    source, offer = next(offers_to_try)
    return source, offer.price


class TestOffersToTry:
    def test_returns_offers_in_order(self):
        offers = _get_offers(1, 2, 3)
        offers_to_try = OffersToTry(offers, max_offers=25)

        assert list(offers_to_try) == offers
        assert offers_to_try.offers_tried == 3
        assert not offers_to_try.limit_reached

    def test_stops_at_max_offers(self):
        offers = _get_offers(1, 2, 3)
        offers_to_try = OffersToTry(offers, max_offers=2)

        assert list(offers_to_try) == offers[:2]
        assert offers_to_try.offers_tried == 2
        assert offers_to_try.limit_reached

    def test_returns_offer_put_back_once_following_offers_are_not_cheaper(self):
        offers = _get_offers(1, 2, 4)
        offers_to_try = OffersToTry(offers, max_offers=25)

        assert _take(offers_to_try) == ("offer-0", 1)
        offers_to_try.retry_at_price(3)
        assert _take(offers_to_try) == ("offer-1", 2)
        assert _take(offers_to_try) == ("offer-0", 3)
        assert _take(offers_to_try) == ("offer-2", 4)
        with pytest.raises(StopIteration):
            next(offers_to_try)
        # The offer put back is a copy: the offer passed in keeps its price
        assert offers[0][1].price == 1

    def test_returns_offers_put_back_in_price_order(self):
        offers_to_try = OffersToTry(_get_offers(1, 2, 3), max_offers=25)

        assert _take(offers_to_try) == ("offer-0", 1)
        offers_to_try.retry_at_price(9)
        assert _take(offers_to_try) == ("offer-1", 2)
        offers_to_try.retry_at_price(5)
        assert _take(offers_to_try) == ("offer-2", 3)
        assert _take(offers_to_try) == ("offer-1", 5)
        offers_to_try.retry_at_price(7)
        assert _take(offers_to_try) == ("offer-1", 7)
        assert _take(offers_to_try) == ("offer-0", 9)

    def test_offer_put_back_before_an_offer_of_the_same_price(self):
        offers_to_try = OffersToTry(_get_offers(1, 2), max_offers=25)

        assert _take(offers_to_try) == ("offer-0", 1)
        offers_to_try.retry_at_price(2)
        assert _take(offers_to_try) == ("offer-0", 2)
        assert _take(offers_to_try) == ("offer-1", 2)

    def test_counts_offer_put_back_once_and_returns_it_after_limit_is_reached(self):
        offers_to_try = OffersToTry(_get_offers(1, 2, 3), max_offers=2)

        assert _take(offers_to_try) == ("offer-0", 1)
        offers_to_try.retry_at_price(5)
        assert _take(offers_to_try) == ("offer-1", 2)
        # The limit is reached: no new offer is taken, the offer put back is still tried
        assert _take(offers_to_try) == ("offer-0", 5)
        with pytest.raises(StopIteration):
            next(offers_to_try)
        assert offers_to_try.offers_tried == 2
        assert offers_to_try.limit_reached

    def test_skipped_offer_does_not_count(self):
        offers_to_try = OffersToTry(_get_offers(1, 2, 3), max_offers=2)

        assert _take(offers_to_try) == ("offer-0", 1)
        offers_to_try.skip()
        offers_to_try.skip()
        assert offers_to_try.offers_tried == 0
        assert _take(offers_to_try) == ("offer-1", 2)
        assert _take(offers_to_try) == ("offer-2", 3)
        assert offers_to_try.offers_tried == 2
        assert not offers_to_try.limit_reached

    def test_offer_skipped_after_it_was_tried_still_counts(self):
        offers_to_try = OffersToTry(_get_offers(1, 4), max_offers=1)

        assert _take(offers_to_try) == ("offer-0", 1)
        offers_to_try.retry_at_price(2)
        assert _take(offers_to_try) == ("offer-0", 2)
        offers_to_try.skip()
        assert offers_to_try.offers_tried == 1
        with pytest.raises(StopIteration):
            next(offers_to_try)
        assert offers_to_try.limit_reached

    def test_returns_available_offer_put_back_before_not_available_offers(self):
        offers = _get_offers(1) + [
            ("no-quota", get_instance_offer_with_availability(price=0.5)),
        ]
        offers[1][1].availability = InstanceAvailability.NO_QUOTA
        offers_to_try = OffersToTry(offers, max_offers=25)

        assert _take(offers_to_try) == ("offer-0", 1)
        offers_to_try.retry_at_price(2)
        assert _take(offers_to_try) == ("offer-0", 2)
        assert _take(offers_to_try) == ("no-quota", 0.5)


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
