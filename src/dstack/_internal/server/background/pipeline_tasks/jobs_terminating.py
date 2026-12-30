import asyncio
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Optional, Sequence, TypedDict

from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, load_only

from dstack._internal.core.backends.base.backend import Backend
from dstack._internal.core.backends.base.compute import ComputeWithVolumeSupport
from dstack._internal.core.consts import DSTACK_RUNNER_HTTP_PORT, DSTACK_SHIM_HTTP_PORT
from dstack._internal.core.errors import BackendError
from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.gateways import GatewayReplicaStatus
from dstack._internal.core.models.instances import InstanceStatus, InstanceTerminationReason
from dstack._internal.core.models.routers import RouterType
from dstack._internal.core.models.runs import (
    JobProvisioningData,
    JobSpec,
    JobStatus,
    JobTerminationReason,
    RunTerminationReason,
    get_job_blocks,
)
from dstack._internal.server import settings
from dstack._internal.server.background.pipeline_tasks.base import (
    NOW_PLACEHOLDER,
    Fetcher,
    Heartbeater,
    ItemUpdateMap,
    Pipeline,
    PipelineItem,
    UpdateMapDateTime,
    Worker,
    log_lock_token_changed_after_processing,
    log_lock_token_changed_on_reset,
    log_lock_token_mismatch,
    resolve_now_placeholders,
    set_processed_update_map_fields,
    set_unlock_update_map_fields,
)
from dstack._internal.server.db import get_db, get_session_ctx
from dstack._internal.server.models import (
    GatewayReplicaModel,
    InstanceModel,
    JobModel,
    ProjectModel,
    RunModel,
    ServiceReplicaRegistrationModel,
    VolumeAttachmentModel,
    VolumeModel,
)
from dstack._internal.server.services import events
from dstack._internal.server.services import logs as logs_services
from dstack._internal.server.services.backends import cache as backends_cache
from dstack._internal.server.services.gateways import (
    skip_gateway_replicas_min_processing_interval,
)
from dstack._internal.server.services.instances import (
    emit_instance_status_change_event,
    get_instance_ssh_private_keys,
    is_placeholder_instance,
)
from dstack._internal.server.services.jobs import (
    emit_job_status_change_event,
    get_job_provisioning_data,
    get_job_runtime_data,
    get_job_spec,
    get_job_stop_duration,
    stop_runner,
)
from dstack._internal.server.services.jobs.server_connection import (
    job_server_connections_pool,
)
from dstack._internal.server.services.locking import get_locker
from dstack._internal.server.services.logging import fmt
from dstack._internal.server.services.pipelines import PipelineHinterProtocol
from dstack._internal.server.services.runner import client
from dstack._internal.server.services.runner.ssh import runner_ssh_tunnel
from dstack._internal.server.services.runs import get_run_spec
from dstack._internal.server.services.runs.replicas import job_belongs_to_group
from dstack._internal.server.services.services.router_worker_sync import (
    get_synced_router_type,
    smg,
)
from dstack._internal.server.services.ssh_connections.errors import PeerConnectionError
from dstack._internal.server.services.ssh_targets.containers import JobOwner
from dstack._internal.server.services.ssh_targets.pool import get_ssh_connection_pool
from dstack._internal.server.services.volumes import (
    volume_model_to_volume,
)
from dstack._internal.server.utils import tracing
from dstack._internal.utils import common
from dstack._internal.utils.common import (
    format_pretty_duration,
    get_current_datetime,
    get_or_error,
)
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


# How long a job that is not asked to stop, such as one that has already finished on its own, is
# given to hand over its last logs before its container is killed.
JOB_LOGS_TIMEOUT = timedelta(seconds=30)

# How long a job that is asked to stop is given after its stop duration -- when the runner kills
# it -- to hand over its last logs before its container is killed.
JOB_STOP_LOGS_TIMEOUT = timedelta(seconds=20)

# How long a service replica waits to be unregistered from gateway replicas, or a worker replica
# from SMG router replicas, before it is terminated anyway. They normally unregister it within
# seconds, but one that cannot be reached keeps it registered for as long as it stays unreachable.
JOB_UNREGISTER_TIMEOUT = timedelta(minutes=1)


@dataclass
class JobTerminatingPipelineItem(PipelineItem):
    volumes_detached_at: Optional[datetime]


class JobTerminatingPipeline(Pipeline[JobTerminatingPipelineItem]):
    def __init__(
        self,
        workers_num: int = 20,
        queue_lower_limit_factor: float = 0.5,
        queue_upper_limit_factor: float = 2.0,
        min_processing_interval: timedelta = timedelta(seconds=2),
        lock_timeout: timedelta = timedelta(seconds=30),
        heartbeat_trigger: timedelta = timedelta(seconds=15),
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
        self.__heartbeater = Heartbeater[JobTerminatingPipelineItem](
            model_type=JobModel,
            lock_timeout=self._lock_timeout,
            heartbeat_trigger=self._heartbeat_trigger,
        )
        self.__fetcher = JobTerminatingFetcher(
            queue=self._queue,
            queue_desired_minsize=self._queue_desired_minsize,
            min_processing_interval=self._min_processing_interval,
            lock_timeout=self._lock_timeout,
            heartbeater=self._heartbeater,
        )
        self.__workers = [
            JobTerminatingWorker(
                queue=self._queue,
                heartbeater=self._heartbeater,
                pipeline_hinter=pipeline_hinter,
            )
            for _ in range(self._workers_num)
        ]

    @property
    def hint_fetch_model_name(self) -> str:
        return JobModel.__name__

    @property
    def _heartbeater(self) -> Heartbeater[JobTerminatingPipelineItem]:
        return self.__heartbeater

    @property
    def _fetcher(self) -> Fetcher[JobTerminatingPipelineItem]:
        return self.__fetcher

    @property
    def _workers(self) -> Sequence["JobTerminatingWorker"]:
        return self.__workers


class JobTerminatingFetcher(Fetcher[JobTerminatingPipelineItem]):
    def __init__(
        self,
        queue: asyncio.Queue[JobTerminatingPipelineItem],
        queue_desired_minsize: int,
        min_processing_interval: timedelta,
        lock_timeout: timedelta,
        heartbeater: Heartbeater[JobTerminatingPipelineItem],
        queue_check_delay: float = 1.0,
    ) -> None:
        super().__init__(
            queue=queue,
            queue_desired_minsize=queue_desired_minsize,
            min_processing_interval=min_processing_interval,
            lock_timeout=lock_timeout,
            heartbeater=heartbeater,
            queue_check_delay=queue_check_delay,
        )

    @tracing.instrument_pipeline_task("JobTerminatingFetcher.fetch")
    async def fetch(self, limit: int) -> list[JobTerminatingPipelineItem]:
        job_lock, _ = get_locker(get_db().dialect_name).get_lockset(JobModel.__tablename__)
        async with job_lock:
            async with get_session_ctx() as session:
                now = get_current_datetime()
                res = await session.execute(
                    select(JobModel)
                    .where(
                        JobModel.status == JobStatus.TERMINATING,
                        or_(
                            # Processing volumes detach can be less frequent since it may take time.
                            and_(
                                JobModel.last_processed_at <= now - self._min_processing_interval,
                                JobModel.volumes_detached_at.is_(None),
                            ),
                            and_(
                                JobModel.last_processed_at
                                <= now - self._min_processing_interval * 2,
                                JobModel.volumes_detached_at.is_not(None),
                            ),
                            JobModel.skip_min_processing_interval == True,
                        ),
                        or_(
                            JobModel.lock_expires_at.is_(None),
                            JobModel.lock_expires_at < now,
                        ),
                        or_(
                            JobModel.lock_owner.is_(None),
                            JobModel.lock_owner == JobTerminatingPipeline.__name__,
                        ),
                    )
                    .order_by(JobModel.last_processed_at.asc())
                    .limit(limit)
                    .with_for_update(skip_locked=True, key_share=True, of=JobModel)
                    .options(
                        load_only(
                            JobModel.id,
                            JobModel.lock_token,
                            JobModel.lock_expires_at,
                            JobModel.volumes_detached_at,
                            JobModel.skip_min_processing_interval,
                        )
                    )
                )
                job_models = list(res.scalars().all())
                lock_expires_at = get_current_datetime() + self._lock_timeout
                lock_token = uuid.uuid4()
                items = []
                for job_model in job_models:
                    prev_lock_expired = job_model.lock_expires_at is not None
                    job_model.lock_expires_at = lock_expires_at
                    job_model.lock_token = lock_token
                    job_model.lock_owner = JobTerminatingPipeline.__name__
                    job_model.skip_min_processing_interval = False
                    items.append(
                        JobTerminatingPipelineItem(
                            __tablename__=JobModel.__tablename__,
                            id=job_model.id,
                            lock_expires_at=lock_expires_at,
                            lock_token=lock_token,
                            prev_lock_expired=prev_lock_expired,
                            volumes_detached_at=job_model.volumes_detached_at,
                        )
                    )
                await session.commit()
        return items


class JobTerminatingWorker(Worker[JobTerminatingPipelineItem]):
    def __init__(
        self,
        queue: asyncio.Queue[JobTerminatingPipelineItem],
        heartbeater: Heartbeater[JobTerminatingPipelineItem],
        pipeline_hinter: PipelineHinterProtocol,
    ) -> None:
        super().__init__(
            queue=queue,
            heartbeater=heartbeater,
            pipeline_hinter=pipeline_hinter,
        )

    @tracing.instrument_pipeline_task("JobTerminatingWorker.process")
    async def process(self, item: JobTerminatingPipelineItem):
        async with get_session_ctx() as session:
            job_model = await _refetch_locked_job(session=session, item=item)
            if job_model is None:
                log_lock_token_mismatch(logger, item)
                return

            instance_model: Optional[InstanceModel] = None
            if job_model.used_instance_id is not None:
                instance_model = await _lock_related_instance(
                    session=session,
                    item=item,
                    instance_id=job_model.used_instance_id,
                )
                if instance_model is None:
                    await _reset_job_lock_for_retry(session=session, item=item)
                    return

        if job_model.volumes_detached_at is None:
            await job_server_connections_pool.remove(job_model.id)
            result = await _process_terminating_job(
                job_model=job_model,
                instance_model=instance_model,
            )
        else:
            result = await _process_job_volumes_detaching(
                job_model=job_model,
                instance_model=get_or_error(instance_model),
            )

        await _apply_process_result(
            item=item,
            job_model=job_model,
            instance_model=instance_model,
            result=result,
        )
        if (
            result.instance_update_map is not None
            and result.instance_update_map.get("status") == InstanceStatus.TERMINATING
        ):
            self._pipeline_hinter.hint_fetch(InstanceModel.__name__)
        if result.sync_gateway_replicas:
            self._pipeline_hinter.hint_fetch(GatewayReplicaModel.__name__)
        # TODO: Hint RunPipeline to quickly move run to TERMINATED.
        # Currently not implemented since it also requires making run eligible for processing.
        # (This pipeline cannot modify runs so it's not simple).


class _JobUpdateMap(ItemUpdateMap, total=False):
    status: JobStatus
    termination_reason: Optional[JobTerminationReason]
    termination_reason_message: Optional[str]
    instance_id: Optional[uuid.UUID]
    graceful_termination_attempts: int
    runner_timestamp: Optional[int]
    volumes_detached_at: UpdateMapDateTime
    registered: bool
    remove_at: UpdateMapDateTime
    unregister_deadline: UpdateMapDateTime


class _InstanceUpdateMap(ItemUpdateMap, total=False):
    status: InstanceStatus
    termination_reason: Optional[InstanceTerminationReason]
    termination_reason_message: Optional[str]
    busy_blocks: int
    last_job_processed_at: UpdateMapDateTime
    skip_min_processing_interval: bool


class _VolumeUpdateRow(TypedDict):
    id: uuid.UUID
    last_job_processed_at: UpdateMapDateTime


@dataclass
class _ProcessResult:
    job_update_map: _JobUpdateMap = field(default_factory=_JobUpdateMap)
    instance_update_map: Optional[_InstanceUpdateMap] = None
    delete_instance: bool = False
    volume_update_rows: list[_VolumeUpdateRow] = field(default_factory=list)
    detached_volumes: list[VolumeModel] = field(default_factory=list)
    unassign_event_message: Optional[str] = None
    graceful_stop_event_message: Optional[str] = None
    sync_gateway_replicas: bool = False
    """Whether to sync the run's gateway replicas without waiting for their next scheduled sync"""


@dataclass
class _VolumeDetachResult:
    all_detached: bool
    detached_volumes: list[VolumeModel] = field(default_factory=list)
    set_volumes_detached_at: bool = False


async def _refetch_locked_job(
    session: AsyncSession, item: JobTerminatingPipelineItem
) -> Optional[JobModel]:
    res = await session.execute(
        select(JobModel)
        .where(
            JobModel.id == item.id,
            JobModel.lock_token == item.lock_token,
        )
        .options(
            joinedload(JobModel.run).load_only(
                RunModel.id,
                RunModel.project_id,
                RunModel.run_name,
                RunModel.gateway_id,
                RunModel.termination_reason,
                # The current spec has the stop duration, see `get_job_stop_duration()`
                RunModel.run_spec,
            ),
            joinedload(JobModel.run)
            .joinedload(RunModel.project)
            .load_only(ProjectModel.id, ProjectModel.name),
        )
        .execution_options(populate_existing=True)
    )
    return res.unique().scalar_one_or_none()


async def _lock_related_instance(
    session: AsyncSession,
    item: JobTerminatingPipelineItem,
    instance_id: uuid.UUID,
) -> Optional[InstanceModel]:
    lock_owner = _get_related_instance_lock_owner(item.id)
    instance_lock, _ = get_locker(get_db().dialect_name).get_lockset(InstanceModel.__tablename__)
    async with instance_lock:
        res = await session.execute(
            select(InstanceModel)
            .where(
                InstanceModel.id == instance_id,
                or_(
                    InstanceModel.lock_expires_at.is_(None),
                    InstanceModel.lock_expires_at < get_current_datetime(),
                ),
                or_(
                    InstanceModel.lock_owner.is_(None),
                    InstanceModel.lock_owner == lock_owner,
                ),
            )
            .options(joinedload(InstanceModel.project).joinedload(ProjectModel.backends))
            .options(
                joinedload(InstanceModel.volume_attachments).joinedload(
                    VolumeAttachmentModel.volume
                )
            )
            .options(joinedload(InstanceModel.jobs).load_only(JobModel.id))
            .with_for_update(skip_locked=True, key_share=True, of=InstanceModel)
        )
        instance_model = res.unique().scalar_one_or_none()
        if instance_model is None:
            return None
        instance_model.lock_expires_at = item.lock_expires_at
        instance_model.lock_token = item.lock_token
        instance_model.lock_owner = lock_owner
        await session.commit()
        return instance_model


async def _load_job_volume_models(
    job_model: JobModel,
    instance_model: Optional[InstanceModel],
) -> list[VolumeModel]:
    if instance_model is None:
        return []
    jrd = get_job_runtime_data(job_model)
    volume_names = (
        jrd.volume_names
        if jrd and jrd.volume_names
        else [va.volume.name for va in instance_model.volume_attachments]
    )
    if len(volume_names) == 0:
        return []
    async with get_session_ctx() as session:
        res = await session.execute(
            select(VolumeModel)
            .where(
                VolumeModel.project_id == instance_model.project.id,
                VolumeModel.name.in_(volume_names),
                VolumeModel.deleted == False,
            )
            .options(joinedload(VolumeModel.project))
            .options(joinedload(VolumeModel.user))
            .options(
                joinedload(VolumeModel.attachments)
                .joinedload(VolumeAttachmentModel.instance)
                .joinedload(InstanceModel.fleet)
            )
        )
        return list(res.unique().scalars().all())


async def _reset_job_lock_for_retry(session: AsyncSession, item: JobTerminatingPipelineItem):
    res = await session.execute(
        update(JobModel)
        .where(
            JobModel.id == item.id,
            JobModel.lock_token == item.lock_token,
        )
        # Keep `lock_owner` so that `InstancePipeline` can check that the job is being locked
        # but unset `lock_expires_at` to process the item again ASAP (after `min_processing_interval`).
        # Unset `lock_token` so that heartbeater can no longer update the item.
        .values(
            lock_expires_at=None,
            lock_token=None,
            last_processed_at=get_current_datetime(),
        )
        .returning(JobModel.id)
    )
    updated_ids = list(res.scalars().all())
    if len(updated_ids) == 0:
        log_lock_token_changed_on_reset(logger)


async def _apply_process_result(
    item: JobTerminatingPipelineItem,
    job_model: JobModel,
    instance_model: Optional[InstanceModel],
    result: _ProcessResult,
) -> None:
    set_processed_update_map_fields(result.job_update_map)
    set_unlock_update_map_fields(result.job_update_map)
    if (
        instance_model is not None
        and result.instance_update_map is None
        and not result.delete_instance
    ):
        result.instance_update_map = _InstanceUpdateMap()
    if result.instance_update_map is not None:
        set_processed_update_map_fields(result.instance_update_map)
        set_unlock_update_map_fields(result.instance_update_map)

    async with get_session_ctx() as session:
        now = get_current_datetime()
        related_instance_lock_owner = _get_related_instance_lock_owner(item.id)
        instance_update_map = result.instance_update_map
        if instance_model is None:
            instance_update_map = None
        resolve_now_placeholders(result.job_update_map, now=now)
        if instance_update_map is not None:
            resolve_now_placeholders(instance_update_map, now=now)
        if result.volume_update_rows:
            resolve_now_placeholders(result.volume_update_rows, now=now)

        res = await session.execute(
            update(JobModel)
            .where(
                JobModel.id == item.id,
                JobModel.lock_token == item.lock_token,
            )
            .values(**result.job_update_map)
            .returning(JobModel.id)
        )
        updated_ids = list(res.scalars().all())
        if len(updated_ids) == 0:
            log_lock_token_changed_after_processing(logger, item)
            if instance_model is not None:
                await _unlock_related_instance(
                    session=session,
                    item=item,
                    instance_id=instance_model.id,
                )
            return

        if result.sync_gateway_replicas and job_model.run.gateway_id is not None:
            # Cross-pipeline write is ok: worst case skip_min_processing_interval is overridden.
            await skip_gateway_replicas_min_processing_interval(session, job_model.run.gateway_id)

        if instance_model is not None and result.delete_instance:
            res = await session.execute(
                delete(InstanceModel)
                .where(
                    InstanceModel.id == instance_model.id,
                    InstanceModel.lock_token == item.lock_token,
                    InstanceModel.lock_owner == related_instance_lock_owner,
                )
                .returning(InstanceModel.id)
            )
            deleted_ids = list(res.scalars().all())
            if len(deleted_ids) == 0:
                logger.error(
                    "Failed to delete placeholder instance %s for terminating job %s.",
                    instance_model.id,
                    item.id,
                )
        elif instance_model is not None and instance_update_map is not None:
            res = await session.execute(
                update(InstanceModel)
                .where(
                    InstanceModel.id == instance_model.id,
                    InstanceModel.lock_token == item.lock_token,
                    InstanceModel.lock_owner == related_instance_lock_owner,
                )
                .values(**instance_update_map)
                .returning(InstanceModel.id)
            )
            updated_ids = list(res.scalars().all())
            if len(updated_ids) == 0:
                logger.error(
                    "Failed to update related instance %s for terminating job %s.",
                    instance_model.id,
                    item.id,
                )

        if result.volume_update_rows:
            # Safe to update volumes without lock as long as no other pipeline/task
            # updates active attached volumes and/or the races are accepted.
            await session.execute(update(VolumeModel), result.volume_update_rows)

        if result.detached_volumes and instance_model is not None:
            res = await session.execute(
                delete(VolumeAttachmentModel)
                .where(
                    VolumeAttachmentModel.instance_id == instance_model.id,
                    VolumeAttachmentModel.volume_id.in_([v.id for v in result.detached_volumes]),
                )
                .returning(VolumeAttachmentModel.volume_id)
            )
            deleted_attachment_volume_ids = set(res.scalars().all())
            for volume_model in result.detached_volumes:
                if volume_model.id not in deleted_attachment_volume_ids:
                    # Only emit events for attachments deleted now. Volumes detached on earlier
                    # passes are reported as detached again while other volumes are still detaching.
                    continue
                events.emit(
                    session,
                    "Volume detached from instance",
                    actor=events.SystemActor(),
                    targets=[
                        events.Target.from_model(volume_model),
                        events.Target.from_model(instance_model),
                        events.Target.from_model(job_model),
                    ],
                )

        emit_job_status_change_event(
            session=session,
            job_model=job_model,
            old_status=job_model.status,
            new_status=result.job_update_map.get("status", job_model.status),
            termination_reason=result.job_update_map.get(
                "termination_reason", job_model.termination_reason
            ),
            termination_reason_message=result.job_update_map.get(
                "termination_reason_message",
                job_model.termination_reason_message,
            ),
        )

        if instance_model is not None and instance_update_map is not None:
            emit_instance_status_change_event(
                session=session,
                instance_model=instance_model,
                old_status=instance_model.status,
                new_status=instance_update_map.get("status", instance_model.status),
                termination_reason=instance_update_map.get(
                    "termination_reason",
                    instance_model.termination_reason,
                ),
                termination_reason_message=instance_update_map.get(
                    "termination_reason_message",
                    instance_model.termination_reason_message,
                ),
            )

        if result.unassign_event_message is not None and instance_model is not None:
            events.emit(
                session,
                result.unassign_event_message,
                actor=events.SystemActor(),
                targets=[
                    events.Target.from_model(job_model),
                    events.Target.from_model(instance_model),
                ],
            )

        if result.graceful_stop_event_message is not None and instance_model is not None:
            events.emit(
                session,
                result.graceful_stop_event_message,
                actor=events.SystemActor(),
                targets=[events.Target.from_model(job_model)],
            )


async def _unlock_related_instance(
    session: AsyncSession,
    item: JobTerminatingPipelineItem,
    instance_id: uuid.UUID,
) -> None:
    await session.execute(
        update(InstanceModel)
        .where(
            InstanceModel.id == instance_id,
            InstanceModel.lock_token == item.lock_token,
            InstanceModel.lock_owner == _get_related_instance_lock_owner(item.id),
        )
        .values(
            lock_expires_at=None,
            lock_token=None,
            lock_owner=None,
        )
    )


async def _process_terminating_job(
    job_model: JobModel,
    instance_model: Optional[InstanceModel],
) -> _ProcessResult:
    """
    Terminates the job:
        1. waits until gateway or router replicas stop routing requests to it
        2. tells the runner to stop the job's command
        3. tells the shim to stop the container
        4. detaches the job from the instance
        5. and detaches volumes from the instance.
    """
    instance_update_map = None if instance_model is None else _InstanceUpdateMap()
    result = _ProcessResult(instance_update_map=instance_update_map)

    if instance_model is None:
        await _unset_registered(result=result, job_model=job_model)
        result.job_update_map["status"] = _get_job_termination_status(job_model)
        return result

    if is_placeholder_instance(instance_model):
        # Placeholder has no VM and no provisioning data, so there is nothing to terminate.
        # Skip graceful stop, container stop, and volume detach. Delete the instance right away
        # to avoid placeholders accumulating for runs retrying on no capacity.
        result.instance_update_map = None
        result.delete_instance = True
        result.job_update_map["instance_id"] = None
        await _unset_registered(result=result, job_model=job_model)
        result.job_update_map["status"] = _get_job_termination_status(job_model)
        return result

    if _is_aborted(job_model):
        # An aborted job is not asked to stop, so it keeps running and the runner never runs out
        # of logs to hand over. Collect what it has buffered so far, but do not wait for more.
        if _has_logs_to_drain(job_model):
            await _drain_job_logs(
                job_model=job_model,
                instance_model=instance_model,
                job_update_map=result.job_update_map,
            )
    elif not _is_termination_started(job_model):
        if await _should_wait_for_unregistration(job_model=job_model, result=result):
            return result
        # Termination starts. `graceful_termination_attempts` decides whether the runner
        # is asked to stop the job; `remove_at` decides when the container is killed regardless.
        # The two are independent: a job that has already finished on its own is not asked to
        # stop, but its logs are still drained below.
        if _is_interrupted(job_model, instance_model):
            # As for an aborted job, collect what the runner has buffered, but do not wait for more.
            if _has_logs_to_drain(job_model):
                await _drain_job_logs(
                    job_model=job_model,
                    instance_model=instance_model,
                    job_update_map=result.job_update_map,
                )
        elif job_model.graceful_termination_attempts == 0:
            stop_duration = get_job_stop_duration(
                get_run_spec(job_model.run), get_job_spec(job_model)
            )
            await stop_runner(
                job_model=job_model, instance_model=instance_model, stop_duration=stop_duration
            )
            result.job_update_map["graceful_termination_attempts"] = 1
            result.graceful_stop_event_message = "Graceful job stop requested. Stop duration: " + (
                "off" if stop_duration is None else format_pretty_duration(stop_duration)
            )
            if stop_duration is not None:
                result.job_update_map["remove_at"] = (
                    get_current_datetime()
                    + timedelta(seconds=stop_duration)
                    + JOB_STOP_LOGS_TIMEOUT
                )
            return result
        elif _has_logs_to_drain(job_model):
            result.job_update_map["remove_at"] = get_current_datetime() + JOB_LOGS_TIMEOUT
            return result
        # Nothing to wait for, stop the container right away
    elif (
        not _is_past_remove_at(job_model)
        and not await _drain_job_logs(
            job_model=job_model,
            instance_model=instance_model,
            job_update_map=result.job_update_map,
        )
        and not _is_interrupted(job_model, instance_model)
    ):
        # The runner still has logs to hand over and there is time left to collect them. They
        # must be collected before the container is stopped, since that destroys the runner
        # along with everything it has buffered.
        return result

    jpd = get_job_provisioning_data(job_model)
    if jpd is not None and jpd.hostname is not None and jpd.ssh_port is not None:
        logger.debug("%s: stopping container", fmt(job_model))
        ssh_private_keys = get_instance_ssh_private_keys(instance_model)
        if not await _stop_container(job_model, jpd, ssh_private_keys):
            # Dangling containers (tasks) are cleared periodically on instance checks by
            # `remove_dangling_tasks_from_instance()`
            logger.warning(
                (
                    "%s: could not stop container, possibly due to a communication error."
                    " See debug logs for details."
                    " Ignoring, can attempt to remove the container later"
                ),
                fmt(job_model),
            )
    await common.run_async(get_ssh_connection_pool().drop_owner, JobOwner(job_model.id))

    (
        result.volume_update_rows,
        detach_result,
    ) = await _detach_job_volumes(
        job_model=job_model,
        instance_model=instance_model,
        job_provisioning_data=jpd,
    )
    result.detached_volumes = detach_result.detached_volumes
    if detach_result.set_volumes_detached_at:
        result.job_update_map["volumes_detached_at"] = NOW_PLACEHOLDER

    # If volumes could not be detached (e.g. the backend is not available), the job is processed
    # here again after it was unassigned. Its blocks must not be released twice.
    if job_model.instance_id is not None:
        _unassign_job_from_instance(
            job_model=job_model,
            instance_model=instance_model,
            result=result,
        )

    await _unset_registered(result=result, job_model=job_model)
    if detach_result.all_detached:
        result.job_update_map["status"] = _get_job_termination_status(job_model)
    return result


def _unassign_job_from_instance(
    job_model: JobModel,
    instance_model: InstanceModel,
    result: _ProcessResult,
) -> None:
    jrd = get_job_runtime_data(job_model)
    jpd = get_job_provisioning_data(job_model)
    instance_update_map = get_or_error(result.instance_update_map)
    job_blocks, _ = get_job_blocks(jrd)
    busy_blocks = instance_model.busy_blocks - job_blocks
    instance_update_map["busy_blocks"] = busy_blocks
    if instance_model.status != InstanceStatus.BUSY or jpd is None or not jpd.dockerized:
        if instance_model.status not in InstanceStatus.finished_statuses():
            instance_update_map["termination_reason"] = InstanceTerminationReason.JOB_FINISHED
            if instance_model.status != InstanceStatus.TERMINATING:
                instance_update_map["status"] = InstanceStatus.TERMINATING
                instance_update_map["skip_min_processing_interval"] = True
    elif not [j for j in instance_model.jobs if j.id != job_model.id]:
        instance_update_map["status"] = InstanceStatus.IDLE

    result.job_update_map["instance_id"] = None
    instance_update_map["last_job_processed_at"] = NOW_PLACEHOLDER
    result.unassign_event_message = (
        "Job unassigned from instance."
        f" Instance blocks: {busy_blocks}/{instance_model.total_blocks} busy"
    )


def _is_termination_started(job_model: JobModel) -> bool:
    """
    Whether an earlier pass has already asked the runner to stop the job or set the time its
    container is killed. A graceful stop with no stop duration limit sets no such time.
    """
    return job_model.remove_at is not None or (job_model.graceful_termination_attempts or 0) > 0


def _is_past_remove_at(job_model: JobModel) -> bool:
    """
    Whether the container is to be killed now, whatever the runner still has to hand over.
    Without `remove_at`, the job was stopped with no stop duration limit and is waited for until
    it exits.
    """
    return job_model.remove_at is not None and get_current_datetime() >= job_model.remove_at


def _is_aborted(job_model: JobModel) -> bool:
    """
    Whether the job is to be terminated without waiting for it to finish.

    The run's reason is checked too: the run pipeline does not update jobs that are already
    terminating, so a job of a run aborted after it was stopped keeps its graceful reason.
    """
    return (
        job_model.termination_reason == JobTerminationReason.ABORTED_BY_USER
        or job_model.run.termination_reason == RunTerminationReason.ABORTED_BY_USER
    )


def _is_interrupted(job_model: JobModel, instance_model: InstanceModel) -> bool:
    """
    Whether the instance was drained, or assigned to a job of the project that exports it, while
    the job was running or being stopped. Such a job is not given `stop_duration`, since it could
    then hold the instance for as long as it wants.
    """
    return (instance_model.drain or job_model.interrupt) and (
        job_model.termination_reason == JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY
        or job_model.graceful_termination_attempts is not None
    )


async def _should_wait_for_unregistration(job_model: JobModel, result: _ProcessResult) -> bool:
    """
    Whether to keep the job running until gateway replicas or, for an SMG worker, router replicas
    stop routing requests to it.

    Until then, stopping the job would fail the requests that they still send to it. The wait is
    capped by `unregister_deadline`, since a replica that cannot be reached keeps the job
    registered for as long as it stays unreachable.

    Other services need no wait. The in-server proxy routes requests only to running replicas,
    and a Dynamo worker unregisters itself from the router when it is asked to stop.
    """
    if job_model.registered:
        registered_on = "gateway replicas"
        replica_names = await _get_registered_gateway_replica_names(job_model)
    else:
        # A worker is never `registered`: it gets requests from the router, not from dstack-proxy
        registered_on = "router replicas"
        replica_names = await _get_smg_router_replicas_routing_to_worker(job_model)
    if len(replica_names) == 0:
        return False
    now = get_current_datetime()
    if job_model.unregister_deadline is None:
        result.job_update_map["unregister_deadline"] = now + JOB_UNREGISTER_TIMEOUT
        # The router sync has no such hint, but it syncs every few seconds anyway
        result.sync_gateway_replicas = job_model.registered
        return True
    if now < job_model.unregister_deadline:
        return True
    logger.warning(
        "%s: still registered on %s %s, terminating anyway",
        fmt(job_model),
        registered_on,
        ", ".join(replica_names),
    )
    return False


async def _get_registered_gateway_replica_names(job_model: JobModel) -> list[str]:
    async with get_session_ctx() as session:
        res = await session.execute(
            select(GatewayReplicaModel.name)
            .join(
                ServiceReplicaRegistrationModel,
                ServiceReplicaRegistrationModel.gateway_replica_id == GatewayReplicaModel.id,
            )
            .where(
                ServiceReplicaRegistrationModel.job_id == job_model.id,
                ServiceReplicaRegistrationModel.is_registered == True,
                # Only running gateway replicas are synced, the others would never unregister it
                GatewayReplicaModel.status == GatewayReplicaStatus.RUNNING,
            )
            .order_by(GatewayReplicaModel.name)
        )
        return list(res.scalars().all())


async def _get_smg_router_replicas_routing_to_worker(job_model: JobModel) -> list[str]:
    """
    Returns the names of the running SMG router replicas that may still route requests to the
    job, if it is a worker replica. The router sync removes it from them, since it isn't running.
    """
    run_spec = get_run_spec(job_model.run)
    configuration = run_spec.configuration
    # Only the first node of a replica is registered with the routers, see the router sync
    if job_model.job_num != 0 or get_synced_router_type(run_spec) != RouterType.SMG:
        return []
    assert isinstance(configuration, ServiceConfiguration)
    worker_group_names = {g.name for g in configuration.worker_replica_groups}
    if get_job_spec(job_model).replica_group not in worker_group_names:
        return []
    router_group_name = next(
        get_or_error(g.name) for g in configuration.replica_groups if g.router is not None
    )
    async with get_session_ctx() as session:
        res = await session.execute(
            select(JobModel)
            .where(
                JobModel.run_id == job_model.run_id,
                JobModel.status == JobStatus.RUNNING,
                JobModel.job_num == 0,
            )
            .options(
                load_only(
                    JobModel.id,
                    JobModel.project_id,
                    JobModel.run_id,
                    JobModel.job_name,
                    JobModel.status,
                    JobModel.job_spec_data,
                    JobModel.job_provisioning_data,
                    JobModel.job_runtime_data,
                ),
                joinedload(JobModel.project).load_only(
                    ProjectModel.id, ProjectModel.ssh_private_key
                ),
                joinedload(JobModel.instance)
                .load_only(InstanceModel.id, InstanceModel.remote_connection_info)
                .joinedload(InstanceModel.project)
                .load_only(ProjectModel.id, ProjectModel.ssh_private_key),
            )
        )
        router_jobs = [
            j for j in res.unique().scalars().all() if job_belongs_to_group(j, router_group_name)
        ]
    if len(router_jobs) == 0:
        return []
    routing_router_jobs = await smg.get_routers_routing_to_worker(
        router_jobs, worker_job=job_model, configuration=configuration
    )
    return sorted(j.job_name for j in routing_router_jobs)


def _has_logs_to_drain(job_model: JobModel) -> bool:
    """
    Whether the runner may still be holding logs for this job.

    `running_at` says the workload started, but it is only stamped by servers new enough to have
    the column, so `runner_timestamp` -- advanced on every successful pull -- covers jobs that
    were already running before the upgrade. A job that never started running has neither, and
    waiting for logs it cannot have would only delay its termination.
    """
    return job_model.running_at is not None or job_model.runner_timestamp is not None


async def _drain_job_logs(
    job_model: JobModel,
    instance_model: InstanceModel,
    job_update_map: _JobUpdateMap,
) -> bool:
    """
    Collects the logs the runner has buffered since the last pull.

    Returns whether the runner has nothing left to hand over, or cannot be asked at all -- the
    caller keeps the container alive until then, or until `remove_at` passes.
    """
    jpd = get_job_provisioning_data(job_model)
    if jpd is None:
        return True
    jrd = get_job_runtime_data(job_model)
    ssh_private_keys = get_instance_ssh_private_keys(instance_model)
    try:
        return await common.run_async(
            _pull_job_logs,
            ssh_private_keys,
            jpd,
            jrd,
            job_model,
            job_model.run,
            job_model,
            job_update_map,
        )
    except PeerConnectionError as e:
        # An unreachable runner has nothing left to give, and waiting out the deadline would
        # only delay terminating a job whose instance is likely gone already.
        logger.debug("%s: can't collect the last logs: %s", fmt(job_model), e)
        return True
    except client.RunnerError as e:
        # The runner answered, but not usefully. Collecting the logs is best-effort: the job is
        # being terminated either way, and retrying until the deadline would only delay it.
        logger.warning("%s: runner failed to hand over the last logs: %s", fmt(job_model), e)
        return True


@runner_ssh_tunnel
def _pull_job_logs(
    addresses: Mapping[int, client.LocalAddress],
    run_model: RunModel,
    job_model: JobModel,
    job_update_map: _JobUpdateMap,
) -> bool:
    runner_client = client.RunnerClient.from_address(addresses[DSTACK_RUNNER_HTTP_PORT])
    try:
        resp = runner_client.pull(job_model.id, job_model.runner_timestamp or 0)
    except client.RunnerJobSubmissionMismatchError:
        # Not a failure to report: the job's logs went away with the runner it was submitted to
        logger.debug("%s: runner no longer runs the job, no logs to collect", fmt(job_model))
        return True
    try:
        logs_services.write_logs(
            project=run_model.project,
            run_name=run_model.run_name,
            job_submission_id=job_model.id,
            runner_logs=resp.runner_logs,
            job_logs=resp.job_logs,
        )
    except logs_services.LogStorageError as e:
        # `runner_timestamp` is not advanced, so the same logs are pulled again on the next pass
        # instead of being lost.
        logger.error("%s: failed to write the last logs: %s", fmt(job_model), e)
        return False
    job_update_map["runner_timestamp"] = resp.last_updated
    # An old runner does not report `has_more`, and then there is no way to tell when the logs
    # are exhausted -- take what this pull returned and stop.
    return not resp.has_more


async def _process_job_volumes_detaching(
    job_model: JobModel,
    instance_model: InstanceModel,
) -> _ProcessResult:
    """
    Called after job's volumes have been soft detached to check if they are detached.
    Terminates the job when all the volumes are detached.
    If the volumes fail to detach, force detaches them.
    """
    result = _ProcessResult(instance_update_map=_InstanceUpdateMap())
    jpd = get_or_error(get_job_provisioning_data(job_model))
    (
        result.volume_update_rows,
        detach_result,
    ) = await _detach_job_volumes(
        job_model=job_model,
        instance_model=instance_model,
        job_provisioning_data=jpd,
    )
    result.detached_volumes = detach_result.detached_volumes
    if detach_result.all_detached:
        result.job_update_map["status"] = _get_job_termination_status(job_model)
    return result


async def _detach_job_volumes(
    job_model: JobModel,
    instance_model: InstanceModel,
    job_provisioning_data: Optional[JobProvisioningData],
) -> tuple[list[_VolumeUpdateRow], _VolumeDetachResult]:
    volume_models = await _load_job_volume_models(
        job_model=job_model, instance_model=instance_model
    )
    volume_update_rows = _get_volume_update_rows(volume_models)
    if len(volume_models) == 0:
        return volume_update_rows, _VolumeDetachResult(all_detached=True)

    if job_provisioning_data is None:
        return volume_update_rows, _VolumeDetachResult(all_detached=True)

    logger.info("Detaching volumes: %s", [v.name for v in volume_models])
    detach_result = await _detach_volumes_from_job_instance(
        job_model=job_model,
        instance_model=instance_model,
        volume_models=volume_models,
        jpd=job_provisioning_data,
        run_termination_reason=job_model.run.termination_reason,
    )
    return volume_update_rows, detach_result


async def _unset_registered(result: _ProcessResult, job_model: JobModel) -> None:
    if job_model.registered:
        result.job_update_map["registered"] = False


def _get_job_termination_status(job_model: JobModel) -> JobStatus:
    if job_model.termination_reason is not None:
        return job_model.termination_reason.to_status()
    return JobStatus.FAILED


def _get_volume_update_rows(volume_models: list[VolumeModel]) -> list[_VolumeUpdateRow]:
    return [
        {
            "id": volume_model.id,
            "last_job_processed_at": NOW_PLACEHOLDER,
        }
        for volume_model in volume_models
    ]


async def _stop_container(
    job_model: JobModel,
    job_provisioning_data: JobProvisioningData,
    ssh_private_keys: tuple[str, Optional[str]],
) -> bool:
    if job_provisioning_data.dockerized:
        try:
            return await common.run_async(
                _shim_submit_stop,
                ssh_private_keys,
                job_provisioning_data,
                None,
                job_model,
                job_model,
            )
        except PeerConnectionError as e:
            logger.debug("%s: can't stop container, shim is unreachable: %s", fmt(job_model), e)
            return False
    return True


@runner_ssh_tunnel
def _shim_submit_stop(addresses: Mapping[int, client.LocalAddress], job_model: JobModel) -> bool:
    shim_client = client.ShimClient.from_address(addresses[DSTACK_SHIM_HTTP_PORT])

    try:
        resp = shim_client.healthcheck()
        if resp is None:
            logger.debug("%s: can't stop container, shim is not available yet", fmt(job_model))
            return False

        if shim_client.is_api_v2_supported():
            reason = (
                None
                if job_model.termination_reason is None
                else job_model.termination_reason.value
            )
            shim_client.terminate_task(
                task_id=job_model.id,
                reason=reason,
                message=job_model.termination_reason_message,
                timeout=0,
            )
            if not settings.SERVER_KEEP_SHIM_TASKS:
                shim_client.remove_task(task_id=job_model.id)
        else:
            shim_client.stop(force=True)
    except client.ShimResponseError as e:
        # The job is being terminated either way; dangling tasks are cleared later
        # by `remove_dangling_tasks_from_instance()` on instance checks.
        logger.warning("%s: shim failed to stop the container: %s", fmt(job_model), e)
        return False
    return True


async def _detach_volumes_from_job_instance(
    job_model: JobModel,
    instance_model: InstanceModel,
    volume_models: list[VolumeModel],
    jpd: JobProvisioningData,
    run_termination_reason: Optional[RunTerminationReason],
) -> _VolumeDetachResult:
    job_spec = get_job_spec(job_model)
    async with backends_cache.lease_project_backend_by_type(
        project=instance_model.project,
        backend_type=jpd.backend,
    ) as backend:
        if backend is None:
            logger.error(
                "Failed to detach volumes from %s. Backend not available.", instance_model.name
            )
            return _VolumeDetachResult(all_detached=False)

        detached_volumes = []
        all_detached = True
        for volume_model in volume_models:
            detached = await _detach_volume_from_job_instance(
                backend=backend,
                job_model=job_model,
                jpd=jpd,
                job_spec=job_spec,
                instance_model=instance_model,
                volume_model=volume_model,
                run_termination_reason=run_termination_reason,
            )
            if detached:
                detached_volumes.append(volume_model)
            else:
                all_detached = False

    return _VolumeDetachResult(
        all_detached=all_detached,
        detached_volumes=detached_volumes,
        set_volumes_detached_at=job_model.volumes_detached_at is None,
    )


async def _detach_volume_from_job_instance(
    backend: Backend,
    job_model: JobModel,
    jpd: JobProvisioningData,
    job_spec: JobSpec,
    instance_model: InstanceModel,
    volume_model: VolumeModel,
    run_termination_reason: Optional[RunTerminationReason],
) -> bool:
    detached = True
    volume = volume_model_to_volume(volume_model)
    if volume.provisioning_data is None or not volume.provisioning_data.detachable:
        return detached
    compute = backend.compute()
    assert isinstance(compute, ComputeWithVolumeSupport)
    try:
        if job_model.volumes_detached_at is None:
            await common.run_async(
                compute.detach_volume,
                volume=volume,
                provisioning_data=jpd,
                force=False,
            )
            detached = await common.run_async(
                compute.is_volume_detached,
                volume=volume,
                provisioning_data=jpd,
            )
        else:
            detached = await common.run_async(
                compute.is_volume_detached,
                volume=volume,
                provisioning_data=jpd,
            )
            if not detached and _should_force_detach_volume(
                job_model=job_model,
                run_termination_reason=run_termination_reason,
                volume_detach_duration=job_spec.volume_detach_duration,
            ):
                logger.info(
                    "Force detaching volume %s from %s",
                    volume_model.name,
                    instance_model.name,
                )
                await common.run_async(
                    compute.detach_volume,
                    volume=volume,
                    provisioning_data=jpd,
                    force=True,
                )
    except BackendError as e:
        logger.error(
            "Failed to detach volume %s from %s: %s",
            volume_model.name,
            instance_model.name,
            repr(e),
        )
    except Exception:
        logger.exception(
            "Got exception when detaching volume %s from instance %s",
            volume_model.name,
            instance_model.name,
        )
    return detached


_MIN_FORCE_DETACH_WAIT_PERIOD = timedelta(seconds=60)


def _should_force_detach_volume(
    job_model: JobModel,
    run_termination_reason: Optional[RunTerminationReason],
    volume_detach_duration: Optional[int],
) -> bool:
    now = get_current_datetime()
    return (
        job_model.volumes_detached_at is not None
        and now > job_model.volumes_detached_at + _MIN_FORCE_DETACH_WAIT_PERIOD
        and (
            job_model.termination_reason == JobTerminationReason.ABORTED_BY_USER
            or run_termination_reason == RunTerminationReason.ABORTED_BY_USER
            or volume_detach_duration is not None
            and now > job_model.volumes_detached_at + timedelta(seconds=volume_detach_duration)
        )
    )


def _get_related_instance_lock_owner(job_id: uuid.UUID) -> str:
    return f"{JobTerminatingPipeline.__name__}:{job_id}"
