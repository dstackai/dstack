import asyncio
import uuid
from contextlib import ExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional, Sequence
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
import time_machine
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dstack._internal import settings
from dstack._internal.core.errors import InstancePreemptedError, NoCapacityError, SSHError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import NetworkMode, validate_json_extra_ignore
from dstack._internal.core.models.configurations import (
    DevEnvironmentConfiguration,
    ProbeConfig,
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.duration import Duration
from dstack._internal.core.models.gateways import GatewayReplicaStatus, GatewayStatus
from dstack._internal.core.models.instances import InstanceStatus
from dstack._internal.core.models.profiles import (
    Profile,
    RetryEvent,
    StartupOrder,
    UtilizationPolicy,
)
from dstack._internal.core.models.runs import (
    ClusterInfo,
    ImagePullProgress,
    Job,
    JobProvisioningData,
    JobRuntimeData,
    JobSpec,
    JobStatus,
    JobSubmission,
    JobTerminationReason,
    RunSpec,
    RunStatus,
)
from dstack._internal.core.models.volumes import InstanceMountPoint, VolumeMountPoint, VolumeStatus
from dstack._internal.core.services.ssh.tunnel import SSHTunnel
from dstack._internal.server import settings as server_settings
from dstack._internal.server.background.pipeline_tasks.instances import InstanceWorker
from dstack._internal.server.background.pipeline_tasks.jobs_running import (
    JOB_DISCONNECTED_RETRY_TIMEOUT,
    MAX_DURATION_ENFORCEMENT_GRACE,
    JobRunningFetcher,
    JobRunningPipeline,
    JobRunningPipelineItem,
    JobRunningWorker,
    _build_nodes_ip_view,
    _build_replica_groups_ip_view,
    _can_user_access_host,
    _fetch_run_model,
    _get_cluster_info,
    _prepare_runner_submission,
    _ProcessContext,
    _ProcessResult,
    _referenced_ips_ready,
    _should_wait_for_replica_provisioning,
    _SubmitJobToRunnerResult,
)
from dstack._internal.server.background.pipeline_tasks.runs import RunPipeline
from dstack._internal.server.models import JobModel, ProbeModel, ServiceReplicaRegistrationModel
from dstack._internal.server.schemas.runner import (
    HealthcheckResponse,
    JobInfoResponse,
    JobStateEvent,
    PortMapping,
    PullResponse,
    TaskStatus,
)
from dstack._internal.server.services.jobs import server_connection
from dstack._internal.server.services.jobs.server_connection import job_server_connections_pool
from dstack._internal.server.services.readiness_gates import ROUTABLE_READINESS_GATE_TYPE
from dstack._internal.server.services.runner.client import RunnerClient, ShimClient
from dstack._internal.server.services.volumes import volume_model_to_volume
from dstack._internal.server.testing.common import (
    clear_events,
    create_backend,
    create_code,
    create_export,
    create_fleet,
    create_gateway,
    create_gateway_replica,
    create_instance,
    create_job,
    create_job_metrics_point,
    create_probe,
    create_project,
    create_readiness_gate,
    create_repo,
    create_run,
    create_user,
    create_volume,
    get_job_provisioning_data,
    get_job_runtime_data,
    get_run_spec,
    get_runner_job_submission_mismatch_error,
    get_volume_configuration,
    list_events,
    mock_lease,
)
from dstack._internal.utils.common import get_current_datetime, get_or_error
from dstack._internal.utils.interpolator import InterpolatorError
from tests._internal.server.background.pipeline_tasks.instances.helpers import process_instance

USER_SSH_PUBLIC_KEY = (
    "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA"
)

pytestmark = pytest.mark.usefixtures("image_config_mock", "test_log_storage")


@dataclass
class _ProbeSetup:
    success_streak: int
    ready_after: int


@pytest.fixture
def fetcher() -> JobRunningFetcher:
    return JobRunningFetcher(
        queue=asyncio.Queue(),
        queue_desired_minsize=1,
        min_processing_interval=timedelta(seconds=10),
        lock_timeout=timedelta(seconds=30),
        heartbeater=Mock(),
    )


@pytest.fixture
def worker() -> JobRunningWorker:
    return JobRunningWorker(queue=Mock(), heartbeater=Mock(), pipeline_hinter=Mock())


@pytest.fixture
def ssh_tunnel_mock(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = MagicMock(spec_set=SSHTunnel)
    monkeypatch.setattr(
        "dstack._internal.server.services.ssh_connections.connection.SSHTunnel", mock
    )
    return mock


@pytest.fixture
def shim_client_mock(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock(spec_set=ShimClient)
    mock.healthcheck.return_value = HealthcheckResponse(service="dstack-shim", version="latest")
    mock.get_task.return_value.image_pull_progress = None
    monkeypatch.setattr(
        "dstack._internal.server.services.runner.client.ShimClient.from_address",
        Mock(return_value=mock),
    )
    return mock


@pytest.fixture
def runner_client_mock(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock(spec_set=RunnerClient)
    mock.healthcheck.return_value = HealthcheckResponse(
        service="dstack-runner", version="0.0.1.dev2"
    )
    monkeypatch.setattr(
        "dstack._internal.server.services.runner.client.RunnerClient.from_address",
        Mock(return_value=mock),
    )
    return mock


def _lock_job_foreign(job_model) -> None:
    job_model.lock_expires_at = get_current_datetime() + timedelta(minutes=1)
    job_model.lock_token = uuid.uuid4()
    job_model.lock_owner = "OtherPipeline"


def _lock_job_expired_same_owner(job_model) -> None:
    job_model.lock_expires_at = get_current_datetime() - timedelta(minutes=1)
    job_model.lock_token = uuid.uuid4()
    job_model.lock_owner = JobRunningPipeline.__name__


def _lock_job(job_model) -> None:
    job_model.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
    job_model.lock_token = uuid.uuid4()
    job_model.lock_owner = JobRunningPipeline.__name__


def _job_to_pipeline_item(job_model) -> JobRunningPipelineItem:
    assert job_model.lock_token is not None
    assert job_model.lock_expires_at is not None
    return JobRunningPipelineItem(
        __tablename__=job_model.__tablename__,
        id=job_model.id,
        lock_token=job_model.lock_token,
        lock_expires_at=job_model.lock_expires_at,
        prev_lock_expired=False,
        status=job_model.status,
        replica_num=job_model.replica_num,
    )


async def _process_job(
    session: AsyncSession,
    worker: JobRunningWorker,
    job_model,
) -> None:
    _lock_job(job_model)
    await session.commit()
    await worker.process(_job_to_pipeline_item(job_model))


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestJobRunningFetcher:
    async def test_fetch_selects_eligible_jobs_and_sets_lock_fields(
        self, test_db, session: AsyncSession, fetcher: JobRunningFetcher
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        now = get_current_datetime()
        stale = now - timedelta(minutes=1)

        provisioning = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            last_processed_at=stale - timedelta(seconds=4),
        )
        pulling = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            last_processed_at=stale - timedelta(seconds=3),
        )
        running = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            last_processed_at=stale - timedelta(seconds=2),
        )
        expired_same_owner = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            last_processed_at=stale - timedelta(seconds=1),
        )
        _lock_job_expired_same_owner(expired_same_owner)

        recent = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            last_processed_at=now,
        )
        foreign_locked = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            last_processed_at=stale,
        )
        _lock_job_foreign(foreign_locked)
        finished = await create_job(
            session=session,
            run=run,
            status=JobStatus.DONE,
            last_processed_at=stale - timedelta(seconds=5),
        )
        await session.commit()

        items = await fetcher.fetch(limit=10)

        assert [item.id for item in items] == [
            provisioning.id,
            pulling.id,
            running.id,
            expired_same_owner.id,
        ]
        assert [item.status for item in items] == [
            JobStatus.PROVISIONING,
            JobStatus.PULLING,
            JobStatus.RUNNING,
            JobStatus.RUNNING,
        ]

        for job in [
            provisioning,
            pulling,
            running,
            expired_same_owner,
            recent,
            foreign_locked,
            finished,
        ]:
            await session.refresh(job)

        fetched_jobs = [provisioning, pulling, running, expired_same_owner]
        assert all(job.lock_owner == JobRunningPipeline.__name__ for job in fetched_jobs)
        assert all(job.lock_expires_at is not None for job in fetched_jobs)
        assert all(job.lock_token is not None for job in fetched_jobs)
        assert len({job.lock_token for job in fetched_jobs}) == 1

        assert recent.lock_owner is None
        assert foreign_locked.lock_owner == "OtherPipeline"
        assert finished.lock_owner is None

    async def test_fetch_excludes_jobs_from_terminating_runs(
        self, test_db, session: AsyncSession, fetcher: JobRunningFetcher
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        active_run = await create_run(session=session, project=project, repo=repo, user=user)
        terminating_run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="terminating-run",
            status=RunStatus.TERMINATING,
        )
        now = get_current_datetime()
        stale = now - timedelta(minutes=1)

        active_job = await create_job(
            session=session,
            run=active_run,
            status=JobStatus.RUNNING,
            last_processed_at=stale - timedelta(seconds=1),
        )
        terminating_run_job = await create_job(
            session=session,
            run=terminating_run,
            status=JobStatus.RUNNING,
            last_processed_at=stale - timedelta(seconds=2),
        )

        items = await fetcher.fetch(limit=10)

        assert [item.id for item in items] == [active_job.id]

        await session.refresh(active_job)
        await session.refresh(terminating_run_job)

        assert active_job.lock_owner == JobRunningPipeline.__name__
        assert terminating_run_job.lock_owner is None

    async def test_fetch_allows_stale_job_locks_even_if_run_is_waiting_for_job_locks(
        self, test_db, session: AsyncSession, fetcher: JobRunningFetcher
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        stale = get_current_datetime() - timedelta(minutes=1)

        run.lock_owner = RunPipeline.__name__
        run.lock_token = None
        run.lock_expires_at = None

        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            last_processed_at=stale - timedelta(seconds=1),
        )
        _lock_job_expired_same_owner(job)
        await session.commit()

        items = await fetcher.fetch(limit=10)

        assert [item.id for item in items] == [job.id]

        await session.refresh(job)
        assert job.lock_owner == JobRunningPipeline.__name__

    async def test_fetch_excludes_jobs_when_run_is_waiting_for_related_job_locks(
        self, test_db, session: AsyncSession, fetcher: JobRunningFetcher
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        stale = get_current_datetime() - timedelta(minutes=1)

        run.lock_owner = RunPipeline.__name__
        run.lock_token = None
        run.lock_expires_at = None

        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            last_processed_at=stale - timedelta(seconds=1),
        )
        await session.commit()

        items = await fetcher.fetch(limit=10)

        assert items == []

        await session.refresh(job)
        assert job.lock_owner is None

    async def test_fetch_returns_oldest_jobs_first_up_to_limit(
        self, test_db, session: AsyncSession, fetcher: JobRunningFetcher
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        now = get_current_datetime()

        oldest = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            last_processed_at=now - timedelta(minutes=3),
        )
        middle = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            last_processed_at=now - timedelta(minutes=2),
        )
        newest = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            last_processed_at=now - timedelta(minutes=1),
        )

        items = await fetcher.fetch(limit=2)

        assert [item.id for item in items] == [oldest.id, middle.id]

        await session.refresh(oldest)
        await session.refresh(middle)
        await session.refresh(newest)

        assert oldest.lock_owner == JobRunningPipeline.__name__
        assert middle.lock_owner == JobRunningPipeline.__name__
        assert newest.lock_owner is None


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestJobRunningWorker:
    async def test_process_skips_when_lock_token_changes(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=False),
            instance=instance,
            instance_assigned=True,
        )
        _lock_job(job)
        await session.commit()

        item = _job_to_pipeline_item(job)
        new_lock_token = uuid.uuid4()
        job.lock_token = new_lock_token
        await session.commit()

        await worker.process(item)
        await session.refresh(job)

        assert job.lock_token == new_lock_token
        assert job.status == JobStatus.PROVISIONING
        assert job.lock_owner == JobRunningPipeline.__name__

    async def test_leaves_provisioning_job_unchanged_if_runner_not_alive(
        self, test_db, session: AsyncSession, worker: JobRunningWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=False),
            instance=instance,
            instance_assigned=True,
        )

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_file_archives",
                new_callable=AsyncMock,
            ) as get_job_file_archives_mock,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_code",
                new_callable=AsyncMock,
            ) as get_job_code_mock,
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.healthcheck.return_value = None
            await _process_job(session, worker, job)
            ssh_tunnel_cls.assert_called_once()
            runner_client_mock.healthcheck.assert_called_once()
            get_job_file_archives_mock.assert_not_awaited()
            get_job_code_mock.assert_not_awaited()

        await session.refresh(job)
        assert job.status == JobStatus.PROVISIONING
        assert job.lock_token is None
        assert job.lock_owner is None

    @pytest.mark.parametrize(
        ["has_repo_code", "runner_version", "upload_code_call_expected"],
        [
            pytest.param(False, "0.20.17", False, id="without-repo-code-new-runner"),
            pytest.param(True, "0.20.17", True, id="with-repo-code-new-runner"),
            pytest.param(False, "0.20.16", True, id="without-repo-code-old-runner"),
            pytest.param(True, "0.20.16", True, id="with-repo-code-old-runner"),
        ],
    )
    async def test_runs_provisioning_job(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        runner_version: str,
        has_repo_code: bool,
        upload_code_call_expected: bool,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        repo_code_hash: Optional[str] = None
        if has_repo_code:
            repo_code_hash = "blob_hash"
            await create_code(session=session, repo=repo, blob_hash=repo_code_hash, blob=b"blob")
        run_spec = get_run_spec(
            run_name="test-run",
            repo_id=repo.name,
            repo_code_hash=repo_code_hash,
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name=run_spec.run_name,
            run_spec=run_spec,
        )
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=False),
            job_runtime_data=get_job_runtime_data(),
            instance=instance,
            instance_assigned=True,
        )
        before_processed_at = job.last_processed_at

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            patch.object(RunnerClient, "_healthcheck") as healthcheck_mock,
            patch.object(RunnerClient, "submit_job") as submit_job_mock,
            patch.object(RunnerClient, "upload_code") as upload_code_mock,
            patch.object(RunnerClient, "run_job") as run_job_mock,
        ):
            healthcheck_mock.return_value = HealthcheckResponse(
                service="dstack-runner", version=runner_version
            )
            run_job_mock.return_value = JobInfoResponse(
                working_dir="/dstack/run", username="dstack"
            )
            await _process_job(session, worker, job)
            assert ssh_tunnel_cls.call_count == 2
            assert healthcheck_mock.call_count == 2
            submit_job_mock.assert_called_once()
            if upload_code_call_expected:
                upload_code_mock.assert_called_once()
            else:
                upload_code_mock.assert_not_called()
            run_job_mock.assert_called_once()

        await session.refresh(job)
        assert job.status == JobStatus.RUNNING
        assert job.lock_token is None
        assert job.lock_expires_at is None
        assert job.lock_owner is None
        assert job.last_processed_at > before_processed_at
        job_runtime_data = validate_json_extra_ignore(
            JobRuntimeData, get_or_error(job.job_runtime_data)
        )
        assert job_runtime_data.working_dir == "/dstack/run"
        assert job_runtime_data.username == "dstack"

    @pytest.mark.parametrize(
        ("age_minutes", "expected_status"),
        [(20, JobStatus.PROVISIONING), (31, JobStatus.TERMINATING)],
    )
    async def test_cloudrift_provisioning_waits_for_shim_within_timeout(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        age_minutes: int,
        expected_status: JobStatus,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
            backend=BackendType.CLOUDRIFT,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime() - timedelta(minutes=age_minutes),
            job_provisioning_data=get_job_provisioning_data(
                dockerized=True, backend=BackendType.CLOUDRIFT
            ),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.healthcheck.return_value = None

        await _process_job(session, worker, job)
        await session.refresh(job)

        assert job.status == expected_status
        assert job.termination_reason == (
            JobTerminationReason.WAITING_RUNNER_LIMIT_EXCEEDED
            if expected_status == JobStatus.TERMINATING
            else None
        )
        shim_client_mock.submit_task.assert_not_called()

    @pytest.mark.parametrize("sshproxy_enforced", [False, True])
    async def test_provisioning_shim(
        self,
        monkeypatch: pytest.MonkeyPatch,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        sshproxy_enforced: bool,
    ):
        monkeypatch.setattr(
            "dstack._internal.server.settings.SSHPROXY_ENFORCED", sshproxy_enforced
        )
        project_ssh_pub_key = "__project_ssh_pub_key__"
        project = await create_project(session=session, ssh_public_key=project_ssh_pub_key)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(run_name="test-run", repo_id=repo.name)
        run_spec.ssh_key_pub = f"{USER_SSH_PUBLIC_KEY}  user\t@  host"
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="test-run",
            run_spec=run_spec,
        )
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job_provisioning_data = get_job_provisioning_data(dockerized=True)

        with patch(
            "dstack._internal.server.services.jobs.configurators.base.get_default_python_verison"
        ) as py_version:
            py_version.return_value = "3.13"
            job = await create_job(
                session=session,
                run=run,
                status=JobStatus.PROVISIONING,
                submitted_at=get_current_datetime(),
                job_provisioning_data=job_provisioning_data,
                instance=instance,
                instance_assigned=True,
            )

        await _process_job(session, worker, job)

        ssh_tunnel_mock.assert_called_once()
        shim_client_mock.healthcheck.assert_called_once()
        shim_client_mock.submit_task.assert_called_once_with(
            task_id=job.id,
            name="test-run-0-0",
            registry_username="",
            registry_password="",
            image_name=(
                f"dstackai/base:{settings.DSTACK_DOCKER_BASE_IMAGE_VERSION}-"
                f"base-ubuntu{settings.DSTACK_DOCKER_BASE_IMAGE_UBUNTU_VERSION}"
            ),
            container_user="root",
            privileged=False,
            gpu=None,
            cpu=None,
            memory=None,
            shm_size=None,
            network_mode=NetworkMode.HOST,
            volumes=[],
            volume_mounts=[],
            instance_mounts=[],
            gpu_devices=[],
            host_ssh_user="" if sshproxy_enforced else "ubuntu",
            host_ssh_keys=[] if sshproxy_enforced else [run_spec.ssh_key_pub],
            container_ssh_keys=[project_ssh_pub_key]
            if sshproxy_enforced
            else [project_ssh_pub_key, f"{USER_SSH_PUBLIC_KEY} user @ host"],
            instance_id=job_provisioning_data.instance_id,
        )
        await session.refresh(job)
        assert job.status == JobStatus.PULLING

    @pytest.mark.parametrize("marketplace", [False, True])
    async def test_provisioning_shim_gives_no_access_to_marketplace_host(
        self,
        monkeypatch: pytest.MonkeyPatch,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        marketplace: bool,
    ):
        monkeypatch.setattr("dstack._internal.server.settings.SSHPROXY_ENFORCED", False)
        user = await create_user(session=session)
        exporter_project = await create_project(session=session, name="exporter", owner=user)
        importer_project = await create_project(session=session, name="importer", owner=user)
        fleet = await create_fleet(session=session, project=exporter_project)
        instance = await create_instance(
            session=session, project=exporter_project, status=InstanceStatus.BUSY, fleet=fleet
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
            marketplace=marketplace,
        )
        backend = await create_backend(session=session, project_id=importer_project.id)
        gateway = await create_gateway(
            session=session,
            project_id=importer_project.id,
            backend_id=backend.id,
            status=GatewayStatus.RUNNING,
        )
        repo = await create_repo(session=session, project_id=importer_project.id)
        run_spec = get_run_spec(
            run_name="test-run",
            repo_id=repo.name,
            configuration=ServiceConfiguration(port=80, image="ubuntu", model="my-model"),
        )
        run_spec.ssh_key_pub = USER_SSH_PUBLIC_KEY
        run = await create_run(
            session=session,
            project=importer_project,
            repo=repo,
            user=user,
            gateway=gateway,
            run_spec=run_spec,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )

        await _process_job(session, worker, job)

        await session.refresh(job)
        assert job.status == JobStatus.PULLING
        task = shim_client_mock.submit_task.call_args.kwargs
        assert task["host_ssh_keys"] == ([] if marketplace else [USER_SSH_PUBLIC_KEY])

    async def test_user_cannot_access_host_that_is_no_longer_imported(
        self, monkeypatch: pytest.MonkeyPatch, test_db, session: AsyncSession
    ):
        monkeypatch.setattr("dstack._internal.server.settings.SSHPROXY_ENFORCED", False)
        user = await create_user(session=session)
        exporter_project = await create_project(session=session, name="exporter", owner=user)
        importer_project = await create_project(session=session, name="importer", owner=user)
        fleet = await create_fleet(session=session, project=exporter_project)
        instance = await create_instance(session=session, project=exporter_project, fleet=fleet)
        repo = await create_repo(session=session, project_id=importer_project.id)
        run = await create_run(session=session, project=importer_project, repo=repo, user=user)
        job = await create_job(session=session, run=run, instance=instance)

        assert not await _can_user_access_host(session, job)

    @pytest.mark.parametrize("privileged", [False, True])
    async def test_provisioning_shim_with_volumes(
        self,
        monkeypatch: pytest.MonkeyPatch,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        privileged: bool,
    ):
        monkeypatch.setattr("dstack._internal.server.settings.SSHPROXY_ENFORCED", False)
        project_ssh_pub_key = "__project_ssh_pub_key__"
        project = await create_project(session=session, ssh_public_key=project_ssh_pub_key)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        volume = await create_volume(
            session=session,
            project=project,
            user=user,
            status=VolumeStatus.ACTIVE,
            configuration=get_volume_configuration(
                name="my-vol", backend=BackendType.AWS, region="us-east-1"
            ),
            backend=BackendType.AWS,
            region="us-east-1",
        )
        run_spec = get_run_spec(run_name="test-run", repo_id=repo.name)
        run_spec.ssh_key_pub = USER_SSH_PUBLIC_KEY
        run_spec.configuration.privileged = privileged
        run_spec.configuration.volumes = [
            VolumeMountPoint(name="my-vol", path="/volume"),
            InstanceMountPoint(instance_path="/root/.cache", path="/cache"),
        ]
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="test-run",
            run_spec=run_spec,
        )
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job_provisioning_data = get_job_provisioning_data(dockerized=True)

        with patch(
            "dstack._internal.server.services.jobs.configurators.base.get_default_python_verison"
        ) as py_version:
            py_version.return_value = "3.13"
            job = await create_job(
                session=session,
                run=run,
                status=JobStatus.PROVISIONING,
                submitted_at=get_current_datetime(),
                job_provisioning_data=job_provisioning_data,
                instance=instance,
                instance_assigned=True,
            )

        await _process_job(session, worker, job)

        ssh_tunnel_mock.assert_called_once()
        shim_client_mock.healthcheck.assert_called_once()
        shim_client_mock.submit_task.assert_called_once_with(
            task_id=job.id,
            name="test-run-0-0",
            registry_username="",
            registry_password="",
            image_name=(
                f"dstackai/base:{settings.DSTACK_DOCKER_BASE_IMAGE_VERSION}-"
                f"base-ubuntu{settings.DSTACK_DOCKER_BASE_IMAGE_UBUNTU_VERSION}"
            ),
            container_user="root",
            privileged=privileged,
            gpu=None,
            cpu=None,
            memory=None,
            shm_size=None,
            network_mode=NetworkMode.HOST,
            volumes=[volume_model_to_volume(volume)],
            volume_mounts=[VolumeMountPoint(name="my-vol", path="/volume")],
            instance_mounts=[InstanceMountPoint(instance_path="/root/.cache", path="/cache")],
            gpu_devices=[],
            host_ssh_user="ubuntu",
            host_ssh_keys=[USER_SSH_PUBLIC_KEY],
            container_ssh_keys=[project_ssh_pub_key, USER_SSH_PUBLIC_KEY],
            instance_id=job_provisioning_data.instance_id,
        )
        await session.refresh(job)
        assert job.status == JobStatus.PULLING

    async def test_pulling_shim(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        repo_code_hash = "blob_hash"
        await create_code(session=session, repo=repo, blob_hash=repo_code_hash, blob=b"blob")
        run_spec = get_run_spec(
            run_name="test-run",
            repo_id=repo.name,
            repo_code_hash=repo_code_hash,
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name=run_spec.run_name,
            run_spec=run_spec,
        )
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            job_runtime_data=get_job_runtime_data(network_mode="bridge", ports=None),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING
        shim_client_mock.get_task.return_value.ports = [
            PortMapping(container=10022, host=32771),
            PortMapping(container=10999, host=32772),
        ]
        runner_client_mock.run_job.return_value = JobInfoResponse(
            working_dir="/dstack/run", username="dstack"
        )

        await _process_job(session, worker, job)

        assert ssh_tunnel_mock.call_count == 3
        shim_client_mock.get_task.assert_called_once()
        assert runner_client_mock.healthcheck.call_count == 2
        runner_client_mock.submit_job.assert_called_once()
        runner_client_mock.upload_code.assert_called_once()
        runner_client_mock.run_job.assert_called_once()
        await session.refresh(job)
        assert job.status == JobStatus.RUNNING
        job_runtime_data = validate_json_extra_ignore(
            JobRuntimeData, get_or_error(job.job_runtime_data)
        )
        assert job_runtime_data.ports == {10022: 32771, 10999: 32772}
        assert job_runtime_data.working_dir == "/dstack/run"
        assert job_runtime_data.username == "dstack"

    async def test_pulling_shim_port_mapping_not_ready(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            job_runtime_data=get_job_runtime_data(network_mode="bridge", ports=None),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING
        shim_client_mock.get_task.return_value.ports = None

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_file_archives",
                new_callable=AsyncMock,
            ) as get_job_file_archives_mock,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_code",
                new_callable=AsyncMock,
            ) as get_job_code_mock,
        ):
            await _process_job(session, worker, job)
            ssh_tunnel_mock.assert_called_once()
            shim_client_mock.get_task.assert_called_once()
            runner_client_mock.healthcheck.assert_not_called()
            runner_client_mock.submit_job.assert_not_called()
            get_job_file_archives_mock.assert_not_awaited()
            get_job_code_mock.assert_not_awaited()

        await session.refresh(job)
        assert job.status == JobStatus.PULLING

    async def test_pulling_shim_waiting_resets_disconnect_and_emits_reachable_event(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            submitted_at=get_current_datetime(),
            disconnected_at=get_current_datetime() - timedelta(minutes=1),
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            job_runtime_data=get_job_runtime_data(network_mode="bridge", ports=None),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING
        shim_client_mock.get_task.return_value.ports = None

        await _process_job(session, worker, job)

        ssh_tunnel_mock.assert_called_once()
        shim_client_mock.get_task.assert_called_once()
        runner_client_mock.healthcheck.assert_not_called()
        await session.refresh(job)
        events = await list_events(session)
        assert job.status == JobStatus.PULLING
        assert job.disconnected_at is None
        assert len(events) == 1
        assert events[0].message == "Job became reachable"

    async def test_pulling_shim_runner_not_ready(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            job_runtime_data=get_job_runtime_data(network_mode="bridge", ports=None),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING
        shim_client_mock.get_task.return_value.ports = [
            PortMapping(container=10022, host=32771),
            PortMapping(container=10999, host=32772),
        ]
        runner_client_mock.healthcheck.return_value = None

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_file_archives",
                new_callable=AsyncMock,
            ) as get_job_file_archives_mock,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_code",
                new_callable=AsyncMock,
            ) as get_job_code_mock,
        ):
            await _process_job(session, worker, job)
            assert ssh_tunnel_mock.call_count == 2
            shim_client_mock.get_task.assert_called_once()
            runner_client_mock.healthcheck.assert_called_once()
            runner_client_mock.submit_job.assert_not_called()
            get_job_file_archives_mock.assert_not_awaited()
            get_job_code_mock.assert_not_awaited()

        await session.refresh(job)
        assert job.status == JobStatus.PULLING

    async def test_pulling_waits_for_requested_server_access_before_starting_job(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                repo_id=repo.name,
                configuration=TaskConfiguration(
                    image="debian",
                    commands=["true"],
                    dstack=True,
                ),
            ),
        )
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            job_runtime_data=get_job_runtime_data(network_mode="bridge", ports=None),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING
        shim_client_mock.get_task.return_value.ports = [
            PortMapping(container=10022, host=32771),
            PortMapping(container=10999, host=32772),
        ]

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running."
                "job_server_connections_pool.ensure",
                new_callable=AsyncMock,
                return_value=False,
            ) as ensure_server_connection_mock,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running."
                "job_server_connections_pool.retry_timed_out",
                return_value=False,
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running."
                "job_server_connections_pool.remove",
                new_callable=AsyncMock,
            ) as remove_server_connection_mock,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_file_archives",
                new_callable=AsyncMock,
            ) as get_job_file_archives_mock,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_code",
                new_callable=AsyncMock,
            ) as get_job_code_mock,
        ):
            await _process_job(session, worker, job)

        ensure_server_connection_mock.assert_awaited_once()
        # Removing the connection here would reset the failure time tracked by the pool
        remove_server_connection_mock.assert_not_awaited()
        runner_client_mock.submit_job.assert_not_called()
        get_job_file_archives_mock.assert_not_awaited()
        get_job_code_mock.assert_not_awaited()
        await session.refresh(job)
        assert job.status == JobStatus.PULLING
        assert job.disconnected_at is None

    async def test_provisioning_server_access_failure_terminates_job_after_retry_timeout(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        monkeypatch: pytest.MonkeyPatch,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                repo_id=repo.name,
                configuration=TaskConfiguration(
                    image="debian",
                    commands=["true"],
                    dstack=True,
                ),
            ),
        )
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=False),
            job_runtime_data=get_job_runtime_data(),
            instance=instance,
            instance_assigned=True,
        )
        last_processed_at = job.last_processed_at
        failing_connection = MagicMock()
        failing_connection.job_id = job.id
        failing_connection.open = AsyncMock(side_effect=SSHError("cannot open tunnel"))
        failing_connection.close = AsyncMock()
        monkeypatch.setattr(
            server_connection, "JobServerConnection", Mock(return_value=failing_connection)
        )

        try:
            with (
                patch("dstack._internal.server.services.ssh_connections.connection.SSHTunnel"),
                patch.object(RunnerClient, "_healthcheck") as healthcheck_mock,
                patch.object(RunnerClient, "submit_job") as submit_job_mock,
            ):
                healthcheck_mock.return_value = HealthcheckResponse(
                    service="dstack-runner", version="0.0.1.dev2"
                )
                await _process_job(session, worker, job)

                submit_job_mock.assert_not_called()
                await session.refresh(job)
                assert job.status == JobStatus.PROVISIONING
                failure_started_at = job_server_connections_pool._failure_started_at.get(job.id)
                assert failure_started_at is not None

                # The connection failure time must survive further processing iterations,
                # otherwise the retry timeout can never elapse
                job.last_processed_at = last_processed_at
                await session.commit()
                await _process_job(session, worker, job)

                submit_job_mock.assert_not_called()
                await session.refresh(job)
                assert job.status == JobStatus.PROVISIONING
                assert (
                    job_server_connections_pool._failure_started_at.get(job.id)
                    == failure_started_at
                )

                job_server_connections_pool._failure_started_at[job.id] = (
                    failure_started_at - JOB_DISCONNECTED_RETRY_TIMEOUT.total_seconds() - 1
                )
                job.last_processed_at = last_processed_at
                await session.commit()
                await _process_job(session, worker, job)

                submit_job_mock.assert_not_called()
                await session.refresh(job)
                assert job.status == JobStatus.TERMINATING
                assert job.termination_reason == JobTerminationReason.TERMINATED_BY_SERVER
                assert job.termination_reason_message == "Could not establish dstack server access"
        finally:
            job_server_connections_pool._connections.pop(job.id, None)
            job_server_connections_pool._failure_started_at.pop(job.id, None)

    async def test_pulling_shim_uses_runtime_port_mapping_for_runner_calls(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            job_runtime_data=get_job_runtime_data(network_mode="bridge", ports=None),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING
        shim_client_mock.get_task.return_value.ports = [
            PortMapping(container=10022, host=32771),
            PortMapping(container=10999, host=32772),
        ]
        expected_ports = {10022: 32771, 10999: 32772}

        def assert_runner_available(_, __, job_runtime_data, ___):
            assert job_runtime_data is not None
            assert job_runtime_data.ports == expected_ports
            return True

        def assert_submit_job_to_runner(_, __, job_runtime_data, ___, **kwargs):
            assert job_runtime_data is not None
            assert job_runtime_data.ports == expected_ports
            return _SubmitJobToRunnerResult(success=True)

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._is_runner_available",
                side_effect=assert_runner_available,
            ) as is_runner_available_mock,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._submit_job_to_runner",
                side_effect=assert_submit_job_to_runner,
            ) as submit_job_to_runner_mock,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_file_archives",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_code",
                new_callable=AsyncMock,
                return_value=b"",
            ),
        ):
            await _process_job(session, worker, job)
            ssh_tunnel_mock.assert_called_once()
            is_runner_available_mock.assert_called_once()
            submit_job_to_runner_mock.assert_called_once()

        await session.refresh(job)
        assert job.status == JobStatus.PULLING
        job_runtime_data = validate_json_extra_ignore(
            JobRuntimeData, get_or_error(job.job_runtime_data)
        )
        assert job_runtime_data.ports == expected_ports

    async def test_pulling_shim_failed(
        self, test_db, session: AsyncSession, worker: JobRunningWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.IDLE
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
        )

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
        ):
            from dstack._internal.core.errors import SSHError

            ssh_tunnel_cls.side_effect = SSHError
            await _process_job(session, worker, job)
            assert ssh_tunnel_cls.call_count == 1

        await session.refresh(job)
        events = await list_events(session)
        assert job.disconnected_at is not None
        assert job.status == JobStatus.PULLING
        assert len(events) == 1
        assert events[0].message == "Job became unreachable"

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            time_machine.travel(job.disconnected_at + timedelta(minutes=5), tick=False),
        ):
            from dstack._internal.core.errors import SSHError

            ssh_tunnel_cls.side_effect = SSHError
            await _process_job(session, worker, job)
            assert ssh_tunnel_cls.call_count == 1

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.termination_reason == JobTerminationReason.INSTANCE_UNREACHABLE
        assert job.remove_at is None

    async def test_pulling_shim_stores_pull_progress(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        progress = ImagePullProgress(
            downloaded_bytes=512, extracted_bytes=0, total_bytes=1024, is_total_bytes_final=True
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.PULLING
        shim_client_mock.get_task.return_value.image_pull_progress = progress

        await _process_job(session, worker, job)

        await session.refresh(job)
        assert job.status == JobStatus.PULLING
        assert job.image_pull_progress == progress.model_dump_json()

    async def test_provisioning_shim_force_stop_if_already_running_api_v1(
        self,
        monkeypatch: pytest.MonkeyPatch,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(run_name="test-run", repo_id=repo.name)
        run_spec.configuration.image = "debian"
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="test-run",
            run_spec=run_spec,
        )
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        monkeypatch.setattr(
            "dstack._internal.server.services.ssh_connections.connection.SSHTunnel",
            Mock(return_value=MagicMock()),
        )
        shim_client_mock = Mock()
        monkeypatch.setattr(
            "dstack._internal.server.services.runner.client.ShimClient.from_address",
            Mock(return_value=shim_client_mock),
        )
        shim_client_mock.healthcheck.return_value = HealthcheckResponse(
            service="dstack-shim", version="0.0.1.dev2"
        )
        shim_client_mock.is_api_v2_supported.return_value = False
        shim_client_mock.submit.return_value = False

        await _process_job(session, worker, job)

        shim_client_mock.healthcheck.assert_called_once()
        shim_client_mock.submit.assert_called_once()
        shim_client_mock.stop.assert_called_once_with(force=True)
        await session.refresh(job)
        assert job.status == JobStatus.PROVISIONING

    async def test_master_job_waits_for_workers(
        self, test_db, session: AsyncSession, worker: JobRunningWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(run_name="test-run", repo_id=repo.name)
        run_spec.configuration.startup_order = StartupOrder.WORKERS_FIRST
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=run_spec,
        )
        instance1 = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        instance2 = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job_provisioning_data = get_job_provisioning_data(dockerized=False)
        master_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=job_provisioning_data,
            instance_assigned=True,
            instance=instance1,
            job_num=0,
            last_processed_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        worker_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=job_provisioning_data,
            instance_assigned=True,
            instance=instance2,
            job_num=1,
            last_processed_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
        )

        await _process_job(session, worker, master_job)
        await session.refresh(master_job)
        assert master_job.status == JobStatus.PROVISIONING

        worker_job.status = JobStatus.RUNNING
        master_job.last_processed_at = datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc)
        await session.commit()

        with (
            patch("dstack._internal.server.services.ssh_connections.connection.SSHTunnel"),
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.healthcheck.return_value = HealthcheckResponse(
                service="dstack-runner", version="0.0.1.dev2"
            )
            await _process_job(session, worker, master_job)

        await session.refresh(master_job)
        assert master_job.status == JobStatus.RUNNING

    @pytest.mark.parametrize(
        ("provider_error", "retry_event"),
        [
            (NoCapacityError("Zone stockout"), RetryEvent.NO_CAPACITY),
            (InstancePreemptedError("Spot VM preempted"), RetryEvent.INTERRUPTION),
        ],
    )
    async def test_startup_failure_reaches_job_as_retry_event(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        mocker,
        provider_error,
        retry_event,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        data = get_job_provisioning_data(
            backend=BackendType.GCP, dockerized=True, spot=True, hostname=None, internal_ip=None
        )
        instance = await create_instance(
            session=session,
            project=project,
            backend=data.backend,
            status=InstanceStatus.PROVISIONING,
            job_provisioning_data=data,
            created_at=get_current_datetime(),
        )
        job = await create_job(
            session=session,
            run=run,
            instance=instance,
            status=JobStatus.PROVISIONING,
            job_provisioning_data=data,
            instance_assigned=True,
        )
        backend = Mock()
        backend.compute().update_provisioning_data.side_effect = provider_error
        mocker.patch(
            "dstack._internal.server.services.backends.cache.lease_project_backend_by_type",
            mock_lease(backend),
        )
        instance_worker = InstanceWorker(queue=Mock(), heartbeater=Mock(), pipeline_hinter=Mock())
        await process_instance(session, instance_worker, instance)
        await session.refresh(instance)
        await process_instance(session, instance_worker, instance)
        await _process_job(session, worker, job)
        await session.refresh(job)
        assert job.termination_reason is not None
        assert job.termination_reason.to_retry_event() == retry_event

    async def test_provisioning_job_waiting_for_replica_ip_picks_up_instance_ip(
        self, test_db, session: AsyncSession, worker: JobRunningWorker
    ):
        """Regression test for https://github.com/dstackai/dstack/issues/4331"""
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                repo_id=repo.name, configuration=_replica_ip_refs_service_configuration()
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
            job_provisioning_data=get_job_provisioning_data(
                dockerized=True, hostname="1.2.3.4", internal_ip="10.0.0.1"
            ),
        )
        # The job references its own IP, which is known only after the job picks up
        # the provisioning data of its newly provisioned instance
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(
                dockerized=True, hostname=None, internal_ip=None
            ),
            instance=instance,
            instance_assigned=True,
            replica_group_name="workers",
        )

        await _process_job(session, worker, job)

        await session.refresh(job)
        assert job.status == JobStatus.PROVISIONING
        job_provisioning_data = validate_json_extra_ignore(
            JobProvisioningData, get_or_error(job.job_provisioning_data)
        )
        assert job_provisioning_data.hostname == "1.2.3.4"
        assert job_provisioning_data.internal_ip == "10.0.0.1"

    async def test_provisioning_job_on_shared_instance_picks_up_its_share_of_instance(
        self, test_db, session: AsyncSession, worker: JobRunningWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
            job_provisioning_data=get_job_provisioning_data(
                dockerized=True, hostname="1.2.3.4", cpu_count=8, memory_gib=32
            ),
            total_blocks=2,
            busy_blocks=1,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(
                dockerized=True, hostname=None, cpu_count=4, memory_gib=16
            ),
            job_runtime_data=get_job_runtime_data(blocks=1, total_blocks=2),
            instance=instance,
            instance_assigned=True,
        )

        await _process_job(session, worker, job)

        await session.refresh(job)
        assert job.status == JobStatus.PROVISIONING
        job_provisioning_data = validate_json_extra_ignore(
            JobProvisioningData, get_or_error(job.job_provisioning_data)
        )
        assert job_provisioning_data.hostname == "1.2.3.4"
        assert job_provisioning_data.instance_type.resources.cpus == 4
        assert job_provisioning_data.instance_type.resources.memory_mib == 16 * 1024

    async def test_waiting_for_replica_ip_blocks_only_runner_submission(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                repo_id=repo.name, configuration=_replica_ip_refs_service_configuration()
            ),
        )
        # Replica 0 is referenced by all replicas and its instance is not running yet
        head_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            job_provisioning_data=get_job_provisioning_data(
                dockerized=True, hostname=None, internal_ip=None
            ),
            replica_num=0,
            replica_group_name="workers",
        )
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(
                dockerized=True, internal_ip="10.0.0.2"
            ),
            instance=instance,
            instance_assigned=True,
            replica_num=1,
            replica_group_name="workers",
        )

        # The shim does not need the referenced IP, so the image is pulled right away
        await _process_job(session, worker, job)

        shim_client_mock.submit_task.assert_called_once()
        await session.refresh(job)
        assert job.status == JobStatus.PULLING

        # The runner submission waits for the referenced IP, while the shim is still polled
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING
        await _process_job(session, worker, job)

        shim_client_mock.get_task.assert_called_once()
        runner_client_mock.submit_job.assert_not_called()
        await session.refresh(job)
        assert job.status == JobStatus.PULLING

        head_job.job_provisioning_data = get_job_provisioning_data(
            dockerized=True, internal_ip="10.0.0.1"
        ).model_dump_json()
        await session.commit()
        runner_client_mock.run_job.return_value = JobInfoResponse(
            working_dir="/dstack/run", username="dstack"
        )
        await _process_job(session, worker, job)

        runner_client_mock.submit_job.assert_called_once()
        submitted_job = runner_client_mock.submit_job.call_args.kwargs["job"]
        assert submitted_job.job_spec.commands == ["/bin/sh", "-i", "-c", "echo head=10.0.0.1"]
        await session.refresh(job)
        assert job.status == JobStatus.RUNNING

    async def test_apply_skips_when_lock_token_changes_after_processing(
        self, test_db, session: AsyncSession, worker: JobRunningWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            submitted_at=get_current_datetime(),
            job_provisioning_data=get_job_provisioning_data(dockerized=False),
            job_runtime_data=get_job_runtime_data(),
            instance=instance,
            instance_assigned=True,
        )
        _lock_job(job)
        await session.commit()
        original_lock_token = job.lock_token
        replacement_lock_token = uuid.uuid4()

        async def invalidate_lock(*args, **kwargs):
            job.lock_token = replacement_lock_token
            await session.commit()
            return b""

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._is_runner_available",
                return_value=True,
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_file_archives",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_code",
                new_callable=AsyncMock,
                side_effect=invalidate_lock,
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._submit_job_to_runner",
                return_value=_SubmitJobToRunnerResult(success=True),
            ),
        ):
            await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        assert job.status == JobStatus.PROVISIONING
        assert job.lock_token == replacement_lock_token
        assert job.lock_token != original_lock_token

    async def test_updates_running_job(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        tmp_path: Path,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(dockerized=False),
            instance=instance,
            instance_assigned=True,
        )
        last_processed_at = job.last_processed_at

        with (
            patch.object(server_settings, "SERVER_DIR_PATH", tmp_path),
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.pull.return_value = PullResponse(
                job_states=[JobStateEvent(timestamp=1, state=JobStatus.RUNNING)],
                job_logs=[],
                runner_logs=[],
                last_updated=1,
            )
            await _process_job(session, worker, job)
            ssh_tunnel_cls.assert_called_once()
            runner_client_mock.pull.assert_called_once_with(job.id, 0)

        await session.refresh(job)
        assert job.status == JobStatus.RUNNING
        assert job.runner_timestamp == 1

        job.last_processed_at = last_processed_at
        await session.commit()

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.pull.return_value = PullResponse(
                job_states=[JobStateEvent(timestamp=1, state=JobStatus.DONE, exit_status=0)],
                job_logs=[],
                runner_logs=[],
                last_updated=2,
            )
            await _process_job(session, worker, job)
            ssh_tunnel_cls.assert_called_once()

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.termination_reason == JobTerminationReason.DONE_BY_RUNNER
        assert job.exit_status == 0
        assert job.runner_timestamp == 2

    async def test_terminates_job_if_runner_no_longer_runs_it(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
    ):
        """
        A runner restarted along with the container is reachable but will never be given the
        job, so the job is terminated right away rather than after the disconnect timeout.
        """
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(dockerized=False),
            instance=instance,
            instance_assigned=True,
        )
        job.runner_timestamp = 1
        await session.commit()

        with (
            patch("dstack._internal.server.services.ssh_connections.connection.SSHTunnel"),
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.pull.side_effect = get_runner_job_submission_mismatch_error()
            await _process_job(session, worker, job)

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.termination_reason == JobTerminationReason.INSTANCE_UNREACHABLE
        assert job.disconnected_at is None
        assert job.runner_timestamp == 1

    async def test_running_job_disconnect_retries_then_terminates(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(dockerized=False),
            instance=instance,
            instance_assigned=True,
        )

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
        ):
            ssh_tunnel_cls.side_effect = SSHError
            await _process_job(session, worker, job)
            assert ssh_tunnel_cls.call_count == 1

        await session.refresh(job)
        events = await list_events(session)
        assert job.status == JobStatus.RUNNING
        assert job.disconnected_at is not None
        assert len(events) == 1
        assert events[0].message == "Job became unreachable"

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            time_machine.travel(job.disconnected_at + timedelta(minutes=5), tick=False),
        ):
            ssh_tunnel_cls.side_effect = SSHError
            await _process_job(session, worker, job)
            assert ssh_tunnel_cls.call_count == 1

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.termination_reason == JobTerminationReason.INSTANCE_UNREACHABLE

    @pytest.mark.parametrize(
        (
            "inactivity_duration",
            "no_connections_secs",
            "expected_status",
            "expected_termination_reason",
            "expected_inactivity_secs",
        ),
        [
            pytest.param(
                "1h",
                60 * 60 - 1,
                JobStatus.RUNNING,
                None,
                60 * 60 - 1,
                id="duration-not-exceeded",
            ),
            pytest.param(
                "1h",
                60 * 60,
                JobStatus.TERMINATING,
                JobTerminationReason.INACTIVITY_DURATION_EXCEEDED,
                60 * 60,
                id="duration-exceeded-exactly",
            ),
            pytest.param(
                "1h",
                60 * 60 + 1,
                JobStatus.TERMINATING,
                JobTerminationReason.INACTIVITY_DURATION_EXCEEDED,
                60 * 60 + 1,
                id="duration-exceeded",
            ),
            pytest.param("off", 60 * 60, JobStatus.RUNNING, None, None, id="duration-off"),
            pytest.param(False, 60 * 60, JobStatus.RUNNING, None, None, id="duration-false"),
            pytest.param(None, 60 * 60, JobStatus.RUNNING, None, None, id="duration-none"),
            pytest.param(
                "1h",
                None,
                JobStatus.TERMINATING,
                JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY,
                None,
                id="legacy-runner",
            ),
            pytest.param(
                None,
                None,
                JobStatus.RUNNING,
                None,
                None,
                id="legacy-runner-without-duration",
            ),
        ],
    )
    async def test_inactivity_duration(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        inactivity_duration,
        no_connections_secs: Optional[int],
        expected_status: JobStatus,
        expected_termination_reason: Optional[JobTerminationReason],
        expected_inactivity_secs: Optional[int],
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
            run_name="test-run",
            run_spec=get_run_spec(
                run_name="test-run",
                repo_id=repo.name,
                configuration=DevEnvironmentConfiguration(
                    name="test-run",
                    ide="vscode",
                    inactivity_duration=inactivity_duration,
                ),
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(),
            instance=instance,
            instance_assigned=True,
        )
        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.pull.return_value = PullResponse(
                job_states=[],
                job_logs=[],
                runner_logs=[],
                last_updated=0,
                no_connections_secs=no_connections_secs,
            )
            await _process_job(session, worker, job)
            ssh_tunnel_cls.assert_called_once()
            runner_client_mock.pull.assert_called_once()

        await session.refresh(job)
        assert job.status == expected_status
        assert job.termination_reason == expected_termination_reason
        assert job.inactivity_secs == expected_inactivity_secs

    @pytest.mark.parametrize(
        (
            "max_duration",
            "running_for",
            "stamp_running_at",
            "expected_status",
            "expected_termination_reason",
            "expect_pull",
        ),
        [
            pytest.param(
                600,
                timedelta(seconds=600),
                True,
                JobStatus.RUNNING,
                None,
                True,
                id="deadline-reached-but-runner-still-within-grace",
            ),
            pytest.param(
                600,
                timedelta(seconds=600) + MAX_DURATION_ENFORCEMENT_GRACE - timedelta(seconds=1),
                True,
                JobStatus.RUNNING,
                None,
                True,
                id="grace-not-elapsed",
            ),
            pytest.param(
                600,
                timedelta(seconds=600) + MAX_DURATION_ENFORCEMENT_GRACE,
                True,
                JobStatus.TERMINATING,
                JobTerminationReason.MAX_DURATION_EXCEEDED,
                False,
                id="grace-elapsed",
            ),
            pytest.param(
                600,
                timedelta(days=1),
                False,
                JobStatus.RUNNING,
                None,
                True,
                id="job-started-before-upgrade",
            ),
            pytest.param(
                "off",
                timedelta(days=1),
                True,
                JobStatus.RUNNING,
                None,
                True,
                id="max-duration-off",
            ),
        ],
    )
    async def test_max_duration_enforced_by_server(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        max_duration,
        running_for: timedelta,
        stamp_running_at: bool,
        expected_status: JobStatus,
        expected_termination_reason: Optional[JobTerminationReason],
        expect_pull: bool,
    ) -> None:
        now = datetime(2023, 1, 2, 5, 0, tzinfo=timezone.utc)
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_name="test-run",
            run_spec=get_run_spec(
                run_name="test-run",
                repo_id=repo.name,
                profile=Profile(name="default", max_duration=max_duration),
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            running_at=(now - running_for) if stamp_running_at else None,
            job_provisioning_data=get_job_provisioning_data(),
            instance=instance,
            instance_assigned=True,
        )
        with (
            patch("dstack._internal.server.services.ssh_connections.connection.SSHTunnel"),
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
            time_machine.travel(now, tick=False),
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.pull.return_value = PullResponse(
                job_states=[],
                job_logs=[],
                runner_logs=[],
                last_updated=0,
                no_connections_secs=0,
            )
            await _process_job(session, worker, job)
            assert runner_client_mock.pull.called == expect_pull

        await session.refresh(job)
        assert job.status == expected_status
        assert job.termination_reason == expected_termination_reason

    @pytest.mark.parametrize(
        ["samples", "expected_status"],
        [
            pytest.param(
                [
                    (datetime(2023, 1, 1, 12, 25, 20, tzinfo=timezone.utc), 30),
                    (datetime(2023, 1, 1, 12, 25, 30, tzinfo=timezone.utc), 30),
                    (datetime(2023, 1, 1, 12, 29, 50, tzinfo=timezone.utc), 40),
                ],
                JobStatus.RUNNING,
                id="not-enough-points",
            ),
            pytest.param(
                [
                    (datetime(2023, 1, 1, 12, 20, 10, tzinfo=timezone.utc), 30),
                    (datetime(2023, 1, 1, 12, 20, 20, tzinfo=timezone.utc), 30),
                    (datetime(2023, 1, 1, 12, 29, 50, tzinfo=timezone.utc), 80),
                ],
                JobStatus.RUNNING,
                id="any-above-min",
            ),
            pytest.param(
                [
                    (datetime(2023, 1, 1, 12, 10, 10, tzinfo=timezone.utc), 80),
                    (datetime(2023, 1, 1, 12, 10, 20, tzinfo=timezone.utc), 80),
                    (datetime(2023, 1, 1, 12, 20, 10, tzinfo=timezone.utc), 30),
                    (datetime(2023, 1, 1, 12, 20, 20, tzinfo=timezone.utc), 30),
                    (datetime(2023, 1, 1, 12, 29, 50, tzinfo=timezone.utc), 40),
                ],
                JobStatus.TERMINATING,
                id="all-below-min",
            ),
        ],
    )
    @time_machine.travel(datetime(2023, 1, 1, 12, 30, tzinfo=timezone.utc), tick=False)
    async def test_gpu_utilization(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        samples: list[tuple[datetime, int]],
        expected_status: JobStatus,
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
            run_name="test-run",
            run_spec=get_run_spec(
                run_name="test-run",
                repo_id=repo.name,
                configuration=DevEnvironmentConfiguration(
                    name="test-run",
                    ide="vscode",
                    utilization_policy=UtilizationPolicy(
                        min_gpu_utilization=80,
                        time_window=Duration(600),
                    ),
                ),
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(),
            instance=instance,
            instance_assigned=True,
            last_processed_at=datetime(2023, 1, 1, 11, 30, tzinfo=timezone.utc),
        )
        for timestamp, gpu_util in samples:
            await create_job_metrics_point(
                session=session,
                job_model=job,
                timestamp=timestamp,
                gpus_memory_usage_bytes=[1024, 1024],
                gpus_util_percent=[gpu_util, 100],
            )

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.pull.return_value = PullResponse(
                job_states=[],
                job_logs=[],
                runner_logs=[],
                last_updated=0,
                no_connections_secs=0,
            )
            await _process_job(session, worker, job)
            ssh_tunnel_cls.assert_called_once()
            runner_client_mock.pull.assert_called_once()

        await session.refresh(job)
        assert job.status == expected_status
        if expected_status == JobStatus.TERMINATING:
            assert (
                job.termination_reason == JobTerminationReason.TERMINATED_DUE_TO_UTILIZATION_POLICY
            )
            assert job.termination_reason_message == (
                "The job GPU utilization below 80% for 600 seconds"
            )
        else:
            assert job.termination_reason is None
            assert job.termination_reason_message is None

    async def test_terminates_job_on_gateway_registration_failure(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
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
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(),
            instance=instance,
            instance_assigned=True,
            registered=True,
            ready=True,
        )
        session.add(
            ServiceReplicaRegistrationModel(
                job_id=job.id,
                gateway_replica_id=gateway_replica.id,
                is_registered=False,
                register_attempt=2,
                register_status_message="Connection refused",
            )
        )
        await session.commit()

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.pull.return_value = PullResponse(
                job_states=[],
                job_logs=[],
                runner_logs=[],
                last_updated=0,
                no_connections_secs=0,
            )
            await _process_job(session, worker, job)
            ssh_tunnel_cls.assert_called_once()
            runner_client_mock.pull.assert_called_once()

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.termination_reason == JobTerminationReason.GATEWAY_ERROR

    async def test_does_not_terminate_job_when_registered_with_at_least_one_gateway_replica(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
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
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(),
            instance=instance,
            instance_assigned=True,
            registered=True,
            ready=True,
        )
        session.add(
            ServiceReplicaRegistrationModel(
                job_id=job.id,
                gateway_replica_id=gateway_replica_1.id,
                is_registered=False,
                register_attempt=2,
                register_status_message="Connection refused",
            )
        )
        session.add(
            ServiceReplicaRegistrationModel(
                job_id=job.id,
                gateway_replica_id=gateway_replica_2.id,
                is_registered=True,
                register_attempt=0,
            )
        )
        await session.commit()

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.pull.return_value = PullResponse(
                job_states=[],
                job_logs=[],
                runner_logs=[],
                last_updated=0,
                no_connections_secs=0,
            )
            await _process_job(session, worker, job)
            ssh_tunnel_cls.assert_called_once()
            runner_client_mock.pull.assert_called_once()

        await session.refresh(job)
        assert job.status == JobStatus.RUNNING
        assert job.termination_reason is None

    async def test_does_not_terminate_job_when_gateway_replica_has_not_attempted_registration(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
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
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(),
            instance=instance,
            instance_assigned=True,
            registered=True,
            ready=True,
        )
        session.add(
            ServiceReplicaRegistrationModel(
                job_id=job.id,
                gateway_replica_id=gateway_replica_1.id,
                is_registered=False,
                register_attempt=2,
                register_status_message="Connection refused",
            )
        )
        await session.commit()

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.pull.return_value = PullResponse(
                job_states=[],
                job_logs=[],
                runner_logs=[],
                last_updated=0,
                no_connections_secs=0,
            )
            await _process_job(session, worker, job)
            ssh_tunnel_cls.assert_called_once()
            runner_client_mock.pull.assert_called_once()

        await session.refresh(job)
        assert job.status == JobStatus.RUNNING
        assert job.termination_reason is None

    async def test_terminates_job_ignoring_registration_on_non_running_replica(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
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
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(),
            instance=instance,
            instance_assigned=True,
            registered=True,
            ready=True,
        )
        session.add(
            ServiceReplicaRegistrationModel(
                job_id=job.id,
                gateway_replica_id=gateway_replica_running.id,
                is_registered=False,
                register_attempt=2,
                register_status_message="Connection refused",
            )
        )
        session.add(
            ServiceReplicaRegistrationModel(
                job_id=job.id,
                gateway_replica_id=gateway_replica_terminating.id,
                is_registered=True,
                register_attempt=0,
            )
        )
        await session.commit()

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as ssh_tunnel_cls,
            patch(
                "dstack._internal.server.services.runner.client.RunnerClient.from_address"
            ) as runner_client_cls,
        ):
            runner_client_mock = runner_client_cls.return_value
            runner_client_mock.pull.return_value = PullResponse(
                job_states=[],
                job_logs=[],
                runner_logs=[],
                last_updated=0,
                no_connections_secs=0,
            )
            await _process_job(session, worker, job)
            ssh_tunnel_cls.assert_called_once()
            runner_client_mock.pull.assert_called_once()

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.termination_reason == JobTerminationReason.GATEWAY_ERROR

    @pytest.mark.parametrize("probe_count", [1, 2])
    async def test_creates_probe_models_and_not_registers_service_replica(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
        probe_count: int,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                run_name="test",
                repo_id=repo.name,
                configuration=ServiceConfiguration(
                    port=80,
                    image="ubuntu",
                    probes=[ProbeConfig(type="http", url=f"/{i}") for i in range(probe_count)],
                ),
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING

        assert len(job.probes) == 0
        await _process_job(session, worker, job)

        await session.refresh(job)
        job = (
            await session.execute(
                select(JobModel)
                .where(JobModel.id == job.id)
                .options(selectinload(JobModel.probes))
            )
        ).scalar_one()
        assert job.status == JobStatus.RUNNING
        assert [probe.probe_num for probe in job.probes] == list(range(probe_count))
        assert not job.registered

    async def test_registers_service_replica_immediately_if_no_probes(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                run_name="test",
                repo_id=repo.name,
                configuration=ServiceConfiguration(port=80, image="ubuntu"),
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING

        await _process_job(session, worker, job)

        await session.refresh(job)
        assert job.status == JobStatus.RUNNING
        assert job.registered
        events = await list_events(session)
        assert {event.message for event in events} == {
            "Job status changed PULLING -> RUNNING",
            "Service replica ready to receive requests",
        }

    @pytest.mark.parametrize(
        ("probes", "expect_to_register"),
        [
            ([_ProbeSetup(success_streak=0, ready_after=1)], False),
            ([_ProbeSetup(success_streak=1, ready_after=1)], True),
            (
                [
                    _ProbeSetup(success_streak=1, ready_after=1),
                    _ProbeSetup(success_streak=1, ready_after=2),
                ],
                False,
            ),
            (
                [
                    _ProbeSetup(success_streak=1, ready_after=1),
                    _ProbeSetup(success_streak=3, ready_after=2),
                ],
                True,
            ),
        ],
    )
    async def test_registers_service_replica_only_after_probes_pass(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
        probes: list[_ProbeSetup],
        expect_to_register: bool,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                run_name="test",
                repo_id=repo.name,
                configuration=ServiceConfiguration(
                    port=80,
                    image="ubuntu",
                    probes=[
                        ProbeConfig(type="http", url=f"/{i}", ready_after=probe.ready_after)
                        for i, probe in enumerate(probes)
                    ],
                ),
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
            registered=False,
        )
        for i, probe in enumerate(probes):
            await create_probe(
                session=session,
                job=job,
                probe_num=i,
                success_streak=probe.success_streak,
            )
        runner_client_mock.pull.return_value = PullResponse(
            job_states=[],
            job_logs=[],
            runner_logs=[],
            last_updated=0,
        )

        await _process_job(session, worker, job)

        await session.refresh(job)
        events = await list_events(session)
        if expect_to_register:
            assert job.registered
            assert len(events) == 1
            assert {event.message for event in events} == {
                "Service replica ready to receive requests",
            }
        else:
            assert not job.registered
            assert not events

    @pytest.mark.parametrize("legacy_replica", [False, True])
    async def test_registers_service_replica_in_gateway(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
        legacy_replica: bool,
    ):
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        backend = await create_backend(session=session, project_id=project.id)
        gateway = await create_gateway(
            session=session,
            project_id=project.id,
            backend_id=backend.id,
            status=GatewayStatus.RUNNING,
            name="test-gateway",
            wildcard_domain="example.com",
        )
        if legacy_replica:
            gateway_replica = await create_gateway_replica(
                session=session,
                backend=backend,
            )
            gateway.gateway_replica_id = gateway_replica.id
            await session.commit()
        else:
            gateway_replica = await create_gateway_replica(
                session=session,
                backend=backend,
                gateway_id=gateway.id,
            )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                run_name="test",
                repo_id=repo.name,
                configuration=ServiceConfiguration(
                    port=80, image="ubuntu", gateway="test-gateway"
                ),
            ),
            gateway=gateway,
        )
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
            fleet=fleet,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING

        await _process_job(session, worker, job)

        await session.refresh(job)
        assert job.status == JobStatus.RUNNING
        assert job.registered
        await session.refresh(gateway_replica)
        assert gateway_replica.skip_min_processing_interval
        events = await list_events(session)
        assert {event.message for event in events} == {
            "Job status changed PULLING -> RUNNING",
            "Service replica ready to receive requests",
        }

    async def test_registers_service_replica_in_gateway_when_running_on_imported_instance(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
    ):
        user = await create_user(session=session)
        exporter_project = await create_project(
            session=session, name="exporter", owner=user, ssh_private_key="exporter-private-key"
        )
        importer_project = await create_project(session=session, name="importer", owner=user)
        fleet = await create_fleet(session=session, project=exporter_project)
        instance = await create_instance(
            session=session,
            project=exporter_project,
            status=InstanceStatus.BUSY,
            fleet=fleet,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        repo = await create_repo(session=session, project_id=importer_project.id)
        backend = await create_backend(session=session, project_id=importer_project.id)
        gateway = await create_gateway(
            session=session,
            project_id=importer_project.id,
            backend_id=backend.id,
            status=GatewayStatus.RUNNING,
            name="test-gateway",
            wildcard_domain="example.com",
        )
        await create_gateway_replica(
            session=session,
            backend=backend,
            gateway_id=gateway.id,
        )
        run = await create_run(
            session=session,
            project=importer_project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                run_name="test",
                repo_id=repo.name,
                configuration=ServiceConfiguration(
                    port=80, image="ubuntu", gateway="test-gateway"
                ),
            ),
            gateway=gateway,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING

        await _process_job(session, worker, job)

        await session.refresh(job)
        assert job.status == JobStatus.RUNNING
        assert job.registered
        events = await list_events(session)
        assert {event.message for event in events} == {
            "Job status changed PULLING -> RUNNING",
            "Service replica ready to receive requests",
        }

    @pytest.mark.parametrize("job_status", [JobStatus.RUNNING, JobStatus.PULLING])
    async def test_terminates_job_when_instance_access_revoked(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        job_status: JobStatus,
    ):
        user = await create_user(session=session)
        exporter_project = await create_project(session=session, name="exporter", owner=user)
        importer_project = await create_project(session=session, name="importer", owner=user)
        fleet = await create_fleet(session=session, project=exporter_project)
        instance = await create_instance(
            session=session,
            project=exporter_project,
            status=InstanceStatus.BUSY,
            fleet=fleet,
        )
        repo = await create_repo(session=session, project_id=importer_project.id)
        run = await create_run(
            session=session,
            project=importer_project,
            repo=repo,
            user=user,
        )
        job = await create_job(
            session=session,
            run=run,
            status=job_status,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        # No export created -> the import link no longer exists -> access revoked

        await _process_job(session, worker, job)

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.termination_reason == JobTerminationReason.INSTANCE_ACCESS_REVOKED
        events = await list_events(session)
        assert len(events) == 1
        assert events[0].message == (
            f"Job status changed {job_status.upper()} -> TERMINATING."
            " Termination reason: INSTANCE_ACCESS_REVOKED"
            " (The instance is no longer imported into the job's project)"
        )

    @pytest.mark.parametrize("job_status", [JobStatus.RUNNING, JobStatus.PULLING])
    async def test_terminates_job_on_marketplace_fleet_when_service_loses_gateway(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
        job_status: JobStatus,
    ):
        user = await create_user(session=session)
        exporter_project = await create_project(session=session, name="exporter", owner=user)
        importer_project = await create_project(session=session, name="importer", owner=user)
        fleet = await create_fleet(session=session, project=exporter_project)
        instance = await create_instance(
            session=session,
            project=exporter_project,
            status=InstanceStatus.BUSY,
            fleet=fleet,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
            marketplace=True,
        )
        backend = await create_backend(session=session, project_id=importer_project.id)
        gateway = await create_gateway(
            session=session,
            project_id=importer_project.id,
            backend_id=backend.id,
            status=GatewayStatus.RUNNING,
        )
        repo = await create_repo(session=session, project_id=importer_project.id)
        run = await create_run(
            session=session,
            project=importer_project,
            repo=repo,
            user=user,
            gateway=gateway,
            run_spec=get_run_spec(
                run_name="test-run",
                repo_id=repo.name,
                configuration=ServiceConfiguration(port=80, image="ubuntu", model="my-model"),
            ),
        )
        job = await create_job(
            session=session,
            run=run,
            status=job_status,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        runner_client_mock.pull.return_value = PullResponse(
            job_states=[], job_logs=[], runner_logs=[], last_updated=0
        )

        await _process_job(session, worker, job)
        await session.refresh(job)
        assert job.status == job_status

        run.gateway = None
        await _process_job(session, worker, job)
        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.termination_reason == JobTerminationReason.INSTANCE_ACCESS_REVOKED
        assert job.termination_reason_message == (
            "The fleet can only be used by services that have a model"
            " in the `openai` format and a gateway"
        )

    @pytest.mark.parametrize(
        "job_status", [JobStatus.PROVISIONING, JobStatus.PULLING, JobStatus.RUNNING]
    )
    @pytest.mark.parametrize(
        ("drain", "message"),
        [
            pytest.param(True, "The instance was drained", id="drain"),
            pytest.param(
                False, "Interrupted by a run of the project that exports the fleet", id="interrupt"
            ),
        ],
    )
    async def test_interrupts_job_when_instance_drained_or_assigned_to_exporters_job(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        job_status: JobStatus,
        drain: bool,
        message: str,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY, drain=drain
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=job_status,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        job.interrupt = not drain

        await _process_job(session, worker, job)

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.termination_reason == JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY
        assert job.termination_reason_message == message

    @pytest.mark.parametrize("job_status", [JobStatus.RUNNING, JobStatus.PULLING])
    async def test_does_not_terminate_job_when_instance_access_is_valid(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
        job_status: JobStatus,
    ):
        user = await create_user(session=session)
        exporter_project = await create_project(session=session, name="exporter", owner=user)
        importer_project = await create_project(session=session, name="importer", owner=user)
        fleet = await create_fleet(session=session, project=exporter_project)
        instance = await create_instance(
            session=session,
            project=exporter_project,
            status=InstanceStatus.BUSY,
            fleet=fleet,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        repo = await create_repo(session=session, project_id=importer_project.id)
        run = await create_run(
            session=session,
            project=importer_project,
            repo=repo,
            user=user,
        )
        job = await create_job(
            session=session,
            run=run,
            status=job_status,
            # dockerized=True so that the shim port is forwarded for the PULLING case
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        runner_client_mock.pull.return_value = PullResponse(
            job_states=[], job_logs=[], runner_logs=[], last_updated=0
        )

        await _process_job(session, worker, job)

        await session.refresh(job)
        assert job.status == job_status
        assert job.termination_reason is None

    async def test_apply_skips_probe_insert_when_lock_token_changes_after_processing(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                run_name="test",
                repo_id=repo.name,
                configuration=ServiceConfiguration(
                    port=80,
                    image="ubuntu",
                    probes=[ProbeConfig(type="http", url="/health")],
                ),
            ),
        )
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PULLING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        _lock_job(job)
        await session.commit()
        replacement_lock_token = uuid.uuid4()
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING

        async def invalidate_lock(*args, **kwargs):
            job.lock_token = replacement_lock_token
            await session.commit()
            return b""

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_file_archives",
                new_callable=AsyncMock,
                return_value=[],
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_job_code",
                new_callable=AsyncMock,
                side_effect=invalidate_lock,
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._submit_job_to_runner",
                return_value=_SubmitJobToRunnerResult(
                    success=True,
                    set_running_status=True,
                ),
            ),
        ):
            await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        assert job.status == JobStatus.PULLING
        assert job.lock_token == replacement_lock_token
        probes = (
            (await session.execute(select(ProbeModel).where(ProbeModel.job_id == job.id)))
            .scalars()
            .all()
        )
        assert probes == []

    async def test_provisioning_shim_uses_server_default_registry(
        self,
        monkeypatch: pytest.MonkeyPatch,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
    ):
        monkeypatch.setattr(server_settings, "SERVER_DEFAULT_DOCKER_REGISTRY", "registry.example")
        monkeypatch.setattr(
            server_settings, "SERVER_DEFAULT_DOCKER_REGISTRY_USERNAME", "server-user"
        )
        monkeypatch.setattr(
            server_settings, "SERVER_DEFAULT_DOCKER_REGISTRY_PASSWORD", "server-pass"
        )
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=TaskConfiguration(image="ubuntu"),
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=run_spec,
        )
        instance = await create_instance(
            session=session, project=project, status=InstanceStatus.BUSY
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.PROVISIONING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )

        await _process_job(session, worker, job)

        shim_client_mock.submit_task.assert_called_once()
        call_kwargs = shim_client_mock.submit_task.call_args[1]
        assert call_kwargs["image_name"] == "registry.example/ubuntu"
        assert call_kwargs["registry_username"] == "server-user"
        assert call_kwargs["registry_password"] == "server-pass"

    async def test_registers_router_replica_but_not_worker_replica_in_gateway(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
    ):
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        backend = await create_backend(session=session, project_id=project.id)
        gateway = await create_gateway(
            session=session,
            project_id=project.id,
            backend_id=backend.id,
            status=GatewayStatus.RUNNING,
            name="test-gateway",
            wildcard_domain="example.com",
        )
        await create_gateway_replica(
            session=session,
            backend=backend,
            gateway_id=gateway.id,
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                run_name="test",
                repo_id=repo.name,
                configuration=_router_service_configuration("smg", gateway="test-gateway"),
            ),
            gateway=gateway,
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        router_job = await create_job(
            session=session,
            run=run,
            replica_num=0,
            replica_group_name="router",
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        worker_job = await create_job(
            session=session,
            run=run,
            replica_num=1,
            replica_group_name="worker",
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        runner_client_mock.pull.return_value = PullResponse(
            job_states=[], job_logs=[], runner_logs=[], last_updated=0
        )

        await _process_job(session, worker, router_job)

        await session.refresh(router_job)
        assert router_job.registered
        assert router_job.ready
        events = await list_events(session)
        assert {event.message for event in events} == {
            "Service replica ready to receive requests",
        }

        await clear_events(session)

        await _process_job(session, worker, worker_job)

        await session.refresh(worker_job)
        assert not worker_job.registered
        assert worker_job.ready
        events = await list_events(session)
        assert {event.message for event in events} == {
            "Service replica ready to receive requests",
        }

    async def test_resets_stale_registered_flag_for_non_router_replica(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
    ):
        """Migration edge case: a pre-0.21.1 server may have incorrectly marked
        a non-router replica as registered. Should be corrected.
        """
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                run_name="test",
                repo_id=repo.name,
                configuration=_router_service_configuration(
                    "smg",
                    probes=[ProbeConfig(type="http", url="/health", ready_after=1)],
                ),
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        worker_job = await create_job(
            session=session,
            run=run,
            replica_num=1,
            replica_group_name="worker",
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
            registered=True,
            ready=True,
        )
        await create_probe(session=session, job=worker_job, probe_num=0, success_streak=0)
        runner_client_mock.pull.return_value = PullResponse(
            job_states=[], job_logs=[], runner_logs=[], last_updated=0
        )

        await _process_job(session, worker, worker_job)

        await session.refresh(worker_job)
        assert worker_job.status == JobStatus.RUNNING
        assert not worker_job.registered
        events = await list_events(session)
        assert events == []

    @pytest.mark.parametrize(
        ("router_type", "worker_marked", "replica_group_name", "expected_gate_types"),
        [
            pytest.param("smg", True, "worker", [ROUTABLE_READINESS_GATE_TYPE], id="smg-worker"),
            pytest.param("smg", True, "router", [], id="smg-router"),
            pytest.param("smg", True, "aux", [], id="smg-non-worker"),
            pytest.param(
                "dynamo", True, "worker", [ROUTABLE_READINESS_GATE_TYPE], id="dynamo-worker"
            ),
            # Dynamo workers must set `worker`
            pytest.param("dynamo", False, "worker", [], id="dynamo-unmarked-worker"),
        ],
    )
    async def test_creates_readiness_gates_once_running(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        shim_client_mock: Mock,
        runner_client_mock: Mock,
        router_type: str,
        worker_marked: bool,
        replica_group_name: str,
        expected_gate_types: list[str],
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                run_name="test",
                repo_id=repo.name,
                configuration=_router_service_configuration(
                    router_type,
                    worker_group_fields={"worker": True} if worker_marked else None,
                    extra_groups=[{"name": "aux", "commands": ["echo aux"], "count": 1}],
                ),
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        job = await create_job(
            session=session,
            run=run,
            replica_group_name=replica_group_name,
            status=JobStatus.PULLING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        shim_client_mock.get_task.return_value.status = TaskStatus.RUNNING

        await _process_job(session, worker, job)

        job = (
            await session.execute(
                select(JobModel)
                .where(JobModel.id == job.id)
                .options(selectinload(JobModel.readiness_gates))
                .execution_options(populate_existing=True)
            )
        ).scalar_one()
        assert job.status == JobStatus.RUNNING
        assert [(g.type, g.opened) for g in job.readiness_gates] == [
            (gate_type, False) for gate_type in expected_gate_types
        ]
        # Without probes, only gates delay readiness
        assert job.ready is not expected_gate_types

    @pytest.mark.parametrize(
        ("gate_opened", "probe_passed", "expect_ready"),
        [
            pytest.param(False, True, False, id="gate-closed"),
            pytest.param(True, False, False, id="probe-failing"),
            pytest.param(True, True, True, id="gate-opened-probe-passed"),
        ],
    )
    async def test_sets_worker_replica_ready_once_probes_pass_and_gates_open(
        self,
        test_db,
        session: AsyncSession,
        worker: JobRunningWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
        gate_opened: bool,
        probe_passed: bool,
        expect_ready: bool,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                run_name="test",
                repo_id=repo.name,
                configuration=_router_service_configuration(
                    "smg", probes=[ProbeConfig(type="http", url="/health", ready_after=1)]
                ),
            ),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        worker_job = await create_job(
            session=session,
            run=run,
            replica_num=1,
            replica_group_name="worker",
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            instance_assigned=True,
        )
        await create_probe(
            session=session, job=worker_job, probe_num=0, success_streak=int(probe_passed)
        )
        await create_readiness_gate(session=session, job=worker_job, opened=gate_opened)
        runner_client_mock.pull.return_value = PullResponse(
            job_states=[], job_logs=[], runner_logs=[], last_updated=0
        )

        await _process_job(session, worker, worker_job)

        await session.refresh(worker_job)
        assert worker_job.status == JobStatus.RUNNING
        assert worker_job.ready is expect_ready
        assert not worker_job.registered
        events = await list_events(session)
        assert [e.message for e in events] == (
            ["Service replica ready to receive requests"] if expect_ready else []
        )


def _router_service_configuration(
    router_type: str,
    *,
    gateway: Optional[str] = None,
    probes: Optional[list[ProbeConfig]] = None,
    router_commands: Optional[list[str]] = None,
    worker_group_fields: Optional[dict] = None,
    extra_groups: Sequence[dict] = (),
) -> ServiceConfiguration:
    return ServiceConfiguration.model_validate(
        {
            "type": "service",
            "port": 8000,
            "image": "ubuntu",
            "gateway": gateway,
            "probes": probes,
            "replicas": [
                {
                    "name": "worker",
                    "commands": ["echo worker"],
                    "count": 1,
                    **(worker_group_fields or {}),
                },
                {
                    "name": "router",
                    "router": {"type": router_type},
                    "commands": router_commands or ["echo router"],
                    "count": 1,
                },
                *extra_groups,
            ],
        }
    )


def _replica_ip_refs_service_configuration() -> ServiceConfiguration:
    return ServiceConfiguration.model_validate(
        {
            "type": "service",
            "port": 8000,
            "image": "debian",
            "groups": [
                {
                    "name": "workers",
                    "replicas": 2,
                    "commands": ["echo head=${{ groups[0].replicas[0].IP_ADDRESS }}"],
                }
            ],
        }
    )


@pytest.mark.asyncio
class TestPrepareRunnerSubmissionClusterWait:
    def _make_context(self) -> _ProcessContext:
        job_model = MagicMock()
        job_model.submitted_at = datetime(2023, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
        sibling = MagicMock()
        sibling.job_spec.replica_num = 0
        sibling.job_submissions = [
            MagicMock(status=JobStatus.SUBMITTED, job_provisioning_data=None)
        ]
        job = MagicMock()
        job.job_spec.replica_num = 0
        job.job_spec.commands = ["echo ok"]
        run = MagicMock()
        run.jobs = [sibling]
        run.run_spec = MagicMock()
        return _ProcessContext(
            job_model=job_model,
            run_model=MagicMock(),
            run=run,
            job=job,
            job_submission=MagicMock(job_runtime_data=None),
            job_provisioning_data=MagicMock(),
            instance_access_revoked_message=None,
        )

    @time_machine.travel(datetime(2023, 1, 1, 12, tzinfo=timezone.utc), tick=False)
    async def test_submitted_sibling_defers(self):
        context = self._make_context()
        result = _ProcessResult()
        out = await _prepare_runner_submission(context=context, result=result)
        assert out is None
        assert result.job_update_map == {}


@pytest.mark.asyncio
class TestPrepareRunnerSubmissionGroupsIpWait:
    def _make_context(self) -> _ProcessContext:
        job_model = MagicMock()
        job_model.submitted_at = datetime(2023, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
        peer = MagicMock()
        peer.job_spec.replica_num = 0
        peer.job_spec.node_group_index = 0
        peer.job_spec.node_group_job_index = 0
        peer.job_submissions = [
            MagicMock(
                status=JobStatus.PROVISIONING, job_provisioning_data=MagicMock(internal_ip="")
            )
        ]
        job = MagicMock()
        job.job_spec.replica_num = 0
        job.job_spec.commands = ["echo ${{ groups[0].nodes[0].IP_ADDRESS }}"]
        run = MagicMock()
        run.jobs = [peer]
        run.run_spec = MagicMock()
        return _ProcessContext(
            job_model=job_model,
            run_model=MagicMock(),
            run=run,
            job=job,
            job_submission=MagicMock(job_runtime_data=None),
            job_provisioning_data=MagicMock(),
            instance_access_revoked_message=None,
        )

    def _patches(self):
        @asynccontextmanager
        async def _fake_session_ctx():
            yield MagicMock()

        return (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running.get_session_ctx",
                _fake_session_ctx,
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running.get_repo_creds",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running.get_project_secrets_mapping",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running.repo_model_to_repo_head_with_creds",
                return_value=MagicMock(repo_creds=None),
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running.interpolate_job_spec_secrets",
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_cluster_info",
                return_value=ClusterInfo(
                    job_ips=["10.0.0.1"], master_job_ip="10.0.0.1", gpus_per_job=0
                ),
            ),
        )

    @time_machine.travel(datetime(2023, 1, 1, 12, tzinfo=timezone.utc), tick=False)
    async def test_groups_ip_not_ready_defers(self):
        context = self._make_context()
        result = _ProcessResult()
        with ExitStack() as stack:
            for p in self._patches():
                stack.enter_context(p)
            out = await _prepare_runner_submission(context=context, result=result)
        assert out is None
        assert result.job_update_map == {}


class TestShouldWaitForReplicaProvisioning:
    """Includes tests for the https://github.com/dstackai/dstack/issues/4146 fix"""

    def _make_job(
        self,
        *,
        replica_num: int,
        status: JobStatus,
        job_provisioning_data: Optional[MagicMock],
        job_name: str = "run-0-0",
    ) -> MagicMock:
        job = MagicMock()
        job.job_spec.replica_num = replica_num
        job.job_spec.job_name = job_name
        job_submission = MagicMock()
        job_submission.status = status
        job_submission.job_provisioning_data = job_provisioning_data
        job.job_submissions = [job_submission]
        return job

    def _make_context(self, other_jobs: list[MagicMock]) -> _ProcessContext:
        job = self._make_job(
            replica_num=0,
            status=JobStatus.PROVISIONING,
            job_provisioning_data=MagicMock(),
        )
        run = MagicMock()
        run.jobs = [job] + other_jobs
        return _ProcessContext(
            job_model=MagicMock(),
            run_model=MagicMock(),
            run=run,
            job=job,
            job_submission=MagicMock(job_runtime_data=None),
            job_provisioning_data=MagicMock(),
            instance_access_revoked_message=None,
        )

    def test_waits_for_submitted_job_in_replica(self):
        context = self._make_context(
            [
                self._make_job(
                    replica_num=0,
                    status=JobStatus.SUBMITTED,
                    job_provisioning_data=None,
                )
            ]
        )
        assert _should_wait_for_replica_provisioning(context)

    def test_waits_for_job_in_replica_without_hostname(self):
        context = self._make_context(
            [
                self._make_job(
                    replica_num=0,
                    status=JobStatus.PROVISIONING,
                    job_provisioning_data=MagicMock(hostname=None),
                )
            ]
        )
        assert _should_wait_for_replica_provisioning(context)

    @pytest.mark.parametrize("status", [JobStatus.FAILED, JobStatus.TERMINATED, JobStatus.ABORTED])
    def test_waits_for_job_in_replica_terminated_before_provisioning(self, status):
        # The job is not terminated: the run pipeline decides whether the replica
        # is retried or failed, and it can only do so once this job is unlocked.
        context = self._make_context(
            [self._make_job(replica_num=0, status=status, job_provisioning_data=None)]
        )
        assert _should_wait_for_replica_provisioning(context)

    def test_does_not_wait_for_done_job_in_replica(self):
        # A job that already finished its work does not block its slower siblings.
        context = self._make_context(
            [
                self._make_job(
                    replica_num=0,
                    status=JobStatus.DONE,
                    job_provisioning_data=MagicMock(),
                )
            ]
        )
        assert not _should_wait_for_replica_provisioning(context)

    def test_does_not_wait_for_job_in_other_replica(self):
        context = self._make_context(
            [
                self._make_job(
                    replica_num=1,
                    status=JobStatus.FAILED,
                    job_provisioning_data=None,
                )
            ]
        )
        assert not _should_wait_for_replica_provisioning(context)


@pytest.mark.asyncio
class TestPrepareRunnerSubmissionReplicaIpWait:
    def _service_configuration(self) -> ServiceConfiguration:
        return ServiceConfiguration.model_validate(
            {
                "type": "service",
                "port": 8000,
                "image": "debian",
                "groups": [
                    {"name": "router", "replicas": 1, "commands": ["echo router"]},
                    {
                        "name": "worker",
                        "replicas": 1,
                        "commands": ["echo ${{ groups[0].replicas[0].IP_ADDRESS }}"],
                    },
                ],
            }
        )

    def _make_context(self, *, router_ip: str, commands: Optional[list[str]] = None):
        job_model = MagicMock()
        job_model.submitted_at = datetime(2023, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
        router = _replica_group_job(
            replica_num=0,
            replica_group="router",
            internal_ip=router_ip,
        )
        job = MagicMock()
        job.job_spec.replica_num = 1
        job.job_spec.replica_group = "worker"
        job.job_spec.commands = commands or ["echo ${{ groups[0].replicas[0].IP_ADDRESS }}"]
        run = MagicMock()
        run.jobs = [router]
        run.run_spec.configuration = self._service_configuration()
        return _ProcessContext(
            job_model=job_model,
            run_model=MagicMock(),
            run=run,
            job=job,
            job_submission=MagicMock(job_runtime_data=None),
            job_provisioning_data=MagicMock(),
            instance_access_revoked_message=None,
        )

    def _patches(self):
        @asynccontextmanager
        async def _fake_session_ctx():
            yield MagicMock()

        return (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running.get_session_ctx",
                _fake_session_ctx,
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running.get_repo_creds",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running.get_project_secrets_mapping",
                new_callable=AsyncMock,
                return_value={},
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running.repo_model_to_repo_head_with_creds",
                return_value=MagicMock(repo_creds=None),
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running.interpolate_job_spec_secrets",
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_running._get_cluster_info",
                return_value=ClusterInfo(
                    job_ips=["10.0.0.1"], master_job_ip="10.0.0.1", gpus_per_job=0
                ),
            ),
        )

    @time_machine.travel(datetime(2023, 1, 1, 12, tzinfo=timezone.utc), tick=False)
    async def test_replica_ip_not_ready_defers(self):
        context = self._make_context(router_ip="")
        result = _ProcessResult()
        with ExitStack() as stack:
            for p in self._patches():
                stack.enter_context(p)
            out = await _prepare_runner_submission(context=context, result=result)
        assert out is None
        assert result.job_update_map == {}
        assert context.job.job_spec.commands == ["echo ${{ groups[0].replicas[0].IP_ADDRESS }}"]

    @time_machine.travel(datetime(2023, 1, 1, 12, tzinfo=timezone.utc), tick=False)
    async def test_replica_ip_ready_substitutes(self):
        context = self._make_context(router_ip="10.0.0.5")
        result = _ProcessResult()
        with ExitStack() as stack:
            for p in self._patches():
                stack.enter_context(p)
            out = await _prepare_runner_submission(context=context, result=result)
        assert out is not None
        assert context.job.job_spec.commands == ["echo 10.0.0.5"]

    @time_machine.travel(datetime(2023, 1, 1, 12, tzinfo=timezone.utc), tick=False)
    async def test_nodes_ref_in_service_terminates(self):
        context = self._make_context(
            router_ip="10.0.0.5",
            commands=["echo ${{ groups[0].nodes[0].IP_ADDRESS }}"],
        )
        result = _ProcessResult()
        with ExitStack() as stack:
            for p in self._patches():
                stack.enter_context(p)
            out = await _prepare_runner_submission(context=context, result=result)
        assert out is None
        assert result.job_update_map.get("status") == JobStatus.TERMINATING
        assert "Illegal reference name" in (
            result.job_update_map.get("termination_reason_message") or ""
        )
        assert context.job.job_spec.commands == ["echo ${{ groups[0].nodes[0].IP_ADDRESS }}"]


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestFetchRunModel:
    async def test_smg_without_replica_ip_refs_loads_only_own_replica(
        self, test_db, session: AsyncSession
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=_router_service_configuration("smg"),
        )
        run = await create_run(
            session=session, project=project, repo=repo, user=user, run_spec=run_spec
        )
        await create_job(
            session=session,
            run=run,
            replica_num=0,
            status=JobStatus.PROVISIONING,
        )
        await create_job(
            session=session,
            run=run,
            replica_num=1,
            status=JobStatus.PROVISIONING,
        )
        run_id = run.id
        parsed = validate_json_extra_ignore(RunSpec, get_or_error(run.run_spec))
        await session.commit()
        session.expire_all()
        run_model = await _fetch_run_model(
            session=session,
            run_id=run_id,
            replica_num=1,
            run_spec=parsed,
        )
        assert {j.replica_num for j in run_model.jobs} == {1}

    async def test_smg_with_replica_ip_refs_drops_terminated_replicas(
        self, test_db, session: AsyncSession
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run_spec = get_run_spec(
            repo_id=repo.name,
            configuration=_router_service_configuration(
                "smg",
                router_commands=["echo ${{ groups[0].replicas[0].IP_ADDRESS }}"],
            ),
        )
        run = await create_run(
            session=session, project=project, repo=repo, user=user, run_spec=run_spec
        )
        await create_job(
            session=session,
            run=run,
            replica_num=0,
            status=JobStatus.PROVISIONING,
        )
        await create_job(
            session=session,
            run=run,
            replica_num=1,
            status=JobStatus.PROVISIONING,
        )
        await create_job(
            session=session,
            run=run,
            replica_num=2,
            status=JobStatus.TERMINATED,
        )
        run_id = run.id
        parsed = validate_json_extra_ignore(RunSpec, get_or_error(run.run_spec))
        await session.commit()
        session.expire_all()
        run_model = await _fetch_run_model(
            session=session,
            run_id=run_id,
            replica_num=1,
            run_spec=parsed,
        )
        assert {j.replica_num for j in run_model.jobs} == {0, 1}


def _node_group_job(
    *,
    job_num: int,
    node_group_index: int,
    node_group_job_index: int,
    internal_ip: str,
    gpu_count: int,
) -> Job:
    return Job.model_construct(
        job_spec=JobSpec.model_construct(
            replica_num=0,
            job_num=job_num,
            node_group_index=node_group_index,
            node_group_job_index=node_group_job_index,
            commands=[],
        ),
        job_submissions=[
            JobSubmission.model_construct(
                id=uuid.uuid4(),
                submitted_at=datetime.now(timezone.utc),
                job_provisioning_data=get_job_provisioning_data(
                    internal_ip=internal_ip,
                    gpu_count=gpu_count,
                ),
                job_runtime_data=None,
            )
        ],
    )


def _replica_group_job(
    *,
    replica_num: int,
    replica_group: str,
    internal_ip: str,
    status: JobStatus = JobStatus.PROVISIONING,
) -> Job:
    return Job.model_construct(
        job_spec=JobSpec.model_construct(
            replica_num=replica_num,
            job_num=0,
            replica_group=replica_group,
            commands=[],
        ),
        job_submissions=[
            JobSubmission.model_construct(
                id=uuid.uuid4(),
                submitted_at=datetime.now(timezone.utc),
                status=status,
                job_provisioning_data=get_job_provisioning_data(
                    internal_ip=internal_ip,
                    gpu_count=1,
                ),
                job_runtime_data=None,
            )
        ],
    )


class TestGetClusterInfo:
    def test_fills_gpus_per_node(self):
        jobs = [
            _node_group_job(
                job_num=0,
                node_group_index=0,
                node_group_job_index=0,
                internal_ip="10.0.0.1",
                gpu_count=8,
            ),
            _node_group_job(
                job_num=1,
                node_group_index=1,
                node_group_job_index=0,
                internal_ip="10.0.0.2",
                gpu_count=4,
            ),
        ]
        this_jpd = get_job_provisioning_data(internal_ip="10.0.0.1", gpu_count=8)
        info = _get_cluster_info(
            jobs=jobs,
            replica_num=0,
            job_provisioning_data=this_jpd,
            job_runtime_data=None,
        )
        assert info.job_ips == ["10.0.0.1", "10.0.0.2"]
        assert info.master_job_ip == "10.0.0.1"
        assert info.gpus_per_job == 8
        assert info.gpus_per_node == [8, 4]

    def test_raises_when_sibling_missing_provisioning_data(self):
        provisioned = _node_group_job(
            job_num=0,
            node_group_index=0,
            node_group_job_index=0,
            internal_ip="10.0.0.1",
            gpu_count=1,
        )
        unprovisioned = Job.model_construct(
            job_spec=JobSpec.model_construct(
                replica_num=0,
                job_num=1,
                node_group_index=1,
                node_group_job_index=0,
                commands=[],
            ),
            job_submissions=[
                JobSubmission.model_construct(
                    id=uuid.uuid4(),
                    submitted_at=datetime.now(timezone.utc),
                    job_provisioning_data=None,
                    job_runtime_data=None,
                )
            ],
        )
        this_jpd = get_job_provisioning_data(internal_ip="10.0.0.1", gpu_count=1)
        with pytest.raises(ValueError, match="Optional value is None"):
            _get_cluster_info(
                jobs=[provisioned, unprovisioned],
                replica_num=0,
                job_provisioning_data=this_jpd,
                job_runtime_data=None,
            )


class TestNodesIpView:
    def test_builds_group_view(self):
        jobs = [
            _node_group_job(
                job_num=0,
                node_group_index=0,
                node_group_job_index=0,
                internal_ip="10.0.0.1",
                gpu_count=1,
            ),
            _node_group_job(
                job_num=1,
                node_group_index=0,
                node_group_job_index=1,
                internal_ip="10.0.0.2",
                gpu_count=1,
            ),
            _node_group_job(
                job_num=2,
                node_group_index=1,
                node_group_job_index=0,
                internal_ip="10.0.0.3",
                gpu_count=1,
            ),
        ]
        assert _build_nodes_ip_view(jobs, replica_num=0) == [
            ["10.0.0.1", "10.0.0.2"],
            ["10.0.0.3"],
        ]

    def test_referenced_ips_ready(self):
        nodes_view = [["10.0.0.1"], [""]]
        assert _referenced_ips_ready(["echo ${{ groups[0].nodes[0].IP_ADDRESS }}"], nodes_view)
        assert not _referenced_ips_ready(["echo ${{ groups[1].nodes[0].IP_ADDRESS }}"], nodes_view)

    def test_referenced_ips_out_of_range(self):
        nodes_view = [["10.0.0.1"]]
        with pytest.raises(InterpolatorError, match="out of range"):
            _referenced_ips_ready(["echo ${{ groups[1].nodes[0].IP_ADDRESS }}"], nodes_view)


class TestReplicaGroupsIpView:
    def _configuration(self, groups: list[dict]) -> ServiceConfiguration:
        return ServiceConfiguration.model_validate(
            {
                "type": "service",
                "port": 8000,
                "image": "debian",
                "groups": groups,
            }
        )

    def test_builds_min_length_rows_by_group_order(self):
        configuration = self._configuration(
            [
                {"name": "router", "replicas": 1, "commands": ["echo router"]},
                {"name": "worker", "replicas": 1, "commands": ["echo worker"]},
            ]
        )
        jobs = [
            _replica_group_job(replica_num=0, replica_group="router", internal_ip="10.0.0.1"),
            _replica_group_job(replica_num=1, replica_group="worker", internal_ip="10.0.0.2"),
        ]
        assert _build_replica_groups_ip_view(jobs, configuration) == [
            ["10.0.0.1"],
            ["10.0.0.2"],
        ]

    def test_row_length_is_min_not_live_count(self):
        configuration = self._configuration(
            [
                {
                    "name": "workers",
                    "replicas": "1..4",
                    "scaling": {"metric": "rps", "target": 10},
                    "commands": ["echo worker"],
                }
            ]
        )
        jobs = [
            _replica_group_job(replica_num=0, replica_group="workers", internal_ip="10.0.0.1"),
            _replica_group_job(replica_num=1, replica_group="workers", internal_ip="10.0.0.2"),
        ]
        assert _build_replica_groups_ip_view(jobs, configuration) == [["10.0.0.1"]]

    def test_skips_terminated_jobs(self):
        configuration = self._configuration(
            [{"name": "router", "replicas": 1, "commands": ["echo router"]}]
        )
        jobs = [
            _replica_group_job(
                replica_num=0,
                replica_group="router",
                internal_ip="10.0.0.9",
                status=JobStatus.TERMINATED,
            ),
            _replica_group_job(replica_num=1, replica_group="router", internal_ip="10.0.0.1"),
        ]
        assert _build_replica_groups_ip_view(jobs, configuration) == [["10.0.0.1"]]

    def test_empty_ip_when_not_provisioned(self):
        configuration = self._configuration(
            [{"name": "router", "replicas": 1, "commands": ["echo router"]}]
        )
        jobs = [_replica_group_job(replica_num=0, replica_group="router", internal_ip="")]
        assert _build_replica_groups_ip_view(jobs, configuration) == [[""]]

    def test_referenced_replica_ips_ready(self):
        replica_view = [["10.0.0.1"], [""]]
        assert _referenced_ips_ready(
            ["echo ${{ groups[0].replicas[0].IP_ADDRESS }}"],
            replica_view,
            member="replicas",
        )
        assert not _referenced_ips_ready(
            ["echo ${{ groups[1].replicas[0].IP_ADDRESS }}"],
            replica_view,
            member="replicas",
        )
