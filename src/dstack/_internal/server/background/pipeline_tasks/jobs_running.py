import asyncio
import enum
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Iterable, Optional, Sequence

from sqlalchemy import and_, exists, false, func, or_, select, true, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, contains_eager, joinedload, load_only, selectinload

from dstack._internal.core.consts import DSTACK_RUNNER_HTTP_PORT, DSTACK_SHIM_HTTP_PORT
from dstack._internal.core.models.common import (
    NetworkMode,
    RegistryAuth,
    validate_json_extra_ignore,
)
from dstack._internal.core.models.configurations import (
    DevEnvironmentConfiguration,
    ServiceConfiguration,
)
from dstack._internal.core.models.files import FileArchiveMapping
from dstack._internal.core.models.gateways import GatewayReplicaStatus
from dstack._internal.core.models.instances import InstanceStatus
from dstack._internal.core.models.metrics import Metric
from dstack._internal.core.models.profiles import StartupOrder
from dstack._internal.core.models.repos import RemoteRepoCreds
from dstack._internal.core.models.runs import (
    ClusterInfo,
    ImagePullProgress,
    Job,
    JobProvisioningData,
    JobRuntimeData,
    JobStatus,
    JobSubmission,
    JobTerminationReason,
    Run,
    RunSpec,
    RunStatus,
)
from dstack._internal.core.models.volumes import InstanceMountPoint, Volume, VolumeMountPoint
from dstack._internal.server import settings as server_settings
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
    log_lock_token_mismatch,
    resolve_now_placeholders,
    set_processed_update_map_fields,
    set_unlock_update_map_fields,
)
from dstack._internal.server.background.pipeline_tasks.common import get_provisioning_timeout
from dstack._internal.server.db import get_db, get_session_ctx
from dstack._internal.server.models import (
    ExportedFleetModel,
    FleetModel,
    GatewayModel,
    GatewayReplicaModel,
    ImportModel,
    InstanceModel,
    JobModel,
    ProbeModel,
    ProjectModel,
    RepoModel,
    RunModel,
    UserModel,
)
from dstack._internal.server.schemas.runner import TaskStatus
from dstack._internal.server.services import events
from dstack._internal.server.services import files as files_services
from dstack._internal.server.services import logs as logs_services
from dstack._internal.server.services.backends.provisioning import (
    get_instance_specific_gpu_devices,
    get_instance_specific_mounts,
    resolve_provisioning_image,
)
from dstack._internal.server.services.gateways import (
    get_gateway_replica_models,
    skip_gateway_replicas_min_processing_interval,
)
from dstack._internal.server.services.instances import (
    get_instance_remote_connection_info,
    get_instance_ssh_private_keys,
)
from dstack._internal.server.services.jobs import (
    emit_job_status_change_event,
    find_job,
    get_extra_authorized_keys,
    get_job_attached_volumes,
    get_job_runtime_data,
    get_job_spec,
    interpolate_job_spec_secrets,
    is_master_job,
    job_model_to_job_submission,
)
from dstack._internal.server.services.jobs.server_connection import (
    job_server_connections_pool,
)
from dstack._internal.server.services.locking import get_locker
from dstack._internal.server.services.logging import fmt
from dstack._internal.server.services.metrics import get_job_metrics
from dstack._internal.server.services.pipelines import PipelineHinterProtocol
from dstack._internal.server.services.repos import (
    get_code_model,
    get_repo_creds,
    repo_model_to_repo_head_with_creds,
)
from dstack._internal.server.services.runner import client
from dstack._internal.server.services.runner.ssh import runner_ssh_tunnel
from dstack._internal.server.services.runs import is_job_ready, run_model_to_run
from dstack._internal.server.services.runs.spec import run_spec_has_replica_ip_refs
from dstack._internal.server.services.secrets import get_project_secrets_mapping
from dstack._internal.server.services.storage import get_default_storage
from dstack._internal.server.utils import tracing
from dstack._internal.utils.common import get_current_datetime, get_or_error, run_async
from dstack._internal.utils.interpolator import InterpolatorError
from dstack._internal.utils.logging import get_logger
from dstack._internal.utils.nodes_interpolator import (
    GroupsIpMember,
    find_groups_ip_refs,
    interpolate_groups_ip_address,
    interpolate_groups_replica_ip_address,
    validate_groups_ref_bounds,
    validate_groups_ref_member,
    validate_groups_refs,
)

logger = get_logger(__name__)


JOB_STATUSES_WITH_MIN_PROCESSING_INTERVAL = [JobStatus.PROVISIONING, JobStatus.PULLING]

JOB_DISCONNECTED_RETRY_TIMEOUT = timedelta(
    seconds=server_settings.SERVER_JOB_DISCONNECTED_RETRY_TIMEOUT_SECONDS
)
"""`The minimum time before terminating active job in case of connectivity issues."""

MAX_DURATION_ENFORCEMENT_GRACE = timedelta(minutes=2)
"""How long the server waits past `max_duration` before terminating the job itself.
The runner enforces `max_duration` too and does it gracefully, so it normally stops the job
well within the grace period. The server only steps in when the runner failed to.
"""


@dataclass
class JobRunningPipelineItem(PipelineItem):
    status: JobStatus
    replica_num: int


class JobRunningPipeline(Pipeline[JobRunningPipelineItem]):
    def __init__(
        self,
        workers_num: int = 20,
        queue_lower_limit_factor: float = 0.5,
        queue_upper_limit_factor: float = 2.0,
        min_processing_interval: timedelta = timedelta(seconds=5),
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
        self.__heartbeater = Heartbeater[JobRunningPipelineItem](
            model_type=JobModel,
            lock_timeout=self._lock_timeout,
            heartbeat_trigger=self._heartbeat_trigger,
        )
        self.__fetcher = JobRunningFetcher(
            queue=self._queue,
            queue_desired_minsize=self._queue_desired_minsize,
            min_processing_interval=self._min_processing_interval,
            lock_timeout=self._lock_timeout,
            heartbeater=self._heartbeater,
        )
        self.__workers = [
            JobRunningWorker(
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
    def _heartbeater(self) -> Heartbeater[JobRunningPipelineItem]:
        return self.__heartbeater

    @property
    def _fetcher(self) -> Fetcher[JobRunningPipelineItem]:
        return self.__fetcher

    @property
    def _workers(self) -> Sequence["JobRunningWorker"]:
        return self.__workers


class JobRunningFetcher(Fetcher[JobRunningPipelineItem]):
    def __init__(
        self,
        queue: asyncio.Queue[JobRunningPipelineItem],
        queue_desired_minsize: int,
        min_processing_interval: timedelta,
        lock_timeout: timedelta,
        heartbeater: Heartbeater[JobRunningPipelineItem],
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

    @tracing.instrument_pipeline_task("JobRunningFetcher.fetch")
    async def fetch(self, limit: int) -> list[JobRunningPipelineItem]:
        job_lock, _ = get_locker(get_db().dialect_name).get_lockset(JobModel.__tablename__)
        async with job_lock:
            async with get_session_ctx() as session:
                now = get_current_datetime()
                res = await session.execute(
                    select(JobModel)
                    .join(JobModel.run)
                    .where(
                        JobModel.status.in_(
                            [JobStatus.PROVISIONING, JobStatus.PULLING, JobStatus.RUNNING]
                        ),
                        or_(
                            # Process provisioning and pulling jobs quicker for low-latency provisioning.
                            # Active jobs processing can be less frequent to minimize contention with `RunPipeline`.
                            and_(
                                JobModel.status.in_(JOB_STATUSES_WITH_MIN_PROCESSING_INTERVAL),
                                JobModel.last_processed_at <= now - self._min_processing_interval,
                            ),
                            and_(
                                JobModel.status.not_in(JOB_STATUSES_WITH_MIN_PROCESSING_INTERVAL),
                                JobModel.last_processed_at
                                <= now - self._min_processing_interval * 2,
                            ),
                            JobModel.skip_min_processing_interval == True,
                        ),
                        or_(
                            and_(
                                # Do not try to lock jobs if the run is waiting for the lock or terminating,
                                # but allow retrying jobs whose own lock is stale because
                                # the run pipeline cannot reclaim stale job locks, and allow jobs with
                                # skip_min_processing_interval set to speed up provisioning.
                                or_(
                                    RunModel.lock_owner.is_(None),
                                    JobModel.skip_min_processing_interval == True,
                                ),
                                RunModel.status.not_in([RunStatus.TERMINATING]),
                                JobModel.lock_expires_at.is_(None),
                            ),
                            JobModel.lock_expires_at < now,
                        ),
                        or_(
                            JobModel.lock_owner.is_(None),
                            JobModel.lock_owner == JobRunningPipeline.__name__,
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
                            JobModel.status,
                            JobModel.replica_num,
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
                    job_model.lock_owner = JobRunningPipeline.__name__
                    job_model.skip_min_processing_interval = False
                    items.append(
                        JobRunningPipelineItem(
                            __tablename__=JobModel.__tablename__,
                            id=job_model.id,
                            lock_expires_at=lock_expires_at,
                            lock_token=lock_token,
                            prev_lock_expired=prev_lock_expired,
                            status=job_model.status,
                            replica_num=job_model.replica_num,
                        )
                    )
                await session.commit()
        return items


class JobRunningWorker(Worker[JobRunningPipelineItem]):
    def __init__(
        self,
        queue: asyncio.Queue[JobRunningPipelineItem],
        heartbeater: Heartbeater[JobRunningPipelineItem],
        pipeline_hinter: PipelineHinterProtocol,
    ) -> None:
        super().__init__(
            queue=queue,
            heartbeater=heartbeater,
            pipeline_hinter=pipeline_hinter,
        )

    @tracing.instrument_pipeline_task("JobRunningWorker.process")
    async def process(self, item: JobRunningPipelineItem):
        context = await _load_process_context(item=item)
        if context is None:
            log_lock_token_mismatch(logger, item)
            return

        result = await _process_running_job(context=context)
        await _apply_process_result(
            item=item,
            job_model=context.job_model,
            run_model=context.run_model,
            result=result,
        )
        new_status = result.job_update_map.get("status")
        if new_status == JobStatus.PULLING:
            self._pipeline_hinter.hint_fetch(JobModel.__name__)
        # Hint run pipeline for fast run transition to RUNNING status.
        if new_status == JobStatus.RUNNING and context.job_model.run.status != RunStatus.RUNNING:
            self._pipeline_hinter.hint_fetch(RunModel.__name__)
        if context.run_model.gateway_id is not None and result.job_update_map.get("registered"):
            self._pipeline_hinter.hint_fetch(GatewayReplicaModel.__name__)


@dataclass
class _ProcessContext:
    job_model: JobModel
    run_model: RunModel
    run: Run
    job: Job
    job_submission: JobSubmission
    job_provisioning_data: Optional[JobProvisioningData]
    instance_access_revoked: bool
    server_ssh_private_keys: Optional[tuple[str, Optional[str]]] = None

    @property
    def repo_model(self) -> RepoModel:
        return self.run_model.repo

    @property
    def project(self) -> ProjectModel:
        return self.run_model.project


class _JobUpdateMap(ItemUpdateMap, total=False):
    status: JobStatus
    termination_reason: Optional[JobTerminationReason]
    termination_reason_message: Optional[str]
    job_provisioning_data: Optional[str]
    job_runtime_data: Optional[str]
    runner_timestamp: Optional[int]
    running_at: UpdateMapDateTime
    disconnected_at: Optional[datetime]
    inactivity_secs: Optional[int]
    exit_status: Optional[int]
    ready: bool
    registered: bool
    image_pull_progress: Optional[str]
    skip_min_processing_interval: bool


@dataclass
class _ProcessResult:
    job_update_map: _JobUpdateMap = field(default_factory=_JobUpdateMap)
    new_probe_models: list[ProbeModel] = field(default_factory=list)


async def _load_process_context(item: JobRunningPipelineItem) -> Optional[_ProcessContext]:
    async with get_session_ctx() as session:
        job_model = await _refetch_locked_job_model(session=session, item=item)
        if job_model is None:
            return None
        if item.status == JobStatus.RUNNING:
            # RUNNING jobs don't access run.jobs — skip loading sibling jobs entirely.
            run_model = await _fetch_run_model(
                session=session, run_id=job_model.run_id, include_gateway=True
            )
            run = run_model_to_run(run_model, include_sensitive=True, include_jobs=False)
            job = Job(
                job_spec=get_job_spec(job_model),
                job_submissions=[job_model_to_job_submission(job_model)],
            )
        else:
            # PROVISIONING/PULLING jobs need same-replica siblings for cluster
            # coordination, plus all non-terminated jobs of the run when commands
            # reference other replicas' IPs. _fetch_run_model handles both.
            run_spec = validate_json_extra_ignore(RunSpec, job_model.run.run_spec)
            run_model = await _fetch_run_model(
                session=session,
                run_id=job_model.run_id,
                replica_num=item.replica_num,
                run_spec=run_spec,
            )
            run = run_model_to_run(run_model, include_sensitive=True)
            job = find_job(run.jobs, job_model.replica_num, job_model.job_num)
        instance_access_revoked = await _is_instance_access_revoked(session, job_model)
        job_submission = job_model_to_job_submission(job_model)
        server_ssh_private_keys = get_instance_ssh_private_keys(get_or_error(job_model.instance))
        return _ProcessContext(
            job_model=job_model,
            run_model=run_model,
            run=run,
            job=job,
            job_submission=job_submission,
            job_provisioning_data=job_submission.job_provisioning_data,
            instance_access_revoked=instance_access_revoked,
            server_ssh_private_keys=server_ssh_private_keys,
        )


async def _process_running_job(context: _ProcessContext) -> _ProcessResult:
    result = _ProcessResult()
    if context.instance_access_revoked:
        _terminate_job(
            job_model=context.job_model,
            job_update_map=result.job_update_map,
            termination_reason=JobTerminationReason.INSTANCE_ACCESS_REVOKED,
            termination_reason_message=(
                "The instance is no longer imported into the job's project"
            ),
        )
        return result

    if context.job_provisioning_data is None:
        logger.error("%s: job_provisioning_data of an active job is None", fmt(context.job_model))
        _terminate_job(
            job_model=context.job_model,
            job_update_map=result.job_update_map,
            termination_reason=JobTerminationReason.TERMINATED_BY_SERVER,
            termination_reason_message=(
                "Unexpected server error: job_provisioning_data of an active job is None"
            ),
        )
        return result

    if context.job_model.status == JobStatus.PROVISIONING:
        await _process_provisioning_status(context=context, result=result)
    elif context.job_model.status == JobStatus.PULLING:
        await _process_pulling_status(context=context, result=result)
    elif context.job_model.status == JobStatus.RUNNING:
        if _server_access_enabled(context):
            await job_server_connections_pool.ensure(
                context.job_model,
                context.job_submission.job_runtime_data,
            )
        await _process_running_status(context=context, result=result)

    if _get_result_status(context.job_model, result) == JobStatus.RUNNING:
        if context.job_model.status != JobStatus.RUNNING:
            _initialize_running_job_probes(
                job_model=context.job_model,
                job=context.job,
                result=result,
            )
        await _maybe_register_replica(context=context, result=result)
        await _maybe_bind_endpoint(context=context, result=result)
        await _maybe_bind_direct_origin(context=context, result=result)
        await _check_gpu_utilization(context=context, result=result)
        _check_service_registration(context=context, result=result)
    elif _server_access_enabled(context) and context.job_model.status == JobStatus.RUNNING:
        # Removing on PROVISIONING/PULLING iterations would reset the failure time
        # tracked by the pool, breaking retry_timed_out()
        await job_server_connections_pool.remove(context.job_model.id)
    if _get_result_status(context.job_model, result) == JobStatus.TERMINATING:
        await _maybe_release_endpoint(context=context, result=result)
        await _maybe_release_direct_origin(context=context, result=result)
    return result


async def _refetch_locked_job_model(
    session: AsyncSession, item: JobRunningPipelineItem
) -> Optional[JobModel]:
    res = await session.execute(
        select(JobModel)
        .where(
            JobModel.id == item.id,
            JobModel.lock_token == item.lock_token,
        )
        .options(joinedload(JobModel.instance).joinedload(InstanceModel.project))
        .options(joinedload(JobModel.project))
        .options(joinedload(JobModel.probes).load_only(ProbeModel.success_streak))
        .options(
            joinedload(JobModel.run).load_only(RunModel.id, RunModel.run_spec, RunModel.status)
        )
        .options(selectinload(JobModel.service_replica_registrations))
        .execution_options(populate_existing=True)
    )
    return res.unique().scalar_one_or_none()


async def _fetch_run_model(
    session: AsyncSession,
    run_id: uuid.UUID,
    replica_num: Optional[int] = None,
    run_spec: Optional[RunSpec] = None,
    include_gateway: bool = False,
) -> RunModel:
    """Fetch run model with related project, user, repo, and fleet.

    Args:
        replica_num: If None, skip loading jobs (for RUNNING jobs that don't need siblings).
            If set, load only latest-submission jobs for that replica (for PROVISIONING/PULLING
            jobs that need same-replica siblings for cluster coordination). When any command
            contains ${{ groups[i].replicas[j].IP_ADDRESS }}, all non-terminated
            latest-submission jobs for the run are loaded so sibling replica IPs are visible.
            run_spec: Required whenever `replica_num` is set. Used to detect replica IP refs.
    """
    query = (
        select(RunModel)
        .where(RunModel.id == run_id)
        .options(joinedload(RunModel.project))
        .options(joinedload(RunModel.user))
        .options(joinedload(RunModel.repo))
        .options(joinedload(RunModel.fleet).load_only(FleetModel.id, FleetModel.name))
    )
    if include_gateway:
        query = query.options(
            joinedload(RunModel.gateway)
            .selectinload(GatewayModel.gateway_replicas)
            .load_only(GatewayReplicaModel.id, GatewayReplicaModel.status),
        ).options(
            joinedload(RunModel.gateway)
            .joinedload(GatewayModel.gateway_replica)
            .load_only(GatewayReplicaModel.id, GatewayReplicaModel.status),
        )
    if replica_num is not None:
        assert run_spec is not None, "run_spec must be provided when replica_num is set"
        load_all_replicas = run_spec_has_replica_ip_refs(run_spec)

        latest_submissions_sq = (
            select(
                JobModel.run_id.label("run_id"),
                JobModel.replica_num.label("replica_num"),
                JobModel.job_num.label("job_num"),
                func.max(JobModel.submission_num).label("max_submission_num"),
            )
            .where(
                JobModel.run_id == run_id,
                # Replica-IP interpolation needs sibling replicas.
                # Other runs load only the job's own replica.
                true() if load_all_replicas else JobModel.replica_num == replica_num,
            )
            .group_by(JobModel.run_id, JobModel.replica_num, JobModel.job_num)
            .subquery()
        )
        job_alias = aliased(JobModel)
        query = (
            query.join(job_alias, job_alias.run_id == RunModel.id)
            .join(
                latest_submissions_sq,
                onclause=and_(
                    job_alias.run_id == latest_submissions_sq.c.run_id,
                    job_alias.replica_num == latest_submissions_sq.c.replica_num,
                    job_alias.job_num == latest_submissions_sq.c.job_num,
                    job_alias.submission_num == latest_submissions_sq.c.max_submission_num,
                    # When loading all replicas, drop terminated rows so
                    # accumulated scale-down history doesn't bloat the load.
                    # Own-replica loads are already restricted above, so this
                    # filter is a no-op for them.
                    or_(
                        false() if load_all_replicas else true(),
                        ~job_alias.status.in_(JobStatus.finished_statuses())
                        & (job_alias.status != JobStatus.TERMINATING),
                    ),
                ),
            )
            .options(contains_eager(RunModel.jobs, alias=job_alias))
        )
    res = await session.execute(query)
    return res.unique().scalar_one()


async def _is_instance_access_revoked(session: AsyncSession, job_model: JobModel) -> bool:
    if job_model.instance is None or job_model.instance.project_id == job_model.project_id:
        return False
    return not (
        await session.execute(
            select(
                exists().where(
                    ImportModel.project_id == job_model.project_id,
                    ImportModel.export_id == ExportedFleetModel.export_id,
                    ExportedFleetModel.fleet_id == job_model.instance.fleet_id,
                )
            )
        )
    ).scalar()


async def _process_provisioning_status(
    context: _ProcessContext,
    result: _ProcessResult,
) -> None:
    job_provisioning_data = get_or_error(context.job_provisioning_data)
    server_ssh_private_keys = get_or_error(context.server_ssh_private_keys)

    if job_provisioning_data.hostname is None:
        _wait_for_instance_provisioning_data(context.job_model, result)
        return
    if _should_wait_for_other_nodes(context.run, context.job, context.job_model):
        return

    if job_provisioning_data.dockerized:
        logger.debug(
            "%s: process provisioning job with shim, age=%s",
            fmt(context.job_model),
            context.job_submission.age,
        )
        async with get_session_ctx() as session:
            volumes = await get_job_attached_volumes(
                session=session,
                project=context.project,
                run_spec=context.run.run_spec,
                job_num=context.job.job_spec.job_num,
                job_provisioning_data=job_provisioning_data,
            )
            secrets = await get_project_secrets_mapping(session=session, project=context.project)
        # The shim pulls the image with the interpolated `registry_auth`
        if not _interpolate_secrets_or_terminate(context, result, secrets):
            return
        extra_authorized_keys = get_extra_authorized_keys(context.run.run_spec)
        public_keys = [context.project.ssh_public_key.strip(), *extra_authorized_keys]
        # Host access, unlike container access, is all or nothing -- the user key is added to
        # the host only if they are allowed to bypass the SSH proxy
        ssh_user: Optional[str] = None
        user_ssh_key: Optional[str] = None
        if not server_settings.SSHPROXY_ENFORCED:
            ssh_user = job_provisioning_data.username
            user_ssh_key = get_or_error(context.run.run_spec.ssh_key_pub).strip()
        try:
            success = await run_async(
                _process_provisioning_with_shim,
                server_ssh_private_keys,
                job_provisioning_data,
                None,
                run=context.run,
                job_model=context.job_model,
                jrd=get_job_runtime_data(context.job_model),
                jpd=job_provisioning_data,
                volumes=volumes,
                registry_auth=context.job.job_spec.registry_auth,
                public_keys=public_keys,
                ssh_user=ssh_user,
                ssh_key=user_ssh_key,
            )
        except client.PeerConnectionError as e:
            # Expected while the instance is still booting
            logger.debug("%s: shim is unreachable: %s", fmt(context.job_model), e)
            success = False
        except client.ShimResponseError as e:
            logger.warning(
                "%s: shim did not accept the task submission: %s", fmt(context.job_model), e
            )
            success = False
        if success:
            _set_job_status(context.job_model, result, JobStatus.PULLING)
            result.job_update_map["skip_min_processing_interval"] = True
            return
    else:
        logger.debug(
            "%s: process provisioning job without shim, age=%s",
            fmt(context.job_model),
            context.job_submission.age,
        )
        try:
            if await run_async(
                _is_runner_available,
                server_ssh_private_keys,
                job_provisioning_data,
                None,
            ):
                runner_submission = await _prepare_runner_submission(context, result)
                if runner_submission is None:
                    # The runner is up, so the provisioning timeout below does not apply
                    # while waiting for other jobs.
                    return
                if not await _ensure_job_server_connection(context, result):
                    return
                file_archives = await _get_job_file_archives(
                    archive_mappings=context.job.job_spec.file_archives,
                    user=context.run_model.user,
                )
                code = await _get_job_code(
                    project=context.project,
                    repo=context.repo_model,
                    code_hash=_get_repo_code_hash(context.run, context.job),
                )
                submit_result = await run_async(
                    _submit_job_to_runner,
                    server_ssh_private_keys,
                    job_provisioning_data,
                    None,
                    run=context.run,
                    job_model=context.job_model,
                    job=context.job,
                    jrd=get_job_runtime_data(context.job_model),
                    cluster_info=runner_submission.cluster_info,
                    code=code,
                    file_archives=file_archives,
                    repo_credentials=runner_submission.repo_creds,
                    success_if_not_available=False,
                )
                _apply_submit_job_to_runner_result(
                    job_model=context.job_model,
                    result=result,
                    submit_result=submit_result,
                )
                if submit_result.success:
                    return
        except client.PeerConnectionError as e:
            # Expected while the instance is still booting
            logger.debug("%s: runner is unreachable: %s", fmt(context.job_model), e)
        except client.RunnerResponseError as e:
            logger.warning("%s: runner healthcheck failed: %s", fmt(context.job_model), e)

    provisioning_timeout = get_provisioning_timeout(
        backend_type=job_provisioning_data.get_base_backend(),
        instance_type_name=job_provisioning_data.instance_type.name,
    )
    if context.job_submission.age > provisioning_timeout:
        _terminate_job(
            job_model=context.job_model,
            job_update_map=result.job_update_map,
            termination_reason=JobTerminationReason.WAITING_RUNNER_LIMIT_EXCEEDED,
            termination_reason_message=(
                f"Runner did not become available within {provisioning_timeout.total_seconds()}s."
                f" Job submission age: {context.job_submission.age.total_seconds()}s)"
            ),
        )


async def _process_pulling_status(
    context: _ProcessContext,
    result: _ProcessResult,
) -> None:
    job_provisioning_data = get_or_error(context.job_provisioning_data)
    server_ssh_private_keys = get_or_error(context.server_ssh_private_keys)

    logger.debug(
        "%s: process pulling job with shim, age=%s",
        fmt(context.job_model),
        context.job_submission.age,
    )
    try:
        shim_state = await run_async(
            _sync_shim_pulling_state,
            server_ssh_private_keys,
            job_provisioning_data,
            None,
            job_model=context.job_model,
            jrd=_get_result_job_runtime_data(context.job_model, result),
        )

        if shim_state.job_runtime_data is not None:
            _set_job_runtime_data(result, shim_state.job_runtime_data)

        if shim_state.image_pull_progress is not None:
            result.job_update_map["image_pull_progress"] = (
                shim_state.image_pull_progress.model_dump_json()
            )

        if shim_state.state == _ShimPullingState.WAITING:
            _reset_disconnected_at(context.job_model, result)
            return

        if shim_state.state == _ShimPullingState.FAILED:
            logger.warning(
                "%s: failed due to %s, age=%s",
                fmt(context.job_model),
                get_or_error(shim_state.termination_reason).value,
                context.job_submission.age,
            )
            _terminate_job(
                job_model=context.job_model,
                job_update_map=result.job_update_map,
                termination_reason=get_or_error(shim_state.termination_reason),
                termination_reason_message=get_or_error(shim_state.termination_reason_message),
            )
            return

        # _ShimPullingState.READY
        job_runtime_data = _get_result_job_runtime_data(context.job_model, result)
        if not await run_async(
            _is_runner_available,
            server_ssh_private_keys,
            job_provisioning_data,
            job_runtime_data,
        ):
            _reset_disconnected_at(context.job_model, result)
            return

        runner_submission = await _prepare_runner_submission(context, result)
        if runner_submission is None:
            _reset_disconnected_at(context.job_model, result)
            return
        if not await _ensure_job_server_connection(context, result):
            return
        file_archives = await _get_job_file_archives(
            archive_mappings=context.job.job_spec.file_archives,
            user=context.run_model.user,
        )
        code = await _get_job_code(
            project=context.project,
            repo=context.repo_model,
            code_hash=_get_repo_code_hash(context.run, context.job),
        )
        submit_result = await run_async(
            _submit_job_to_runner,
            server_ssh_private_keys,
            job_provisioning_data,
            job_runtime_data,
            run=context.run,
            job_model=context.job_model,
            job=context.job,
            jrd=job_runtime_data,
            cluster_info=runner_submission.cluster_info,
            code=code,
            file_archives=file_archives,
            repo_credentials=runner_submission.repo_creds,
            success_if_not_available=True,
        )
        _apply_submit_job_to_runner_result(
            job_model=context.job_model,
            result=result,
            submit_result=submit_result,
        )
        if submit_result.success:
            _reset_disconnected_at(context.job_model, result)
            return
    except client.PeerConnectionError as e:
        logger.debug("%s: instance is unreachable: %s", fmt(context.job_model), e)
    except (client.ShimResponseError, client.RunnerResponseError) as e:
        # Same outcome as a connection error, but the cause is logged instead of being
        # silently indistinguishable.
        logger.warning("%s: shim or runner answered unusably: %s", fmt(context.job_model), e)

    # The peer could not be reached, or it is READY but the runner submit failed
    _handle_instance_unreachable(context, result, job_provisioning_data)


async def _process_running_status(
    context: _ProcessContext,
    result: _ProcessResult,
) -> None:
    job_provisioning_data = get_or_error(context.job_provisioning_data)
    server_ssh_private_keys = get_or_error(context.server_ssh_private_keys)

    logger.debug(
        "%s: process running job, age=%s",
        fmt(context.job_model),
        context.job_submission.age,
    )
    # Checked before pulling the runner: the runner may be stuck or unreachable, and that is
    # exactly when server-side enforcement is needed.
    if _terminate_if_max_duration_exceeded(context, result):
        return
    try:
        process_running_result = await run_async(
            _process_running,
            server_ssh_private_keys,
            job_provisioning_data,
            context.job_submission.job_runtime_data,
            run_model=context.run_model,
            job_model=context.job_model,
        )
    except client.PeerConnectionError as e:
        logger.debug("%s: instance is unreachable: %s", fmt(context.job_model), e)
        _handle_instance_unreachable(context, result, job_provisioning_data)
        return
    except client.RunnerResponseError as e:
        # Same outcome as a connection error, but the cause is logged instead of being
        # silently indistinguishable.
        logger.warning(
            "%s: runner failed to serve the pull request: %s", fmt(context.job_model), e
        )
        _handle_instance_unreachable(context, result, job_provisioning_data)
        return

    result.job_update_map.update(process_running_result.job_update_map)
    _reset_disconnected_at(context.job_model, result)


async def _ensure_job_server_connection(
    context: _ProcessContext,
    result: _ProcessResult,
) -> bool:
    if not _server_access_enabled(context):
        return True
    connected = await job_server_connections_pool.ensure(
        context.job_model,
        _get_result_job_runtime_data(context.job_model, result),
    )
    if connected:
        return True

    if job_server_connections_pool.retry_timed_out(
        context.job_model.id,
        JOB_DISCONNECTED_RETRY_TIMEOUT.total_seconds(),
    ):
        _terminate_job(
            job_model=context.job_model,
            job_update_map=result.job_update_map,
            termination_reason=JobTerminationReason.TERMINATED_BY_SERVER,
            termination_reason_message="Could not establish dstack server access",
        )
    return False


def _server_access_enabled(context: _ProcessContext) -> bool:
    return context.run.run_spec.configuration.dstack


async def _apply_process_result(
    item: JobRunningPipelineItem,
    job_model: JobModel,
    run_model: RunModel,
    result: _ProcessResult,
) -> None:
    set_processed_update_map_fields(result.job_update_map)
    set_unlock_update_map_fields(result.job_update_map)

    async with get_session_ctx() as session:
        now = get_current_datetime()
        resolve_now_placeholders(result.job_update_map, now=now)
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
            return

        if result.new_probe_models:
            session.add_all(result.new_probe_models)

        # Set RunModel.skip_min_processing_interval for fast run transition to RUNNING status.
        # Cross-pipeline write is ok: worst case skip_min_processing_interval is overridden.
        if (
            result.job_update_map.get("status") == JobStatus.RUNNING
            and job_model.run.status != RunStatus.RUNNING
        ):
            await session.execute(
                update(RunModel)
                .where(RunModel.id == job_model.run_id)
                .values(skip_min_processing_interval=True)
            )

        if run_model.gateway_id is not None and result.job_update_map.get("registered"):
            await skip_gateway_replicas_min_processing_interval(session, run_model.gateway_id)

        _emit_result_events(session=session, job_model=job_model, result=result)


def _emit_result_events(
    session: AsyncSession,
    job_model: JobModel,
    result: _ProcessResult,
) -> None:
    """Emit audit events for changes recorded in result.."""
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
    _emit_reachability_change_event(
        session=session,
        job_model=job_model,
        old_disconnected_at=job_model.disconnected_at,
        new_disconnected_at=result.job_update_map.get(
            "disconnected_at",
            job_model.disconnected_at,
        ),
    )
    _emit_readiness_change_event(
        session=session,
        job_model=job_model,
        old_ready=job_model.ready,
        new_ready=result.job_update_map.get("ready", job_model.ready),
    )


def _wait_for_instance_provisioning_data(
    job_model: JobModel,
    result: _ProcessResult,
) -> None:
    if job_model.instance is None:
        logger.error(
            "%s: cannot update job_provisioning_data. job_model.instance is None.",
            fmt(job_model),
        )
        return
    if job_model.instance.job_provisioning_data is None:
        logger.error(
            "%s: cannot update job_provisioning_data. job_model.job_provisioning_data is None.",
            fmt(job_model),
        )
        return

    if job_model.instance.status == InstanceStatus.TERMINATED:
        _terminate_job(
            job_model=job_model,
            job_update_map=result.job_update_map,
            termination_reason=JobTerminationReason.WAITING_INSTANCE_LIMIT_EXCEEDED,
            termination_reason_message="Instance is terminated",
        )
        return

    result.job_update_map["job_provisioning_data"] = job_model.instance.job_provisioning_data


def _handle_instance_unreachable(
    context: _ProcessContext,
    result: _ProcessResult,
    job_provisioning_data: JobProvisioningData,
) -> None:
    _set_disconnected_at_now(context.job_model, result)
    if not _should_terminate_job_due_to_disconnect(
        _get_result_disconnected_at(context.job_model, result)
    ):
        logger.warning(
            "%s: is unreachable, waiting for the instance to become reachable again, age=%s",
            fmt(context.job_model),
            context.job_submission.age,
        )
        return
    if job_provisioning_data.instance_type.resources.spot:
        termination_reason = JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY
    else:
        termination_reason = JobTerminationReason.INSTANCE_UNREACHABLE
    _terminate_job(
        job_model=context.job_model,
        job_update_map=result.job_update_map,
        termination_reason=termination_reason,
        termination_reason_message="Instance is unreachable",
    )


def _initialize_running_job_probes(
    job_model: JobModel,
    job: Job,
    result: _ProcessResult,
) -> None:
    for probe_num in range(len(job.job_spec.probes)):
        result.new_probe_models.append(
            ProbeModel(
                name=f"{job_model.job_name}-{probe_num}",
                job_id=job_model.id,
                probe_num=probe_num,
                due=get_current_datetime(),
                success_streak=0,
                active=True,
            )
        )


async def _maybe_register_replica(
    context: _ProcessContext,
    result: _ProcessResult,
) -> None:
    if (
        context.run.run_spec.configuration.type != "service"
        or context.job_model.job_num != 0
        or result.new_probe_models
    ):
        return

    is_ready = is_job_ready(context.job_model.probes, context.job.job_spec.probes)
    if is_ready and not context.job_model.ready:
        result.job_update_map["ready"] = True

    router_group = next(
        (g for g in context.run.run_spec.configuration.replica_groups if g.router is not None),
        None,
    )
    is_router_replica = (
        router_group is not None and context.job.job_spec.replica_group == router_group.name
    )
    # non-router replicas aren't registered if the service has a router
    if router_group is not None and not is_router_replica:
        if context.job_model.registered:
            # migration edge case: a pre-0.21.1 server replica incorrectly set registered=True
            result.job_update_map["registered"] = False
        return

    if not is_ready or _get_result_registered(context.job_model, result):
        return

    result.job_update_map["registered"] = True


async def _maybe_bind_endpoint(
    context: _ProcessContext,
    result: _ProcessResult,
) -> None:
    """Bind a per-container endpoint when the replica becomes registered."""
    if not server_settings.ENDPOINTS_ENABLED:
        return
    if context.run.run_spec.configuration.type != "service":
        return
    if not result.job_update_map.get("registered"):
        return
    configuration = context.run.run_spec.configuration
    assert isinstance(configuration, ServiceConfiguration)
    from dstack._internal.server.services.endpoints.hooks import endpoints_active, on_replica_ready

    if not endpoints_active(configuration):
        return
    try:
        async with get_session_ctx() as session:
            project = await session.get(ProjectModel, context.job_model.project_id)
            run = await session.get(RunModel, context.run_model.id)
            job = await session.get(JobModel, context.job_model.id)
            if project is None or run is None or job is None:
                return
            await on_replica_ready(
                session,
                project=project,
                run=run,
                job=job,
                configuration=configuration,
            )
            await session.commit()
    except Exception:
        logger.exception(
            "%s: endpoint bind failed",
            fmt(context.job_model),
        )


async def _maybe_release_endpoint(
    context: _ProcessContext,
    result: _ProcessResult,
) -> None:
    if not server_settings.ENDPOINTS_ENABLED:
        return
    if context.run.run_spec.configuration.type != "service":
        return
    configuration = context.run.run_spec.configuration
    assert isinstance(configuration, ServiceConfiguration)
    from dstack._internal.server.services.endpoints.hooks import endpoints_active, on_replica_stopped

    if not endpoints_active(configuration):
        return
    try:
        async with get_session_ctx() as session:
            project = await session.get(ProjectModel, context.job_model.project_id)
            run = await session.get(RunModel, context.run_model.id)
            job = await session.get(JobModel, context.job_model.id)
            if project is None or run is None or job is None:
                return
            await on_replica_stopped(
                session,
                project=project,
                run=run,
                job=job,
                configuration=configuration,
                reason="job_terminating",
            )
            await session.commit()
    except Exception:
        logger.exception(
            "%s: endpoint release failed",
            fmt(context.job_model),
        )


async def _maybe_bind_direct_origin(
    context: _ProcessContext,
    result: _ProcessResult,
) -> None:
    """Bind Direct-Origin: host route then DNS, then verify before ACTIVE."""
    if not server_settings.DIRECT_ORIGINS_ENABLED:
        return
    if context.run.run_spec.configuration.type != "service":
        return
    newly_registered = bool(result.job_update_map.get("registered"))
    already_registered = bool(context.job_model.registered)
    if not newly_registered and not already_registered:
        return
    configuration = context.run.run_spec.configuration
    assert isinstance(configuration, ServiceConfiguration)
    from dstack._internal.core.models.direct_endpoints import DirectEndpointState
    from dstack._internal.server.models import DirectEndpointModel
    from dstack._internal.server.services.direct_endpoints.activation import (
        activate_bound_endpoint,
        teardown_endpoint_infra,
    )
    from dstack._internal.server.services.direct_endpoints.hooks import (
        direct_endpoints_active,
        on_replica_ready,
    )
    from dstack._internal.server.services.direct_endpoints.target_discovery import (
        resolve_direct_origin_target,
    )
    from dstack._internal.server.services.jobs import get_job_runtime_data
    from sqlalchemy import select

    if not direct_endpoints_active(configuration):
        return

    # Skip if this job already has an ACTIVE/VERIFYING Direct-Origin endpoint.
    async with get_session_ctx() as session:
        existing = await session.execute(
            select(DirectEndpointModel.id).where(
                DirectEndpointModel.owner_job_id == context.job_model.id,
                DirectEndpointModel.state.in_(
                    [
                        DirectEndpointState.ACTIVE.value,
                        DirectEndpointState.VERIFYING.value,
                        DirectEndpointState.BINDING.value,
                    ]
                ),
            )
        )
        if existing.scalar_one_or_none() is not None and not newly_registered:
            # Still allow activate retry for BINDING/VERIFYING below via reconcile.
            pass
        active_only = await session.execute(
            select(DirectEndpointModel.id).where(
                DirectEndpointModel.owner_job_id == context.job_model.id,
                DirectEndpointModel.state == DirectEndpointState.ACTIVE.value,
            )
        )
        if active_only.scalar_one_or_none() is not None:
            return

    jrd = get_job_runtime_data(context.job_model)
    if "job_runtime_data" in result.job_update_map:
        raw = result.job_update_map["job_runtime_data"]
        if raw:
            from dstack._internal.core.models.runs import JobRuntimeData

            jrd = JobRuntimeData.model_validate_json(raw)
    discovered = resolve_direct_origin_target(
        configuration=configuration,
        jpd=context.job_provisioning_data,
        jrd=jrd,
    )
    if discovered is None:
        logger.debug("%s: direct-origin target not ready yet", fmt(context.job_model))
        return
    private_http_target, machine_id, origin_ip = discovered

    try:
        async with get_session_ctx() as session:
            project = await session.get(ProjectModel, context.job_model.project_id)
            run = await session.get(RunModel, context.run_model.id)
            job = await session.get(JobModel, context.job_model.id)
            if project is None or run is None or job is None:
                return
            ep = await on_replica_ready(
                session,
                project=project,
                run=run,
                job=job,
                configuration=configuration,
                private_http_target=private_http_target,
                machine_id=machine_id,
                origin_ip=origin_ip,
            )
            await session.commit()
            if ep is None:
                return
            # Network I/O after commit of bind
            endpoint_id = ep.id
            project_id = project.id

        async with get_session_ctx() as session:
            project = await session.get(ProjectModel, project_id)
            if project is None:
                return
            await activate_bound_endpoint(session, project, endpoint_id)
            await session.commit()
    except Exception:
        logger.exception(
            "%s: direct-origin bind/activate failed",
            fmt(context.job_model),
        )
        _ = teardown_endpoint_infra  # available for recovery path


async def _maybe_release_direct_origin(
    context: _ProcessContext,
    result: _ProcessResult,
) -> None:
    if not server_settings.DIRECT_ORIGINS_ENABLED:
        return
    if context.run.run_spec.configuration.type != "service":
        return
    configuration = context.run.run_spec.configuration
    assert isinstance(configuration, ServiceConfiguration)
    from dstack._internal.server.models import DirectEndpointDnsModel, DirectEndpointModel
    from dstack._internal.server.services.direct_endpoints.activation import teardown_endpoint_infra
    from dstack._internal.server.services.direct_endpoints.hooks import (
        direct_endpoints_active,
        on_replica_stopped,
    )
    from dstack._internal.server.services.direct_endpoints.lifecycle import finalize_quarantine
    from sqlalchemy import select

    if not direct_endpoints_active(configuration):
        return
    try:
        teardown_jobs = []
        async with get_session_ctx() as session:
            project = await session.get(ProjectModel, context.job_model.project_id)
            run = await session.get(RunModel, context.run_model.id)
            job = await session.get(JobModel, context.job_model.id)
            if project is None or run is None or job is None:
                return
            await on_replica_stopped(
                session,
                project=project,
                run=run,
                job=job,
                configuration=configuration,
                reason="job_terminating",
            )
            result_eps = await session.execute(
                select(DirectEndpointModel).where(
                    DirectEndpointModel.project_id == project.id,
                    DirectEndpointModel.owner_job_id == job.id,
                    DirectEndpointModel.state.in_(["draining", "releasing"]),
                )
            )
            for ep in result_eps.scalars().all():
                dns = await session.get(DirectEndpointDnsModel, ep.id)
                teardown_jobs.append(
                    {
                        "endpoint_id": ep.id,
                        "hostname": ep.hostname,
                        "generation": ep.generation,
                        "route_revision": ep.route_revision,
                        "record_id": dns.cloudflare_record_id if dns else None,
                    }
                )
            await session.commit()

        for job_info in teardown_jobs:
            await teardown_endpoint_infra(
                hostname=job_info["hostname"],
                origin_record_id=job_info["record_id"],
                generation=job_info["generation"],
                route_revision=job_info["route_revision"],
            )
            async with get_session_ctx() as session:
                ep = await session.get(DirectEndpointModel, job_info["endpoint_id"])
                if ep is not None:
                    finalize_quarantine(ep)
                    await session.commit()
    except Exception:
        logger.exception(
            "%s: direct-origin release failed",
            fmt(context.job_model),
        )


async def _check_gpu_utilization(
    context: _ProcessContext,
    result: _ProcessResult,
) -> None:
    policy = context.job.job_spec.utilization_policy
    if policy is None:
        return

    after = get_current_datetime() - timedelta(seconds=policy.time_window)
    async with get_session_ctx() as session:
        job_metrics = await get_job_metrics(session, context.job_model, after=after)
    gpus_util_metrics: list[Metric] = []
    for metric in job_metrics.metrics:
        if metric.name.startswith("gpu_util_percent_gpu"):
            gpus_util_metrics.append(metric)
    if not gpus_util_metrics or gpus_util_metrics[0].timestamps[-1] > after + timedelta(minutes=1):
        logger.debug("%s: GPU utilization check: not enough samples", fmt(context.job_model))
        return
    if _should_terminate_due_to_low_gpu_util(
        policy.min_gpu_utilization, [metric.values for metric in gpus_util_metrics]
    ):
        logger.debug("%s: GPU utilization check: terminating", fmt(context.job_model))
        _terminate_job(
            job_model=context.job_model,
            job_update_map=result.job_update_map,
            termination_reason=JobTerminationReason.TERMINATED_DUE_TO_UTILIZATION_POLICY,
            termination_reason_message=(
                f"The job GPU utilization below {policy.min_gpu_utilization}%"
                f" for {policy.time_window} seconds"
            ),
        )
    else:
        logger.debug("%s: GPU utilization check: OK", fmt(context.job_model))


def _job_gateway_registration_failed(gateway: GatewayModel | None, job_model: JobModel) -> bool:
    if gateway is None:
        return False
    running_gateway_replica_ids = {
        replica.id
        for replica in get_gateway_replica_models(gateway)
        if replica.status == GatewayReplicaStatus.RUNNING
    }
    if not running_gateway_replica_ids:
        return False
    registration_by_replica_id = {
        r.gateway_replica_id: r for r in job_model.service_replica_registrations
    }
    for replica_id in running_gateway_replica_ids:
        registration = registration_by_replica_id.get(replica_id)
        if (
            registration is None
            or registration.is_registered
            or registration.register_attempt == 0
        ):
            return False
    return True


def _check_service_registration(
    context: _ProcessContext,
    result: _ProcessResult,
) -> None:
    # `run_model.gateway` is only loaded for jobs that were already RUNNING
    if context.job_model.status != JobStatus.RUNNING:
        return
    if _get_result_status(context.job_model, result) != JobStatus.RUNNING:
        return
    if _job_gateway_registration_failed(context.run_model.gateway, context.job_model):
        logger.debug("%s: service registration check: terminating", fmt(context.job_model))
        _terminate_job(
            job_model=context.job_model,
            job_update_map=result.job_update_map,
            termination_reason=JobTerminationReason.GATEWAY_ERROR,
            termination_reason_message="Failed to register service replica with the gateway",
        )


def _should_terminate_due_to_low_gpu_util(
    min_util: int, gpus_util: Iterable[Iterable[int]]
) -> bool:
    for gpu_util in gpus_util:
        if all(util < min_util for util in gpu_util):
            return True
    return False


def _should_wait_for_other_nodes(run: Run, job: Job, job_model: JobModel) -> bool:
    for other_job in run.jobs:
        if (
            other_job.job_spec.replica_num == job.job_spec.replica_num
            and other_job.job_submissions[-1].status == JobStatus.PROVISIONING
            and other_job.job_submissions[-1].job_provisioning_data is not None
            and other_job.job_submissions[-1].job_provisioning_data.hostname is None
        ):
            logger.debug("%s: waiting for other job to have IP assigned", fmt(job_model))
            return True
    master_job = find_job(run.jobs, job.job_spec.replica_num, 0)
    if (
        job.job_spec.job_num != 0
        and run.run_spec.merged_profile.startup_order == StartupOrder.MASTER_FIRST
        and master_job.job_submissions[-1].status != JobStatus.RUNNING
    ):
        logger.debug("%s: waiting for master job to become running", fmt(job_model))
        return True
    if (
        is_master_job(job)
        and run.run_spec.merged_profile.startup_order == StartupOrder.WORKERS_FIRST
    ):
        for other_job in run.jobs:
            if (
                other_job.job_spec.replica_num == job.job_spec.replica_num
                and other_job.job_spec.job_num != job.job_spec.job_num
                and other_job.job_submissions[-1].status != JobStatus.RUNNING
            ):
                logger.debug("%s: waiting for worker job to become running", fmt(job_model))
                return True
    return False


def _interpolate_secrets_or_terminate(
    context: _ProcessContext,
    result: _ProcessResult,
    secrets: Mapping[str, str],
) -> bool:
    """
    Interpolates secrets into `context.job.job_spec` in place.

    Returns `False` if the job was terminated due to an interpolation error.
    """
    try:
        interpolate_job_spec_secrets(context.job.job_spec, secrets)
    except InterpolatorError as e:
        _terminate_job(
            job_model=context.job_model,
            job_update_map=result.job_update_map,
            termination_reason=JobTerminationReason.TERMINATED_BY_SERVER,
            termination_reason_message=f"Secrets interpolation error: {e.args[0]}",
        )
        return False
    return True


@dataclass
class _RunnerSubmissionContext:
    cluster_info: ClusterInfo
    repo_creds: Optional[RemoteRepoCreds]


async def _prepare_runner_submission(
    context: _ProcessContext,
    result: _ProcessResult,
) -> Optional[_RunnerSubmissionContext]:
    """
    Waits for the other jobs that the runner submission depends on, collects the submission
    data, and interpolates secrets and groups IP refs into `context.job.job_spec` in place.

    Returns `None` if the submission has to wait or the job was terminated.
    """
    if _should_wait_for_replica_provisioning(context):
        return None

    cluster_info = _get_cluster_info(
        jobs=context.run.jobs,
        replica_num=context.job.job_spec.replica_num,
        job_provisioning_data=get_or_error(context.job_provisioning_data),
        job_runtime_data=context.job_submission.job_runtime_data,
    )

    async with get_session_ctx() as session:
        repo_creds_model = await get_repo_creds(
            session=session,
            repo=context.repo_model,
            user=context.run_model.user,
        )
        secrets = await get_project_secrets_mapping(session=session, project=context.project)

    repo_creds = repo_model_to_repo_head_with_creds(
        context.repo_model,
        repo_creds_model,
    ).repo_creds

    if not _interpolate_secrets_or_terminate(context, result, secrets):
        return None

    commands = context.job.job_spec.commands
    try:
        for c in commands:
            validate_groups_refs(c)
        if not _substitute_groups_ip_refs(commands, context):
            logger.debug(
                "%s: waiting for referenced group IPs",
                fmt(context.job_model),
            )
            return None
    except InterpolatorError as e:
        _terminate_job(
            job_model=context.job_model,
            job_update_map=result.job_update_map,
            termination_reason=JobTerminationReason.TERMINATED_BY_SERVER,
            termination_reason_message=f"Groups IP interpolation error: {e.args[0]}",
        )
        return None

    return _RunnerSubmissionContext(
        cluster_info=cluster_info,
        repo_creds=repo_creds,
    )


def _should_wait_for_replica_provisioning(context: _ProcessContext) -> bool:
    """
    Whether any job in the replica has no provisioning data or no hostname yet.
    `_get_cluster_info` needs the IPs of all of them.
    """
    # A `SUBMITTED` job is simply not provisioned yet, while a job that has no provisioning
    # data and is no longer `SUBMITTED` reached a terminal state without ever provisioning
    # (e.g. due to no capacity) and never will. Deferring in the latter case is what allows
    # recovery: the run pipeline retries or fails the replica, but it can only lock the run's
    # jobs once this job is unlocked, which does not happen if `_get_cluster_info` raises.
    for other_job in context.run.jobs:
        if other_job.job_spec.replica_num != context.job.job_spec.replica_num:
            continue
        other_job_submission = other_job.job_submissions[-1]
        other_jpd = other_job_submission.job_provisioning_data
        if other_jpd is not None and other_jpd.hostname is not None:
            continue
        if other_jpd is not None:
            logger.debug(
                "%s: waiting for job %s in the replica to have IP assigned",
                fmt(context.job_model),
                other_job.job_spec.job_name,
            )
        elif other_job_submission.status == JobStatus.SUBMITTED:
            logger.debug(
                "%s: waiting for all jobs in the replica to be provisioned",
                fmt(context.job_model),
            )
        else:
            logger.debug(
                "%s: job %s in the replica has no provisioning data, waiting for the run"
                " to be retried or terminated",
                fmt(context.job_model),
                other_job.job_spec.job_name,
            )
        return True
    return False


@runner_ssh_tunnel
def _process_provisioning_with_shim(
    addresses: Mapping[int, client.LocalAddress],
    run: Run,
    job_model: JobModel,
    jrd: Optional[JobRuntimeData],
    jpd: JobProvisioningData,
    volumes: list[Volume],
    registry_auth: Optional[RegistryAuth],
    public_keys: list[str],
    ssh_user: Optional[str],
    ssh_key: Optional[str],
) -> bool:
    job_spec = get_job_spec(job_model)
    shim_client = client.ShimClient.from_address(addresses[DSTACK_SHIM_HTTP_PORT])

    resp = shim_client.healthcheck()
    if resp is None:
        logger.debug("%s: shim is not available yet", fmt(job_model))
        return False

    image_name, registry_auth = resolve_provisioning_image(job_spec.image_name, registry_auth, jpd)

    registry_username = ""
    registry_password = ""
    if registry_auth is not None:
        registry_username = registry_auth.username
        registry_password = registry_auth.password

    volume_mounts: list[VolumeMountPoint] = []
    instance_mounts: list[InstanceMountPoint] = []
    for mount in run.run_spec.configuration.volumes:
        if isinstance(mount, VolumeMountPoint):
            volume_mounts.append(mount.model_copy())
        elif isinstance(mount, InstanceMountPoint):
            instance_mounts.append(mount)
        else:
            assert False, f"unexpected mount point: {mount!r}"

    for volume, volume_mount in zip(volumes, volume_mounts):
        volume_mount.name = volume.name

    instance_mounts += get_instance_specific_mounts(jpd.backend, jpd.instance_type.name)
    gpu_devices = get_instance_specific_gpu_devices(jpd.backend, jpd.instance_type.name)

    # Prefer configured/job user so scratch images without /etc/passwd can use numeric UIDs.
    container_user = "root"
    if job_spec.user is not None:
        u = job_spec.user
        if u.uid is not None:
            container_user = str(u.uid) if u.gid is None else f"{u.uid}:{u.gid}"
        elif u.username:
            if u.groupname:
                container_user = f"{u.username}:{u.groupname}"
            elif u.gid is not None:
                container_user = f"{u.username}:{u.gid}"
            else:
                container_user = u.username
    if jrd is not None:
        gpu = jrd.gpu
        cpu = jrd.cpu
        memory = jrd.memory
        network_mode = jrd.network_mode
    else:
        gpu = None
        cpu = None
        memory = None
        network_mode = NetworkMode.HOST
    if shim_client.is_api_v2_supported():
        shim_client.submit_task(
            task_id=job_model.id,
            name=job_model.job_name,
            registry_username=registry_username,
            registry_password=registry_password,
            image_name=image_name,
            container_user=container_user,
            privileged=job_spec.privileged,
            gpu=gpu,
            cpu=cpu,
            memory=memory,
            shm_size=job_spec.requirements.resources.shm_size,
            network_mode=network_mode,
            volumes=volumes,
            volume_mounts=volume_mounts,
            instance_mounts=instance_mounts,
            gpu_devices=gpu_devices,
            host_ssh_user=ssh_user or "",
            host_ssh_keys=[ssh_key] if ssh_key else [],
            container_ssh_keys=public_keys,
            instance_id=jpd.instance_id,
        )
    else:
        submitted = shim_client.submit(
            username=registry_username,
            password=registry_password,
            image_name=image_name,
            privileged=job_spec.privileged,
            container_name=job_model.job_name,
            container_user=container_user,
            shm_size=job_spec.requirements.resources.shm_size,
            public_keys=public_keys,
            ssh_user=ssh_user or "",
            ssh_key=ssh_key or "",
            mounts=volume_mounts,
            volumes=volumes,
            instance_mounts=instance_mounts,
            instance_id=jpd.instance_id,
        )
        if not submitted:
            logger.warning(
                "%s: failed to submit, shim is already running a job, stopping it now, retry later",
                fmt(job_model),
            )
            shim_client.stop(force=True)
            return False

    return True


class _ShimPullingState(enum.Enum):
    WAITING = "waiting"
    READY = "ready"
    FAILED = "failed"


@dataclass
class _SyncShimPullingStateResult:
    state: _ShimPullingState
    termination_reason: Optional[JobTerminationReason] = None
    termination_reason_message: Optional[str] = None
    job_runtime_data: Optional[JobRuntimeData] = None
    image_pull_progress: Optional[ImagePullProgress] = None


@runner_ssh_tunnel
def _is_runner_available(addresses: Mapping[int, client.LocalAddress]) -> bool:
    """
    Whether the runner has started and is ready to accept a job.

    A peer that answers the healthcheck with an error status or an unreadable body is not
    expected to become a working runner, so `RunnerResponseError` propagates and the callers
    treat it as an unreachable instance, unlike a runner that has not started yet.
    """
    runner_client = client.RunnerClient.from_address(addresses[DSTACK_RUNNER_HTTP_PORT])
    return runner_client.healthcheck() is not None


@runner_ssh_tunnel
def _sync_shim_pulling_state(
    addresses: Mapping[int, client.LocalAddress],
    job_model: JobModel,
    jrd: Optional[JobRuntimeData] = None,
) -> _SyncShimPullingStateResult:
    shim_client = client.ShimClient.from_address(addresses[DSTACK_SHIM_HTTP_PORT])
    image_pull_progress: Optional[ImagePullProgress] = None
    if shim_client.is_api_v2_supported():
        task = shim_client.get_task(job_model.id)
        if task.image_pull_progress is not None:
            image_pull_progress = task.image_pull_progress

        if task.status == TaskStatus.TERMINATED:
            logger.warning(
                "shim failed to execute job %s: %s (%s)",
                job_model.job_name,
                task.termination_reason,
                task.termination_message,
            )
            logger.debug("task status: %s", task.model_dump())
            return _SyncShimPullingStateResult(
                state=_ShimPullingState.FAILED,
                termination_reason=JobTerminationReason(task.termination_reason.lower()),
                termination_reason_message=task.termination_message,
                image_pull_progress=image_pull_progress,
            )

        if task.status != TaskStatus.RUNNING:
            return _SyncShimPullingStateResult(
                state=_ShimPullingState.WAITING,
                image_pull_progress=image_pull_progress,
            )

        if jrd is not None:
            if task.ports is None:
                return _SyncShimPullingStateResult(
                    state=_ShimPullingState.WAITING,
                    image_pull_progress=image_pull_progress,
                )
            jrd = jrd.model_copy(update={"ports": {pm.container: pm.host for pm in task.ports}})
    else:
        shim_status = shim_client.pull()
        if (
            shim_status.state == "pending"
            and shim_status.result is not None
            and shim_status.result.reason != ""
        ):
            logger.warning(
                "shim failed to execute job %s: %s (%s)",
                job_model.job_name,
                shim_status.result.reason,
                shim_status.result.reason_message,
            )
            logger.debug("shim status: %s", shim_status.model_dump())
            return _SyncShimPullingStateResult(
                state=_ShimPullingState.FAILED,
                termination_reason=JobTerminationReason(shim_status.result.reason.lower()),
                termination_reason_message=shim_status.result.reason_message,
                image_pull_progress=image_pull_progress,
            )

        if shim_status.state in ("pulling", "creating"):
            return _SyncShimPullingStateResult(
                state=_ShimPullingState.WAITING,
                image_pull_progress=image_pull_progress,
            )

    return _SyncShimPullingStateResult(
        state=_ShimPullingState.READY,
        job_runtime_data=jrd,
        image_pull_progress=image_pull_progress,
    )


@dataclass
class _SubmitJobToRunnerResult:
    success: bool
    set_running_status: bool = False
    job_runtime_data: Optional[JobRuntimeData] = None


@runner_ssh_tunnel
def _submit_job_to_runner(
    addresses: Mapping[int, client.LocalAddress],
    run: Run,
    job_model: JobModel,
    job: Job,
    jrd: Optional[JobRuntimeData],
    cluster_info: ClusterInfo,
    code: Optional[bytes],
    file_archives: Iterable[tuple[uuid.UUID, bytes]],
    repo_credentials: Optional[RemoteRepoCreds],
    success_if_not_available: bool,
) -> _SubmitJobToRunnerResult:
    logger.debug("%s: submitting job spec", fmt(job_model))
    logger.debug(
        "%s: repo clone URL is %s",
        fmt(job_model),
        None if repo_credentials is None else repo_credentials.clone_url,
    )
    instance = job_model.instance
    if instance is not None and (rci := get_instance_remote_connection_info(instance)) is not None:
        instance_env = rci.env
    else:
        instance_env = None

    runner_client = client.RunnerClient.from_address(addresses[DSTACK_RUNNER_HTTP_PORT])
    try:
        if runner_client.healthcheck() is None:
            return _SubmitJobToRunnerResult(success=success_if_not_available)

        runner_client.submit_job(
            run=run,
            job=job,
            cluster_info=cluster_info,
            # Do not send all the secrets since interpolation is already done by the server.
            # TODO: Passing secrets may be necessary for filtering out secret values from logs.
            secrets={},
            repo_credentials=repo_credentials,
            instance_env=instance_env,
        )
        for archive_id, archive in file_archives:
            logger.debug("%s: uploading file archive: %s", fmt(job_model), archive_id)
            runner_client.upload_archive(archive_id, archive)
        if code is None and not runner_client.is_code_upload_optional():
            # Old runner, we must call `/api/upload_code` to proceed
            code = b""
        if code is not None:
            logger.debug("%s: uploading code", fmt(job_model))
            runner_client.upload_code(code)
        logger.debug("%s: starting job", fmt(job_model))
        job_info = runner_client.run_job()
    except client.RunnerResponseError as e:
        # The runner answered, but unusably, so retrying the same submission is not
        # expected to help.
        logger.warning("%s: runner did not accept the job submission: %s", fmt(job_model), e)
        return _SubmitJobToRunnerResult(success=False)
    if job_info is not None:
        if jrd is not None:
            jrd = jrd.model_copy(
                update={"working_dir": job_info.working_dir, "username": job_info.username}
            )
    return _SubmitJobToRunnerResult(
        success=True,
        set_running_status=True,
        job_runtime_data=jrd,
    )


@dataclass
class _ProcessRunningResult:
    job_update_map: _JobUpdateMap = field(default_factory=_JobUpdateMap)


@runner_ssh_tunnel
def _process_running(
    addresses: Mapping[int, client.LocalAddress],
    run_model: RunModel,
    job_model: JobModel,
) -> _ProcessRunningResult:
    runner_client = client.RunnerClient.from_address(addresses[DSTACK_RUNNER_HTTP_PORT])
    timestamp = job_model.runner_timestamp or 0
    try:
        resp = runner_client.pull(job_model.id, timestamp)
    except client.RunnerJobSubmissionMismatchError as e:
        # The runner the job was submitted to is gone, and nothing will ever give the job to
        # this one. Unlike an unreachable instance, this is not expected to resolve on its own.
        logger.warning("%s: runner no longer runs the job: %s", fmt(job_model), e)
        result = _ProcessRunningResult()
        _terminate_job(
            job_model=job_model,
            job_update_map=result.job_update_map,
            termination_reason=JobTerminationReason.INSTANCE_UNREACHABLE,
            termination_reason_message=(
                "Runner no longer runs the job, the container may have been restarted"
            ),
        )
        return result
    try:
        logs_services.write_logs(
            project=run_model.project,
            run_name=run_model.run_name,
            job_submission_id=job_model.id,
            runner_logs=resp.runner_logs,
            job_logs=resp.job_logs,
        )
    except logs_services.LogStorageError as e:
        # The instance is reachable, the log storage is not, so this must not be reported as a
        # disconnect. Nothing is updated: `runner_timestamp` is not advanced, so the same logs
        # and job state events are pulled again next time instead of being lost.
        logger.error("%s: failed to write logs: %s", fmt(job_model), e)
        return _ProcessRunningResult()
    result = _ProcessRunningResult(
        job_update_map=_JobUpdateMap(runner_timestamp=resp.last_updated)
    )
    if len(resp.job_states) > 0:
        latest_state_event = resp.job_states[-1]
        latest_status = latest_state_event.state
        if latest_status == JobStatus.DONE:
            _terminate_job(
                job_model=job_model,
                job_update_map=result.job_update_map,
                termination_reason=JobTerminationReason.DONE_BY_RUNNER,
                termination_reason_message=None,
            )
        elif latest_status in {JobStatus.FAILED, JobStatus.TERMINATED}:
            termination_reason = JobTerminationReason.CONTAINER_EXITED_WITH_ERROR
            if latest_state_event.termination_reason:
                termination_reason = JobTerminationReason(
                    latest_state_event.termination_reason.lower()
                )
            _terminate_job(
                job_model=job_model,
                job_update_map=result.job_update_map,
                termination_reason=termination_reason,
                termination_reason_message=latest_state_event.termination_message,
            )
        if latest_state_event.exit_status is not None:
            result.job_update_map["exit_status"] = latest_state_event.exit_status
            if latest_state_event.exit_status != 0:
                logger.info(
                    "%s: non-zero exit status %s", fmt(job_model), latest_state_event.exit_status
                )
    else:
        _terminate_if_inactivity_duration_exceeded(
            run_model=run_model,
            job_model=job_model,
            job_update_map=result.job_update_map,
            no_connections_secs=resp.no_connections_secs,
        )
    return result


def _terminate_if_inactivity_duration_exceeded(
    run_model: RunModel,
    job_model: JobModel,
    job_update_map: _JobUpdateMap,
    no_connections_secs: Optional[int],
) -> None:
    conf = validate_json_extra_ignore(RunSpec, run_model.run_spec).configuration
    if not isinstance(conf, DevEnvironmentConfiguration) or not isinstance(
        conf.inactivity_duration, int
    ):
        job_update_map["inactivity_secs"] = None
        return

    logger.debug("%s: no SSH connections for %s seconds", fmt(job_model), no_connections_secs)
    job_update_map["inactivity_secs"] = no_connections_secs
    if no_connections_secs is None:
        # TODO(0.19 or earlier): make no_connections_secs required
        _terminate_job(
            job_model=job_model,
            job_update_map=job_update_map,
            termination_reason=JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY,
            termination_reason_message=(
                "The selected instance was created before dstack 0.18.41"
                " and does not support inactivity_duration"
            ),
        )
    elif no_connections_secs >= conf.inactivity_duration:
        _terminate_job(
            job_model=job_model,
            job_update_map=job_update_map,
            termination_reason=JobTerminationReason.INACTIVITY_DURATION_EXCEEDED,
            termination_reason_message=(
                f"The job was inactive for {no_connections_secs} seconds,"
                f" exceeding the inactivity_duration of {conf.inactivity_duration} seconds"
            ),
        )


def _terminate_if_max_duration_exceeded(
    context: _ProcessContext,
    result: _ProcessResult,
) -> bool:
    """
    Terminates the job if it has been running longer than `max_duration` plus a grace period.

    A backstop for the runner, which enforces `max_duration` itself and does it gracefully.
    The server steps in only when the runner failed to stop the job -- e.g. the workload
    survived the termination signals and the runner never reported the timeout.

    Returns `True` if the job was terminated.
    """
    job_model = context.job_model
    max_duration = context.job.job_spec.max_duration
    if max_duration is None:
        return False
    if job_model.running_at is None:
        # Jobs that started running before the server was upgraded have no reference point.
        # They are still enforced by the runner.
        return False
    deadline = (
        job_model.running_at + timedelta(seconds=max_duration) + MAX_DURATION_ENFORCEMENT_GRACE
    )
    if get_current_datetime() < deadline:
        return False
    logger.warning(
        "%s: max duration exceeded and the runner did not stop the job, terminating",
        fmt(job_model),
    )
    _terminate_job(
        job_model=job_model,
        job_update_map=result.job_update_map,
        termination_reason=JobTerminationReason.MAX_DURATION_EXCEEDED,
        termination_reason_message=(
            f"The job exceeded the max_duration of {max_duration} seconds"
            " and did not stop on its own"
        ),
    )
    return True


def _should_terminate_job_due_to_disconnect(disconnected_at: Optional[datetime]) -> bool:
    if disconnected_at is None:
        return False
    return get_current_datetime() > disconnected_at + JOB_DISCONNECTED_RETRY_TIMEOUT


def _set_disconnected_at_now(job_model: JobModel, result: _ProcessResult) -> None:
    if _get_result_disconnected_at(job_model, result) is None:
        result.job_update_map["disconnected_at"] = get_current_datetime()


def _reset_disconnected_at(job_model: JobModel, result: _ProcessResult) -> None:
    if _get_result_disconnected_at(job_model, result) is not None:
        result.job_update_map["disconnected_at"] = None


def _substitute_groups_ip_refs(commands: list[str], context: _ProcessContext) -> bool:
    """Wait for / substitute groups IP refs. Returns False if a min-slot IP is not ready."""
    configuration = context.run.run_spec.configuration
    has_replica_refs = any(
        member == "replicas" for c in commands for _, member, _ in find_groups_ip_refs(c)
    )
    has_node_refs = any(
        member == "nodes" for c in commands for _, member, _ in find_groups_ip_refs(c)
    )
    if isinstance(configuration, ServiceConfiguration):
        for command in commands:
            validate_groups_ref_member(command, "replicas")
        if not has_replica_refs:
            return True
        replica_view = _build_replica_groups_ip_view(context.run.jobs, configuration)
        if not _referenced_ips_ready(commands, replica_view, member="replicas"):
            return False
        context.job.job_spec.commands = [
            interpolate_groups_replica_ip_address(c, replica_view) for c in commands
        ]
        return True
    if has_replica_refs:
        for command in commands:
            validate_groups_ref_member(command, "nodes")
    if not has_node_refs:
        return True
    nodes_view = _build_nodes_ip_view(context.run.jobs, context.job.job_spec.replica_num)
    if not _referenced_ips_ready(commands, nodes_view):
        return False
    context.job.job_spec.commands = [
        interpolate_groups_ip_address(c, nodes_view) for c in commands
    ]
    return True


def _build_nodes_ip_view(jobs: list[Job], replica_num: int) -> list[list[str]]:
    replica_jobs = [job for job in jobs if job.job_spec.replica_num == replica_num]
    if not replica_jobs:
        return []
    max_group_index = max(job.job_spec.node_group_index for job in replica_jobs)
    nodes: list[list[str]] = [[] for _ in range(max_group_index + 1)]
    for job in replica_jobs:
        group_index = job.job_spec.node_group_index
        local_index = job.job_spec.node_group_job_index
        while len(nodes[group_index]) <= local_index:
            nodes[group_index].append("")
        nodes[group_index][local_index] = _job_internal_ip(job)
    return nodes


def _build_replica_groups_ip_view(
    jobs: list[Job], configuration: ServiceConfiguration
) -> list[list[str]]:
    """Fixed-length rows of replicas.min; slot j is the j-th live job in that group."""
    view: list[list[str]] = []
    for group_index, group in enumerate(configuration.replica_groups):
        size = group.replicas.min or 0
        row = [""] * size
        group_name = group.name if group.name is not None else str(group_index)
        group_jobs = [
            job
            for job in jobs
            if job.job_spec.replica_group == group_name and not _job_is_finished(job)
        ]
        group_jobs.sort(key=lambda job: job.job_spec.replica_num)
        for slot, job in enumerate(group_jobs[:size]):
            row[slot] = _job_internal_ip(job)
        view.append(row)
    return view


def _job_internal_ip(job: Job) -> str:
    if job.job_submissions:
        jpd = job.job_submissions[-1].job_provisioning_data
        if jpd is not None:
            return jpd.internal_ip or ""
    return ""


def _job_is_finished(job: Job) -> bool:
    if not job.job_submissions:
        return False
    status = job.job_submissions[-1].status
    return status.is_finished() or status == JobStatus.TERMINATING


def _referenced_ips_ready(
    commands: list[str],
    nodes_view: list[list[str]],
    *,
    member: GroupsIpMember = "nodes",
) -> bool:
    group_sizes = [len(g) for g in nodes_view]
    for command in commands:
        validate_groups_ref_bounds(command, group_sizes, member=member)
        for group_index, ref_member, index in find_groups_ip_refs(command):
            if ref_member != member:
                continue
            # Wait until every referenced slot has a non-empty internal IP.
            if not nodes_view[group_index][index]:
                return False
    return True


def _get_cluster_info(
    jobs: list[Job],
    replica_num: int,
    job_provisioning_data: JobProvisioningData,
    job_runtime_data: Optional[JobRuntimeData],
) -> ClusterInfo:
    job_ips: list[str] = []
    gpus_per_node: list[int] = []
    replica_jobs = sorted(
        (job for job in jobs if job.job_spec.replica_num == replica_num),
        key=lambda j: j.job_spec.job_num,
    )
    for job in replica_jobs:
        submission = job.job_submissions[-1]
        jpd = get_or_error(submission.job_provisioning_data)
        job_ips.append(jpd.internal_ip or "")
        jrd = submission.job_runtime_data
        if jrd is not None and jrd.offer is not None:
            gpus_per_node.append(len(jrd.offer.instance.resources.gpus))
        else:
            gpus_per_node.append(len(jpd.instance_type.resources.gpus))
    gpus_per_job = len(job_provisioning_data.instance_type.resources.gpus)
    if job_runtime_data is not None and job_runtime_data.offer is not None:
        gpus_per_job = len(job_runtime_data.offer.instance.resources.gpus)
    return ClusterInfo(
        job_ips=job_ips,
        master_job_ip=job_ips[0],
        gpus_per_job=gpus_per_job,
        gpus_per_node=gpus_per_node,
    )


def _get_repo_code_hash(run: Run, job: Job) -> Optional[str]:
    # TODO: drop this function when supporting jobs submitted before 0.19.17 is no longer relevant.
    if (
        job.job_spec.repo_code_hash is None
        and run.run_spec.repo_code_hash is not None
        and job.job_submissions[-1].deployment_num == run.deployment_num
    ):
        return run.run_spec.repo_code_hash
    return job.job_spec.repo_code_hash


async def _get_job_code(
    project: ProjectModel, repo: RepoModel, code_hash: Optional[str]
) -> Optional[bytes]:
    if code_hash is None:
        return None
    async with get_session_ctx() as session:
        code_model = await get_code_model(session=session, repo=repo, code_hash=code_hash)
    if code_model is None:
        return None
    if code_model.blob is not None:
        return code_model.blob
    storage = get_default_storage()
    if storage is None:
        return None
    blob = await run_async(
        storage.get_code,
        project.name,
        repo.name,
        code_hash,
    )
    if blob is None:
        logger.error(
            "Failed to get repo code hash %s from storage for repo %s", code_hash, repo.name
        )
        return None
    return blob


async def _get_job_file_archives(
    archive_mappings: Iterable[FileArchiveMapping],
    user: UserModel,
) -> list[tuple[uuid.UUID, bytes]]:
    archives: list[tuple[uuid.UUID, bytes]] = []
    for archive_mapping in archive_mappings:
        archive_blob = await _get_job_file_archive(archive_id=archive_mapping.id, user=user)
        archives.append((archive_mapping.id, archive_blob))
    return archives


async def _get_job_file_archive(archive_id: uuid.UUID, user: UserModel) -> bytes:
    async with get_session_ctx() as session:
        archive_model = await files_services.get_archive_model(session, id=archive_id, user=user)
    if archive_model is None:
        return b""
    if archive_model.blob is not None:
        return archive_model.blob
    storage = get_default_storage()
    if storage is None:
        return b""
    blob = await run_async(
        storage.get_archive,
        str(archive_model.user_id),
        archive_model.blob_hash,
    )
    if blob is None:
        logger.error("Failed to get file archive %s from storage", archive_id)
        return b""
    return blob


def _emit_reachability_change_event(
    session: AsyncSession,
    job_model: JobModel,
    old_disconnected_at: Optional[datetime],
    new_disconnected_at: Optional[datetime],
) -> None:
    if old_disconnected_at is None and new_disconnected_at is not None:
        events.emit(
            session,
            "Job became unreachable",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(job_model)],
        )
    elif old_disconnected_at is not None and new_disconnected_at is None:
        events.emit(
            session,
            "Job became reachable",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(job_model)],
        )


def _emit_readiness_change_event(
    session: AsyncSession,
    job_model: JobModel,
    old_ready: bool,
    new_ready: bool,
) -> None:
    # ready: False -> True
    if not old_ready and new_ready:
        events.emit(
            session,
            "Service replica ready to receive requests",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(job_model)],
        )
    # ready: True -> False is not possible as of this writing


def _terminate_job(
    job_model: JobModel,
    job_update_map: _JobUpdateMap,
    termination_reason: JobTerminationReason,
    termination_reason_message: Optional[str],
) -> None:
    job_update_map["termination_reason"] = termination_reason
    job_update_map["termination_reason_message"] = termination_reason_message
    _set_job_update_status(job_model, job_update_map, JobStatus.TERMINATING)


def _set_job_update_status(
    job_model: JobModel,
    job_update_map: _JobUpdateMap,
    new_status: JobStatus,
) -> None:
    if job_update_map.get("status", job_model.status) != new_status:
        job_update_map["status"] = new_status
        if new_status == JobStatus.RUNNING:
            # Stamped here rather than at the call site so that `running_at` cannot drift from
            # `status`: it is the reference point for server-side `max_duration` enforcement.
            job_update_map["running_at"] = NOW_PLACEHOLDER


def _set_job_status(job_model: JobModel, result: _ProcessResult, new_status: JobStatus) -> None:
    _set_job_update_status(job_model, result.job_update_map, new_status)


def _set_job_runtime_data(result: _ProcessResult, jrd: Optional[JobRuntimeData]) -> None:
    result.job_update_map["job_runtime_data"] = None if jrd is None else jrd.model_dump_json()


def _apply_submit_job_to_runner_result(
    job_model: JobModel,
    result: _ProcessResult,
    submit_result: _SubmitJobToRunnerResult,
) -> None:
    if submit_result.job_runtime_data is not None:
        _set_job_runtime_data(result, submit_result.job_runtime_data)
    if submit_result.set_running_status:
        _set_job_status(job_model, result, JobStatus.RUNNING)


# Convention: _get_result_* helpers merge the loaded job_model state with any pending
# updates recorded in result.job_update_map. Always use these (not job_model.attr directly)
# when the field may have been updated earlier in the same processing cycle.


def _get_result_status(job_model: JobModel, result: _ProcessResult) -> JobStatus:
    return result.job_update_map.get("status", job_model.status)


def _get_result_disconnected_at(job_model: JobModel, result: _ProcessResult) -> Optional[datetime]:
    return result.job_update_map.get("disconnected_at", job_model.disconnected_at)


def _get_result_job_runtime_data(
    job_model: JobModel, result: _ProcessResult
) -> Optional[JobRuntimeData]:
    jrd = result.job_update_map.get("job_runtime_data", job_model.job_runtime_data)
    if jrd is None:
        return None
    return validate_json_extra_ignore(JobRuntimeData, jrd)


def _get_result_registered(job_model: JobModel, result: _ProcessResult) -> bool:
    return result.job_update_map.get("registered", job_model.registered)
