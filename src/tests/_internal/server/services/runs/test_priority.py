import uuid
from typing import Optional

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.configurations import (
    AnyRunConfiguration,
    ScalingSpec,
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.instances import InstanceStatus
from dstack._internal.core.models.profiles import InstanceNameSelector, Profile
from dstack._internal.core.models.resources import CPUSpec, Memory, Range, ResourcesSpec
from dstack._internal.core.models.runs import JobStatus, JobTerminationReason, RunStatus
from dstack._internal.server.models import FleetModel, ProjectModel, RepoModel, RunModel, UserModel
from dstack._internal.server.services.runs.priority import get_blocks_kept_for_runs_before
from dstack._internal.server.testing.common import (
    create_fleet,
    create_instance,
    create_job,
    create_project,
    create_repo,
    create_run,
    create_user,
    get_fleet_spec,
    get_run_spec,
    get_ssh_fleet_configuration,
)

pytestmark = pytest.mark.usefixtures("image_config_mock")


async def _create_run(
    session: AsyncSession,
    project: ProjectModel,
    repo: RepoModel,
    user: UserModel,
    run_name: str,
    priority: int,
    status: RunStatus = RunStatus.SUBMITTED,
    job_status: Optional[JobStatus] = JobStatus.SUBMITTED,
    configuration: Optional[AnyRunConfiguration] = None,
    profile: Optional[Profile] = None,
) -> RunModel:
    """Creates a run with one job. A failed job is one that failed to start due to no capacity."""
    run = await create_run(
        session=session,
        project=project,
        repo=repo,
        user=user,
        run_name=run_name,
        run_spec=get_run_spec(
            run_name=run_name,
            repo_id=repo.name,
            configuration=configuration,
            profile=profile,
        ),
        status=status,
        priority=priority,
        resubmission_attempt=1 if status == RunStatus.PENDING else 0,
    )
    if job_status is not None:
        await create_job(
            session=session,
            run=run,
            status=job_status,
            termination_reason=(
                JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY
                if job_status == JobStatus.FAILED
                else None
            ),
        )
    return run


async def _get_kept_blocks(
    session: AsyncSession, fleet: FleetModel, run: RunModel
) -> dict[uuid.UUID, int]:
    res = await session.execute(
        select(FleetModel)
        .where(FleetModel.id == fleet.id)
        .options(selectinload(FleetModel.instances))
        .execution_options(populate_existing=True)
    )
    kept_blocks = await get_blocks_kept_for_runs_before(
        session=session,
        fleet_models=[res.scalar_one()],
        run_model=run,
    )
    return kept_blocks.blocks


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestGetBlocksKeptForRunsBefore:
    @pytest.mark.parametrize("run_status", [RunStatus.SUBMITTED, RunStatus.PENDING])
    async def test_keeps_instance_for_run_with_submitted_job_without_instance(
        self, test_db, session: AsyncSession, run_status: RunStatus
    ):
        # A pending run has a submitted job if it is resubmitted while it is being loaded.
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(session=session, project=project, fleet=fleet)
        await _create_run(session, project, repo, user, "waiting-run", 50, status=run_status)
        run = await _create_run(session, project, repo, user, "run", 0)

        kept_blocks = await _get_kept_blocks(session, fleet, run)

        assert kept_blocks == {instance.id: 1}

    async def test_keeps_idle_blocks_of_partly_busy_instance(self, test_db, session: AsyncSession):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(
            session=session,
            project=project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(hosts=["10.0.0.1"], blocks=2)),
        )
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.BUSY,
            backend=BackendType.REMOTE,
            region="remote",
            total_blocks=2,
            busy_blocks=1,
        )
        # The run needs both blocks of the instance and keeps the idle one until it gets both.
        await _create_run(
            session,
            project,
            repo,
            user,
            "waiting-run",
            50,
            status=RunStatus.PENDING,
            job_status=JobStatus.FAILED,
            configuration=TaskConfiguration(
                image="debian",
                resources=ResourcesSpec(
                    cpu=CPUSpec.parse("2"),
                    memory=Range[Memory](min=Memory.parse("1GB"), max=None),
                    gpu=None,
                ),
            ),
        )
        run = await _create_run(session, project, repo, user, "run", 0)

        kept_blocks = await _get_kept_blocks(session, fleet, run)

        assert kept_blocks == {instance.id: 1}

    @pytest.mark.parametrize(["min_replicas", "kept_blocks_num"], [[0, 0], [1, 1]])
    async def test_keeps_instances_for_min_replicas_of_pending_service(
        self, test_db, session: AsyncSession, min_replicas: int, kept_blocks_num: int
    ):
        # A pending service that can scale to zero is not resubmitted while it wants no replicas.
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        await create_instance(session=session, project=project, fleet=fleet)
        await _create_run(
            session,
            project,
            repo,
            user,
            "waiting-run",
            50,
            status=RunStatus.PENDING,
            job_status=JobStatus.FAILED,
            configuration=ServiceConfiguration(
                port=8000,
                commands=["echo"],
                replicas=Range[int](min=min_replicas, max=2),
                scaling=ScalingSpec(metric="rps", target=1),
            ),
        )
        run = await _create_run(session, project, repo, user, "run", 0)

        kept_blocks = await _get_kept_blocks(session, fleet, run)

        assert sum(kept_blocks.values()) == kept_blocks_num

    async def test_keeps_instances_for_replicas_that_fit(self, test_db, session: AsyncSession):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        for instance_num in range(2):
            await create_instance(
                session=session, project=project, fleet=fleet, instance_num=instance_num
            )
        # The service has three replicas and the fleet has instances for two of them.
        waiting_run = await _create_run(
            session,
            project,
            repo,
            user,
            "waiting-run",
            50,
            status=RunStatus.PENDING,
            job_status=None,
            configuration=ServiceConfiguration(
                port=8000,
                commands=["echo"],
                replicas=Range[int](min=3, max=3),
            ),
        )
        for replica_num in range(3):
            await create_job(
                session=session,
                run=waiting_run,
                replica_num=replica_num,
                status=JobStatus.FAILED,
                termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            )
        run = await _create_run(session, project, repo, user, "run", 0)

        kept_blocks = await _get_kept_blocks(session, fleet, run)

        assert sum(kept_blocks.values()) == 2

    async def test_keeps_only_instances_selected_by_run(self, test_db, session: AsyncSession):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        await create_instance(
            session=session, project=project, fleet=fleet, instance_num=0, name="instance-0"
        )
        selected_instance = await create_instance(
            session=session, project=project, fleet=fleet, instance_num=1, name="instance-1"
        )
        await _create_run(
            session,
            project,
            repo,
            user,
            "waiting-run",
            50,
            status=RunStatus.PENDING,
            job_status=JobStatus.FAILED,
            profile=Profile(instances=[InstanceNameSelector(name="instance-1")]),
        )
        run = await _create_run(session, project, repo, user, "run", 0)

        kept_blocks = await _get_kept_blocks(session, fleet, run)

        assert kept_blocks == {selected_instance.id: 1}
