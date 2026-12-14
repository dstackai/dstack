from itertools import product
from typing import Any, Dict, List, Optional, Union
from unittest.mock import Mock, patch

import gpuhunt
import pytest
from httpx2 import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.configurations import TaskConfiguration
from dstack._internal.core.models.instances import (
    Gpu,
    InstanceAvailability,
    InstanceOfferWithAvailability,
    InstanceType,
    Resources,
)
from dstack._internal.core.models.profiles import CreationPolicy, Profile
from dstack._internal.core.models.resources import GPUSpec, Range, ResourcesSpec
from dstack._internal.core.models.runs import RunSpec
from dstack._internal.core.models.users import GlobalRole, ProjectRole
from dstack._internal.server import settings
from dstack._internal.server.models import DecryptedString, FleetModel, ProjectModel
from dstack._internal.server.services import gpus as gpus_services
from dstack._internal.server.services.projects import add_project_member
from dstack._internal.server.testing.common import (
    create_fleet,
    create_instance,
    create_project,
    create_repo,
    create_user,
    get_auth_headers,
    get_fleet_spec,
    get_instance_offer_with_availability,
    get_run_spec,
    mock_lease,
)

pytestmark = pytest.mark.usefixtures("image_config_mock")


# GPU Test Fixtures and Helpers


async def gpu_test_setup(session: AsyncSession):
    """Common setup for GPU tests: user, project, repo, run_spec."""
    user = await create_user(session=session, global_role=GlobalRole.USER)
    project = await create_project(session=session, owner=user)
    await add_project_member(
        session=session, project=project, user=user, project_role=ProjectRole.USER
    )
    repo = await create_repo(session=session, project_id=project.id)
    run_spec = get_run_spec(run_name="test-run", repo_id=repo.name)
    return user, project, repo, run_spec


def create_gpu_offer(
    backend: BackendType,
    gpu_name: str,
    gpu_memory_mib: int,
    price: float,
    spot: bool = False,
    region: str = "us-west-2",
    availability: InstanceAvailability = InstanceAvailability.AVAILABLE,
    gpu_count: int = 1,
    instance_name: Optional[str] = None,
    vendor: gpuhunt.AcceleratorVendor = gpuhunt.AcceleratorVendor.NVIDIA,
) -> InstanceOfferWithAvailability:
    """Helper to create GPU offers with sensible defaults."""
    if instance_name is None:
        instance_name = f"{gpu_name.lower()}-instance"

    gpus = [Gpu(name=gpu_name, memory_mib=gpu_memory_mib, vendor=vendor) for _ in range(gpu_count)]
    cpus = max(4, gpu_count * 4)
    memory_mib = max(16384, gpu_count * 16384)

    return InstanceOfferWithAvailability(
        backend=backend,
        instance=InstanceType(
            name=instance_name,
            resources=Resources(cpus=cpus, memory_mib=memory_mib, spot=spot, gpus=gpus),
        ),
        region=region,
        price=price,
        availability=availability,
    )


async def create_gpu_pool_instance(
    session: AsyncSession,
    project: ProjectModel,
    fleet: FleetModel,
    name: str,
    gpu_name: str = "A100",
    gpu_memory_gib: float = 80,
    price: float = 5.0,
    backend: BackendType = BackendType.AWS,
    region: str = "us-west-2",
):
    """Helper to create an idle pool instance backed by a GPU offer."""
    offer = get_instance_offer_with_availability(
        backend=backend,
        region=region,
        gpu_count=1,
        gpu_name=gpu_name,
        gpu_memory_gib=gpu_memory_gib,
        cpu_count=8,
        memory_gib=64,
        price=price,
    )
    return await create_instance(
        session=session,
        project=project,
        fleet=fleet,
        name=name,
        backend=backend,
        region=region,
        offer=offer,
        price=price,
    )


def create_mock_backends_with_offers(
    offers_by_backend: Dict[BackendType, List[InstanceOfferWithAvailability]],
) -> List[Mock]:
    """Helper to create mocked backends with specific offers."""
    mocked_backends = []

    for backend_type, offers in offers_by_backend.items():
        backend_mock = Mock()
        backend_mock.TYPE = backend_type
        backend_mock.compute.return_value.get_offers.return_value = offers
        mocked_backends.append(backend_mock)

    return mocked_backends


async def call_gpus_api(
    client: AsyncClient,
    project_name: str,
    user_token: Union[DecryptedString, str],
    run_spec: RunSpec,
    group_by: Optional[List[str]] = None,
    full_offers: Optional[bool] = None,
    unallocated_resources: Optional[bool] = None,
    reverse: Optional[bool] = None,
):
    """Helper to call the GPUs API with standard parameters."""
    json_data: Dict[str, Any] = {"run_spec": run_spec.model_dump()}
    if group_by is not None:
        json_data["group_by"] = group_by
    if full_offers is not None:
        json_data["full_offers"] = full_offers
    if unallocated_resources is not None:
        json_data["unallocated_resources"] = unallocated_resources
    if reverse is not None:
        json_data["reverse"] = reverse

    return await client.post(
        f"/api/project/{project_name}/gpus/list",
        headers=get_auth_headers(user_token),
        json=json_data,
    )


class TestAvailabilitySetGrouping:
    @pytest.mark.parametrize("cpu", [False, True])
    @pytest.mark.parametrize("dimension", ["backend", "region", "spot", "count", "instance"])
    def test_different_statuses_do_not_merge_across_dimensions(self, cpu, dimension):
        available = create_gpu_offer(BackendType.NEBIUS, "H200", 144384, 2)
        unavailable = available.model_copy(deep=True)
        unavailable.availability = InstanceAvailability.NO_QUOTA
        if dimension == "backend":
            unavailable.backend = BackendType.AWS
        elif dimension == "region":
            unavailable.region = "other-region"
        elif dimension == "spot":
            unavailable.instance.resources.spot = True
        elif dimension == "count":
            unavailable.instance.resources.gpus *= 8
            unavailable.instance.resources.cpus *= 8
        else:
            unavailable.instance.name = "other-instance"

        if cpu:
            available.instance.resources.gpus = []
            unavailable.instance.resources.gpus = []
        group_offers = gpus_services._get_cpus_grouped if cpu else gpus_services._get_gpus_grouped
        rows = group_offers([available, unavailable], set(), reverse=False)

        assert [row.availability for row in rows] == [
            [InstanceAvailability.AVAILABLE],
            [InstanceAvailability.NO_QUOTA],
        ]

    @pytest.mark.parametrize("cpu", [False, True])
    @pytest.mark.parametrize("reverse_input", [False, True])
    @pytest.mark.parametrize(
        ("group_by", "expected_count"),
        [
            (set(), 1),
            ({"backend"}, 2),
            ({"backend", "region"}, 4),
            ({"count"}, 2),
            ({"backend", "count"}, 4),
            ({"backend", "region", "count"}, 8),
        ],
    )
    def test_identical_statuses_merge_across_unselected_dimensions(
        self, cpu, reverse_input, group_by, expected_count
    ):
        offers = []
        for backend, region, count, spot in product(
            [BackendType.AWS, BackendType.NEBIUS], ["east", "west"], [1, 8], [False, True]
        ):
            for status in ["not_available", "no_quota", "not_available"]:
                offer = create_gpu_offer(
                    backend,
                    "H200",
                    144384,
                    count * 2,
                    region=region,
                    gpu_count=count,
                    spot=spot,
                    availability=InstanceAvailability(status),
                )
                if cpu:
                    offer.instance.resources.gpus = []
                offers.append(offer)
        if reverse_input:
            offers.reverse()

        group_offers = gpus_services._get_cpus_grouped if cpu else gpus_services._get_gpus_grouped
        rows = group_offers(offers, group_by, reverse=False)

        assert len(rows) == expected_count * 2
        for row in rows:
            assert row.availability in [
                [InstanceAvailability.NO_QUOTA],
                [InstanceAvailability.NOT_AVAILABLE],
            ]
            assert set(row.spot) == {"on-demand", "spot"}
            if "count" in group_by:
                assert row.count.min == row.count.max
            else:
                assert row.count == Range[int](min=4 if cpu else 1, max=32 if cpu else 8)
            if "backend" in group_by:
                assert row.backend in {BackendType.AWS, BackendType.NEBIUS}
            else:
                assert set(row.backends or []) == {BackendType.AWS, BackendType.NEBIUS}
            if "region" in group_by:
                assert row.region in {"east", "west"}
            elif "backend" in group_by:
                assert row.regions == ["east", "west"]

    @pytest.mark.parametrize("cpu", [False, True])
    @pytest.mark.parametrize("reverse_input", [False, True])
    @pytest.mark.parametrize(
        ("group_by", "expected_count"),
        [
            (set(), 1),
            ({"backend"}, 2),
            ({"backend", "region"}, 4),
            ({"count"}, 2),
            ({"backend", "count"}, 4),
            ({"backend", "region", "count"}, 8),
        ],
    )
    def test_available_and_unknown_merge_with_actual_statuses_preserved(
        self, cpu, reverse_input, group_by, expected_count
    ):
        offers = []
        for backend, region, count, spot in product(
            [BackendType.AWS, BackendType.NEBIUS], ["east", "west"], [1, 8], [False, True]
        ):
            statuses = (
                ["unknown", "available", "unknown"]
                if spot
                else ["available" if count == 1 else "unknown"]
            )
            for status in statuses:
                offer = create_gpu_offer(
                    backend,
                    "H200",
                    144384,
                    count * 2,
                    region=region,
                    gpu_count=count,
                    spot=spot,
                    availability=InstanceAvailability(status),
                )
                if cpu:
                    offer.instance.resources.gpus = []
                offers.append(offer)
        if reverse_input:
            offers.reverse()
        original_statuses = [offer.availability for offer in offers]

        group_offers = gpus_services._get_cpus_grouped if cpu else gpus_services._get_gpus_grouped
        rows = group_offers(offers, group_by, reverse=False)

        assert len(rows) == expected_count
        assert all(
            row.availability == [InstanceAvailability.AVAILABLE, InstanceAvailability.UNKNOWN]
            for row in rows
        )
        assert all(set(row.spot) == {"on-demand", "spot"} for row in rows)
        assert [offer.availability for offer in offers] == original_statuses

    @pytest.mark.parametrize("cpu", [False, True])
    @pytest.mark.parametrize("status", ["available", "unknown"])
    def test_single_positive_status_is_preserved(self, cpu, status):
        offer = create_gpu_offer(
            BackendType.NEBIUS, "H200", 144384, 2, availability=InstanceAvailability(status)
        )
        if cpu:
            offer.instance.resources.gpus = []

        group_offers = gpus_services._get_cpus_grouped if cpu else gpus_services._get_gpus_grouped
        rows = group_offers([offer], set(), reverse=False)

        assert len(rows) == 1
        assert rows[0].availability == [InstanceAvailability(status)]

    @pytest.mark.parametrize("cpu", [False, True])
    @pytest.mark.parametrize("reverse_input", [False, True])
    def test_merging_available_and_unknown_keeps_other_status_distinctions(
        self, cpu, reverse_input
    ):
        offers = []
        for count, statuses in [
            (1, ["available", "no_quota"]),
            (2, ["unknown", "no_quota"]),
            (3, ["unknown", "available", "no_quota"]),
            (4, ["no_quota"]),
            (5, ["available", "no_balance"]),
            (6, ["unknown", "not_available"]),
            (7, ["idle"]),
            (8, ["available"]),
        ]:
            for status in statuses:
                offer = create_gpu_offer(
                    BackendType.NEBIUS,
                    "H200",
                    144384,
                    count * 2,
                    gpu_count=count,
                    availability=InstanceAvailability(status),
                )
                if cpu:
                    offer.instance.resources.gpus = []
                offers.append(offer)
        if reverse_input:
            offers.reverse()

        group_offers = gpus_services._get_cpus_grouped if cpu else gpus_services._get_gpus_grouped
        rows = group_offers(offers, set(), reverse=False)
        by_set = {tuple(av.value for av in row.availability): row for row in rows}

        assert set(by_set) == {
            ("available", "unknown"),
            ("no_quota",),
            ("no_balance",),
            ("not_available",),
            ("idle",),
        }
        merged = by_set[("available", "unknown")]
        assert merged.count == Range[int](min=4 if cpu else 1, max=32 if cpu else 8)
        quota = by_set[("no_quota",)]
        assert quota.count == Range[int](min=4 if cpu else 1, max=16 if cpu else 4)

    @pytest.mark.parametrize("cpu", [False, True])
    @pytest.mark.parametrize("reverse_input", [False, True])
    def test_distinct_statuses_keep_their_own_resources_and_prices(self, cpu, reverse_input):
        offers = []
        for count, statuses in [
            (1, ["not_available", "no_quota", "no_quota"]),
            (2, ["no_quota", "not_available"]),
            (4, ["no_quota"]),
            (8, ["not_available"]),
        ]:
            for status in statuses:
                offer = create_gpu_offer(
                    BackendType.NEBIUS,
                    "H200",
                    144384,
                    count * count,
                    gpu_count=count,
                    region=f"region-{count}",
                    availability=InstanceAvailability(status),
                )
                if cpu:
                    offer.instance.resources.gpus = []
                offers.append(offer)
        if reverse_input:
            offers.reverse()

        group_offers = gpus_services._get_cpus_grouped if cpu else gpus_services._get_gpus_grouped
        rows = group_offers(offers, {"backend"}, reverse=False)
        by_set = {tuple(av.value for av in row.availability): row for row in rows}

        assert len(rows) == 2
        quota = by_set[("no_quota",)]
        assert quota.count == Range[int](min=4 if cpu else 1, max=16 if cpu else 4)
        assert quota.price == Range[float](min=1, max=16 if cpu else 4)
        assert quota.regions == ["region-1", "region-2", "region-4"]
        capacity = by_set[("not_available",)]
        assert capacity.count == Range[int](min=4 if cpu else 1, max=32 if cpu else 8)
        assert capacity.price == Range[float](min=1, max=64 if cpu else 8)
        assert capacity.regions == ["region-1", "region-2", "region-8"]

    @pytest.mark.parametrize(
        "group_by",
        [
            set(),
            {"backend"},
            {"backend", "region"},
            {"count"},
            {"backend", "count"},
            {"backend", "region", "count"},
        ],
    )
    def test_available_single_gpu_is_separate_from_unavailable_eight_gpus(self, group_by):
        offers = [
            create_gpu_offer(BackendType.NEBIUS, "H200", 144384, 2),
            create_gpu_offer(
                BackendType.NEBIUS,
                "H200",
                144384,
                16,
                gpu_count=8,
                availability=InstanceAvailability.NOT_AVAILABLE,
            ),
        ]
        rows = gpus_services._get_gpus_grouped(offers, group_by, reverse=False)

        assert [(row.count.min, row.count.max, row.availability) for row in rows] == [
            (1, 1, [InstanceAvailability.AVAILABLE]),
            (8, 8, [InstanceAvailability.NOT_AVAILABLE]),
        ]


class TestListGpus:
    def test_reverse_sorts_by_whole_offer_price(self):
        offers = [
            create_gpu_offer(BackendType.AWS, "H100", 81920, 8, gpu_count=8),
            create_gpu_offer(BackendType.AWS, "A10", 24576, 2),
        ]
        groups = gpus_services._get_gpus_grouped(offers, set(), reverse=True)
        assert [group.name for group in groups] == ["H100", "A10"]
        assert groups[0].price.min == 1
        assert groups[0].offer_price is not None
        assert groups[0].offer_price.min == 8

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize("reverse", [None, False, True])
    @pytest.mark.parametrize(
        "group_by",
        [
            [],
            ["backend"],
            ["backend", "region"],
            ["count"],
            ["backend", "count"],
            ["backend", "region", "count"],
        ],
    )
    async def test_price_order(
        self, test_db, session: AsyncSession, client: AsyncClient, reverse, group_by
    ):
        user, project, _, run_spec = await gpu_test_setup(session)
        offers = [
            create_gpu_offer(BackendType.AWS, "A10", 24576, 2),
            create_gpu_offer(BackendType.AWS, "H100", 81920, 2),
            create_gpu_offer(BackendType.AWS, "H200", 144384, 5),
            create_gpu_offer(BackendType.AWS, "A10", 24576, 12, gpu_count=2),
            create_gpu_offer(BackendType.AWS, "H100", 81920, 16, gpu_count=2),
            create_gpu_offer(
                BackendType.AWS, "L4", 24576, 0.5, availability=InstanceAvailability.UNKNOWN
            ),
            create_gpu_offer(
                BackendType.AWS, "T4", 16384, 100, availability=InstanceAvailability.NO_QUOTA
            ),
        ]
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease(create_mock_backends_with_offers({BackendType.AWS: offers})),
        ):
            response = await call_gpus_api(
                client, project.name, user.token, run_spec, group_by=group_by, reverse=reverse
            )

        assert response.status_code == 200, response.json()
        assert "cpus" not in response.json()
        gpus = response.json()["gpus"]
        if "count" in group_by:
            expected = (
                ["H100", "A10", "H200", "A10", "H100", "L4", "T4"]
                if reverse
                else ["L4", "A10", "H100", "H200", "A10", "H100", "T4"]
            )
        else:
            expected = (
                ["H200", "H100", "A10", "L4", "T4"]
                if reverse
                else ["L4", "A10", "H100", "H200", "T4"]
            )
            h100 = next(gpu for gpu in gpus if gpu["name"] == "H100")
            assert h100["price"] == {"min": 2, "max": 8}
            assert h100["offer_price"] == {"min": 2, "max": 16}
        assert [gpu["name"] for gpu in gpus] == expected

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize(
        ("group_by", "prices"),
        [
            ([], [(1, 4), (10, 10)]),
            (["backend"], [(1, 4), (10, 10)]),
            (["backend", "region"], [(1, 4), (2, 2), (10, 10)]),
            (["count"], [(1, 2), (4, 4), (10, 10)]),
            (["backend", "count"], [(1, 2), (4, 4), (10, 10)]),
            (["backend", "region", "count"], [(1, 1), (2, 2), (4, 4), (10, 10)]),
        ],
    )
    async def test_cpu_groups(
        self, test_db, session: AsyncSession, client: AsyncClient, reverse, group_by, prices
    ):
        user, project, _, run_spec = await gpu_test_setup(session)
        run_spec.configuration.resources = ResourcesSpec.unconstrained()
        run_spec.configuration.resources.gpu = GPUSpec(count=Range[int](min=0, max=0))
        aws = [
            get_instance_offer_with_availability(
                cpu_count=2, memory_gib=4, price=1, region="west"
            ),
            get_instance_offer_with_availability(
                cpu_count=8, memory_gib=16, price=4, region="west", spot=True
            ),
            get_instance_offer_with_availability(
                cpu_count=2, memory_gib=8, price=2, region="east"
            ),
        ]
        for offer, arch in zip(aws, ["x86", "arm", "x86"]):
            offer.instance.resources.cpu_arch = gpuhunt.CPUArchitecture(arch)
        unavailable = get_instance_offer_with_availability(
            backend=BackendType.AZURE,
            cpu_count=4,
            memory_gib=8,
            price=10,
            region="east",
            availability=InstanceAvailability.NO_QUOTA,
        )
        unavailable.instance.resources.cpu_arch = gpuhunt.CPUArchitecture.X86
        mocked_backends = create_mock_backends_with_offers(
            {BackendType.AWS: aws, BackendType.AZURE: [unavailable]}
        )
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease(mocked_backends),
        ):
            response = await call_gpus_api(
                client,
                project.name,
                user.token,
                run_spec,
                group_by=group_by,
                reverse=reverse,
                full_offers=True,
            )

        assert response.status_code == 200, response.json()
        assert response.json()["gpus"] == []
        cpus = response.json()["cpus"]
        # Availability takes priority over descending price, just as for GPU groups.
        expected_prices = list(reversed(prices[:-1])) + prices[-1:] if reverse else prices
        assert [group["price"] for group in cpus] == [
            {"min": low, "max": high} for low, high in expected_prices
        ]
        if not group_by:
            assert cpus == [
                {
                    "cpu_arch": ["arm", "x86"],
                    "count": {"min": 2, "max": 8},
                    "memory_mib": {"min": 4096, "max": 16384},
                    "price": {"min": 1, "max": 4},
                    "availability": ["available"],
                    "spot": ["on-demand", "spot"],
                    "backends": ["aws"],
                },
                {
                    "cpu_arch": ["x86"],
                    "count": {"min": 4, "max": 4},
                    "memory_mib": {"min": 8192, "max": 8192},
                    "price": {"min": 10, "max": 10},
                    "availability": ["no_quota"],
                    "spot": ["on-demand"],
                    "backends": ["azure"],
                },
            ]
        if "count" in group_by:
            assert all(group["count"]["min"] == group["count"]["max"] for group in cpus)
        if "backend" in group_by:
            assert all("backend" in group and "backends" not in group for group in cpus)
        if "region" in group_by:
            assert all("region" in group and "regions" not in group for group in cpus)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_if_not_project_member(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        run_spec = get_run_spec(run_name="test-run", repo_id="test-repo")
        response = await call_gpus_api(client, project.name, user.token, run_spec)
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_gpus_without_group_by(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user, project, repo, run_spec = await gpu_test_setup(session)

        offer_aws = create_gpu_offer(BackendType.AWS, "T4", 16384, 0.50, spot=False)
        offer_runpod = create_gpu_offer(
            BackendType.RUNPOD, "RTX4090", 24576, 0.35, spot=True, region="us-east-1"
        )
        offers_by_backend = {BackendType.AWS: [offer_aws], BackendType.RUNPOD: [offer_runpod]}
        mocked_backends = create_mock_backends_with_offers(offers_by_backend)

        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease(mocked_backends),
        ):
            response = await call_gpus_api(client, project.name, user.token, run_spec)

        assert response.status_code == 200
        response_data = response.json()
        assert "gpus" in response_data
        assert isinstance(response_data["gpus"], list)
        assert len(response_data["gpus"]) >= 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(
        ("body_full_offers", "expected_full_offers"),
        [
            pytest.param(None, False, id="omitted-defaults-to-false"),
            pytest.param(True, True, id="true"),
            pytest.param(False, False, id="false"),
        ],
    )
    async def test_forwards_full_offers_to_compute_get_offers(
        self,
        test_db,
        session: AsyncSession,
        client: AsyncClient,
        body_full_offers: Optional[bool],
        expected_full_offers: bool,
    ):
        user, project, repo, run_spec = await gpu_test_setup(session)
        offer = create_gpu_offer(BackendType.AWS, "T4", 16384, 0.50)
        mocked_backends = create_mock_backends_with_offers({BackendType.AWS: [offer]})

        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease(mocked_backends),
        ):
            response = await call_gpus_api(
                client, project.name, user.token, run_spec, full_offers=body_full_offers
            )

        assert response.status_code == 200, response.json()
        get_offers_mock = mocked_backends[0].compute.return_value.get_offers
        get_offers_mock.assert_called()
        # get_offers is called as get_offers(requirements, full_offers)
        assert all(
            call_args.args[1] is expected_full_offers
            for call_args in get_offers_mock.call_args_list
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(
        ("body_unallocated_resources", "expected_unallocated_resources"),
        [
            pytest.param(None, False, id="omitted-defaults-to-false"),
            pytest.param(True, True, id="true"),
            pytest.param(False, False, id="false"),
        ],
    )
    async def test_forwards_unallocated_resources_to_compute_get_offers(
        self,
        test_db,
        session: AsyncSession,
        client: AsyncClient,
        body_unallocated_resources: Optional[bool],
        expected_unallocated_resources: bool,
    ):
        user, project, repo, run_spec = await gpu_test_setup(session)
        offer = create_gpu_offer(BackendType.AWS, "T4", 16384, 0.50)
        mocked_backends = create_mock_backends_with_offers({BackendType.AWS: [offer]})

        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease(mocked_backends),
        ):
            response = await call_gpus_api(
                client,
                project.name,
                user.token,
                run_spec,
                unallocated_resources=body_unallocated_resources,
            )

        assert response.status_code == 200, response.json()
        get_offers_mock = mocked_backends[0].compute.return_value.get_offers
        get_offers_mock.assert_called()
        # get_offers is called as get_offers(requirements, full_offers, unallocated_resources)
        assert all(
            call_args.args[2] is expected_unallocated_resources
            for call_args in get_offers_mock.call_args_list
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_filters_gpus_by_multiple_specified_fleets(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user, project, repo, _ = await gpu_test_setup(session)
        await create_fleet(
            session=session,
            project=project,
            spec=get_fleet_spec(profile=Profile(backends=[BackendType.AWS])),
            name="aws-fleet",
        )
        await create_fleet(
            session=session,
            project=project,
            spec=get_fleet_spec(profile=Profile(backends=[BackendType.RUNPOD])),
            name="runpod-fleet",
        )
        await create_fleet(
            session=session,
            project=project,
            spec=get_fleet_spec(profile=Profile(backends=[BackendType.VASTAI])),
            name="vastai-fleet",
        )
        run_spec = get_run_spec(
            run_name="test-run",
            repo_id=repo.name,
            configuration=TaskConfiguration(
                commands=[":"],
                image="scratch",
                user="root",
                fleets=["aws-fleet", "runpod-fleet"],
            ),
        )

        offers_by_backend = {
            BackendType.AWS: [create_gpu_offer(BackendType.AWS, "T4", 16384, 0.50)],
            BackendType.RUNPOD: [
                create_gpu_offer(
                    BackendType.RUNPOD,
                    "RTX4090",
                    24576,
                    0.35,
                    region="us-east-1",
                )
            ],
            BackendType.VASTAI: [create_gpu_offer(BackendType.VASTAI, "A100", 81920, 1.20)],
        }
        mocked_backends = create_mock_backends_with_offers(offers_by_backend)

        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease(mocked_backends),
        ):
            response = await call_gpus_api(
                client,
                project.name,
                user.token,
                run_spec,
                group_by=["backend"],
            )

        assert response.status_code == 200
        response_data = response.json()
        assert {gpu["backend"] for gpu in response_data["gpus"]} == {"aws", "runpod"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_includes_backend_offers_when_creation_policy_reuse_or_create(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user, project, repo, _ = await gpu_test_setup(session)
        fleet = await create_fleet(session=session, project=project, name="pool-fleet")
        await create_gpu_pool_instance(session, project, fleet, name="pool-instance")

        offers_by_backend = {
            BackendType.AWS: [create_gpu_offer(BackendType.AWS, "L4", 24576, 1.0)]
        }
        mocked_backends = create_mock_backends_with_offers(offers_by_backend)

        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease(mocked_backends),
        ):
            run_spec = get_run_spec(run_name="test-run", repo_id=repo.name)
            response = await call_gpus_api(client, project.name, user.token, run_spec)

        assert response.status_code == 200
        assert {gpu["name"] for gpu in response.json()["gpus"]} == {"A100", "L4"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_skips_backend_offers_when_creation_policy_reuse(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user, project, repo, _ = await gpu_test_setup(session)
        fleet = await create_fleet(session=session, project=project, name="pool-fleet")
        await create_gpu_pool_instance(session, project, fleet, name="pool-instance")

        offers_by_backend = {
            BackendType.AWS: [create_gpu_offer(BackendType.AWS, "L4", 24576, 1.0)]
        }
        mocked_backends = create_mock_backends_with_offers(offers_by_backend)

        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease(mocked_backends),
        ):
            # reuse skips backend offers, keeping only the existing instance.
            run_spec = get_run_spec(
                run_name="test-run",
                repo_id=repo.name,
                profile=Profile(name="default", creation_policy=CreationPolicy.REUSE),
            )
            response = await call_gpus_api(client, project.name, user.token, run_spec)

        assert response.status_code == 200
        assert {gpu["name"] for gpu in response.json()["gpus"]} == {"A100"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_uses_targeted_instance_offers_when_instances_specified(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user, project, repo, _ = await gpu_test_setup(session)
        fleet = await create_fleet(session=session, project=project, name="pool-fleet")
        await create_gpu_pool_instance(session, project, fleet, name="targeted-instance")
        await create_gpu_pool_instance(
            session, project, fleet, name="other-instance", gpu_name="H100"
        )
        run_spec = get_run_spec(
            run_name="test-run",
            repo_id=repo.name,
            profile=Profile.model_validate(
                {"name": "default", "instances": ["targeted-instance"]}
            ),
        )

        offers_by_backend = {
            BackendType.AWS: [create_gpu_offer(BackendType.AWS, "L4", 24576, 1.0)]
        }
        mocked_backends = create_mock_backends_with_offers(offers_by_backend)

        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease(mocked_backends),
        ):
            response = await call_gpus_api(client, project.name, user.token, run_spec)

        assert response.status_code == 200
        # Only the selected instance's GPU is listed: not the other instance, not backend offers.
        assert {gpu["name"] for gpu in response.json()["gpus"]} == {"A100"}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_empty_gpus_when_no_offers(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(run_name="test-run", repo_id=repo.name)

        backend_mock_aws = Mock()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock_aws]),
        ):
            backend_mock_aws.TYPE = BackendType.AWS
            backend_mock_aws.compute.return_value.get_offers.return_value = []

            response = await client.post(
                f"/api/project/{project.name}/gpus/list",
                headers=get_auth_headers(user.token),
                json={"run_spec": run_spec.model_dump()},
            )

        assert response.status_code == 200
        response_data = response.json()
        assert "gpus" in response_data
        assert isinstance(response_data["gpus"], list)
        assert len(response_data["gpus"]) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_invalid_group_by_rejected(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        """Test that invalid group_by values are properly rejected."""
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(run_name="test-run", repo_id=repo.name)

        response = await client.post(
            f"/api/project/{project.name}/gpus/list",
            headers=get_auth_headers(user.token),
            json={"run_spec": run_spec.model_dump(), "group_by": ["invalid_field"]},
        )
        assert response.status_code == 422
        assert "validation error" in response.text.lower() or "invalid" in response.text.lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_region_without_backend_rejected(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user, project, repo, run_spec = await gpu_test_setup(session)

        response = await call_gpus_api(
            client, project.name, user.token, run_spec, group_by=["region"]
        )

        assert response.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_run_fleets_limit_does_not_require_fleets(
        self, test_db, session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(settings, "SERVER_RUN_FLEETS_LIMIT", 1)
        user, project, _, run_spec = await gpu_test_setup(session)

        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([]),
        ):
            response = await call_gpus_api(client, project.name, user.token, run_spec)

        assert response.status_code == 200, response.json()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_run_fleets_limit_rejects_too_many_fleets(
        self, test_db, session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(settings, "SERVER_RUN_FLEETS_LIMIT", 1)
        user, project, repo, _ = await gpu_test_setup(session)
        run_spec = get_run_spec(
            repo_id=repo.name, profile=Profile(name="default", fleets=["fleet-1", "fleet-2"])
        )

        response = await call_gpus_api(client, project.name, user.token, run_spec)

        assert response.status_code == 400
        assert "The maximum is 1" in response.json()["detail"][0]["msg"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_exact_aggregation_values(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        """Test exact aggregation values with precise validation (no >= or <=)."""
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(run_name="test-run", repo_id=repo.name)

        offer_t4_spot = InstanceOfferWithAvailability(
            backend=BackendType.AWS,
            instance=InstanceType(
                name="g4dn.xlarge",
                resources=Resources(
                    cpus=4,
                    memory_mib=16384,
                    spot=True,
                    gpus=[
                        Gpu(name="T4", memory_mib=16384, vendor=gpuhunt.AcceleratorVendor.NVIDIA)
                    ],
                ),
            ),
            region="us-west-2",
            price=0.30,
            availability=InstanceAvailability.AVAILABLE,
        )
        offer_t4_ondemand = InstanceOfferWithAvailability(
            backend=BackendType.AWS,
            instance=InstanceType(
                name="g4dn.2xlarge",
                resources=Resources(
                    cpus=8,
                    memory_mib=32768,
                    spot=False,
                    gpus=[
                        Gpu(name="T4", memory_mib=16384, vendor=gpuhunt.AcceleratorVendor.NVIDIA)
                    ],
                ),
            ),
            region="us-west-2",
            price=0.60,
            availability=InstanceAvailability.AVAILABLE,
        )
        offer_t4_quota = InstanceOfferWithAvailability(
            backend=BackendType.AWS,
            instance=InstanceType(
                name="g4dn.4xlarge",
                resources=Resources(
                    cpus=16,
                    memory_mib=65536,
                    spot=True,
                    gpus=[
                        Gpu(name="T4", memory_mib=16384, vendor=gpuhunt.AcceleratorVendor.NVIDIA)
                    ],
                ),
            ),
            region="us-east-1",
            price=0.45,
            availability=InstanceAvailability.NO_QUOTA,
        )
        offer_t4_multi = InstanceOfferWithAvailability(
            backend=BackendType.AWS,
            instance=InstanceType(
                name="g4dn.12xlarge",
                resources=Resources(
                    cpus=48,
                    memory_mib=196608,
                    spot=False,
                    gpus=[
                        Gpu(name="T4", memory_mib=16384, vendor=gpuhunt.AcceleratorVendor.NVIDIA),
                        Gpu(name="T4", memory_mib=16384, vendor=gpuhunt.AcceleratorVendor.NVIDIA),
                        Gpu(name="T4", memory_mib=16384, vendor=gpuhunt.AcceleratorVendor.NVIDIA),
                        Gpu(name="T4", memory_mib=16384, vendor=gpuhunt.AcceleratorVendor.NVIDIA),
                    ],
                ),
            ),
            region="us-west-2",
            price=2.40,
            availability=InstanceAvailability.AVAILABLE,
        )

        offer_runpod_rtx_east = create_gpu_offer(
            BackendType.RUNPOD, "RTX4090", 24576, 0.75, spot=True, region="us-east-1"
        )
        offer_runpod_rtx_eu = create_gpu_offer(
            BackendType.RUNPOD, "RTX4090", 24576, 0.65, spot=False, region="eu-west-1"
        )
        offer_runpod_t4_east = create_gpu_offer(
            BackendType.RUNPOD, "T4", 16384, 0.25, spot=True, region="us-east-1"
        )

        backend_mock_aws = Mock()
        backend_mock_runpod = Mock()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock_aws, backend_mock_runpod]),
        ):
            backend_mock_aws.TYPE = BackendType.AWS
            backend_mock_aws.compute.return_value.get_offers.return_value = [
                offer_t4_spot,
                offer_t4_ondemand,
                offer_t4_quota,
                offer_t4_multi,
            ]

            backend_mock_runpod.TYPE = BackendType.RUNPOD
            backend_mock_runpod.compute.return_value.get_offers.return_value = [
                offer_runpod_rtx_east,
                offer_runpod_rtx_eu,
                offer_runpod_t4_east,
            ]

            response = await client.post(
                f"/api/project/{project.name}/gpus/list",
                headers=get_auth_headers(user.token),
                json={"run_spec": run_spec.model_dump()},
            )
            assert response.status_code == 200
            data = response.json()

            assert len(data["gpus"]) == 3

            t4_gpu = next((gpu for gpu in data["gpus"] if gpu["name"] == "T4"), None)
            rtx_gpu = next((gpu for gpu in data["gpus"] if gpu["name"] == "RTX4090"), None)

            assert t4_gpu is not None
            assert rtx_gpu is not None

            assert t4_gpu["price"]["min"] == 0.25
            assert t4_gpu["price"]["max"] == 0.60
            assert set(t4_gpu["backends"]) == {"aws", "runpod"}

            assert rtx_gpu["price"]["min"] == 0.65
            assert rtx_gpu["price"]["max"] == 0.75
            assert set(rtx_gpu["backends"]) == {"runpod"}

            response_count_grouped = await client.post(
                f"/api/project/{project.name}/gpus/list",
                headers=get_auth_headers(user.token),
                json={"run_spec": run_spec.model_dump(), "group_by": ["count"]},
            )
            assert response_count_grouped.status_code == 200
            count_grouped_data = response_count_grouped.json()

            assert len(count_grouped_data["gpus"]) == 4

            t4_single_group = None
            t4_multi_group = None
            rtx_single_group = None

            for gpu in count_grouped_data["gpus"]:
                if (
                    gpu["name"] == "T4"
                    and gpu["count"] == {"min": 1, "max": 1}
                    and gpu["availability"] == ["available"]
                ):
                    t4_single_group = gpu
                elif gpu["name"] == "T4" and gpu["count"]["min"] == 4 and gpu["count"]["max"] == 4:
                    t4_multi_group = gpu
                elif (
                    gpu["name"] == "RTX4090"
                    and gpu["count"]["min"] == 1
                    and gpu["count"]["max"] == 1
                ):
                    rtx_single_group = gpu

            assert t4_single_group is not None
            assert t4_multi_group is not None
            assert rtx_single_group is not None

            assert t4_single_group["price"]["min"] == 0.25
            assert t4_single_group["price"]["max"] == 0.60
            assert t4_multi_group["price"]["min"] == 0.60
            assert t4_multi_group["price"]["max"] == 0.60
            assert rtx_single_group["price"]["min"] == 0.65
            assert rtx_single_group["price"]["max"] == 0.75

            assert set(t4_single_group["backends"]) == {"aws", "runpod"}
            assert set(t4_multi_group["backends"]) == {"aws"}

            response_backend = await client.post(
                f"/api/project/{project.name}/gpus/list",
                headers=get_auth_headers(user.token),
                json={"run_spec": run_spec.model_dump(), "group_by": ["backend"]},
            )
            assert response_backend.status_code == 200
            backend_data = response_backend.json()

            assert len(backend_data["gpus"]) == 4

            t4_runpod = next(
                (
                    gpu
                    for gpu in backend_data["gpus"]
                    if gpu["name"] == "T4" and gpu.get("backend") == "runpod"
                ),
                None,
            )
            t4_aws = next(
                (
                    gpu
                    for gpu in backend_data["gpus"]
                    if gpu["name"] == "T4" and gpu.get("backend") == "aws"
                ),
                None,
            )
            rtx_runpod = next(
                (
                    gpu
                    for gpu in backend_data["gpus"]
                    if gpu["name"] == "RTX4090" and gpu.get("backend") == "runpod"
                ),
                None,
            )

            assert t4_runpod is not None
            assert t4_aws is not None
            assert rtx_runpod is not None

            assert t4_aws["price"] == {"min": 0.30, "max": 0.60}
            assert t4_aws["count"] == {"min": 1, "max": 4}
            assert t4_runpod["price"] == {"min": 0.25, "max": 0.25}
            assert rtx_runpod["price"] == {"min": 0.65, "max": 0.75}

            response_region = await client.post(
                f"/api/project/{project.name}/gpus/list",
                headers=get_auth_headers(user.token),
                json={"run_spec": run_spec.model_dump(), "group_by": ["backend", "region"]},
            )
            assert response_region.status_code == 200
            region_data = response_region.json()

            assert len(region_data["gpus"]) == 5

            t4_aws_uswest2 = next(
                (
                    gpu
                    for gpu in region_data["gpus"]
                    if gpu["name"] == "T4"
                    and gpu.get("backend") == "aws"
                    and gpu.get("region") == "us-west-2"
                ),
                None,
            )
            t4_runpod_useast1 = next(
                (
                    gpu
                    for gpu in region_data["gpus"]
                    if gpu["name"] == "T4"
                    and gpu.get("backend") == "runpod"
                    and gpu.get("region") == "us-east-1"
                ),
                None,
            )

            rtx_runpod_useast1 = next(
                (
                    gpu
                    for gpu in region_data["gpus"]
                    if gpu["name"] == "RTX4090"
                    and gpu.get("backend") == "runpod"
                    and gpu.get("region") == "us-east-1"
                ),
                None,
            )
            rtx_runpod_euwest1 = next(
                (
                    gpu
                    for gpu in region_data["gpus"]
                    if gpu["name"] == "RTX4090"
                    and gpu.get("backend") == "runpod"
                    and gpu.get("region") == "eu-west-1"
                ),
                None,
            )

            assert t4_aws_uswest2 is not None
            assert t4_runpod_useast1 is not None
            assert rtx_runpod_useast1 is not None
            assert rtx_runpod_euwest1 is not None

            assert t4_aws_uswest2["backend"] == "aws"
            assert t4_aws_uswest2["region"] == "us-west-2"
            assert t4_aws_uswest2["price"]["min"] == 0.30
            assert t4_aws_uswest2["price"]["max"] == 0.60

            assert t4_runpod_useast1["backend"] == "runpod"
            assert t4_runpod_useast1["region"] == "us-east-1"
            assert t4_runpod_useast1["price"]["min"] == 0.25
            assert t4_runpod_useast1["price"]["max"] == 0.25

            assert rtx_runpod_useast1["backend"] == "runpod"
            assert rtx_runpod_useast1["region"] == "us-east-1"
            assert rtx_runpod_useast1["price"]["min"] == 0.75
            assert rtx_runpod_useast1["price"]["max"] == 0.75

            assert rtx_runpod_euwest1["backend"] == "runpod"
            assert rtx_runpod_euwest1["region"] == "eu-west-1"
            assert rtx_runpod_euwest1["price"]["min"] == 0.65
            assert rtx_runpod_euwest1["price"]["max"] == 0.65
