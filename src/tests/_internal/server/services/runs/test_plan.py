import copy
from unittest.mock import AsyncMock, Mock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import EntityReference
from dstack._internal.core.models.configurations import (
    NodeGroup,
    ReplicaGroup,
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.fleets import FleetNodesSpec, InstanceGroupPlacement
from dstack._internal.core.models.instances import InstanceAvailability, InstanceStatus
from dstack._internal.core.models.profiles import (
    CreationPolicy,
    FleetInstanceSelector,
    InstanceHostnameSelector,
    InstanceNameSelector,
    Profile,
)
from dstack._internal.core.models.resources import CPUSpec, GPUSpec, Memory, Range, ResourcesSpec
from dstack._internal.server.models import FleetModel, InstanceModel
from dstack._internal.server.services.jobs import get_jobs_from_run_spec
from dstack._internal.server.services.runs.plan import (
    _freeze_offer_identity_value,
    _get_backend_offer_identity,
    _get_backend_offers_in_fleet,
    find_optimal_fleet_with_offers,
    get_backend_offers_in_run_candidate_fleets,
    get_instance_offers_from_instances,
    get_job_plans,
    get_targeted_instance_offers,
    select_run_candidate_fleet_models_with_filters,
)
from dstack._internal.server.testing.common import (
    create_export,
    create_fleet,
    create_instance,
    create_project,
    create_repo,
    create_user,
    get_fleet_spec,
    get_instance_offer_with_availability,
    get_job_provisioning_data,
    get_remote_connection_info,
    get_run_spec,
    get_volume,
    get_volume_configuration,
    mock_lease,
)

pytestmark = pytest.mark.usefixtures("image_config_mock")


class TestFreezeOfferIdentityValue:
    def test_normalizes_nested_mappings_and_sets(self) -> None:
        first = {
            "b": [1, {"y": InstanceAvailability.IDLE, "x": {3, 2}}],
            "a": ("z", None),
        }
        second = {
            "a": ("z", None),
            "b": [1, {"x": {2, 3}, "y": InstanceAvailability.IDLE}],
        }

        frozen_first = _freeze_offer_identity_value(first)
        frozen_second = _freeze_offer_identity_value(second)

        assert frozen_first == frozen_second
        assert hash(frozen_first) == hash(frozen_second)

    def test_get_backend_offer_identity_uses_full_offer_payload(self) -> None:
        offer = get_instance_offer_with_availability(availability=InstanceAvailability.UNKNOWN)
        offer.backend_data = {
            "region_hint": {"b": 2, "a": 1},
            "azs": ["us-east-1b", "us-east-1a"],
        }
        same_offer = copy.deepcopy(offer)
        same_offer.backend_data = {
            "azs": ["us-east-1b", "us-east-1a"],
            "region_hint": {"a": 1, "b": 2},
        }
        different_offer = copy.deepcopy(offer)
        different_offer.backend_data = {
            "azs": ["us-east-1b", "us-east-1a"],
            "region_hint": {"a": 3, "b": 2},
        }

        assert _get_backend_offer_identity(offer) == _get_backend_offer_identity(same_offer)
        assert _get_backend_offer_identity(offer) != _get_backend_offer_identity(different_offer)


class TestGetJobPlansBackendOffers:
    """
    Backend offers are requested only for `creation_policy: reuse-or-create` runs without
    an explicit `instances` selector. `get_job_plans` decides this once via `skip_backend_offers`
    and forwards it to the offer collectors.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(
        ("creation_policy", "expected_skip_backend_offers"),
        [
            (CreationPolicy.REUSE, True),
            (CreationPolicy.REUSE_OR_CREATE, False),
        ],
    )
    async def test_skips_backend_offers_by_creation_policy(
        self,
        test_db,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        creation_policy: CreationPolicy,
        expected_skip_backend_offers: bool,
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(
                image="debian", commands=["echo"], creation_policy=creation_policy
            ),
        )
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan._select_candidate_fleet_models",
            AsyncMock(return_value=[Mock()]),
        )
        find_optimal_fleet_with_offers_mock = AsyncMock(return_value=(Mock(), [], []))
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan.find_optimal_fleet_with_offers",
            find_optimal_fleet_with_offers_mock,
        )

        await get_job_plans(
            session=session,
            project=project,
            run_spec=run_spec,
            max_offers=None,
            full_offers=False,
            unallocated_resources=False,
            for_offers_only=False,
        )

        find_optimal_fleet_with_offers_mock.assert_awaited_once()
        await_args = find_optimal_fleet_with_offers_mock.await_args
        assert await_args is not None
        assert await_args.kwargs["skip_backend_offers"] is expected_skip_backend_offers
        assert await_args.kwargs["plan"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_excludes_backend_offers_when_instances_specified(
        self,
        test_db,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(
                image="debian",
                commands=["echo"],
                instances=[InstanceNameSelector(name="my-fleet-0")],
            ),
        )
        instance_offer = get_instance_offer_with_availability(price=1.0)
        get_targeted_instance_offers_mock = AsyncMock(return_value=[(Mock(), instance_offer)])
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan.get_targeted_instance_offers",
            get_targeted_instance_offers_mock,
        )

        job_plans = await get_job_plans(
            session=session,
            project=project,
            run_spec=run_spec,
            max_offers=None,
            full_offers=False,
            unallocated_resources=False,
            for_offers_only=False,
        )

        get_targeted_instance_offers_mock.assert_awaited_once()
        assert len(job_plans) == 1
        assert job_plans[0].total_offers == 1
        assert job_plans[0].offers == [instance_offer]


class TestGetJobPlansNodeGroups:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_plans_each_node_group_with_its_own_requirements(
        self,
        test_db,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(
                image="debian",
                groups=[
                    NodeGroup(
                        name="router",
                        nodes=1,
                        commands=["echo router"],
                        resources=ResourcesSpec(cpu=CPUSpec(count=Range[int](min=4, max=4))),
                    ),
                    NodeGroup(
                        name="prefill",
                        nodes=2,
                        commands=["echo prefill"],
                        resources=ResourcesSpec(
                            gpu=GPUSpec.model_validate({"name": ["L40S"], "count": 1}),
                        ),
                    ),
                ],
            ),
        )
        cpu_offer = get_instance_offer_with_availability(price=1.0)
        gpu_offer = get_instance_offer_with_availability(price=2.0, gpu_count=1, gpu_name="L40S")

        async def find_optimal_fleet_with_offers_side_effect(*, job, **kwargs):
            gpu = job.job_spec.requirements.resources.gpu
            if gpu is not None and gpu.name:
                return Mock(), [], [gpu_offer]
            return Mock(), [], [cpu_offer]

        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan._select_candidate_fleet_models",
            AsyncMock(return_value=[Mock()]),
        )
        find_optimal_mock = AsyncMock(side_effect=find_optimal_fleet_with_offers_side_effect)
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan.find_optimal_fleet_with_offers",
            find_optimal_mock,
        )

        job_plans = await get_job_plans(
            session=session,
            project=project,
            run_spec=run_spec,
            max_offers=None,
            full_offers=False,
            unallocated_resources=False,
            for_offers_only=False,
        )

        assert find_optimal_mock.await_count == 2
        planned_jobs = [call.kwargs["job"] for call in find_optimal_mock.await_args_list]
        assert [j.job_spec.node_group_name for j in planned_jobs] == ["router", "prefill"]
        assert planned_jobs[0].job_spec.requirements.resources.gpu.name is None
        assert planned_jobs[1].job_spec.requirements.resources.gpu.name == ["L40S"]

        assert len(job_plans) == 3
        assert [p.job_spec.node_group_name for p in job_plans] == [
            "router",
            "prefill",
            "prefill",
        ]
        assert job_plans[0].offers == [cpu_offer]
        assert job_plans[1].offers == [gpu_offer]
        assert job_plans[2].offers == [gpu_offer]


class TestGetJobPlansReplicaGroups:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_plans_each_replica_group_with_its_own_requirements(
        self,
        test_db,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=ServiceConfiguration(
                port=8080,
                gateway=False,
                groups=[
                    ReplicaGroup(
                        name="gpu-group",
                        replicas=Range[int](min=1, max=1),
                        resources=ResourcesSpec(
                            gpu=GPUSpec.model_validate({"name": ["L40S"], "count": 1})
                        ),
                        commands=["python server.py"],
                    ),
                    ReplicaGroup(
                        name="cpu-group",
                        replicas=Range[int](min=1, max=1),
                        resources=ResourcesSpec(cpu=CPUSpec(count=Range[int](min=4, max=4))),
                        commands=["python router.py"],
                    ),
                ],
            ),
        )
        gpu_offer = get_instance_offer_with_availability(price=2.0, gpu_count=1, gpu_name="L40S")
        cpu_offer = get_instance_offer_with_availability(price=1.0)

        async def find_optimal_fleet_with_offers_side_effect(*, job, **kwargs):
            gpu = job.job_spec.requirements.resources.gpu
            if gpu is not None and gpu.name:
                return Mock(), [], [gpu_offer]
            return Mock(), [], [cpu_offer]

        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan._select_candidate_fleet_models",
            AsyncMock(return_value=[Mock()]),
        )
        find_optimal_mock = AsyncMock(side_effect=find_optimal_fleet_with_offers_side_effect)
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan.find_optimal_fleet_with_offers",
            find_optimal_mock,
        )

        job_plans = await get_job_plans(
            session=session,
            project=project,
            run_spec=run_spec,
            max_offers=None,
            full_offers=False,
            unallocated_resources=False,
            for_offers_only=False,
        )

        assert find_optimal_mock.await_count == 2
        planned_jobs = [call.kwargs["job"] for call in find_optimal_mock.await_args_list]
        assert [j.job_spec.replica_group for j in planned_jobs] == ["gpu-group", "cpu-group"]
        assert planned_jobs[0].job_spec.requirements.resources.gpu.name == ["L40S"]
        assert planned_jobs[1].job_spec.requirements.resources.gpu.name is None

        assert len(job_plans) == 2
        assert [p.job_spec.replica_group for p in job_plans] == ["gpu-group", "cpu-group"]
        assert job_plans[0].offers == [gpu_offer]
        assert job_plans[1].offers == [cpu_offer]


class TestSelectRunCandidateFleetModelsWithFilters:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize("lock_instances", [False, True])
    async def test_splits_fleets_by_matching_instances(
        self, test_db, session: AsyncSession, lock_instances: bool
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        empty_fleet = await create_fleet(session=session, project=project, name="empty")
        deleted_only_fleet = await create_fleet(
            session=session, project=project, name="deleted-only"
        )
        for i in range(3):
            instance = await create_instance(
                session=session, project=project, fleet=deleted_only_fleet, instance_num=i
            )
            instance.deleted = True
        mixed_fleet = await create_fleet(session=session, project=project, name="mixed")
        deleted_instance = await create_instance(
            session=session, project=project, fleet=mixed_fleet, instance_num=0
        )
        deleted_instance.deleted = True
        live_instance = await create_instance(
            session=session, project=project, fleet=mixed_fleet, instance_num=1
        )
        detaching_fleet = await create_fleet(session=session, project=project, name="detaching")
        detaching_instance = await create_instance(
            session=session, project=project, fleet=detaching_fleet
        )
        await session.commit()

        (
            fleets_with_instances,
            fleets_without_instances,
        ) = await select_run_candidate_fleet_models_with_filters(
            session=session,
            fleet_filters=[FleetModel.project_id == project.id, FleetModel.deleted == False],
            instance_filters=[
                InstanceModel.deleted == False,
                InstanceModel.id.not_in([detaching_instance.id]),
            ],
            lock_instances=lock_instances,
        )

        assert [f.id for f in fleets_with_instances] == [mixed_fleet.id]
        assert [i.id for i in fleets_with_instances[0].instances] == [live_instance.id]
        assert sorted(f.id for f in fleets_without_instances) == sorted(
            [empty_fleet.id, deleted_only_fleet.id, detaching_fleet.id]
        )
        for fleet in fleets_without_instances:
            assert fleet.instances == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_fleet_if_instance_created_between_queries(
        self, test_db, session: AsyncSession
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        fleet = await create_fleet(session=session, project=project)
        await session.commit()
        execute = session.execute

        async def execute_then_create_instance(*args, **kwargs):
            res = await execute(*args, **kwargs)
            session.execute = execute
            await create_instance(session=session, project=project, fleet=fleet)
            return res

        with patch.object(session, "execute", execute_then_create_instance):
            (
                fleets_with_instances,
                fleets_without_instances,
            ) = await select_run_candidate_fleet_models_with_filters(
                session=session,
                fleet_filters=[FleetModel.project_id == project.id],
                instance_filters=[InstanceModel.deleted == False],
                lock_instances=False,
            )

        assert fleets_with_instances == []
        assert [f.id for f in fleets_without_instances] == [fleet.id]


class TestGetInstanceOffersFromInstances:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(
        ("gpu", "expected_instance_types"),
        [
            pytest.param("H100", ["node-b"], id="provisioned-gpu"),
            pytest.param("A100", [], id="offer-gpu"),
        ],
    )
    async def test_returns_offers_of_instances_as_provisioned(
        self,
        test_db,
        session: AsyncSession,
        gpu: str,
        expected_instance_types: list[str],
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        offer = get_instance_offer_with_availability(
            backend=BackendType.KUBERNETES,
            instance_type="node-a",
            gpu_count=1,
            gpu_name="A100",
            gpu_memory_gib=80,
        )
        # Kubernetes may run the pod on another node than the offer's
        pod_node = get_instance_offer_with_availability(
            backend=BackendType.KUBERNETES,
            instance_type="node-b",
            gpu_count=1,
            gpu_name="H100",
            gpu_memory_gib=80,
        ).instance
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
            backend=BackendType.KUBERNETES,
            offer=offer,
            job_provisioning_data=get_job_provisioning_data(
                backend=BackendType.KUBERNETES,
                region=offer.region,
                instance_type=pod_node,
                price=offer.price,
            ),
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(
                image="debian",
                commands=["echo"],
                resources=ResourcesSpec(gpu=GPUSpec.parse(gpu)),
            ),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)

        offers = get_instance_offers_from_instances(
            instances=[instance], run_spec=run_spec, job=jobs[0]
        )

        assert [o.instance.name for _, o in offers] == expected_instance_types
        assert all(o.availability == InstanceAvailability.BUSY for _, o in offers)


class TestGetTargetedInstanceOffers:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_only_selected_instance(self, test_db, session: AsyncSession) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            name="worker-0",
        )
        selected = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            name="worker-1",
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", commands=["echo"]),
            profile=Profile(instances=[InstanceNameSelector(name="worker-1")]),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)

        offers = await get_targeted_instance_offers(
            session=session,
            project=project,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
            exclude_not_available=True,
        )

        assert [instance for instance, _ in offers] == [selected]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_selected_instance_by_hostname(
        self, test_db, session: AsyncSession
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            name="worker-0",
            remote_connection_info=get_remote_connection_info(host="192.168.1.10"),
        )
        selected = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            name="worker-1",
            remote_connection_info=get_remote_connection_info(host="192.168.1.11"),
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", commands=["echo"]),
            profile=Profile(instances=[InstanceHostnameSelector(hostname="192.168.1.11")]),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)

        offers = await get_targeted_instance_offers(
            session=session,
            project=project,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
            exclude_not_available=True,
        )

        assert [instance for instance, _ in offers] == [selected]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_selected_instance_from_imported_fleet_reference(
        self, test_db, session: AsyncSession
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user, name="importer-project")
        exporter_project = await create_project(
            session=session, owner=user, name="exporter-project"
        )
        repo = await create_repo(session=session, project_id=project.id)
        local_fleet = await create_fleet(session=session, project=project, name="same-fleet")
        exported_fleet = await create_fleet(
            session=session, project=exporter_project, name="same-fleet"
        )
        await create_instance(
            session=session,
            project=project,
            fleet=local_fleet,
            instance_num=1,
            name="local-worker",
        )
        selected = await create_instance(
            session=session,
            project=exporter_project,
            fleet=exported_fleet,
            instance_num=1,
            name="exported-worker",
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[project],
            exported_fleets=[exported_fleet],
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", commands=["echo"]),
            profile=Profile(
                instances=[
                    FleetInstanceSelector(
                        fleet=EntityReference.parse("exporter-project/same-fleet"),
                        instance=1,
                    )
                ]
            ),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)

        offers = await get_targeted_instance_offers(
            session=session,
            project=project,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
            exclude_not_available=True,
        )

        assert [instance for instance, _ in offers] == [selected]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_skips_imported_instance_if_job_has_volumes(
        self, test_db, session: AsyncSession
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user, name="importer-project")
        exporter_project = await create_project(
            session=session, owner=user, name="exporter-project"
        )
        repo = await create_repo(session=session, project_id=project.id)
        exported_fleet = await create_fleet(
            session=session, project=exporter_project, name="exported-fleet"
        )
        await create_instance(
            session=session,
            project=exporter_project,
            fleet=exported_fleet,
            instance_num=1,
            backend=BackendType.AWS,
            region="eu-west-1",
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[project],
            exported_fleets=[exported_fleet],
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", commands=["echo"]),
            profile=Profile(
                instances=[
                    FleetInstanceSelector(
                        fleet=EntityReference.parse("exporter-project/exported-fleet"),
                        instance=1,
                    )
                ]
            ),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)
        volume = get_volume(
            project_name=project.name,
            configuration=get_volume_configuration(backend=BackendType.AWS, region="eu-west-1"),
        )

        offers = await get_targeted_instance_offers(
            session=session,
            project=project,
            run_spec=run_spec,
            job=jobs[0],
            volumes=[[volume]],
            exclude_not_available=True,
        )

        assert offers == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_shared_block_offer_for_selected_instance(
        self, test_db, session: AsyncSession
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            name="shared-worker",
            total_blocks=2,
            busy_blocks=1,
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(
                image="debian",
                commands=["echo"],
                resources=ResourcesSpec(
                    cpu=CPUSpec.parse("1"),
                    memory=Range[Memory](min=Memory.parse("1GB"), max=None),
                    gpu=None,
                ),
            ),
            profile=Profile(instances=[InstanceNameSelector(name="shared-worker")]),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)

        offers = await get_targeted_instance_offers(
            session=session,
            project=project,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
            exclude_not_available=True,
        )

        assert [selected for selected, _ in offers] == [instance]
        assert offers[0][1].blocks == 1
        assert offers[0][1].total_blocks == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_multinode_does_not_count_blocks_as_nodes(
        self, test_db, session: AsyncSession
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        fleet_spec = get_fleet_spec()
        fleet_spec.configuration.placement = InstanceGroupPlacement.CLUSTER
        fleet = await create_fleet(session=session, project=project, spec=fleet_spec)
        await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            name="shared-worker",
            backend=BackendType.AWS,
            total_blocks=2,
            busy_blocks=0,
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", nodes=2, commands=["echo"]),
            profile=Profile(instances=[InstanceNameSelector(name="shared-worker")]),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)

        offers = await get_targeted_instance_offers(
            session=session,
            project=project,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
            exclude_not_available=True,
        )

        assert offers == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_multinode_returns_full_host_offer_per_selected_shared_instance(
        self, test_db, session: AsyncSession
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        fleet_spec = get_fleet_spec()
        fleet_spec.configuration.placement = InstanceGroupPlacement.CLUSTER
        fleet = await create_fleet(session=session, project=project, spec=fleet_spec)
        selected_1 = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            name="worker-0",
            backend=BackendType.REMOTE,
            total_blocks=2,
            busy_blocks=0,
        )
        selected_2 = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            name="worker-1",
            backend=BackendType.REMOTE,
            total_blocks=2,
            busy_blocks=0,
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(
                image="debian",
                nodes=2,
                commands=["echo"],
                resources=ResourcesSpec(
                    cpu=CPUSpec.parse("1.."),
                    memory=Range[Memory](min=Memory.parse("1GB"), max=None),
                    gpu=None,
                ),
            ),
            profile=Profile(
                instances=[
                    InstanceNameSelector(name="worker-0"),
                    InstanceNameSelector(name="worker-1"),
                ]
            ),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)

        offers = await get_targeted_instance_offers(
            session=session,
            project=project,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
            exclude_not_available=True,
        )

        # Sorted: the plan query does not order instances.
        assert sorted(instance.id for instance, _ in offers) == sorted(
            [selected_1.id, selected_2.id]
        )
        assert [offer.blocks for _, offer in offers] == [2, 2]
        assert [offer.total_blocks for _, offer in offers] == [2, 2]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_multinode_returns_selected_instances_in_same_cluster_fleet(
        self, test_db, session: AsyncSession
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        fleet_spec = get_fleet_spec()
        fleet_spec.configuration.placement = InstanceGroupPlacement.CLUSTER
        fleet = await create_fleet(session=session, project=project, spec=fleet_spec)
        selected_1 = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            name="worker-0",
            backend=BackendType.AWS,
            region="eu-west-1",
        )
        selected_2 = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            name="worker-1",
            backend=BackendType.AWS,
            region="eu-west-1",
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", nodes=2, commands=["echo"]),
            profile=Profile(
                instances=[
                    InstanceNameSelector(name="worker-0"),
                    InstanceNameSelector(name="worker-1"),
                ]
            ),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)

        offers = await get_targeted_instance_offers(
            session=session,
            project=project,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
            exclude_not_available=True,
        )

        # Sorted: the plan query does not order instances.
        assert sorted(instance.id for instance, _ in offers) == sorted(
            [selected_1.id, selected_2.id]
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_multinode_requires_selected_instances_in_one_cluster_fleet(
        self, test_db, session: AsyncSession
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        fleet_spec = get_fleet_spec()
        fleet_spec.configuration.placement = InstanceGroupPlacement.CLUSTER
        fleet_1 = await create_fleet(session=session, project=project, spec=fleet_spec)
        fleet_2 = await create_fleet(session=session, project=project, spec=fleet_spec)
        await create_instance(
            session=session,
            project=project,
            fleet=fleet_1,
            name="worker-0",
            backend=BackendType.AWS,
        )
        await create_instance(
            session=session,
            project=project,
            fleet=fleet_2,
            name="worker-1",
            backend=BackendType.AWS,
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", nodes=2, commands=["echo"]),
            profile=Profile(
                instances=[
                    InstanceNameSelector(name="worker-0"),
                    InstanceNameSelector(name="worker-1"),
                ]
            ),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)

        offers = await get_targeted_instance_offers(
            session=session,
            project=project,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
            exclude_not_available=True,
        )

        assert offers == []


class TestGetBackendOffersInRunCandidateFleets:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_skips_backend_offers_when_instances_specified(
        self, test_db, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", commands=["echo"]),
            profile=Profile(instances=[InstanceNameSelector(name="missing-instance")]),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)
        select_candidate_fleet_models_mock = AsyncMock()
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan._select_candidate_fleet_models",
            select_candidate_fleet_models_mock,
        )

        offers = await get_backend_offers_in_run_candidate_fleets(
            session=session,
            project=project,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
        )

        assert offers == []
        select_candidate_fleet_models_mock.assert_not_awaited()


class TestFindOptimalFleetWithOffers:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(("kwargs", "expected_plan"), [({}, False), ({"plan": True}, True)])
    async def test_uses_plan_offers_only_if_requested(
        self,
        test_db,
        session: AsyncSession,
        monkeypatch: pytest.MonkeyPatch,
        kwargs: dict,
        expected_plan: bool,
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        fleet_spec = get_fleet_spec()
        fleet_spec.configuration.nodes = FleetNodesSpec(min=0, target=0, max=2)
        fleet = await create_fleet(session=session, project=project, spec=fleet_spec)
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", commands=["echo"]),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan._run_can_fit_into_fleet",
            Mock(return_value=True),
        )
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan.get_instance_offers_in_fleet",
            Mock(return_value=[]),
        )
        get_backend_offers_in_fleet_mock = AsyncMock(
            return_value=[get_instance_offer_with_availability()]
        )
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan._get_backend_offers_in_fleet",
            get_backend_offers_in_fleet_mock,
        )

        await find_optimal_fleet_with_offers(
            project=project,
            fleet_models=[fleet],
            run_model=None,
            run_spec=run_spec,
            job=jobs[0],
            master_job_provisioning_data=None,
            volumes=None,
            exclude_not_available=True,
            **kwargs,
        )

        # The cheapest fleet is chosen by limited offers, then its offers are fetched in full.
        assert get_backend_offers_in_fleet_mock.await_count == 2
        for call in get_backend_offers_in_fleet_mock.await_args_list:
            assert call.kwargs["plan"] is expected_plan


class TestGetBackendOffersInFleet:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_offers_from_fleet_project_backends_for_imported_fleet(
        self, test_db, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = await create_user(session=session)
        exporter_project = await create_project(
            session=session, owner=user, name="exporter-project"
        )
        importer_project = await create_project(
            session=session, owner=user, name="importer-project"
        )
        repo = await create_repo(session=session, project_id=importer_project.id)
        fleet_spec = get_fleet_spec()
        fleet_spec.configuration.nodes = FleetNodesSpec(min=0, target=0, max=2)
        fleet = await create_fleet(session=session, project=exporter_project, spec=fleet_spec)
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", commands=["echo"]),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)
        offer = get_instance_offer_with_availability()
        vm_backend = AsyncMock()
        vm_backend.TYPE = BackendType.AWS
        container_backend = AsyncMock()
        container_backend.TYPE = BackendType.KUBERNETES
        get_offers_by_requirements_mock = AsyncMock(return_value=[(vm_backend, offer)])
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan.get_offers_by_requirements",
            get_offers_by_requirements_mock,
        )
        lease_project_backends_mock = mock_lease([vm_backend, container_backend])
        monkeypatch.setattr(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            lease_project_backends_mock,
        )

        offers = await _get_backend_offers_in_fleet(
            project=importer_project,
            fleet_model=fleet,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
        )

        assert offers == [offer]
        lease_project_backends_mock.assert_called_once()
        assert lease_project_backends_mock.call_args.args[0].id == exporter_project.id
        call_kwargs = get_offers_by_requirements_mock.call_args.kwargs
        assert call_kwargs["backends"] == [vm_backend, container_backend]
        # Container-based backends are not used for importers' runs
        assert call_kwargs["create_instance_support"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize("plan", [True, False])
    async def test_uses_plan_offers_only_for_plans(
        self, test_db, session: AsyncSession, monkeypatch: pytest.MonkeyPatch, plan: bool
    ) -> None:
        user = await create_user(session=session)
        exporter_project = await create_project(
            session=session, owner=user, name="exporter-project"
        )
        importer_project = await create_project(
            session=session, owner=user, name="importer-project"
        )
        repo = await create_repo(session=session, project_id=importer_project.id)
        fleet_spec = get_fleet_spec()
        fleet_spec.configuration.nodes = FleetNodesSpec(min=0, target=0, max=2)
        fleet = await create_fleet(session=session, project=exporter_project, spec=fleet_spec)
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", commands=["echo"]),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)
        offer = get_instance_offer_with_availability()
        backend = AsyncMock()
        backend.TYPE = BackendType.AWS
        get_offers_by_requirements_mock = AsyncMock(return_value=[(backend, offer)])
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan.get_offers_by_requirements",
            get_offers_by_requirements_mock,
        )
        get_plan_offers_by_requirements_mock = AsyncMock(return_value=[offer])
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan.get_plan_offers_by_requirements",
            get_plan_offers_by_requirements_mock,
        )
        monkeypatch.setattr(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend]),
        )

        offers = await _get_backend_offers_in_fleet(
            project=importer_project,
            fleet_model=fleet,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
            plan=plan,
        )

        assert offers == [offer]
        if plan:
            get_offers_by_requirements_mock.assert_not_awaited()
            call_kwargs = get_plan_offers_by_requirements_mock.call_args.kwargs
            assert call_kwargs["project"].id == exporter_project.id
            assert call_kwargs["create_instance_support"] is True
        else:
            get_plan_offers_by_requirements_mock.assert_not_awaited()
            get_offers_by_requirements_mock.assert_awaited_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_offers_from_container_backends_for_own_fleet(
        self, test_db, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        fleet_spec = get_fleet_spec()
        fleet_spec.configuration.nodes = FleetNodesSpec(min=0, target=0, max=2)
        fleet = await create_fleet(session=session, project=project, spec=fleet_spec)
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", commands=["echo"]),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)
        offer = get_instance_offer_with_availability(backend=BackendType.KUBERNETES)
        container_backend = AsyncMock()
        container_backend.TYPE = BackendType.KUBERNETES
        get_offers_by_requirements_mock = AsyncMock(return_value=[(container_backend, offer)])
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan.get_offers_by_requirements",
            get_offers_by_requirements_mock,
        )
        monkeypatch.setattr(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([container_backend]),
        )

        offers = await _get_backend_offers_in_fleet(
            project=project,
            fleet_model=fleet,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
        )

        assert offers == [offer]
        call_kwargs = get_offers_by_requirements_mock.call_args.kwargs
        assert call_kwargs["backends"] == [container_backend]
        assert call_kwargs["create_instance_support"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_keeps_unconstrained_offers_for_non_empty_cluster_fleet_without_elected_master(
        self, test_db, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        fleet_spec = get_fleet_spec()
        fleet_spec.configuration.placement = InstanceGroupPlacement.CLUSTER
        fleet_spec.configuration.nodes = FleetNodesSpec(min=0, target=1, max=2)
        fleet = await create_fleet(session=session, project=project, spec=fleet_spec)
        await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            job_provisioning_data=get_job_provisioning_data(region="eu-west-1"),
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="debian", nodes=2),
        )
        jobs = await get_jobs_from_run_spec(run_spec=run_spec, secrets={}, replica_num=0)
        get_offers_by_requirements_mock = AsyncMock()
        monkeypatch.setattr(
            "dstack._internal.server.services.runs.plan.get_offers_by_requirements",
            get_offers_by_requirements_mock,
        )
        offer = get_instance_offer_with_availability()
        backend = AsyncMock()
        monkeypatch.setattr(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend]),
        )
        get_offers_by_requirements_mock.return_value = [(backend, offer)]

        offers = await _get_backend_offers_in_fleet(
            project=project,
            fleet_model=fleet,
            run_spec=run_spec,
            job=jobs[0],
            volumes=None,
        )

        assert offers == [offer]
        get_offers_by_requirements_mock.assert_awaited_once()
        await_args = get_offers_by_requirements_mock.await_args
        assert await_args is not None
        assert await_args.kwargs["backends"] == [backend]
        assert await_args.kwargs["master_job_provisioning_data"] is None
