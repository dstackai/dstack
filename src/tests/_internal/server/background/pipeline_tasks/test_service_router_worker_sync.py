import asyncio
import logging
import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.errors import SSHError
from dstack._internal.core.models.configurations import parse_run_configuration
from dstack._internal.core.models.runs import JobStatus, RunStatus
from dstack._internal.server.background.pipeline_tasks.service_router_worker_sync import (
    ServiceRouterWorkerSyncFetcher,
    ServiceRouterWorkerSyncPipeline,
    ServiceRouterWorkerSyncPipelineItem,
    ServiceRouterWorkerSyncWorker,
)
from dstack._internal.server.models import (
    JobModel,
    RunModel,
    ServiceRouterWorkerSyncModel,
)
from dstack._internal.server.services.services.router_worker_sync import dynamo, smg
from dstack._internal.server.testing.common import (
    create_instance,
    create_job,
    create_project,
    create_readiness_gate,
    create_repo,
    create_run,
    create_user,
    get_run_spec,
    list_events,
)
from dstack._internal.server.testing.common import (
    get_job_provisioning_data as make_job_provisioning_data,
)
from dstack._internal.utils.common import get_current_datetime


def _router_service_run_spec(repo_id: str, run_name: str = "test-run"):
    conf = parse_run_configuration(
        {
            "type": "service",
            "port": 8000,
            "gateway": False,
            "replicas": [
                {
                    "name": "router",
                    "count": 1,
                    "commands": ["smg launch"],
                    "router": {"type": "smg"},
                },
                {"name": "worker", "count": 2, "commands": ["worker"]},
            ],
        }
    )
    return get_run_spec(repo_id=repo_id, run_name=run_name, configuration=conf)


def _dynamo_service_run_spec(repo_id: str, *, worker_marked: bool = True):
    worker_group: dict = {"name": "worker", "count": 2, "commands": ["worker"]}
    if worker_marked:
        worker_group["worker"] = True
    conf = parse_run_configuration(
        {
            "type": "service",
            "port": 8000,
            "gateway": False,
            "replicas": [
                {
                    "name": "router",
                    "count": 1,
                    "commands": ["python -m dynamo.frontend"],
                    "router": {"type": "dynamo"},
                },
                {"name": "etcd", "count": 1, "commands": ["etcd"]},
                worker_group,
            ],
        }
    )
    return get_run_spec(repo_id=repo_id, run_name="test-run", configuration=conf)


async def _add_service_router_worker_sync_row(
    session: AsyncSession,
    run_id: uuid.UUID,
    *,
    deleted: bool = False,
    created_at=None,
    last_processed_at=None,
) -> ServiceRouterWorkerSyncModel:
    now = get_current_datetime()
    if created_at is None:
        created_at = now
    if last_processed_at is None:
        last_processed_at = now
    row = ServiceRouterWorkerSyncModel(
        id=uuid.uuid4(),
        run_id=run_id,
        deleted=deleted,
        created_at=created_at,
        last_processed_at=last_processed_at,
    )
    session.add(row)
    await session.commit()
    return row


def _sync_row_to_pipeline_item(
    sync_row: ServiceRouterWorkerSyncModel,
) -> ServiceRouterWorkerSyncPipelineItem:
    assert sync_row.lock_token is not None
    assert sync_row.lock_expires_at is not None
    return ServiceRouterWorkerSyncPipelineItem(
        __tablename__=ServiceRouterWorkerSyncModel.__tablename__,
        id=sync_row.id,
        lock_token=sync_row.lock_token,
        lock_expires_at=sync_row.lock_expires_at,
        prev_lock_expired=False,
        run_id=sync_row.run_id,
    )


@pytest.fixture
def fetcher() -> ServiceRouterWorkerSyncFetcher:
    return ServiceRouterWorkerSyncFetcher(
        queue=asyncio.Queue(),
        queue_desired_minsize=1,
        min_processing_interval=timedelta(seconds=5),
        lock_timeout=timedelta(seconds=25),
        heartbeater=Mock(),
    )


@pytest.fixture
def worker() -> ServiceRouterWorkerSyncWorker:
    return ServiceRouterWorkerSyncWorker(queue=Mock(), heartbeater=Mock(), pipeline_hinter=Mock())


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestServiceRouterWorkerSyncFetcher:
    async def test_fetch_selects_eligible_sync_rows_and_sets_lock_fields(
        self, test_db, session: AsyncSession, fetcher: ServiceRouterWorkerSyncFetcher
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        now = get_current_datetime()
        stale = now - timedelta(minutes=1)

        # Case 1: eligible row
        # This row should be fetched.
        running = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="running",
            status=RunStatus.RUNNING,
            submitted_at=stale,
            last_processed_at=stale,
            run_spec=_router_service_run_spec(repo.name, "running"),
        )
        eligible = await _add_service_router_worker_sync_row(
            session,
            running.id,
            created_at=stale,
            last_processed_at=stale,
        )
        # Case 2: run is submitted.
        # This row should not be fetched because the fetcher only wants RUNNING runs.
        submitted = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="submitted",
            status=RunStatus.SUBMITTED,
            submitted_at=stale,
            last_processed_at=stale,
            run_spec=_router_service_run_spec(repo.name, "submitted"),
        )
        sync_submitted = await _add_service_router_worker_sync_row(
            session,
            submitted.id,
            created_at=stale,
            last_processed_at=stale,
        )
        # Case 3: sync row processed too recently.
        # This row should not be fetched because it is too recent.
        too_recent = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="too-recent",
            status=RunStatus.RUNNING,
            submitted_at=stale,
            last_processed_at=now,
            run_spec=_router_service_run_spec(repo.name, "too-recent"),
        )
        created_earlier = now - timedelta(days=1)
        sync_too_recent = await _add_service_router_worker_sync_row(
            session,
            too_recent.id,
            created_at=created_earlier,
            last_processed_at=now,
        )
        # Case 4: sync row already marked deleted.
        # This row should not be fetched.
        deleted_sync_run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="deleted-sync",
            status=RunStatus.RUNNING,
            submitted_at=stale,
            last_processed_at=stale,
            run_spec=_router_service_run_spec(repo.name, "deleted-sync"),
        )
        sync_deleted = await _add_service_router_worker_sync_row(
            session,
            deleted_sync_run.id,
            created_at=stale,
            last_processed_at=stale,
            deleted=True,
        )
        # Case 5: sync row locked by another pipeline.
        # This row should not be fetched.
        locked = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="locked",
            status=RunStatus.RUNNING,
            submitted_at=stale,
            last_processed_at=stale,
            run_spec=_router_service_run_spec(repo.name, "locked"),
        )
        sync_locked = await _add_service_router_worker_sync_row(
            session,
            locked.id,
            created_at=stale,
            last_processed_at=stale,
        )
        sync_locked.lock_expires_at = now + timedelta(minutes=1)
        sync_locked.lock_token = uuid.uuid4()
        sync_locked.lock_owner = "OtherPipeline"
        await session.commit()

        items = await fetcher.fetch(limit=10)
        # Only case 1 should be fetched.
        assert {item.id for item in items} == {eligible.id}

        for row in [
            eligible,
            sync_submitted,
            sync_too_recent,
            sync_deleted,
            sync_locked,
        ]:
            await session.refresh(row)

        assert eligible.lock_owner == ServiceRouterWorkerSyncPipeline.__name__
        assert eligible.lock_expires_at is not None
        assert eligible.lock_token is not None

        assert sync_submitted.lock_owner is None
        assert sync_too_recent.lock_owner is None
        assert sync_deleted.lock_owner is None
        assert sync_locked.lock_owner == "OtherPipeline"

    # test_fetch_returns_oldest_sync_rows_first_up_to_limit answers: "When several rows are all
    # eligible, does SQL ORDER BY last_processed_at and LIMIT behave as intended?" That's ordering
    # + batch size, not eligibility.
    async def test_fetch_returns_oldest_sync_rows_first_up_to_limit(
        self, test_db, session: AsyncSession, fetcher: ServiceRouterWorkerSyncFetcher
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        now = get_current_datetime()
        spec = _router_service_run_spec(repo.name)

        oldest_run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="oldest",
            status=RunStatus.RUNNING,
            run_spec=spec,
            last_processed_at=now - timedelta(minutes=3),
        )
        oldest = await _add_service_router_worker_sync_row(
            session,
            oldest_run.id,
            last_processed_at=now - timedelta(minutes=3),
        )
        middle_run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="middle",
            status=RunStatus.RUNNING,
            run_spec=spec,
            last_processed_at=now - timedelta(minutes=2),
        )
        middle = await _add_service_router_worker_sync_row(
            session,
            middle_run.id,
            last_processed_at=now - timedelta(minutes=2),
        )
        newest_run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            run_name="newest",
            status=RunStatus.RUNNING,
            run_spec=spec,
            last_processed_at=now - timedelta(minutes=1),
        )
        newest = await _add_service_router_worker_sync_row(
            session,
            newest_run.id,
            last_processed_at=now - timedelta(minutes=1),
        )

        items = await fetcher.fetch(limit=2)

        assert [item.id for item in items] == [oldest.id, middle.id]

        await session.refresh(oldest)
        await session.refresh(middle)
        await session.refresh(newest)

        assert oldest.lock_owner == ServiceRouterWorkerSyncPipeline.__name__
        assert middle.lock_owner == ServiceRouterWorkerSyncPipeline.__name__
        assert newest.lock_owner is None


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestServiceRouterWorkerSyncWorker:
    async def test_process_skips_when_lock_token_changes(
        self,
        test_db,
        session: AsyncSession,
        worker: ServiceRouterWorkerSyncWorker,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=_router_service_run_spec(repo.name),
        )
        sync_row = await _add_service_router_worker_sync_row(session, run.id)
        sync_row.lock_token = uuid.uuid4()
        sync_row.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
        sync_row.lock_owner = ServiceRouterWorkerSyncPipeline.__name__
        await session.commit()

        item = _sync_row_to_pipeline_item(sync_row)
        new_token = uuid.uuid4()
        sync_row.lock_token = new_token
        await session.commit()

        await worker.process(item)
        await session.refresh(sync_row)

        assert sync_row.lock_token == new_token
        assert sync_row.lock_owner == ServiceRouterWorkerSyncPipeline.__name__

    async def test_marks_sync_row_deleted_when_run_not_running(
        self,
        test_db,
        session: AsyncSession,
        worker: ServiceRouterWorkerSyncWorker,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.DONE,
            run_spec=_router_service_run_spec(repo.name),
        )
        sync_row = await _add_service_router_worker_sync_row(session, run.id)
        sync_row.lock_token = uuid.uuid4()
        sync_row.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
        sync_row.lock_owner = ServiceRouterWorkerSyncPipeline.__name__
        await session.commit()

        await worker.process(_sync_row_to_pipeline_item(sync_row))
        await session.refresh(sync_row)

        assert sync_row.deleted is True
        assert sync_row.lock_token is None
        assert sync_row.lock_expires_at is None
        assert sync_row.lock_owner is None

    # This can happen when a run previously had a router replica group (so a sync row was created),
    # but later its configuration/run_spec is updated (e.g. re-apply) to remove the router group.
    @pytest.mark.parametrize("dynamo", [False, True], ids=["task", "dynamo-without-workers"])
    async def test_marks_sync_row_deleted_when_no_router_replica_group(
        self,
        test_db,
        session: AsyncSession,
        worker: ServiceRouterWorkerSyncWorker,
        dynamo: bool,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        if dynamo:
            # Dynamo runs are synced only if some group sets `worker`
            run_spec = _dynamo_service_run_spec(repo.name, worker_marked=False)
        else:
            run_spec = get_run_spec(repo_id=repo.name, run_name="task-run")
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=run_spec,
        )
        sync_row = await _add_service_router_worker_sync_row(session, run.id)
        sync_row.lock_token = uuid.uuid4()
        sync_row.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
        sync_row.lock_owner = ServiceRouterWorkerSyncPipeline.__name__
        await session.commit()

        await worker.process(_sync_row_to_pipeline_item(sync_row))
        await session.refresh(sync_row)

        assert sync_row.deleted is True
        assert sync_row.lock_token is None

    async def test_process_calls_sync_and_unlocks_on_success(
        self,
        test_db,
        session: AsyncSession,
        worker: ServiceRouterWorkerSyncWorker,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=_router_service_run_spec(repo.name),
        )
        sync_row = await _add_service_router_worker_sync_row(session, run.id)
        sync_row.lock_token = uuid.uuid4()
        sync_row.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
        sync_row.lock_owner = ServiceRouterWorkerSyncPipeline.__name__
        await session.commit()
        item = _sync_row_to_pipeline_item(sync_row)

        with patch.object(
            smg,
            "sync_workers",
            new_callable=AsyncMock,
        ) as sync_mock:
            await worker.process(item)

        sync_mock.assert_awaited_once()
        # `await_args` is Optional in stubs; assert for type-checkers.
        assert sync_mock.await_args is not None
        called_run = sync_mock.await_args.args[0]
        assert isinstance(called_run, RunModel)
        assert called_run.id == run.id

        await session.refresh(sync_row)
        assert sync_row.deleted is False
        assert sync_row.lock_token is None
        assert sync_row.lock_expires_at is None
        assert sync_row.lock_owner is None
        assert sync_row.last_processed_at is not None

    async def test_process_syncs_running_first_node_jobs_regardless_of_probes(
        self,
        test_db,
        session: AsyncSession,
        worker: ServiceRouterWorkerSyncWorker,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=_router_service_run_spec(repo.name),
        )
        instance = await create_instance(session=session, project=project)
        # The router's probes may depend on registered workers, so it must be synced before
        # they pass. Otherwise, neither the probes nor the sync could make progress.
        router_job = await create_job(
            session=session,
            run=run,
            instance=instance,
            status=JobStatus.RUNNING,
            ready=False,
            replica_group_name="router",
            job_provisioning_data=make_job_provisioning_data(),
        )
        worker_job = await create_job(
            session=session,
            run=run,
            instance=instance,
            status=JobStatus.RUNNING,
            ready=False,
            replica_num=1,
            replica_group_name="worker",
            job_provisioning_data=make_job_provisioning_data(),
        )
        # Not the first node of the replica
        await create_job(
            session=session,
            run=run,
            instance=instance,
            status=JobStatus.RUNNING,
            job_num=1,
            replica_num=1,
            replica_group_name="worker",
            job_provisioning_data=make_job_provisioning_data(),
        )
        # Not running
        await create_job(
            session=session,
            run=run,
            instance=instance,
            status=JobStatus.PROVISIONING,
            replica_num=2,
            replica_group_name="worker",
        )
        sync_row = await _add_service_router_worker_sync_row(session, run.id)
        sync_row.lock_token = uuid.uuid4()
        sync_row.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
        sync_row.lock_owner = ServiceRouterWorkerSyncPipeline.__name__
        await session.commit()
        item = _sync_row_to_pipeline_item(sync_row)

        with patch.object(
            smg,
            "sync_workers",
            new_callable=AsyncMock,
        ) as sync_mock:
            await worker.process(item)

        sync_mock.assert_awaited_once()
        assert sync_mock.await_args is not None
        called_run = sync_mock.await_args.args[0]
        assert {j.id for j in called_run.jobs} == {router_job.id, worker_job.id}

    async def test_process_logs_router_job_when_router_connection_fails(
        self,
        test_db,
        session: AsyncSession,
        worker: ServiceRouterWorkerSyncWorker,
        caplog: pytest.LogCaptureFixture,
    ):
        caplog.set_level(level=logging.WARNING, logger=smg.__name__)
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=_router_service_run_spec(repo.name),
        )
        instance = await create_instance(session=session, project=project)
        router_job = await create_job(
            session=session,
            run=run,
            instance=instance,
            status=JobStatus.RUNNING,
            ready=True,
            replica_group_name="router",
            # `dockerized` makes `get_container_ssh_credentials()` also read
            # `instance.project` and `job_runtime_data`.
            job_provisioning_data=make_job_provisioning_data(dockerized=True),
        )
        sync_row = await _add_service_router_worker_sync_row(session, run.id)
        sync_row.lock_token = uuid.uuid4()
        sync_row.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
        sync_row.lock_owner = ServiceRouterWorkerSyncPipeline.__name__
        await session.commit()
        item = _sync_row_to_pipeline_item(sync_row)

        # Patching the tunnel itself keeps `get_job_connection_spec()` real, so the test
        # covers the job/instance/project attributes it reads.
        tunnel_mock = MagicMock()
        ssh_error = SSHError("connection refused")
        tunnel_mock.return_value.open.side_effect = ssh_error
        with patch(
            "dstack._internal.server.services.ssh_connections.connection.SSHTunnel", tunnel_mock
        ):
            await worker.process(item)

        assert (
            f"Router job({router_job.id.hex[:6]}){router_job.job_name}:"
            f" failed to connect: {ssh_error!r}" in caplog.text
        )
        await session.refresh(sync_row)
        assert sync_row.deleted is False
        assert sync_row.lock_token is None

    async def test_process_opens_routable_gates_of_routable_workers(
        self,
        test_db,
        session: AsyncSession,
        worker: ServiceRouterWorkerSyncWorker,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=_router_service_run_spec(repo.name),
        )
        instance = await create_instance(session=session, project=project)
        await create_job(
            session=session,
            run=run,
            instance=instance,
            status=JobStatus.RUNNING,
            replica_group_name="router",
            job_provisioning_data=make_job_provisioning_data(),
        )
        worker_jobs: list[JobModel] = []
        for replica_num in range(1, 4):
            worker_jobs.append(
                await create_job(
                    session=session,
                    run=run,
                    instance=instance,
                    status=JobStatus.RUNNING,
                    replica_num=replica_num,
                    replica_group_name="worker",
                    job_provisioning_data=make_job_provisioning_data(),
                )
            )
        routable_job, not_routable_job, already_opened_job = worker_jobs
        routable_gate = await create_readiness_gate(session=session, job=routable_job)
        not_routable_gate = await create_readiness_gate(session=session, job=not_routable_job)
        already_opened_gate = await create_readiness_gate(
            session=session, job=already_opened_job, opened=True
        )
        sync_row = await _add_service_router_worker_sync_row(session, run.id)
        sync_row.lock_token = uuid.uuid4()
        sync_row.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
        sync_row.lock_owner = ServiceRouterWorkerSyncPipeline.__name__
        await session.commit()
        item = _sync_row_to_pipeline_item(sync_row)

        with patch.object(
            smg,
            "sync_workers",
            new_callable=AsyncMock,
            return_value={routable_job.id, already_opened_job.id},
        ):
            await worker.process(item)

        for model in [routable_gate, not_routable_gate, already_opened_gate, *worker_jobs]:
            await session.refresh(model)
        assert routable_gate.opened
        assert not not_routable_gate.opened
        assert already_opened_gate.opened
        # Processed by `JobRunningPipeline` right away to update `ready`
        assert routable_job.skip_min_processing_interval
        assert not not_routable_job.skip_min_processing_interval
        assert not already_opened_job.skip_min_processing_interval
        assert isinstance(worker._pipeline_hinter, Mock)
        worker._pipeline_hinter.hint_fetch.assert_called_once_with(JobModel.__name__)
        events = await list_events(session)
        assert [(e.message, [t.entity_id for t in e.targets]) for e in events] == [
            ("Worker ready on all router replicas", [routable_job.id])
        ]
        await session.refresh(sync_row)
        assert sync_row.lock_token is None

    async def test_process_opens_dynamo_routable_gates_with_event_messages(
        self,
        test_db,
        session: AsyncSession,
        worker: ServiceRouterWorkerSyncWorker,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=_dynamo_service_run_spec(repo.name),
        )
        instance = await create_instance(session=session, project=project)
        worker_jobs: list[JobModel] = []
        for replica_num in range(1, 3):
            worker_jobs.append(
                await create_job(
                    session=session,
                    run=run,
                    instance=instance,
                    status=JobStatus.RUNNING,
                    replica_num=replica_num,
                    replica_group_name="worker",
                    job_provisioning_data=make_job_provisioning_data(),
                )
            )
        gates = [await create_readiness_gate(session=session, job=job) for job in worker_jobs]
        sync_row = await _add_service_router_worker_sync_row(session, run.id)
        sync_row.lock_token = uuid.uuid4()
        sync_row.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
        sync_row.lock_owner = ServiceRouterWorkerSyncPipeline.__name__
        await session.commit()
        item = _sync_row_to_pipeline_item(sync_row)

        with (
            patch.object(
                dynamo,
                "get_routable_workers",
                new_callable=AsyncMock,
                return_value={worker_jobs[0].id: "Worker ready", worker_jobs[1].id: "Mismatch"},
            ) as dynamo_mock,
            patch.object(
                smg,
                "sync_workers",
                new_callable=AsyncMock,
            ) as smg_mock,
        ):
            await worker.process(item)

        dynamo_mock.assert_awaited_once()
        smg_mock.assert_not_awaited()
        for gate in gates:
            await session.refresh(gate)
        assert all(gate.opened for gate in gates)
        events = await list_events(session)
        assert sorted((e.message, [t.entity_id for t in e.targets]) for e in events) == sorted(
            [("Worker ready", [worker_jobs[0].id]), ("Mismatch", [worker_jobs[1].id])]
        )

    async def test_process_does_not_open_gates_when_lock_token_changes_after_sync(
        self,
        test_db,
        session: AsyncSession,
        worker: ServiceRouterWorkerSyncWorker,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=_router_service_run_spec(repo.name),
        )
        instance = await create_instance(session=session, project=project)
        worker_job = await create_job(
            session=session,
            run=run,
            instance=instance,
            status=JobStatus.RUNNING,
            replica_num=1,
            replica_group_name="worker",
            job_provisioning_data=make_job_provisioning_data(),
        )
        gate = await create_readiness_gate(session=session, job=worker_job)
        sync_row = await _add_service_router_worker_sync_row(session, run.id)
        sync_row.lock_token = uuid.uuid4()
        sync_row.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
        sync_row.lock_owner = ServiceRouterWorkerSyncPipeline.__name__
        await session.commit()
        item = _sync_row_to_pipeline_item(sync_row)
        new_token = uuid.uuid4()

        async def sync(run_model: RunModel) -> set[uuid.UUID]:
            # Another server replica took over the sync row meanwhile
            sync_row.lock_token = new_token
            await session.commit()
            return {worker_job.id}

        with patch.object(
            smg,
            "sync_workers",
            new_callable=AsyncMock,
            side_effect=sync,
        ):
            await worker.process(item)

        await session.refresh(gate)
        assert not gate.opened
        assert isinstance(worker._pipeline_hinter, Mock)
        worker._pipeline_hinter.hint_fetch.assert_not_called()
        assert await list_events(session) == []
        await session.refresh(sync_row)
        assert sync_row.lock_token == new_token

    async def test_process_unlocks_when_sync_fails_unexpectedly(
        self,
        test_db,
        session: AsyncSession,
        worker: ServiceRouterWorkerSyncWorker,
        caplog: pytest.LogCaptureFixture,
    ):
        project = await create_project(session=session)
        user = await create_user(session=session)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.RUNNING,
            run_spec=_router_service_run_spec(repo.name),
        )
        sync_row = await _add_service_router_worker_sync_row(session, run.id)
        sync_row.lock_token = uuid.uuid4()
        sync_row.lock_expires_at = get_current_datetime() + timedelta(seconds=30)
        sync_row.lock_owner = ServiceRouterWorkerSyncPipeline.__name__
        await session.commit()
        item = _sync_row_to_pipeline_item(sync_row)

        with patch.object(
            smg,
            "sync_workers",
            new_callable=AsyncMock,
            side_effect=RuntimeError("boom"),
        ):
            await worker.process(item)

        assert "unexpected error when syncing workers with router" in caplog.text
        await session.refresh(sync_row)
        assert sync_row.deleted is False
        assert sync_row.lock_token is None
        assert sync_row.lock_expires_at is None
        assert sync_row.lock_owner is None
