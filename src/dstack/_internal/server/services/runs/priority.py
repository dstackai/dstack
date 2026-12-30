"""
Keeps the idle capacity of fleets for runs with a higher priority.

A run waits for capacity when its latest job submissions have no instance because of capacity:
they are `SUBMITTED` and not assigned yet, or they failed to start due to no capacity and
the run retries them. Nothing is stored: the blocks kept for such runs are computed
from the runs' jobs and priorities each time.

On a fleet imported with a `spot` policy, the runs of the fleet's project go before
the runs of the project that imports it, regardless of their priorities.
"""

import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

from sqlalchemy import and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, joinedload, load_only, raiseload

from dstack._internal.core.errors import ServerClientError
from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.fleets import InstanceGroupPlacement
from dstack._internal.core.models.instances import InstanceOfferWithAvailability
from dstack._internal.core.models.runs import (
    Job,
    JobProvisioningData,
    JobStatus,
    JobTerminationReason,
    RunSpec,
    RunStatus,
)
from dstack._internal.core.models.volumes import Volume
from dstack._internal.server.models import (
    ExportedFleetModel,
    FleetModel,
    ImportModel,
    InstanceModel,
    JobModel,
    ProjectModel,
    RunModel,
)
from dstack._internal.server.services.fleets import get_fleet_spec
from dstack._internal.server.services.instances import (
    InstanceDataCache,
    get_projects_spot_fleet_ids,
    get_spot_fleet_ids,
    select_instances_by_selectors,
)
from dstack._internal.server.services.jobs import (
    get_job_configured_volumes,
    get_job_provisioning_data,
    get_job_spec,
    is_multinode_job,
)
from dstack._internal.server.services.runs import get_run_spec
from dstack._internal.server.services.runs.plan import (
    can_run_use_marketplace_fleets,
    get_instance_offers_from_instances,
    get_run_candidate_fleet_filters,
    get_run_candidate_fleet_models_filters,
    is_instance_offer_available,
    select_run_candidate_fleet_models_with_filters,
)
from dstack._internal.utils.common import batched, get_or_error


@dataclass
class KeptBlocks:
    """Idle blocks of fleet instances kept for the runs that go before a run."""

    blocks: dict[uuid.UUID, int]
    """Kept blocks by instance ID."""
    fleet_ids: set[uuid.UUID]
    """The fleets where blocks may have to be kept: those with instances that the runs
    that go before can use, idle or not, or all the fleets if no idle blocks were left
    before all these runs were looked at."""
    first_run_model: Optional[RunModel]
    """The first run that blocks are kept for."""


async def get_blocks_kept_for_runs_before(
    session: AsyncSession,
    fleet_models: list[FleetModel],
    run_model: RunModel,
    spot_fleet_ids: set[uuid.UUID],
    include_same_priority: bool = False,
) -> KeptBlocks:
    """
    Hands out the idle blocks of `fleet_models` to the runs that wait for capacity and go
    before `run_model`, see `_goes_before_in_fleet()`.
    In every fleet, each replica of such a run gets the blocks its jobs without an instance
    can use, if the fleet's instances can fit all these jobs.
    Only the instances loaded in `fleet_models` are counted.
    `spot_fleet_ids` are the fleets whose instances are spot for the project of `run_model`.
    """
    kept_blocks: dict[uuid.UUID, int] = defaultdict(int)
    fleet_ids: set[uuid.UUID] = set()
    first_run_model: Optional[RunModel] = None
    waiting_runs: list[_RunWaitingForCapacity] = []
    if _have_idle_blocks(fleet_models, kept_blocks):
        waiting_runs = await _load_runs_waiting_for_capacity(
            session=session,
            fleet_models=fleet_models,
            run_model=run_model,
            include_same_priority=include_same_priority,
            exporter_project_ids={f.project_id for f in fleet_models if f.id in spot_fleet_ids},
        )
    key_to_candidate_fleet_ids: dict[_CandidateFleetsKey, set[uuid.UUID]] = {}
    instance_data_cache = InstanceDataCache()
    for waiting_run in waiting_runs:
        if not _have_idle_blocks(fleet_models, kept_blocks):
            break
        fleet_id_to_instances = await _get_run_candidate_instances(
            session=session,
            waiting_run=waiting_run,
            fleet_models=fleet_models,
            key_to_candidate_fleet_ids=key_to_candidate_fleet_ids,
        )
        for fleet_model in fleet_models:
            if not _can_be_assigned_to_fleet(waiting_run, fleet_model):
                continue
            if not _goes_before_in_fleet(
                waiting_run=waiting_run,
                run_model=run_model,
                spot_fleet_ids=spot_fleet_ids,
                fleet_model=fleet_model,
                include_same_priority=include_same_priority,
            ):
                continue
            instances = fleet_id_to_instances.get(fleet_model.id, [])
            if fleet_model.id in fleet_ids and not _can_use_instances(
                waiting_run=waiting_run,
                instances=[i for i in instances if _has_non_busy_blocks(i)],
                instance_data_cache=instance_data_cache,
            ):
                # The fleet is already in `fleet_ids`, and the run can keep no blocks in it.
                continue
            replicas_jobs_offers = _get_replicas_jobs_offers(
                waiting_run=waiting_run,
                instances=instances,
                instance_data_cache=instance_data_cache,
            )
            if not replicas_jobs_offers:
                continue
            fleet_ids.add(fleet_model.id)
            kept_blocks_num = sum(kept_blocks.values())
            for jobs_offers in replicas_jobs_offers:
                if _jobs_can_fit_into_instances(jobs_offers):
                    _keep_blocks_for_jobs(kept_blocks, jobs_offers)
            if sum(kept_blocks.values()) > kept_blocks_num and first_run_model is None:
                first_run_model = waiting_run.run_model
    if not _have_idle_blocks(fleet_models, kept_blocks):
        fleet_ids = {fleet_model.id for fleet_model in fleet_models}
    return KeptBlocks(
        blocks=dict(kept_blocks),
        fleet_ids=fleet_ids,
        first_run_model=first_run_model,
    )


async def can_retrying_run_get_released_instances(
    session: AsyncSession,
    run_model: RunModel,
    released_after: datetime,
) -> bool:
    """
    Returns `True` if an instance of the run's candidate fleets was released after
    `released_after` and one of these fleets now has idle blocks for all the run's jobs
    that are not kept for the runs that go before it.
    An instance that has not run a job counts as released when it was created.
    `run_model` must have its project and latest job submissions loaded.
    Returns `False` if the run does not retry on no capacity.
    """
    spot_fleet_ids = await get_spot_fleet_ids(session, run_model.project_id)
    waiting_run = await _get_run_waiting_for_capacity(
        session=session,
        run_model=run_model,
        latest_job_models=run_model.jobs,
        spot_fleet_ids=spot_fleet_ids,
    )
    if waiting_run is None:
        return False
    fleet_filters, instance_filters = await get_run_candidate_fleet_models_filters(
        session=session,
        project=run_model.project,
        run_model=None,
        run_spec=waiting_run.run_spec,
        include_marketplace_fleets=can_run_use_marketplace_fleets(run_model, waiting_run.run_spec),
    )
    res = await session.execute(
        select(InstanceModel.id)
        .join(InstanceModel.fleet)
        .join(FleetModel.project)
        .where(
            *fleet_filters,
            InstanceModel.deleted == False,
            # The time an instance is idle since, as in `get_instance_idle_duration()`.
            func.coalesce(InstanceModel.last_job_processed_at, InstanceModel.created_at)
            > released_after,
        )
        .limit(1)
    )
    if res.scalar_one_or_none() is None:
        return False
    fleet_models, _ = await select_run_candidate_fleet_models_with_filters(
        session=session,
        fleet_filters=fleet_filters,
        instance_filters=instance_filters,
        lock_instances=False,
    )
    if not _have_idle_blocks(fleet_models, {}):
        return False
    fleet_id_to_instances = await _get_run_candidate_instances(
        session=session,
        waiting_run=waiting_run,
        fleet_models=fleet_models,
        key_to_candidate_fleet_ids={},
    )
    instance_data_cache = InstanceDataCache()
    fleets_replicas_jobs_offers = [
        _get_replicas_jobs_offers(
            waiting_run=waiting_run,
            instances=fleet_id_to_instances.get(fleet_model.id, []),
            instance_data_cache=instance_data_cache,
        )
        for fleet_model in fleet_models
        if _can_be_assigned_to_fleet(waiting_run, fleet_model)
    ]
    # The blocks kept for other runs matter only if the run can get idle blocks at all.
    if not _can_get_idle_blocks_in_fleet(fleets_replicas_jobs_offers, {}):
        return False
    kept_blocks = await get_blocks_kept_for_runs_before(
        session=session,
        fleet_models=fleet_models,
        run_model=run_model,
        spot_fleet_ids=spot_fleet_ids,
        include_same_priority=True,
    )
    return _can_get_idle_blocks_in_fleet(fleets_replicas_jobs_offers, kept_blocks.blocks)


async def get_instance_ids_for_job(
    session: AsyncSession,
    fleet_models: list[FleetModel],
    run_model: RunModel,
    job_model: JobModel,
    kept_blocks: dict[uuid.UUID, int],
    spot_fleet_ids: set[uuid.UUID],
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """
    Returns the instances that can be assigned to `job_model` so that the fleet still has idle
    blocks, not among `kept_blocks`, for all the jobs that need an instance together with it:
    the other jobs of its replica and, if the run is starting, of the minimum number of replicas.
    The instance IDs are returned by fleet ID, without the fleets that have no such instances.
    """
    run_id_to_job_models = await _load_latest_job_models(session=session, run_ids=[run_model.id])
    # `job_model` goes first. Its replica counts towards the minimum number first, then the
    # replicas that have instances.
    latest_job_models = sorted(
        run_id_to_job_models[run_model.id],
        key=lambda j: (
            j.id != job_model.id,
            j.replica_num != job_model.replica_num,
            not j.instance_assigned,
        ),
    )
    job_models = [j for j in latest_job_models if j.replica_num == job_model.replica_num]
    run_spec = get_run_spec(run_model)
    if (
        isinstance(run_spec.configuration, ServiceConfiguration)
        and run_model.status in _STARTING_RUN_STATUSES
    ):
        min_replicas_job_models = _get_min_replicas_job_models(
            run_spec.configuration, latest_job_models
        )
        job_models += [j for j in min_replicas_job_models if j not in job_models]
    waiting_run = await _get_run_waiting_for_capacity(
        session=session,
        run_model=run_model,
        latest_job_models=job_models,
        spot_fleet_ids=spot_fleet_ids,
    )
    if waiting_run is None:
        return {}
    fleet_id_to_instances = await _get_run_candidate_instances(
        session=session,
        waiting_run=waiting_run,
        fleet_models=fleet_models,
        key_to_candidate_fleet_ids={},
    )
    instance_data_cache = InstanceDataCache()
    fleet_id_to_instance_ids: dict[uuid.UUID, set[uuid.UUID]] = {}
    for fleet_model in fleet_models:
        if not _can_be_assigned_to_fleet(waiting_run, fleet_model):
            continue
        replicas_jobs_offers = _get_replicas_jobs_offers(
            waiting_run=waiting_run,
            # The order must not change between the jobs of a run.
            instances=sorted(
                fleet_id_to_instances.get(fleet_model.id, []), key=lambda i: i.instance_num
            ),
            instance_data_cache=instance_data_cache,
        )
        instance_ids = _get_instance_ids_for_first_job(
            [job_offers for jobs_offers in replicas_jobs_offers for job_offers in jobs_offers],
            kept_blocks,
        )
        if instance_ids:
            fleet_id_to_instance_ids[fleet_model.id] = instance_ids
    return fleet_id_to_instance_ids


def _get_instance_ids_for_first_job(
    jobs_offers: "_JobsOffers", kept_blocks: dict[uuid.UUID, int]
) -> set[uuid.UUID]:
    """
    Returns the instances that the first job can take so that all the other jobs still get
    idle blocks that are not among `kept_blocks`.
    """
    if not jobs_offers:
        return set()
    available_offers = [
        (i, o) for i, o in jobs_offers[0] if is_instance_offer_available(i, o, kept_blocks)
    ]
    # The jobs that fit into the fewest instances choose first, then those that need more blocks.
    # Busy instances count too, so that the order does not change between the jobs of a run.
    other_jobs_offers = sorted(
        jobs_offers[1:],
        key=lambda job_offers: (
            len(job_offers),
            -max((o.blocks for _, o in job_offers), default=0),
        ),
    )

    def _fits(instance: InstanceModel, offer: InstanceOfferWithAvailability) -> bool:
        taken_blocks = defaultdict(int, kept_blocks)
        taken_blocks[instance.id] += offer.blocks
        return _keep_blocks_for_jobs(taken_blocks, other_jobs_offers) == len(other_jobs_offers)

    if len({tuple((i.id, o.blocks) for i, o in job_offers) for job_offers in jobs_offers}) == 1:
        # All the jobs need the same, so it does not matter which instance the first one takes.
        if available_offers and _fits(*available_offers[0]):
            return {i.id for i, _ in available_offers}
        return set()
    return {i.id for i, o in available_offers if _fits(i, o)}


def _can_get_idle_blocks_in_fleet(
    fleets_replicas_jobs_offers: list[list["_JobsOffers"]],
    kept_blocks: dict[uuid.UUID, int],
) -> bool:
    """
    Returns `True` if one of the fleets has idle blocks for all the jobs
    that are not among `kept_blocks`.
    """
    for replicas_jobs_offers in fleets_replicas_jobs_offers:
        if not replicas_jobs_offers:
            continue
        fleet_kept_blocks = defaultdict(int, kept_blocks)
        if all(
            _keep_blocks_for_jobs(fleet_kept_blocks, jobs_offers) == len(jobs_offers)
            for jobs_offers in replicas_jobs_offers
        ):
            return True
    return False


_STARTING_RUN_STATUSES = [RunStatus.SUBMITTED, RunStatus.PROVISIONING]


@dataclass
class _RunWaitingForCapacity:
    run_model: RunModel
    run_spec: RunSpec
    jobs: list[Job]
    """The jobs that have no instance, ordered by replica."""
    jobs_volumes: list[list[list[Volume]]]
    """The volumes of each of `jobs`, grouped by mount points."""
    master_job_provisioning_data: Optional[JobProvisioningData]
    """Set if the master job has an instance and other jobs of the replica do not."""
    spot_fleet_ids: set[uuid.UUID]
    """The fleets whose instances are spot for the run's project."""
    starting_fleet_id: Optional[uuid.UUID] = None
    """The fleet exported with a `spot` policy where the run is starting: some of its jobs already
    have instances of this fleet. The run may have interrupted jobs of other projects to get them."""


_JobsOffers = list[list[tuple[InstanceModel, InstanceOfferWithAvailability]]]
"""For each job, the offers of the instances it can use, idle or not."""

_CandidateFleetsKey = tuple[uuid.UUID, Optional[uuid.UUID], Optional[tuple[str, ...]], bool]
"""
What the candidate fleets of a run depend on: its project, its fleet, its `fleets`,
and whether it can use fleets imported with a `marketplace` policy.
"""


def _have_idle_blocks(fleet_models: list[FleetModel], kept_blocks: dict[uuid.UUID, int]) -> bool:
    """
    Returns `True` if an instance has idle blocks that are not among `kept_blocks`.
    """
    for fleet_model in fleet_models:
        for instance in fleet_model.instances:
            if _get_idle_blocks(instance) > kept_blocks.get(instance.id, 0):
                return True
    return False


def _get_idle_blocks(instance: InstanceModel) -> int:
    if not instance.status.is_available() or instance.total_blocks is None:
        return 0
    return instance.total_blocks - instance.busy_blocks


def _has_non_busy_blocks(instance: InstanceModel) -> bool:
    """
    Returns `True` if not all the blocks of the instance are busy. Blocks can be kept
    only on such instances. Unlike `_get_idle_blocks()`, the status is not checked:
    an offer of an instance with `total_blocks > 1` is available by its blocks alone.
    """
    return instance.total_blocks is not None and instance.total_blocks > instance.busy_blocks


def _goes_before_in_fleet(
    waiting_run: _RunWaitingForCapacity,
    run_model: RunModel,
    spot_fleet_ids: set[uuid.UUID],
    fleet_model: FleetModel,
    include_same_priority: bool,
) -> bool:
    """
    Returns `True` if `waiting_run` gets idle blocks of the fleet before `run_model`:
        1. In a fleet exported with a `spot` policy, the exporter's runs go before the importers'.
        2. Otherwise, the run with the higher priority goes first.
        3. With the same priority, `waiting_run` goes first if it was submitted earlier and
           `include_same_priority`, or if it is starting in this fleet and `run_model` has
           no fleet yet or was submitted later.
    `spot_fleet_ids` are the fleets whose instances are spot for the project of `run_model`.
    """
    waiting_run_model = waiting_run.run_model
    if fleet_model.id in spot_fleet_ids and waiting_run_model.project_id == fleet_model.project_id:
        return True
    if (
        fleet_model.id in waiting_run.spot_fleet_ids
        and run_model.project_id == fleet_model.project_id
    ):
        return False
    if waiting_run_model.priority == run_model.priority:
        submitted_earlier = waiting_run_model.submitted_at < run_model.submitted_at
        if waiting_run.starting_fleet_id == fleet_model.id:
            return submitted_earlier or run_model.fleet_id is None
        return include_same_priority and submitted_earlier
    return waiting_run_model.priority > run_model.priority


async def _load_runs_waiting_for_capacity(
    session: AsyncSession,
    fleet_models: list[FleetModel],
    run_model: RunModel,
    include_same_priority: bool,
    exporter_project_ids: set[uuid.UUID],
) -> list[_RunWaitingForCapacity]:
    """
    Returns the runs that wait for capacity, may use `fleet_models`, and may go before `run_model`,
    ordered by priority and then by submission time. All waiting runs of `exporter_project_ids`
    are included, since their order depends on the fleet, see `_goes_before_in_fleet()`.
    """
    starting_fleet_id_sq = (
        select(InstanceModel.fleet_id)
        .join(JobModel, JobModel.instance_id == InstanceModel.id)
        .join(ExportedFleetModel, ExportedFleetModel.fleet_id == InstanceModel.fleet_id)
        .where(
            JobModel.run_id == RunModel.id,
            JobModel.status.not_in(JobStatus.finished_statuses()),
            RunModel.status.in_(_STARTING_RUN_STATUSES),
            InstanceModel.project_id == RunModel.project_id,
            ExportedFleetModel.spot == True,
        )
        .limit(1)
        .scalar_subquery()
    )
    # This only preselects the runs, `_goes_before_in_fleet()` decides.
    same_priority_condition = starting_fleet_id_sq.is_not(None)
    if include_same_priority:
        same_priority_condition = or_(
            same_priority_condition, RunModel.submitted_at < run_model.submitted_at
        )
    goes_before = or_(
        RunModel.priority > run_model.priority,
        and_(RunModel.priority == run_model.priority, same_priority_condition),
        RunModel.project_id.in_(exporter_project_ids),
    )
    importing_project_ids = (
        select(ImportModel.project_id)
        .join(ExportedFleetModel, ExportedFleetModel.export_id == ImportModel.export_id)
        .where(ExportedFleetModel.fleet_id.in_([f.id for f in fleet_models]))
    )
    res = await session.execute(
        select(RunModel, starting_fleet_id_sq)
        .where(
            RunModel.id != run_model.id,
            RunModel.deleted == False,
            goes_before,
            or_(
                RunModel.status.in_(
                    [RunStatus.SUBMITTED, RunStatus.PROVISIONING, RunStatus.RUNNING]
                ),
                and_(RunModel.status == RunStatus.PENDING, RunModel.resubmission_attempt > 0),
            ),
            or_(
                RunModel.project_id.in_(list({f.project_id for f in fleet_models})),
                RunModel.project_id.in_(importing_project_ids),
            ),
            exists().where(
                JobModel.run_id == RunModel.id,
                or_(
                    and_(
                        JobModel.status == JobStatus.SUBMITTED,
                        JobModel.instance_assigned == False,
                    ),
                    JobModel.termination_reason
                    == JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
                ),
            ),
        )
        .order_by(RunModel.priority.desc(), RunModel.submitted_at)
        .options(joinedload(RunModel.project).load_only(ProjectModel.id, ProjectModel.name))
        .options(joinedload(RunModel.fleet).load_only(FleetModel.id))
        .options(raiseload(RunModel.jobs))
    )
    run_models_with_fleet_ids = res.unique().all()
    if not run_models_with_fleet_ids:
        return []
    run_models = [run_model for run_model, _ in run_models_with_fleet_ids]
    run_id_to_latest_job_models = await _load_latest_job_models(
        session=session, run_ids=[r.id for r in run_models]
    )

    project_id_to_spot_fleet_ids = await get_projects_spot_fleet_ids(
        session, {r.project_id for r in run_models}
    )
    waiting_runs = []
    for waiting_run_model, starting_fleet_id in run_models_with_fleet_ids:
        waiting_run = await _get_run_waiting_for_capacity(
            session=session,
            run_model=waiting_run_model,
            latest_job_models=run_id_to_latest_job_models[waiting_run_model.id],
            spot_fleet_ids=project_id_to_spot_fleet_ids[waiting_run_model.project_id],
        )
        if waiting_run is not None:
            waiting_run.starting_fleet_id = starting_fleet_id
            waiting_runs.append(waiting_run)
    return waiting_runs


async def _load_latest_job_models(
    session: AsyncSession, run_ids: list[uuid.UUID]
) -> dict[uuid.UUID, list[JobModel]]:
    """
    Returns the latest submissions of the runs' jobs by run ID, ordered by replica.
    """
    newer_job_model = aliased(JobModel)
    res = await session.execute(
        select(JobModel)
        .where(
            JobModel.run_id.in_(run_ids),
            ~exists().where(
                newer_job_model.run_id == JobModel.run_id,
                newer_job_model.replica_num == JobModel.replica_num,
                newer_job_model.job_num == JobModel.job_num,
                newer_job_model.submission_num > JobModel.submission_num,
            ),
        )
        .order_by(JobModel.replica_num, JobModel.job_num)
        .options(
            load_only(
                JobModel.run_id,
                JobModel.replica_num,
                JobModel.job_num,
                JobModel.status,
                JobModel.termination_reason,
                JobModel.instance_assigned,
                JobModel.job_spec_data,
                JobModel.job_provisioning_data,
            )
        )
    )
    run_id_to_latest_job_models: dict[uuid.UUID, list[JobModel]] = defaultdict(list)
    for job_model in res.scalars().all():
        run_id_to_latest_job_models[job_model.run_id].append(job_model)
    return run_id_to_latest_job_models


async def _get_run_waiting_for_capacity(
    session: AsyncSession,
    run_model: RunModel,
    latest_job_models: list[JobModel],
    spot_fleet_ids: set[uuid.UUID],
) -> Optional[_RunWaitingForCapacity]:
    """
    Returns `None` if the run does not wait for capacity or its volumes cannot be used.
    """
    run_spec = get_run_spec(run_model)
    job_models = _get_job_models_without_instance(
        run_model=run_model,
        run_spec=run_spec,
        latest_job_models=latest_job_models,
    )
    if not job_models:
        return None
    jobs = [Job(job_spec=get_job_spec(job_model), job_submissions=[]) for job_model in job_models]
    try:
        jobs_volumes = [
            await get_job_configured_volumes(
                session=session,
                project=run_model.project,
                run_spec=run_spec,
                job_num=job.job_spec.job_num,
                job_spec=job.job_spec,
            )
            for job in jobs
        ]
    except ServerClientError:
        return None
    master_job_provisioning_data = None
    for job_model in latest_job_models:
        if job_model.job_num == 0 and job_model not in job_models:
            master_job_provisioning_data = get_job_provisioning_data(job_model)
    return _RunWaitingForCapacity(
        run_model=run_model,
        run_spec=run_spec,
        jobs=jobs,
        jobs_volumes=jobs_volumes,
        master_job_provisioning_data=master_job_provisioning_data,
        spot_fleet_ids=spot_fleet_ids,
    )


def _get_job_models_without_instance(
    run_model: RunModel,
    run_spec: RunSpec,
    latest_job_models: list[JobModel],
) -> list[JobModel]:
    if run_model.status == RunStatus.PENDING and any(
        _failed_due_to_no_capacity(job_model) for job_model in latest_job_models
    ):
        # A pending run is resubmitted as a whole.
        job_models = [
            job_model
            for job_model in latest_job_models
            if job_model.termination_reason != JobTerminationReason.SCALED_DOWN
        ]
        if isinstance(run_spec.configuration, ServiceConfiguration):
            return _get_min_replicas_job_models(run_spec.configuration, job_models)
        return job_models
    return [
        job_model
        for job_model in latest_job_models
        if _failed_due_to_no_capacity(job_model)
        or (job_model.status == JobStatus.SUBMITTED and not job_model.instance_assigned)
    ]


def _failed_due_to_no_capacity(job_model: JobModel) -> bool:
    return job_model.termination_reason == JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY


def _get_min_replicas_job_models(
    configuration: ServiceConfiguration,
    job_models: list[JobModel],
) -> list[JobModel]:
    """
    Returns the jobs of the minimum number of replicas of each replica group.
    A pending service is resubmitted with at least that many, and with none
    if it is scaled to zero.
    """
    group_name_to_replicas_num = {
        group.name: group.replicas.min or 0 for group in configuration.replica_groups
    }
    min_replicas_job_models = []
    for job_model in job_models:
        job_spec = get_job_spec(job_model)
        if group_name_to_replicas_num.get(job_spec.replica_group, 0) > 0:
            group_name_to_replicas_num[job_spec.replica_group] -= 1
            min_replicas_job_models.append(job_model)
    return min_replicas_job_models


async def _get_run_candidate_instances(
    session: AsyncSession,
    waiting_run: _RunWaitingForCapacity,
    fleet_models: list[FleetModel],
    key_to_candidate_fleet_ids: dict[_CandidateFleetsKey, set[uuid.UUID]],
) -> dict[uuid.UUID, list[InstanceModel]]:
    """
    Returns the instances of `fleet_models` that the run can be assigned to, by fleet ID.
    Candidate fleets are queried once per key of `key_to_candidate_fleet_ids`.
    """
    run_model = waiting_run.run_model
    profile = waiting_run.run_spec.merged_profile
    include_marketplace_fleets = can_run_use_marketplace_fleets(run_model, waiting_run.run_spec)
    if profile.instances is not None:
        selected_instance_models = await select_instances_by_selectors(
            session=session,
            project=run_model.project,
            selectors=profile.instances,
            fleets=profile.fleets,
            fleet_id=run_model.fleet_id,
            include_marketplace_fleets=include_marketplace_fleets,
        )
        selected_instance_ids = {i.id for i in selected_instance_models}
        return {
            fleet_model.id: [i for i in fleet_model.instances if i.id in selected_instance_ids]
            for fleet_model in fleet_models
        }
    key = (
        run_model.project_id,
        run_model.fleet_id,
        None if profile.fleets is None else tuple(str(fleet) for fleet in profile.fleets),
        include_marketplace_fleets,
    )
    candidate_fleet_ids = key_to_candidate_fleet_ids.get(key)
    if candidate_fleet_ids is None:
        fleet_filters = get_run_candidate_fleet_filters(
            project=run_model.project,
            run_model=run_model if run_model.fleet_id is not None else None,
            run_spec=waiting_run.run_spec,
            include_marketplace_fleets=include_marketplace_fleets,
        )
        res = await session.execute(
            select(FleetModel.id)
            .join(FleetModel.project)
            .where(*fleet_filters, FleetModel.id.in_([f.id for f in fleet_models]))
        )
        candidate_fleet_ids = set(res.scalars().all())
        key_to_candidate_fleet_ids[key] = candidate_fleet_ids
    return {
        fleet_model.id: fleet_model.instances
        for fleet_model in fleet_models
        if fleet_model.id in candidate_fleet_ids
    }


def _can_be_assigned_to_fleet(
    waiting_run: _RunWaitingForCapacity, fleet_model: FleetModel
) -> bool:
    """
    Returns `False` if the run has volumes and the fleet is of another project,
    or the run has multi-node jobs and the fleet is not a cluster.
    """
    if (
        any(waiting_run.jobs_volumes)
        and fleet_model.project_id != waiting_run.run_model.project_id
    ):
        return False
    if any(is_multinode_job(job) for job in waiting_run.jobs):
        fleet_spec = get_fleet_spec(fleet_model)
        return fleet_spec.configuration.placement == InstanceGroupPlacement.CLUSTER
    return True


_INSTANCES_BATCH_SIZE = 32
"""The number of instances that `_can_use_instances()` matches at once."""


def _can_use_instances(
    waiting_run: _RunWaitingForCapacity,
    instances: list[InstanceModel],
    instance_data_cache: InstanceDataCache,
) -> bool:
    """
    Returns `True` if `_get_replicas_jobs_offers()` returns offers for `instances`.
    The instances are matched in batches, up to the first batch with offers.
    """
    return any(
        _get_replicas_jobs_offers(
            waiting_run=waiting_run,
            instances=batch,
            instance_data_cache=instance_data_cache,
        )
        for batch in batched(instances, _INSTANCES_BATCH_SIZE)
    )


def _get_replicas_jobs_offers(
    waiting_run: _RunWaitingForCapacity,
    instances: list[InstanceModel],
    instance_data_cache: InstanceDataCache,
) -> list[_JobsOffers]:
    """
    Returns the offers for the jobs of each replica.
    Returns nothing if the run can use none of `instances`.
    The run must be one that can be assigned to the fleet of `instances`.
    """
    replica_num_to_jobs_offers: dict[int, _JobsOffers] = defaultdict(list)
    for job, volumes in zip(waiting_run.jobs, waiting_run.jobs_volumes):
        master_job_provisioning_data = None
        if job.job_spec.job_num != 0:
            master_job_provisioning_data = waiting_run.master_job_provisioning_data
        replica_num_to_jobs_offers[job.job_spec.replica_num].append(
            get_instance_offers_from_instances(
                instances=instances,
                run_spec=waiting_run.run_spec,
                job=job,
                master_job_provisioning_data=master_job_provisioning_data,
                volumes=volumes,
                instance_data_cache=instance_data_cache,
                spot_fleet_ids=waiting_run.spot_fleet_ids,
            )
        )
    replicas_jobs_offers = list(replica_num_to_jobs_offers.values())
    if not any(job_offers for jobs_offers in replicas_jobs_offers for job_offers in jobs_offers):
        return []
    return replicas_jobs_offers


def _jobs_can_fit_into_instances(jobs_offers: _JobsOffers) -> bool:
    """
    Returns `True` if the instances have enough blocks for all the jobs, busy blocks included.
    """
    taken_blocks: dict[uuid.UUID, int] = defaultdict(int)
    for job_offers in jobs_offers:
        for instance, offer in job_offers:
            if taken_blocks[instance.id] + offer.blocks <= get_or_error(instance.total_blocks):
                taken_blocks[instance.id] += offer.blocks
                break
        else:
            return False
    return True


def _keep_blocks_for_jobs(kept_blocks: dict[uuid.UUID, int], jobs_offers: _JobsOffers) -> int:
    """
    Adds to `kept_blocks` the idle blocks that the jobs can use. A job that no instance
    has enough idle blocks for keeps the idle blocks of all the instances it can use.
    Returns the number of jobs that got all the blocks they need.
    """
    jobs_with_blocks = 0
    for job_offers in jobs_offers:
        for instance, offer in job_offers:
            if is_instance_offer_available(instance, offer, kept_blocks):
                kept_blocks[instance.id] += offer.blocks
                jobs_with_blocks += 1
                break
        else:
            for instance, _ in job_offers:
                idle_blocks = _get_idle_blocks(instance)
                if idle_blocks > 0:
                    kept_blocks[instance.id] = idle_blocks
    return jobs_with_blocks
