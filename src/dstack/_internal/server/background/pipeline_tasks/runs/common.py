import json
import uuid
from datetime import datetime, timedelta
from typing import Optional

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.errors import JobConfigurationError
from dstack._internal.core.models.configurations import (
    ServiceConfiguration,
)
from dstack._internal.core.models.runs import JobStatus, JobTerminationReason, RunSpec
from dstack._internal.proxy.gateway.schemas.stats import PerWindowStats
from dstack._internal.server.models import JobModel, RunModel
from dstack._internal.server.services.jobs import get_job_spec, get_jobs_from_run_spec
from dstack._internal.server.services.runs import create_job_model_for_new_submission
from dstack._internal.server.services.runs.replicas import build_replica_lists
from dstack._internal.server.services.services.autoscalers import get_service_scaler
from dstack._internal.utils.common import format_pretty_duration, get_current_datetime

PerGroupDesiredCounts = dict[str, int]
"""Maps group_name → desired replica count"""


def compute_desired_replica_counts(
    run_model: RunModel,
    configuration: ServiceConfiguration,
    gateway_stats: Optional[PerWindowStats],
    last_scaled_at: Optional[datetime],
) -> tuple[int, PerGroupDesiredCounts]:
    """Returns (total_desired, per_group_desired_counts)."""
    replica_groups = configuration.replica_groups
    prev_counts: PerGroupDesiredCounts = (
        json.loads(run_model.desired_replica_counts) if run_model.desired_replica_counts else {}
    )
    desired_counts: PerGroupDesiredCounts = {}
    total = 0
    for group in replica_groups:
        scaler = get_service_scaler(group.replicas, group.scaling)
        assert group.name is not None, "Group name is always set"
        group_desired = scaler.get_desired_count(
            current_desired_count=prev_counts.get(group.name, group.replicas.min or 0),
            stats=gateway_stats,
            last_scaled_at=last_scaled_at,
        )
        desired_counts[group.name] = group_desired
        total += group_desired
    return total, desired_counts


async def build_scale_up_job_models(
    run_model: RunModel,
    run_spec: RunSpec,
    secrets: dict,
    replicas_diff: int,
    group_name: Optional[str] = None,
    replica_num_start: Optional[int] = None,
) -> list[JobModel]:
    """Build new JobModel instances for scaling up."""
    if replicas_diff <= 0:
        return []

    _, inactive_replicas = build_replica_lists(run_model, group_filter=group_name)
    new_job_models: list[JobModel] = []
    scheduled_replicas = 0

    # Retry inactive replicas first.
    for _, _, replica_num, replica_jobs in inactive_replicas:
        if scheduled_replicas == replicas_diff:
            break
        job_spec = get_job_spec(replica_jobs[0])
        replica_group_name = job_spec.replica_group
        new_jobs = await get_jobs_from_run_spec(
            run_spec=run_spec,
            secrets=secrets,
            replica_num=replica_num,
            replica_group_name=replica_group_name,
        )
        for old_job_model, new_job in zip(replica_jobs, new_jobs):
            job_model = create_job_model_for_new_submission(
                run_model=run_model,
                job=new_job,
                status=JobStatus.SUBMITTED,
                submission_num=old_job_model.submission_num + 1,
            )
            new_job_models.append(job_model)
        scheduled_replicas += 1

    # Create new replicas for the remainder
    if scheduled_replicas < replicas_diff:
        if replica_num_start is not None:
            first_replica_num = replica_num_start
        else:
            first_replica_num = max((job.replica_num for job in run_model.jobs), default=-1) + 1
        new_replicas_needed = replicas_diff - scheduled_replicas
        for i in range(new_replicas_needed):
            new_replica_num = first_replica_num + i
            new_jobs = await get_jobs_from_run_spec(
                run_spec=run_spec,
                secrets=secrets,
                replica_num=new_replica_num,
                replica_group_name=group_name,
            )
            for new_job in new_jobs:
                job_model = create_job_model_for_new_submission(
                    run_model=run_model,
                    job=new_job,
                    status=JobStatus.SUBMITTED,
                )
                new_job_models.append(job_model)

    return new_job_models


async def delete_superseded_no_capacity_job_submissions(
    session: AsyncSession,
    run_id: uuid.UUID,
    new_job_models: list[JobModel],
) -> None:
    """
    Delete previous job submissions that failed to start due to no capacity without
    ever provisioning. Such submissions are created each time a run is retrying
    on no capacity and carry no information beyond the events.
    The direct predecessor of each new submission is kept so that the run's
    `status_message` can still show `retrying` while the new submission is in flight.
    """
    for job_model in new_job_models:
        if job_model.submission_num < 2:
            continue
        await session.execute(
            delete(JobModel).where(
                JobModel.run_id == run_id,
                JobModel.replica_num == job_model.replica_num,
                JobModel.job_num == job_model.job_num,
                JobModel.submission_num < job_model.submission_num - 1,
                JobModel.status.in_(JobStatus.finished_statuses()),
                JobModel.termination_reason
                == JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
                JobModel.job_provisioning_data.is_(None),
            )
        )


# We use exponentially increasing retry delays for runs stuck in pending and for runs that fail
# to create new job submissions. This prevents creation of too many job submissions and requests
# to external services, e.g. when users set retry for a long period without capacity.
_RETRY_DELAYS = [
    timedelta(minutes=1),
    timedelta(minutes=2),
    timedelta(minutes=5),
    timedelta(minutes=10),
]


def get_retry_delay(attempt: int) -> timedelta:
    if attempt - 1 < len(_RETRY_DELAYS):
        return _RETRY_DELAYS[attempt - 1]
    return _RETRY_DELAYS[-1]


def can_create_job_submissions(run_model: RunModel) -> bool:
    """Returns False until the retry delay after the last failure to create job submissions."""
    if run_model.job_submission_failures == 0 or run_model.job_submission_failed_at is None:
        return True
    duration_since_failure = get_current_datetime() - run_model.job_submission_failed_at
    return duration_since_failure >= get_retry_delay(run_model.job_submission_failures)


def get_job_submission_failure_event_message(
    job_submission_failures: int, error: JobConfigurationError
) -> str:
    retry_delay = format_pretty_duration(
        int(get_retry_delay(job_submission_failures).total_seconds())
    )
    return f"Failed to create job submissions, will retry in {retry_delay}: {error.msg}"
