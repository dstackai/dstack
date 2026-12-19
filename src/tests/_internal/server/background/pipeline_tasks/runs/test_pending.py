import json
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.errors import JobConfigurationError, TransientJobConfigurationError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.configurations import (
    AnyRunConfiguration,
    ScalingSpec,
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.fleets import FleetNodesSpec, InstanceGroupPlacement
from dstack._internal.core.models.gateways import GatewayStatus
from dstack._internal.core.models.instances import InstanceStatus
from dstack._internal.core.models.resources import Range
from dstack._internal.core.models.runs import (
    JobStatus,
    JobTerminationReason,
    RunStatus,
    RunTerminationReason,
)
from dstack._internal.server.background.pipeline_tasks.runs import RunWorker
from dstack._internal.server.background.pipeline_tasks.runs.pending import (
    PendingResult,
    PendingRunUpdateMap,
)
from dstack._internal.server.models import JobModel, RunModel, ServiceRegistrationModel
from dstack._internal.server.testing.common import (
    create_backend,
    create_fleet,
    create_gateway,
    create_gateway_replica,
    create_instance,
    create_job,
    create_project,
    create_repo,
    create_run,
    create_user,
    get_fleet_configuration,
    get_fleet_spec,
    get_job_provisioning_data,
    get_run_spec,
    list_events,
)
from dstack._internal.utils.common import get_current_datetime
from tests._internal.server.background.pipeline_tasks.runs.helpers import (
    lock_run,
    run_to_pipeline_item,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
@pytest.mark.usefixtures("image_config_mock")
class TestRunPendingWorker:
    async def test_submits_non_service_run_and_creates_job(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.PENDING,
            resubmission_attempt=0,
            next_triggered_at=None,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.SUBMITTED
        assert run.desired_replica_count == 1
        assert run.lock_token is None
        assert run.lock_expires_at is None
        assert run.lock_owner is None

        res = await session.execute(select(JobModel).where(JobModel.run_id == run.id))
        jobs = list(res.scalars().all())
        assert len(jobs) == 1
        assert jobs[0].status == JobStatus.SUBMITTED
        assert jobs[0].replica_num == 0
        assert jobs[0].submission_num == 0

    async def test_skips_retrying_run_when_delay_not_met(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.PENDING,
            resubmission_attempt=1,
        )
        # Create a job with recent last_processed_at so retry delay is not met
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            last_processed_at=get_current_datetime(),
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.PENDING
        assert run.lock_token is None
        assert run.lock_expires_at is None
        assert run.lock_owner is None

    async def test_resubmits_retrying_run_after_delay(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.PENDING,
            resubmission_attempt=1,
        )
        # Create a job with old last_processed_at so retry delay is met (>1m for attempt 1)
        old_time = get_current_datetime() - timedelta(minutes=2)
        old_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            last_processed_at=old_time,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.SUBMITTED
        assert run.desired_replica_count == 1
        assert run.lock_token is None
        assert run.lock_expires_at is None
        assert run.lock_owner is None

        # Should have created a new job (retry of the failed one)
        res = await session.execute(
            select(JobModel)
            .where(JobModel.run_id == run.id)
            .order_by(JobModel.submitted_at.desc())
        )
        jobs = list(res.scalars().all())
        assert len(jobs) == 2
        new_job = next(j for j in jobs if j.id != old_job.id)
        assert new_job.status == JobStatus.SUBMITTED
        assert new_job.replica_num == old_job.replica_num
        assert new_job.submission_num == old_job.submission_num + 1

    async def test_resubmits_retrying_run_before_delay_when_instance_is_released(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session, project=project, fleet=fleet, status=InstanceStatus.IDLE
        )
        instance.last_job_processed_at = get_current_datetime()
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.PENDING,
            resubmission_attempt=1,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            last_processed_at=get_current_datetime() - timedelta(seconds=10),
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.SUBMITTED

    async def test_skips_retrying_run_when_released_instance_is_kept_for_run_with_higher_priority(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session, project=project, fleet=fleet, status=InstanceStatus.IDLE
        )
        instance.last_job_processed_at = get_current_datetime()
        run_with_higher_priority = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="run-with-higher-priority",
            status=RunStatus.PENDING,
            priority=50,
            resubmission_attempt=1,
        )
        await create_job(
            session=session,
            run=run_with_higher_priority,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            last_processed_at=get_current_datetime(),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.PENDING,
            resubmission_attempt=1,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            last_processed_at=get_current_datetime() - timedelta(seconds=10),
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.PENDING

    async def test_skips_retrying_run_when_no_instance_is_released_since_its_last_attempt(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session, project=project, fleet=fleet, status=InstanceStatus.IDLE
        )
        instance.last_job_processed_at = get_current_datetime() - timedelta(minutes=1)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.PENDING,
            resubmission_attempt=1,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            last_processed_at=get_current_datetime() - timedelta(seconds=10),
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.PENDING

    async def test_skips_retrying_run_when_released_instance_is_kept_for_run_submitted_earlier(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session, project=project, fleet=fleet, status=InstanceStatus.IDLE
        )
        instance.last_job_processed_at = get_current_datetime()
        submitted_at = get_current_datetime() - timedelta(hours=1)
        run_submitted_earlier = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="run-submitted-earlier",
            status=RunStatus.PENDING,
            submitted_at=submitted_at - timedelta(minutes=1),
            resubmission_attempt=1,
        )
        await create_job(
            session=session,
            run=run_submitted_earlier,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            last_processed_at=get_current_datetime(),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.PENDING,
            submitted_at=submitted_at,
            resubmission_attempt=1,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            last_processed_at=get_current_datetime() - timedelta(seconds=10),
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.PENDING

    async def test_skips_retrying_multinode_run_when_released_instances_are_not_enough(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(
            session=session,
            project=project,
            spec=get_fleet_spec(
                get_fleet_configuration(
                    nodes=FleetNodesSpec(min=0, target=0, max=2),
                    placement=InstanceGroupPlacement.CLUSTER,
                )
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.IDLE,
            backend=BackendType.AWS,
            instance_num=0,
        )
        instance.last_job_processed_at = get_current_datetime()
        await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.BUSY,
            backend=BackendType.AWS,
            instance_num=1,
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                repo_id=repo.name,
                configuration=TaskConfiguration(image="ubuntu", commands=["echo"], nodes=2),
            ),
            status=RunStatus.PENDING,
            resubmission_attempt=1,
        )
        for job_num in range(2):
            await create_job(
                session=session,
                run=run,
                job_num=job_num,
                status=JobStatus.FAILED,
                termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
                last_processed_at=get_current_datetime() - timedelta(seconds=10),
            )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.PENDING

    async def test_skips_run_retrying_on_error_when_instance_is_released(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session, project=project, fleet=fleet, status=InstanceStatus.IDLE
        )
        instance.last_job_processed_at = get_current_datetime()
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.PENDING,
            resubmission_attempt=1,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.CONTAINER_EXITED_WITH_ERROR,
            last_processed_at=get_current_datetime() - timedelta(seconds=10),
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.PENDING

    @pytest.mark.parametrize(
        "configuration",
        [
            TaskConfiguration(image="ubuntu", commands=["echo"]),
            ServiceConfiguration(image="ubuntu", commands=["echo"], port=80),
        ],
        ids=["task", "service"],
    )
    async def test_terminates_run_when_jobs_cannot_be_built(
        self,
        test_db,
        session: AsyncSession,
        worker: RunWorker,
        configuration: AnyRunConfiguration,
    ) -> None:
        run = await self._create_resubmittable_run(session, configuration)

        error_message = "Error pulling configuration for image 'ubuntu': 403 Forbidden"
        with patch(
            "dstack._internal.server.services.jobs.configurators.base"
            "._get_image_config_and_cpu_architectures",
            side_effect=JobConfigurationError(error_message),
        ):
            await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.TERMINATING
        assert run.termination_reason == RunTerminationReason.SERVER_ERROR
        assert run.termination_reason_message == error_message
        assert run.lock_token is None
        jobs = (await session.execute(select(JobModel).where(JobModel.run_id == run.id))).all()
        assert len(jobs) == 1
        events = await list_events(session)
        assert any(
            e.message
            == "Run status changed PENDING -> TERMINATING. Termination reason: SERVER_ERROR"
            f" ({error_message})"
            for e in events
        )

    @pytest.mark.parametrize(
        ("job_submission_failures", "retry_delay"),
        [(0, "1m"), (1, "2m"), (10, "10m")],
    )
    async def test_delays_job_submissions_when_jobs_cannot_be_built_temporarily(
        self,
        test_db,
        session: AsyncSession,
        worker: RunWorker,
        job_submission_failures: int,
        retry_delay: str,
    ) -> None:
        run = await self._create_resubmittable_run(
            session, TaskConfiguration(image="ubuntu", commands=["echo"])
        )
        run.job_submission_failures = job_submission_failures
        run.job_submission_failed_at = get_current_datetime() - timedelta(hours=1)
        await session.commit()

        with patch(
            "dstack._internal.server.services.jobs.configurators.base"
            "._get_image_config_and_cpu_architectures",
            side_effect=TransientJobConfigurationError("503 Service Unavailable"),
        ):
            await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.PENDING
        assert run.termination_reason is None
        assert run.termination_reason_message is None
        assert run.resubmission_attempt == 1
        assert run.job_submission_failures == job_submission_failures + 1
        assert run.job_submission_failed_at is not None
        assert get_current_datetime() - run.job_submission_failed_at < timedelta(minutes=1)
        assert run.lock_token is None
        jobs = (await session.execute(select(JobModel).where(JobModel.run_id == run.id))).all()
        assert len(jobs) == 1
        events = await list_events(session)
        assert [e.message for e in events] == [
            f"Failed to create job submissions, will retry in {retry_delay}:"
            " 503 Service Unavailable"
        ]

    @pytest.mark.parametrize(
        ("job_submission_failed_ago", "submitted"),
        [(timedelta(seconds=50), False), (timedelta(seconds=70), True)],
    )
    async def test_waits_for_retry_delay_after_job_submission_failure(
        self,
        test_db,
        session: AsyncSession,
        worker: RunWorker,
        job_submission_failed_ago: timedelta,
        submitted: bool,
    ) -> None:
        run = await self._create_resubmittable_run(
            session, TaskConfiguration(image="ubuntu", commands=["echo"])
        )
        run.job_submission_failures = 1
        run.job_submission_failed_at = get_current_datetime() - job_submission_failed_ago
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        jobs = (await session.execute(select(JobModel).where(JobModel.run_id == run.id))).all()
        if submitted:
            assert run.status == RunStatus.SUBMITTED
            assert run.job_submission_failures == 0
            assert run.job_submission_failed_at is None
            assert len(jobs) == 2
        else:
            assert run.status == RunStatus.PENDING
            assert run.job_submission_failures == 1
            assert len(jobs) == 1

    async def _create_resubmittable_run(
        self, session: AsyncSession, configuration: AnyRunConfiguration
    ) -> RunModel:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(repo_id=repo.name, configuration=configuration),
            status=RunStatus.PENDING,
            resubmission_attempt=1,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            last_processed_at=get_current_datetime() - timedelta(hours=1),
        )
        lock_run(run)
        await session.commit()
        return run

    async def test_resubmission_deletes_superseded_no_capacity_submissions(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        """
        On resubmission, older submissions that failed to start due to no capacity
        without provisioning are deleted. The direct predecessor, provisioned
        submissions, and submissions failed for other reasons are kept.
        """
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.PENDING,
            resubmission_attempt=4,
        )
        old_time = get_current_datetime() - timedelta(minutes=10)
        superseded_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            last_processed_at=old_time,
            submission_num=0,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
        )
        provisioned_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            last_processed_at=old_time,
            submission_num=1,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            job_provisioning_data=get_job_provisioning_data(),
        )
        other_reason_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            last_processed_at=old_time,
            submission_num=2,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
        )
        predecessor_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            last_processed_at=old_time,
            submission_num=3,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.SUBMITTED
        res = await session.execute(
            select(JobModel).where(JobModel.run_id == run.id).order_by(JobModel.submission_num)
        )
        jobs = list(res.scalars().all())
        assert [j.submission_num for j in jobs] == [1, 2, 3, 4]
        assert superseded_job.id not in [j.id for j in jobs]
        assert provisioned_job.id in [j.id for j in jobs]
        assert other_reason_job.id in [j.id for j in jobs]
        assert predecessor_job.id in [j.id for j in jobs]
        assert jobs[-1].status == JobStatus.SUBMITTED

    async def test_noops_when_run_lock_changes_after_processing(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.PENDING,
            resubmission_attempt=0,
            next_triggered_at=None,
        )
        lock_run(run)
        await session.commit()
        item = run_to_pipeline_item(run)
        new_lock_token = uuid.uuid4()

        async def intercept_process(context):
            # Change the lock token to simulate concurrent modification
            run.lock_token = new_lock_token
            run.lock_expires_at = get_current_datetime() + timedelta(minutes=1)
            await session.commit()
            # Return a result that would normally cause a state change
            return PendingResult(
                run_update_map=PendingRunUpdateMap(
                    status=RunStatus.SUBMITTED,
                    desired_replica_count=1,
                ),
                new_job_models=[],
            )

        with patch(
            "dstack._internal.server.background.pipeline_tasks.runs.pending.process_pending_run",
            new=AsyncMock(side_effect=intercept_process),
        ):
            await worker.process(item)

        await session.refresh(run)
        assert run.status == RunStatus.PENDING
        assert run.lock_token == new_lock_token

    async def test_submits_service_run_and_creates_jobs(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo Hi!"],
                replicas=Range[int](min=2, max=2),
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.PENDING,
            resubmission_attempt=0,
            next_triggered_at=None,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.SUBMITTED
        assert run.desired_replica_count == 2
        assert run.desired_replica_counts is not None
        counts = json.loads(run.desired_replica_counts)
        assert counts == {"0": 2}
        assert run.lock_token is None
        assert run.lock_expires_at is None
        assert run.lock_owner is None

        res = await session.execute(select(JobModel).where(JobModel.run_id == run.id))
        jobs = list(res.scalars().all())
        assert len(jobs) == 2
        replica_nums = sorted(j.replica_num for j in jobs)
        assert replica_nums == [0, 1]
        assert all(j.status == JobStatus.SUBMITTED for j in jobs)
        assert all(j.submission_num == 0 for j in jobs)

    async def test_noops_for_zero_scaled_service(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo Hi!"],
                replicas=Range[int](min=0, max=2),
                scaling=ScalingSpec(metric="rps", target=10),
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.PENDING,
            resubmission_attempt=0,
            next_triggered_at=None,
        )
        # Set desired_replica_count=0 and desired_replica_counts to match zero-scaled state.
        run.desired_replica_count = 0
        run.desired_replica_counts = json.dumps({"0": 0})
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.PENDING
        assert run.lock_token is None
        assert run.lock_expires_at is None
        assert run.lock_owner is None

        res = await session.execute(select(JobModel).where(JobModel.run_id == run.id))
        jobs = list(res.scalars().all())
        assert len(jobs) == 0

    async def test_terminates_run_on_gateway_registration_failure(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        backend = await create_backend(session=session, project_id=project.id)
        gateway = await create_gateway(
            session=session,
            project_id=project.id,
            backend_id=backend.id,
            status=GatewayStatus.RUNNING,
        )
        gateway_replica = await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend
        )
        run_spec = get_run_spec(
            run_name="test-run",
            repo_id=repo.name,
            configuration=ServiceConfiguration(port=80, image="ubuntu"),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="test-run",
            run_spec=run_spec,
            status=RunStatus.PENDING,
            resubmission_attempt=0,
            next_triggered_at=None,
            gateway=gateway,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            registered=True,
            ready=True,
        )
        session.add(
            ServiceRegistrationModel(
                run_id=run.id,
                gateway_replica_id=gateway_replica.id,
                is_registered=False,
                register_attempt=3,
                register_status_message="Connection refused",
            )
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.TERMINATING
        assert run.termination_reason == RunTerminationReason.GATEWAY_ERROR
        assert run.lock_token is None
