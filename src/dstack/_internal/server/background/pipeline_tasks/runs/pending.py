import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from dstack._internal.core.errors import JobConfigurationError, TransientJobConfigurationError
from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.runs import RunSpec, RunStatus, RunTerminationReason
from dstack._internal.proxy.gateway.schemas.stats import PerWindowStats
from dstack._internal.server.background.pipeline_tasks.base import ItemUpdateMap
from dstack._internal.server.background.pipeline_tasks.runs.common import (
    build_scale_up_job_models,
    compute_desired_replica_counts,
)
from dstack._internal.server.models import JobModel, RunModel
from dstack._internal.server.services.logging import fmt
from dstack._internal.server.services.runs import gateway_registration_failed
from dstack._internal.utils.common import format_pretty_duration, get_current_datetime
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


class PendingRunUpdateMap(ItemUpdateMap, total=False):
    status: RunStatus
    termination_reason: Optional[RunTerminationReason]
    termination_reason_message: Optional[str]
    resubmission_attempt: int
    resubmission_attempt_at: Optional[datetime]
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

    if run_model.resubmission_attempt > 0 and not _is_ready_for_resubmission(run_model):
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
        ),
        new_job_models=all_new_job_models,
    )


def _get_job_configuration_error_result(
    run_model: RunModel, error: JobConfigurationError
) -> PendingResult:
    """
    Delays the next resubmission attempt if the error is transient.
    Otherwise, terminates the run since its jobs cannot be resubmitted.
    """
    if isinstance(error, TransientJobConfigurationError):
        resubmission_attempt = run_model.resubmission_attempt + 1
        retry_delay = format_pretty_duration(
            int(_get_retry_delay(resubmission_attempt).total_seconds())
        )
        logger.warning(
            "%s: failed to create job submissions, will retry in %s: %s",
            fmt(run_model),
            retry_delay,
            error.msg,
        )
        return PendingResult(
            run_update_map=PendingRunUpdateMap(
                resubmission_attempt=resubmission_attempt,
                resubmission_attempt_at=get_current_datetime(),
            ),
            new_job_models=[],
            event_message=(
                f"Failed to create job submissions, will retry in {retry_delay}: {error.msg}"
            ),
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
    resubmission_attempt_at = run_model.resubmission_attempt_at
    if resubmission_attempt_at is None:
        # Runs that became pending before `resubmission_attempt_at` was introduced.
        if not run_model.jobs:
            return True
        resubmission_attempt_at = max(job.last_processed_at for job in run_model.jobs)
    duration_since_attempt = get_current_datetime() - resubmission_attempt_at
    return duration_since_attempt >= _get_retry_delay(run_model.resubmission_attempt)


# We use exponentially increasing retry delays for pending runs.
# This prevents creation of too many job submissions for runs stuck in pending,
# e.g. when users set retry for a long period without capacity.
_PENDING_RETRY_DELAYS = [
    timedelta(minutes=1),
    timedelta(minutes=2),
    timedelta(minutes=5),
    timedelta(minutes=10),
]


def _get_retry_delay(resubmission_attempt: int) -> timedelta:
    if resubmission_attempt - 1 < len(_PENDING_RETRY_DELAYS):
        return _PENDING_RETRY_DELAYS[resubmission_attempt - 1]
    return _PENDING_RETRY_DELAYS[-1]
