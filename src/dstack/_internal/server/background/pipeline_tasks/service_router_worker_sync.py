import asyncio
import uuid
from dataclasses import dataclass
from datetime import timedelta
from typing import Sequence

from sqlalchemy import or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, load_only, selectinload
from sqlalchemy.sql import false, true

from dstack._internal.core.models.routers import RouterType
from dstack._internal.core.models.runs import JobStatus, RunStatus
from dstack._internal.server.background.pipeline_tasks.base import (
    Fetcher,
    Heartbeater,
    ItemUpdateMap,
    Pipeline,
    PipelineItem,
    Worker,
    log_lock_token_changed_after_processing,
    log_lock_token_mismatch,
    resolve_now_placeholders,
    set_processed_update_map_fields,
    set_unlock_update_map_fields,
)
from dstack._internal.server.db import get_db, get_session_ctx
from dstack._internal.server.models import (
    InstanceModel,
    JobModel,
    ProjectModel,
    ReadinessGateModel,
    RunModel,
    ServiceRouterWorkerSyncModel,
)
from dstack._internal.server.services import events
from dstack._internal.server.services.locking import get_locker
from dstack._internal.server.services.logging import fmt
from dstack._internal.server.services.pipelines import PipelineHinterProtocol
from dstack._internal.server.services.readiness_gates import (
    ROUTABLE_READINESS_GATE_OPENED_EVENT_MESSAGE,
    ROUTABLE_READINESS_GATE_TYPE,
)
from dstack._internal.server.services.runs import get_run_spec
from dstack._internal.server.services.services.router_worker_sync import (
    dynamo,
    get_synced_router_type,
    smg,
)
from dstack._internal.server.utils import tracing
from dstack._internal.utils.common import get_current_datetime
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


@dataclass
class ServiceRouterWorkerSyncPipelineItem(PipelineItem):
    run_id: uuid.UUID


class ServiceRouterWorkerSyncPipeline(Pipeline[ServiceRouterWorkerSyncPipelineItem]):
    def __init__(
        self,
        workers_num: int = 8,
        queue_lower_limit_factor: float = 0.5,
        queue_upper_limit_factor: float = 2.0,
        min_processing_interval: timedelta = timedelta(seconds=5),
        lock_timeout: timedelta = timedelta(seconds=25),
        heartbeat_trigger: timedelta = timedelta(seconds=10),
        *,
        pipeline_hinter: PipelineHinterProtocol,
    ) -> None:
        super().__init__(
            workers_num=workers_num,
            queue_lower_limit_factor=queue_lower_limit_factor,
            queue_upper_limit_factor=queue_upper_limit_factor,
            min_processing_interval=min_processing_interval,
            lock_timeout=lock_timeout,
            heartbeat_trigger=heartbeat_trigger,
        )
        self.__heartbeater = Heartbeater[ServiceRouterWorkerSyncPipelineItem](
            model_type=ServiceRouterWorkerSyncModel,
            lock_timeout=self._lock_timeout,
            heartbeat_trigger=self._heartbeat_trigger,
        )
        self.__fetcher = ServiceRouterWorkerSyncFetcher(
            queue=self._queue,
            queue_desired_minsize=self._queue_desired_minsize,
            min_processing_interval=self._min_processing_interval,
            lock_timeout=self._lock_timeout,
            heartbeater=self.__heartbeater,
        )
        self.__workers = [
            ServiceRouterWorkerSyncWorker(
                queue=self._queue,
                heartbeater=self.__heartbeater,
                pipeline_hinter=pipeline_hinter,
            )
            for _ in range(self._workers_num)
        ]

    @property
    def hint_fetch_model_name(self) -> str:
        return ServiceRouterWorkerSyncModel.__name__

    @property
    def _heartbeater(self) -> Heartbeater[ServiceRouterWorkerSyncPipelineItem]:
        return self.__heartbeater

    @property
    def _fetcher(self) -> Fetcher[ServiceRouterWorkerSyncPipelineItem]:
        return self.__fetcher

    @property
    def _workers(self) -> Sequence["ServiceRouterWorkerSyncWorker"]:
        return self.__workers


class ServiceRouterWorkerSyncFetcher(Fetcher[ServiceRouterWorkerSyncPipelineItem]):
    @tracing.instrument_pipeline_task("ServiceRouterWorkerSyncFetcher.fetch")
    async def fetch(self, limit: int) -> list[ServiceRouterWorkerSyncPipelineItem]:
        sync_lock, _ = get_locker(get_db().dialect_name).get_lockset(
            ServiceRouterWorkerSyncModel.__tablename__
        )
        async with sync_lock:
            async with get_session_ctx() as session:
                now = get_current_datetime()
                res = await session.execute(
                    select(ServiceRouterWorkerSyncModel)
                    .join(RunModel, RunModel.id == ServiceRouterWorkerSyncModel.run_id)
                    .where(
                        ServiceRouterWorkerSyncModel.deleted == false(),
                        # Fetch RUNNING runs for normal processing, and finished/deleted runs so
                        # the worker can mark their sync rows deleted.
                        or_(
                            RunModel.status == RunStatus.RUNNING,
                            RunModel.status.in_(RunStatus.finished_statuses()),
                            RunModel.deleted == true(),
                        ),
                        or_(
                            ServiceRouterWorkerSyncModel.last_processed_at
                            <= now - self._min_processing_interval,
                            ServiceRouterWorkerSyncModel.last_processed_at
                            == ServiceRouterWorkerSyncModel.created_at,
                        ),
                        or_(
                            ServiceRouterWorkerSyncModel.lock_expires_at.is_(None),
                            ServiceRouterWorkerSyncModel.lock_expires_at < now,
                        ),
                    )
                    .order_by(ServiceRouterWorkerSyncModel.last_processed_at.asc())
                    .limit(limit)
                    .with_for_update(
                        skip_locked=True, key_share=True, of=ServiceRouterWorkerSyncModel
                    )
                    .options(
                        load_only(
                            ServiceRouterWorkerSyncModel.id,
                            ServiceRouterWorkerSyncModel.run_id,
                            ServiceRouterWorkerSyncModel.lock_token,
                            ServiceRouterWorkerSyncModel.lock_expires_at,
                        )
                    )
                )
                rows = list(res.scalars().all())
                lock_expires_at = get_current_datetime() + self._lock_timeout
                lock_token = uuid.uuid4()
                items: list[ServiceRouterWorkerSyncPipelineItem] = []
                for row in rows:
                    prev_lock_expired = row.lock_expires_at is not None
                    row.lock_expires_at = lock_expires_at
                    row.lock_token = lock_token
                    row.lock_owner = ServiceRouterWorkerSyncPipeline.__name__
                    items.append(
                        ServiceRouterWorkerSyncPipelineItem(
                            __tablename__=ServiceRouterWorkerSyncModel.__tablename__,
                            id=row.id,
                            lock_expires_at=lock_expires_at,
                            lock_token=lock_token,
                            prev_lock_expired=prev_lock_expired,
                            run_id=row.run_id,
                        )
                    )
                await session.commit()
        return items


class _SyncRowUpdateMap(ItemUpdateMap, total=False):
    deleted: bool


class ServiceRouterWorkerSyncWorker(Worker[ServiceRouterWorkerSyncPipelineItem]):
    def __init__(
        self,
        queue: asyncio.Queue[ServiceRouterWorkerSyncPipelineItem],
        heartbeater: Heartbeater[ServiceRouterWorkerSyncPipelineItem],
        pipeline_hinter: PipelineHinterProtocol,
    ) -> None:
        super().__init__(
            queue=queue,
            heartbeater=heartbeater,
            pipeline_hinter=pipeline_hinter,
        )

    @tracing.instrument_pipeline_task("ServiceRouterWorkerSyncWorker.process")
    async def process(self, item: ServiceRouterWorkerSyncPipelineItem) -> None:
        async with get_session_ctx() as session:
            res = await session.execute(
                select(ServiceRouterWorkerSyncModel)
                .where(
                    ServiceRouterWorkerSyncModel.id == item.id,
                    ServiceRouterWorkerSyncModel.lock_token == item.lock_token,
                )
                .options(
                    joinedload(ServiceRouterWorkerSyncModel.run).load_only(
                        RunModel.id,
                        RunModel.deleted,
                        RunModel.status,
                        RunModel.run_spec,
                    )
                )
            )
            sync_row = res.unique().scalar_one_or_none()
            if sync_row is None:
                log_lock_token_mismatch(logger, item)
                return
            run_model = sync_row.run
            router_type = get_synced_router_type(get_run_spec(run_model))
            if (
                run_model.deleted
                or run_model.status.is_finished()
                or run_model.status != RunStatus.RUNNING
                or router_type is None
            ):
                early_cleanup_update_map: _SyncRowUpdateMap = {"deleted": True}
                set_processed_update_map_fields(early_cleanup_update_map)
                set_unlock_update_map_fields(early_cleanup_update_map)
                now = get_current_datetime()
                resolve_now_placeholders(early_cleanup_update_map, now=now)
                await _update_sync_row_or_log_lock_token_changed(
                    session, item, early_cleanup_update_map
                )
                return

        async with get_session_ctx() as session:
            res = await session.execute(
                select(RunModel)
                .where(RunModel.id == item.run_id)
                .options(
                    load_only(
                        RunModel.id,
                        RunModel.run_name,
                        RunModel.run_spec,
                    ),
                    selectinload(
                        RunModel.jobs.and_(
                            JobModel.status == JobStatus.RUNNING,
                            # `JobModel.ready` is deliberately not checked. A router only
                            # passes probes that depend on workers (e.g. `/health_generate`)
                            # after workers are registered, so waiting for it would deadlock.
                            # Workers are registered as soon as the sync's own check
                            # (`/server_info` or `GetServerInfo`) reports them ready, so
                            # `probes` cannot delay registration. A worker's `ready` also
                            # depends on the routers routing requests to it, so it must not
                            # delay registration either.
                            # Only the first node of a replica is synced. Services don't
                            # support multi-node replicas yet, so this is a no-op kept for
                            # forward compatibility.
                            JobModel.job_num == 0,
                        )
                    )
                    .load_only(
                        JobModel.id,
                        JobModel.project_id,
                        JobModel.run_id,
                        JobModel.job_name,
                        JobModel.status,
                        JobModel.job_spec_data,
                        JobModel.job_provisioning_data,
                        JobModel.job_runtime_data,
                    )
                    .options(
                        joinedload(JobModel.project).load_only(
                            ProjectModel.id, ProjectModel.ssh_private_key
                        ),
                        selectinload(JobModel.readiness_gates).load_only(
                            ReadinessGateModel.type, ReadinessGateModel.opened
                        ),
                        joinedload(JobModel.instance)
                        .load_only(InstanceModel.id, InstanceModel.remote_connection_info)
                        .joinedload(InstanceModel.project)
                        .load_only(ProjectModel.id, ProjectModel.ssh_private_key),
                    ),
                )
            )
            run_for_sync = res.unique().scalar_one_or_none()

        if run_for_sync is None:
            cleanup_update_map: _SyncRowUpdateMap = {"deleted": True}
            set_processed_update_map_fields(cleanup_update_map)
            set_unlock_update_map_fields(cleanup_update_map)
            async with get_session_ctx() as session:
                now = get_current_datetime()
                resolve_now_placeholders(cleanup_update_map, now=now)
                await _update_sync_row_or_log_lock_token_changed(session, item, cleanup_update_map)
            return

        routable_worker_job_messages: dict[uuid.UUID, str] = {}
        try:
            routable_worker_job_messages = await _get_routable_worker_jobs(
                run_for_sync, router_type=router_type
            )
        except Exception:
            logger.exception(
                "%s: unexpected error when syncing workers with router", fmt(run_for_sync)
            )
        newly_routable_worker_jobs = [
            job
            for job in run_for_sync.jobs
            if job.id in routable_worker_job_messages
            and any(
                gate.type == ROUTABLE_READINESS_GATE_TYPE and not gate.opened
                for gate in job.readiness_gates
            )
        ]

        update_map: _SyncRowUpdateMap = {}
        set_processed_update_map_fields(update_map)
        set_unlock_update_map_fields(update_map)
        opened_gate_job_ids: set[uuid.UUID] = set()
        async with get_session_ctx() as session:
            now = get_current_datetime()
            resolve_now_placeholders(update_map, now=now)
            updated = await _update_sync_row_or_log_lock_token_changed(session, item, update_map)
            if updated and newly_routable_worker_jobs:
                opened_gate_job_ids = await _open_routable_readiness_gates(
                    session,
                    newly_routable_worker_jobs,
                    event_messages=routable_worker_job_messages,
                )
        if opened_gate_job_ids:
            self._pipeline_hinter.hint_fetch(JobModel.__name__)


async def _update_sync_row_or_log_lock_token_changed(
    session: AsyncSession,
    item: PipelineItem,
    update_map: ItemUpdateMap,
) -> bool:
    res = await session.execute(
        update(ServiceRouterWorkerSyncModel)
        .where(
            ServiceRouterWorkerSyncModel.id == item.id,
            ServiceRouterWorkerSyncModel.lock_token == item.lock_token,
        )
        .values(**update_map)
        .returning(ServiceRouterWorkerSyncModel.id)
    )
    if not list(res.scalars().all()):
        log_lock_token_changed_after_processing(logger, item)
        return False
    return True


async def _get_routable_worker_jobs(
    run_model: RunModel, *, router_type: RouterType
) -> dict[uuid.UUID, str]:
    """
    Returns:
        The ids of the worker jobs that every running router replica routes requests to,
        mapped to the messages of the events to emit when opening their gates.
    """
    if router_type == RouterType.DYNAMO:
        return await dynamo.get_routable_workers(run_model)
    job_ids = await smg.sync_workers(run_model)
    return dict.fromkeys(job_ids, ROUTABLE_READINESS_GATE_OPENED_EVENT_MESSAGE)


async def _open_routable_readiness_gates(
    session: AsyncSession, worker_jobs: list[JobModel], *, event_messages: dict[uuid.UUID, str]
) -> set[uuid.UUID]:
    """
    Opens the routable gates of the worker jobs and makes `JobRunningPipeline` process the jobs
    without waiting for `min_processing_interval`, so that it updates their `ready` sooner.
    The caller should also hint `JobRunningPipeline` after commit.

    The jobs are not locked: the sync row lock makes this pipeline the only one that opens the
    routable gates of the run's jobs. `JobRunningPipeline` only creates them, closed, and reads
    them.

    Returns:
        The ids of the jobs whose gates were opened.
    """
    res = await session.execute(
        update(ReadinessGateModel)
        .where(
            ReadinessGateModel.job_id.in_([job.id for job in worker_jobs]),
            ReadinessGateModel.type == ROUTABLE_READINESS_GATE_TYPE,
            ReadinessGateModel.opened == false(),
        )
        .values(opened=True)
        .returning(ReadinessGateModel.job_id)
    )
    opened_gate_job_ids = set(res.scalars().all())
    if not opened_gate_job_ids:
        return opened_gate_job_ids
    # Cross-pipeline write is ok: worst case, the job is processed after the usual interval.
    await session.execute(
        update(JobModel)
        .where(JobModel.id.in_(opened_gate_job_ids))
        .values(skip_min_processing_interval=True)
    )
    for job in worker_jobs:
        if job.id in opened_gate_job_ids:
            events.emit(
                session,
                event_messages[job.id],
                actor=events.SystemActor(),
                targets=[events.Target.from_model(job)],
            )
    return opened_gate_job_ids
