import json
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from dstack._internal.core.errors import JobConfigurationError, TransientJobConfigurationError
from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.runs import RunSpec, RunStatus, RunTerminationReason
from dstack._internal.proxy.gateway.schemas.stats import PerWindowStats
from dstack._internal.server.background.pipeline_tasks.base import ItemUpdateMap
from dstack._internal.server.background.pipeline_tasks.runs.common import (
    build_scale_up_job_models,
    can_create_job_submissions,
    compute_desired_replica_counts,
    get_job_submission_failure_event_message,
    get_retry_delay,
)
from dstack._internal.server.db import get_session_ctx
from dstack._internal.server.models import JobModel, RunModel
from dstack._internal.server.services.logging import fmt
from dstack._internal.server.services.runs import gateway_registration_failed
from dstack._internal.server.services.runs.priority import can_retrying_run_get_released_instances
from dstack._internal.utils.common import get_current_datetime
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


class PendingRunUpdateMap(ItemUpdateMap, total=False):
    status: RunStatus
    termination_reason: Optional[RunTerminationReason]
    termination_reason_message: Optional[str]
    job_submission_failures: int
    job_submission_failed_at: Optional[datetime]
    desired_replica_count: int
    desired_replica_counts: Optional[str]


@dataclass
class PendingContext:
    run_model: RunModel
    run_spec: RunSpec
    secrets: dict
    locked_job_ids: set[uuid.UUID]
    gateway_stats: Optional[PerWindowStats] = None


@dataclass
class PendingResult:
    run_update_map: PendingRunUpdateMap
    new_job_models: list[JobModel]
    event_message: Optional[str] = None
    """A run event to emit along with the update, e.g. why the run keeps pending."""


async def process_pending_run(context: PendingContext) -> Optional[PendingResult]:
    """
    Returns None if the run is not ready for processing (retry delay not met,
    zero-scaled service, etc.). Otherwise returns a result describing the
    desired state change and pre-built job models.
    """
    run_model = context.run_model
    run_spec = context.run_spec

    if gateway_registration_failed(run_model):
        return PendingResult(
            run_update_map=PendingRunUpdateMap(
                status=RunStatus.TERMINATING,
                termination_reason=RunTerminationReason.GATEWAY_ERROR,
                termination_reason_message=None,
            ),
            new_job_models=[],
        )

    if (
        run_model.resubmission_attempt > 0
        and not _is_ready_for_resubmission(run_model)
        and not await _can_get_released_instances(run_model)
    ):
        return None

    if not can_create_job_submissions(run_model):
        return None

    if run_spec.configuration.type == "service":
        return await _process_pending_service(context)

    desired_replica_count = 1
    try:
        new_job_models = await build_scale_up_job_models(
            run_model=run_model,
            run_spec=run_spec,
            secrets=context.secrets,
            replicas_diff=desired_replica_count,
        )
    except JobConfigurationError as e:
        return _get_job_configuration_error_result(run_model, e)
    return PendingResult(
        run_update_map=PendingRunUpdateMap(
            status=RunStatus.SUBMITTED,
            desired_replica_count=desired_replica_count,
            job_submission_failures=0,
            job_submission_failed_at=None,
        ),
        new_job_models=new_job_models,
    )


async def _process_pending_service(context: PendingContext) -> Optional[PendingResult]:
    run_model = context.run_model
    run_spec = context.run_spec
    assert isinstance(run_spec.configuration, ServiceConfiguration)
    configuration = run_spec.configuration

    total, per_group_desired = compute_desired_replica_counts(
        run_model=run_model,
        configuration=configuration,
        gateway_stats=context.gateway_stats,
        last_scaled_at=None,
    )
    if total == 0:
        return None

    all_new_job_models: list[JobModel] = []
    next_replica_num = max((j.replica_num for j in run_model.jobs), default=-1) + 1
    for group in configuration.replica_groups:
        assert group.name is not None
        group_desired = per_group_desired.get(group.name, 0)
        if group_desired <= 0:
            continue
        try:
            new_job_models = await build_scale_up_job_models(
                run_model=run_model,
                run_spec=run_spec,
                secrets=context.secrets,
                replicas_diff=group_desired,
                group_name=group.name,
                replica_num_start=next_replica_num,
            )
        except JobConfigurationError as e:
            return _get_job_configuration_error_result(run_model, e)
        next_replica_num += group_desired
        all_new_job_models.extend(new_job_models)

    return PendingResult(
        run_update_map=PendingRunUpdateMap(
            status=RunStatus.SUBMITTED,
            desired_replica_count=total,
            desired_replica_counts=json.dumps(per_group_desired),
            job_submission_failures=0,
            job_submission_failed_at=None,
        ),
        new_job_models=all_new_job_models,
    )


def _get_job_configuration_error_result(
    run_model: RunModel, error: JobConfigurationError
) -> PendingResult:
    """
    Delays the next attempt to create job submissions if the error is transient.
    Otherwise, terminates the run since its jobs cannot be resubmitted.
    """
    if isinstance(error, TransientJobConfigurationError):
        job_submission_failures = run_model.job_submission_failures + 1
        event_message = get_job_submission_failure_event_message(job_submission_failures, error)
        logger.warning("%s: %s", fmt(run_model), event_message)
        return PendingResult(
            run_update_map=PendingRunUpdateMap(
                job_submission_failures=job_submission_failures,
                job_submission_failed_at=get_current_datetime(),
            ),
            new_job_models=[],
            event_message=event_message,
        )
    logger.warning("%s: failed to create job submissions: %s", fmt(run_model), error.msg)
    return PendingResult(
        run_update_map=PendingRunUpdateMap(
            status=RunStatus.TERMINATING,
            termination_reason=RunTerminationReason.SERVER_ERROR,
            termination_reason_message=error.msg,
        ),
        new_job_models=[],
    )


def _is_ready_for_resubmission(run_model: RunModel) -> bool:
    if not run_model.jobs:
        # No jobs yet — should not be possible for resubmission, but allow processing.
        return True
    last_processed_at = max(job.last_processed_at for job in run_model.jobs)
    duration_since_processing = get_current_datetime() - last_processed_at
    return duration_since_processing >= get_retry_delay(run_model.resubmission_attempt)


async def _can_get_released_instances(run_model: RunModel) -> bool:
    """
    Returns `True` if the run retries on no capacity and can get all the instances it needs
    after an instance was released since its last attempt.
    """
    if not run_model.jobs:
        return False
    # An instance released while the last attempt was being processed counts too.
    last_submitted_at = max(job.submitted_at for job in run_model.jobs)
    async with get_session_ctx() as session:
        return await can_retrying_run_get_released_instances(
            session=session,
            run_model=run_model,
            released_after=last_submitted_at,
        )
