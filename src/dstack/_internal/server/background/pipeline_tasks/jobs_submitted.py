import asyncio
import copy
import uuid
from collections import deque
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from typing import Optional, Sequence, Union

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, contains_eager, joinedload, load_only, selectinload

from dstack._internal.core.backends.base.backend import Backend
from dstack._internal.core.backends.base.compute import (
    ComputeWithGroupProvisioningSupport,
    ComputeWithPlacementGroupSupport,
    ComputeWithVolumeSupport,
)
from dstack._internal.core.backends.base.models import JobConfiguration
from dstack._internal.core.backends.features import (
    BACKENDS_WITH_GROUP_PROVISIONING_SUPPORT,
    BACKENDS_WITH_PLACEMENT_GROUPS_SUPPORT,
)
from dstack._internal.core.errors import (
    BackendError,
    NoCapacityAtPriceError,
    ServerClientError,
    SkipOffer,
)
from dstack._internal.core.models.backends.orphans import OwnerType
from dstack._internal.core.models.common import NetworkMode, validate_extra_ignore
from dstack._internal.core.models.compute_groups import (
    ComputeGroupProvisioningData,
    ComputeGroupStatus,
)
from dstack._internal.core.models.fleets import (
    FleetSpec,
    InstanceGroupPlacement,
)
from dstack._internal.core.models.instances import (
    InstanceOfferWithAvailability,
    InstanceStatus,
)
from dstack._internal.core.models.profiles import (
    DEFAULT_RUN_TERMINATION_IDLE_TIME,
    CreationPolicy,
    Profile,
    TerminationPolicy,
)
from dstack._internal.core.models.resources import Memory
from dstack._internal.core.models.runs import (
    Job,
    JobProvisioningData,
    JobRuntimeData,
    JobSpec,
    JobStatus,
    JobTerminationReason,
    Requirements,
    Run,
    get_job_blocks,
)
from dstack._internal.core.models.volumes import Volume
from dstack._internal.core.services.profiles import get_termination
from dstack._internal.server import settings
from dstack._internal.server.background.pipeline_tasks.base import (
    Fetcher,
    Heartbeater,
    Pipeline,
    PipelineItem,
    Worker,
    log_lock_token_changed_after_processing,
    log_lock_token_changed_on_reset,
    log_lock_token_mismatch,
)
from dstack._internal.server.db import (
    get_db,
    get_session_ctx,
    is_db_sqlite,
    sqlite_commit,
)
from dstack._internal.server.models import (
    ComputeGroupModel,
    FleetModel,
    InstanceModel,
    JobModel,
    PlacementGroupModel,
    ProjectModel,
    RunModel,
    UserModel,
    VolumeAttachmentModel,
    VolumeModel,
)
from dstack._internal.server.services import events
from dstack._internal.server.services.backends import cache as backends_cache
from dstack._internal.server.services.docker import apply_server_docker_defaults
from dstack._internal.server.services.fleets import (
    can_create_new_cloud_instance_in_fleet,
    get_fleet_master_instance_provisioning_data,
    get_fleet_spec,
    get_next_instance_num,
    is_cloud_cluster,
    new_instances_in_fleet_require_create_instance_support,
    skip_fleet_min_processing_interval,
)
from dstack._internal.server.services.instances import (
    filter_non_placeholder_instances,
    format_instance_blocks_for_event,
    get_instance_effective_offer,
    get_instance_provisioning_data,
    get_spot_fleet_ids,
    is_placeholder_instance,
    switch_instance_status,
)
from dstack._internal.server.services.jobs import (
    check_can_attach_job_volumes,
    find_job,
    find_jobs,
    get_extra_authorized_keys,
    get_job_configured_volume_models,
    get_job_configured_volumes,
    get_job_provisioning_data_from_instance,
    get_job_runtime_data,
    get_job_spec,
    interpolate_job_spec_secrets,
    is_master_job,
    is_multinode_job,
    switch_job_status,
)
from dstack._internal.server.services.locking import get_locker
from dstack._internal.server.services.logging import fmt
from dstack._internal.server.services.offers import (
    get_instance_offer_with_restricted_az,
    get_offers_by_requirements,
    pop_next_offer,
)
from dstack._internal.server.services.orphan_cleanup import issue_provider_ref
from dstack._internal.server.services.pipelines import PipelineHinterProtocol
from dstack._internal.server.services.placement import (
    can_use_placement_groups,
    find_or_create_suitable_placement_group,
    get_placement_group_model_for_job,
    placement_group_model_to_placement_group_optional,
    schedule_fleet_placement_groups_deletion,
)
from dstack._internal.server.services.runs import run_model_to_run
from dstack._internal.server.services.runs.plan import (
    can_run_use_marketplace_fleets,
    find_optimal_fleet_with_offers,
    get_instance_offers_in_fleet,
    get_instance_states_after_interruption,
    get_interruptible_job_models,
    get_run_candidate_fleet_models_filters,
    get_run_profile_and_requirements_in_fleet,
    get_targeted_instance_offers,
    is_instance_offer_available,
    is_job_stopping,
    override_instance_states,
    select_run_candidate_fleet_models_with_filters,
)
from dstack._internal.server.services.runs.priority import (
    KeptBlocks,
    get_blocks_kept_for_runs_before,
    get_instance_ids_for_job,
)
from dstack._internal.server.services.runs.spec import (
    check_run_spec_requires_instance_mounts,
)
from dstack._internal.server.services.secrets import get_project_secrets_mapping
from dstack._internal.server.services.volumes import volume_model_to_volume
from dstack._internal.server.utils import tracing
from dstack._internal.utils.common import get_current_datetime, get_or_error, run_async
from dstack._internal.utils.interpolator import InterpolatorError
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


@dataclass
class JobSubmittedPipelineItem(PipelineItem):
    pass


class JobSubmittedPipeline(Pipeline[JobSubmittedPipelineItem]):
    def __init__(
        self,
        workers_num: int = 40,
        queue_lower_limit_factor: float = 0.5,
        queue_upper_limit_factor: float = 2.0,
        min_processing_interval: timedelta = timedelta(seconds=4),
        lock_timeout: timedelta = timedelta(seconds=40),
        heartbeat_trigger: timedelta = timedelta(seconds=20),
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
        self.__heartbeater = Heartbeater[JobSubmittedPipelineItem](
            model_type=JobModel,
            lock_timeout=self._lock_timeout,
            heartbeat_trigger=self._heartbeat_trigger,
        )
        self.__fetcher = JobSubmittedFetcher(
            queue=self._queue,
            queue_desired_minsize=self._queue_desired_minsize,
            min_processing_interval=self._min_processing_interval,
            lock_timeout=self._lock_timeout,
            heartbeater=self._heartbeater,
        )
        self.__workers = [
            JobSubmittedWorker(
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
    def _heartbeater(self) -> Heartbeater[JobSubmittedPipelineItem]:
        return self.__heartbeater

    @property
    def _fetcher(self) -> Fetcher[JobSubmittedPipelineItem]:
        return self.__fetcher

    @property
    def _workers(self) -> Sequence["JobSubmittedWorker"]:
        return self.__workers


class JobSubmittedFetcher(Fetcher[JobSubmittedPipelineItem]):
    def __init__(
        self,
        queue: asyncio.Queue[JobSubmittedPipelineItem],
        queue_desired_minsize: int,
        min_processing_interval: timedelta,
        lock_timeout: timedelta,
        heartbeater: Heartbeater[JobSubmittedPipelineItem],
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

    @tracing.instrument_pipeline_task("JobSubmittedFetcher.fetch")
    async def fetch(self, limit: int) -> list[JobSubmittedPipelineItem]:
        now = get_current_datetime()
        if limit <= 0:
            return []

        job_lock, _ = get_locker(get_db().dialect_name).get_lockset(JobModel.__tablename__)
        async with job_lock:
            async with get_session_ctx() as session:
                res = await session.execute(
                    select(JobModel)
                    .join(JobModel.run)
                    .where(
                        JobModel.status == JobStatus.SUBMITTED,
                        JobModel.waiting_master_job.is_not(True),
                        or_(
                            # Non-master jobs must wait for the run to have the fleet assigned.
                            JobModel.job_num == 0,
                            RunModel.fleet_id.is_not(None),
                        ),
                        or_(
                            JobModel.skip_min_processing_interval == True,
                            JobModel.last_processed_at <= now - self._min_processing_interval,
                            JobModel.last_processed_at == JobModel.submitted_at,
                        ),
                        or_(
                            # This pipeline does not check RunModel.lock_owner
                            # because we want to provision jobs ASAP and RunPipeline can wait.
                            JobModel.lock_expires_at.is_(None),
                            JobModel.lock_expires_at < now,
                        ),
                        or_(
                            JobModel.lock_owner.is_(None),
                            JobModel.lock_owner == JobSubmittedPipeline.__name__,
                        ),
                    )
                    .order_by(RunModel.priority.desc(), JobModel.last_processed_at.asc())
                    .limit(limit)
                    .with_for_update(skip_locked=True, key_share=True, of=JobModel)
                    .options(
                        load_only(
                            JobModel.id,
                            JobModel.lock_token,
                            JobModel.lock_expires_at,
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
                    job_model.lock_owner = JobSubmittedPipeline.__name__
                    job_model.skip_min_processing_interval = False
                    items.append(
                        JobSubmittedPipelineItem(
                            __tablename__=JobModel.__tablename__,
                            id=job_model.id,
                            lock_expires_at=lock_expires_at,
                            lock_token=lock_token,
                            prev_lock_expired=prev_lock_expired,
                        )
                    )
                await session.commit()

        return items


class JobSubmittedWorker(Worker[JobSubmittedPipelineItem]):
    def __init__(
        self,
        queue: asyncio.Queue[JobSubmittedPipelineItem],
        heartbeater: Heartbeater[JobSubmittedPipelineItem],
        pipeline_hinter: PipelineHinterProtocol,
    ) -> None:
        super().__init__(
            queue=queue,
            heartbeater=heartbeater,
            pipeline_hinter=pipeline_hinter,
        )

    @tracing.instrument_pipeline_task("JobSubmittedWorker.process")
    async def process(self, item: JobSubmittedPipelineItem):
        context = await _load_process_context(item=item)
        if context is None:
            log_lock_token_mismatch(logger, item)
            return

        if context.job_model.instance_assigned:
            logger.debug("%s: provisioning has started", fmt(context.job_model))
            provisioning = await _process_provisioning(item=item, context=context)
            await _apply_provisioning_result(
                item=item,
                provisioning=provisioning,
            )
            _hint_pipelines_fetch(
                pipeline_hinter=self._pipeline_hinter,
                result=provisioning,
            )
            self._pipeline_hinter.hint_fetch(JobModel.__name__)
            return

        logger.debug("%s: assignment has started", fmt(context.job_model))
        assignment = await _process_assignment(context=context)
        await _apply_assignment_result(
            item=item,
            context=context,
            assignment=assignment,
        )
        _hint_pipelines_fetch(
            pipeline_hinter=self._pipeline_hinter,
            result=assignment,
        )
        self._pipeline_hinter.hint_fetch(JobModel.__name__)


@dataclass
class _SubmittedJobContext:
    job_model: JobModel
    run_model: RunModel
    project: ProjectModel
    run: Run
    job: Job
    jobs_to_provision: list[Job]
    replica_jobs: list[Job]
    replica_job_model_ids: list[uuid.UUID]
    fleet_model: Optional[FleetModel]
    multinode: bool
    can_use_marketplace_fleets: bool
    spot_fleet_ids: set[uuid.UUID]
    """The fleets whose instances are spot for the project. Loaded only for assignment."""


@dataclass
class _PreparedJobVolumes:
    volume_model_ids: list[list[uuid.UUID]]
    volumes: list[list[Volume]]


@dataclass
class _ProcessedPreconditions:
    master_job_provisioning_data: Optional[JobProvisioningData]
    prepared_job_volumes: _PreparedJobVolumes


@dataclass
class _DeferSubmittedJobResult:
    """The job is not ready yet, so apply should just mark it processed and unlock it."""

    log_message: str
    wake_fleet_id: Optional[uuid.UUID] = None
    """The fleet for `FleetPipeline` to process ASAP, e.g. to elect the cluster master."""


@dataclass
class _RetrySubmittedJobResult:
    """Transient contention outcome that resets the main job lock for a quick retry later without clearing lock_owner."""

    pass


@dataclass
class _PlacementGroupCleanup:
    fleet_id: uuid.UUID
    selected_placement_group_id: Optional[uuid.UUID]
    new_placement_group_models: list[PlacementGroupModel]


@dataclass
class _TerminateSubmittedJobResult:
    reason: JobTerminationReason
    message: Optional[str] = None
    locked_fleet_id: Optional[uuid.UUID] = None
    placement_group_cleanup: Optional[_PlacementGroupCleanup] = None


@dataclass
class _VolumeAttachmentPayload:
    volume_model: VolumeModel
    attachment_data: str


@dataclass
class _VolumeAttachmentResult:
    attachments: list[_VolumeAttachmentPayload]
    locked_volume_ids: list[uuid.UUID]
    termination_message: Optional[str] = None


@dataclass
class _NoFleetAssignment:
    pass


@dataclass
class _ExistingInstanceAssignment:
    fleet_id: uuid.UUID
    master_job_provisioning_data: Optional[JobProvisioningData]
    volumes: list[list[Volume]]
    recheck_kept_blocks: bool
    """Whether apply computes the kept blocks again under the fleet lock: blocks may have to be
    kept for runs that go before, or jobs may be interrupted."""
    interrupt_jobs: bool
    """Whether jobs of other projects may have to release the instance. If set, apply interrupts
    as few of them as needed, or none if an instance is idle."""


@dataclass
class _NewCapacityAssignment:
    fleet_id: uuid.UUID
    kept_instances_message: Optional[str] = None
    """Set if the job could take an idle instance that is kept for a run that goes before."""


_AssignmentResult = Union[
    _DeferSubmittedJobResult,
    _TerminateSubmittedJobResult,
    _NoFleetAssignment,
    _NewCapacityAssignment,
    _ExistingInstanceAssignment,
]


@dataclass
class _ExistingInstanceProvisioning:
    volume_attachment_result: _VolumeAttachmentResult


@dataclass
class _OfferAttemptError:
    backend: str
    region: str
    instance: str
    error: str


@dataclass
class _NewCapacityAttempts:
    """
    What happened when the offers of the selected fleet were tried.
    Used to explain why provisioning failed.
    """

    total: int
    """Offers matching the run requirements at the time of provisioning."""
    tried: int
    """Offers actually attempted. Lower than `total` if offers were skipped
    or the attempt limit was reached."""
    skip_reasons: list[str]
    """Why the offers that could not be attempted at all were skipped."""
    errors: list[_OfferAttemptError]
    """Errors of the attempted offers."""
    limit_reached: bool
    """Whether the loop stopped at `settings.MAX_OFFERS_TRIED` with offers left."""


@dataclass
class _FailedNewCapacityProvisioning:
    placement_group_cleanup: Optional[_PlacementGroupCleanup]
    message: Optional[str] = None
    """Why the job could not be provisioned. `None` if the offers were never tried."""


@dataclass
class _ProvisionNewCapacityResult:
    provisioning_data: Union[JobProvisioningData, ComputeGroupProvisioningData]
    offer: InstanceOfferWithAvailability
    effective_profile: Profile
    placement_group_cleanup: Optional[_PlacementGroupCleanup]


@dataclass
class _NewCapacityProvisioning:
    provisioning_data: Union[JobProvisioningData, ComputeGroupProvisioningData]
    offer: InstanceOfferWithAvailability
    effective_profile: Profile
    placement_group_cleanup: Optional[_PlacementGroupCleanup]
    volume_attachment_result: Optional[_VolumeAttachmentResult]
    locked_fleet_id: Optional[uuid.UUID]


_ProvisioningResult = Union[
    _DeferSubmittedJobResult,
    _TerminateSubmittedJobResult,
    _RetrySubmittedJobResult,
    _ExistingInstanceProvisioning,
    _NewCapacityProvisioning,
]


async def _load_process_context(item: JobSubmittedPipelineItem) -> Optional[_SubmittedJobContext]:
    async with get_session_ctx() as session:
        job_model = await _refetch_locked_job(session=session, item=item)
        if job_model is None:
            return None
        return await _load_submitted_job_context(session=session, job_model=job_model)


async def _process_assignment(context: _SubmittedJobContext) -> _AssignmentResult:
    preconditions = await _process_preconditions(context=context)
    if not isinstance(preconditions, _ProcessedPreconditions):
        return preconditions

    candidate_fleet_models = await _load_assignment_candidate_fleets(context=context)
    select_assignment = partial(
        _select_assignment,
        context=context,
        preconditions=preconditions,
        candidate_fleet_models=candidate_fleet_models,
    )
    assignment = None
    if context.run_model.fleet is None:
        assignment = await select_assignment()
        if isinstance(assignment, _ExistingInstanceAssignment):
            return assignment

    # Select an instance as if the jobs of other projects had released theirs. If the run already
    # has a fleet, this goes first: it prefers idle instances too, but leaves those that
    # the run's other jobs need, so that no jobs are interrupted for a run that cannot start.
    fleet_models = candidate_fleet_models.copy()
    if context.run_model.fleet is not None:
        # The offers are of the instances of `run_model.fleet`, which is loaded separately.
        fleet_models.append(context.run_model.fleet)
    instances = [i for f in fleet_models for i in f.instances]
    async with get_session_ctx() as session:
        instance_id_to_state = await get_instance_states_after_interruption(
            session=session,
            project=context.project,
            instances=instances,
        )
    if instance_id_to_state:
        with override_instance_states(instances, instance_id_to_state):
            interrupting_assignment = await select_assignment(interrupt_jobs=True)
        if isinstance(interrupting_assignment, _ExistingInstanceAssignment):
            return interrupting_assignment
    return assignment or await select_assignment()


async def _select_assignment(
    context: _SubmittedJobContext,
    preconditions: _ProcessedPreconditions,
    candidate_fleet_models: list[FleetModel],
    interrupt_jobs: bool = False,
) -> _AssignmentResult:
    kept_blocks = await _load_kept_blocks(context=context, fleet_models=candidate_fleet_models)
    if interrupt_jobs:
        async with get_session_ctx() as session:
            fleet_id_to_instance_ids = await get_instance_ids_for_job(
                session=session,
                fleet_models=candidate_fleet_models,
                run_model=context.run_model,
                job_model=context.job_model,
                kept_blocks=kept_blocks.blocks,
                spot_fleet_ids=context.spot_fleet_ids,
            )
        candidate_fleet_models = [
            f for f in candidate_fleet_models if f.id in fleet_id_to_instance_ids
        ]
        if not candidate_fleet_models:
            return _NoFleetAssignment()
    if context.run.run_spec.merged_profile.instances is not None:
        return await _select_targeted_instance_assignment(
            context=context,
            preconditions=preconditions,
            fleet_id=candidate_fleet_models[0].id
            if interrupt_jobs
            else context.run_model.fleet_id,
            kept_blocks=kept_blocks,
            interrupt_jobs=interrupt_jobs,
        )
    return await _select_fleet_assignment(
        context=context,
        preconditions=preconditions,
        candidate_fleet_models=candidate_fleet_models,
        kept_blocks=kept_blocks,
        interrupt_jobs=interrupt_jobs,
    )


async def _select_fleet_assignment(
    context: _SubmittedJobContext,
    preconditions: _ProcessedPreconditions,
    candidate_fleet_models: list[FleetModel],
    kept_blocks: KeptBlocks,
    interrupt_jobs: bool,
) -> _AssignmentResult:
    if context.run_model.fleet is not None and not candidate_fleet_models:
        # The run can no longer use its fleet, e.g. the fleet is no longer imported, or a service
        # on a fleet with a `marketplace` policy lost its gateway.
        return _NoFleetAssignment()
    creation_policy = context.run.run_spec.merged_profile.creation_policy
    # Getting backend offers can be slow, so fleet selection must happen outside the DB transaction.
    fleet_model, fleet_instances_with_offers, _ = await find_optimal_fleet_with_offers(
        project=context.project,
        fleet_models=candidate_fleet_models,
        run_model=context.run_model,
        run_spec=context.run.run_spec,
        job=context.job,
        master_job_provisioning_data=preconditions.master_job_provisioning_data,
        volumes=preconditions.prepared_job_volumes.volumes,
        exclude_not_available=True,
        skip_backend_offers=interrupt_jobs or creation_policy == CreationPolicy.REUSE,
        skip_backend_offers_on_pool_capacity=True,
        kept_blocks=kept_blocks.blocks,
        spot_fleet_ids=context.spot_fleet_ids,
    )
    kept_instances_message = _get_kept_instances_message(
        context=context,
        preconditions=preconditions,
        fleet_models=candidate_fleet_models,
        kept_blocks=kept_blocks,
    )

    if fleet_model is None:
        if kept_instances_message is not None:
            return _TerminateSubmittedJobResult(
                reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
                message=kept_instances_message,
            )
        return _NoFleetAssignment()

    if fleet_instances_with_offers:
        return _ExistingInstanceAssignment(
            fleet_id=fleet_model.id,
            master_job_provisioning_data=preconditions.master_job_provisioning_data,
            volumes=preconditions.prepared_job_volumes.volumes,
            recheck_kept_blocks=interrupt_jobs or fleet_model.id in kept_blocks.fleet_ids,
            interrupt_jobs=interrupt_jobs,
        )

    if creation_policy == CreationPolicy.REUSE:
        return _TerminateSubmittedJobResult(
            reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            message=kept_instances_message or "Could not reuse any instance for this job",
        )

    if preconditions.prepared_job_volumes.volumes and fleet_model.project_id != context.project.id:
        return _TerminateSubmittedJobResult(
            reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            message="Cannot provision instances for jobs with volumes in imported fleets",
        )

    return _NewCapacityAssignment(
        fleet_id=fleet_model.id,
        kept_instances_message=kept_instances_message,
    )


async def _select_targeted_instance_assignment(
    context: _SubmittedJobContext,
    preconditions: _ProcessedPreconditions,
    fleet_id: Optional[uuid.UUID],
    kept_blocks: KeptBlocks,
    interrupt_jobs: bool,
) -> _AssignmentResult:
    required_instance_offers = _get_required_targeted_instance_offers(context)
    async with get_session_ctx() as session:
        instance_offers = await get_targeted_instance_offers(
            session=session,
            project=context.project,
            run_spec=context.run.run_spec,
            job=context.job,
            master_job_provisioning_data=preconditions.master_job_provisioning_data,
            volumes=preconditions.prepared_job_volumes.volumes,
            exclude_not_available=True,
            fleet_id=fleet_id,
            kept_blocks=kept_blocks.blocks,
            include_marketplace_fleets=context.can_use_marketplace_fleets,
            interrupt_jobs=interrupt_jobs,
        )
        if len(instance_offers) < required_instance_offers and kept_blocks.blocks:
            instance_offers_ignoring_kept_blocks = await get_targeted_instance_offers(
                session=session,
                project=context.project,
                run_spec=context.run.run_spec,
                job=context.job,
                master_job_provisioning_data=preconditions.master_job_provisioning_data,
                volumes=preconditions.prepared_job_volumes.volumes,
                exclude_not_available=True,
                fleet_id=fleet_id,
                include_marketplace_fleets=context.can_use_marketplace_fleets,
            )
            if len(instance_offers_ignoring_kept_blocks) >= required_instance_offers:
                return _TerminateSubmittedJobResult(
                    reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
                    message=_format_kept_instances_message(context, kept_blocks),
                )
    if len(instance_offers) < required_instance_offers:
        return _NoFleetAssignment()
    fleet_id = get_or_error(instance_offers[0][0].fleet_id)
    return _ExistingInstanceAssignment(
        fleet_id=fleet_id,
        master_job_provisioning_data=preconditions.master_job_provisioning_data,
        volumes=preconditions.prepared_job_volumes.volumes,
        recheck_kept_blocks=interrupt_jobs or fleet_id in kept_blocks.fleet_ids,
        interrupt_jobs=interrupt_jobs,
    )


async def _apply_assignment_result(
    item: JobSubmittedPipelineItem,
    context: _SubmittedJobContext,
    assignment: _AssignmentResult,
) -> None:
    async with get_session_ctx() as session:
        job_model = await _refetch_locked_job(session=session, item=item)
        if job_model is None:
            log_lock_token_changed_after_processing(logger, item)
            return

        if isinstance(assignment, _DeferSubmittedJobResult):
            await _defer_submitted_job(
                session=session,
                job_model=job_model,
                result=assignment,
            )
            return

        if isinstance(assignment, _TerminateSubmittedJobResult):
            await _terminate_submitted_job(
                session=session,
                job_model=job_model,
                reason=assignment.reason,
                message=assignment.message,
            )
            return

        if isinstance(assignment, _NoFleetAssignment):
            await _apply_no_fleet_selection(
                session=session,
                job_model=job_model,
                run=context.run,
            )
            return

        if isinstance(assignment, _NewCapacityAssignment):
            # Always reserve one placeholder instance under fleet lock for the current
            # submitted job. This keeps instance_num unique and makes nodes.max a hard
            # limit for the single-instance provisioning path, including multinode
            # masters that later fall back to run_job(). Compute groups still use the
            # old partial path: one placeholder does not reserve the full group.
            async with AsyncExitStack() as exit_stack:
                fleet_model = await _lock_fleet_with_instances(
                    exit_stack=exit_stack,
                    session=session,
                    fleet_id=assignment.fleet_id,
                )
                if fleet_model is None:
                    logger.debug(
                        "%s: failed to lock fleet for placeholder creation",
                        fmt(context.job_model),
                    )
                    await _reset_job_lock_for_retry(session=session, item=item)
                    return
                fleet_spec = get_fleet_spec(fleet_model)
                if not can_create_new_cloud_instance_in_fleet(fleet_model, fleet_spec):
                    await _terminate_submitted_job(
                        session=session,
                        job_model=job_model,
                        reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
                        message=assignment.kept_instances_message or "Fleet is at capacity",
                    )
                    return
                instance_model = _create_placeholder_instance(
                    session=session,
                    fleet_model=fleet_model,
                    job_model=job_model,
                )
                session.add(instance_model)
                job_model.instance = instance_model
                job_model.used_instance_id = instance_model.id
                events.emit(
                    session,
                    f"Instance created for job. Instance status: {instance_model.status.upper()}",
                    actor=events.SystemActor(),
                    targets=[
                        events.Target.from_model(instance_model),
                        events.Target.from_model(job_model),
                    ],
                )
                job_model.fleet_id = assignment.fleet_id
                job_model.instance_assigned = True
                job_model.skip_min_processing_interval = True
                await _mark_job_processed(session=session, job_model=job_model)
            return

        async with AsyncExitStack() as exit_stack:
            kept_blocks: Optional[dict[uuid.UUID, int]] = None
            if assignment.recheck_kept_blocks:
                kept_blocks = await _lock_fleet_and_get_kept_blocks(
                    exit_stack=exit_stack,
                    session=session,
                    context=context,
                    assignment=assignment,
                )
                if kept_blocks is None:
                    logger.debug(
                        "%s: failed to lock fleet or it no longer has room for the run",
                        fmt(context.job_model),
                    )
                    await _reset_job_lock_for_retry(session=session, item=item)
                    return

            if context.run.run_spec.merged_profile.instances is not None:
                current_instance_offers = await _lock_targeted_instance_offers_for_assignment(
                    exit_stack=exit_stack,
                    session=session,
                    context=context,
                    assignment=assignment,
                    kept_blocks=kept_blocks,
                )
                # If jobs may be interrupted, the fleet has already been checked for the whole run.
                required_instance_offers = (
                    1
                    if assignment.interrupt_jobs
                    else _get_required_targeted_instance_offers(context)
                )
                if len(current_instance_offers) < required_instance_offers:
                    await _reset_job_lock_for_retry(session=session, item=item)
                    return

                instance_model, current_offer = current_instance_offers[0]
                if assignment.interrupt_jobs:
                    instance_model, current_offer = await _interrupt_jobs(
                        session=session, context=context, instance_offers=current_instance_offers
                    )
                _assign_instance_to_job(
                    session=session,
                    job_model=job_model,
                    instance_model=instance_model,
                    offer=current_offer,
                    multinode=context.multinode,
                )
                await _mark_job_processed(session=session, job_model=job_model)
                return

            fleet_model = await _lock_assignment_fleet_for_existing_instance_assignment(
                exit_stack=exit_stack,
                session=session,
                context=context,
                fleet_id=assignment.fleet_id,
            )
            if fleet_model is None:
                logger.debug(
                    "%s: failed to lock existing fleet instances for assignment",
                    fmt(context.job_model),
                )
                await _reset_job_lock_for_retry(session=session, item=item)
                return

            # The optimal fleet was chosen from a detached snapshot. Recompute reusable
            # offers after locking the fleet instances so concurrent jobs can spread
            # across the remaining free instances instead of racing on one stale choice.
            instance_id_to_state = {}
            if assignment.interrupt_jobs:
                instance_id_to_state = await get_instance_states_after_interruption(
                    session, context.project, fleet_model.instances
                )
            with override_instance_states(fleet_model.instances, instance_id_to_state):
                current_instance_offers = _get_current_reusable_instance_offers(
                    context=context,
                    assignment=assignment,
                    fleet_model=fleet_model,
                    kept_blocks=kept_blocks,
                )
            if not current_instance_offers:
                # If the reusable offers vanished under the fleet lock, retry full
                # assignment later instead of forcing new-capacity provisioning in a
                # fleet that may no longer be optimal.
                await _reset_job_lock_for_retry(session=session, item=item)
                return

            instance_model, current_offer = current_instance_offers[0]
            if assignment.interrupt_jobs:
                instance_model, current_offer = await _interrupt_jobs(
                    session=session, context=context, instance_offers=current_instance_offers
                )
            _assign_instance_to_job(
                session=session,
                job_model=job_model,
                instance_model=instance_model,
                offer=current_offer,
                multinode=context.multinode,
            )
            await _mark_job_processed(session=session, job_model=job_model)


async def _refetch_locked_job(
    session: AsyncSession,
    item: JobSubmittedPipelineItem,
) -> Optional[JobModel]:
    res = await session.execute(
        select(JobModel)
        .where(
            JobModel.id == item.id,
            JobModel.lock_token == item.lock_token,
        )
        .execution_options(populate_existing=True)
    )
    return res.unique().scalar_one_or_none()


async def _load_submitted_job_context(
    session: AsyncSession, job_model: JobModel
) -> _SubmittedJobContext:
    run_model = await _fetch_run_model_for_submitted_job(session=session, job_model=job_model)
    res = await session.execute(
        select(JobModel)
        .where(JobModel.id == job_model.id)
        .options(joinedload(JobModel.instance))
        .options(
            joinedload(JobModel.fleet).selectinload(
                FleetModel.instances.and_(InstanceModel.deleted == False)
            )
        )
        .options(
            joinedload(JobModel.fleet)
            .joinedload(FleetModel.project)
            .selectinload(ProjectModel.backends)
        )
        .execution_options(populate_existing=True)
    )
    job_model = res.unique().scalar_one()
    run = run_model_to_run(run_model)
    job = find_job(run.jobs, job_model.replica_num, job_model.job_num)
    replica_jobs = find_jobs(run.jobs, replica_num=job_model.replica_num)
    return _SubmittedJobContext(
        job_model=job_model,
        run_model=run_model,
        project=run_model.project,
        run=run,
        job=job,
        jobs_to_provision=_select_jobs_to_provision(job, replica_jobs, job_model),
        replica_jobs=replica_jobs,
        replica_job_model_ids=[
            jm.id for jm in _get_job_models_for_jobs(run_model.jobs, replica_jobs)
        ],
        fleet_model=run_model.fleet or job_model.fleet,
        multinode=job.job_spec.jobs_per_replica > 1,
        can_use_marketplace_fleets=can_run_use_marketplace_fleets(run_model, run.run_spec),
        spot_fleet_ids=set()
        if job_model.instance_assigned
        else await get_spot_fleet_ids(session, run_model.project_id),
    )


async def _fetch_run_model_for_submitted_job(
    session: AsyncSession, job_model: JobModel
) -> RunModel:
    """Fetch run model with only the relevant latest-submission jobs.

    Loading jobs is separate from provisioning them. job_num=0 may load all
    siblings for coordination, but still provisions only its own node group.

    Only a small subset is needed depending on the job type:
        * Multinode global master (job_num=0) or node-group master: all
          same-replica jobs (group masters need siblings to chain-unlock the
          next waiting group master).
        * Other multinode jobs: job 0 + current job.
        * Single-node master: current job only.

    Only the latest submission per (replica_num, job_num) is loaded since historical
    submissions are never accessed in submitted job processing.
    """
    job_spec = get_job_spec(job_model)
    is_multinode = job_spec.jobs_per_replica > 1

    job_num_filters: list = []
    if not is_multinode:
        if job_model.job_num == 0:
            # Single-node master: only current job needed.
            job_num_filters.append(JobModel.job_num == 0)
        else:
            # Non-master single-node should not happen; keep master + current for safety.
            job_num_filters.append(JobModel.job_num.in_([0, job_model.job_num]))
    elif _is_node_group_master(job_spec):
        # Global master or later node-group master: load all jobs (fleet setup,
        # chain waiting_master_job release). Provisioning still batches only
        # this job's node group (same shape).
        pass
    else:
        # Other multinode jobs: job 0 + current job.
        job_num_filters.append(JobModel.job_num.in_([0, job_model.job_num]))

    latest_submissions_sq = (
        select(
            JobModel.run_id.label("run_id"),
            JobModel.replica_num.label("replica_num"),
            JobModel.job_num.label("job_num"),
            func.max(JobModel.submission_num).label("max_submission_num"),
        )
        .where(
            JobModel.run_id == job_model.run_id,
            JobModel.replica_num == job_model.replica_num,
            *job_num_filters,
        )
        .group_by(JobModel.run_id, JobModel.replica_num, JobModel.job_num)
        .subquery()
    )
    job_alias = aliased(JobModel)
    res = await session.execute(
        select(RunModel)
        .where(RunModel.id == job_model.run_id)
        .join(job_alias, job_alias.run_id == RunModel.id)
        .join(
            latest_submissions_sq,
            onclause=and_(
                job_alias.run_id == latest_submissions_sq.c.run_id,
                job_alias.replica_num == latest_submissions_sq.c.replica_num,
                job_alias.job_num == latest_submissions_sq.c.job_num,
                job_alias.submission_num == latest_submissions_sq.c.max_submission_num,
            ),
        )
        .options(joinedload(RunModel.project).joinedload(ProjectModel.backends))
        .options(joinedload(RunModel.user).load_only(UserModel.name))
        .options(
            joinedload(RunModel.fleet).selectinload(
                FleetModel.instances.and_(InstanceModel.deleted == False)
            )
        )
        .options(
            joinedload(RunModel.fleet)
            .joinedload(FleetModel.project)
            .selectinload(ProjectModel.backends)
        )
        .options(contains_eager(RunModel.jobs, alias=job_alias))
        .execution_options(populate_existing=True)
    )
    return res.unique().scalar_one()


def _get_job_models_for_jobs(
    job_models: list[JobModel],
    jobs: list[Job],
) -> list[JobModel]:
    id_to_job_model_map = {job_model.id: job_model for job_model in job_models}
    return [id_to_job_model_map[job.job_submissions[-1].id] for job in jobs]


def _get_job_models_by_ids(
    job_models: list[JobModel],
    job_model_ids: list[uuid.UUID],
) -> list[JobModel]:
    id_to_job_model_map = {job_model.id: job_model for job_model in job_models}
    return [id_to_job_model_map[job_model_id] for job_model_id in job_model_ids]


async def _process_preconditions(
    context: _SubmittedJobContext,
) -> Union[
    _ProcessedPreconditions,
    _DeferSubmittedJobResult,
    _TerminateSubmittedJobResult,
]:
    master_job_provisioning_data = _get_master_job_provisioning_data(context=context)
    if context.job.job_spec.job_num != 0 and master_job_provisioning_data is None:
        return _DeferSubmittedJobResult(log_message="waiting for master job to be provisioned")

    if _should_wait_for_run_fleet_assignment(context=context):
        return _DeferSubmittedJobResult(
            log_message="waiting for the run to be assigned to the fleet"
        )

    prepared_job_volumes = await _prepare_job_volumes(context=context)
    if isinstance(prepared_job_volumes, _TerminateSubmittedJobResult):
        return prepared_job_volumes

    return _ProcessedPreconditions(
        master_job_provisioning_data=master_job_provisioning_data,
        prepared_job_volumes=prepared_job_volumes,
    )


def _get_master_job_provisioning_data(
    context: _SubmittedJobContext,
) -> Optional[JobProvisioningData]:
    if context.job.job_spec.job_num == 0:
        return None

    master_job = find_job(context.run.jobs, context.job_model.replica_num, 0)
    if master_job.job_submissions[-1].job_provisioning_data is None:
        return None

    return validate_extra_ignore(
        JobProvisioningData, master_job.job_submissions[-1].job_provisioning_data
    )


def _should_wait_for_run_fleet_assignment(context: _SubmittedJobContext) -> bool:
    if context.job.job_spec.job_num == 0 and context.job.job_spec.replica_num == 0:
        return False
    return context.run_model.fleet_id is None


async def _prepare_job_volumes(
    context: _SubmittedJobContext,
) -> Union[_PreparedJobVolumes, _TerminateSubmittedJobResult]:
    async with get_session_ctx() as session:
        try:
            volume_models = await get_job_configured_volume_models(
                session=session,
                project=context.project,
                run_spec=context.run.run_spec,
                job_num=context.job.job_spec.job_num,
                job_spec=context.job.job_spec,
            )
            volumes = await get_job_configured_volumes(
                session=session,
                project=context.project,
                run_spec=context.run.run_spec,
                job_num=context.job.job_spec.job_num,
                job_spec=context.job.job_spec,
            )
            check_can_attach_job_volumes(volumes)
        except ServerClientError as e:
            logger.warning(
                "%s: failed to prepare run volumes: %s", fmt(context.job_model), repr(e)
            )
            return _TerminateSubmittedJobResult(
                reason=JobTerminationReason.VOLUME_ERROR,
                message=e.msg,
            )

    return _PreparedJobVolumes(
        volume_model_ids=[
            [volume_model.id for volume_model in mount_point] for mount_point in volume_models
        ],
        volumes=volumes,
    )


async def _load_assignment_candidate_fleets(
    context: _SubmittedJobContext,
) -> list[FleetModel]:
    async with get_session_ctx() as session:
        fleet_filters, instance_filters = await get_run_candidate_fleet_models_filters(
            session=session,
            project=context.project,
            run_model=context.run_model,
            run_spec=context.run.run_spec,
            include_marketplace_fleets=context.can_use_marketplace_fleets,
        )
        (
            fleets_with_instances,
            fleets_without_instances,
        ) = await select_run_candidate_fleet_models_with_filters(
            session=session,
            fleet_filters=fleet_filters,
            instance_filters=instance_filters,
            lock_instances=False,
        )
        return fleets_with_instances + fleets_without_instances


async def _load_kept_blocks(
    context: _SubmittedJobContext,
    fleet_models: list[FleetModel],
) -> KeptBlocks:
    async with get_session_ctx() as session:
        return await get_blocks_kept_for_runs_before(
            session=session,
            fleet_models=fleet_models,
            run_model=context.run_model,
            spot_fleet_ids=context.spot_fleet_ids,
        )


def _get_kept_instances_message(
    context: _SubmittedJobContext,
    preconditions: _ProcessedPreconditions,
    fleet_models: list[FleetModel],
    kept_blocks: KeptBlocks,
) -> Optional[str]:
    """
    Returns a message if the job could take an idle instance
    that is kept for a run that goes before.
    """
    if not kept_blocks.blocks:
        return None
    for fleet_model in fleet_models:
        instance_offers = get_instance_offers_in_fleet(
            fleet_model=fleet_model,
            run_spec=context.run.run_spec,
            job=context.job,
            master_job_provisioning_data=preconditions.master_job_provisioning_data,
            volumes=preconditions.prepared_job_volumes.volumes,
            exclude_not_available=True,
            spot_fleet_ids=context.spot_fleet_ids,
        )
        if any(
            not is_instance_offer_available(instance, offer, kept_blocks.blocks)
            for instance, offer in instance_offers
        ):
            return _format_kept_instances_message(context, kept_blocks)
    return None


def _format_kept_instances_message(context: _SubmittedJobContext, kept_blocks: KeptBlocks) -> str:
    run_model = get_or_error(kept_blocks.first_run_model)
    if run_model.priority <= context.run_model.priority:
        # Such a run goes before only in a fleet with a spot policy.
        if run_model.project_id == context.project.id:
            return f"Idle instances are kept for run {run_model.run_name} that is starting"
        return "Idle instances are kept for a run of the project that exports the fleet"
    if run_model.project_id != context.project.id:
        return "Idle instances are kept for a run with a higher priority"
    return f"Idle instances are kept for run {run_model.run_name} with a higher priority"


async def _apply_no_fleet_selection(
    session: AsyncSession,
    job_model: JobModel,
    run: Run,
) -> None:
    if run.run_spec.merged_profile.instances is not None:
        logger.debug("%s: failed to use specified instances", fmt(job_model))
        await _terminate_submitted_job(
            session=session,
            job_model=job_model,
            reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            message="Failed to use specified instances",
        )
        return

    if run.run_spec.merged_profile.fleets is not None:
        logger.debug("%s: failed to use specified fleets", fmt(job_model))
        await _terminate_submitted_job(
            session=session,
            job_model=job_model,
            reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            message="Failed to use specified fleets",
        )
        return

    logger.debug("%s: no fleet found", fmt(job_model))
    await _terminate_submitted_job(
        session=session,
        job_model=job_model,
        reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
        message=(
            "No matching fleet found. Possible reasons: "
            "https://dstack.ai/docs/guides/troubleshooting/#no-fleets"
        ),
    )


async def _lock_targeted_instance_offers_for_assignment(
    exit_stack: AsyncExitStack,
    session: AsyncSession,
    context: _SubmittedJobContext,
    assignment: _ExistingInstanceAssignment,
    kept_blocks: Optional[dict[uuid.UUID, int]],
) -> list[tuple[InstanceModel, InstanceOfferWithAvailability]]:
    instance_offers = await get_targeted_instance_offers(
        session=session,
        project=context.project,
        run_spec=context.run.run_spec,
        job=context.job,
        master_job_provisioning_data=assignment.master_job_provisioning_data,
        volumes=assignment.volumes,
        exclude_not_available=True,
        fleet_id=assignment.fleet_id,
        lock_instances=True,
        kept_blocks=kept_blocks,
        include_marketplace_fleets=context.can_use_marketplace_fleets,
        interrupt_jobs=assignment.interrupt_jobs,
    )
    instance_ids = sorted(instance.id for instance, _ in instance_offers)
    if not instance_ids or not is_db_sqlite():
        return instance_offers

    await sqlite_commit(session)
    await exit_stack.enter_async_context(
        get_locker(get_db().dialect_name).lock_ctx(InstanceModel.__tablename__, instance_ids)
    )
    instance_offers = await get_targeted_instance_offers(
        session=session,
        project=context.project,
        run_spec=context.run.run_spec,
        job=context.job,
        master_job_provisioning_data=assignment.master_job_provisioning_data,
        volumes=assignment.volumes,
        exclude_not_available=True,
        fleet_id=assignment.fleet_id,
        # If jobs may be interrupted, these may be fewer instances than the run has nodes, and
        # no offers are returned for so few. So they are filtered below.
        instance_ids=None if assignment.interrupt_jobs else instance_ids,
        lock_instances=True,
        kept_blocks=kept_blocks,
        include_marketplace_fleets=context.can_use_marketplace_fleets,
        interrupt_jobs=assignment.interrupt_jobs,
    )
    return [(i, o) for i, o in instance_offers if i.id in instance_ids]


async def _lock_assignment_fleet_for_existing_instance_assignment(
    exit_stack: AsyncExitStack,
    session: AsyncSession,
    context: _SubmittedJobContext,
    fleet_id: uuid.UUID,
) -> Optional[FleetModel]:
    fleet_filters, instance_filters = await get_run_candidate_fleet_models_filters(
        session=session,
        project=context.project,
        run_model=context.run_model,
        run_spec=context.run.run_spec,
        include_marketplace_fleets=context.can_use_marketplace_fleets,
    )
    fleet_filters.append(FleetModel.id == fleet_id)

    (
        fleets_with_instances,
        _,
    ) = await select_run_candidate_fleet_models_with_filters(
        session=session,
        fleet_filters=fleet_filters,
        instance_filters=instance_filters,
        lock_instances=True,
    )
    if not fleets_with_instances:
        return None

    instance_ids = sorted(instance.id for instance in fleets_with_instances[0].instances)
    if not instance_ids:
        return None

    if not is_db_sqlite():
        return fleets_with_instances[0]

    await sqlite_commit(session)
    await exit_stack.enter_async_context(
        get_locker(get_db().dialect_name).lock_ctx(InstanceModel.__tablename__, instance_ids)
    )
    (
        fleets_with_locked_instances,
        _,
    ) = await select_run_candidate_fleet_models_with_filters(
        session=session,
        fleet_filters=fleet_filters,
        instance_filters=[*instance_filters, InstanceModel.id.in_(instance_ids)],
        lock_instances=True,
    )
    if not fleets_with_locked_instances:
        return None
    return fleets_with_locked_instances[0]


async def _lock_fleet_and_get_kept_blocks(
    exit_stack: AsyncExitStack,
    session: AsyncSession,
    context: _SubmittedJobContext,
    assignment: _ExistingInstanceAssignment,
) -> Optional[dict[uuid.UUID, int]]:
    """
    Returns `None` if the fleet cannot be locked or, if jobs may be interrupted, it no longer has
    room for the run. If they may, these instances are kept too:
        1. Those that the job has to leave to the other jobs of the run, so that no jobs are
           interrupted for a run that cannot start.
        2. All but the idle instances, if the job fits there, or else all but those that other
           jobs are already releasing.
    """
    fleet_model = await _lock_fleet_with_instances(
        exit_stack=exit_stack,
        session=session,
        fleet_id=assignment.fleet_id,
    )
    if fleet_model is None:
        return None
    instance_id_to_state = {}
    if assignment.interrupt_jobs:
        instance_id_to_state = await get_instance_states_after_interruption(
            session, context.project, fleet_model.instances
        )
    with override_instance_states(fleet_model.instances, instance_id_to_state):
        kept_blocks = await get_blocks_kept_for_runs_before(
            session=session,
            fleet_models=[fleet_model],
            run_model=context.run_model,
            spot_fleet_ids=context.spot_fleet_ids,
        )
        if assignment.interrupt_jobs:
            fleet_id_to_instance_ids = await get_instance_ids_for_job(
                session=session,
                fleet_models=[fleet_model],
                run_model=context.run_model,
                job_model=context.job_model,
                kept_blocks=kept_blocks.blocks,
                spot_fleet_ids=context.spot_fleet_ids,
            )
            if fleet_model.id not in fleet_id_to_instance_ids:
                return None
            _keep_other_instances(
                fleet_model, kept_blocks, fleet_id_to_instance_ids[fleet_model.id]
            )
    if assignment.interrupt_jobs:
        instance_id_to_released_state = await get_instance_states_after_interruption(
            session, context.project, fleet_model.instances, stopping_only=True
        )
        for instance_id_to_state in ({}, instance_id_to_released_state):
            with override_instance_states(fleet_model.instances, instance_id_to_state):
                instance_offers = _get_current_reusable_instance_offers(
                    context=context,
                    assignment=assignment,
                    fleet_model=fleet_model,
                    kept_blocks=kept_blocks.blocks,
                )
            # These instances may be locked now, e.g. to check their health. Then the job waits
            # for them rather than interrupting other jobs.
            if instance_offers:
                _keep_other_instances(fleet_model, kept_blocks, {i.id for i, _ in instance_offers})
                break
    return kept_blocks.blocks


def _keep_other_instances(
    fleet_model: FleetModel, kept_blocks: KeptBlocks, instance_ids: set[uuid.UUID]
) -> None:
    for instance in fleet_model.instances:
        if instance.id not in instance_ids:
            kept_blocks.blocks[instance.id] = instance.total_blocks or 0


async def _lock_fleet_with_instances(
    exit_stack: AsyncExitStack,
    session: AsyncSession,
    fleet_id: uuid.UUID,
) -> Optional[FleetModel]:
    """Lock a fleet and load its non-deleted instances.

    Returns the fleet model with instances loaded, or None if the fleet
    cannot be locked (e.g. it is gone, deleted, or already locked by another pipeline).
    """
    res = await session.execute(
        select(FleetModel)
        .where(
            FleetModel.id == fleet_id,
            FleetModel.deleted == False,
        )
        .options(selectinload(FleetModel.instances.and_(InstanceModel.deleted == False)))
        .execution_options(populate_existing=True)
        .with_for_update(skip_locked=True, key_share=True)
    )
    fleet_model = res.scalars().unique().one_or_none()
    if fleet_model is None:
        return None

    if not is_db_sqlite():
        return fleet_model

    await sqlite_commit(session)
    await exit_stack.enter_async_context(
        get_locker(get_db().dialect_name).lock_ctx(FleetModel.__tablename__, [fleet_id])
    )
    # Re-query under in-memory lock to see committed changes.
    res = await session.execute(
        select(FleetModel)
        .where(
            FleetModel.id == fleet_id,
            FleetModel.deleted == False,
        )
        .options(selectinload(FleetModel.instances.and_(InstanceModel.deleted == False)))
        .execution_options(populate_existing=True)
    )
    return res.scalars().unique().one_or_none()


def _create_placeholder_instance(
    session: AsyncSession,
    fleet_model: FleetModel,
    job_model: JobModel,
) -> InstanceModel:
    taken_instance_nums = {i.instance_num for i in fleet_model.instances}
    instance_num = get_next_instance_num(taken_instance_nums)
    instance_id = uuid.uuid4()
    instance_name = f"{fleet_model.name}-{instance_num}"
    return InstanceModel(
        id=instance_id,
        name=instance_name,
        instance_num=instance_num,
        project_id=fleet_model.project_id,
        fleet=fleet_model,
        status=InstanceStatus.PENDING,
        unreachable=False,
        provisioning_job_id=job_model.id,
        # Set on resources created by `run_job()` for this placeholder. The placeholder
        # keeps it when promoted, and the `ProviderRefModel` record outlives the placeholder
        # if it's deleted after a failed `run_job()`.
        provider_ref=issue_provider_ref(
            session=session,
            project_id=fleet_model.project_id,
            owner_type=OwnerType.INSTANCE,
            owner_id=instance_id,
            owner_name=instance_name,
        ),
    )


def _get_current_reusable_instance_offers(
    context: _SubmittedJobContext,
    assignment: _ExistingInstanceAssignment,
    fleet_model: FleetModel,
    kept_blocks: Optional[dict[uuid.UUID, int]],
) -> list[tuple[InstanceModel, InstanceOfferWithAvailability]]:
    return get_instance_offers_in_fleet(
        fleet_model=fleet_model,
        run_spec=context.run.run_spec,
        job=context.job,
        master_job_provisioning_data=assignment.master_job_provisioning_data,
        volumes=assignment.volumes,
        exclude_not_available=True,
        kept_blocks=kept_blocks,
        spot_fleet_ids=context.spot_fleet_ids,
    )


async def _interrupt_jobs(
    session: AsyncSession,
    context: _SubmittedJobContext,
    instance_offers: list[tuple[InstanceModel, InstanceOfferWithAvailability]],
) -> tuple[InstanceModel, InstanceOfferWithAvailability]:
    """
    Interrupts as few running jobs as needed for one of the offers, and returns this offer.
    The instances of `instance_offers` must be locked.
    """
    instance_id_to_job_models = await get_interruptible_job_models(
        session, context.project, [instance for instance, _ in instance_offers]
    )
    job_models, instance_model, offer = min(
        (
            (
                _select_jobs_to_interrupt(
                    instance, offer.blocks, instance_id_to_job_models.get(instance.id, [])
                ),
                instance,
                offer,
            )
            for instance, offer in instance_offers
        ),
        key=lambda o: (
            sum(not is_job_stopping(job_model) for job_model in o[0]),
            [_get_interruption_order(job_model) for job_model in o[0]],
        ),
    )
    for job_model in job_models:
        logger.debug("%s: interrupted for %s", fmt(job_model), fmt(context.job_model))
    # Cross-pipeline write is ok: `interrupt` is not set anywhere else, and worst case
    # skip_min_processing_interval is overridden.
    await session.execute(
        update(JobModel)
        .where(JobModel.id.in_([job_model.id for job_model in job_models]))
        .values(interrupt=True, skip_min_processing_interval=True)
    )
    return instance_model, offer


def _select_jobs_to_interrupt(
    instance_model: InstanceModel, required_blocks: int, job_models: list[JobModel]
) -> list[JobModel]:
    """
    Returns those of `job_models` that have to release the instance to have `required_blocks` idle.
    """
    job_id_to_blocks = {j.id: get_job_blocks(get_job_runtime_data(j))[0] for j in job_models}
    idle_blocks = get_or_error(instance_model.total_blocks) - instance_model.busy_blocks
    idle_blocks += sum(job_id_to_blocks.values())
    jobs_to_interrupt = []
    # Spare the jobs whose blocks are not needed, starting with those to interrupt last.
    for job_model in sorted(job_models, key=_get_interruption_order, reverse=True):
        if idle_blocks - job_id_to_blocks[job_model.id] >= required_blocks:
            idle_blocks -= job_id_to_blocks[job_model.id]
        else:
            jobs_to_interrupt.append(job_model)
    return jobs_to_interrupt


def _get_interruption_order(job_model: JobModel) -> tuple[bool, int, float]:
    """
    Jobs that are already being stopped are interrupted first, then those with the lowest priority,
    then the most recently submitted.
    """
    return (
        not is_job_stopping(job_model),
        job_model.run.priority,
        -job_model.submitted_at.timestamp(),
    )


def _assign_instance_to_job(
    session: AsyncSession,
    job_model: JobModel,
    instance_model: InstanceModel,
    offer: InstanceOfferWithAvailability,
    multinode: bool,
) -> None:
    job_model.fleet_id = instance_model.fleet_id
    job_model.instance_assigned = True
    job_model.instance = instance_model
    job_model.used_instance_id = instance_model.id
    job_runtime_data = _prepare_job_runtime_data(offer, multinode)
    job_model.job_provisioning_data = get_job_provisioning_data_from_instance(
        instance_model, job_runtime_data
    )
    job_model.job_runtime_data = job_runtime_data.model_dump_json()
    job_model.skip_min_processing_interval = True

    switch_instance_status(session, instance_model, InstanceStatus.BUSY)
    instance_model.busy_blocks += offer.blocks
    events.emit(
        session,
        (
            "Job assigned to instance."
            f" Instance blocks: {format_instance_blocks_for_event(instance_model)}"
        ),
        actor=events.SystemActor(),
        targets=[
            events.Target.from_model(job_model),
            events.Target.from_model(instance_model),
        ],
    )


def _prepare_job_runtime_data(
    offer: InstanceOfferWithAvailability, multinode: bool
) -> JobRuntimeData:
    if offer.blocks == offer.total_blocks:
        if settings.JOB_NETWORK_MODE == settings.JobNetworkMode.FORCED_BRIDGE:
            network_mode = NetworkMode.BRIDGE
        elif settings.JOB_NETWORK_MODE == settings.JobNetworkMode.HOST_WHEN_POSSIBLE:
            network_mode = NetworkMode.HOST
        else:
            assert settings.JOB_NETWORK_MODE == settings.JobNetworkMode.HOST_FOR_MULTINODE_ONLY
            network_mode = NetworkMode.HOST if multinode else NetworkMode.BRIDGE
        return JobRuntimeData(
            network_mode=network_mode,
            offer=offer,
            blocks=offer.blocks,
            total_blocks=offer.total_blocks,
        )
    return JobRuntimeData(
        network_mode=NetworkMode.BRIDGE,
        offer=offer,
        blocks=offer.blocks,
        total_blocks=offer.total_blocks,
        cpu=offer.instance.resources.cpus,
        gpu=len(offer.instance.resources.gpus),
        memory=Memory(offer.instance.resources.memory_mib / 1024),
    )


async def _process_provisioning(
    item: JobSubmittedPipelineItem,
    context: _SubmittedJobContext,
) -> _ProvisioningResult:
    preconditions = await _process_preconditions(context=context)
    if not isinstance(preconditions, _ProcessedPreconditions):
        return preconditions

    if context.job_model.instance is not None:
        if is_placeholder_instance(context.job_model.instance):
            # Placeholder instance created during assignment — proceed to cloud provisioning.
            return await _process_new_capacity_provisioning(
                item=item,
                context=context,
                preconditions=preconditions,
            )
        return await _process_existing_instance_provisioning(
            item=item,
            context=context,
            prepared_job_volumes=preconditions.prepared_job_volumes,
        )

    return await _process_new_capacity_provisioning(
        item=item,
        context=context,
        preconditions=preconditions,
    )


async def _apply_provisioning_result(
    item: JobSubmittedPipelineItem,
    provisioning: _ProvisioningResult,
) -> None:
    async with get_session_ctx() as session:
        if isinstance(provisioning, _RetrySubmittedJobResult):
            await _reset_job_lock_for_retry(session=session, item=item)
            return

        job_model = await _refetch_locked_job(session=session, item=item)
        if job_model is None:
            # FIXME: Placement-group creation, provisioning, and volume attachment all run
            # before guarded apply, so a stale lock token here means provider-side
            # side effects may already have happened.
            await _unlock_related_volumes(
                session=session,
                item=item,
                volume_ids=_get_locked_volume_ids_from_provisioning(provisioning),
            )
            await _unlock_related_fleet(
                session=session,
                item=item,
                fleet_id=_get_locked_fleet_id_from_provisioning(provisioning),
            )
            log_lock_token_changed_after_processing(logger, item)
            return

        if isinstance(provisioning, _DeferSubmittedJobResult):
            await _defer_submitted_job(
                session=session,
                job_model=job_model,
                result=provisioning,
            )
            return

        if isinstance(provisioning, _TerminateSubmittedJobResult):
            if provisioning.placement_group_cleanup is not None:
                cleanup_fleet_model = await _load_placement_group_cleanup_fleet(
                    session=session,
                    fleet_id=provisioning.placement_group_cleanup.fleet_id,
                )
                await _persist_placement_group_cleanup(
                    session=session,
                    fleet_model=cleanup_fleet_model,
                    placement_group_cleanup=provisioning.placement_group_cleanup,
                )
            await _unlock_related_fleet(
                session=session,
                item=item,
                fleet_id=provisioning.locked_fleet_id,
            )
            # Keep the placeholder live here: JobTerminatingPipeline will unassign it
            # from the job, and InstancePipeline will finish deleting it.
            await _terminate_submitted_job(
                session=session,
                job_model=job_model,
                reason=provisioning.reason,
                message=provisioning.message,
            )
            return

        if isinstance(provisioning, _ExistingInstanceProvisioning):
            await _apply_existing_instance_provisioning(
                session=session,
                item=item,
                job_model=job_model,
                provisioning=provisioning,
            )
            return

        await _apply_new_capacity_provisioning(
            session=session,
            item=item,
            job_model=job_model,
            provisioning=provisioning,
        )


async def _process_existing_instance_provisioning(
    item: JobSubmittedPipelineItem,
    context: _SubmittedJobContext,
    prepared_job_volumes: _PreparedJobVolumes,
) -> Union[_ExistingInstanceProvisioning, _DeferSubmittedJobResult, _TerminateSubmittedJobResult]:
    instance_model = get_or_error(context.job_model.instance)
    if context.job_model.interrupt:
        return _TerminateSubmittedJobResult(
            reason=JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY,
            message="Interrupted by a run of the project that exports the fleet",
        )
    if (
        instance_model.total_blocks is not None
        and instance_model.busy_blocks > instance_model.total_blocks
    ):
        return _DeferSubmittedJobResult(
            log_message="waiting for interrupted jobs to release the instance"
        )
    volume_attachment_result = await _process_volume_attachments(
        item=item,
        project=context.project,
        job_model=context.job_model,
        prepared_job_volumes=prepared_job_volumes,
        job_provisioning_data=get_or_error(get_instance_provisioning_data(instance_model)),
    )
    return _ExistingInstanceProvisioning(
        volume_attachment_result=volume_attachment_result,
    )


async def _apply_existing_instance_provisioning(
    session: AsyncSession,
    item: JobSubmittedPipelineItem,
    job_model: JobModel,
    provisioning: _ExistingInstanceProvisioning,
) -> None:
    context = await _load_submitted_job_context(session=session, job_model=job_model)
    instance_model = get_or_error(context.job_model.instance)
    job_runtime_data = get_job_runtime_data(context.job_model)
    if job_runtime_data is None:
        job_runtime_data = _prepare_job_runtime_data(
            offer=get_or_error(get_instance_effective_offer(instance_model)),
            multinode=context.multinode,
        )
        context.job_model.job_runtime_data = job_runtime_data.model_dump_json()
    context.job_model.job_provisioning_data = get_job_provisioning_data_from_instance(
        instance_model, job_runtime_data
    )
    switch_job_status(session, context.job_model, JobStatus.PROVISIONING)
    await _apply_volume_attachment_result(
        session=session,
        job_model=context.job_model,
        instance_model=instance_model,
        volume_attachment_result=provisioning.volume_attachment_result,
    )
    if context.job_model.status == JobStatus.PROVISIONING:
        context.job_model.skip_min_processing_interval = True
    _release_replica_jobs_from_master_wait(
        job_model=context.job_model,
        job=context.job,
        replica_job_models=_get_job_models_by_ids(
            job_models=context.run_model.jobs,
            job_model_ids=context.replica_job_model_ids,
        ),
    )
    await _unlock_related_volumes(
        session=session,
        item=item,
        volume_ids=provisioning.volume_attachment_result.locked_volume_ids,
    )
    await _mark_job_processed(session=session, job_model=context.job_model)


async def _process_new_capacity_provisioning(
    item: JobSubmittedPipelineItem,
    context: _SubmittedJobContext,
    preconditions: _ProcessedPreconditions,
) -> _ProvisioningResult:
    fleet_model = context.fleet_model
    if fleet_model is None:
        # Legacy in-flight job from autocreated fleets path (instance_assigned=True, no fleet).
        # Autocreated fleets are no longer supported; terminate the job.
        return _TerminateSubmittedJobResult(
            reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            message=(
                "No matching fleet found. Possible reasons: "
                "https://dstack.ai/docs/guides/troubleshooting/#no-fleets"
            ),
        )
    locked_fleet_id = None
    if _should_refresh_related_cluster_master_fleet(context=context):
        related_cluster_master_fleet = await _resolve_related_cluster_master_fleet(
            item=item,
            fleet_id=fleet_model.id,
        )
        if related_cluster_master_fleet is None:
            logger.debug("%s: cluster fleet is locked for provisioning", fmt(context.job_model))
            return _RetrySubmittedJobResult()
        fleet_model = related_cluster_master_fleet.fleet_model
        locked_fleet_id = related_cluster_master_fleet.locked_fleet_id

    master_provisioning_data = (
        preconditions.master_job_provisioning_data
        or _get_fleet_master_provisioning_data(
            fleet_model=fleet_model,
            job=context.job,
        )
    )
    if (
        is_master_job(context.job)
        and _get_cluster_fleet_spec(fleet_model) is not None
        # Placeholder reservations never become fleet masters.
        and filter_non_placeholder_instances(fleet_model.instances)
        and master_provisioning_data is None
    ):
        return _DeferSubmittedJobResult(
            log_message="waiting for fleet master instance election",
            wake_fleet_id=fleet_model.id,
        )
    provision_new_capacity_result = await _provision_new_capacity(
        project=context.project,
        fleet_model=fleet_model,
        job_model=context.job_model,
        run=context.run,
        jobs=context.jobs_to_provision,
        master_job_provisioning_data=master_provisioning_data,
        volumes=preconditions.prepared_job_volumes.volumes,
    )
    if isinstance(provision_new_capacity_result, _TerminateSubmittedJobResult):
        return provision_new_capacity_result
    if isinstance(provision_new_capacity_result, _FailedNewCapacityProvisioning):
        logger.debug("%s: provisioning failed", fmt(context.job_model))
        return _TerminateSubmittedJobResult(
            reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
            message=provision_new_capacity_result.message,
            locked_fleet_id=locked_fleet_id,
            placement_group_cleanup=provision_new_capacity_result.placement_group_cleanup,
        )

    volume_attachment_result = None
    # TODO: Volume attachment for compute groups is not yet supported since
    # currently supported compute groups don't require explicit volume attachment.
    if isinstance(provision_new_capacity_result.provisioning_data, JobProvisioningData):
        volume_attachment_result = await _process_volume_attachments(
            item=item,
            project=context.project,
            job_model=context.job_model,
            prepared_job_volumes=preconditions.prepared_job_volumes,
            job_provisioning_data=provision_new_capacity_result.provisioning_data,
        )

    return _NewCapacityProvisioning(
        provisioning_data=provision_new_capacity_result.provisioning_data,
        offer=provision_new_capacity_result.offer,
        effective_profile=provision_new_capacity_result.effective_profile,
        placement_group_cleanup=provision_new_capacity_result.placement_group_cleanup,
        volume_attachment_result=volume_attachment_result,
        locked_fleet_id=locked_fleet_id,
    )


_PROVISIONING_TROUBLESHOOTING_URL = (
    "https://dstack.ai/docs/guides/troubleshooting/#provisioning-fails"
)
_MAX_REPORTED_OFFER_ERRORS = 3


def _get_new_capacity_failure_message(
    fleet_name: str,
    attempts: _NewCapacityAttempts,
) -> str:
    if attempts.total == 0:
        return (
            f"No offers matching the run requirements in fleet {fleet_name!r}."
            f"\nSee {_PROVISIONING_TROUBLESHOOTING_URL}"
        )
    if attempts.tried == 0:
        return (
            f"None of the {attempts.total} offers in fleet {fleet_name!r} could be tried:"
            f" {_format_reported_reasons(attempts.skip_reasons)}."
            f"\nSee {_PROVISIONING_TROUBLESHOOTING_URL}"
        )
    limit_reached = " (attempt limit reached)" if attempts.limit_reached else ""
    message = (
        f"Failed to provision in fleet {fleet_name!r}:"
        f" tried {attempts.tried} of {attempts.total} offers{limit_reached}, all failed."
    )
    if attempts.errors:
        message += f"\nErrors: {_format_offer_errors(attempts.errors)}."
    return f"{message}\nSee {_PROVISIONING_TROUBLESHOOTING_URL}"


def _format_offer_errors(errors: list[_OfferAttemptError]) -> str:
    # Offers commonly fail with the same error, so report every error once.
    errors_by_message: dict[str, _OfferAttemptError] = {}
    for error in errors:
        errors_by_message.setdefault(error.error, error)
    return _format_reported_reasons(
        [f"{e.instance} in {e.backend}/{e.region}: {e.error}" for e in errors_by_message.values()]
    )


def _format_reported_reasons(reasons: list[str]) -> str:
    unique_reasons = list(dict.fromkeys(reasons))
    reported = unique_reasons[:_MAX_REPORTED_OFFER_ERRORS]
    if len(unique_reasons) > len(reported):
        reported.append(f"and {len(unique_reasons) - len(reported)} more")
    return "; ".join(reported)


async def _apply_new_capacity_provisioning(
    session: AsyncSession,
    item: JobSubmittedPipelineItem,
    job_model: JobModel,
    provisioning: _NewCapacityProvisioning,
) -> None:
    fresh_context = await _load_submitted_job_context(session=session, job_model=job_model)
    fleet_model = fresh_context.fleet_model
    assert fleet_model is not None
    await _persist_placement_group_cleanup(
        session=session,
        fleet_model=fleet_model,
        placement_group_cleanup=provisioning.placement_group_cleanup,
    )

    instance_models, _ = await _materialize_newly_provisioned_capacity(
        session=session,
        context=fresh_context,
        fleet_model=fleet_model,
        provisioning_data=provisioning.provisioning_data,
        offer=provisioning.offer,
        effective_profile=provisioning.effective_profile,
    )
    if provisioning.volume_attachment_result is not None:
        assert len(instance_models) == 1
        await _apply_volume_attachment_result(
            session=session,
            job_model=fresh_context.job_model,
            instance_model=instance_models[0],
            volume_attachment_result=provisioning.volume_attachment_result,
        )
    _release_replica_jobs_from_master_wait(
        job_model=fresh_context.job_model,
        job=fresh_context.job,
        replica_job_models=_get_job_models_by_ids(
            job_models=fresh_context.run_model.jobs,
            job_model_ids=fresh_context.replica_job_model_ids,
        ),
    )
    await _unlock_related_volumes(
        session=session,
        item=item,
        volume_ids=_get_locked_volume_ids_from_volume_attachment_result(
            provisioning.volume_attachment_result
        ),
    )
    await _unlock_related_fleet(
        session=session,
        item=item,
        fleet_id=provisioning.locked_fleet_id,
    )
    await _mark_job_processed(session=session, job_model=fresh_context.job_model)


async def _materialize_newly_provisioned_capacity(
    session: AsyncSession,
    context: _SubmittedJobContext,
    fleet_model: FleetModel,
    provisioning_data: Union[JobProvisioningData, ComputeGroupProvisioningData],
    offer: InstanceOfferWithAvailability,
    effective_profile: Profile,
) -> tuple[list[InstanceModel], Optional[ComputeGroupModel]]:
    (
        provisioned_jobs,
        job_provisioning_datas,
        compute_group_model,
    ) = _resolve_provisioned_jobs_and_data(
        context=context,
        fleet_model=fleet_model,
        provisioning_data=provisioning_data,
    )
    if compute_group_model is not None:
        session.add(compute_group_model)

    instance_models = await _promote_or_create_instance_models_for_provisioned_jobs(
        session=session,
        context=context,
        fleet_model=fleet_model,
        compute_group_model=compute_group_model,
        provisioned_jobs=provisioned_jobs,
        job_provisioning_datas=job_provisioning_datas,
        offer=offer,
        effective_profile=effective_profile,
    )

    logger.info(
        "%s: provisioned %s new instance(s)",
        fmt(context.job_model),
        len(provisioned_jobs),
    )
    return instance_models, compute_group_model


def _resolve_provisioned_jobs_and_data(
    context: _SubmittedJobContext,
    fleet_model: FleetModel,
    provisioning_data: Union[JobProvisioningData, ComputeGroupProvisioningData],
) -> tuple[list[Job], list[JobProvisioningData], Optional[ComputeGroupModel]]:
    if isinstance(provisioning_data, ComputeGroupProvisioningData):
        compute_group_model = ComputeGroupModel(
            id=uuid.uuid4(),
            project=fleet_model.project,
            fleet=fleet_model,
            status=ComputeGroupStatus.RUNNING,
            provisioning_data=provisioning_data.model_dump_json(),
        )
        return (
            context.jobs_to_provision,
            provisioning_data.job_provisioning_datas,
            compute_group_model,
        )
    return [context.job], [provisioning_data], None


async def _promote_or_create_instance_models_for_provisioned_jobs(
    session: AsyncSession,
    context: _SubmittedJobContext,
    fleet_model: FleetModel,
    compute_group_model: Optional[ComputeGroupModel],
    provisioned_jobs: list[Job],
    job_provisioning_datas: list[JobProvisioningData],
    offer: InstanceOfferWithAvailability,
    effective_profile: Profile,
) -> list[InstanceModel]:
    provisioned_job_models = _get_job_models_for_jobs(context.run_model.jobs, provisioned_jobs)
    instance_models: list[InstanceModel] = []
    # FIXME: For compute groups, the fleet is not locked here, which may lead to
    # duplicate `instance_num`. Single-instance jobs use placeholder instances
    # created under fleet lock during assignment, so they are not affected.
    taken_instance_nums = await _get_taken_instance_nums(session, fleet_model)

    for provisioned_job_model, job_provisioning_data in zip(
        provisioned_job_models, job_provisioning_datas
    ):
        provisioned_job_model.fleet_id = fleet_model.id
        provisioned_job_model.job_provisioning_data = job_provisioning_data.model_dump_json()
        switch_job_status(session, provisioned_job_model, JobStatus.PROVISIONING)
        provisioned_job_model.skip_min_processing_interval = True

        # If a placeholder instance exists, promote it instead of creating a new one.
        # Safe to update the placeholder without locking: nobody else should update the placeholder.
        placeholder_instance = _get_job_placeholder_instance(context, provisioned_job_model)
        if placeholder_instance is not None:
            instance_model = placeholder_instance
            _promote_placeholder_instance(
                instance_model=instance_model,
                compute_group_model=compute_group_model,
                job_provisioning_data=job_provisioning_data,
                offer=offer,
                profile=effective_profile,
            )
        else:
            instance_num = get_next_instance_num(taken_instance_nums)
            instance_model = _create_instance_model_for_job(
                fleet_model=fleet_model,
                compute_group_model=compute_group_model,
                job_model=provisioned_job_model,
                job_provisioning_data=job_provisioning_data,
                offer=offer,
                instance_num=instance_num,
                profile=effective_profile,
            )
            taken_instance_nums.add(instance_num)
            session.add(instance_model)
            provisioned_job_model.used_instance_id = instance_model.id

        instance_models.append(instance_model)
        provisioned_job_model.job_runtime_data = _prepare_job_runtime_data(
            offer, context.multinode
        ).model_dump_json()
        events.emit(
            session,
            f"Instance provisioned for job. Instance status: {instance_model.status.upper()}",
            actor=events.SystemActor(),
            targets=[
                events.Target.from_model(instance_model),
                events.Target.from_model(provisioned_job_model),
            ],
        )
        provisioned_job_model.last_processed_at = get_current_datetime()
    return instance_models


async def _get_taken_instance_nums(session: AsyncSession, fleet_model: FleetModel) -> set[int]:
    res = await session.execute(
        select(InstanceModel.instance_num).where(
            InstanceModel.fleet_id == fleet_model.id,
            InstanceModel.deleted.is_(False),
        )
    )
    return set(res.scalars().all())


def _get_job_placeholder_instance(
    context: _SubmittedJobContext,
    job_model: JobModel,
) -> Optional[InstanceModel]:
    """Return the placeholder instance for a job, or None.
    Only context.job_model has the instance relationship eagerly loaded,
    so we match by id and return its instance.
    """
    if job_model.id != context.job_model.id:
        return None
    instance = context.job_model.instance
    if instance is not None and is_placeholder_instance(instance):
        return instance
    return None


def _create_instance_model_for_job(
    fleet_model: FleetModel,
    compute_group_model: Optional[ComputeGroupModel],
    job_model: JobModel,
    job_provisioning_data: JobProvisioningData,
    offer: InstanceOfferWithAvailability,
    instance_num: int,
    profile: Profile,
) -> InstanceModel:
    if not job_provisioning_data.dockerized:
        termination_policy = TerminationPolicy.DESTROY_AFTER_IDLE
        termination_idle_time = 0
    else:
        termination_policy, termination_idle_time = get_termination(
            profile, DEFAULT_RUN_TERMINATION_IDLE_TIME
        )
    return InstanceModel(
        id=uuid.uuid4(),
        name=f"{fleet_model.name}-{instance_num}",
        instance_num=instance_num,
        project=fleet_model.project,
        fleet=fleet_model,
        compute_group=compute_group_model,
        created_at=get_current_datetime(),
        started_at=get_current_datetime(),
        status=InstanceStatus.PROVISIONING,
        unreachable=False,
        job_provisioning_data=job_provisioning_data.model_dump_json(),
        offer=offer.model_dump_json(),
        termination_policy=termination_policy,
        termination_idle_time=termination_idle_time,
        jobs=[job_model],
        backend=offer.backend,
        price=offer.price,
        region=offer.region,
        volume_attachments=[],
        total_blocks=1,
        busy_blocks=1,
    )


def _promote_placeholder_instance(
    instance_model: InstanceModel,
    compute_group_model: Optional[ComputeGroupModel],
    job_provisioning_data: JobProvisioningData,
    offer: InstanceOfferWithAvailability,
    profile: Profile,
) -> None:
    """Promote a placeholder instance to a real provisioning instance
    by filling in the fields that were unknown at placeholder creation time."""
    if not job_provisioning_data.dockerized:
        termination_policy = TerminationPolicy.DESTROY_AFTER_IDLE
        termination_idle_time = 0
    else:
        termination_policy, termination_idle_time = get_termination(
            profile, DEFAULT_RUN_TERMINATION_IDLE_TIME
        )
    instance_model.status = InstanceStatus.PROVISIONING
    instance_model.started_at = get_current_datetime()
    instance_model.compute_group = compute_group_model
    instance_model.job_provisioning_data = job_provisioning_data.model_dump_json()
    instance_model.offer = offer.model_dump_json()
    instance_model.backend = offer.backend
    instance_model.price = offer.price
    instance_model.region = offer.region
    instance_model.termination_policy = termination_policy
    instance_model.termination_idle_time = termination_idle_time
    instance_model.total_blocks = 1
    instance_model.busy_blocks = 1
    if compute_group_model is not None:
        # Compute group instances must not be cleaned up individually.
        # TODO: Orphan cleanup for compute groups is not implemented, and backends must not set
        # `provider_ref` on compute group resources. Store a `provider_ref` on the compute group,
        # set it on all its resources, and clean them up as one unit.
        instance_model.provider_ref = None


async def _process_volume_attachments(
    item: JobSubmittedPipelineItem,
    project: ProjectModel,
    job_model: JobModel,
    prepared_job_volumes: _PreparedJobVolumes,
    job_provisioning_data: JobProvisioningData,
) -> _VolumeAttachmentResult:
    if len(prepared_job_volumes.volume_model_ids) == 0:
        return _VolumeAttachmentResult(attachments=[], locked_volume_ids=[])

    async with backends_cache.lease_project_backend_by_type(
        project=project, backend_type=job_provisioning_data.backend
    ) as backend:
        if backend is None:
            logger.info("%s: failed to attach volume: backend not available", fmt(job_model))
            return _VolumeAttachmentResult(
                attachments=[],
                locked_volume_ids=[],
                termination_message="Failed to attach volume: backend not available",
            )
        compute = backend.compute()
        assert isinstance(compute, ComputeWithVolumeSupport)

        volume_models = await _lock_related_volume_models(
            item=item, volume_model_ids=prepared_job_volumes.volume_model_ids
        )
        if volume_models is None:
            return _VolumeAttachmentResult(
                attachments=[],
                locked_volume_ids=[],
                termination_message="Failed to attach volume: Cannot attach a volume locked for processing",
            )

        locked_volume_ids = sorted(
            {
                volume_model.id
                for mount_point_volume_models in volume_models
                for volume_model in mount_point_volume_models
            }
        )
        attachments: list[_VolumeAttachmentPayload] = []
        related_volume_lock_owner = _get_related_volume_lock_owner(item.id)
        for mount_point_volume_models in volume_models:
            for volume_model in mount_point_volume_models:
                volume = volume_model_to_volume(volume_model)
                try:
                    if volume_model.deleted:
                        raise ServerClientError("Cannot attach a deleted volume")
                    if volume_model.to_be_deleted:
                        raise ServerClientError("Cannot attach a volume marked for deletion")
                    if (
                        volume_model.lock_expires_at is not None
                        and volume_model.lock_owner != related_volume_lock_owner
                    ):
                        raise ServerClientError("Cannot attach a volume locked for processing")
                    if (
                        job_provisioning_data.get_base_backend() != volume.get_backend()
                        or job_provisioning_data.region.lower() != volume.get_region().lower()
                    ):
                        continue
                    if volume.provisioning_data is None or not volume.provisioning_data.attachable:
                        continue
                    attachment_data = await run_async(
                        compute.attach_volume,
                        volume=volume,
                        provisioning_data=job_provisioning_data,
                    )
                    attachments.append(
                        _VolumeAttachmentPayload(
                            volume_model=volume_model,
                            attachment_data=attachment_data.model_dump_json(),
                        )
                    )
                    break
                except ServerClientError as e:
                    logger.info("%s: failed to attach volume: %s", fmt(job_model), repr(e))
                    return _VolumeAttachmentResult(
                        attachments=attachments,
                        locked_volume_ids=locked_volume_ids,
                        termination_message=f"Failed to attach volume: {e.msg}",
                    )
                except BackendError as e:
                    logger.warning("%s: failed to attach volume: %s", fmt(job_model), repr(e))
                    return _VolumeAttachmentResult(
                        attachments=attachments,
                        locked_volume_ids=locked_volume_ids,
                        termination_message=f"Failed to attach volume: {str(e)}",
                    )
                except Exception:
                    logger.exception("%s: got exception when attaching volume", fmt(job_model))
                    return _VolumeAttachmentResult(
                        attachments=attachments,
                        locked_volume_ids=locked_volume_ids,
                        termination_message="Failed to attach volume: unexpected error",
                    )
        return _VolumeAttachmentResult(
            attachments=attachments,
            locked_volume_ids=locked_volume_ids,
        )


async def _lock_related_volume_models(
    item: JobSubmittedPipelineItem,
    volume_model_ids: list[list[uuid.UUID]],
) -> Optional[list[list[VolumeModel]]]:
    now = get_current_datetime()
    volume_ids = sorted(
        {
            volume_id
            for mount_point_volume_ids in volume_model_ids
            for volume_id in mount_point_volume_ids
        }
    )
    if not volume_ids:
        return []

    related_volume_lock_owner = _get_related_volume_lock_owner(item.id)
    volume_lock, _ = get_locker(get_db().dialect_name).get_lockset(VolumeModel.__tablename__)
    async with volume_lock:
        async with get_session_ctx() as session:
            # Persist related volume locks before attach because the attach call itself
            # must run outside a DB transaction in the processing phase.
            res = await session.execute(
                select(VolumeModel)
                .where(
                    VolumeModel.id.in_(volume_ids),
                    or_(
                        VolumeModel.lock_expires_at.is_(None),
                        and_(
                            VolumeModel.lock_owner == related_volume_lock_owner,
                            VolumeModel.lock_expires_at < now,
                        ),
                    ),
                )
                .options(joinedload(VolumeModel.project))
                .options(joinedload(VolumeModel.user).load_only(UserModel.name))
                .options(
                    joinedload(VolumeModel.attachments)
                    .joinedload(VolumeAttachmentModel.instance)
                    .joinedload(InstanceModel.fleet)
                    .load_only(FleetModel.name)
                )
                .with_for_update(skip_locked=True, key_share=True, of=VolumeModel)
            )
            locked_volume_models = list(res.unique().scalars().all())
            if len(locked_volume_models) != len(volume_ids):
                return None

            for volume_model in locked_volume_models:
                volume_model.lock_expires_at = item.lock_expires_at
                volume_model.lock_token = item.lock_token
                volume_model.lock_owner = related_volume_lock_owner

            await session.commit()

    volume_models_by_id = {volume_model.id: volume_model for volume_model in locked_volume_models}
    return [
        [volume_models_by_id[volume_id] for volume_id in mount_point_volume_ids]
        for mount_point_volume_ids in volume_model_ids
    ]


async def _unlock_related_volumes(
    session: AsyncSession,
    item: JobSubmittedPipelineItem,
    volume_ids: list[uuid.UUID],
) -> None:
    if not volume_ids:
        return

    await session.execute(
        update(VolumeModel)
        .where(
            VolumeModel.id.in_(volume_ids),
            VolumeModel.lock_owner == _get_related_volume_lock_owner(item.id),
            VolumeModel.lock_token == item.lock_token,
        )
        .values(
            lock_expires_at=None,
            lock_token=None,
            lock_owner=None,
        )
    )


def _get_locked_volume_ids_from_provisioning(
    provisioning: _ProvisioningResult,
) -> list[uuid.UUID]:
    if isinstance(provisioning, _ExistingInstanceProvisioning):
        return provisioning.volume_attachment_result.locked_volume_ids

    if isinstance(provisioning, _NewCapacityProvisioning):
        return _get_locked_volume_ids_from_volume_attachment_result(
            provisioning.volume_attachment_result
        )

    return []


def _get_locked_volume_ids_from_volume_attachment_result(
    volume_attachment_result: Optional[_VolumeAttachmentResult],
) -> list[uuid.UUID]:
    if volume_attachment_result is None:
        return []
    return volume_attachment_result.locked_volume_ids


def _get_locked_fleet_id_from_provisioning(
    provisioning: _ProvisioningResult,
) -> Optional[uuid.UUID]:
    if isinstance(provisioning, _TerminateSubmittedJobResult):
        return provisioning.locked_fleet_id

    if isinstance(provisioning, _NewCapacityProvisioning):
        return provisioning.locked_fleet_id

    return None


def _get_related_volume_lock_owner(job_id: uuid.UUID) -> str:
    return f"{JobSubmittedPipeline.__name__}:{job_id}"


def _get_related_fleet_lock_owner(job_id: uuid.UUID) -> str:
    return f"{JobSubmittedPipeline.__name__}:{job_id}"


async def _apply_volume_attachment_result(
    session: AsyncSession,
    job_model: JobModel,
    instance_model: InstanceModel,
    volume_attachment_result: _VolumeAttachmentResult,
) -> None:
    job_runtime_data = get_or_error(get_job_runtime_data(job_model))
    job_runtime_data.volume_names = [
        attachment.volume_model.name for attachment in volume_attachment_result.attachments
    ]
    job_model.job_runtime_data = job_runtime_data.model_dump_json()

    volume_ids = [
        attachment.volume_model.id for attachment in volume_attachment_result.attachments
    ]
    if volume_ids:
        now = get_current_datetime()
        await session.execute(
            update(VolumeModel)
            .where(VolumeModel.id.in_(volume_ids))
            .values(last_job_processed_at=now)
        )
        for attachment in volume_attachment_result.attachments:
            session.add(
                VolumeAttachmentModel(
                    volume_id=attachment.volume_model.id,
                    instance=instance_model,
                    attachment_data=attachment.attachment_data,
                )
            )
            events.emit(
                session,
                "Volume attached to instance",
                actor=events.SystemActor(),
                targets=[
                    events.Target.from_model(attachment.volume_model),
                    events.Target.from_model(instance_model),
                    events.Target.from_model(job_model),
                ],
            )

    if volume_attachment_result.termination_message is None:
        return

    job_model.termination_reason = JobTerminationReason.VOLUME_ERROR
    job_model.termination_reason_message = volume_attachment_result.termination_message
    switch_job_status(session, job_model, JobStatus.TERMINATING)


def _get_cluster_fleet_spec(fleet_model: FleetModel) -> Optional[FleetSpec]:
    fleet_spec = get_fleet_spec(fleet_model)
    if fleet_spec.configuration.placement != InstanceGroupPlacement.CLUSTER:
        return None
    return fleet_spec


def _should_refresh_related_cluster_master_fleet(context: _SubmittedJobContext) -> bool:
    return (
        is_master_job(context.job)
        and context.fleet_model is not None
        and _get_cluster_fleet_spec(context.fleet_model) is not None
    )


@dataclass
class _ResolvedRelatedClusterMasterFleet:
    fleet_model: FleetModel
    locked_fleet_id: Optional[uuid.UUID]


async def _resolve_related_cluster_master_fleet(
    item: JobSubmittedPipelineItem,
    fleet_id: uuid.UUID,
) -> Optional[_ResolvedRelatedClusterMasterFleet]:
    now = get_current_datetime()
    related_fleet_lock_owner = _get_related_fleet_lock_owner(item.id)
    fleet_lock, _ = get_locker(get_db().dialect_name).get_lockset(FleetModel.__tablename__)
    async with fleet_lock:
        async with get_session_ctx() as session:
            # To avoid violating cluster placement during master provisioning,
            # lock empty fleets and respect existing instances in non-empty fleets.
            # Refetch the fleet under lock before deciding which case we are in.
            res = await session.execute(
                select(FleetModel)
                .where(
                    FleetModel.id == fleet_id,
                )
                .options(joinedload(FleetModel.project).joinedload(ProjectModel.backends))
                .options(selectinload(FleetModel.instances.and_(InstanceModel.deleted == False)))
                .execution_options(populate_existing=True)
                .with_for_update(skip_locked=True, of=FleetModel)
            )
            fleet_model = res.unique().scalar_one_or_none()
            if fleet_model is None:
                return None
            # Placeholder reservations should not make an empty cluster fleet look
            # non-empty; only real instances mean placement is already anchored.
            if filter_non_placeholder_instances(fleet_model.instances):
                return _ResolvedRelatedClusterMasterFleet(
                    fleet_model=fleet_model,
                    locked_fleet_id=None,
                )
            if not (
                fleet_model.lock_expires_at is None
                or (
                    fleet_model.lock_owner == related_fleet_lock_owner
                    and fleet_model.lock_expires_at < now
                )
            ):
                return None

            fleet_model.lock_expires_at = item.lock_expires_at
            fleet_model.lock_token = item.lock_token
            fleet_model.lock_owner = related_fleet_lock_owner
            await session.commit()
            return _ResolvedRelatedClusterMasterFleet(
                fleet_model=fleet_model,
                locked_fleet_id=fleet_model.id,
            )


async def _unlock_related_fleet(
    session: AsyncSession,
    item: JobSubmittedPipelineItem,
    fleet_id: Optional[uuid.UUID],
) -> None:
    if fleet_id is None:
        return

    await session.execute(
        update(FleetModel)
        .where(
            FleetModel.id == fleet_id,
            FleetModel.lock_owner == _get_related_fleet_lock_owner(item.id),
            FleetModel.lock_token == item.lock_token,
        )
        .values(
            lock_expires_at=None,
            lock_token=None,
            lock_owner=None,
        )
    )


def _get_fleet_master_provisioning_data(
    fleet_model: Optional[FleetModel],
    job: Job,
) -> Optional[JobProvisioningData]:
    if not is_master_job(job) or fleet_model is None:
        return None

    fleet_spec = _get_cluster_fleet_spec(fleet_model)
    if fleet_spec is None:
        return None

    return get_fleet_master_instance_provisioning_data(
        fleet_model=fleet_model,
        fleet_spec=fleet_spec,
    )


def _hint_pipelines_fetch(
    pipeline_hinter: PipelineHinterProtocol,
    result: Union[_AssignmentResult, _ProvisioningResult],
) -> None:
    if not isinstance(result, _DeferSubmittedJobResult):
        return

    if result.wake_fleet_id is not None:
        pipeline_hinter.hint_fetch(FleetModel.__name__)


def _is_node_group_master(job_spec: JobSpec) -> bool:
    """True if this job_spec is a node-group master for unlock/batching/fetch.

    Prefer `node_group_job_index == 0`, but that field defaults to 0 on pre-branch
    job specs, so every legacy job would look like a master. Treat job_num 0 as
    master always; only treat a non-zero group index + local index 0 as a later
    group master (new heterogeneous specs).
    """
    return job_spec.job_num == 0 or (
        job_spec.node_group_index > 0 and job_spec.node_group_job_index == 0
    )


def _job_needs_provisioning(job: Job) -> bool:
    if not job.job_submissions:
        return True
    return job.job_submissions[-1].job_provisioning_data is None


def _select_jobs_to_provision(job: Job, replica_jobs: list[Job], job_model: JobModel) -> list[Job]:
    """Select jobs to launch in this provision attempt.

    Homogeneous multinode (`nodes: N` → one node group) still batches the whole
    replica on the group master (rank 0).

    Heterogeneous node groups batch only jobs that share `node_group_index`, so
    ComputeGroup backends (`run_jobs`) receive a single-shape offer set.

    Global `waiting_master_job` blocks non-masters until the global master
    (job_num=0) finishes; chain unlock then lets each group master run before
    its workers (see `_release_replica_jobs_from_master_wait`).
    """
    if not is_multinode_job(job):
        return [job]
    # Legacy rows without the master-wait protocol: provision one-by-one only.
    if job_model.waiting_master_job is None:
        return [job]
    if not _is_node_group_master(job.job_spec):
        return [job]

    group_index = job.job_spec.node_group_index
    group_jobs = [
        j
        for j in replica_jobs
        if j.job_spec.node_group_index == group_index and _job_needs_provisioning(j)
    ]
    return group_jobs if group_jobs else [job]


def _get_required_targeted_instance_offers(context: _SubmittedJobContext) -> int:
    # Node-group masters (including non-zero groups) may batch multiple jobs.
    if is_multinode_job(context.job) and len(context.jobs_to_provision) > 1:
        return len(context.jobs_to_provision)
    return 1


def _next_waiting_group_master_job_num(
    job: Job,
    replica_job_models: list[JobModel],
) -> Optional[int]:
    """Lowest job_num of a still-waiting group master in a later node group."""
    my_group = job.job_spec.node_group_index
    candidates: list[int] = []
    for m in replica_job_models:
        if not m.waiting_master_job:
            continue
        spec = get_job_spec(m)
        if spec.node_group_job_index == 0 and spec.node_group_index > my_group:
            candidates.append(m.job_num)
    return min(candidates) if candidates else None


def _release_replica_jobs_from_master_wait(
    job_model: JobModel,
    job: Job,
    replica_job_models: list[JobModel],
) -> None:
    """Chain unlock of `waiting_master_job` after a provision attempt.

    Group masters unlock:
      * remaining jobs in their own node group (non-ComputeGroup one-by-one), and
      * the lowest still-waiting group master in a later node group (chain).

    Unlocking one later master at a time is deliberate: concurrent group-master
    provisioning races on instance_num assignment (no fleet lock). N groups
    therefore take N sequential provision rounds after job 0 finishes fleet setup.

    Only called on successful provision paths; a terminating group master leaves
    later masters locked until run-level FAILED cleanup.

    Group masters load all replica jobs for this (same cost as the global master).
    Non-masters are a no-op.
    """
    if not any(m.waiting_master_job for m in replica_job_models):
        return
    if not _is_node_group_master(job.job_spec):
        return

    my_group = job.job_spec.node_group_index
    next_master = _next_waiting_group_master_job_num(job, replica_job_models)
    logger.debug(
        "%s: chain unlock (same-group workers + next waiting group master=%s)",
        fmt(job_model),
        next_master,
    )
    for replica_job_model in replica_job_models:
        if not replica_job_model.waiting_master_job:
            continue
        if replica_job_model.job_num == job_model.job_num:
            continue
        spec = get_job_spec(replica_job_model)
        if spec.node_group_index == my_group or (
            next_master is not None and replica_job_model.job_num == next_master
        ):
            replica_job_model.waiting_master_job = False


async def _provision_new_capacity(
    project: ProjectModel,
    fleet_model: FleetModel,
    job_model: JobModel,
    run: Run,
    jobs: list[Job],
    master_job_provisioning_data: Optional[JobProvisioningData] = None,
    volumes: Optional[list[list[Volume]]] = None,
) -> Union[
    _TerminateSubmittedJobResult, _FailedNewCapacityProvisioning, _ProvisionNewCapacityResult
]:
    secrets = await _load_project_secrets(project=project)
    jobs = copy.deepcopy(jobs)
    for job in jobs:
        job.job_spec.image_name, job.job_spec.registry_auth = apply_server_docker_defaults(
            job.job_spec.image_name, job.job_spec.registry_auth
        )
        try:
            interpolate_job_spec_secrets(job.job_spec, secrets)
        except InterpolatorError as e:
            return _TerminateSubmittedJobResult(
                reason=JobTerminationReason.TERMINATED_BY_SERVER,
                message=f"Secrets interpolation error: {e.args[0]}",
            )
    job = jobs[0]
    if volumes is None:
        volumes = []
    # New-capacity provisioning is reached only for fleet-backed jobs. During
    # the transition, legacy in-flight jobs may still have no attached
    # instance; otherwise any attached instance here is expected to be the
    # placeholder created during assignment.
    effective_profile_and_requirements = _get_effective_profile_and_requirements(
        job_model=job_model,
        run=run,
        job=job,
        fleet_model=fleet_model,
    )
    if effective_profile_and_requirements is None:
        return _FailedNewCapacityProvisioning(placement_group_cleanup=None)
    profile, requirements = effective_profile_and_requirements

    placement_group_models = await _load_fleet_placement_group_models(fleet_model.id)
    new_placement_group_models: list[PlacementGroupModel] = []
    known_placement_group_ids = {
        placement_group_model.id for placement_group_model in placement_group_models
    }
    placement_group_model = get_placement_group_model_for_job(
        placement_group_models=placement_group_models,
        fleet_model=fleet_model,
    )
    multinode = requirements.multinode or is_multinode_job(job)
    # New instances belong to the fleet's project, which differs from
    # the job's project if the fleet is imported.
    fleet_project = fleet_model.project
    async with backends_cache.lease_project_backends(fleet_project) as backends:
        offers = await get_offers_by_requirements(
            backends=backends,
            profile=profile,
            requirements=requirements,
            exclude_not_available=True,
            multinode=multinode,
            master_job_provisioning_data=master_job_provisioning_data,
            volumes=volumes,
            privileged=job.job_spec.privileged,
            instance_mounts=check_run_spec_requires_instance_mounts(run.run_spec),
            create_instance_support=new_instances_in_fleet_require_create_instance_support(
                fleet_model, job_project_id=project.id
            ),
            placement_group=placement_group_model_to_placement_group_optional(
                placement_group_model
            ),
        )
        extra_authorized_keys = get_extra_authorized_keys(run.run_spec)
        offers_left = deque(offers)
        # Offers to try again at a higher price, see `NoCapacityAtPriceError`.
        deferred_offers: list[tuple[Backend, InstanceOfferWithAvailability]] = []
        offers_tried = 0
        skip_reasons: list[str] = []
        offer_errors: list[_OfferAttemptError] = []
        while True:
            backend_with_offer = pop_next_offer(
                offers_left,
                deferred_offers,
                # Deferred offers were already passed to the backend at a lower price,
                # so they count against the limit too.
                new_offers_allowed=(
                    offers_tried + len(deferred_offers) < settings.MAX_OFFERS_TRIED
                ),
            )
            if backend_with_offer is None:
                break
            backend, offer = backend_with_offer
            logger.debug(
                "%s: trying %s in %s/%s for $%0.4f per hour",
                fmt(job_model),
                offer.instance.name,
                offer.backend.value,
                offer.region,
                offer.price,
            )
            offer_volumes = _get_offer_volumes(volumes, offer)
            job_configurations = [
                JobConfiguration(job=job_to_run, volumes=offer_volumes) for job_to_run in jobs
            ]
            compute = backend.compute()
            if master_job_provisioning_data is not None:
                offer = get_instance_offer_with_restricted_az(
                    instance_offer=offer,
                    master_job_provisioning_data=master_job_provisioning_data,
                )
            if (
                # The first real instance in an empty cluster fleet is responsible
                # for creating/selecting the placement group. A placeholder alone
                # must not suppress that path.
                not filter_non_placeholder_instances(fleet_model.instances)
                and is_cloud_cluster(fleet_model)
                and offer.backend in BACKENDS_WITH_PLACEMENT_GROUPS_SUPPORT
                and isinstance(compute, ComputeWithPlacementGroupSupport)
                and await can_use_placement_groups(
                    compute=compute,
                    instance_offer=offer,
                    reservation=requirements.reservation,
                )
            ):
                placement_group_model = await find_or_create_suitable_placement_group(
                    fleet_model=fleet_model,
                    placement_groups=placement_group_models,
                    instance_offer=offer,
                    compute=compute,
                )
                if placement_group_model is None:
                    skip_reasons.append("no compatible placement group")
                    continue
                if placement_group_model.id not in known_placement_group_ids:
                    new_placement_group_models.append(placement_group_model)
                    placement_group_models.append(placement_group_model)
                    known_placement_group_ids.add(placement_group_model.id)
            offers_tried += 1
            try:
                # Use run_jobs only for a real batch (2+ jobs). A 1-job batch must
                # stay on run_job: Slurm gets node_count=1 there, and RunPod's
                # Instant Cluster API rejects pod_count=1 (only sizes like 2/4/8).
                use_group_provisioning = (
                    offer.backend in BACKENDS_WITH_GROUP_PROVISIONING_SUPPORT and len(jobs) > 1
                )
                if use_group_provisioning:
                    assert isinstance(compute, ComputeWithGroupProvisioningSupport)
                    compute_group_provisioning_data = await run_async(
                        compute.run_jobs,
                        run,
                        job_configurations,
                        offer,
                        fleet_project.name,
                        fleet_project.ssh_public_key,
                        fleet_project.ssh_private_key,
                        placement_group_model_to_placement_group_optional(placement_group_model),
                        requirements,
                        extra_authorized_keys,
                    )
                    return _ProvisionNewCapacityResult(
                        provisioning_data=compute_group_provisioning_data,
                        offer=offer,
                        effective_profile=profile,
                        placement_group_cleanup=_build_placement_group_cleanup(
                            fleet_model=fleet_model,
                            offers_tried=offers_tried,
                            selected_placement_group_id=(
                                None if placement_group_model is None else placement_group_model.id
                            ),
                            new_placement_group_models=new_placement_group_models,
                        ),
                    )
                placeholder_instance = job_model.instance
                if (
                    placeholder_instance is not None
                    and is_placeholder_instance(placeholder_instance)
                    and len(job.job_submissions) > 0
                ):
                    # `run_job()` sets the placeholder's `provider_ref` on the resources it creates
                    job.job_submissions[-1].provider_ref = placeholder_instance.provider_ref
                job_provisioning_data = await run_async(
                    compute.run_job,
                    run,
                    job,
                    offer,
                    fleet_project.name,
                    fleet_project.ssh_public_key,
                    fleet_project.ssh_private_key,
                    offer_volumes,
                    placement_group_model_to_placement_group_optional(placement_group_model),
                    requirements,
                    extra_authorized_keys,
                )
                return _ProvisionNewCapacityResult(
                    provisioning_data=job_provisioning_data,
                    offer=offer,
                    effective_profile=profile,
                    placement_group_cleanup=_build_placement_group_cleanup(
                        fleet_model=fleet_model,
                        offers_tried=offers_tried,
                        selected_placement_group_id=(
                            None if placement_group_model is None else placement_group_model.id
                        ),
                        new_placement_group_models=new_placement_group_models,
                    ),
                )
            except SkipOffer as e:
                offers_tried -= 1
                skip_reasons.append(str(e) or "offer skipped")
                logger.info(
                    "%s: %s launch in %s/%s skipped: %s",
                    fmt(job_model),
                    offer.instance.name,
                    offer.backend.value,
                    offer.region,
                    e,
                )
                continue
            except BackendError as e:
                if isinstance(e, NoCapacityAtPriceError) and e.price > offer.price:
                    # The offer is tried again at `e.price` once no cheaper offer is left.
                    # Until then it counts against the limit as a deferred offer,
                    # not in `offers_tried`.
                    offers_tried -= 1
                    deferred_offers.append((backend, offer.model_copy(update={"price": e.price})))
                    logger.debug(
                        "%s: %s launch in %s/%s has no capacity for $%0.4f per hour,"
                        " deferred to $%0.4f",
                        fmt(job_model),
                        offer.instance.name,
                        offer.backend.value,
                        offer.region,
                        offer.price,
                        e.price,
                    )
                    continue
                offer_errors.append(_get_offer_attempt_error(offer=offer, error=e))
                logger.warning(
                    "%s: %s launch in %s/%s failed: %s",
                    fmt(job_model),
                    offer.instance.name,
                    offer.backend.value,
                    offer.region,
                    repr(e),
                )
                continue
            except Exception as e:
                offer_errors.append(_get_offer_attempt_error(offer=offer, error=e))
                logger.exception(
                    "%s: got exception when launching %s in %s/%s",
                    fmt(job_model),
                    offer.instance.name,
                    offer.backend.value,
                    offer.region,
                )
                continue
        return _FailedNewCapacityProvisioning(
            message=_get_new_capacity_failure_message(
                fleet_name=fleet_model.name,
                attempts=_NewCapacityAttempts(
                    total=len(offers),
                    tried=offers_tried,
                    skip_reasons=skip_reasons,
                    errors=offer_errors,
                    # Offers are left only if the attempt limit, not the offer list, ended the loop.
                    limit_reached=len(offers_left) > 0,
                ),
            ),
            placement_group_cleanup=_build_placement_group_cleanup(
                fleet_model=fleet_model,
                offers_tried=offers_tried,
                selected_placement_group_id=None,
                new_placement_group_models=new_placement_group_models,
            ),
        )


_MAX_OFFER_ERROR_LEN = 200


def _get_offer_attempt_error(
    offer: InstanceOfferWithAvailability,
    error: Exception,
) -> _OfferAttemptError:
    # Backend errors may be multiline and arbitrarily long since they often wrap cloud API errors.
    message = " ".join(str(error).split()) or type(error).__name__
    if len(message) > _MAX_OFFER_ERROR_LEN:
        message = message[:_MAX_OFFER_ERROR_LEN] + "..."
    return _OfferAttemptError(
        backend=offer.backend.value,
        region=offer.region,
        instance=offer.instance.name,
        error=message,
    )


async def _load_project_secrets(project: ProjectModel) -> dict[str, str]:
    async with get_session_ctx() as session:
        return await get_project_secrets_mapping(session=session, project=project)


async def _load_fleet_placement_group_models(fleet_id: uuid.UUID) -> list["PlacementGroupModel"]:
    async with get_session_ctx() as session:
        res = await session.execute(
            select(PlacementGroupModel)
            .where(
                and_(
                    PlacementGroupModel.fleet_id == fleet_id,
                    PlacementGroupModel.deleted == False,
                    PlacementGroupModel.fleet_deleted == False,
                )
            )
            .options(
                joinedload(PlacementGroupModel.project).load_only(
                    ProjectModel.id,
                    ProjectModel.name,
                )
            )
        )
        return list(res.scalars().all())


def _build_placement_group_cleanup(
    fleet_model: FleetModel,
    offers_tried: int,
    selected_placement_group_id: Optional[uuid.UUID],
    new_placement_group_models: list[PlacementGroupModel],
) -> Optional[_PlacementGroupCleanup]:
    # Treat placeholder-only fleets as empty so a failed first-instance attempt
    # still cleans up placement groups created for that attempt.
    if filter_non_placeholder_instances(fleet_model.instances) or offers_tried == 0:
        return None
    return _PlacementGroupCleanup(
        fleet_id=fleet_model.id,
        selected_placement_group_id=selected_placement_group_id,
        new_placement_group_models=new_placement_group_models,
    )


async def _load_placement_group_cleanup_fleet(
    session: AsyncSession,
    fleet_id: uuid.UUID,
) -> FleetModel:
    res = await session.execute(
        select(FleetModel)
        .where(FleetModel.id == fleet_id)
        .options(joinedload(FleetModel.project).load_only(ProjectModel.id, ProjectModel.name))
    )
    return res.unique().scalar_one()


async def _persist_placement_group_cleanup(
    session: AsyncSession,
    fleet_model: FleetModel,
    placement_group_cleanup: Optional[_PlacementGroupCleanup],
) -> None:
    if placement_group_cleanup is None:
        return

    assert fleet_model.id == placement_group_cleanup.fleet_id
    except_placement_group_ids = ()
    if placement_group_cleanup.selected_placement_group_id is not None:
        except_placement_group_ids = (placement_group_cleanup.selected_placement_group_id,)
    await schedule_fleet_placement_groups_deletion(
        session=session,
        fleet_id=placement_group_cleanup.fleet_id,
        except_placement_group_ids=except_placement_group_ids,
    )
    for placement_group_model in placement_group_cleanup.new_placement_group_models:
        placement_group_model.project = fleet_model.project
        placement_group_model.fleet = fleet_model
        placement_group_model.fleet_deleted = (
            placement_group_model.id != placement_group_cleanup.selected_placement_group_id
        )
        session.add(placement_group_model)


def _get_effective_profile_and_requirements(
    job_model: JobModel,
    run: Run,
    job: Job,
    fleet_model: FleetModel,
) -> Optional[tuple[Profile, Requirements]]:
    fleet_spec = get_fleet_spec(fleet_model)
    try:
        effective_profile, requirements = get_run_profile_and_requirements_in_fleet(
            job=job,
            run_spec=run.run_spec,
            fleet_spec=fleet_spec,
        )
    except ValueError as e:
        logger.debug("%s: %s", fmt(job_model), e.args[0])
        return None
    # TODO: Respect fleet provisioning properties such as tags.
    return effective_profile, requirements


def _get_offer_volumes(
    volumes: list[list[Volume]],
    offer: InstanceOfferWithAvailability,
) -> list[Volume]:
    return [
        _get_offer_mount_point_volume(mount_point_volumes, offer)
        for mount_point_volumes in volumes
    ]


def _get_offer_mount_point_volume(
    volumes: list[Volume],
    offer: InstanceOfferWithAvailability,
) -> Volume:
    for volume in volumes:
        if not volume.matches_location(offer.backend, offer.region):
            continue
        return volume
    raise ServerClientError("Failed to find an eligible volume for the mount point")


async def _defer_submitted_job(
    session: AsyncSession,
    job_model: JobModel,
    result: _DeferSubmittedJobResult,
) -> None:
    logger.debug("%s: %s", fmt(job_model), result.log_message)
    if result.wake_fleet_id is not None:
        # Cross-pipeline write is ok: worst case the fleet is processed one extra time.
        await skip_fleet_min_processing_interval(session, result.wake_fleet_id)
    await _mark_job_processed(session=session, job_model=job_model)


async def _terminate_submitted_job(
    session: AsyncSession,
    job_model: JobModel,
    reason: JobTerminationReason,
    message: Optional[str] = None,
) -> None:
    job_model.termination_reason = reason
    if message is not None:
        job_model.termination_reason_message = message
    switch_job_status(session, job_model, JobStatus.TERMINATING)
    await _mark_job_processed(session=session, job_model=job_model)


async def _mark_job_processed(session: AsyncSession, job_model: JobModel) -> None:
    job_model.last_processed_at = get_current_datetime()
    job_model.lock_expires_at = None
    job_model.lock_token = None
    job_model.lock_owner = None
    await session.commit()


async def _reset_job_lock_for_retry(
    session: AsyncSession,
    item: JobSubmittedPipelineItem,
) -> None:
    res = await session.execute(
        update(JobModel)
        .where(
            JobModel.id == item.id,
            JobModel.lock_token == item.lock_token,
        )
        # Keep `lock_owner` so retry paths preserve submitted-jobs ownership intent
        # while dropping only the stale token/expiry fields.
        .values(
            lock_expires_at=None,
            lock_token=None,
            last_processed_at=get_current_datetime(),
        )
        .returning(JobModel.id)
    )
    if res.scalar_one_or_none() is None:
        log_lock_token_changed_on_reset(logger)
    await session.commit()
