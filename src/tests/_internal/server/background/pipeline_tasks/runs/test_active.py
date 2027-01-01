import json
import uuid
from datetime import timedelta
from typing import Optional
from unittest.mock import AsyncMock, Mock, patch

import gpuhunt
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.errors import JobConfigurationError, TransientJobConfigurationError
from dstack._internal.core.models.configurations import (
    ReplicaGroup,
    ScalingSpec,
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.duration import Duration
from dstack._internal.core.models.gateways import GatewayReplicaStatus, GatewayStatus
from dstack._internal.core.models.instances import InstanceStatus
from dstack._internal.core.models.profiles import (
    Profile,
    ProfileRetry,
    RetryEvent,
    Schedule,
    StopCriteria,
)
from dstack._internal.core.models.resources import Range
from dstack._internal.core.models.runs import (
    JobStatus,
    JobTerminationReason,
    RunStatus,
    RunTerminationReason,
)
from dstack._internal.server.background.pipeline_tasks.runs import RunWorker
from dstack._internal.server.background.pipeline_tasks.runs.active import (
    ActiveResult,
    ActiveRunUpdateMap,
)
from dstack._internal.server.models import (
    JobModel,
    RunModel,
    ServiceRegistrationModel,
    ServiceReplicaRegistrationModel,
)
from dstack._internal.server.services.jobs import get_job_spec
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
    get_job_provisioning_data,
    get_run_spec,
    list_events,
)
from dstack._internal.utils.common import get_current_datetime
from tests._internal.server.background.pipeline_tasks.runs.helpers import (
    lock_run,
    run_to_pipeline_item,
)

_IMAGE_CONFIG_FETCH = (
    "dstack._internal.server.services.jobs.configurators.base"
    "._get_image_config_and_cpu_architectures"
)


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
@pytest.mark.usefixtures("image_config_mock")
class TestRunActiveWorker:
    async def test_transitions_submitted_to_provisioning(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.BUSY,
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.SUBMITTED,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            instance=instance,
            instance_assigned=True,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.PROVISIONING
        assert run.lock_token is None

    async def test_transitions_provisioning_to_running(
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
            status=RunStatus.PROVISIONING,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        assert run.lock_token is None

    async def test_does_not_postpone_running_job_processing(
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
            status=RunStatus.RUNNING,
        )
        last_processed_at = get_current_datetime() - timedelta(minutes=1)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            last_processed_at=last_processed_at,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(job)
        assert job.last_processed_at == last_processed_at
        assert job.lock_token is None

    async def test_terminates_run_when_all_jobs_done(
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
            status=RunStatus.RUNNING,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.DONE,
            termination_reason=JobTerminationReason.DONE_BY_RUNNER,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.TERMINATING
        assert run.termination_reason == RunTerminationReason.ALL_JOBS_DONE
        assert run.lock_token is None

    async def test_terminates_run_on_job_failure(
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
            status=RunStatus.RUNNING,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.CONTAINER_EXITED_WITH_ERROR,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.TERMINATING
        assert run.termination_reason == RunTerminationReason.JOB_FAILED
        assert run.lock_token is None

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
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=get_run_spec(
                run_name="test-run",
                repo_id=repo.name,
                configuration=ServiceConfiguration(port=80, image="ubuntu"),
            ),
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

    async def test_does_not_terminate_run_when_service_registered_despite_failed_attempt(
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
        gateway_replica_1 = await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=0
        )
        gateway_replica_2 = await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=1
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=get_run_spec(
                run_name="test-run",
                repo_id=repo.name,
                configuration=ServiceConfiguration(port=80, image="ubuntu"),
            ),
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
                gateway_replica_id=gateway_replica_1.id,
                is_registered=False,
                register_attempt=3,
                register_status_message="Connection refused",
            )
        )
        session.add(
            ServiceRegistrationModel(
                run_id=run.id,
                gateway_replica_id=gateway_replica_2.id,
                is_registered=True,
                register_attempt=0,
            )
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        assert run.termination_reason is None
        assert run.lock_token is None

    async def test_does_not_terminate_run_when_one_running_replica_has_not_attempted_registration(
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
        gateway_replica_1 = await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=0
        )
        # Second running replica has not attempted registration yet (e.g. just came up).
        await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=1
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=get_run_spec(
                run_name="test-run",
                repo_id=repo.name,
                configuration=ServiceConfiguration(port=80, image="ubuntu"),
            ),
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
                gateway_replica_id=gateway_replica_1.id,
                is_registered=False,
                register_attempt=3,
                register_status_message="Connection refused",
            )
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        assert run.termination_reason is None
        assert run.lock_token is None

    async def test_terminates_run_ignoring_registration_on_non_running_replica(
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
        gateway_replica_running = await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=0
        )
        # Terminated replica successfully registered before going away — should be ignored,
        # since only currently running replicas count towards the predicate.
        gateway_replica_terminating = await create_gateway_replica(
            session=session,
            gateway_id=gateway.id,
            backend=backend,
            replica_num=1,
            status=GatewayReplicaStatus.TERMINATING,
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=get_run_spec(
                run_name="test-run",
                repo_id=repo.name,
                configuration=ServiceConfiguration(port=80, image="ubuntu"),
            ),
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
                gateway_replica_id=gateway_replica_running.id,
                is_registered=False,
                register_attempt=3,
                register_status_message="Connection refused",
            )
        )
        session.add(
            ServiceRegistrationModel(
                run_id=run.id,
                gateway_replica_id=gateway_replica_terminating.id,
                is_registered=True,
                register_attempt=0,
            )
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.TERMINATING
        assert run.termination_reason == RunTerminationReason.GATEWAY_ERROR
        assert run.lock_token is None

    async def test_retries_failed_replica_within_retry_duration(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        """When a replica fails within retry duration, the run goes to PENDING with
        resubmission_attempt incremented. The pending worker then creates the new submission."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            profile=Profile(
                name="default",
                retry=ProfileRetry(duration=Duration(3600), on_events=[RetryEvent.ERROR]),
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            resubmission_attempt=0,
        )
        old_time = get_current_datetime() - timedelta(minutes=5)
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.CONTAINER_EXITED_WITH_ERROR,
            job_provisioning_data=get_job_provisioning_data(),
            last_processed_at=old_time,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        # Retryable failure → PENDING with resubmission_attempt incremented
        assert run.status == RunStatus.PENDING
        assert run.resubmission_attempt == 1
        assert run.lock_token is None

    async def test_retries_no_capacity_replica_and_keeps_service_running(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            profile=Profile(
                name="default",
                retry=ProfileRetry(duration=Duration(3600), on_events=[RetryEvent.INTERRUPTION]),
            ),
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
            run_spec=run_spec,
            status=RunStatus.RUNNING,
        )
        interrupted_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY,
            submitted_at=run.submitted_at,
            last_processed_at=run.last_processed_at,
            replica_num=0,
            job_provisioning_data=get_job_provisioning_data(),
        )
        healthy_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            submitted_at=run.submitted_at,
            last_processed_at=run.last_processed_at,
            replica_num=1,
            job_provisioning_data=get_job_provisioning_data(),
        )
        lock_run(run)
        await session.commit()

        now = run.submitted_at + timedelta(minutes=3)
        with patch(
            "dstack._internal.server.background.pipeline_tasks.runs.active.get_current_datetime",
            return_value=now,
        ):
            await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        await session.refresh(interrupted_job)
        await session.refresh(healthy_job)

        jobs = list(
            (
                await session.execute(
                    select(JobModel)
                    .where(JobModel.run_id == run.id)
                    .order_by(JobModel.replica_num, JobModel.submission_num)
                )
            ).scalars()
        )
        retried_job = next(job for job in jobs if job.replica_num == 0 and job.submission_num == 1)

        assert run.status == RunStatus.RUNNING
        assert interrupted_job.status == JobStatus.TERMINATING
        assert (
            interrupted_job.termination_reason == JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY
        )
        assert healthy_job.status == JobStatus.RUNNING
        assert retried_job.status == JobStatus.SUBMITTED
        assert len(jobs) == 3

    @pytest.mark.parametrize(
        "error",
        [
            JobConfigurationError("Error pulling configuration for image 'ubuntu': 403 Forbidden"),
            TransientJobConfigurationError("503 Service Unavailable"),
        ],
        ids=["permanent", "transient"],
    )
    async def test_skips_replica_retry_when_jobs_cannot_be_built(
        self, test_db, session: AsyncSession, worker: RunWorker, error: JobConfigurationError
    ) -> None:
        run = await self._create_service_with_replica_to_retry(session)

        with patch(_IMAGE_CONFIG_FETCH, side_effect=error):
            await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        assert run.termination_reason is None
        assert run.termination_reason_message is None
        assert run.job_submission_failures == 1
        assert run.lock_token is None
        jobs = (await session.execute(select(JobModel).where(JobModel.run_id == run.id))).all()
        assert len(jobs) == 2

    async def _create_service_with_replica_to_retry(self, session: AsyncSession) -> RunModel:
        """A running service with one healthy replica and one failed replica to retry."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            profile=Profile(
                name="default",
                retry=ProfileRetry(duration=Duration(3600), on_events=[RetryEvent.ERROR]),
            ),
            configuration=ServiceConfiguration(
                port=8080,
                image="ubuntu",
                commands=["echo Hi!"],
                replicas=Range[int](min=2, max=2),
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=run_spec,
            status=RunStatus.RUNNING,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.CONTAINER_EXITED_WITH_ERROR,
            replica_num=0,
            job_provisioning_data=get_job_provisioning_data(),
            last_processed_at=get_current_datetime(),
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            replica_num=1,
            job_provisioning_data=get_job_provisioning_data(),
        )
        lock_run(run)
        await session.commit()
        return run

    async def test_replica_retry_deletes_superseded_no_capacity_submissions(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            profile=Profile(
                name="default",
                retry=ProfileRetry(duration=Duration(3600), on_events=[RetryEvent.INTERRUPTION]),
            ),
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
            run_spec=run_spec,
            status=RunStatus.RUNNING,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            submitted_at=run.submitted_at,
            last_processed_at=run.last_processed_at,
            replica_num=1,
            job_provisioning_data=get_job_provisioning_data(),
        )
        superseded_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            submitted_at=run.submitted_at,
            last_processed_at=run.last_processed_at,
            replica_num=0,
            submission_num=0,
        )
        interrupted_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY,
            submitted_at=run.submitted_at,
            last_processed_at=run.last_processed_at,
            replica_num=0,
            submission_num=1,
            job_provisioning_data=get_job_provisioning_data(),
        )
        lock_run(run)
        await session.commit()

        now = run.submitted_at + timedelta(minutes=3)
        with patch(
            "dstack._internal.server.background.pipeline_tasks.runs.active.get_current_datetime",
            return_value=now,
        ):
            await worker.process(run_to_pipeline_item(run))

        jobs = list(
            (
                await session.execute(
                    select(JobModel)
                    .where(JobModel.run_id == run.id, JobModel.replica_num == 0)
                    .order_by(JobModel.submission_num)
                )
            ).scalars()
        )
        assert [j.submission_num for j in jobs] == [1, 2]
        assert superseded_job.id not in [j.id for j in jobs]
        assert interrupted_job.id in [j.id for j in jobs]
        assert jobs[-1].status == JobStatus.SUBMITTED

    async def test_retries_scheduled_run_no_capacity_from_trigger_time(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            profile=Profile(
                name="default",
                retry=ProfileRetry(duration=Duration(3600), on_events=[RetryEvent.NO_CAPACITY]),
            ),
            configuration=TaskConfiguration(
                commands=["echo hello"],
                schedule=Schedule(cron="15 * * * *"),
            ),
        )
        trigger_time = get_current_datetime() - timedelta(minutes=5)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=run_spec,
            status=RunStatus.SUBMITTED,
            submitted_at=get_current_datetime() - timedelta(hours=2),
            next_triggered_at=trigger_time,
            resubmission_attempt=0,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
        )
        lock_run(run)
        await session.commit()

        with patch(
            "dstack._internal.server.background.pipeline_tasks.runs.active.get_current_datetime",
            return_value=trigger_time + timedelta(minutes=10),
        ):
            await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.PENDING
        assert run.resubmission_attempt == 1
        assert run.lock_token is None

    async def test_terminates_scheduled_run_when_no_capacity_retry_exceeded_from_trigger_time(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            profile=Profile(
                name="default",
                retry=ProfileRetry(duration=Duration(600), on_events=[RetryEvent.NO_CAPACITY]),
            ),
            configuration=TaskConfiguration(
                commands=["echo hello"],
                schedule=Schedule(cron="15 * * * *"),
            ),
        )
        trigger_time = get_current_datetime() - timedelta(minutes=20)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=run_spec,
            status=RunStatus.SUBMITTED,
            submitted_at=get_current_datetime() - timedelta(hours=2),
            next_triggered_at=trigger_time,
            resubmission_attempt=0,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            job_provisioning_data=get_job_provisioning_data(hostname=None),
            last_processed_at=trigger_time + timedelta(minutes=19),
        )
        lock_run(run)
        await session.commit()

        with patch(
            "dstack._internal.server.background.pipeline_tasks.runs.active.get_current_datetime",
            return_value=trigger_time + timedelta(minutes=20),
        ):
            await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.TERMINATING
        assert run.termination_reason == RunTerminationReason.RETRY_LIMIT_EXCEEDED
        assert run.lock_token is None

    async def test_retries_replica_submitted_after_run_submission_on_no_capacity(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            profile=Profile(
                name="default",
                retry=ProfileRetry(duration=Duration(120), on_events=[RetryEvent.NO_CAPACITY]),
            ),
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
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            submitted_at=get_current_datetime() - timedelta(minutes=10),
        )
        # The first replica has been up since the run was submitted.
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            submitted_at=run.submitted_at,
            last_processed_at=run.submitted_at,
            replica_num=0,
            job_provisioning_data=get_job_provisioning_data(),
        )
        # The second replica was added two minutes later and got no capacity right away.
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            submitted_at=run.submitted_at + timedelta(minutes=2),
            last_processed_at=run.submitted_at + timedelta(minutes=2),
            replica_num=1,
        )
        lock_run(run)
        await session.commit()

        # Only 30 seconds have passed since the second replica was submitted, but the run
        # itself is already older than the 2-minute retry duration.
        with patch(
            "dstack._internal.server.background.pipeline_tasks.runs.active.get_current_datetime",
            return_value=run.submitted_at + timedelta(minutes=2, seconds=30),
        ):
            await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        assert run.termination_reason is None

        jobs = list(
            (
                await session.execute(
                    select(JobModel)
                    .where(JobModel.run_id == run.id, JobModel.replica_num == 1)
                    .order_by(JobModel.submission_num)
                )
            ).scalars()
        )
        # The replica is retried instead of exceeding the retry limit on its first failure.
        assert any(j.submission_num == 1 and j.status == JobStatus.SUBMITTED for j in jobs)

    async def test_terminates_when_no_capacity_retry_exceeded_since_first_submission(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            profile=Profile(
                name="default",
                retry=ProfileRetry(duration=Duration(120), on_events=[RetryEvent.NO_CAPACITY]),
            ),
            configuration=TaskConfiguration(commands=["echo hello"]),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=run_spec,
            status=RunStatus.SUBMITTED,
            submitted_at=get_current_datetime() - timedelta(minutes=10),
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            submitted_at=run.submitted_at,
            last_processed_at=run.submitted_at,
        )
        lock_run(run)
        await session.commit()

        # The job has been waiting for capacity for 5 minutes, twice the retry duration.
        with patch(
            "dstack._internal.server.background.pipeline_tasks.runs.active.get_current_datetime",
            return_value=run.submitted_at + timedelta(minutes=5),
        ):
            await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.TERMINATING
        assert run.termination_reason == RunTerminationReason.RETRY_LIMIT_EXCEEDED
        assert run.lock_token is None

    async def test_retrying_multinode_replica_terminates_active_sibling_jobs(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            profile=Profile(
                name="default",
                retry=ProfileRetry(duration=Duration(3600), on_events=[RetryEvent.ERROR]),
            ),
            configuration=TaskConfiguration(
                commands=["echo hello"],
                nodes=2,
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=run_spec,
            status=RunStatus.RUNNING,
        )
        failed_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.CONTAINER_EXITED_WITH_ERROR,
            replica_num=0,
            job_num=0,
            job_provisioning_data=get_job_provisioning_data(),
            last_processed_at=run.submitted_at,
        )
        running_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            replica_num=0,
            job_num=1,
            job_provisioning_data=get_job_provisioning_data(),
            last_processed_at=run.submitted_at,
        )
        lock_run(run)
        await session.commit()

        now = run.submitted_at + timedelta(minutes=1)
        with patch(
            "dstack._internal.server.background.pipeline_tasks.runs.active.get_current_datetime",
            return_value=now,
        ):
            await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        await session.refresh(failed_job)
        await session.refresh(running_job)

        assert run.status == RunStatus.PENDING
        assert failed_job.status == JobStatus.FAILED
        assert running_job.status == JobStatus.TERMINATING
        assert running_job.termination_reason == JobTerminationReason.TERMINATED_BY_SERVER
        assert running_job.termination_reason_message == "Run is to be resubmitted"

    async def test_transitions_to_pending_when_retry_duration_exceeded(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            profile=Profile(
                name="default",
                retry=ProfileRetry(duration=Duration(60), on_events=[RetryEvent.ERROR]),
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            resubmission_attempt=0,
        )
        # Last provisioned long ago so retry duration is exceeded
        very_old_time = get_current_datetime() - timedelta(hours=2)
        await create_job(
            session=session,
            run=run,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.CONTAINER_EXITED_WITH_ERROR,
            job_provisioning_data=get_job_provisioning_data(),
            last_processed_at=very_old_time,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.TERMINATING
        assert run.termination_reason == RunTerminationReason.RETRY_LIMIT_EXCEEDED
        assert run.lock_token is None

    @pytest.mark.parametrize(
        ("master_status", "worker_status", "worker_termination_reason"),
        [
            pytest.param(JobStatus.DONE, JobStatus.RUNNING, None, id="master-done"),
            pytest.param(JobStatus.TERMINATING, JobStatus.RUNNING, None, id="master-finishing"),
            pytest.param(
                JobStatus.DONE,
                JobStatus.FAILED,
                JobTerminationReason.CONTAINER_EXITED_WITH_ERROR,
                id="worker-failed",
            ),
        ],
    )
    async def test_stops_on_master_done(
        self,
        test_db,
        session: AsyncSession,
        worker: RunWorker,
        master_status: JobStatus,
        worker_status: JobStatus,
        worker_termination_reason: Optional[JobTerminationReason],
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            profile=Profile(name="default", stop_criteria=StopCriteria.MASTER_DONE),
            configuration=TaskConfiguration(commands=["echo hello"], nodes=2),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=run_spec,
            status=RunStatus.RUNNING,
        )
        await create_job(
            session=session,
            run=run,
            status=master_status,
            termination_reason=JobTerminationReason.DONE_BY_RUNNER,
            job_num=0,
        )
        await create_job(
            session=session,
            run=run,
            status=worker_status,
            termination_reason=worker_termination_reason,
            job_num=1,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.TERMINATING
        assert run.termination_reason == RunTerminationReason.ALL_JOBS_DONE

    async def test_sets_fleet_id_from_job_instance(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            status=InstanceStatus.BUSY,
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.SUBMITTED,
        )
        assert run.fleet_id is None
        await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            instance=instance,
            instance_assigned=True,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.fleet_id == fleet.id

    async def test_service_noop_when_at_desired_count(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        """Service with 1 RUNNING replica and desired=1 stays RUNNING, no new jobs."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo Hi!"],
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        assert run.desired_replica_count == 1
        assert run.desired_replica_counts is not None
        counts = json.loads(run.desired_replica_counts)
        assert counts == {"0": 1}
        assert run.lock_token is None

    async def test_service_scale_up(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        """Service with min=2 and 1 RUNNING replica creates 1 new SUBMITTED job."""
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
            status=RunStatus.SUBMITTED,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            replica_num=0,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        assert run.desired_replica_count == 2

        res = await session.execute(
            select(JobModel).where(JobModel.run_id == run.id).order_by(JobModel.replica_num)
        )
        jobs = list(res.scalars().all())
        assert len(jobs) == 2
        assert jobs[0].status == JobStatus.RUNNING
        assert jobs[0].replica_num == 0
        assert jobs[1].status == JobStatus.SUBMITTED
        assert jobs[1].replica_num == 1

    @pytest.mark.parametrize(
        "error",
        [JobConfigurationError("403 Forbidden"), TransientJobConfigurationError("503")],
        ids=["permanent", "transient"],
    )
    async def test_service_scale_up_skipped_when_jobs_cannot_be_built(
        self,
        test_db,
        session: AsyncSession,
        worker: RunWorker,
        error: JobConfigurationError,
    ) -> None:
        run = await self._create_service_to_scale_up(session, replica_groups=2)

        with patch(_IMAGE_CONFIG_FETCH, side_effect=error) as fetch_mock:
            await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        assert run.termination_reason is None
        assert run.lock_token is None
        # The first failure skips building jobs for the other group
        fetch_mock.assert_called_once()
        assert run.job_submission_failures == 1
        assert run.job_submission_failed_at is not None
        jobs = (await session.execute(select(JobModel).where(JobModel.run_id == run.id))).all()
        assert len(jobs) == 1
        events = await list_events(session)
        assert [e.message for e in events] == [
            f"Failed to create job submissions, will retry in 1m: {error.msg}"
        ]

    async def test_service_scale_up_waits_for_retry_delay_after_failure(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        run = await self._create_service_to_scale_up(session)
        run.job_submission_failures = 2
        run.job_submission_failed_at = get_current_datetime() - timedelta(minutes=1)
        await session.commit()

        fetch_mock = Mock()
        with patch(_IMAGE_CONFIG_FETCH, fetch_mock):
            await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        fetch_mock.assert_not_called()
        assert run.job_submission_failures == 2
        jobs = (await session.execute(select(JobModel).where(JobModel.run_id == run.id))).all()
        assert len(jobs) == 1
        assert await list_events(session) == []

    async def test_service_scale_up_resets_failures_once_jobs_are_built(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        run = await self._create_service_to_scale_up(session)
        run.job_submission_failures = 2
        run.job_submission_failed_at = get_current_datetime() - timedelta(minutes=3)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.job_submission_failures == 0
        assert run.job_submission_failed_at is None
        jobs = (await session.execute(select(JobModel).where(JobModel.run_id == run.id))).all()
        assert len(jobs) == 2

    async def _create_service_to_scale_up(
        self, session: AsyncSession, replica_groups: int = 1
    ) -> RunModel:
        """A running service with one replica that needs one more replica in each group."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        if replica_groups == 1:
            configuration = ServiceConfiguration(
                port=8080,
                image="ubuntu",
                commands=["echo Hi!"],
                replicas=Range[int](min=2, max=2),
            )
        else:
            configuration = ServiceConfiguration(
                port=8080,
                image="ubuntu",
                groups=[
                    ReplicaGroup(
                        name=f"group{i}",
                        replicas=Range[int](min=1, max=1),
                        commands=["echo Hi!"],
                    )
                    for i in range(replica_groups + 1)
                ],
            )
        run_spec = get_run_spec(repo_id=repo.name, configuration=configuration)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=run_spec,
            status=RunStatus.RUNNING,
        )
        job = await create_job(session=session, run=run, status=JobStatus.RUNNING, replica_num=0)
        if replica_groups > 1:
            job_spec = get_job_spec(job)
            job_spec.replica_group = "group0"
            job.job_spec_data = job_spec.model_dump_json()
        lock_run(run)
        await session.commit()
        return run

    @pytest.mark.parametrize(
        ("scaled_down_status", "graceful_termination_attempts"),
        [
            pytest.param(JobStatus.RUNNING, 0, id="running-stopped-gracefully"),
            pytest.param(JobStatus.PROVISIONING, None, id="provisioning-not-stopped"),
        ],
    )
    async def test_service_scale_down(
        self,
        test_db,
        session: AsyncSession,
        worker: RunWorker,
        scaled_down_status: JobStatus,
        graceful_termination_attempts: Optional[int],
    ) -> None:
        """Service with min=1 and 2 replicas terminates 1 with SCALED_DOWN."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo Hi!"],
                replicas=Range[int](min=1, max=1),
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
        )
        run.desired_replica_count = 2
        run.desired_replica_counts = json.dumps({"0": 2})
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            replica_num=0,
        )
        await create_job(
            session=session,
            run=run,
            status=scaled_down_status,
            replica_num=1,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        assert run.desired_replica_count == 1

        res = await session.execute(
            select(JobModel).where(JobModel.run_id == run.id).order_by(JobModel.replica_num)
        )
        jobs = list(res.scalars().all())
        assert len(jobs) == 2
        # The less important replica, or the later one if equal, is scaled down
        assert jobs[0].status == JobStatus.RUNNING
        assert jobs[0].graceful_termination_attempts is None
        assert jobs[1].status == JobStatus.TERMINATING
        assert jobs[1].termination_reason == JobTerminationReason.SCALED_DOWN
        assert jobs[1].graceful_termination_attempts == graceful_termination_attempts

    async def test_service_zero_scale_noop(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        """Active service with 0 desired and no active replicas stays in current status."""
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
            status=RunStatus.RUNNING,
        )
        run.desired_replica_count = 0
        run.desired_replica_counts = json.dumps({"0": 0})
        # Create a terminated/scaled-down job to have some job history
        await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATED,
            termination_reason=JobTerminationReason.SCALED_DOWN,
            replica_num=0,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        # All replicas scaled down → transitions to PENDING
        assert run.status == RunStatus.PENDING
        assert run.lock_token is None

    # `stop_criteria` is about jobs within a replica, and service replicas have a single job
    @pytest.mark.parametrize("stop_criteria", [StopCriteria.ALL_DONE, StopCriteria.MASTER_DONE])
    @pytest.mark.parametrize("done_job_status", [JobStatus.DONE, JobStatus.TERMINATING])
    async def test_service_resubmits_done_replica(
        self,
        test_db,
        session: AsyncSession,
        worker: RunWorker,
        stop_criteria: StopCriteria,
        done_job_status: JobStatus,
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            profile=Profile(name="default", stop_criteria=stop_criteria),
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
            status=RunStatus.RUNNING,
        )
        await create_job(
            session=session,
            run=run,
            status=done_job_status,
            termination_reason=JobTerminationReason.DONE_BY_RUNNER,
            replica_num=0,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            replica_num=1,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        res = await session.execute(
            select(JobModel)
            .where(JobModel.run_id == run.id)
            .order_by(JobModel.replica_num, JobModel.submission_num)
        )
        jobs = list(res.scalars().all())
        assert [(j.replica_num, j.submission_num, j.status) for j in jobs] == [
            (0, 0, done_job_status),
            (0, 1, JobStatus.SUBMITTED),
            (1, 0, JobStatus.RUNNING),
        ]

    @pytest.mark.parametrize("stop_criteria", [StopCriteria.ALL_DONE, StopCriteria.MASTER_DONE])
    async def test_service_transitions_to_pending_when_all_replicas_done(
        self,
        test_db,
        session: AsyncSession,
        worker: RunWorker,
        stop_criteria: StopCriteria,
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            profile=Profile(name="default", stop_criteria=stop_criteria),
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
            status=RunStatus.RUNNING,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.DONE,
            termination_reason=JobTerminationReason.DONE_BY_RUNNER,
            replica_num=0,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.DONE_BY_RUNNER,
            replica_num=1,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.PENDING
        assert run.termination_reason is None
        assert run.resubmission_attempt == 1
        assert run.lock_token is None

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
            status=RunStatus.RUNNING,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.DONE,
            termination_reason=JobTerminationReason.DONE_BY_RUNNER,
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
            return ActiveResult(
                run_update_map=ActiveRunUpdateMap(
                    status=RunStatus.TERMINATING,
                    termination_reason=RunTerminationReason.ALL_JOBS_DONE,
                ),
                new_job_models=[],
                job_id_to_update_map={},
            )

        with patch(
            "dstack._internal.server.background.pipeline_tasks.runs.active.process_active_run",
            new=AsyncMock(side_effect=intercept_process),
        ):
            await worker.process(item)

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING
        assert run.lock_token == new_lock_token

    async def test_service_in_place_deployment_bump(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        """Service with 1 RUNNING replica at deployment_num=0, run at deployment_num=1,
        same job spec → job gets deployment_num bumped to 1."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo Hi!"],
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            deployment_num=1,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
        )
        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        await session.refresh(job)
        assert job.deployment_num == 1

    async def test_service_in_place_deployment_bump_on_cpu_arch_widening(
        self, test_db, session: AsyncSession, worker: RunWorker, image_config_mock
    ) -> None:
        """
        A replica submitted when `cpu.arch` was always resolved to a specific value is not
        redeployed after the arch becomes unset (`any arch supported by the image`).
        """
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                image="debian",
                commands=["echo Hi!"],
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            deployment_num=1,
        )
        # `image_config_mock` reports a single-arch image, so the job spec gets `arch: x86`
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
            registered=True,
            ready=True,
        )
        assert get_job_spec(job).requirements.resources.cpu.arch == gpuhunt.CPUArchitecture.X86
        lock_run(run)
        await session.commit()

        # The same image now reports both architectures, so the new job spec leaves `arch` unset
        with patch(
            "dstack._internal.server.services.jobs.configurators.base"
            "._get_image_config_and_cpu_architectures",
            return_value=(
                image_config_mock,
                {gpuhunt.CPUArchitecture.X86, gpuhunt.CPUArchitecture.ARM},
            ),
        ):
            await worker.process(run_to_pipeline_item(run))

        session.expire_all()
        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        res = await session.execute(select(JobModel).where(JobModel.run_id == run.id))
        jobs = list(res.scalars().all())
        # No surge replica created, the existing one is marked as up-to-date
        assert len(jobs) == 1
        assert jobs[0].id == job.id
        assert jobs[0].status == JobStatus.RUNNING
        assert jobs[0].deployment_num == 1

    async def test_service_keeps_out_of_date_replica_when_jobs_cannot_be_built(
        self, test_db, session: AsyncSession, worker: RunWorker, image_config_mock
    ) -> None:
        """
        An out-of-date replica not receiving traffic is not replaced when it cannot be checked
        for in-place update, since the replacement cannot be built either.
        """
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                image="debian",
                commands=["echo Hi!"],
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.PROVISIONING,
            deployment_num=1,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            deployment_num=0,
        )
        run_id, job_id = run.id, job.id
        lock_run(run)
        await session.commit()

        with patch(_IMAGE_CONFIG_FETCH, side_effect=TransientJobConfigurationError("503")):
            await worker.process(run_to_pipeline_item(run))

        session.expire_all()
        res = await session.execute(select(JobModel).where(JobModel.run_id == run_id))
        jobs = list(res.scalars().all())
        assert len(jobs) == 1
        assert jobs[0].id == job_id
        assert jobs[0].status == JobStatus.PROVISIONING
        assert jobs[0].deployment_num == 0

    async def test_service_rolling_deployment_scale_up(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        """Service with 1 out-of-date RUNNING replica whose spec differs from the new
        deployment, desired=1 → creates 1 new replica (surge), old ready replica
        untouched."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo new!"],
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            deployment_num=1,
        )
        old_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
            registered=True,
            ready=True,
            replica_num=0,
        )
        # Make the old job's spec differ from the current run_spec so in-place bump
        # cannot be applied and rolling deployment is triggered instead.
        old_spec = get_job_spec(old_job)
        old_spec.commands = ["echo old!"]
        old_job.job_spec_data = old_spec.model_dump_json()
        await session.commit()

        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        res = await session.execute(
            select(JobModel).where(JobModel.run_id == run.id).order_by(JobModel.replica_num)
        )
        jobs = list(res.scalars().all())
        assert len(jobs) == 2
        # Old replica still RUNNING (ready, not terminated during rolling)
        assert jobs[0].status == JobStatus.RUNNING
        assert jobs[0].deployment_num == 0
        # New surge replica created
        assert jobs[1].status == JobStatus.SUBMITTED
        assert jobs[1].deployment_num == 1

    async def test_service_rolling_deployment_scale_down_old_unregistered(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        """Service with 1 up-to-date RUNNING+registered and 1 out-of-date RUNNING+unregistered
        replica (with a different spec) → old unregistered replica terminated."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo new!"],
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            deployment_num=1,
        )
        # Up-to-date registered replica
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=1,
            registered=True,
            ready=True,
            replica_num=0,
        )
        # Out-of-date unregistered replica with different spec
        old_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
            registered=False,
            ready=False,
            replica_num=1,
        )
        old_spec = get_job_spec(old_job)
        old_spec.commands = ["echo old!"]
        old_job.job_spec_data = old_spec.model_dump_json()
        await session.commit()

        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        await session.refresh(old_job)
        assert old_job.status == JobStatus.TERMINATING
        assert old_job.termination_reason == JobTerminationReason.SCALED_DOWN

    @pytest.mark.parametrize("failed_registration", [False, True])
    async def test_service_rolling_deployment_keeps_old_replica_until_new_replica_registered_with_gateway(
        self, test_db, session: AsyncSession, worker: RunWorker, failed_registration: bool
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
        gateway_replica_1 = await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=0
        )
        gateway_replica_2 = await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=1
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo new!"],
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            deployment_num=1,
            gateway=gateway,
        )
        old_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
            registered=True,
            ready=True,
            replica_num=0,
        )
        old_spec = get_job_spec(old_job)
        old_spec.commands = ["echo old!"]
        old_job.job_spec_data = old_spec.model_dump_json()
        new_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=1,
            registered=True,
            ready=True,
            replica_num=1,
        )
        # Old replica is fully registered — receiving traffic on every running gateway replica.
        session.add(
            ServiceReplicaRegistrationModel(
                job_id=old_job.id,
                gateway_replica_id=gateway_replica_1.id,
                is_registered=True,
                register_attempt=0,
            )
        )
        session.add(
            ServiceReplicaRegistrationModel(
                job_id=old_job.id,
                gateway_replica_id=gateway_replica_2.id,
                is_registered=True,
                register_attempt=0,
            )
        )
        # New replica is only confirmed registered on the first gateway replica.
        session.add(
            ServiceReplicaRegistrationModel(
                job_id=new_job.id,
                gateway_replica_id=gateway_replica_1.id,
                is_registered=True,
                register_attempt=0,
            )
        )
        if failed_registration:
            # Registration on the second gateway replica was attempted and failed.
            session.add(
                ServiceReplicaRegistrationModel(
                    job_id=new_job.id,
                    gateway_replica_id=gateway_replica_2.id,
                    is_registered=False,
                    register_attempt=2,
                )
            )
        await session.commit()

        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        await session.refresh(old_job)
        await session.refresh(new_job)
        assert old_job.status == JobStatus.RUNNING
        assert new_job.status == JobStatus.RUNNING

    async def test_service_rolling_deployment_scales_down_old_replica_once_new_replica_registered_with_gateway(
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
        gateway_replica_1 = await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=0
        )
        gateway_replica_2 = await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=1
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo new!"],
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            deployment_num=1,
            gateway=gateway,
        )
        old_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
            registered=True,
            ready=True,
            replica_num=0,
        )
        old_spec = get_job_spec(old_job)
        old_spec.commands = ["echo old!"]
        old_job.job_spec_data = old_spec.model_dump_json()
        new_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=1,
            registered=True,
            ready=True,
            replica_num=1,
        )
        for gateway_replica in (gateway_replica_1, gateway_replica_2):
            session.add(
                ServiceReplicaRegistrationModel(
                    job_id=old_job.id,
                    gateway_replica_id=gateway_replica.id,
                    is_registered=True,
                    register_attempt=0,
                )
            )
            session.add(
                ServiceReplicaRegistrationModel(
                    job_id=new_job.id,
                    gateway_replica_id=gateway_replica.id,
                    is_registered=True,
                    register_attempt=0,
                )
            )
        await session.commit()

        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        await session.refresh(old_job)
        await session.refresh(new_job)
        assert old_job.status == JobStatus.TERMINATING
        assert old_job.termination_reason == JobTerminationReason.SCALED_DOWN
        assert new_job.status == JobStatus.RUNNING

    async def test_service_rolling_deployment_keeps_old_replica_when_new_gateway_replica_not_synced(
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
        gateway_replica_1 = await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=0
        )
        # The second gateway replica has just become RUNNING and has not been synced yet,
        # so no service replica is registered on it.
        await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=1
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo new!"],
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            deployment_num=1,
            gateway=gateway,
        )
        old_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
            registered=True,
            ready=True,
            replica_num=0,
        )
        old_spec = get_job_spec(old_job)
        old_spec.commands = ["echo old!"]
        old_job.job_spec_data = old_spec.model_dump_json()
        # The replacement is not ready yet, so the old replica is the only one serving.
        new_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=1,
            registered=False,
            ready=False,
            replica_num=1,
        )
        session.add(
            ServiceReplicaRegistrationModel(
                job_id=old_job.id,
                gateway_replica_id=gateway_replica_1.id,
                is_registered=True,
                register_attempt=0,
            )
        )
        await session.commit()

        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        await session.refresh(old_job)
        await session.refresh(new_job)
        assert old_job.status == JobStatus.RUNNING
        assert new_job.status == JobStatus.RUNNING

    async def test_service_rolling_deployment_stops_old_replica_without_traffic_not_partially_registered_one(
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
        gateway_replica_1 = await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=0
        )
        # The second gateway replica has not been synced yet
        await create_gateway_replica(
            session=session, gateway_id=gateway.id, backend=backend, replica_num=1
        )
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo new!"],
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
            status=RunStatus.RUNNING,
            deployment_num=1,
            gateway=gateway,
        )
        # Its probes never passed, so it receives no traffic
        old_job_without_traffic = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
            registered=False,
            ready=False,
            replica_num=0,
        )
        # Receives traffic through the first gateway replica
        old_job_partially_registered = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
            registered=True,
            ready=True,
            replica_num=1,
        )
        for old_job in (old_job_without_traffic, old_job_partially_registered):
            old_spec = get_job_spec(old_job)
            old_spec.commands = ["echo old!"]
            old_job.job_spec_data = old_spec.model_dump_json()
        # The surge replica is not ready yet
        new_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=1,
            registered=False,
            ready=False,
            replica_num=2,
        )
        session.add(
            ServiceReplicaRegistrationModel(
                job_id=old_job_partially_registered.id,
                gateway_replica_id=gateway_replica_1.id,
                is_registered=True,
                register_attempt=0,
            )
        )
        await session.commit()

        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        await session.refresh(old_job_without_traffic)
        await session.refresh(old_job_partially_registered)
        await session.refresh(new_job)
        assert old_job_without_traffic.status == JobStatus.TERMINATING
        assert old_job_without_traffic.termination_reason == JobTerminationReason.SCALED_DOWN
        assert old_job_partially_registered.status == JobStatus.RUNNING
        assert new_job.status == JobStatus.RUNNING

    async def test_service_router_rolling_deployment_surges_ready_worker_replica(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=_router_worker_service_configuration(),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            deployment_num=1,
        )
        # Up-to-date router replica
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=1,
            registered=True,
            ready=True,
            replica_num=0,
            replica_group_name="router",
        )
        # Out-of-date worker replica: ready to serve traffic but never registered.
        old_worker_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
            registered=False,
            ready=True,
            replica_num=1,
            replica_group_name="worker",
        )
        old_spec = get_job_spec(old_worker_job)
        old_spec.commands = ["echo old worker!"]
        old_worker_job.job_spec_data = old_spec.model_dump_json()
        await session.commit()

        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        await session.refresh(old_worker_job)
        assert old_worker_job.status == JobStatus.RUNNING
        assert old_worker_job.ready
        assert not old_worker_job.registered
        assert old_worker_job.deployment_num == 0

        res = await session.execute(
            select(JobModel).where(
                JobModel.run_id == run.id,
                JobModel.replica_num == 2,
            )
        )
        new_worker_job = res.scalar_one()
        assert new_worker_job.status == JobStatus.SUBMITTED
        assert new_worker_job.deployment_num == 1

    async def test_service_router_rolling_deployment_scales_down_unready_worker_replica(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=_router_worker_service_configuration(),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            deployment_num=1,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=1,
            registered=True,
            ready=True,
            replica_num=0,
            replica_group_name="router",
        )
        # Out-of-date worker replica that never became ready.
        old_worker_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
            registered=False,
            ready=False,
            replica_num=1,
            replica_group_name="worker",
        )
        old_spec = get_job_spec(old_worker_job)
        old_spec.commands = ["echo old worker!"]
        old_worker_job.job_spec_data = old_spec.model_dump_json()
        await session.commit()

        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        await session.refresh(old_worker_job)
        assert old_worker_job.status == JobStatus.TERMINATING
        assert old_worker_job.termination_reason == JobTerminationReason.SCALED_DOWN

    async def test_service_router_rolling_deployment_terminates_out_of_date_worker_once_replacement_ready(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=_router_worker_service_configuration(),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
            deployment_num=1,
        )
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=1,
            registered=True,
            ready=True,
            replica_num=0,
            replica_group_name="router",
        )
        # Out-of-date worker replica, still ready and serving traffic (surge in progress).
        old_worker_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=0,
            registered=False,
            ready=True,
            replica_num=1,
            replica_group_name="worker",
        )
        old_spec = get_job_spec(old_worker_job)
        old_spec.commands = ["echo old worker!"]
        old_worker_job.job_spec_data = old_spec.model_dump_json()
        # Up-to-date surge worker replica has become ready → the old replica is now excess.
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            deployment_num=1,
            registered=False,
            ready=True,
            replica_num=2,
            replica_group_name="worker",
        )
        await session.commit()

        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        await session.refresh(old_worker_job)
        assert old_worker_job.status == JobStatus.TERMINATING
        assert old_worker_job.termination_reason == JobTerminationReason.SCALED_DOWN

    async def test_service_removed_group_cleanup(
        self, test_db, session: AsyncSession, worker: RunWorker
    ) -> None:
        """Service run with jobs belonging to group "old" not in current config →
        those jobs get TERMINATING with SCALED_DOWN."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        # Current config only has group "0" (default)
        run_spec = get_run_spec(
            repo_id=repo.name,
            run_name="service-run",
            configuration=ServiceConfiguration(
                port=8080,
                commands=["echo Hi!"],
            ),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="service-run",
            run_spec=run_spec,
            status=RunStatus.RUNNING,
        )
        # Active replica in current group "0"
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            replica_num=0,
        )
        # Replica belonging to a removed group "old" — manually set job_spec_data
        old_group_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            replica_num=1,
        )
        # Patch the job spec to have replica_group="old"
        old_spec = get_job_spec(old_group_job)
        old_spec.replica_group = "old"
        old_group_job.job_spec_data = old_spec.model_dump_json()
        await session.commit()

        lock_run(run)
        await session.commit()

        await worker.process(run_to_pipeline_item(run))

        await session.refresh(run)
        assert run.status == RunStatus.RUNNING

        await session.refresh(old_group_job)
        assert old_group_job.status == JobStatus.TERMINATING
        assert old_group_job.termination_reason == JobTerminationReason.SCALED_DOWN


def _router_worker_service_configuration() -> ServiceConfiguration:
    return ServiceConfiguration.model_validate(
        {
            "type": "service",
            "port": 8000,
            "image": "ubuntu",
            "replicas": [
                {"name": "worker", "commands": ["echo worker"], "count": 1},
                {
                    "name": "router",
                    "router": {"type": "smg"},
                    "commands": ["echo router"],
                    "count": 1,
                },
            ],
        }
    )
