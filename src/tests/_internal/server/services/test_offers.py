import uuid
from collections import deque
from contextlib import asynccontextmanager
from typing import Optional
from unittest.mock import Mock

import gpuhunt
import pytest

from dstack._internal.core.errors import BackendError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.instances import (
    Disk,
    Gpu,
    InstanceOfferWithAvailability,
    InstanceType,
    Resources,
)
from dstack._internal.core.models.profiles import Profile
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import Requirements
from dstack._internal.core.models.volumes import DaytonaVolumeConfiguration
from dstack._internal.server.models import BackendModel, DecryptedString, ProjectModel
from dstack._internal.server.services import offers as offers_services
from dstack._internal.server.services.offers import (
    _create_plan_offers_cache,
    _get_offers_by_requirements,
    get_offers_by_requirements,
    get_plan_offers_by_requirements,
    get_shared_instance_type,
    pop_next_offer,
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


def _pop(offers: deque, deferred_offers: list, new_offers_allowed: bool = True):
    backend_with_offer = pop_next_offer(offers, deferred_offers, new_offers_allowed)
    if backend_with_offer is None:
        return None
    return backend_with_offer[0], backend_with_offer[1].price


class TestGetOffersByRequirementsCompleteness:
    @pytest.mark.asyncio
    async def test_complete_if_all_backends_return_offers(self):
        aws_backend_mock = Mock()
        aws_backend_mock.TYPE = BackendType.AWS
        aws_backend_mock.compute.return_value.get_offers.return_value = []
        res = await _get_offers_by_requirements(
            backends=[aws_backend_mock],
            profile=Profile(name="test"),
            requirements=Requirements(resources=ResourcesSpec()),
        )
        assert res.offers == []
        assert res.complete

    @pytest.mark.asyncio
    @pytest.mark.parametrize("error", [BackendError("rate limited"), RuntimeError("bug")])
    async def test_incomplete_if_backend_fails(self, error: Exception):
        aws_backend_mock = Mock()
        aws_backend_mock.TYPE = BackendType.AWS
        aws_offer = get_instance_offer_with_availability(backend=BackendType.AWS)
        aws_backend_mock.compute.return_value.get_offers.return_value = [aws_offer]
        runpod_backend_mock = Mock()
        runpod_backend_mock.TYPE = BackendType.RUNPOD
        runpod_backend_mock.compute.return_value.get_offers.side_effect = error
        res = await _get_offers_by_requirements(
            backends=[aws_backend_mock, runpod_backend_mock],
            profile=Profile(name="test"),
            requirements=Requirements(resources=ResourcesSpec()),
        )
        assert res.offers == [(aws_backend_mock, aws_offer)]
        assert not res.complete


def make_project() -> ProjectModel:
    return ProjectModel(
        id=uuid.uuid4(),
        name="test",
        backends=[
            BackendModel(
                id=uuid.uuid4(),
                type=BackendType.AWS,
                config="{}",
                auth=DecryptedString(plaintext="{}"),
            )
        ],
    )


def iter_raising(error: Exception):
    """Returns an iterator that raises `error` when consumed, like lazy backend offers."""
    raise error
    yield


def make_requirements(gpu: Optional[int] = None) -> Requirements:
    return Requirements(
        resources=ResourcesSpec.model_validate({} if gpu is None else {"gpu": gpu})
    )


class FakeTimer:
    def __init__(self):
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


class TestGetPlanOffersByRequirements:
    @pytest.fixture
    def timer(self, monkeypatch: pytest.MonkeyPatch) -> FakeTimer:
        timer = FakeTimer()
        monkeypatch.setattr(
            offers_services, "_plan_offers_cache", _create_plan_offers_cache(100, timer=timer)
        )
        return timer

    @pytest.fixture
    def aws_backend(self) -> Mock:
        backend = Mock()
        backend.TYPE = BackendType.AWS
        backend.compute.return_value.get_offers.side_effect = lambda *args: [
            get_instance_offer_with_availability(backend=BackendType.AWS)
        ]
        return backend

    @pytest.fixture
    def lease(self, monkeypatch: pytest.MonkeyPatch, aws_backend: Mock) -> Mock:
        @asynccontextmanager
        async def lease_project_backends(project):
            yield [aws_backend]

        lease = Mock(side_effect=lease_project_backends)
        monkeypatch.setattr(
            "dstack._internal.server.services.backends.cache.lease_project_backends", lease
        )
        return lease

    @pytest.mark.asyncio
    async def test_caches_offers_for_ttl(self, timer: FakeTimer, lease: Mock):
        project = make_project()
        offers = await get_plan_offers_by_requirements(
            project, Profile(name="p"), make_requirements()
        )
        timer.now += offers_services._PLAN_OFFERS_TTL - 1
        cached_offers = await get_plan_offers_by_requirements(
            project, Profile(name="p"), make_requirements()
        )
        assert len(offers) == 1
        assert cached_offers is offers
        assert lease.call_count == 1
        timer.now += 1
        await get_plan_offers_by_requirements(project, Profile(name="p"), make_requirements())
        assert lease.call_count == 2

    @pytest.mark.asyncio
    async def test_caches_incomplete_offers_briefly(
        self, timer: FakeTimer, lease: Mock, aws_backend: Mock
    ):
        failing_backend = Mock()
        failing_backend.TYPE = BackendType.GCP
        failing_backend.compute.return_value.get_offers.side_effect = BackendError("rate limited")

        @asynccontextmanager
        async def lease_project_backends(project):
            yield [aws_backend, failing_backend]

        lease.side_effect = lease_project_backends
        project = make_project()
        offers = await get_plan_offers_by_requirements(
            project, Profile(name="p"), make_requirements()
        )
        assert len(offers) == 1
        timer.now += offers_services._PLAN_OFFERS_INCOMPLETE_TTL - 1
        await get_plan_offers_by_requirements(project, Profile(name="p"), make_requirements())
        assert lease.call_count == 1
        timer.now += 1
        await get_plan_offers_by_requirements(project, Profile(name="p"), make_requirements())
        assert lease.call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("timer")
    @pytest.mark.parametrize(
        ("profile", "requirements", "kwargs"),
        [
            pytest.param(Profile(name="p"), make_requirements(gpu=1), {}, id="requirements"),
            pytest.param(
                Profile(name="p", regions=["us-east-1"]), make_requirements(), {}, id="regions"
            ),
            pytest.param(
                Profile(name="p"), make_requirements(), {"max_offers": 10}, id="max_offers"
            ),
            pytest.param(Profile(name="p"), make_requirements(), {"blocks": 2}, id="blocks"),
            pytest.param(
                Profile(name="p"), make_requirements(), {"multinode": True}, id="multinode"
            ),
            pytest.param(
                Profile(name="p"), make_requirements(), {"full_offers": True}, id="full_offers"
            ),
            pytest.param(
                Profile(name="p"),
                make_requirements(),
                {"unallocated_resources": True},
                id="unallocated_resources",
            ),
            pytest.param(
                Profile(name="p", regions=[]), make_requirements(), {}, id="empty_vs_no_regions"
            ),
        ],
    )
    async def test_recomputes_for_different_inputs(
        self, lease: Mock, profile: Profile, requirements: Requirements, kwargs: dict
    ):
        project = make_project()
        await get_plan_offers_by_requirements(project, Profile(name="p"), make_requirements())
        await get_plan_offers_by_requirements(project, profile, requirements, **kwargs)
        assert lease.call_count == 2

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("timer")
    async def test_ignores_profile_differences_not_affecting_offers(self, lease: Mock):
        project = make_project()
        await get_plan_offers_by_requirements(
            project, Profile(name="p", regions=["us-east-1", "eu-west-1"]), make_requirements()
        )
        await get_plan_offers_by_requirements(
            project,
            Profile(name="other", idle_duration=600, regions=["eu-west-1", "us-east-1"]),
            make_requirements(),
        )
        assert lease.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("timer")
    async def test_caches_empty_offers(self, lease: Mock, aws_backend: Mock):
        aws_backend.compute.return_value.get_offers.side_effect = lambda *args: []
        project = make_project()
        assert (
            await get_plan_offers_by_requirements(project, Profile(name="p"), make_requirements())
            == []
        )
        await get_plan_offers_by_requirements(project, Profile(name="p"), make_requirements())
        assert lease.call_count == 1

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("timer")
    async def test_does_not_cache_errors(self, lease: Mock, aws_backend: Mock):
        aws_backend.compute.return_value.get_offers.side_effect = [
            iter_raising(RuntimeError("bug")),
            [get_instance_offer_with_availability(backend=BackendType.AWS)],
        ]
        project = make_project()
        with pytest.raises(RuntimeError):
            await get_plan_offers_by_requirements(project, Profile(name="p"), make_requirements())
        offers = await get_plan_offers_by_requirements(
            project, Profile(name="p"), make_requirements()
        )
        assert len(offers) == 1

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("timer")
    async def test_keeps_complete_offers_over_incomplete(self):
        cache = offers_services._plan_offers_cache
        assert cache is not None
        complete = offers_services._PlanOffersCacheEntry(offers=[], complete=True)
        incomplete = offers_services._PlanOffersCacheEntry(offers=[], complete=False)
        offers_services._put_plan_offers(cache, "key", complete)
        offers_services._put_plan_offers(cache, "key", incomplete)
        assert cache["key"] is complete

    @pytest.mark.asyncio
    @pytest.mark.usefixtures("timer")
    @pytest.mark.parametrize(
        ("config", "auth"),
        [
            pytest.param('{"regions": ["us-west-2"]}', "{}", id="config"),
            pytest.param("{}", '{"key": "rotated"}', id="auth"),
        ],
    )
    async def test_recomputes_if_backend_changes(self, lease: Mock, config: str, auth: str):
        project = make_project()
        await get_plan_offers_by_requirements(project, Profile(name="p"), make_requirements())
        project.backends[0].config = config
        project.backends[0].auth = DecryptedString(plaintext=auth)
        await get_plan_offers_by_requirements(project, Profile(name="p"), make_requirements())
        assert lease.call_count == 2

    @pytest.mark.asyncio
    async def test_does_not_cache_results_over_limit(
        self, lease: Mock, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(offers_services, "_plan_offers_cache", _create_plan_offers_cache(1))
        project = make_project()
        requirements = make_requirements()
        lease_backends = [Mock(TYPE=BackendType.AWS), Mock(TYPE=BackendType.GCP)]
        for backend in lease_backends:
            backend.compute.return_value.get_offers.return_value = [
                get_instance_offer_with_availability(backend=backend.TYPE)
            ]

        @asynccontextmanager
        async def lease_project_backends(project):
            yield lease_backends

        lease.side_effect = lease_project_backends
        await get_plan_offers_by_requirements(project, Profile(name="p"), requirements)
        await get_plan_offers_by_requirements(project, Profile(name="p"), requirements)
        assert lease.call_count == 2

    @pytest.mark.asyncio
    async def test_does_not_cache_if_disabled(self, lease: Mock, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(offers_services, "_plan_offers_cache", _create_plan_offers_cache(0))
        project = make_project()
        await get_plan_offers_by_requirements(project, Profile(name="p"), make_requirements())
        await get_plan_offers_by_requirements(project, Profile(name="p"), make_requirements())
        assert lease.call_count == 2


class TestPopNextOffer:
    def test_pops_deferred_offer_once_next_offer_is_not_cheaper(self):
        offers = deque(_get_offers(1, 2, 3, 4))
        deferred_offers = _get_offers(3)

        assert _pop(offers, deferred_offers) == ("offer-0", 1)
        assert _pop(offers, deferred_offers) == ("offer-1", 2)
        # Of two offers of the same price, the deferred one is first
        assert _pop(offers, deferred_offers) == ("offer-0", 3)
        assert _pop(offers, deferred_offers) == ("offer-2", 3)
        assert _pop(offers, deferred_offers) == ("offer-3", 4)
        assert _pop(offers, deferred_offers) is None

    def test_pops_cheapest_deferred_offer_first(self):
        deferred_offers = _get_offers(9, 5, 7)

        assert _pop(deque(), deferred_offers) == ("offer-1", 5)
        assert _pop(deque(), deferred_offers) == ("offer-2", 7)
        assert _pop(deque(), deferred_offers) == ("offer-0", 9)
        assert _pop(deque(), deferred_offers) is None

    def test_pops_only_deferred_offers_if_new_offers_not_allowed(self):
        offers = deque(_get_offers(1, 2))
        deferred_offers = _get_offers(5)

        assert _pop(offers, deferred_offers, new_offers_allowed=False) == ("offer-0", 5)
        assert _pop(offers, deferred_offers, new_offers_allowed=False) is None
        assert len(offers) == 2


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
