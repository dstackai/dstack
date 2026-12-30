import asyncio
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any, Optional, Union, cast
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber
from google.api_core.exceptions import ServiceUnavailable
from google.auth.credentials import AnonymousCredentials
from google.cloud import compute_v1
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from dstack._internal.core.backends.aws.compute import AWSCompute
from dstack._internal.core.backends.aws.models import AWSAccessKeyCreds, AWSConfig
from dstack._internal.core.backends.gcp.compute import GCPCompute
from dstack._internal.core.backends.gcp.models import GCPConfig, GCPDefaultCreds
from dstack._internal.core.errors import ComputeError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.configurations import (
    ServiceConfiguration,
    TaskConfiguration,
    parse_run_configuration,
)
from dstack._internal.core.models.events import EventTargetType
from dstack._internal.core.models.gateways import GatewayReplicaStatus, GatewayStatus
from dstack._internal.core.models.instances import InstanceStatus
from dstack._internal.core.models.runs import (
    JobStatus,
    JobTerminationReason,
    RunStatus,
    RunTerminationReason,
)
from dstack._internal.core.models.volumes import VolumeAttachmentData, VolumeStatus
from dstack._internal.core.services.ssh.tunnel import SSHTunnel
from dstack._internal.server.background.pipeline_tasks.instances import InstanceFetcher
from dstack._internal.server.background.pipeline_tasks.jobs_terminating import (
    JOB_STOP_LOGS_TIMEOUT,
    JobTerminatingFetcher,
    JobTerminatingPipeline,
    JobTerminatingPipelineItem,
    JobTerminatingWorker,
    _get_related_instance_lock_owner,
)
from dstack._internal.server.models import (
    GatewayReplicaModel,
    InstanceModel,
    JobModel,
    ServiceReplicaRegistrationModel,
    VolumeAttachmentModel,
    VolumeModel,
)
from dstack._internal.server.schemas.runner import LogEvent, PullResponse
from dstack._internal.server.services.runner.client import (
    RunnerClient,
    RunnerError,
)
from dstack._internal.server.services.ssh_connections.errors import PeerConnectionError
from dstack._internal.server.testing.common import (
    ComputeMockSpec,
    create_backend,
    create_gateway,
    create_gateway_replica,
    create_instance,
    create_job,
    create_project,
    create_repo,
    create_run,
    create_user,
    create_volume,
    get_instance_offer_with_availability,
    get_job_provisioning_data,
    get_job_runtime_data,
    get_run_spec,
    get_runner_job_submission_mismatch_error,
    get_volume_configuration,
    get_volume_provisioning_data,
    list_events,
    mock_lease,
)
from dstack._internal.utils.common import get_current_datetime


@pytest.fixture
def worker() -> JobTerminatingWorker:
    return JobTerminatingWorker(queue=Mock(), heartbeater=Mock(), pipeline_hinter=Mock())


@pytest.fixture
def ssh_tunnel_mock(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = MagicMock(spec_set=SSHTunnel)
    monkeypatch.setattr(
        "dstack._internal.server.services.ssh_connections.connection.SSHTunnel", mock
    )
    return mock


@pytest.fixture
def runner_client_mock(monkeypatch: pytest.MonkeyPatch) -> Mock:
    mock = Mock(spec_set=RunnerClient)
    monkeypatch.setattr(
        "dstack._internal.server.services.runner.client.RunnerClient.from_address",
        Mock(return_value=mock),
    )
    return mock


@pytest.fixture
def fetcher() -> JobTerminatingFetcher:
    return JobTerminatingFetcher(
        queue=asyncio.Queue(),
        queue_desired_minsize=1,
        min_processing_interval=timedelta(seconds=15),
        lock_timeout=timedelta(seconds=30),
        heartbeater=Mock(),
    )


def _job_to_pipeline_item(job_model: JobModel) -> JobTerminatingPipelineItem:
    assert job_model.lock_token is not None
    assert job_model.lock_expires_at is not None
    return JobTerminatingPipelineItem(
        __tablename__=job_model.__tablename__,
        id=job_model.id,
        lock_token=job_model.lock_token,
        lock_expires_at=job_model.lock_expires_at,
        prev_lock_expired=False,
        volumes_detached_at=job_model.volumes_detached_at,
    )


def _lock_job(job_model: JobModel):
    job_model.lock_token = uuid.uuid4()
    job_model.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
    job_model.lock_owner = JobTerminatingPipeline.__name__


async def _create_terminating_service_replica(
    session: AsyncSession,
    termination_reason: JobTerminationReason,
    run_termination_reason: Optional[RunTerminationReason] = None,
) -> tuple[JobModel, list[GatewayReplicaModel]]:
    """Creates a terminating replica of a service behind a gateway with two replicas."""
    project = await create_project(session=session)
    user = await create_user(session=session)
    backend = await create_backend(session=session, project_id=project.id)
    gateway = await create_gateway(
        session=session,
        project_id=project.id,
        backend_id=backend.id,
        status=GatewayStatus.RUNNING,
    )
    gateway_replicas = [
        await create_gateway_replica(
            session=session, backend=backend, gateway_id=gateway.id, replica_num=replica_num
        )
        for replica_num in range(2)
    ]
    instance = await create_instance(session=session, project=project, status=InstanceStatus.BUSY)
    repo = await create_repo(session=session, project_id=project.id)
    run = await create_run(
        session=session,
        project=project,
        repo=repo,
        user=user,
        gateway=gateway,
        status=RunStatus.RUNNING if run_termination_reason is None else RunStatus.TERMINATING,
        termination_reason=run_termination_reason,
    )
    job = await create_job(
        session=session,
        run=run,
        status=JobStatus.TERMINATING,
        termination_reason=termination_reason,
        job_provisioning_data=get_job_provisioning_data(dockerized=True),
        instance=instance,
        running_at=get_current_datetime() - timedelta(minutes=1),
        ready=True,
        registered=True,
    )
    return job, gateway_replicas


async def _create_terminating_router_worker(
    session: AsyncSession,
    router_type: str = "smg",
    replica_group_name: str = "worker",
    router_count: int = 1,
) -> tuple[JobModel, list[JobModel]]:
    """
    Creates a scaled down replica of a service with a router, to be stopped gracefully, and
    running router replicas.
    """
    project = await create_project(session=session)
    user = await create_user(session=session)
    repo = await create_repo(session=session, project_id=project.id)
    configuration = parse_run_configuration(
        {
            "type": "service",
            "port": 8000,
            "gateway": False,
            "replicas": [
                {
                    "name": "router",
                    "count": 1,
                    "commands": ["router"],
                    "router": {"type": router_type},
                },
                {"name": "worker", "count": 1, "commands": ["worker"], "worker": True},
            ],
        }
    )
    run = await create_run(
        session=session,
        project=project,
        repo=repo,
        user=user,
        status=RunStatus.RUNNING,
        run_spec=get_run_spec(repo_id=repo.name, configuration=configuration),
    )
    router_jobs = [
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            replica_num=replica_num,
            replica_group_name="router",
        )
        for replica_num in range(router_count)
    ]
    instance = await create_instance(session=session, project=project, status=InstanceStatus.BUSY)
    job = await create_job(
        session=session,
        run=run,
        status=JobStatus.TERMINATING,
        termination_reason=JobTerminationReason.SCALED_DOWN,
        replica_num=router_count,
        replica_group_name=replica_group_name,
        job_provisioning_data=get_job_provisioning_data(dockerized=True),
        instance=instance,
        running_at=get_current_datetime() - timedelta(minutes=1),
        ready=True,
    )
    job.graceful_termination_attempts = 0
    return job, router_jobs


def _register_replica(
    session: AsyncSession,
    job_model: JobModel,
    gateway_replica_model: GatewayReplicaModel,
    is_registered: bool = True,
):
    session.add(
        ServiceReplicaRegistrationModel(
            job_id=job_model.id,
            gateway_replica_id=gateway_replica_model.id,
            is_registered=is_registered,
            register_attempt=0 if is_registered else 1,
        )
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
@pytest.mark.usefixtures("image_config_mock")
class TestJobTerminatingFetcher:
    async def test_fetch_selects_eligible_jobs_and_sets_lock_fields(
        self, test_db, session: AsyncSession, fetcher: JobTerminatingFetcher
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        now = get_current_datetime()
        stale = now - timedelta(minutes=1)

        terminating = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            submitted_at=stale - timedelta(minutes=2),
            last_processed_at=stale - timedelta(seconds=2),
        )
        past_remove_at = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            submitted_at=stale - timedelta(minutes=2),
            last_processed_at=stale - timedelta(seconds=1),
        )
        past_remove_at.remove_at = stale
        past_remove_at.volumes_detached_at = stale - timedelta(seconds=30)

        # `remove_at` is when the container is killed, not a condition for processing the job:
        # the job is still fetched so that its logs can be collected in the meantime
        future_remove_at = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            submitted_at=stale - timedelta(minutes=2),
            last_processed_at=stale,
        )
        future_remove_at.remove_at = now + timedelta(minutes=1)

        non_terminating = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            submitted_at=stale - timedelta(minutes=2),
            last_processed_at=stale,
        )

        recent = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            submitted_at=stale - timedelta(minutes=2),
            last_processed_at=now,
        )
        recent_skip = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            submitted_at=stale - timedelta(minutes=2),
            last_processed_at=now,
        )
        recent_skip.skip_min_processing_interval = True

        locked = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            submitted_at=stale - timedelta(minutes=2),
            last_processed_at=stale + timedelta(seconds=1),
        )
        locked.lock_expires_at = now + timedelta(minutes=1)
        locked.lock_token = uuid.uuid4()
        locked.lock_owner = "OtherPipeline"

        expired_same_owner = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            submitted_at=stale - timedelta(minutes=2),
            last_processed_at=stale + timedelta(seconds=2),
        )
        expired_same_owner.lock_expires_at = stale
        expired_same_owner.lock_token = uuid.uuid4()
        expired_same_owner.lock_owner = JobTerminatingPipeline.__name__
        await session.commit()

        items = await fetcher.fetch(limit=10)

        assert [item.id for item in items] == [
            terminating.id,
            past_remove_at.id,
            future_remove_at.id,
            expired_same_owner.id,
            recent_skip.id,
        ]
        assert {(item.id, item.volumes_detached_at) for item in items} == {
            (terminating.id, None),
            (past_remove_at.id, past_remove_at.volumes_detached_at),
            (future_remove_at.id, None),
            (expired_same_owner.id, None),
            (recent_skip.id, None),
        }

        for job in [
            terminating,
            past_remove_at,
            future_remove_at,
            non_terminating,
            recent,
            recent_skip,
            locked,
            expired_same_owner,
        ]:
            await session.refresh(job)

        fetched_jobs = [
            terminating,
            past_remove_at,
            future_remove_at,
            expired_same_owner,
            recent_skip,
        ]
        assert all(job.lock_owner == JobTerminatingPipeline.__name__ for job in fetched_jobs)
        assert all(job.lock_expires_at is not None for job in fetched_jobs)
        assert all(job.lock_token is not None for job in fetched_jobs)
        assert all(not job.skip_min_processing_interval for job in fetched_jobs)
        assert len({job.lock_token for job in fetched_jobs}) == 1

        assert non_terminating.lock_owner is None
        assert recent.lock_owner is None
        assert locked.lock_owner == "OtherPipeline"

    async def test_fetch_returns_oldest_jobs_first_up_to_limit(
        self, test_db, session: AsyncSession, fetcher: JobTerminatingFetcher
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        now = get_current_datetime()

        oldest = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            submitted_at=now - timedelta(minutes=5),
            last_processed_at=now - timedelta(minutes=3),
        )
        middle = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            submitted_at=now - timedelta(minutes=4),
            last_processed_at=now - timedelta(minutes=2),
        )
        newest = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            submitted_at=now - timedelta(minutes=3),
            last_processed_at=now - timedelta(minutes=1),
        )

        items = await fetcher.fetch(limit=2)

        assert [item.id for item in items] == [oldest.id, middle.id]

        await session.refresh(oldest)
        await session.refresh(middle)
        await session.refresh(newest)

        assert oldest.lock_owner == JobTerminatingPipeline.__name__
        assert middle.lock_owner == JobTerminatingPipeline.__name__
        assert newest.lock_owner is None


async def _create_terminating_job_with_volumes(
    session: AsyncSession,
    volume_names: list[str],
    termination_reason: JobTerminationReason = JobTerminationReason.TERMINATED_BY_USER,
    backend: BackendType = BackendType.AWS,
) -> tuple[JobModel, InstanceModel]:
    project = await create_project(session=session)
    user = await create_user(session=session)
    repo = await create_repo(session=session, project_id=project.id)
    volumes = [
        await create_volume(
            session=session,
            project=project,
            user=user,
            status=VolumeStatus.ACTIVE,
            backend=backend,
            configuration=get_volume_configuration(
                name=name, backend=backend, region="us-central1"
            ),
            volume_provisioning_data=get_volume_provisioning_data(
                volume_id=name, availability_zone="us-central1-a"
            ),
        )
        for name in volume_names
    ]
    instance = await create_instance(
        session=session,
        project=project,
        status=InstanceStatus.BUSY,
        busy_blocks=1,
        volumes=volumes,
    )
    for attachment in (await session.execute(select(VolumeAttachmentModel))).scalars():
        attachment.attachment_data = VolumeAttachmentData(device_name="/dev/sdf").model_dump_json()
    run = await create_run(session=session, project=project, repo=repo, user=user)
    job = await create_job(
        session=session,
        run=run,
        instance=instance,
        # No hostname, so that the container is not stopped over SSH
        job_provisioning_data=get_job_provisioning_data(
            dockerized=True, backend=backend, hostname=None
        ),
        job_runtime_data=get_job_runtime_data(volume_names=volume_names),
        status=JobStatus.TERMINATING,
        termination_reason=termination_reason,
    )
    return job, instance


async def _process_job_with_compute(
    session: AsyncSession,
    worker: JobTerminatingWorker,
    job: JobModel,
    compute: Any,
    now: Optional[datetime] = None,
):
    _lock_job(job)
    await session.commit()
    backend_mock = Mock()
    backend_mock.compute.return_value = compute
    with (
        patch(
            "dstack._internal.server.services.backends.cache.lease_project_backend_by_type",
            mock_lease(backend_mock),
        ),
        patch(
            "dstack._internal.server.background.pipeline_tasks.jobs_terminating.get_current_datetime",
            get_current_datetime if now is None else lambda: now,
        ),
    ):
        await worker.process(_job_to_pipeline_item(job))
    await session.refresh(job)


def _create_aws_compute(ec2_client: Any) -> AWSCompute:
    compute = AWSCompute(
        AWSConfig(creds=AWSAccessKeyCreds(access_key="a", secret_key="s"), regions=[])
    )
    compute.session = Mock()
    compute.session.client.return_value = ec2_client
    return compute


class _FakeEC2Client:
    def __init__(self, states: dict[str, str]):
        self.states = states
        self.rejected: set[str] = set()
        self.requests: list[tuple[str, bool]] = []

    def describe_volumes(self, VolumeIds: list[str]) -> dict:
        return {
            "Volumes": [
                {"Attachments": [{"InstanceId": "instance_id", "State": self.states[v]}]}
                for v in VolumeIds
            ]
        }

    def detach_volume(self, VolumeId: str, InstanceId: str, Device: str, Force: bool):
        self.requests.append((VolumeId, Force))
        if VolumeId in self.rejected:
            raise ClientError({"Error": {"Code": "RequestLimitExceeded"}}, "DetachVolume")

    def pop_requests(self) -> list[tuple[str, bool]]:
        requests, self.requests = sorted(self.requests), []
        return requests


async def _get_attached_volume_names(session: AsyncSession) -> list[str]:
    res = await session.execute(
        select(VolumeAttachmentModel).options(joinedload(VolumeAttachmentModel.volume))
    )
    return [va.volume.name for va in res.unique().scalars().all()]


async def _get_volumes_last_job_processed_at(
    session: AsyncSession,
) -> dict[str, Optional[datetime]]:
    res = await session.execute(select(VolumeModel).execution_options(populate_existing=True))
    return {v.name: v.last_job_processed_at for v in res.scalars().all()}


async def _count_volume_detached_events(session: AsyncSession) -> int:
    return len(
        [e for e in await list_events(session) if e.message == "Volume detached from instance"]
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
@pytest.mark.usefixtures("image_config_mock")
class TestJobTerminatingWorker:
    async def test_closes_requested_server_access(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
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
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
        )
        _lock_job(job)
        await session.commit()

        with patch(
            "dstack._internal.server.background.pipeline_tasks.jobs_terminating."
            "job_server_connections_pool.remove",
            new_callable=AsyncMock,
        ) as remove_server_connection_mock:
            await worker.process(_job_to_pipeline_item(job))

        remove_server_connection_mock.assert_awaited_once_with(job.id)

    async def test_asks_runner_to_stop_job_submission(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
    ):
        """The runner refuses a stop meant for another job submission than its own."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
        )
        job.graceful_termination_attempts = 0
        _lock_job(job)
        await session.commit()

        await worker.process(_job_to_pipeline_item(job))

        runner_client_mock.stop.assert_called_once_with(job.id, 10)

    async def test_stops_job_gracefully_before_terminating_container(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
        )
        job.graceful_termination_attempts = 0
        _lock_job(job)
        await session.commit()

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.stop_runner",
                new=AsyncMock(),
            ) as stop_runner,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating._stop_container",
                new=AsyncMock(return_value=True),
            ) as stop_container,
        ):
            await worker.process(_job_to_pipeline_item(job))

        stop_runner.assert_awaited_once()
        stop_container.assert_not_awaited()

        await session.refresh(job)
        await session.refresh(instance)
        assert job.status == JobStatus.TERMINATING
        assert job.graceful_termination_attempts == 1
        assert job.remove_at is not None
        assert job.instance_id == instance.id
        assert job.volumes_detached_at is None
        assert job.lock_token is None
        assert job.lock_expires_at is None
        assert job.lock_owner is None
        assert instance.lock_token is None
        assert instance.lock_expires_at is None
        assert instance.lock_owner is None

        events = await list_events(session)
        assert any(
            event.message == "Graceful job stop requested. Stop duration: 10s" for event in events
        )

    @pytest.mark.parametrize(
        ("stop_duration", "expected_stop_duration", "expected_event"),
        [
            pytest.param(None, 10, "Stop duration: 10s", id="default"),
            pytest.param(90, 90, "Stop duration: 90s", id="seconds"),
            pytest.param("off", None, "Stop duration: off", id="off"),
        ],
    )
    async def test_gives_job_run_stop_duration(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
        stop_duration: Optional[Union[int, str]],
        expected_stop_duration: Optional[int],
        expected_event: str,
    ):
        """
        The runner gives the job the run's stop duration to exit, and the container is kept up
        long enough after it for the last logs. Without a limit, nothing kills the container.
        """
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(
                repo_id=repo.name,
                configuration=TaskConfiguration(
                    commands=["sleep infinity"], stop_duration=stop_duration
                ),
            ),
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
        )
        job.graceful_termination_attempts = 0
        _lock_job(job)
        await session.commit()

        started_at = get_current_datetime()
        await worker.process(_job_to_pipeline_item(job))

        runner_client_mock.stop.assert_called_once_with(job.id, expected_stop_duration)
        await session.refresh(job)
        assert job.graceful_termination_attempts == 1
        if expected_stop_duration is None:
            assert job.remove_at is None
        else:
            remove_after = timedelta(seconds=expected_stop_duration) + JOB_STOP_LOGS_TIMEOUT
            assert job.remove_at is not None
            assert started_at + remove_after <= job.remove_at
            assert job.remove_at <= get_current_datetime() + remove_after
        events = await list_events(session)
        assert any(
            event.message == f"Graceful job stop requested. {expected_event}" for event in events
        )

    async def test_gives_job_its_group_stop_duration(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        configuration = ServiceConfiguration.model_validate(
            {
                "port": 8000,
                "stop_duration": 60,
                "groups": [
                    {"name": "prefill", "replicas": 1, "commands": ["x"]},
                    {"name": "decode", "replicas": 1, "commands": ["x"], "stop_duration": 30},
                ],
            }
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_spec=get_run_spec(repo_id=repo.name, configuration=configuration),
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.SCALED_DOWN,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            replica_group_name="decode",
        )
        job.graceful_termination_attempts = 0
        _lock_job(job)
        await session.commit()

        await worker.process(_job_to_pipeline_item(job))

        runner_client_mock.stop.assert_called_once_with(job.id, 30)

    async def test_gives_finished_job_time_to_hand_over_logs(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        """A job that finished on its own is not asked to stop, but its logs are still waited for."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.DONE_BY_RUNNER,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            running_at=get_current_datetime() - timedelta(minutes=1),
        )
        _lock_job(job)
        await session.commit()

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.stop_runner",
                new=AsyncMock(),
            ) as stop_runner,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating._stop_container",
                new=AsyncMock(return_value=True),
            ) as stop_container,
        ):
            await worker.process(_job_to_pipeline_item(job))

        stop_runner.assert_not_awaited()
        stop_container.assert_not_awaited()

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.graceful_termination_attempts is None
        assert job.remove_at is not None

    async def test_terminates_job_that_never_ran_without_waiting(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        """There are no logs to wait for if the workload never started."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_SERVER,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
        )
        _lock_job(job)
        await session.commit()
        assert job.running_at is None and job.runner_timestamp is None

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.stop_runner",
                new=AsyncMock(),
            ) as stop_runner,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating._stop_container",
                new=AsyncMock(return_value=True),
            ) as stop_container,
        ):
            await worker.process(_job_to_pipeline_item(job))

        stop_runner.assert_not_awaited()
        stop_container.assert_awaited_once()

        await session.refresh(job)
        assert job.remove_at is None

    @pytest.mark.parametrize(
        ("has_more", "container_stopped"),
        [
            # The runner still has logs buffered, the container must stay up to hand them over
            pytest.param(True, False, id="has_more"),
            pytest.param(False, True, id="drained"),
            # An old runner does not report `has_more`, so there is no way to wait for the end
            pytest.param(None, True, id="not_reported"),
        ],
    )
    @pytest.mark.parametrize(
        "remove_at",
        [
            pytest.param(timedelta(seconds=30), id="remove_at"),
            # Stopped with `stop_duration: off`, the job is waited for until it exits
            pytest.param(None, id="no_remove_at"),
        ],
    )
    async def test_collects_last_logs_before_terminating_container(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
        has_more: Optional[bool],
        container_stopped: bool,
        remove_at: Optional[timedelta],
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            running_at=get_current_datetime() - timedelta(minutes=1),
        )
        job.graceful_termination_attempts = 1
        job.remove_at = None if remove_at is None else get_current_datetime() + remove_at
        job.runner_timestamp = 1
        _lock_job(job)
        await session.commit()

        runner_client_mock.pull.return_value = PullResponse(
            job_states=[],
            job_logs=[LogEvent(timestamp=2, message=b"the tail")],
            runner_logs=[LogEvent(timestamp=3, message=b"Job state changed")],
            last_updated=3,
            has_more=has_more,
        )
        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.logs_services.write_logs"
            ) as write_logs,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating._stop_container",
                new=AsyncMock(return_value=True),
            ) as stop_container,
        ):
            await worker.process(_job_to_pipeline_item(job))

        runner_client_mock.pull.assert_called_once_with(job.id, 1)
        write_logs.assert_called_once()
        assert write_logs.call_args.kwargs["job_logs"][0].message == b"the tail"
        assert stop_container.await_count == int(container_stopped)

        await session.refresh(job)
        # Advanced, so the next pass does not collect the same logs again
        assert job.runner_timestamp == 3

    @pytest.mark.parametrize(
        ("stopped_before_abort", "expected_status"),
        [
            pytest.param(False, JobStatus.ABORTED, id="aborted"),
            # The run pipeline leaves jobs that are already terminating alone, so the job keeps
            # its graceful reason and is already waiting for the runner to hand over its logs
            pytest.param(True, JobStatus.TERMINATED, id="aborted_after_stop"),
        ],
    )
    async def test_does_not_wait_for_logs_of_aborted_job(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
        stopped_before_abort: bool,
        expected_status: JobStatus,
    ):
        """
        An aborted job is not asked to stop, so the runner never runs out of logs. What it has
        buffered is collected, but the container is stopped without waiting for more.
        """
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.TERMINATING,
            termination_reason=RunTerminationReason.ABORTED_BY_USER,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=(
                JobTerminationReason.TERMINATED_BY_USER
                if stopped_before_abort
                else JobTerminationReason.ABORTED_BY_USER
            ),
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            running_at=get_current_datetime() - timedelta(minutes=1),
        )
        if stopped_before_abort:
            job.graceful_termination_attempts = 1
            job.remove_at = get_current_datetime() + timedelta(seconds=30)
        job.runner_timestamp = 1
        _lock_job(job)
        await session.commit()

        runner_client_mock.pull.return_value = PullResponse(
            job_states=[],
            job_logs=[LogEvent(timestamp=2, message=b"the tail")],
            runner_logs=[],
            last_updated=2,
            has_more=True,
        )
        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.logs_services.write_logs"
            ) as write_logs,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating._stop_container",
                new=AsyncMock(return_value=True),
            ) as stop_container,
        ):
            await worker.process(_job_to_pipeline_item(job))

        runner_client_mock.stop.assert_not_called()
        runner_client_mock.pull.assert_called_once_with(job.id, 1)
        write_logs.assert_called_once()
        stop_container.assert_awaited_once()

        await session.refresh(job)
        assert job.status == expected_status
        assert job.runner_timestamp == 2

    @pytest.mark.parametrize(
        ("termination_reason", "graceful_termination_attempts"),
        [
            pytest.param(JobTerminationReason.SCALED_DOWN, 0, id="scaled_down"),
            pytest.param(JobTerminationReason.TERMINATED_BY_USER, 0, id="stopped"),
            pytest.param(
                JobTerminationReason.TERMINATED_BY_SERVER, None, id="terminated_by_server"
            ),
        ],
    )
    async def test_waits_for_replica_to_be_unregistered_from_gateway(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        termination_reason: JobTerminationReason,
        graceful_termination_attempts: Optional[int],
    ):
        job, gateway_replicas = await _create_terminating_service_replica(
            session=session, termination_reason=termination_reason
        )
        job.graceful_termination_attempts = graceful_termination_attempts
        # Unregistered from one gateway replica, but not from the other yet
        _register_replica(session, job, gateway_replicas[1])
        _lock_job(job)
        await session.commit()

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.stop_runner",
                new=AsyncMock(),
            ) as stop_runner,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating._stop_container",
                new=AsyncMock(return_value=True),
            ) as stop_container,
        ):
            await worker.process(_job_to_pipeline_item(job))

        stop_runner.assert_not_awaited()
        stop_container.assert_not_awaited()

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.graceful_termination_attempts == graceful_termination_attempts
        assert job.remove_at is None
        assert job.unregister_deadline is not None
        assert job.unregister_deadline > get_current_datetime() + timedelta(seconds=30)
        # Gateway replicas are synced right away instead of on their schedule
        for gateway_replica in gateway_replicas:
            await session.refresh(gateway_replica)
            assert gateway_replica.skip_min_processing_interval
        hint_fetch = cast(Mock, worker._pipeline_hinter.hint_fetch)
        hint_fetch.assert_called_once_with(GatewayReplicaModel.__name__)

    async def test_keeps_waiting_for_replica_to_be_unregistered_until_deadline(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        job, gateway_replicas = await _create_terminating_service_replica(
            session=session, termination_reason=JobTerminationReason.TERMINATED_BY_USER
        )
        job.graceful_termination_attempts = 0
        unregister_deadline = get_current_datetime() + timedelta(seconds=10)
        job.unregister_deadline = unregister_deadline
        _register_replica(session, job, gateway_replicas[0])
        _lock_job(job)
        await session.commit()

        with patch(
            "dstack._internal.server.background.pipeline_tasks.jobs_terminating.stop_runner",
            new=AsyncMock(),
        ) as stop_runner:
            await worker.process(_job_to_pipeline_item(job))

        stop_runner.assert_not_awaited()

        await session.refresh(job)
        assert job.remove_at is None
        assert job.unregister_deadline == unregister_deadline
        # Gateway replicas were already asked to sync when the wait started
        await session.refresh(gateway_replicas[0])
        assert not gateway_replicas[0].skip_min_processing_interval
        cast(Mock, worker._pipeline_hinter.hint_fetch).assert_not_called()

    @pytest.mark.parametrize(
        ("registered", "gateway_replica_status", "deadline_passed"),
        [
            pytest.param(False, GatewayReplicaStatus.RUNNING, False, id="unregistered"),
            # A gateway replica that is not running is not synced, so it never unregisters
            pytest.param(True, GatewayReplicaStatus.TERMINATING, False, id="gateway_terminating"),
            # A gateway replica that cannot be reached must not hold the job forever
            pytest.param(True, GatewayReplicaStatus.RUNNING, True, id="deadline_passed"),
        ],
    )
    async def test_stops_replica_once_unregistered_from_gateway(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        registered: bool,
        gateway_replica_status: GatewayReplicaStatus,
        deadline_passed: bool,
    ):
        job, gateway_replicas = await _create_terminating_service_replica(
            session=session, termination_reason=JobTerminationReason.TERMINATED_BY_USER
        )
        job.graceful_termination_attempts = 0
        job.unregister_deadline = get_current_datetime() + timedelta(
            seconds=-1 if deadline_passed else 10
        )
        gateway_replicas[0].status = gateway_replica_status
        if registered:
            _register_replica(session, job, gateway_replicas[0])
        else:
            # A failed registration leaves a record behind
            _register_replica(session, job, gateway_replicas[0], is_registered=False)
        _lock_job(job)
        await session.commit()

        with patch(
            "dstack._internal.server.background.pipeline_tasks.jobs_terminating.stop_runner",
            new=AsyncMock(),
        ) as stop_runner:
            await worker.process(_job_to_pipeline_item(job))

        stop_runner.assert_awaited_once()

        await session.refresh(job)
        assert job.graceful_termination_attempts == 1
        assert job.remove_at is not None

    async def test_waits_for_worker_to_be_removed_from_smg_routers(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        job, router_jobs = await _create_terminating_router_worker(session=session, router_count=2)
        # A router replaced by a rolling deployment is no longer synced
        router_jobs[1].status = JobStatus.TERMINATING
        _lock_job(job)
        await session.commit()

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.smg.get_routers_routing_to_worker",
                new=AsyncMock(return_value=[router_jobs[0]]),
            ) as get_routers_routing_to_worker,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.stop_runner",
                new=AsyncMock(),
            ) as stop_runner,
        ):
            await worker.process(_job_to_pipeline_item(job))

        get_routers_routing_to_worker.assert_awaited_once()
        await_args = get_routers_routing_to_worker.await_args
        assert await_args is not None
        assert [j.id for j in await_args.args[0]] == [router_jobs[0].id]
        assert await_args.kwargs["worker_job"].id == job.id
        stop_runner.assert_not_awaited()

        await session.refresh(job)
        assert job.graceful_termination_attempts == 0
        assert job.remove_at is None
        assert job.unregister_deadline is not None
        assert job.unregister_deadline > get_current_datetime() + timedelta(seconds=30)
        cast(Mock, worker._pipeline_hinter.hint_fetch).assert_not_called()

    @pytest.mark.parametrize(
        ("routing", "deadline_passed"),
        [
            pytest.param(False, False, id="removed"),
            # A router that cannot be reached must not hold the job forever
            pytest.param(True, True, id="deadline_passed"),
        ],
    )
    async def test_stops_worker_once_removed_from_smg_routers(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        routing: bool,
        deadline_passed: bool,
    ):
        job, [router_job] = await _create_terminating_router_worker(session=session)
        job.unregister_deadline = get_current_datetime() + timedelta(
            seconds=-1 if deadline_passed else 10
        )
        _lock_job(job)
        await session.commit()

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.smg.get_routers_routing_to_worker",
                new=AsyncMock(return_value=[router_job] if routing else []),
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.stop_runner",
                new=AsyncMock(),
            ) as stop_runner,
        ):
            await worker.process(_job_to_pipeline_item(job))

        stop_runner.assert_awaited_once()

        await session.refresh(job)
        assert job.graceful_termination_attempts == 1
        assert job.remove_at is not None

    @pytest.mark.parametrize(
        ("router_type", "replica_group_name", "router_status"),
        [
            # The router itself gets requests from the gateway or the in-server proxy
            pytest.param("smg", "router", JobStatus.RUNNING, id="smg_router"),
            # No running router would ever remove the worker
            pytest.param("smg", "worker", JobStatus.TERMINATING, id="smg_router_terminating"),
            # A Dynamo worker unregisters itself from the router when it is asked to stop
            pytest.param("dynamo", "worker", JobStatus.RUNNING, id="dynamo_worker"),
        ],
    )
    async def test_does_not_wait_for_replica_not_routed_by_smg_router(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        router_type: str,
        replica_group_name: str,
        router_status: JobStatus,
    ):
        job, [router_job] = await _create_terminating_router_worker(
            session=session, router_type=router_type, replica_group_name=replica_group_name
        )
        router_job.status = router_status
        _lock_job(job)
        await session.commit()

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.smg.get_routers_routing_to_worker",
                new=AsyncMock(return_value=[router_job]),
            ) as get_routers_routing_to_worker,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.stop_runner",
                new=AsyncMock(),
            ) as stop_runner,
        ):
            await worker.process(_job_to_pipeline_item(job))

        get_routers_routing_to_worker.assert_not_awaited()
        stop_runner.assert_awaited_once()

        await session.refresh(job)
        assert job.unregister_deadline is None

    async def test_does_not_wait_for_aborted_replica_to_be_unregistered_from_gateway(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
    ):
        job, gateway_replicas = await _create_terminating_service_replica(
            session=session,
            termination_reason=JobTerminationReason.ABORTED_BY_USER,
            run_termination_reason=RunTerminationReason.ABORTED_BY_USER,
        )
        _register_replica(session, job, gateway_replicas[0])
        _lock_job(job)
        await session.commit()

        runner_client_mock.pull.return_value = PullResponse(
            job_states=[], job_logs=[], runner_logs=[], last_updated=0, has_more=True
        )
        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.logs_services.write_logs"
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating._stop_container",
                new=AsyncMock(return_value=True),
            ) as stop_container,
        ):
            await worker.process(_job_to_pipeline_item(job))

        stop_container.assert_awaited_once()

        await session.refresh(job)
        assert job.status == JobStatus.ABORTED
        assert job.unregister_deadline is None

    async def test_does_not_wait_for_logs_if_runner_no_longer_runs_job(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
    ):
        """The job's logs went away with the runner it was submitted to, nothing to wait for."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.INSTANCE_UNREACHABLE,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            running_at=get_current_datetime() - timedelta(minutes=1),
        )
        job.graceful_termination_attempts = 1
        job.remove_at = get_current_datetime() + timedelta(seconds=30)
        job.runner_timestamp = 1
        _lock_job(job)
        await session.commit()

        runner_client_mock.pull.side_effect = get_runner_job_submission_mismatch_error()
        with patch(
            "dstack._internal.server.background.pipeline_tasks.jobs_terminating._stop_container",
            new=AsyncMock(return_value=True),
        ) as stop_container:
            await worker.process(_job_to_pipeline_item(job))

        runner_client_mock.pull.assert_called_once_with(job.id, 1)
        stop_container.assert_awaited_once()

        await session.refresh(job)
        assert job.runner_timestamp == 1

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(RunnerError("runner is confused"), id="runner_error"),
            pytest.param(PeerConnectionError("instance is gone"), id="unreachable"),
        ],
    )
    async def test_terminates_container_when_last_logs_cannot_be_collected(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        ssh_tunnel_mock: Mock,
        runner_client_mock: Mock,
        error: Exception,
    ):
        """Collecting the last logs is best-effort: a failure must not hold up the termination."""
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
            running_at=get_current_datetime() - timedelta(minutes=1),
        )
        job.graceful_termination_attempts = 1
        job.remove_at = get_current_datetime() + timedelta(seconds=30)
        _lock_job(job)
        await session.commit()

        runner_client_mock.pull.side_effect = error
        with patch(
            "dstack._internal.server.background.pipeline_tasks.jobs_terminating._stop_container",
            new=AsyncMock(return_value=True),
        ) as stop_container:
            await worker.process(_job_to_pipeline_item(job))

        stop_container.assert_awaited_once()

        await session.refresh(job)
        # The job must not be left locked for the pipeline to trip over
        assert job.lock_owner is None
        assert job.lock_token is None

    async def test_terminates_gracefully_stopped_job_after_remove_at(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
        )
        job.graceful_termination_attempts = 1
        job.remove_at = get_current_datetime() - timedelta(minutes=1)
        _lock_job(job)
        await session.commit()

        with (
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.stop_runner",
                new=AsyncMock(),
            ) as stop_runner,
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating._stop_container",
                new=AsyncMock(return_value=True),
            ) as stop_container,
        ):
            await worker.process(_job_to_pipeline_item(job))

        stop_runner.assert_not_awaited()
        stop_container.assert_awaited_once()

        await session.refresh(job)
        await session.refresh(instance)
        assert job.status == JobStatus.TERMINATED
        assert job.graceful_termination_attempts == 1
        assert job.remove_at is not None
        assert job.instance_id is None
        assert job.lock_token is None
        assert job.lock_expires_at is None
        assert job.lock_owner is None
        assert instance.status == InstanceStatus.IDLE
        assert instance.lock_token is None
        assert instance.lock_expires_at is None
        assert instance.lock_owner is None

    async def test_terminates_job(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job_provisioning_data = get_job_provisioning_data(dockerized=True)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            submitted_at=datetime(2023, 1, 2, 5, 12, 30, 5, tzinfo=timezone.utc),
            job_provisioning_data=job_provisioning_data,
            instance=instance,
        )
        _lock_job(job)
        await session.commit()

        with (
            patch(
                "dstack._internal.server.services.ssh_connections.connection.SSHTunnel"
            ) as SSHTunnelMock,
            patch(
                "dstack._internal.server.services.runner.client.ShimClient.from_address"
            ) as ShimClientMock,
        ):
            shim_client_mock = ShimClientMock.return_value
            await worker.process(_job_to_pipeline_item(job))
            SSHTunnelMock.assert_called_once()
            shim_client_mock.healthcheck.assert_called_once()

        await session.refresh(job)
        await session.refresh(instance)
        assert job.status == JobStatus.TERMINATED
        assert job.lock_token is None
        assert job.lock_expires_at is None
        assert instance.lock_token is None
        assert instance.lock_owner is None

        events = await list_events(session)
        assert any(
            event.message == "Job status changed TERMINATING -> TERMINATED" for event in events
        )

    async def test_detaches_job_volumes(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        volume = await create_volume(
            session=session,
            project=project,
            user=user,
            status=VolumeStatus.ACTIVE,
            backend=BackendType.AWS,
            volume_provisioning_data=get_volume_provisioning_data(),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
            volumes=[volume],
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job_provisioning_data = get_job_provisioning_data(dockerized=False)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            submitted_at=datetime(2023, 1, 2, 5, 12, 30, 5, tzinfo=timezone.utc),
            job_provisioning_data=job_provisioning_data,
            instance=instance,
        )
        _lock_job(job)
        await session.commit()

        backend_mock = Mock()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backend_by_type",
            mock_lease(backend_mock),
        ) as m:
            backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
            backend_mock.compute.return_value.is_volume_detached.return_value = True
            await worker.process(_job_to_pipeline_item(job))
            m.assert_called_once()
            backend_mock.compute.return_value.detach_volume.assert_called_once()
            backend_mock.compute.return_value.is_volume_detached.assert_called_once()

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATED
        await session.refresh(volume)
        assert volume.last_job_processed_at is not None

    async def test_force_detaches_job_volumes(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        volume = await create_volume(
            session=session,
            project=project,
            user=user,
            status=VolumeStatus.ACTIVE,
            backend=BackendType.AWS,
            volume_provisioning_data=get_volume_provisioning_data(),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
            volumes=[volume],
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job_provisioning_data = get_job_provisioning_data(dockerized=False)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            submitted_at=datetime(2023, 1, 2, 5, 12, 30, 5, tzinfo=timezone.utc),
            job_provisioning_data=job_provisioning_data,
            instance=instance,
        )
        _lock_job(job)
        await session.commit()

        backend_mock = Mock()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backend_by_type",
            mock_lease(backend_mock),
        ):
            backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
            backend_mock.compute.return_value.is_volume_detached.return_value = False
            await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        res = await session.execute(select(JobModel).options(joinedload(JobModel.instance)))
        job = res.unique().scalar_one()
        assert job.status == JobStatus.TERMINATING
        assert job.instance is None
        assert job.volumes_detached_at is not None

        _lock_job(job)
        await session.commit()
        backend_mock = Mock()
        with (
            patch(
                "dstack._internal.server.services.backends.cache.lease_project_backend_by_type",
                mock_lease(backend_mock),
            ),
            patch(
                "dstack._internal.server.background.pipeline_tasks.jobs_terminating.get_current_datetime"
            ) as datetime_mock,
        ):
            datetime_mock.return_value = job.volumes_detached_at.replace(
                tzinfo=timezone.utc
            ) + timedelta(minutes=30)
            backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
            backend_mock.compute.return_value.is_volume_detached.return_value = False
            await worker.process(_job_to_pipeline_item(job))
            backend_mock.compute.return_value.detach_volume.assert_called_once()
            detach_kwargs = backend_mock.compute.return_value.detach_volume.call_args.kwargs
            assert detach_kwargs["force"] is True
            assert detach_kwargs["volume"].id == volume.id
            assert (
                detach_kwargs["provisioning_data"].instance_id == job_provisioning_data.instance_id
            )
            backend_mock.compute.return_value.is_volume_detached.assert_called_once()

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING

        _lock_job(job)
        await session.commit()
        backend_mock = Mock()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backend_by_type",
            mock_lease(backend_mock),
        ):
            backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
            backend_mock.compute.return_value.is_volume_detached.return_value = True
            await worker.process(_job_to_pipeline_item(job))
            backend_mock.compute.return_value.is_volume_detached.assert_called_once()

        await session.refresh(job)
        await session.refresh(instance, ["volume_attachments"])
        res = await session.execute(
            select(InstanceModel)
            .where(InstanceModel.id == instance.id)
            .options(joinedload(InstanceModel.volume_attachments))
            .execution_options(populate_existing=True)
        )
        instance = res.unique().scalar_one()
        assert job.status == JobStatus.TERMINATED
        assert len(instance.volume_attachments) == 0
        detach_events = [
            e for e in await list_events(session) if e.message == "Volume detached from instance"
        ]
        assert len(detach_events) == 1
        assert {(t.entity_type, t.entity_id) for t in detach_events[0].targets} == {
            (EventTargetType.VOLUME, volume.id),
            (EventTargetType.INSTANCE, instance.id),
            (EventTargetType.JOB, job.id),
        }

    @pytest.mark.parametrize("assigned_by_older_server", [False, True])
    async def test_terminates_job_on_shared_instance(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        assigned_by_older_server: bool,
    ):
        project = await create_project(session)
        user = await create_user(session)
        repo = await create_repo(session=session, project_id=project.id)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
            total_blocks=4,
            busy_blocks=3,
        )
        run = await create_run(session=session, project=project, repo=repo, user=user)
        if assigned_by_older_server:
            # Older servers stored the job's blocks only in the offer
            shared_offer = get_instance_offer_with_availability(blocks=2, total_blocks=4)
            jrd = get_job_runtime_data(offer=shared_offer)
        else:
            jrd = get_job_runtime_data(blocks=2, total_blocks=4)
        job = await create_job(
            session=session,
            run=run,
            instance_assigned=True,
            instance=instance,
            job_runtime_data=jrd,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
        )
        _lock_job(job)
        await session.commit()

        await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        await session.refresh(instance)
        res = await session.execute(select(JobModel).options(joinedload(JobModel.instance)))
        job = res.unique().scalar_one()
        assert job.status == JobStatus.TERMINATED
        assert job.instance_assigned
        assert job.instance is None
        assert instance.busy_blocks == 1

    async def test_releases_blocks_once_if_backend_not_available(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session)
        user = await create_user(session)
        repo = await create_repo(session=session, project_id=project.id)
        volume = await create_volume(
            session=session,
            project=project,
            user=user,
            status=VolumeStatus.ACTIVE,
            backend=BackendType.AWS,
            volume_provisioning_data=get_volume_provisioning_data(),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
            total_blocks=8,
            busy_blocks=2,
            volumes=[volume],
        )
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            instance_assigned=True,
            instance=instance,
            job_provisioning_data=get_job_provisioning_data(dockerized=False),
            job_runtime_data=get_job_runtime_data(
                offer=get_instance_offer_with_availability(blocks=2, total_blocks=8),
                volume_names=[volume.name],
            ),
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
        )

        async def process(backend: Optional[Mock]):
            _lock_job(job)
            await session.commit()
            with patch(
                "dstack._internal.server.services.backends.cache.lease_project_backend_by_type",
                mock_lease(backend),
            ):
                await worker.process(_job_to_pipeline_item(job))
            await session.refresh(job)
            await session.refresh(instance)

        for _ in range(2):
            await process(backend=None)
            assert job.status == JobStatus.TERMINATING
            assert job.instance_id is None
            assert instance.busy_blocks == 0

        # The volume is still detached once the backend is available again
        backend_mock = Mock()
        backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
        backend_mock.compute.return_value.is_volume_detached.return_value = True
        await process(backend=backend_mock)
        backend_mock.compute.return_value.detach_volume.assert_called_once()
        assert job.status == JobStatus.TERMINATED
        assert instance.busy_blocks == 0
        unassign_events = [
            e
            for e in await list_events(session)
            if e.message.startswith("Job unassigned from instance")
        ]
        assert len(unassign_events) == 1

    async def test_detaches_job_volumes_on_shared_instance(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        volume_conf_1 = get_volume_configuration(name="vol-1")
        volume_1 = await create_volume(
            session=session,
            project=project,
            user=user,
            status=VolumeStatus.ACTIVE,
            backend=BackendType.AWS,
            configuration=volume_conf_1,
            volume_provisioning_data=get_volume_provisioning_data(),
        )
        volume_conf_2 = get_volume_configuration(name="vol-2")
        volume_2 = await create_volume(
            session=session,
            project=project,
            user=user,
            status=VolumeStatus.ACTIVE,
            backend=BackendType.AWS,
            configuration=volume_conf_2,
            volume_provisioning_data=get_volume_provisioning_data(),
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
            volumes=[volume_1, volume_2],
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job_provisioning_data = get_job_provisioning_data(dockerized=False)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            submitted_at=datetime(2023, 1, 2, 5, 12, 30, 5, tzinfo=timezone.utc),
            job_provisioning_data=job_provisioning_data,
            job_runtime_data=get_job_runtime_data(volume_names=["vol-1"]),
            instance=instance,
        )
        _lock_job(job)
        await session.commit()

        backend_mock = Mock()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backend_by_type",
            mock_lease(backend_mock),
        ):
            backend_mock.compute.return_value = Mock(spec=ComputeMockSpec)
            backend_mock.compute.return_value.is_volume_detached.return_value = True

            await worker.process(_job_to_pipeline_item(job))

            backend_mock.compute.return_value.detach_volume.assert_called_once()
            backend_mock.compute.return_value.is_volume_detached.assert_called_once()

        await session.refresh(job)
        await session.refresh(instance)
        res = await session.execute(
            select(InstanceModel).options(
                joinedload(InstanceModel.volume_attachments).joinedload(
                    VolumeAttachmentModel.volume
                )
            )
        )
        instance = res.unique().scalar_one()
        assert job.status == JobStatus.TERMINATED
        assert len(instance.volume_attachments) == 1
        assert instance.volume_attachments[0].volume == volume_2
        detach_events = [
            e for e in await list_events(session) if e.message == "Volume detached from instance"
        ]
        assert len(detach_events) == 1
        assert (EventTargetType.VOLUME, volume_1.id) in {
            (t.entity_type, t.entity_id) for t in detach_events[0].targets
        }

    @pytest.mark.parametrize("error", [ComputeError("throttled"), RuntimeError("timeout")])
    async def test_retries_failed_volume_detach_request(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker, error: Exception
    ):
        job, instance = await _create_terminating_job_with_volumes(session, ["vol-1"])
        compute_mock = Mock(spec=ComputeMockSpec)
        compute_mock.is_volume_detached.return_value = False
        compute_mock.detach_volume.side_effect = error

        for attempt in range(1, 4):
            await _process_job_with_compute(session, worker, job, compute_mock)
            assert job.status == JobStatus.TERMINATING
            assert await _get_attached_volume_names(session) == ["vol-1"]
            assert await _count_volume_detached_events(session) == 0
            assert compute_mock.detach_volume.call_count == attempt
        assert all(not c.kwargs["force"] for c in compute_mock.detach_volume.call_args_list)
        await session.refresh(instance)
        assert instance.status == InstanceStatus.IDLE
        assert instance.busy_blocks == 0

        compute_mock.is_volume_detached.return_value = True
        await _process_job_with_compute(session, worker, job, compute_mock)
        assert job.status == JobStatus.TERMINATED
        assert compute_mock.detach_volume.call_count == 3
        assert await _get_attached_volume_names(session) == []
        assert await _count_volume_detached_events(session) == 1

    @pytest.mark.parametrize("error", [ComputeError("throttled"), RuntimeError("timeout")])
    async def test_does_not_detach_volume_if_status_check_fails(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker, error: Exception
    ):
        job, _ = await _create_terminating_job_with_volumes(
            session, ["vol-1"], termination_reason=JobTerminationReason.ABORTED_BY_USER
        )
        # Long enough ago to force detach the volume if it is known to be attached
        job.volumes_detached_at = get_current_datetime() - timedelta(minutes=2)
        compute_mock = Mock(spec=ComputeMockSpec)
        compute_mock.is_volume_detached.side_effect = error

        await _process_job_with_compute(session, worker, job, compute_mock)

        compute_mock.is_volume_detached.assert_called_once()
        compute_mock.detach_volume.assert_not_called()
        assert job.status == JobStatus.TERMINATING
        assert await _get_attached_volume_names(session) == ["vol-1"]
        assert await _count_volume_detached_events(session) == 0

    async def test_retries_only_volumes_that_are_still_attached(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        job, _ = await _create_terminating_job_with_volumes(session, ["vol-1", "vol-2"])
        attached = {"vol-1", "vol-2"}
        requested = []

        def detach_volume(volume, provisioning_data, force):
            requested.append(volume.name)
            if volume.name == "vol-2":
                raise ComputeError("throttled")

        compute_mock = Mock(spec=ComputeMockSpec)
        compute_mock.detach_volume.side_effect = detach_volume
        compute_mock.is_volume_detached.side_effect = lambda volume, provisioning_data: (
            volume.name not in attached
        )

        # vol-1 is detaching, the request for vol-2 is rejected
        await _process_job_with_compute(session, worker, job, compute_mock)
        assert sorted(requested) == ["vol-1", "vol-2"]
        assert sorted(await _get_attached_volume_names(session)) == ["vol-1", "vol-2"]

        attached.remove("vol-1")
        requested.clear()
        await _process_job_with_compute(session, worker, job, compute_mock)
        assert job.status == JobStatus.TERMINATING
        assert requested == ["vol-2"]
        assert await _get_attached_volume_names(session) == ["vol-2"]
        last_used = await _get_volumes_last_job_processed_at(session)

        requested.clear()
        await _process_job_with_compute(session, worker, job, compute_mock)
        assert job.status == JobStatus.TERMINATING
        assert requested == ["vol-2"]
        # Only the attached volume is still in use. The other one can be idle.
        new_last_used = await _get_volumes_last_job_processed_at(session)
        assert new_last_used["vol-1"] == last_used["vol-1"]
        assert new_last_used["vol-2"] != last_used["vol-2"]

        attached.clear()
        await _process_job_with_compute(session, worker, job, compute_mock)
        assert job.status == JobStatus.TERMINATED
        assert await _get_attached_volume_names(session) == []
        assert await _count_volume_detached_events(session) == 2

    async def test_ignores_volume_that_replaced_detached_volume(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        job, _ = await _create_terminating_job_with_volumes(session, ["vol-1", "vol-2"])
        attached = {"vol-2"}
        compute_mock = Mock(spec=ComputeMockSpec)
        compute_mock.is_volume_detached.side_effect = lambda volume, provisioning_data: (
            volume.name not in attached
        )
        await _process_job_with_compute(session, worker, job, compute_mock)
        assert await _get_attached_volume_names(session) == ["vol-2"]

        res = await session.execute(
            select(VolumeModel)
            .where(VolumeModel.name == "vol-1")
            .options(joinedload(VolumeModel.project), joinedload(VolumeModel.user))
        )
        old_volume = res.unique().scalar_one()
        old_volume.deleted = True
        new_volume = await create_volume(
            session=session,
            project=old_volume.project,
            user=old_volume.user,
            status=VolumeStatus.ACTIVE,
            backend=BackendType.GCP,
            configuration=get_volume_configuration(name="vol-1", backend=BackendType.GCP),
            volume_provisioning_data=get_volume_provisioning_data(volume_id="new-vol-1"),
        )

        attached = {"vol-1"}
        compute_mock.reset_mock()
        await _process_job_with_compute(session, worker, job, compute_mock)
        assert job.status == JobStatus.TERMINATED
        checked = [c.kwargs["volume"].id for c in compute_mock.is_volume_detached.call_args_list]
        assert new_volume.id not in checked
        assert await _get_attached_volume_names(session) == []

    async def test_instance_can_be_processed_while_volume_is_not_detached(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        job, instance = await _create_terminating_job_with_volumes(session, ["vol-1"])
        compute_mock = Mock(spec=ComputeMockSpec)
        compute_mock.is_volume_detached.return_value = False
        await _process_job_with_compute(session, worker, job, compute_mock)
        await session.refresh(instance)
        assert instance.status == InstanceStatus.IDLE
        instance.last_processed_at = get_current_datetime() - timedelta(minutes=1)
        await session.commit()

        await _process_job_with_compute(session, worker, job, compute_mock)
        assert job.status == JobStatus.TERMINATING

        instance_fetcher = InstanceFetcher(
            queue=asyncio.Queue(),
            queue_desired_minsize=1,
            min_processing_interval=timedelta(seconds=7),
            lock_timeout=timedelta(seconds=30),
            heartbeater=Mock(),
        )
        assert [item.id for item in await instance_fetcher.fetch(limit=10)] == [instance.id]

    async def test_retries_failed_aws_volume_detach(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        job, _ = await _create_terminating_job_with_volumes(session, ["vol-1"])
        ec2_client = boto3.client(
            "ec2", region_name="us-east-1", aws_access_key_id="a", aws_secret_access_key="s"
        )
        compute = _create_aws_compute(ec2_client)
        soft_detach = {
            "VolumeId": "vol-1",
            "InstanceId": "instance_id",
            "Device": "/dev/sdf",
            "Force": False,
        }

        def volume_response(*attachment_states: str) -> dict:
            attachments = [{"InstanceId": "instance_id", "State": s} for s in attachment_states]
            return {"Volumes": [{"Attachments": attachments}]}

        with Stubber(ec2_client) as stubber:
            stubber.add_client_error(
                "detach_volume", "RequestLimitExceeded", expected_params=soft_detach
            )
            await _process_job_with_compute(session, worker, job, compute)
            assert job.status == JobStatus.TERMINATING

            stubber.add_response("describe_volumes", volume_response("attached"))
            stubber.add_response("detach_volume", {}, soft_detach)
            await _process_job_with_compute(session, worker, job, compute)
            assert job.status == JobStatus.TERMINATING

            stubber.add_response("describe_volumes", volume_response("detaching"))
            stubber.add_client_error("detach_volume", "IncorrectState")
            await _process_job_with_compute(session, worker, job, compute)
            assert job.status == JobStatus.TERMINATING
            assert await _get_attached_volume_names(session) == ["vol-1"]

            stubber.add_response("describe_volumes", volume_response())
            await _process_job_with_compute(session, worker, job, compute)
            stubber.assert_no_pending_responses()
        assert job.status == JobStatus.TERMINATED
        assert await _get_attached_volume_names(session) == []

    @pytest.mark.parametrize("state", ["detaching", "busy"])
    async def test_force_detaches_aws_volume_only_after_soft_detach_is_accepted(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker, state: str
    ):
        job, _ = await _create_terminating_job_with_volumes(session, ["vol-1"])
        ec2_client = _FakeEC2Client({"vol-1": "attached"})
        compute = _create_aws_compute(ec2_client)
        ec2_client.rejected = {"vol-1"}
        await _process_job_with_compute(session, worker, job, compute)
        assert ec2_client.pop_requests() == [("vol-1", False)]

        # AWS is available again after the force detach deadline
        ec2_client.rejected = set()
        now = get_current_datetime() + timedelta(minutes=10)
        await _process_job_with_compute(session, worker, job, compute, now=now)
        assert ec2_client.pop_requests() == [("vol-1", False)]

        ec2_client.states["vol-1"] = state
        await _process_job_with_compute(session, worker, job, compute, now=now)
        assert ec2_client.pop_requests() == [("vol-1", True)]
        assert job.status == JobStatus.TERMINATING

    async def test_does_not_force_detach_aws_volume_if_attachment_is_not_seen(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        job, _ = await _create_terminating_job_with_volumes(session, ["vol-1"])
        ec2_client = _FakeEC2Client({"vol-1": "attached"})
        compute = _create_aws_compute(ec2_client)
        ec2_client.rejected = {"vol-1"}
        await _process_job_with_compute(session, worker, job, compute)
        assert ec2_client.pop_requests() == [("vol-1", False)]

        # The worker still sees the attachment, but the next read does not return it
        ec2_client.rejected = set()
        seen = ec2_client.describe_volumes(["vol-1"])
        describe_volumes = Mock(side_effect=[seen, {"Volumes": [{"Attachments": []}]}])
        now = get_current_datetime() + timedelta(minutes=10)
        with patch.object(ec2_client, "describe_volumes", describe_volumes):
            await _process_job_with_compute(session, worker, job, compute, now=now)
        assert describe_volumes.call_count == 2
        assert ec2_client.pop_requests() == [("vol-1", False)]
        assert job.status == JobStatus.TERMINATING

    async def test_force_detaches_aws_volume_stuck_in_attaching(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        job, _ = await _create_terminating_job_with_volumes(session, ["vol-1"])
        ec2_client = _FakeEC2Client({"vol-1": "attaching"})
        compute = _create_aws_compute(ec2_client)
        await _process_job_with_compute(session, worker, job, compute)
        assert ec2_client.pop_requests() == [("vol-1", False)]
        assert job.status == JobStatus.TERMINATING

        now = get_current_datetime() + timedelta(minutes=10)
        await _process_job_with_compute(session, worker, job, compute, now=now)
        assert ec2_client.pop_requests() == [("vol-1", True)]
        assert job.status == JobStatus.TERMINATING
        assert await _get_attached_volume_names(session) == ["vol-1"]

        ec2_client.states["vol-1"] = "detached"
        await _process_job_with_compute(session, worker, job, compute, now=now)
        assert job.status == JobStatus.TERMINATED
        assert await _get_attached_volume_names(session) == []

    async def test_force_detaches_aws_volume_while_other_volume_fails(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        job, _ = await _create_terminating_job_with_volumes(session, ["vol-1", "vol-2"])
        ec2_client = _FakeEC2Client({"vol-1": "detaching", "vol-2": "attached"})
        compute = _create_aws_compute(ec2_client)
        ec2_client.rejected = {"vol-2"}
        await _process_job_with_compute(session, worker, job, compute)
        first_attempt_at = job.volumes_detached_at

        now = get_current_datetime()
        for minutes, force in [(1, False), (4, False), (10, True)]:
            ec2_client.requests.clear()
            await _process_job_with_compute(
                session, worker, job, compute, now=now + timedelta(minutes=minutes)
            )
            assert ec2_client.pop_requests() == [("vol-1", force), ("vol-2", False)]
        assert job.volumes_detached_at == first_attempt_at
        assert job.status == JobStatus.TERMINATING

    async def test_retries_failed_aws_volume_force_detach(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        job, _ = await _create_terminating_job_with_volumes(session, ["vol-1"])
        ec2_client = _FakeEC2Client({"vol-1": "detaching"})
        compute = _create_aws_compute(ec2_client)
        await _process_job_with_compute(session, worker, job, compute)
        assert ec2_client.pop_requests() == [("vol-1", False)]

        now = get_current_datetime() + timedelta(minutes=10)
        ec2_client.rejected = {"vol-1"}
        await _process_job_with_compute(session, worker, job, compute, now=now)
        assert ec2_client.pop_requests() == [("vol-1", True)]

        ec2_client.rejected = set()
        await _process_job_with_compute(
            session, worker, job, compute, now=now + timedelta(seconds=4)
        )
        assert ec2_client.pop_requests() == [("vol-1", True)]

    @pytest.mark.parametrize(
        ("error", "still_attached", "requests"),
        [
            pytest.param(ServiceUnavailable("unavailable"), True, 2, id="request-rejected"),
            pytest.param(TimeoutError(), False, 1, id="detached-after-timeout"),
        ],
    )
    async def test_retries_failed_gcp_volume_detach(
        self,
        test_db,
        session: AsyncSession,
        worker: JobTerminatingWorker,
        monkeypatch: pytest.MonkeyPatch,
        error: Exception,
        still_attached: bool,
        requests: int,
    ):
        job, _ = await _create_terminating_job_with_volumes(
            session, ["vol-1"], backend=BackendType.GCP
        )
        monkeypatch.setattr(
            "dstack._internal.core.backends.gcp.auth.authenticate",
            Mock(return_value=(AnonymousCredentials(), None)),
        )
        compute = GCPCompute(GCPConfig(project_id="p", regions=[], creds=GCPDefaultCreds()))
        compute.instances_client = Mock()
        disk = compute_v1.AttachedDisk(
            source="https://www.googleapis.com/compute/v1/projects/p/zones/us-central1-a/disks/vol-1"
        )
        compute.instances_client.get.return_value = compute_v1.Instance(disks=[disk])

        compute.instances_client.detach_disk.side_effect = error
        await _process_job_with_compute(session, worker, job, compute)
        assert job.status == JobStatus.TERMINATING
        assert await _get_attached_volume_names(session) == ["vol-1"]

        compute.instances_client.detach_disk.side_effect = None
        compute.instances_client.detach_disk.return_value.error_code = None
        if still_attached:
            await _process_job_with_compute(session, worker, job, compute)
            assert job.status == JobStatus.TERMINATING
            assert await _get_attached_volume_names(session) == ["vol-1"]

        compute.instances_client.get.return_value = compute_v1.Instance(disks=[])
        await _process_job_with_compute(session, worker, job, compute)
        assert job.status == JobStatus.TERMINATED
        assert await _get_attached_volume_names(session) == []
        assert compute.instances_client.detach_disk.call_count == requests

    async def test_resets_job_for_retry_if_related_instance_is_locked(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        instance.lock_owner = "OtherPipeline"
        instance.lock_token = uuid.uuid4()
        instance.lock_expires_at = get_current_datetime() + timedelta(minutes=1)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            instance=instance,
        )
        _lock_job(job)
        last_processed_before = job.last_processed_at
        await session.commit()

        await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        assert job.lock_token is None
        assert job.lock_expires_at is None
        assert job.lock_owner == JobTerminatingPipeline.__name__
        assert job.last_processed_at > last_processed_before

    async def test_resets_job_for_retry_if_related_instance_is_locked_by_another_job(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        other_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            instance=instance,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            instance=instance,
        )
        instance.lock_owner = _get_related_instance_lock_owner(other_job.id)
        instance.lock_token = uuid.uuid4()
        instance.lock_expires_at = get_current_datetime() - timedelta(minutes=1)
        _lock_job(job)
        last_processed_before = job.last_processed_at
        await session.commit()

        await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        await session.refresh(instance)
        assert job.lock_token is None
        assert job.lock_expires_at is None
        assert job.lock_owner == JobTerminatingPipeline.__name__
        assert job.last_processed_at > last_processed_before
        assert instance.lock_owner == _get_related_instance_lock_owner(other_job.id)

    async def test_finishes_job_when_used_instance_is_not_set(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
        )
        _lock_job(job)
        await session.commit()

        await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATED
        assert job.lock_token is None
        assert job.lock_expires_at is None

    async def test_terminates_job_with_placeholder_instance(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        placeholder = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.PENDING,
            provisioning_job_id=uuid.uuid4(),
            offer=None,
            job_provisioning_data=None,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            instance=placeholder,
        )
        _lock_job(job)
        await session.commit()

        # No mocks needed — placeholder has no VM, no SSH, no container
        await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATED
        assert job.instance_id is None
        assert job.used_instance_id == placeholder.id
        # The placeholder never provisioned anything, so it is deleted, not terminated
        res = await session.execute(
            select(InstanceModel.id).where(InstanceModel.id == placeholder.id)
        )
        assert res.scalar_one_or_none() is None

    async def test_retries_detaching_when_used_instance_is_missing(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
        )
        job.instance_id = None
        job.used_instance_id = uuid.uuid4()
        job.volumes_detached_at = get_current_datetime()
        _lock_job(job)
        last_processed_before = job.last_processed_at
        await session.commit()

        await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.lock_token is None
        assert job.lock_expires_at is None
        assert job.lock_owner == JobTerminatingPipeline.__name__
        assert job.last_processed_at > last_processed_before

    async def test_retries_terminating_when_used_instance_is_missing(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
        )
        job.used_instance_id = uuid.uuid4()
        _lock_job(job)
        last_processed_before = job.last_processed_at
        await session.commit()

        await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.lock_token is None
        assert job.lock_expires_at is None
        assert job.lock_owner == JobTerminatingPipeline.__name__
        assert job.last_processed_at > last_processed_before

    async def test_keeps_related_instance_locked_on_processing_exception(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            job_provisioning_data=get_job_provisioning_data(dockerized=True),
            instance=instance,
        )
        _lock_job(job)
        job_lock_token = job.lock_token
        await session.commit()

        with patch(
            "dstack._internal.server.background.pipeline_tasks.jobs_terminating._process_terminating_job",
            side_effect=RuntimeError("boom"),
        ):
            with pytest.raises(RuntimeError, match="boom"):
                await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        await session.refresh(instance)
        assert job.lock_token == job_lock_token
        assert job.lock_owner == JobTerminatingPipeline.__name__
        assert instance.lock_token == job_lock_token
        assert instance.lock_owner == _get_related_instance_lock_owner(job.id)

    async def test_stops_job_gracefully_without_provisioning_data_hostname(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        # Regression test for https://github.com/dstackai/dstack/issues/3950.
        # Stopping a job that is still provisioning (no hostname/ssh_port yet) must not raise
        # when the graceful stop tries to open an SSH tunnel to the runner.
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        jpd = get_job_provisioning_data(dockerized=True)
        jpd.hostname = None
        jpd.ssh_port = None
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            job_provisioning_data=jpd,
            instance=instance,
        )
        job.graceful_termination_attempts = 0
        _lock_job(job)
        await session.commit()

        await worker.process(_job_to_pipeline_item(job))

        await session.refresh(job)
        assert job.status == JobStatus.TERMINATING
        assert job.graceful_termination_attempts == 1
        assert job.remove_at is not None
        assert job.instance_id == instance.id

    async def test_terminates_job_without_provisioning_data_hostname(
        self, test_db, session: AsyncSession, worker: JobTerminatingWorker
    ):
        # Regression test for https://github.com/dstackai/dstack/issues/3950.
        # The container stop is skipped (and must not raise) when the job has no hostname/ssh_port.
        # Dangling containers are cleared later on instance checks by `remove_dangling_tasks_from_instance()`.
        project = await create_project(session=session)
        user = await create_user(session=session)
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        jpd = get_job_provisioning_data(dockerized=True)
        jpd.hostname = None
        jpd.ssh_port = None
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.TERMINATING,
            termination_reason=JobTerminationReason.TERMINATED_BY_USER,
            job_provisioning_data=jpd,
            instance=instance,
        )
        job.graceful_termination_attempts = 1
        job.remove_at = get_current_datetime() - timedelta(minutes=1)
        _lock_job(job)
        await session.commit()

        with patch(
            "dstack._internal.server.background.pipeline_tasks.jobs_terminating._stop_container",
            new=AsyncMock(return_value=True),
        ) as stop_container:
            await worker.process(_job_to_pipeline_item(job))

        stop_container.assert_not_awaited()

        await session.refresh(job)
        await session.refresh(instance)
        assert job.status == JobStatus.TERMINATED
        assert job.instance_id is None
        assert instance.status == InstanceStatus.IDLE
