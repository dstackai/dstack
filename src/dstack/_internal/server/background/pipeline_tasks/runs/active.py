import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Awaitable, Callable, Dict, List, Optional, Set, Tuple, TypeVar

from sqlalchemy import func, select
from sqlalchemy.orm import load_only

from dstack._internal.core.errors import (
    JobConfigurationError,
    ServerError,
)
from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.profiles import RetryEvent, StopCriteria
from dstack._internal.core.models.runs import (
    JobSpec,
    JobStatus,
    JobTerminationReason,
    RunSpec,
    RunStatus,
    RunTerminationReason,
)
from dstack._internal.proxy.gateway.schemas.stats import PerWindowStats
from dstack._internal.server.background.pipeline_tasks.base import ItemUpdateMap
from dstack._internal.server.background.pipeline_tasks.runs.common import (
    PerGroupDesiredCounts,
    build_scale_up_job_models,
    can_create_job_submissions,
    compute_desired_replica_counts,
    get_job_submission_failure_event_message,
)
from dstack._internal.server.db import get_session_ctx
from dstack._internal.server.models import JobModel, RunModel
from dstack._internal.server.services.jobs import (
    get_job_spec,
    get_job_specs_from_run_spec,
    get_jobs_from_run_spec,
    group_jobs_by_replica_latest,
    job_spec_updatable_in_place,
)
from dstack._internal.server.services.logging import fmt
from dstack._internal.server.services.runs import (
    create_job_model_for_new_submission,
    gateway_registration_failed,
)
from dstack._internal.server.services.runs.replicas import (
    build_replica_lists,
    get_group_rollout_state,
    has_out_of_date_replicas,
    job_belongs_to_group,
)
from dstack._internal.utils.common import get_current_datetime
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)

ROLLING_DEPLOYMENT_MAX_SURGE = 1  # at most one extra replica during rolling deployment


class ActiveRunUpdateMap(ItemUpdateMap, total=False):
    status: RunStatus
    termination_reason: Optional[RunTerminationReason]
    termination_reason_message: Optional[str]
    fleet_id: Optional[uuid.UUID]
    resubmission_attempt: int
    job_submission_failures: int
    job_submission_failed_at: Optional[datetime]
    desired_replica_count: int
    desired_replica_counts: Optional[str]  # JSON


class ActiveRunJobUpdateMap(ItemUpdateMap, total=False):
    status: JobStatus
    termination_reason: Optional[JobTerminationReason]
    termination_reason_message: Optional[str]
    deployment_num: int
    graceful_termination_attempts: int


@dataclass
class ActiveContext:
    run_model: RunModel
    run_spec: RunSpec
    secrets: dict
    locked_job_ids: set[uuid.UUID]
    gateway_stats: Optional[PerWindowStats] = None


@dataclass
class _JobBuildsState:
    """State of attempts to build jobs during one pass of an active run."""

    retry_delay_passed: bool
    """Whether the retry delay since the last failure to build jobs has passed."""
    error: Optional[JobConfigurationError] = None
    """The first failure to build jobs in this pass. Later builds are skipped."""
    succeeded: bool = False
    """Whether jobs were built in this pass."""


@dataclass
class ActiveResult:
    run_update_map: ActiveRunUpdateMap
    new_job_models: list[JobModel]
    job_id_to_update_map: dict[uuid.UUID, ActiveRunJobUpdateMap]
    event_message: Optional[str] = None
    """A run event to emit along with the update, e.g. why new jobs are not created."""


@dataclass
class _ReplicaAnalysis:
    """Per-replica classification of job states for determining the run's next status."""

    replica_num: int
    job_models: List[JobModel]
    contributed_statuses: Set[RunStatus] = field(default_factory=set)
    """`RunStatus` values derived from this replica's jobs. Merged into the run-level
    analysis unless the replica is being retried as a whole."""
    termination_reasons: Set[RunTerminationReason] = field(default_factory=set)
    """Why the replica failed. Only populated when `FAILED` is in `contributed_statuses`."""
    needs_retry: bool = False
    """At least one job failed with a retryable reason and the retry duration hasn't been
    exceeded. When `True`, the replica does not contribute its statuses to the run-level
    analysis and is added to `replicas_to_retry` instead."""


@dataclass
class _RunAnalysis:
    """Aggregated replica analysis used to determine the run's next status.

    Each replica contributes `RunStatus` based on its jobs' statuses.
    The run's new status is the highest-priority value across all
    contributing replicas: FAILED > RUNNING > PROVISIONING > SUBMITTED > DONE.
    Replicas that need full retry do not contribute and instead cause a PENDING transition.
    """

    contributed_statuses: Set[RunStatus] = field(default_factory=set)
    termination_reasons: Set[RunTerminationReason] = field(default_factory=set)
    replicas_to_retry: List[Tuple[int, List[JobModel]]] = field(default_factory=list)
    """Replicas with retryable failures that haven't exceeded the retry duration."""


@dataclass
class _ActiveRunTransition:
    new_status: RunStatus
    termination_reason: Optional[RunTerminationReason] = None


async def process_active_run(context: ActiveContext) -> ActiveResult:
    run_model = context.run_model
    run_spec = context.run_spec

    fleet_id = _detect_fleet_id_from_jobs(run_model)
    analysis = await _analyze_active_run(run_model, run_spec.merged_profile.stop_criteria)
    transition = _get_active_run_transition(run_spec, run_model, analysis)

    run_update_map = _build_run_update_map(run_model, run_spec, transition, fleet_id)
    new_job_models: list[JobModel] = []
    job_id_to_update_map: Dict[uuid.UUID, ActiveRunJobUpdateMap] = {}
    job_builds_state = _JobBuildsState(retry_delay_passed=can_create_job_submissions(run_model))

    if transition.new_status == RunStatus.PENDING:
        job_id_to_update_map = _build_terminate_retrying_jobs_map(analysis.replicas_to_retry)
    elif transition.new_status not in {RunStatus.TERMINATING, RunStatus.PENDING}:
        # Retries and service processing are exclusive:
        # scaling and rolling don't count retrying replicas as active.
        # While the retry is skipped, service processing is held back too.
        if analysis.replicas_to_retry:
            new_job_models = await _build_retry_job_models_or_skip(
                context, job_builds_state, analysis.replicas_to_retry
            )
            # In a multi-node replica, one job may fail while siblings are still running.
            # Terminate those siblings so the entire replica retries cleanly.
            job_id_to_update_map = _build_terminate_retrying_jobs_map(analysis.replicas_to_retry)
        elif run_spec.configuration.type == "service":
            per_group_desired = _apply_desired_counts_to_update_map(run_update_map, context)
            # Service processing has multiple stages that never conflict:
            # - scaling skips groups with out-of-date replicas (rolling in progress),
            #   so for those groups only rolling manages replica creation and teardown;
            # - cleanup only targets removed groups (not in configuration.replica_groups).
            new_job_models, job_id_to_update_map = await _build_service_scaling_maps(
                context, job_builds_state, per_group_desired
            )

            deployment_maps, unchecked_job_ids = await _build_deployment_update_map(
                context, job_builds_state
            )
            job_id_to_update_map.update(deployment_maps)

            rolling_new, rolling_maps = await _build_rolling_deployment_maps(
                context,
                job_builds_state,
                per_group_desired,
                in_place_bumped_job_ids=set(deployment_maps.keys()),
                unchecked_job_ids=unchecked_job_ids,
            )
            new_job_models.extend(rolling_new)
            job_id_to_update_map.update(rolling_maps)

            cleanup_maps = _build_removed_groups_cleanup_maps(context)
            job_id_to_update_map.update(cleanup_maps)
        else:
            job_id_to_update_map, _ = await _build_deployment_update_map(context, job_builds_state)

    return ActiveResult(
        run_update_map=run_update_map,
        new_job_models=new_job_models,
        job_id_to_update_map=job_id_to_update_map,
        event_message=_update_job_submission_failures(run_model, job_builds_state, run_update_map),
    )


def _update_job_submission_failures(
    run_model: RunModel, job_builds_state: _JobBuildsState, run_update_map: ActiveRunUpdateMap
) -> Optional[str]:
    """
    Counts a failure to build jobs in this pass, or resets the count once jobs are built.
    Returns a run event message for the failure.
    """
    if job_builds_state.error is not None:
        job_submission_failures = run_model.job_submission_failures + 1
        run_update_map["job_submission_failures"] = job_submission_failures
        run_update_map["job_submission_failed_at"] = get_current_datetime()
        return get_job_submission_failure_event_message(
            job_submission_failures, job_builds_state.error
        )
    if job_builds_state.succeeded and run_model.job_submission_failures > 0:
        run_update_map["job_submission_failures"] = 0
        run_update_map["job_submission_failed_at"] = None
    return None


_T = TypeVar("_T")


async def _build_jobs_or_skip(
    run_model: RunModel,
    job_builds_state: _JobBuildsState,
    build: Callable[[], Awaitable[_T]],
    failure_message: str,
) -> Optional[_T]:
    """
    Returns None if jobs are not built: within the retry delay after the last failure,
    after a failure earlier in this pass, or on a new failure.
    """
    if not job_builds_state.retry_delay_passed or job_builds_state.error is not None:
        return None
    try:
        result = await build()
    except JobConfigurationError as e:
        logger.warning("%s: %s: %s", fmt(run_model), failure_message, e.msg)
        job_builds_state.error = e
        return None
    job_builds_state.succeeded = True
    return result


def _detect_fleet_id_from_jobs(run_model: RunModel) -> Optional[uuid.UUID]:
    """Detect fleet_id from job instances. Returns the current fleet_id if already set."""
    if run_model.fleet_id is not None:
        return run_model.fleet_id
    for job_model in run_model.jobs:
        if job_model.instance is not None and job_model.instance.fleet_id is not None:
            return job_model.instance.fleet_id
    return None


async def _analyze_active_run(
    run_model: RunModel, stop_criteria: Optional[StopCriteria]
) -> _RunAnalysis:
    run_analysis = _RunAnalysis()
    for replica_num, job_models in group_jobs_by_replica_latest(run_model.jobs):
        replica_analysis = await _analyze_active_run_replica(
            run_model=run_model,
            stop_criteria=stop_criteria,
            replica_num=replica_num,
            job_models=job_models,
        )
        _apply_replica_analysis(run_analysis, replica_analysis)
    return run_analysis


async def _analyze_active_run_replica(
    run_model: RunModel,
    stop_criteria: Optional[StopCriteria],
    replica_num: int,
    job_models: List[JobModel],
) -> _ReplicaAnalysis:
    if stop_criteria == StopCriteria.MASTER_DONE and _master_job_is_done(job_models):
        # The master decides the replica's outcome. The other jobs are neither waited for
        # nor retried, and their failures are ignored.
        return _ReplicaAnalysis(
            replica_num=replica_num,
            job_models=job_models,
            contributed_statuses={RunStatus.DONE},
        )

    contributed_statuses: Set[RunStatus] = set()
    termination_reasons: Set[RunTerminationReason] = set()
    needs_retry = False

    for job_model in job_models:
        if _job_is_done_or_finishing_done(job_model):
            contributed_statuses.add(RunStatus.DONE)
            continue

        if _job_was_scaled_down(job_model):
            continue

        replica_status = _get_non_terminal_replica_status(job_model)
        if replica_status is not None:
            contributed_statuses.add(replica_status)
            continue

        if _job_needs_retry_evaluation(job_model):
            current_duration = await _should_retry_job(run_model, job_model)
            if current_duration is None:
                contributed_statuses.add(RunStatus.FAILED)
                termination_reasons.add(RunTerminationReason.JOB_FAILED)
            elif _is_retry_duration_exceeded(job_model, current_duration):
                contributed_statuses.add(RunStatus.FAILED)
                termination_reasons.add(RunTerminationReason.RETRY_LIMIT_EXCEEDED)
            else:
                needs_retry = True
            continue

        raise ServerError(f"Unexpected job status {job_model.status}")

    return _ReplicaAnalysis(
        replica_num=replica_num,
        job_models=job_models,
        contributed_statuses=contributed_statuses,
        termination_reasons=termination_reasons,
        needs_retry=needs_retry,
    )


def _apply_replica_analysis(
    analysis: _RunAnalysis,
    replica_analysis: _ReplicaAnalysis,
) -> None:
    if RunStatus.FAILED in replica_analysis.contributed_statuses:
        analysis.contributed_statuses.add(RunStatus.FAILED)
        analysis.termination_reasons.update(replica_analysis.termination_reasons)
        return

    if replica_analysis.needs_retry:
        analysis.replicas_to_retry.append(
            (replica_analysis.replica_num, replica_analysis.job_models)
        )

    if not replica_analysis.needs_retry:
        analysis.contributed_statuses.update(replica_analysis.contributed_statuses)


def _master_job_is_done(job_models: List[JobModel]) -> bool:
    return any(j.job_num == 0 and _job_is_done_or_finishing_done(j) for j in job_models)


def _job_is_done_or_finishing_done(job_model: JobModel) -> bool:
    return job_model.status == JobStatus.DONE or (
        job_model.status == JobStatus.TERMINATING
        and job_model.termination_reason == JobTerminationReason.DONE_BY_RUNNER
    )


def _job_was_scaled_down(job_model: JobModel) -> bool:
    return job_model.termination_reason == JobTerminationReason.SCALED_DOWN


def _get_non_terminal_replica_status(job_model: JobModel) -> Optional[RunStatus]:
    if job_model.status == JobStatus.RUNNING:
        return RunStatus.RUNNING
    if job_model.status in {JobStatus.PROVISIONING, JobStatus.PULLING}:
        return RunStatus.PROVISIONING
    if job_model.status == JobStatus.SUBMITTED:
        return RunStatus.SUBMITTED
    return None


def _job_needs_retry_evaluation(job_model: JobModel) -> bool:
    return job_model.status == JobStatus.FAILED or (
        job_model.status in [JobStatus.TERMINATING, JobStatus.TERMINATED, JobStatus.ABORTED]
        and job_model.termination_reason
        not in {JobTerminationReason.DONE_BY_RUNNER, JobTerminationReason.SCALED_DOWN}
    )


async def _should_retry_job(
    run_model: RunModel,
    job_model: JobModel,
) -> Optional[timedelta]:
    """
    Checks if the job should be retried and returns the elapsed retry duration.

    For `no-capacity`, retry is limited by the time the job has been waiting for
    capacity: since the current execution started (the run submission time, or
    the trigger time for scheduled runs) or since the job was first submitted,
    whichever is later. Once the job has already provisioned, retry is limited by
    the time since the latest provisioned submission for that job.
    """
    job_spec = get_job_spec(job_model)
    if job_spec.retry is None:
        return None

    last_provisioned = await _load_last_provisioned_job(
        run_id=job_model.run_id,
        replica_num=job_model.replica_num,
        job_num=job_model.job_num,
    )

    if (
        job_model.termination_reason is not None
        and job_model.termination_reason.to_retry_event() == RetryEvent.NO_CAPACITY
        and last_provisioned is None
        and RetryEvent.NO_CAPACITY in job_spec.retry.on_events
    ):
        retry_started_at = run_model.submitted_at
        if run_model.next_triggered_at is not None:
            # Scheduled runs keep `next_triggered_at` pointing to the current trigger time while
            # retrying. Retryable failures go back to PENDING directly, and the terminating worker
            # advances `next_triggered_at` only when the current execution is over.
            retry_started_at = run_model.next_triggered_at
        # A job can be submitted long after the execution starts, for example when a service
        # scales up. Such a job has only been waiting for capacity since its first submission,
        # so counting from the execution start would already exceed `retry.duration` by the
        # time of its first `no-capacity` failure and terminate the whole run. Earlier
        # submissions of the same job still count, so the retry limit cannot be reset.
        first_submitted_at = await _load_first_submitted_at(
            run_id=job_model.run_id,
            replica_num=job_model.replica_num,
            job_num=job_model.job_num,
        )
        if first_submitted_at is not None:
            retry_started_at = max(retry_started_at, first_submitted_at)
        return get_current_datetime() - retry_started_at

    if (
        job_model.termination_reason is not None
        and job_model.termination_reason.to_retry_event() in job_spec.retry.on_events
        and last_provisioned is not None
    ):
        return get_current_datetime() - last_provisioned.last_processed_at

    return None


async def _load_last_provisioned_job(
    run_id: uuid.UUID,
    replica_num: int,
    job_num: int,
) -> Optional[JobModel]:
    """Load the last submission with provisioning data for a single (replica_num, job_num)."""
    async with get_session_ctx() as session:
        res = await session.execute(
            select(JobModel)
            .where(
                JobModel.run_id == run_id,
                JobModel.replica_num == replica_num,
                JobModel.job_num == job_num,
                JobModel.job_provisioning_data.is_not(None),
                # A late stockout has provisioning data even though no VM was allocated.
                JobModel.termination_reason.is_distinct_from(
                    JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY
                ),
            )
            .order_by(JobModel.submission_num.desc())
            .limit(1)
            .options(load_only(JobModel.last_processed_at))
        )
        return res.scalar_one_or_none()


async def _load_first_submitted_at(
    run_id: uuid.UUID,
    replica_num: int,
    job_num: int,
) -> Optional[datetime]:
    """Load when the job first started waiting for capacity for a single (replica_num, job_num)."""
    async with get_session_ctx() as session:
        res = await session.execute(
            select(func.min(JobModel.submitted_at)).where(
                JobModel.run_id == run_id,
                JobModel.replica_num == replica_num,
                JobModel.job_num == job_num,
            )
        )
        return res.scalar_one_or_none()


def _is_retry_duration_exceeded(job_model: JobModel, current_duration: timedelta) -> bool:
    job_spec = get_job_spec(job_model)
    if job_spec.retry is None:
        return True
    return current_duration > timedelta(seconds=job_spec.retry.duration)


def _get_active_run_transition(
    run_spec: RunSpec,
    run_model: RunModel,
    analysis: _RunAnalysis,
) -> _ActiveRunTransition:
    # Check `analysis.contributed_statuses` in the priority order.
    if RunStatus.FAILED in analysis.contributed_statuses:
        if RunTerminationReason.JOB_FAILED in analysis.termination_reasons:
            termination_reason = RunTerminationReason.JOB_FAILED
        elif RunTerminationReason.RETRY_LIMIT_EXCEEDED in analysis.termination_reasons:
            termination_reason = RunTerminationReason.RETRY_LIMIT_EXCEEDED
        else:
            raise ServerError(f"Unexpected termination reason {analysis.termination_reasons}")
        return _ActiveRunTransition(
            new_status=RunStatus.TERMINATING,
            termination_reason=termination_reason,
        )

    if gateway_registration_failed(run_model):
        return _ActiveRunTransition(
            new_status=RunStatus.TERMINATING,
            termination_reason=RunTerminationReason.GATEWAY_ERROR,
        )

    if RunStatus.RUNNING in analysis.contributed_statuses:
        return _ActiveRunTransition(new_status=RunStatus.RUNNING)
    if RunStatus.PROVISIONING in analysis.contributed_statuses:
        return _ActiveRunTransition(new_status=RunStatus.PROVISIONING)
    if RunStatus.SUBMITTED in analysis.contributed_statuses:
        return _ActiveRunTransition(new_status=RunStatus.SUBMITTED)
    if RunStatus.DONE in analysis.contributed_statuses and not analysis.replicas_to_retry:
        if run_spec.configuration.type == "service":
            # A service runs until stopped. While other replicas keep the run active,
            # scaling brings back replicas that exit with 0. When none are left,
            # the run is resubmitted as a whole, with a backoff.
            return _ActiveRunTransition(new_status=RunStatus.PENDING)
        return _ActiveRunTransition(
            new_status=RunStatus.TERMINATING,
            termination_reason=RunTerminationReason.ALL_JOBS_DONE,
        )
    if not analysis.contributed_statuses or analysis.contributed_statuses == {RunStatus.DONE}:
        # No active replicas remain — resubmit the entire run.
        # `contributed_statuses` is either empty (every replica is retrying) or contains
        # only DONE (some replicas finished, others need retry).
        return _ActiveRunTransition(new_status=RunStatus.PENDING)
    raise ServerError("Failed to determine run transition: unexpected active run state")


def _build_run_update_map(
    run_model: RunModel,
    run_spec: RunSpec,
    transition: _ActiveRunTransition,
    fleet_id: Optional[uuid.UUID],
) -> ActiveRunUpdateMap:
    update_map = ActiveRunUpdateMap()

    if fleet_id != run_model.fleet_id:
        update_map["fleet_id"] = fleet_id

    if run_model.status == transition.new_status:
        return update_map

    update_map["status"] = transition.new_status
    update_map["termination_reason"] = transition.termination_reason
    # Run-level failures with a message are set only by pending processing.
    update_map["termination_reason_message"] = None

    if transition.new_status == RunStatus.PROVISIONING:
        update_map["resubmission_attempt"] = 0
    elif transition.new_status == RunStatus.PENDING:
        update_map["resubmission_attempt"] = run_model.resubmission_attempt + 1
        # Unassign run from fleet so that a new fleet can be chosen when retrying
        update_map["fleet_id"] = None

    return update_map


def _build_terminate_retrying_jobs_map(
    replicas_to_retry: List[Tuple[int, List[JobModel]]],
) -> dict[uuid.UUID, ActiveRunJobUpdateMap]:
    job_id_to_update_map: dict[uuid.UUID, ActiveRunJobUpdateMap] = {}
    for _, replica_jobs in replicas_to_retry:
        for job_model in replica_jobs:
            if job_model.status.is_finished() or job_model.status == JobStatus.TERMINATING:
                continue
            job_id_to_update_map[job_model.id] = ActiveRunJobUpdateMap(
                status=JobStatus.TERMINATING,
                termination_reason=JobTerminationReason.TERMINATED_BY_SERVER,
                termination_reason_message="Run is to be resubmitted",
            )
    return job_id_to_update_map


async def _build_retry_job_models_or_skip(
    context: ActiveContext,
    job_builds_state: _JobBuildsState,
    replicas_to_retry: List[Tuple[int, List[JobModel]]],
) -> list[JobModel]:
    """
    Returns no jobs if they are not built, so the replicas are retried on a later pass
    until the retry duration is exceeded.
    """
    new_job_models = await _build_jobs_or_skip(
        context.run_model,
        job_builds_state,
        lambda: _build_retry_job_models(context, replicas_to_retry),
        "failed to build jobs to retry replicas",
    )
    return new_job_models or []


async def _build_retry_job_models(
    context: ActiveContext,
    replicas_to_retry: List[Tuple[int, List[JobModel]]],
) -> list[JobModel]:
    new_job_models: list[JobModel] = []
    for _, replica_jobs in replicas_to_retry:
        job_spec = get_job_spec(replica_jobs[0])
        replica_group_name = job_spec.replica_group
        new_jobs = await get_jobs_from_run_spec(
            run_spec=context.run_spec,
            secrets=context.secrets,
            replica_num=replica_jobs[0].replica_num,
            replica_group_name=replica_group_name,
        )
        assert len(new_jobs) == len(replica_jobs), (
            "Changing the number of jobs within a replica is not yet supported"
        )
        for old_job_model, new_job in zip(replica_jobs, new_jobs):
            # If some jobs in a retry replica are not finished, they must be terminated by the caller.
            job_model = create_job_model_for_new_submission(
                run_model=context.run_model,
                job=new_job,
                status=JobStatus.SUBMITTED,
                submission_num=old_job_model.submission_num + 1,
            )
            new_job_models.append(job_model)
    return new_job_models


async def _build_deployment_update_map(
    context: ActiveContext,
    job_builds_state: _JobBuildsState,
) -> tuple[dict[uuid.UUID, ActiveRunJobUpdateMap], set[uuid.UUID]]:
    """
    Bump deployment_num for jobs that do not require redeployment.
    Also returns IDs of jobs that could not be checked because their new job specs
    cannot be built.
    """
    run_model = context.run_model
    run_spec = context.run_spec
    job_id_to_update_map: dict[uuid.UUID, ActiveRunJobUpdateMap] = {}
    unchecked_job_ids: set[uuid.UUID] = set()

    if not has_out_of_date_replicas(run_model):
        return job_id_to_update_map, unchecked_job_ids

    for replica_num, job_models in group_jobs_by_replica_latest(run_model.jobs):
        if all(j.status.is_finished() for j in job_models):
            continue
        if all(j.deployment_num == run_model.deployment_num for j in job_models):
            continue

        replica_group_name = None
        if run_spec.configuration.type == "service":
            job_spec = get_job_spec(job_models[0])
            replica_group_name = job_spec.replica_group

        new_job_specs = await _get_job_specs_for_in_place_update(
            context, job_builds_state, replica_num, replica_group_name
        )
        if new_job_specs is None:
            unchecked_job_ids.update(j.id for j in job_models)
            continue
        assert len(new_job_specs) == len(job_models), (
            "Changing the number of jobs within a replica is not yet supported"
        )
        can_update_all_jobs = True
        for old_job_model, new_job_spec in zip(job_models, new_job_specs):
            old_job_spec = get_job_spec(old_job_model)
            if not job_spec_updatable_in_place(old_job_spec, new_job_spec):
                can_update_all_jobs = False
                break
        if can_update_all_jobs:
            for job_model in job_models:
                job_id_to_update_map[job_model.id] = ActiveRunJobUpdateMap(
                    deployment_num=run_model.deployment_num,
                )

    return job_id_to_update_map, unchecked_job_ids


async def _get_job_specs_for_in_place_update(
    context: ActiveContext,
    job_builds_state: _JobBuildsState,
    replica_num: int,
    replica_group_name: Optional[str],
) -> Optional[list[JobSpec]]:
    """Returns None if the job specs are not built, so the replica is not updated in place."""
    return await _build_jobs_or_skip(
        context.run_model,
        job_builds_state,
        lambda: get_job_specs_from_run_spec(
            run_spec=context.run_spec,
            secrets=context.secrets,
            replica_num=replica_num,
            replica_group_name=replica_group_name,
        ),
        f"failed to build jobs to update replica {replica_num} in place",
    )


def _compute_last_scaled_at(run_model: RunModel) -> Optional[datetime]:
    """Compute the timestamp of the most recent scaling event from replica data."""
    timestamps: list[datetime] = []
    active, inactive = build_replica_lists(run_model)
    for _, _, _, jobs in active:
        timestamps.append(min(j.submitted_at for j in jobs))
    for _, _, _, jobs in inactive:
        timestamps.append(max(j.last_processed_at for j in jobs))
    return max(timestamps) if timestamps else None


def _apply_desired_counts_to_update_map(
    run_update_map: ActiveRunUpdateMap,
    context: ActiveContext,
) -> PerGroupDesiredCounts:
    """Compute desired counts and add to run_update_map. Returns per-group desired counts."""
    configuration = context.run_spec.configuration
    assert isinstance(configuration, ServiceConfiguration)
    last_scaled_at = _compute_last_scaled_at(context.run_model)
    total, per_group_desired = compute_desired_replica_counts(
        context.run_model, configuration, context.gateway_stats, last_scaled_at
    )
    run_update_map["desired_replica_count"] = total
    run_update_map["desired_replica_counts"] = json.dumps(per_group_desired)
    return per_group_desired


def _build_scale_down_job_update_maps(
    active_replicas: list[tuple[int, bool, int, list[JobModel]]],
    count: int,
) -> dict[uuid.UUID, ActiveRunJobUpdateMap]:
    """
    Build job update maps for scaling down the least-important replicas.

    Running jobs are stopped gracefully, as on `dstack stop`, once their replica gets no more
    requests. See `JobTerminatingPipeline`.
    """
    job_id_to_update_map: dict[uuid.UUID, ActiveRunJobUpdateMap] = {}
    if count <= 0:
        return job_id_to_update_map
    for _, _, _, replica_jobs in reversed(active_replicas[-count:]):
        for job in replica_jobs:
            if job.status.is_finished() or job.status == JobStatus.TERMINATING:
                continue
            update_map = ActiveRunJobUpdateMap(
                status=JobStatus.TERMINATING,
                termination_reason=JobTerminationReason.SCALED_DOWN,
            )
            if job.status == JobStatus.RUNNING:
                update_map["graceful_termination_attempts"] = 0
            job_id_to_update_map[job.id] = update_map
    return job_id_to_update_map


async def _build_service_scaling_maps(
    context: ActiveContext,
    job_builds_state: _JobBuildsState,
    per_group_desired: PerGroupDesiredCounts,
) -> tuple[list[JobModel], dict[uuid.UUID, ActiveRunJobUpdateMap]]:
    """Build new jobs for scale-up and update maps for scale-down across all groups."""
    run_model = context.run_model
    configuration = context.run_spec.configuration
    assert isinstance(configuration, ServiceConfiguration)
    new_job_models: list[JobModel] = []
    job_id_to_update_map: dict[uuid.UUID, ActiveRunJobUpdateMap] = {}

    next_replica_num = max((job.replica_num for job in run_model.jobs), default=-1) + 1

    for group in configuration.replica_groups:
        assert group.name is not None
        group_desired = per_group_desired.get(group.name, 0)
        active_replicas, _ = build_replica_lists(run_model, group_filter=group.name)
        diff = group_desired - len(active_replicas)

        if diff == 0:
            continue

        # During rolling deployment, skip the group entirely —
        # _build_rolling_deployment_maps handles both surge and teardown.
        if has_out_of_date_replicas(run_model, group_filter=group.name):
            continue

        if diff > 0:
            new_jobs = await _build_scale_up_job_models_or_skip(
                context,
                job_builds_state,
                replicas_diff=diff,
                group_name=group.name,
                replica_num_start=next_replica_num,
            )
            new_job_models.extend(new_jobs)
            # Advance next_replica_num past any newly created replicas
            if new_jobs:
                max_new = max(j.replica_num for j in new_jobs)
                next_replica_num = max(next_replica_num, max_new + 1)
        else:
            scale_down_maps = _build_scale_down_job_update_maps(active_replicas, abs(diff))
            job_id_to_update_map.update(scale_down_maps)

    return (
        new_job_models,
        job_id_to_update_map,
    )


async def _build_scale_up_job_models_or_skip(
    context: ActiveContext,
    job_builds_state: _JobBuildsState,
    replicas_diff: int,
    group_name: str,
    replica_num_start: int,
) -> list[JobModel]:
    """Returns no jobs if they are not built, so the group is not scaled up this time."""
    new_job_models = await _build_jobs_or_skip(
        context.run_model,
        job_builds_state,
        lambda: build_scale_up_job_models(
            run_model=context.run_model,
            run_spec=context.run_spec,
            secrets=context.secrets,
            replicas_diff=replicas_diff,
            group_name=group_name,
            replica_num_start=replica_num_start,
        ),
        f"failed to build jobs to scale up replica group {group_name}",
    )
    return new_job_models or []


def _has_out_of_date_replicas(
    run_model: RunModel,
    group_name: str,
    exclude_job_ids: Set[uuid.UUID],
) -> bool:
    """Check for out-of-date replicas, treating jobs in `exclude_job_ids` as up-to-date."""
    for job in run_model.jobs:
        if job.id in exclude_job_ids:
            continue
        if not job_belongs_to_group(job, group_name):
            continue
        if job.deployment_num < run_model.deployment_num and not (
            job.status.is_finished() or job.termination_reason == JobTerminationReason.SCALED_DOWN
        ):
            return True
    return False


async def _build_rolling_deployment_maps(
    context: ActiveContext,
    job_builds_state: _JobBuildsState,
    per_group_desired: PerGroupDesiredCounts,
    in_place_bumped_job_ids: Set[uuid.UUID],
    unchecked_job_ids: Set[uuid.UUID],
) -> tuple[list[JobModel], dict[uuid.UUID, ActiveRunJobUpdateMap]]:
    """Build scale-up models and scale-down maps for rolling deployment across all groups.

    Jobs in `in_place_bumped_job_ids` are about to have their deployment_num bumped
    in-place. We exclude them from the out-of-date check so rolling deployment only
    targets replicas that actually need replacement.

    Jobs in `unchecked_job_ids` could not be checked for in-place update. Their groups are
    skipped so that their replicas are not replaced before it is known whether they need it.
    """
    run_model = context.run_model
    configuration = context.run_spec.configuration
    assert isinstance(configuration, ServiceConfiguration)
    new_job_models: list[JobModel] = []
    job_id_to_update_map: dict[uuid.UUID, ActiveRunJobUpdateMap] = {}

    next_replica_num = max((job.replica_num for job in run_model.jobs), default=-1) + 1

    for group in configuration.replica_groups:
        assert group.name is not None
        group_desired = per_group_desired.get(group.name, 0)
        # Check if there are truly out-of-date replicas (excluding in-place bumped jobs)
        if not _has_out_of_date_replicas(run_model, group.name, in_place_bumped_job_ids):
            continue
        if any(
            job.id in unchecked_job_ids and job_belongs_to_group(job, group.name)
            for job in run_model.jobs
        ):
            continue

        state = get_group_rollout_state(run_model, group)
        group_max = group_desired + ROLLING_DEPLOYMENT_MAX_SURGE

        # Scale up: create new up-to-date replicas if below max
        if state.non_terminated_replica_count < group_max:
            new_jobs = await _build_scale_up_job_models_or_skip(
                context,
                job_builds_state,
                replicas_diff=group_max - state.non_terminated_replica_count,
                group_name=group.name,
                replica_num_start=next_replica_num,
            )
            new_job_models.extend(new_jobs)
            if new_jobs:
                max_new = max(j.replica_num for j in new_jobs)
                next_replica_num = max(next_replica_num, max_new + 1)

        # Scale down: terminate not-receiving-traffic out-of-date + excess receiving-traffic replicas
        replicas_to_stop = state.not_receiving_traffic_out_of_date_replica_count
        replicas_to_stop += max(
            0,
            state.receiving_traffic_non_terminating_replica_count - group_desired,
        )
        if replicas_to_stop > 0:
            scale_down_maps = _build_scale_down_job_update_maps(
                state.active_replicas, replicas_to_stop
            )
            job_id_to_update_map.update(scale_down_maps)

    return new_job_models, job_id_to_update_map


def _build_removed_groups_cleanup_maps(
    context: ActiveContext,
) -> dict[uuid.UUID, ActiveRunJobUpdateMap]:
    """Terminate replicas from groups no longer in the configuration."""
    run_model = context.run_model
    configuration = context.run_spec.configuration
    assert isinstance(configuration, ServiceConfiguration)
    job_id_to_update_map: dict[uuid.UUID, ActiveRunJobUpdateMap] = {}

    existing_group_names: set[str] = set()
    for job in run_model.jobs:
        if job.status.is_finished():
            continue
        job_spec = get_job_spec(job)
        existing_group_names.add(job_spec.replica_group)

    new_group_names = {group.name for group in configuration.replica_groups}
    removed_group_names = existing_group_names - new_group_names

    for removed_group_name in removed_group_names:
        active_replicas, inactive_replicas = build_replica_lists(
            run_model=run_model,
            group_filter=removed_group_name,
        )
        if active_replicas:
            scale_down_maps = _build_scale_down_job_update_maps(
                active_replicas, len(active_replicas)
            )
            job_id_to_update_map.update(scale_down_maps)
        if inactive_replicas:
            scale_down_maps = _build_scale_down_job_update_maps(
                inactive_replicas, len(inactive_replicas)
            )
            job_id_to_update_map.update(scale_down_maps)

    return job_id_to_update_map
