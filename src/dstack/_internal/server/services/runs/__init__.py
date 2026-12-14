import itertools
import math
import uuid
from collections import defaultdict
from collections.abc import Iterable
from datetime import datetime, timezone
from typing import List, Optional

import pydantic
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, raiseload, selectinload

import dstack._internal.utils.common as common_utils
from dstack._internal.core.errors import (
    RepoDoesNotExistError,
    ResourceNotExistsError,
    ServerClientError,
)
from dstack._internal.core.models.common import ApplyAction, validate_json_extra_ignore
from dstack._internal.core.models.gateways import GatewayReplicaStatus
from dstack._internal.core.models.profiles import (
    RetryEvent,
)
from dstack._internal.core.models.runs import (
    ApplyRunPlanInput,
    Job,
    JobConnectionInfo,
    JobStatus,
    JobSubmission,
    JobTerminationReason,
    ProbeSpec,
    Run,
    RunFleet,
    RunPlan,
    RunSpec,
    RunStatus,
    RunTerminationReason,
    ServiceSpec,
)
from dstack._internal.core.models.users import GlobalRole
from dstack._internal.core.services.diff import format_diff_fields_for_event
from dstack._internal.server import settings as server_settings
from dstack._internal.server.db import get_db, is_db_postgres, is_db_sqlite
from dstack._internal.server.models import (
    FleetModel,
    GatewayReplicaModel,
    JobModel,
    MemberModel,
    ProbeModel,
    ProjectModel,
    RepoModel,
    RunModel,
    UserModel,
)
from dstack._internal.server.schemas.jobs import GetJobResponse
from dstack._internal.server.services import events, services
from dstack._internal.server.services import projects as projects_services
from dstack._internal.server.services import repos as repos_services
from dstack._internal.server.services.exported_models import check_can_update_service
from dstack._internal.server.services.gateways import get_gateway_replica_models
from dstack._internal.server.services.jobs import (
    check_can_attach_job_volumes,
    get_job_configured_volumes,
    get_job_connection_info,
    get_job_spec,
    get_jobs_from_run_spec,
    job_model_to_job_submission,
    remove_job_spec_sensitive_info,
)
from dstack._internal.server.services.locking import get_locker, string_to_lock_id
from dstack._internal.server.services.pipelines import PipelineHinterProtocol
from dstack._internal.server.services.plugins import apply_plugin_policies
from dstack._internal.server.services.probes import is_probe_ready
from dstack._internal.server.services.runs.plan import get_job_plans
from dstack._internal.server.services.runs.service_router_worker_sync import (
    ensure_service_router_worker_sync_row,
)
from dstack._internal.server.services.runs.spec import (
    can_update_run_spec,
    check_can_update_run_spec,
    set_run_spec_resources_defaults,
    validate_run_spec_and_set_defaults,
)
from dstack._internal.server.services.secrets import get_project_secrets_mapping
from dstack._internal.server.services.users import get_user_model_by_name
from dstack._internal.utils.logging import get_logger
from dstack._internal.utils.random_names import generate_name

logger = get_logger(__name__)


JOB_TERMINATION_REASONS_TO_RETRY = {
    JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY,
    JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
}


def switch_run_status(
    session: AsyncSession,
    run_model: RunModel,
    new_status: RunStatus,
    actor: events.AnyActor = events.SystemActor(),
):
    """
    Switch run status.
    """
    old_status = run_model.status
    if old_status == new_status:
        return

    run_model.status = new_status
    emit_run_status_change_event(
        session=session,
        run_model=run_model,
        old_status=old_status,
        new_status=new_status,
        actor=actor,
    )


def emit_run_status_change_event(
    session: AsyncSession,
    run_model: RunModel,
    old_status: RunStatus,
    new_status: RunStatus,
    actor: events.AnyActor = events.SystemActor(),
) -> None:
    if old_status == new_status:
        return
    events.emit(
        session,
        get_run_status_change_message(
            old_status=old_status,
            new_status=new_status,
            termination_reason=run_model.termination_reason,
            termination_reason_message=run_model.termination_reason_message,
        ),
        actor=actor,
        targets=[events.Target.from_model(run_model)],
    )


def get_run_status_change_message(
    old_status: RunStatus,
    new_status: RunStatus,
    termination_reason: Optional[RunTerminationReason],
    termination_reason_message: Optional[str],
) -> str:
    msg = f"Run status changed {old_status.upper()} -> {new_status.upper()}"
    if new_status == RunStatus.TERMINATING:
        if termination_reason is None:
            raise ValueError("termination_reason must be set when switching to TERMINATING status")
        msg += f". Termination reason: {termination_reason.upper()}"
        if termination_reason_message:
            msg += f" ({termination_reason_message})"
    return msg


def get_run_spec(run_model: RunModel) -> RunSpec:
    return validate_json_extra_ignore(RunSpec, run_model.run_spec)


def gateway_registration_failed(run_model: RunModel) -> bool:
    if run_model.gateway is None:
        return False
    running_gateway_replica_ids = {
        replica.id
        for replica in get_gateway_replica_models(run_model.gateway)
        if replica.status == GatewayReplicaStatus.RUNNING
    }
    if not running_gateway_replica_ids:
        return False
    registration_by_replica_id = {r.gateway_replica_id: r for r in run_model.service_registrations}
    for replica_id in running_gateway_replica_ids:
        registration = registration_by_replica_id.get(replica_id)
        if (
            registration is None
            or registration.is_registered
            or registration.register_attempt == 0
        ):
            return False
    return True


async def list_user_runs(
    session: AsyncSession,
    user: UserModel,
    project_name: Optional[str],
    repo_id: Optional[str],
    username: Optional[str],
    only_active: bool,
    include_jobs: bool,
    job_submissions_limit: int,
    prev_submitted_at: Optional[datetime],
    prev_run_id: Optional[uuid.UUID],
    limit: int,
    ascending: bool,
) -> List[Run]:
    if project_name is None and repo_id is not None:
        return []
    runs_user = None
    if username is not None:
        runs_user = await get_user_model_by_name(session=session, username=username)
        if runs_user is None:
            raise ResourceNotExistsError("User not found")
    repo = None
    project = None
    if project_name is not None:
        projects = await projects_services.list_user_project_models(
            session=session,
            user=user,
            only_names=True,
            project_names=[project_name],
        )
        project = next(iter(projects), None)
        if project is None:
            return []
        if repo_id is not None:
            repo = await repos_services.get_repo_model(
                session=session,
                project=project,
                repo_id=repo_id,
            )
            if repo is None:
                raise RepoDoesNotExistError.with_id(repo_id)
    run_models = await list_projects_run_models(
        session=session,
        user=user,
        project=project,
        repo=repo,
        runs_user=runs_user,
        only_active=only_active,
        prev_submitted_at=prev_submitted_at,
        prev_run_id=prev_run_id,
        limit=limit,
        ascending=ascending,
    )
    jobs_by_run = await _list_job_models_by_run_id(
        session=session,
        run_models=run_models,
        include_jobs=include_jobs,
        job_submissions_limit=job_submissions_limit,
        return_in_api=True,
    )
    runs = []
    for r in run_models:
        try:
            runs.append(
                run_model_to_run(
                    r,
                    return_in_api=True,
                    include_jobs=include_jobs,
                    job_submissions_limit=job_submissions_limit,
                    loaded_jobs=jobs_by_run.get(r.id, []),
                )
            )
        except pydantic.ValidationError:
            pass
    if len(run_models) > len(runs):
        logger.debug("Can't load %s runs", len(run_models) - len(runs))
    return runs


async def list_projects_run_models(
    session: AsyncSession,
    user: UserModel,
    project: Optional[ProjectModel],
    repo: Optional[RepoModel],
    runs_user: Optional[UserModel],
    only_active: bool,
    prev_submitted_at: Optional[datetime],
    prev_run_id: Optional[uuid.UUID],
    limit: int,
    ascending: bool,
) -> List[RunModel]:
    filters = []
    if project is not None:
        # Project-scoped list.
        filters.append(RunModel.project_id == project.id)
    elif user.global_role == GlobalRole.ADMIN:
        # Global admins can list runs from all non-deleted projects.
        filters.append(
            RunModel.project_id.in_(select(ProjectModel.id).where(ProjectModel.deleted == False))
        )
    else:
        # Regular users can list runs only from projects they belong to.
        filters.append(
            RunModel.project_id.in_(
                select(MemberModel.project_id)
                .where(MemberModel.user_id == user.id)
                .where(
                    MemberModel.project_id.in_(
                        select(ProjectModel.id).where(ProjectModel.deleted == False)
                    )
                )
            )
        )
    if repo is not None:
        filters.append(RunModel.repo_id == repo.id)
    if runs_user is not None:
        filters.append(RunModel.user_id == runs_user.id)
    if only_active:
        filters.append(RunModel.status.not_in(RunStatus.finished_statuses()))
    if prev_submitted_at is not None:
        if ascending:
            if prev_run_id is None:
                filters.append(RunModel.submitted_at > prev_submitted_at)
            else:
                # Redundant with the OR below, but unlike the OR it lets the database
                # start the index scan at the cursor instead of scanning from the start.
                filters.append(RunModel.submitted_at >= prev_submitted_at)
                filters.append(
                    or_(
                        RunModel.submitted_at > prev_submitted_at,
                        and_(
                            RunModel.submitted_at == prev_submitted_at, RunModel.id < prev_run_id
                        ),
                    )
                )
        else:
            if prev_run_id is None:
                filters.append(RunModel.submitted_at < prev_submitted_at)
            else:
                filters.append(RunModel.submitted_at <= prev_submitted_at)
                filters.append(
                    or_(
                        RunModel.submitted_at < prev_submitted_at,
                        and_(
                            RunModel.submitted_at == prev_submitted_at, RunModel.id > prev_run_id
                        ),
                    )
                )
    order_by = (RunModel.submitted_at.desc(), RunModel.id)
    if ascending:
        order_by = (RunModel.submitted_at.asc(), RunModel.id.desc())

    res = await session.execute(
        select(RunModel)
        .where(*filters)
        .options(joinedload(RunModel.project).load_only(ProjectModel.id, ProjectModel.name))
        .options(joinedload(RunModel.user).load_only(UserModel.name))
        .options(joinedload(RunModel.fleet).load_only(FleetModel.id, FleetModel.name))
        .options(raiseload(RunModel.jobs))
        .order_by(*order_by)
        .limit(limit)
    )
    run_models = list(res.scalars().all())
    return run_models


async def _list_job_models_by_run_id(
    session: AsyncSession,
    run_models: List[RunModel],
    include_jobs: bool,
    job_submissions_limit: int,
    return_in_api: bool,
) -> dict[uuid.UUID, List[JobModel]]:
    """
    List only the job rows needed for runs list responses, grouped by run ID.

    This avoids loading every historical submission through RunModel.jobs.
    """
    if len(run_models) == 0:
        return {}

    effective_job_submissions_limit = job_submissions_limit if include_jobs else 0
    jobs = await _list_job_models(
        session=session,
        run_ids=[r.id for r in run_models],
        job_submissions_limit=effective_job_submissions_limit,
        include_probes=include_jobs and return_in_api,
    )
    jobs_by_run: defaultdict[uuid.UUID, List[JobModel]] = defaultdict(list)
    for job in jobs:
        jobs_by_run[job.run_id].append(job)
    return dict(jobs_by_run)


async def _list_job_models(
    session: AsyncSession,
    run_ids: List[uuid.UUID],
    job_submissions_limit: int,
    include_probes: bool,
) -> List[JobModel]:
    """
    List job models for runs list responses.

    Return at most job_submissions_limit latest submissions of each job: those whose
    submission_num is within job_submissions_limit of the job's latest submission_num.
    A job gets fewer if its submission numbers have gaps, which happens when submissions
    are deleted. Also return the latest submission with a termination reason, which
    run_model_to_run needs for status messages such as `retrying`.
    """
    options = []
    if include_probes:
        options.append(joinedload(JobModel.probes))
    limit = max(job_submissions_limit, 1)
    latest = (
        select(
            JobModel.run_id,
            JobModel.replica_num,
            JobModel.job_num,
            func.max(JobModel.submission_num).label("submission_num"),
            func.max(
                case((JobModel.termination_reason.isnot(None), JobModel.submission_num))
            ).label("terminated_submission_num"),
        )
        .where(JobModel.run_id.in_(run_ids))
        .group_by(JobModel.run_id, JobModel.replica_num, JobModel.job_num)
        .subquery()
    )
    res = await session.execute(
        select(JobModel)
        .join(
            latest,
            and_(
                JobModel.run_id == latest.c.run_id,
                JobModel.replica_num == latest.c.replica_num,
                JobModel.job_num == latest.c.job_num,
            ),
        )
        .where(
            # Redundant with the join, but lets Postgres hash-join the jobs with `latest`
            # instead of looking up each job's run separately.
            JobModel.run_id.in_(run_ids),
            or_(
                JobModel.submission_num > latest.c.submission_num - limit,
                JobModel.submission_num == latest.c.terminated_submission_num,
            ),
        )
        .options(*options)
        .order_by(
            JobModel.run_id,
            JobModel.replica_num,
            JobModel.job_num,
            JobModel.submission_num,
        )
    )
    return list(res.unique().scalars().all())


async def get_run(
    session: AsyncSession,
    project: ProjectModel,
    run_name: Optional[str] = None,
    run_id: Optional[uuid.UUID] = None,
) -> Optional[Run]:
    if run_id is not None:
        return await get_run_by_id(
            session=session,
            project=project,
            run_id=run_id,
        )
    elif run_name is not None:
        return await get_run_by_name(
            session=session,
            project=project,
            run_name=run_name,
        )
    raise ServerClientError("run_name or id must be specified")


async def get_run_model_by_name(
    session: AsyncSession,
    project: ProjectModel,
    run_name: str,
) -> Optional[RunModel]:
    res = await session.execute(
        select(RunModel)
        .where(
            RunModel.project_id == project.id,
            RunModel.run_name == run_name,
            RunModel.deleted == False,
        )
        .options(joinedload(RunModel.user))
        .options(joinedload(RunModel.fleet).load_only(FleetModel.id, FleetModel.name))
        .options(selectinload(RunModel.jobs).joinedload(JobModel.probes))
    )
    return res.scalar()


async def get_run_by_name(
    session: AsyncSession,
    project: ProjectModel,
    run_name: str,
) -> Optional[Run]:
    run_model = await get_run_model_by_name(session=session, project=project, run_name=run_name)
    if run_model is None:
        return None
    return run_model_to_run(run_model, return_in_api=True, include_job_connection_info=True)


async def get_run_by_id(
    session: AsyncSession,
    project: ProjectModel,
    run_id: uuid.UUID,
) -> Optional[Run]:
    res = await session.execute(
        select(RunModel)
        .where(
            RunModel.project_id == project.id,
            RunModel.id == run_id,
        )
        .options(joinedload(RunModel.user))
        .options(joinedload(RunModel.fleet).load_only(FleetModel.id, FleetModel.name))
        .options(selectinload(RunModel.jobs).joinedload(JobModel.probes))
    )
    run_model = res.scalar()
    if run_model is None:
        return None
    return run_model_to_run(run_model, return_in_api=True, include_job_connection_info=True)


async def get_job_by_submission_id(
    session: AsyncSession,
    project: ProjectModel,
    job_submission_id: uuid.UUID,
) -> Optional[GetJobResponse]:
    """
    Returns the job with only the given submission. Includes jobs of deleted runs.
    """
    res = await session.execute(
        select(JobModel)
        .where(
            JobModel.project_id == project.id,
            JobModel.id == job_submission_id,
        )
        .options(joinedload(JobModel.run).load_only(RunModel.id, RunModel.run_spec))
        .options(joinedload(JobModel.probes))
    )
    job_model = res.unique().scalar_one_or_none()
    if job_model is None:
        return None
    job = _job_models_to_job(
        run_spec=get_run_spec(job_model.run),
        job_models=[job_model],
        return_in_api=True,
        include_job_connection_info=True,
    )
    return GetJobResponse(run_id=job_model.run_id, run_name=job_model.run_name, job=job)


async def get_plan(
    session: AsyncSession,
    project: ProjectModel,
    user: UserModel,
    run_spec: RunSpec,
    max_offers: Optional[int],
    full_offers: bool,
    unallocated_resources: bool,
    for_offers_only: bool,
    legacy_repo_dir: bool = False,
    reverse_offers: bool = False,
) -> RunPlan:
    effective_run_spec = RunSpec.model_validate(run_spec.model_dump())
    effective_run_spec = await apply_plugin_policies(
        user=user.name,
        project=project.name,
        spec=effective_run_spec,
    )
    # Spec must be copied by parsing to calculate merged_profile
    effective_run_spec = RunSpec.model_validate(effective_run_spec.model_dump())
    validate_run_spec_and_set_defaults(
        user=user,
        run_spec=effective_run_spec,
        legacy_repo_dir=legacy_repo_dir,
        # Offers without fleets are fetched once from project backends regardless of fleets.
        require_fleets=not for_offers_only,
    )

    current_resource = None
    action = ApplyAction.CREATE
    if effective_run_spec.run_name is not None:
        current_resource = await get_run_by_name(
            session=session,
            project=project,
            run_name=effective_run_spec.run_name,
        )
        if current_resource is not None:
            # For backward compatibility (current_resource may has been submitted before
            # some fields, e.g., CPUSpec.arch, gpu.vendor were added)
            set_run_spec_resources_defaults(current_resource.run_spec)
            if not current_resource.status.is_finished() and can_update_run_spec(
                current_resource.run_spec, effective_run_spec
            ):
                action = ApplyAction.UPDATE

    job_plans = await get_job_plans(
        session=session,
        project=project,
        run_spec=effective_run_spec,
        max_offers=max_offers,
        full_offers=full_offers,
        unallocated_resources=unallocated_resources,
        for_offers_only=for_offers_only,
        reverse_offers=reverse_offers,
    )
    run_plan = RunPlan(
        project_name=project.name,
        user=user.name,
        run_spec=run_spec,
        effective_run_spec=effective_run_spec,
        job_plans=job_plans,
        current_resource=current_resource,
        action=action,
    )
    return run_plan


async def apply_plan(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    plan: ApplyRunPlanInput,
    force: bool,
    pipeline_hinter: Optional[PipelineHinterProtocol] = None,
    legacy_repo_dir: bool = False,
) -> Run:
    run_spec = plan.run_spec
    run_spec = await apply_plugin_policies(
        user=user.name,
        project=project.name,
        spec=run_spec,
    )
    # Spec must be copied by parsing to calculate merged_profile
    run_spec = RunSpec.model_validate(run_spec.model_dump())
    validate_run_spec_and_set_defaults(
        user=user, run_spec=run_spec, legacy_repo_dir=legacy_repo_dir
    )
    if run_spec.run_name is None:
        return await submit_run(
            session=session,
            user=user,
            project=project,
            run_spec=run_spec,
            pipeline_hinter=pipeline_hinter,
        )
    current_resource_model = await get_run_model_by_name(
        session=session,
        project=project,
        run_name=run_spec.run_name,
    )
    if current_resource_model is None or current_resource_model.status.is_finished():
        return await submit_run(
            session=session,
            user=user,
            project=project,
            run_spec=run_spec,
            pipeline_hinter=pipeline_hinter,
        )
    current_resource = run_model_to_run(current_resource_model, return_in_api=True)

    # For backward compatibility (current_resource may has been submitted before
    # some fields, e.g., CPUSpec.arch, gpu.vendor were added)
    set_run_spec_resources_defaults(current_resource.run_spec)
    try:
        spec_diff = check_can_update_run_spec(current_resource.run_spec, run_spec)
    except ServerClientError:
        # The except is only needed to raise an appropriate error if run is active
        if not current_resource.status.is_finished():
            raise ServerClientError("Cannot override active run. Stop the run first.")
        raise
    if not force:
        if plan.current_resource is not None:
            set_run_spec_resources_defaults(plan.current_resource.run_spec)
        if (
            plan.current_resource is None
            or plan.current_resource.id != current_resource.id
            or plan.current_resource.run_spec != current_resource.run_spec
        ):
            raise ServerClientError(
                "Failed to apply plan. Resource has been changed. Try again or use force apply."
            )
    if (
        run_spec.configuration.type == "service"
        and current_resource.run_spec.configuration.type == "service"
        and run_spec.configuration.gateway != current_resource.run_spec.configuration.gateway
    ):
        # Load the gateway to compare where the service runs before and after the update
        await session.refresh(current_resource_model, attribute_names=["gateway"])
        previous_gateway = current_resource_model.gateway
        await services.assign_service(
            session=session,
            run_model=current_resource_model,
            run_spec=run_spec,
            is_new_service_submission=False,
        )
        await check_can_update_service(
            session=session,
            run_model=current_resource_model,
            previous_gateway=previous_gateway,
        )
    new_deployment_num = current_resource.deployment_num + 1
    # FIXME: potentially long write transaction
    # Avoid getting run_model after update
    await session.execute(
        update(RunModel)
        .where(RunModel.id == current_resource.id)
        .values(
            run_spec=run_spec.model_dump_json(),
            priority=run_spec.configuration.priority,
            deployment_num=new_deployment_num,
            # The new configuration may fix the failure, e.g. registry credentials.
            # A pipeline pass that loaded the run before this update may still count
            # a failure from the old spec and delay the next attempt. That is acceptable:
            # the pass after the delay uses the new spec.
            job_submission_failures=0,
            job_submission_failed_at=None,
        )
    )
    await ensure_service_router_worker_sync_row(session, current_resource_model, run_spec)
    events.emit(
        session,
        (
            f"Run updated. Deployment: {new_deployment_num}."
            f" Changed fields: {format_diff_fields_for_event(spec_diff)}"
        ),
        actor=events.UserActor.from_user(user),
        targets=[events.Target.from_model(current_resource_model)],
    )
    run = await get_run_by_name(
        session=session,
        project=project,
        run_name=run_spec.run_name,
    )
    return common_utils.get_or_error(run)


async def submit_run(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    run_spec: RunSpec,
    pipeline_hinter: Optional[PipelineHinterProtocol] = None,
) -> Run:
    validate_run_spec_and_set_defaults(user, run_spec)
    repo = await _get_run_repo_or_error(
        session=session,
        project=project,
        run_spec=run_spec,
    )
    secrets = await get_project_secrets_mapping(
        session=session,
        project=project,
    )

    lock_namespace = f"run_names_{project.name}"
    if is_db_sqlite():
        # Start new transaction to see committed changes after lock
        await session.commit()
    elif is_db_postgres():
        await session.execute(
            select(func.pg_advisory_xact_lock(string_to_lock_id(lock_namespace)))
        )
    lock, _ = get_locker(get_db().dialect_name).get_lockset(lock_namespace)
    async with lock:
        # FIXME: delete_runs commits, so Postgres lock is released too early.
        if run_spec.run_name is None:
            run_spec.run_name = await _generate_run_name(
                session=session,
                project=project,
            )
        else:
            await delete_runs(
                session=session, user=user, project=project, runs_names=[run_spec.run_name]
            )

        await _validate_run(
            session=session,
            user=user,
            project=project,
            run_spec=run_spec,
        )

        submitted_at = common_utils.get_current_datetime()
        initial_status = RunStatus.SUBMITTED
        initial_replicas = 1
        if run_spec.merged_profile.schedule is not None:
            initial_status = RunStatus.PENDING
            initial_replicas = 0

        run_model = RunModel(
            id=uuid.uuid4(),
            project_id=project.id,
            project=project,
            repo_id=repo.id,
            user_id=user.id,
            run_name=run_spec.run_name,
            submitted_at=submitted_at,
            status=initial_status,
            run_spec=run_spec.model_dump_json(),
            last_processed_at=submitted_at,
            priority=run_spec.configuration.priority,
            deployment_num=0,
            desired_replica_count=1,  # a relevant value will be set in RunPipeline
            next_triggered_at=_get_next_triggered_at(run_spec),
        )
        session.add(run_model)
        events.emit(
            session,
            f"Run submitted. Status: {run_model.status.upper()}",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(run_model)],
        )

        if run_spec.configuration.type == "service":
            await services.assign_service(
                session, run_model, run_spec, is_new_service_submission=True
            )
            service_config = run_spec.configuration

            global_replica_num = 0  # Global counter across all groups for unique replica_num

            for replica_group in service_config.replica_groups:
                if run_spec.merged_profile.schedule is not None:
                    group_initial_replicas = 0
                else:
                    group_initial_replicas = replica_group.replicas.min or 0

                # Each replica in this group gets the same group-specific configuration
                for group_replica_num in range(group_initial_replicas):
                    jobs = await get_jobs_from_run_spec(
                        run_spec=run_spec,
                        secrets=secrets,
                        replica_num=global_replica_num,
                        replica_group_name=replica_group.name,
                    )

                    for job in jobs:
                        job_model = create_job_model_for_new_submission(
                            run_model=run_model,
                            job=job,
                            status=JobStatus.SUBMITTED,
                        )
                        session.add(job_model)
                        events.emit(
                            session,
                            f"Job created on run submission. Status: {job_model.status.upper()}",
                            actor=events.SystemActor(),
                            targets=[
                                events.Target.from_model(job_model),
                            ],
                        )
                    global_replica_num += 1
            await ensure_service_router_worker_sync_row(session, run_model, run_spec)
        else:
            for replica_num in range(initial_replicas):
                jobs = await get_jobs_from_run_spec(
                    run_spec=run_spec,
                    secrets=secrets,
                    replica_num=replica_num,
                )
                for job in jobs:
                    job_model = create_job_model_for_new_submission(
                        run_model=run_model,
                        job=job,
                        status=JobStatus.SUBMITTED,
                    )
                    session.add(job_model)
                    events.emit(
                        session,
                        f"Job created on run submission. Status: {job_model.status.upper()}",
                        # Set `SystemActor` for consistency with all other places where jobs can be
                        # created (retry, scaling, rolling deployments, etc). Think of the run as being
                        # created by the user, while the job is created by the system to satisfy the
                        # run spec.
                        actor=events.SystemActor(),
                        targets=[
                            events.Target.from_model(job_model),
                        ],
                    )
        await session.commit()
        if pipeline_hinter is not None:
            pipeline_hinter.hint_fetch(JobModel.__name__)
            pipeline_hinter.hint_fetch(RunModel.__name__)
            if run_model.gateway is not None or run_model.gateway_id is not None:
                pipeline_hinter.hint_fetch(GatewayReplicaModel.__name__)
        await session.refresh(run_model)

        run = await get_run_by_id(session, project, run_model.id)
        return common_utils.get_or_error(run)


def create_job_model_for_new_submission(
    run_model: RunModel,
    job: Job,
    status: JobStatus,
    submission_num: int = 0,
) -> JobModel:
    """
    Create a new job.

    **NOTE**: don't forget to emit an event when writing the new job to the database.
    """
    now = common_utils.get_current_datetime()
    return JobModel(
        id=uuid.uuid4(),
        project_id=run_model.project_id,
        run_id=run_model.id,
        run_name=run_model.run_name,
        job_num=job.job_spec.job_num,
        job_name=f"{job.job_spec.job_name}",
        replica_num=job.job_spec.replica_num,
        deployment_num=run_model.deployment_num,
        submission_num=submission_num,
        submitted_at=now,
        last_processed_at=now,
        status=status,
        termination_reason=None,
        job_spec_data=job.job_spec.model_dump_json(),
        job_provisioning_data=None,
        probes=[],
        waiting_master_job=job.job_spec.job_num != 0,
    )


async def stop_runs(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    runs_names: List[str],
    abort: bool,
    pipeline_hinter: Optional[PipelineHinterProtocol] = None,
):
    res = await session.execute(
        select(RunModel).where(
            RunModel.project_id == project.id,
            RunModel.run_name.in_(runs_names),
            RunModel.status.not_in(RunStatus.finished_statuses()),
        )
    )
    run_models = res.scalars().all()
    run_ids = sorted([r.id for r in run_models])
    await session.commit()
    async with get_locker(get_db().dialect_name).lock_ctx(RunModel.__tablename__, run_ids):
        res = await session.execute(
            select(RunModel)
            .where(RunModel.id.in_(run_ids))
            .order_by(RunModel.id)  # take locks in order
            .with_for_update(key_share=True)
            .execution_options(populate_existing=True)
        )
        run_models = res.scalars().all()
        for run_model in run_models:
            if run_model.status.is_finished():
                continue
            if abort:
                run_model.termination_reason = RunTerminationReason.ABORTED_BY_USER
            else:
                run_model.termination_reason = RunTerminationReason.STOPPED_BY_USER
            run_model.termination_reason_message = None
            switch_run_status(
                session, run_model, RunStatus.TERMINATING, actor=events.UserActor.from_user(user)
            )
            run_model.skip_min_processing_interval = True
            # The run will be terminated by RunPipeline.
        await session.commit()
    if pipeline_hinter is not None:
        pipeline_hinter.hint_fetch(RunModel.__name__)


async def delete_runs(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    runs_names: List[str],
):
    res = await session.execute(
        select(RunModel).where(
            RunModel.project_id == project.id,
            RunModel.run_name.in_(runs_names),
        )
    )
    run_models = res.scalars().all()
    run_ids = sorted([r.id for r in run_models])
    await session.commit()
    async with get_locker(get_db().dialect_name).lock_ctx(RunModel.__tablename__, run_ids):
        res = await session.execute(
            select(RunModel)
            .where(RunModel.id.in_(run_ids))
            .order_by(RunModel.id)  # take locks in order
            .with_for_update(key_share=True)
        )
        run_models = res.scalars().all()
        active_runs = [r for r in run_models if not r.status.is_finished()]
        if len(active_runs) > 0:
            raise ServerClientError(
                msg=f"Cannot delete active runs: {[r.run_name for r in active_runs]}"
            )
        for run_model in run_models:
            if not run_model.deleted:
                run_model.deleted = True
                events.emit(
                    session,
                    "Run deleted",
                    actor=events.UserActor.from_user(user),
                    targets=[events.Target.from_model(run_model)],
                )
        await session.commit()


def run_model_to_run(
    run_model: RunModel,
    include_jobs: bool = True,
    job_submissions_limit: Optional[int] = None,
    return_in_api: bool = False,
    include_sensitive: bool = False,
    include_job_connection_info: bool = False,
    loaded_jobs: Optional[List[JobModel]] = None,
) -> Run:
    run_spec = get_run_spec(run_model)
    # Runs-list passes an explicitly bounded job set. Detail/update paths use
    # the ORM relationship loaded by their queries.
    job_models = loaded_jobs if loaded_jobs is not None else run_model.jobs

    jobs: List[Job] = []
    if include_jobs:
        jobs = _get_run_jobs_with_submissions(
            run_spec=run_spec,
            job_models=job_models,
            job_submissions_limit=job_submissions_limit,
            return_in_api=return_in_api,
            include_sensitive=include_sensitive,
            include_job_connection_info=include_job_connection_info,
        )

    latest_job_submission = None
    if len(jobs) > 0 and len(jobs[0].job_submissions) > 0:
        # TODO(egor-s): does it make sense with replicas and multi-node?
        latest_job_submission = jobs[0].job_submissions[-1]

    service_spec = None
    if run_model.service_spec is not None:
        service_spec = validate_json_extra_ignore(ServiceSpec, run_model.service_spec)

    status_message = _get_run_status_message(run_model, job_models=job_models)
    error = _get_run_error(run_model)
    fleet = _get_run_fleet(run_model)
    next_triggered_at = None
    if not run_model.status.is_finished():
        next_triggered_at = _get_next_triggered_at(run_spec)
    run = Run(
        id=run_model.id,
        project_name=run_model.project.name,
        user=run_model.user.name,
        fleet=fleet,
        submitted_at=run_model.submitted_at,
        last_processed_at=run_model.last_processed_at,
        status=run_model.status,
        status_message=status_message,
        termination_reason=run_model.termination_reason.value
        if run_model.termination_reason
        else None,
        termination_reason_message=run_model.termination_reason_message,
        run_spec=run_spec,
        jobs=jobs,
        latest_job_submission=latest_job_submission,
        service=service_spec,
        deployment_num=run_model.deployment_num,
        error=error,
        deleted=run_model.deleted,
        next_triggered_at=next_triggered_at,
    )
    run.cost = _get_run_cost(run)
    return run


def _get_run_jobs_with_submissions(
    run_spec: RunSpec,
    job_models: List[JobModel],
    job_submissions_limit: Optional[int],
    return_in_api: bool = False,
    include_sensitive: bool = False,
    include_job_connection_info: bool = False,
) -> List[Job]:
    jobs: List[Job] = []
    run_jobs = sorted(job_models, key=lambda j: (j.replica_num, j.job_num, j.submission_num))
    for replica_num, replica_submissions in itertools.groupby(
        run_jobs, key=lambda j: j.replica_num
    ):
        for job_num, job_group in itertools.groupby(replica_submissions, key=lambda j: j.job_num):
            job_submissions = list(job_group)
            include_submissions = True
            if job_submissions_limit is not None:
                if job_submissions_limit == 0:
                    # Take latest job submission to return its job_spec
                    job_submissions = job_submissions[-1:]
                    include_submissions = False
                else:
                    job_submissions = job_submissions[-job_submissions_limit:]
            jobs.append(
                _job_models_to_job(
                    run_spec=run_spec,
                    job_models=job_submissions,
                    include_submissions=include_submissions,
                    return_in_api=return_in_api,
                    include_sensitive=include_sensitive,
                    include_job_connection_info=include_job_connection_info,
                )
            )
    return jobs


def _job_models_to_job(
    run_spec: RunSpec,
    job_models: List[JobModel],
    include_submissions: bool = True,
    return_in_api: bool = False,
    include_sensitive: bool = False,
    include_job_connection_info: bool = False,
) -> Job:
    """
    Builds a `Job` from submissions of the same job ordered by `submission_num`.
    """
    submissions = []
    if include_submissions:
        for job_model in job_models:
            job_submission = job_model_to_job_submission(job_model, include_probes=return_in_api)
            if return_in_api:
                # Set default non-None values for 0.18 backward-compatibility
                # Remove in 0.19
                if job_submission.job_provisioning_data is not None:
                    if job_submission.job_provisioning_data.hostname is None:
                        job_submission.job_provisioning_data.hostname = ""
                    if job_submission.job_provisioning_data.ssh_port is None:
                        job_submission.job_provisioning_data.ssh_port = 22
            submissions.append(job_submission)
    # Use the spec from the latest submission. Submissions can have different specs
    job_model = job_models[-1]
    job_spec = get_job_spec(job_model)
    if not include_sensitive:
        remove_job_spec_sensitive_info(job_spec)
    job_connection_info: Optional[JobConnectionInfo] = None
    if include_job_connection_info and job_model.status == JobStatus.RUNNING:
        job_connection_info = get_job_connection_info(job_model, run_spec)
    return Job(
        job_spec=job_spec,
        job_submissions=submissions,
        job_connection_info=job_connection_info,
    )


def _get_run_status_message(run_model: RunModel, job_models: List[JobModel]) -> str:
    if len(job_models) == 0:
        return run_model.status.value

    sorted_job_models = sorted(
        job_models, key=lambda j: (j.replica_num, j.job_num, j.submission_num)
    )
    job_models_grouped_by_job = list(
        list(jm)
        for _, jm in itertools.groupby(sorted_job_models, key=lambda j: (j.replica_num, j.job_num))
    )

    if all(job_models[-1].status == JobStatus.PULLING for job_models in job_models_grouped_by_job):
        # Show `pulling`` if last job submission of all jobs is pulling
        return "pulling"

    if run_model.status in [RunStatus.SUBMITTED, RunStatus.PENDING]:
        # Show `retrying` if any job caused the run to retry
        for job_models in job_models_grouped_by_job:
            last_job_spec = get_job_spec(job_models[-1])
            retry_on_events = last_job_spec.retry.on_events if last_job_spec.retry else []
            last_job_termination_reason = _get_last_job_termination_reason(job_models)
            if (
                last_job_termination_reason
                == JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY
                and RetryEvent.NO_CAPACITY in retry_on_events
            ):
                # TODO: Show `retrying` for other retry events
                return "retrying"

    return run_model.status.value


def _get_last_job_termination_reason(job_models: List[JobModel]) -> Optional[JobTerminationReason]:
    for job_model in reversed(job_models):
        if job_model.termination_reason is not None:
            return job_model.termination_reason
    return None


def _get_run_error(run_model: RunModel) -> Optional[str]:
    if run_model.termination_reason is None:
        return None
    return run_model.termination_reason.to_error()


def _get_run_fleet(run_model: RunModel) -> Optional[RunFleet]:
    if run_model.fleet is None:
        return None
    return RunFleet(
        id=run_model.fleet.id,
        name=run_model.fleet.name,
    )


async def _generate_run_name(
    session: AsyncSession,
    project: ProjectModel,
) -> str:
    run_name_base = generate_name()
    idx = 1
    while True:
        res = await session.execute(
            select(RunModel).where(
                RunModel.project_id == project.id,
                RunModel.run_name == f"{run_name_base}-{idx}",
                RunModel.deleted == False,
            )
        )
        run_model = res.scalar()
        if run_model is None:
            return f"{run_name_base}-{idx}"
        idx += 1


async def _validate_run(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    run_spec: RunSpec,
):
    if server_settings.FORBID_DSTACK_IN_RUNS and getattr(run_spec.configuration, "dstack", False):
        raise ServerClientError(
            "This dstack-server installation forbids `dstack: true` in run configurations."
        )
    await _validate_run_volumes(
        session=session,
        project=project,
        run_spec=run_spec,
    )


async def _validate_run_volumes(
    session: AsyncSession,
    project: ProjectModel,
    run_spec: RunSpec,
):
    # The volumes validation should be done here and not in job configurator
    # since potentially we may need to validate volumes for jobs/replicas
    # that won't be created immediately (e.g. range of replicas or nodes).
    nodes = 1
    if run_spec.configuration.type == "task":
        nodes = run_spec.configuration.nodes_num
    for job_num in range(nodes):
        volumes = await get_job_configured_volumes(
            session=session, project=project, run_spec=run_spec, job_num=job_num
        )
        check_can_attach_job_volumes(volumes=volumes)


async def _get_run_repo_or_error(
    session: AsyncSession,
    project: ProjectModel,
    run_spec: RunSpec,
) -> RepoModel:
    # Must be set by _validate_run_spec_and_set_defaults()
    repo_id = common_utils.get_or_error(run_spec.repo_id)
    repo_data = common_utils.get_or_error(run_spec.repo_data)
    if repo_data.repo_type == "virtual":
        repo = await repos_services.create_or_update_repo(
            session=session,
            project=project,
            repo_id=repo_id,
            repo_info=repo_data,
        )
    repo = await repos_services.get_repo_model(
        session=session,
        project=project,
        repo_id=repo_id,
    )
    if repo is None:
        raise RepoDoesNotExistError.with_id(repo_id)
    return repo


def _get_run_cost(run: Run) -> float:
    # FIXME: The cost is summed only over the loaded job submissions, so it is
    # underestimated when `job_submissions_limit` drops older submissions,
    # e.g. in the UI run list for runs with retries or redeployments.
    # Once metering tables are introduced, calculate run costs efficiently from them.
    run_cost = math.fsum(
        _get_job_submission_cost(submission)
        for job in run.jobs
        for submission in job.job_submissions
    )
    return round(run_cost, 4)


def _get_job_submission_cost(job_submission: JobSubmission) -> float:
    if job_submission.job_provisioning_data is None:
        return 0
    duration_hours = job_submission.duration.total_seconds() / 3600
    return job_submission.job_provisioning_data.price * duration_hours


def is_job_ready(probes: Iterable[ProbeModel], probe_specs: Iterable[ProbeSpec]) -> bool:
    return all(is_probe_ready(probe, probe_spec) for probe, probe_spec in zip(probes, probe_specs))


def _get_next_triggered_at(run_spec: RunSpec) -> Optional[datetime]:
    if run_spec.merged_profile.schedule is None:
        return None
    now = common_utils.get_current_datetime()
    fire_times = []
    for cron in run_spec.merged_profile.schedule.crons:
        cron_trigger = CronTrigger.from_crontab(cron, timezone=timezone.utc)
        fire_times.append(
            cron_trigger.get_next_fire_time(
                previous_fire_time=None,
                now=now,
            )
        )
    return min(fire_times)
