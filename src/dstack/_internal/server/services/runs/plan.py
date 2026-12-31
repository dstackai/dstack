import heapq
import itertools
import math
import uuid
from collections import defaultdict
from collections.abc import Container, Generator, Hashable, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum
from functools import partial
from typing import Optional

from sqlalchemy import and_, exists, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, joinedload, load_only, raiseload
from sqlalchemy.orm.attributes import set_committed_value

from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import EntityReference
from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.fleets import FleetSpec, InstanceGroupPlacement
from dstack._internal.core.models.instances import (
    InstanceAvailability,
    InstanceOfferWithAvailability,
    InstanceStatus,
)
from dstack._internal.core.models.profiles import CreationPolicy, Profile
from dstack._internal.core.models.runs import (
    Job,
    JobPlan,
    JobProvisioningData,
    JobStatus,
    Requirements,
    RunSpec,
    get_job_blocks,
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
from dstack._internal.server.services.backends import cache as backends_cache
from dstack._internal.server.services.fleets import (
    check_can_create_new_cloud_instance_in_fleet,
    get_fleet_master_instance_provisioning_data,
    get_fleet_requirements,
    get_fleet_spec,
    new_instances_in_fleet_require_create_instance_support,
)
from dstack._internal.server.services.gateways import get_project_default_gateway_model
from dstack._internal.server.services.instances import (
    InstanceDataCache,
    filter_instances,
    get_effective_offer_for_project,
    get_pool_instances,
    get_shared_instances_with_offers,
    get_spot_fleet_ids,
    is_placeholder_instance,
    select_instances_by_selectors,
)
from dstack._internal.server.services.jobs import (
    get_instances_ids_with_detaching_volumes,
    get_job_configured_volumes,
    get_job_runtime_data,
    get_jobs_from_run_spec,
    is_master_job,
    is_multinode_job,
    remove_job_spec_sensitive_info,
)
from dstack._internal.server.services.offers import (
    get_offers_by_requirements,
    get_plan_offers_by_requirements,
)
from dstack._internal.server.services.requirements.combine import (
    combine_fleet_and_run_profiles,
    combine_fleet_and_run_requirements,
)
from dstack._internal.server.services.runs.spec import (
    check_run_spec_requires_instance_mounts,
    get_nodes_required_num,
)
from dstack._internal.server.services.secrets import get_project_secrets_mapping
from dstack._internal.utils import common as common_utils
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


_DEFAULT_MAX_OFFERS = 50
# To avoid too many offers from being processed per fleet when searching for optimal fleet.
# Without the limit, time and peak memory usage spike since
# they grow linearly with the number of fleets.
_PER_FLEET_MAX_OFFERS = 100


async def get_job_plans(
    session: AsyncSession,
    project: ProjectModel,
    run_spec: RunSpec,
    max_offers: Optional[int],
    full_offers: bool,
    unallocated_resources: bool,
    for_offers_only: bool,
    reverse_offers: bool = False,
) -> list[JobPlan]:
    """
    Returns job plans for the given run spec.

    Normal run planning (`dstack apply`) selects the best fleet candidate for each planned job
    and builds offers from that path. `dstack offer` without `--group-by` uses the same
    `/runs/get_plan` API but with `for_offers_only=True`. In that case, planning skips
    best-fleet-candidate selection and collects offers directly: global offers when no fleets
    are specified, or offers from the selected fleets when `--fleet` is used.

    Services are planned per replica group. Tasks are planned per node group so each
    group's requirements get their own offers (heterogeneous `groups:`). Other run types
    are planned once and then expanded into per-job `JobPlan` results.
    """
    run_name = run_spec.run_name
    if run_spec.run_name is None:
        # Set/unset dummy run name to generate job names for run plan.
        run_spec.run_name = "dry-run"

    secrets = await get_project_secrets_mapping(session=session, project=project)

    job_plans = []

    volumes = await get_job_configured_volumes(
        session=session,
        project=project,
        run_spec=run_spec,
        job_num=0,
    )

    include_marketplace_fleets = for_offers_only or await _can_planned_run_use_marketplace_fleets(
        session=session, project=project, run_spec=run_spec
    )
    if not for_offers_only and run_spec.merged_profile.instances is None:
        candidate_fleet_models = await _select_candidate_fleet_models(
            session=session,
            project=project,
            run_model=None,
            run_spec=run_spec,
            include_marketplace_fleets=include_marketplace_fleets,
        )
        spot_fleet_ids = await get_spot_fleet_ids(session, project.id)
    else:
        candidate_fleet_models = None
        spot_fleet_ids = set()

    skip_backend_offers = (
        run_spec.merged_profile.creation_policy == CreationPolicy.REUSE
        or run_spec.merged_profile.instances is not None
    )

    job_batches = await _get_job_batches_for_planning(
        run_spec=run_spec,
        secrets=secrets,
    )

    for jobs in job_batches:
        plan_job = jobs[0]
        required_jobs_num = _get_required_jobs_num(run_spec, jobs)
        interrupts_jobs = False
        if candidate_fleet_models is not None:
            # Regular job planning
            find_offers = partial(
                find_optimal_fleet_with_offers,
                project=project,
                fleet_models=candidate_fleet_models,
                run_model=None,
                run_spec=run_spec,
                job=plan_job,
                master_job_provisioning_data=None,
                volumes=volumes,
                exclude_not_available=False,
                skip_backend_offers=skip_backend_offers,
                full_offers=full_offers,
                unallocated_resources=unallocated_resources,
                spot_fleet_ids=spot_fleet_ids,
                plan=True,
            )
            _, instance_offers, backend_offers = await find_offers()
            if _get_fitting_jobs_num(instance_offers) < required_jobs_num:
                # See if enough instances would be idle once jobs of other projects are interrupted.
                instances = [i for f in candidate_fleet_models for i in f.instances]
                instance_id_to_state = await get_instance_states_after_interruption(
                    session, project, instances
                )
                if instance_id_to_state:
                    with override_instance_states(instances, instance_id_to_state):
                        _, new_instance_offers, new_backend_offers = await find_offers()
                        interrupts_jobs = (
                            _get_fitting_jobs_num(new_instance_offers) >= required_jobs_num
                        )
                if interrupts_jobs:
                    instance_offers = new_instance_offers
                    backend_offers = new_backend_offers
                    # The plan shows the instances that are still busy as such.
                    for instance, offer in instance_offers:
                        if not is_instance_offer_available(instance, offer, {}):
                            offer.availability = InstanceAvailability.BUSY
        elif run_spec.merged_profile.instances is not None:
            # Regular job planning or offer collection
            instance_offers = await get_targeted_instance_offers(
                session=session,
                project=project,
                run_spec=run_spec,
                job=plan_job,
                volumes=volumes,
                include_marketplace_fleets=include_marketplace_fleets,
            )
            if not for_offers_only and _get_fitting_jobs_num(instance_offers) < required_jobs_num:
                interrupting_offers = await get_targeted_instance_offers(
                    session=session,
                    project=project,
                    run_spec=run_spec,
                    job=plan_job,
                    volumes=volumes,
                    include_marketplace_fleets=include_marketplace_fleets,
                    interrupt_jobs=True,
                    required_jobs_num=required_jobs_num,
                )
                interrupts_jobs = len(interrupting_offers) > 0
            backend_offers = []
        elif run_spec.merged_profile.fleets is not None:
            # Offer collection
            instance_offers, backend_offers = await get_offers_in_run_candidate_fleets(
                session=session,
                project=project,
                run_spec=run_spec,
                job=plan_job,
                volumes=volumes,
                skip_backend_offers=skip_backend_offers,
                full_offers=full_offers,
                unallocated_resources=unallocated_resources,
            )
        else:
            # Offer collection
            instance_offers, backend_offers = await get_non_fleet_offers(
                session=session,
                project=project,
                run_spec=run_spec,
                job=plan_job,
                volumes=volumes,
                skip_backend_offers=skip_backend_offers,
                full_offers=full_offers,
                unallocated_resources=unallocated_resources,
            )

        for job in jobs:
            job_plan = await common_utils.run_async(
                _get_job_plan,
                instance_offers=instance_offers,
                backend_offers=backend_offers,
                job=job,
                max_offers=max_offers,
                reverse_offers=reverse_offers,
                interrupts_jobs=interrupts_jobs,
            )
            job_plans.append(job_plan)

    run_spec.run_name = run_name
    return job_plans


async def _get_job_batches_for_planning(
    run_spec: RunSpec,
    secrets: dict[str, str],
) -> list[list[Job]]:
    """Split jobs into batches that share the same offer/fleet planning pass.

    Each batch is planned from its first job (group master / only job). Services
    use one batch per replica group; tasks use one batch per node group.
    """
    if run_spec.configuration.type == "service":
        batches: list[list[Job]] = []
        for replica_group_name in [g.name for g in run_spec.configuration.replica_groups]:
            jobs = await get_jobs_from_run_spec(
                run_spec=run_spec,
                secrets=secrets,
                replica_num=0,
                replica_group_name=replica_group_name,
            )
            if jobs:
                batches.append(jobs)
        return batches

    jobs = await get_jobs_from_run_spec(
        run_spec=run_spec,
        secrets=secrets,
        replica_num=0,
    )
    if run_spec.configuration.type != "task" or not jobs:
        return [jobs] if jobs else []

    # Jobs are emitted in node-group order; group consecutive same index.
    return [
        list(group_jobs)
        for _, group_jobs in itertools.groupby(jobs, key=lambda j: j.job_spec.node_group_index)
    ]


async def get_run_candidate_fleet_models_filters(
    session: AsyncSession,
    project: ProjectModel,
    run_model: Optional[RunModel],
    run_spec: RunSpec,
    include_marketplace_fleets: bool = False,
) -> tuple[list, list]:
    """
    Returns ORM fleet and instance filters for selecting run candidate fleet models with instances.
    """
    # If another job freed the instance but is still trying to detach volumes,
    # do not provision on it to prevent attaching volumes that are currently detaching.
    detaching_instances_ids = await get_instances_ids_with_detaching_volumes(session)
    fleet_filters = get_run_candidate_fleet_filters(
        project=project,
        run_model=run_model,
        run_spec=run_spec,
        include_marketplace_fleets=include_marketplace_fleets,
    )
    instance_filters = [
        InstanceModel.deleted == False,
        InstanceModel.id.not_in(detaching_instances_ids),
    ]
    return fleet_filters, instance_filters


def get_run_candidate_fleet_filters(
    project: ProjectModel,
    run_model: Optional[RunModel],
    run_spec: RunSpec,
    include_marketplace_fleets: bool = False,
) -> list:
    """
    Returns ORM fleet filters for selecting run candidate fleet models.
    """
    is_fleet_imported_subquery = exists().where(
        ImportModel.project_id == project.id,
        ImportModel.export_id == ExportedFleetModel.export_id,
        ExportedFleetModel.fleet_id == FleetModel.id,
    )
    if not include_marketplace_fleets:
        is_fleet_imported_subquery = is_fleet_imported_subquery.where(
            ExportedFleetModel.marketplace == False
        )
    fleet_filters = [
        or_(
            FleetModel.project_id == project.id,
            is_fleet_imported_subquery,
        ),
        FleetModel.deleted == False,
    ]
    if run_model is not None and run_model.fleet is not None:
        fleet_filters.append(FleetModel.id == run_model.fleet_id)
    if run_spec.merged_profile.fleets is not None:
        fleet_conditions = []
        for ref in map(EntityReference.parse, run_spec.merged_profile.fleets):
            if ref.project is None:
                fleet_conditions.append(
                    and_(
                        FleetModel.name == ref.name,
                        FleetModel.project_id == project.id,
                    )
                )
            else:
                fleet_conditions.append(
                    and_(
                        FleetModel.name == ref.name,
                        ProjectModel.name == ref.project,
                    )
                )
        fleet_filters.append(or_(*fleet_conditions))
    return fleet_filters


def can_run_use_marketplace_fleets(run_model: RunModel, run_spec: RunSpec) -> bool:
    """
    Returns `True` if the submitted run can use fleets imported with a `marketplace` policy.
    The tokens served on these fleets have to be metered, and dstack meters
    only the tokens of models in the `openai` format that run on a gateway.
    """
    configuration = run_spec.configuration
    return (
        configuration.type == "service"
        and _has_openai_model(configuration)
        and run_model.gateway_id is not None
    )


async def _can_planned_run_use_marketplace_fleets(
    session: AsyncSession, project: ProjectModel, run_spec: RunSpec
) -> bool:
    """Same as `can_run_use_marketplace_fleets()`, with the gateway that the run would get."""
    configuration = run_spec.configuration
    if configuration.type != "service" or not _has_openai_model(configuration):
        return False
    if configuration.gateway is None or configuration.gateway is True:
        return await get_project_default_gateway_model(session, project) is not None
    return configuration.gateway is not False


def _has_openai_model(configuration: ServiceConfiguration) -> bool:
    return configuration.model is not None and configuration.model.format == "openai"


async def select_run_candidate_fleet_models_with_filters(
    session: AsyncSession,
    fleet_filters: list,
    instance_filters: list,
    lock_instances: bool,
) -> tuple[list[FleetModel], list[FleetModel]]:
    # Selecting fleets in two queries since Postgres does not allow
    # locking nullable side of an outer join. So, first lock instances with inner join.
    # Then select left out fleets without instances.
    stmt = (
        select(FleetModel)
        .join(FleetModel.project)  # can be referenced by fleet_filters
        .join(FleetModel.instances)
        .where(*fleet_filters)
        .where(*instance_filters)
        .options(contains_eager(FleetModel.instances))
        .options(contains_eager(FleetModel.project).selectinload(ProjectModel.backends))
        .execution_options(populate_existing=True)
    )
    if lock_instances:
        # Skip locked instances since waiting for all the instances to unlock may take indefinite time.
        # TODO: Switch to optimistic locking – implement select-lock-reselect loop.
        stmt = stmt.where(InstanceModel.lock_expires_at.is_(None))
        stmt = stmt.order_by(
            InstanceModel.id  # take locks in order
        ).with_for_update(skip_locked=True, key_share=True, of=InstanceModel)
    res = await session.execute(stmt)
    fleet_models_with_instances = list(res.unique().scalars().all())
    fleet_models_with_instances_ids = [f.id for f in fleet_models_with_instances]
    has_matching_instances = (
        select(InstanceModel.id)
        .where(
            InstanceModel.fleet_id == FleetModel.id,
            *instance_filters,
        )
        .exists()
    )
    res = await session.execute(
        select(FleetModel)
        .join(FleetModel.project)  # can be referenced by fleet_filters
        .where(
            *fleet_filters,
            FleetModel.id.not_in(fleet_models_with_instances_ids),
            not_(has_matching_instances),
        )
        .options(raiseload(FleetModel.instances))
        .options(contains_eager(FleetModel.project).selectinload(ProjectModel.backends))
        .execution_options(populate_existing=True)
    )
    fleet_models_without_instances = list(res.scalars().all())
    for fleet_model in fleet_models_without_instances:
        # No instances match the filters, consistent with contains_eager() in the first query
        set_committed_value(fleet_model, "instances", [])
    return fleet_models_with_instances, fleet_models_without_instances


@dataclass
class _FleetCandidate:
    fleet_model: FleetModel
    fleet_spec: FleetSpec
    instance_offers: list[tuple[InstanceModel, InstanceOfferWithAvailability]]
    min_instance_offer_price: float
    has_pool_capacity: bool


@dataclass
class _FleetCandidateWithBackendOffers:
    candidate: _FleetCandidate
    backend_offers: Sequence[InstanceOfferWithAvailability]
    sort_key: tuple[bool, float, float]


async def find_optimal_fleet_with_offers(
    project: ProjectModel,
    fleet_models: list[FleetModel],
    run_model: Optional[RunModel],
    run_spec: RunSpec,
    job: Job,
    spot_fleet_ids: Container[uuid.UUID],
    master_job_provisioning_data: Optional[JobProvisioningData],
    volumes: Optional[list[list[Volume]]],
    exclude_not_available: bool,
    skip_backend_offers: bool = False,
    skip_backend_offers_on_pool_capacity: bool = False,
    full_offers: bool = False,
    unallocated_resources: bool = False,
    kept_blocks: Optional[Mapping[uuid.UUID, int]] = None,
    *,
    plan: bool = False,
) -> tuple[
    Optional[FleetModel],
    list[tuple[InstanceModel, InstanceOfferWithAvailability]],
    Sequence[InstanceOfferWithAvailability],
]:
    """
    Finds the optimal fleet for the run among the given fleets and returns
    the fleet model, pool offers with instances, and backend offers.
    Returns empty backend offers if run_model.fleet is set since
    backend offer from this function are needed only for run plan.
    Only available offers are considered for selecting fleets but may return
    either available or all offers depending on `exclude_not_available`.
    Pool offers that need `kept_blocks`, the idle blocks kept for the runs
    that go before by instance ID, are not available.
    `spot_fleet_ids` are the fleets whose instances are spot for the project.
    Set `plan` only for run plans: backend offers then may come from the plan offers cache
    (see `get_plan_offers_by_requirements()`) and must not be used for provisioning.
    """
    if run_model is not None and run_model.fleet is not None:
        # Using the fleet that was already chosen by the master job
        if volumes and run_model.fleet.project_id != project.id:
            return run_model.fleet, [], []
        instance_offers = get_instance_offers_in_fleet(
            fleet_model=run_model.fleet,
            run_spec=run_spec,
            job=job,
            master_job_provisioning_data=master_job_provisioning_data,
            volumes=volumes,
            exclude_not_available=exclude_not_available,
            kept_blocks=kept_blocks,
            spot_fleet_ids=spot_fleet_ids,
        )
        return run_model.fleet, instance_offers, []

    nodes_required_num = get_nodes_required_num(run_spec)
    # The current strategy is first to consider fleets that can accommodate
    # the run without additional provisioning and choose the one with the cheapest pool offer.
    # Then choose a fleet with the cheapest pool offer among all fleets with pool offers.
    # If there are no fleets with pool offers, choose a fleet with a cheapest backend offer.
    # TODO: Consider trying all backend offers and then choosing a fleet.

    # First step: consider instance offers.
    candidates: list[_FleetCandidate] = []
    for fleet_model in fleet_models:
        if volumes and fleet_model.project_id != project.id:
            continue
        fleet_spec = get_fleet_spec(fleet_model)
        if (
            is_multinode_job(job)
            and fleet_spec.configuration.placement != InstanceGroupPlacement.CLUSTER
        ):
            # Limit multinode runs to cluster fleets to guarantee best connectivity.
            continue

        if not _run_can_fit_into_fleet(run_spec, fleet_model, fleet_spec, kept_blocks):
            logger.debug(
                "Skipping fleet %s from consideration: run cannot fit into fleet",
                fleet_model.name,
            )
            continue

        all_instance_offers = get_instance_offers_in_fleet(
            fleet_model=fleet_model,
            run_spec=run_spec,
            job=job,
            # No need to pass master_job_provisioning_data for master job
            # as all pool offers are suitable.
            master_job_provisioning_data=None,
            volumes=volumes,
            exclude_not_available=False,
            kept_blocks=kept_blocks,
            spot_fleet_ids=spot_fleet_ids,
        )
        available_instance_offers = _exclude_non_available_instance_offers(all_instance_offers)
        candidates.append(
            _FleetCandidate(
                fleet_model=fleet_model,
                fleet_spec=fleet_spec,
                instance_offers=(
                    available_instance_offers if exclude_not_available else all_instance_offers
                ),
                min_instance_offer_price=_get_min_instance_offer_price(available_instance_offers),
                # Require at least one available instance so that fleets without matching
                # instances are not treated as having capacity when nodes_required_num is 0
                # (e.g. a service scaling from zero replicas).
                has_pool_capacity=(
                    len(available_instance_offers) > 0
                    and nodes_required_num <= len(available_instance_offers)
                ),
            )
        )

    _skip_backend_offers = skip_backend_offers or (
        # If any candidate fleet has pool capacity, the optimal fleet will be one of
        # those, so backend offers from any fleet won't affect selection — skip them entirely when allowed.
        skip_backend_offers_on_pool_capacity
        and any(candidate.has_pool_capacity for candidate in candidates)
    )

    # Second step: gather backend offers unless skipped.
    candidates_with_backend_offers: list[_FleetCandidateWithBackendOffers] = []
    for candidate in candidates:
        backend_offers: Sequence[InstanceOfferWithAvailability]
        if _skip_backend_offers:
            backend_offers = []
        else:
            backend_offers = await _get_backend_offers_in_fleet(
                project=project,
                fleet_model=candidate.fleet_model,
                fleet_spec=candidate.fleet_spec,
                run_spec=run_spec,
                job=job,
                volumes=volumes,
                max_offers=_PER_FLEET_MAX_OFFERS,
                full_offers=full_offers,
                unallocated_resources=unallocated_resources,
                plan=plan,
            )
        available_backend_offers = _exclude_non_available_backend_offers(backend_offers)
        candidates_with_backend_offers.append(
            _FleetCandidateWithBackendOffers(
                candidate=candidate,
                backend_offers=backend_offers,
                # Pool-capacity fleets first; then cheapest pool offer; then cheapest backend.
                sort_key=(
                    not candidate.has_pool_capacity,
                    candidate.min_instance_offer_price,
                    _get_min_backend_offer_price(available_backend_offers),
                ),
            )
        )

    if not candidates_with_backend_offers:
        return None, [], []

    optimal = min(candidates_with_backend_offers, key=lambda c: c.sort_key)
    optimal_fleet_model = optimal.candidate.fleet_model
    instance_offers = optimal.candidate.instance_offers
    if _skip_backend_offers:
        backend_offers = []
    else:
        # Refetch backend offers without limit to return all offers for the optimal fleet.
        backend_offers = await _get_backend_offers_in_fleet(
            project=project,
            fleet_model=optimal_fleet_model,
            run_spec=run_spec,
            job=job,
            volumes=volumes,
            max_offers=None,
            full_offers=full_offers,
            unallocated_resources=unallocated_resources,
            plan=plan,
        )
        if exclude_not_available:
            backend_offers = _exclude_non_available_backend_offers(backend_offers)
    return optimal_fleet_model, instance_offers, backend_offers


def get_run_profile_and_requirements_in_fleet(
    job: Job,
    run_spec: RunSpec,
    fleet_spec: FleetSpec,
) -> tuple[Profile, Requirements]:
    profile = combine_fleet_and_run_profiles(fleet_spec.merged_profile, run_spec.merged_profile)
    if profile is None:
        raise ValueError("Cannot combine fleet profile")
    fleet_requirements = get_fleet_requirements(fleet_spec)
    requirements = combine_fleet_and_run_requirements(
        fleet_requirements, job.job_spec.requirements
    )
    if requirements is None:
        raise ValueError("Cannot combine fleet requirements")
    return profile, requirements


async def _select_candidate_fleet_models(
    session: AsyncSession,
    project: ProjectModel,
    run_model: Optional[RunModel],
    run_spec: RunSpec,
    include_marketplace_fleets: bool = False,
) -> list[FleetModel]:
    fleet_filters, instance_filters = await get_run_candidate_fleet_models_filters(
        session=session,
        project=project,
        run_model=run_model,
        run_spec=run_spec,
        include_marketplace_fleets=include_marketplace_fleets,
    )
    (
        fleet_models_with_instances,
        fleet_models_without_instances,
    ) = await select_run_candidate_fleet_models_with_filters(
        session=session,
        fleet_filters=fleet_filters,
        instance_filters=instance_filters,
        lock_instances=False,
    )
    return fleet_models_with_instances + fleet_models_without_instances


def get_instance_offers_in_fleet(
    fleet_model: FleetModel,
    run_spec: RunSpec,
    job: Job,
    spot_fleet_ids: Container[uuid.UUID],
    master_job_provisioning_data: Optional[JobProvisioningData] = None,
    volumes: Optional[list[list[Volume]]] = None,
    exclude_not_available: bool = False,
    kept_blocks: Optional[Mapping[uuid.UUID, int]] = None,
) -> list[tuple[InstanceModel, InstanceOfferWithAvailability]]:
    return get_instance_offers_from_instances(
        instances=fleet_model.instances,
        run_spec=run_spec,
        job=job,
        master_job_provisioning_data=master_job_provisioning_data,
        volumes=volumes,
        exclude_not_available=exclude_not_available,
        kept_blocks=kept_blocks,
        spot_fleet_ids=spot_fleet_ids,
    )


def get_instance_offers_from_instances(
    instances: list[InstanceModel],
    run_spec: RunSpec,
    job: Job,
    spot_fleet_ids: Container[uuid.UUID],
    master_job_provisioning_data: Optional[JobProvisioningData] = None,
    volumes: Optional[list[list[Volume]]] = None,
    exclude_not_available: bool = False,
    kept_blocks: Optional[Mapping[uuid.UUID, int]] = None,
    instance_data_cache: Optional[InstanceDataCache] = None,
) -> list[tuple[InstanceModel, InstanceOfferWithAvailability]]:
    profile = run_spec.merged_profile
    multinode = is_multinode_job(job)
    nonshared_instances = filter_instances(
        instances=instances,
        profile=profile,
        requirements=job.job_spec.requirements,
        multinode=multinode,
        master_job_provisioning_data=master_job_provisioning_data,
        volumes=volumes,
        shared=False,
        instance_data_cache=instance_data_cache,
        spot_fleet_ids=spot_fleet_ids,
    )
    instances_with_offers = _get_offers_from_instances(
        nonshared_instances, spot_fleet_ids, instance_data_cache
    )
    shared_instances_with_offers = get_shared_instances_with_offers(
        instances=instances,
        profile=profile,
        requirements=job.job_spec.requirements,
        multinode=multinode,
        volumes=volumes,
        instance_data_cache=instance_data_cache,
        spot_fleet_ids=spot_fleet_ids,
    )
    instances_with_offers.extend(shared_instances_with_offers)
    instances_with_offers.sort(key=lambda o: o[1].price)
    if kept_blocks:
        for instance, offer in instances_with_offers:
            if not is_instance_offer_available(instance, offer, kept_blocks):
                offer.availability = InstanceAvailability.BUSY
    if exclude_not_available:
        return _exclude_non_available_instance_offers(instances_with_offers)
    return instances_with_offers


def _get_fitting_jobs_num(
    instance_offers: list[tuple[InstanceModel, InstanceOfferWithAvailability]],
) -> int:
    """
    Returns how many jobs can run at the same time on the idle blocks of the instances.
    Each instance must have at most one offer.
    """
    fitting_jobs_num = 0
    for instance, offer in _exclude_non_available_instance_offers(instance_offers):
        idle_blocks = common_utils.get_or_error(instance.total_blocks) - instance.busy_blocks
        fitting_jobs_num += idle_blocks // offer.blocks
    return fitting_jobs_num


def _get_required_jobs_num(run_spec: RunSpec, jobs: list[Job]) -> int:
    """
    Returns how many jobs like those of the batch must get an instance for the run to start.
    """
    if isinstance(run_spec.configuration, ServiceConfiguration):
        for group in run_spec.configuration.replica_groups:
            if group.name == jobs[0].job_spec.replica_group:
                return max(group.replicas.min or 0, 1)
    return len(jobs)


async def get_interruptible_job_models(
    session: AsyncSession, project: ProjectModel, instances: Sequence[InstanceModel]
) -> dict[uuid.UUID, list[JobModel]]:
    """
    Returns the jobs on the instances that the project's runs can interrupt, by instance ID:
    if the project exports the instance's fleet with a `spot` policy, the importers' jobs.
    """
    instance_ids = [i.id for i in instances if i.project_id == project.id]
    if not instance_ids:
        return {}
    res = await session.execute(
        select(JobModel)
        .join(JobModel.instance)
        .where(
            InstanceModel.id.in_(instance_ids),
            JobModel.status.not_in(JobStatus.finished_statuses()),
            exists().where(
                ExportedFleetModel.fleet_id == InstanceModel.fleet_id,
                ExportedFleetModel.spot == True,
                ImportModel.export_id == ExportedFleetModel.export_id,
                ImportModel.project_id == JobModel.project_id,
            ),
        )
        .options(
            load_only(
                JobModel.job_name,
                JobModel.instance_id,
                JobModel.status,
                JobModel.interrupt,
                JobModel.submitted_at,
                JobModel.job_runtime_data,
            ),
            joinedload(JobModel.run).load_only(RunModel.priority),
        )
    )
    instance_id_to_job_models: dict[uuid.UUID, list[JobModel]] = defaultdict(list)
    for job_model in res.scalars().all():
        instance_id_to_job_models[common_utils.get_or_error(job_model.instance_id)].append(
            job_model
        )
    return instance_id_to_job_models


@dataclass(frozen=True)
class InstanceState:
    status: InstanceStatus
    busy_blocks: int


def is_job_stopping(job_model: JobModel) -> bool:
    return job_model.interrupt or job_model.status == JobStatus.TERMINATING


async def get_instance_states_after_interruption(
    session: AsyncSession,
    project: ProjectModel,
    instances: Sequence[InstanceModel],
    stopping_only: bool = False,
) -> dict[uuid.UUID, InstanceState]:
    """
    Returns the states of `instances` as if all the jobs that the project's runs can interrupt
    had released them, by instance ID. Only the instances of the fleets that the project exports
    with a `spot` policy are included. If `stopping_only`, only the jobs that are already stopping
    count as having released them.
    """
    # Only SSH fleets can be exported with a policy.
    fleet_ids = {
        i.fleet_id
        for i in instances
        if i.project_id == project.id and i.backend == BackendType.REMOTE
    }
    if not fleet_ids:
        return {}
    res = await session.execute(
        select(ExportedFleetModel.fleet_id).where(
            ExportedFleetModel.fleet_id.in_(fleet_ids), ExportedFleetModel.spot == True
        )
    )
    exported_spot_fleet_ids = res.scalars().all()
    if not exported_spot_fleet_ids:
        return {}
    instance_ids = [i.id for i in instances if i.fleet_id in exported_spot_fleet_ids]
    instance_id_to_job_models = await get_interruptible_job_models(session, project, instances)
    # The instances may have changed since they were loaded. They are queried after the jobs, so
    # that an instance that a job is releasing now has too many idle blocks rather than too few.
    # Assignment checks the blocks again once the instances are locked.
    res = await session.execute(
        select(InstanceModel.id, InstanceModel.status, InstanceModel.busy_blocks).where(
            InstanceModel.id.in_(instance_ids)
        )
    )
    instance_id_to_state = {}
    for instance_id, status, busy_blocks in res.all():
        for job_model in instance_id_to_job_models.get(instance_id, []):
            if stopping_only and not is_job_stopping(job_model):
                continue
            busy_blocks -= get_job_blocks(get_job_runtime_data(job_model))[0]
        busy_blocks = max(busy_blocks, 0)
        if status == InstanceStatus.BUSY and busy_blocks == 0:
            status = InstanceStatus.IDLE
        instance_id_to_state[instance_id] = InstanceState(status=status, busy_blocks=busy_blocks)
    return instance_id_to_state


@contextmanager
def override_instance_states(
    instances: Sequence[InstanceModel], instance_id_to_state: Mapping[uuid.UUID, InstanceState]
) -> Generator[None, None, None]:
    """
    Within the context, the instances have the given states. The states are never written to the DB.
    """
    actual_states = [(i, InstanceState(i.status, i.busy_blocks)) for i in instances]
    try:
        for instance in instances:
            if instance.id in instance_id_to_state:
                _set_instance_state(instance, instance_id_to_state[instance.id])
        yield
    finally:
        for instance, state in actual_states:
            _set_instance_state(instance, state)


def _set_instance_state(instance: InstanceModel, state: InstanceState) -> None:
    set_committed_value(instance, "status", state.status)
    set_committed_value(instance, "busy_blocks", state.busy_blocks)


def is_instance_offer_available(
    instance: InstanceModel,
    offer: InstanceOfferWithAvailability,
    kept_blocks: Mapping[uuid.UUID, int],
) -> bool:
    """
    Returns `True` if the offer is available and fits into the instance's idle blocks
    that are not among `kept_blocks`.
    """
    if not offer.availability.is_available():
        return False
    idle_blocks = common_utils.get_or_error(instance.total_blocks) - instance.busy_blocks
    return offer.blocks <= idle_blocks - kept_blocks.get(instance.id, 0)


async def get_targeted_instance_offers(
    session: AsyncSession,
    project: ProjectModel,
    run_spec: RunSpec,
    job: Job,
    master_job_provisioning_data: Optional[JobProvisioningData] = None,
    volumes: Optional[list[list[Volume]]] = None,
    exclude_not_available: bool = False,
    fleet_id: Optional[uuid.UUID] = None,
    instance_ids: Optional[list[uuid.UUID]] = None,
    lock_instances: bool = False,
    kept_blocks: Optional[Mapping[uuid.UUID, int]] = None,
    include_marketplace_fleets: bool = False,
    interrupt_jobs: bool = False,
    required_jobs_num: int = 1,
) -> list[tuple[InstanceModel, InstanceOfferWithAvailability]]:
    """
    If `interrupt_jobs`, the offers are returned as if all the jobs that the project's runs can
    interrupt had released the instances. Then no offers are returned if the instances
    could not run `required_jobs_num` such jobs at the same time.
    """
    selectors = common_utils.get_or_error(run_spec.merged_profile.instances)
    detaching_instance_ids = await get_instances_ids_with_detaching_volumes(session)
    instances = await select_instances_by_selectors(
        session=session,
        project=project,
        selectors=selectors,
        fleets=run_spec.merged_profile.fleets,
        detaching_instance_ids=detaching_instance_ids,
        fleet_id=fleet_id,
        instance_ids=instance_ids,
        lock_instances=lock_instances,
        include_marketplace_fleets=include_marketplace_fleets,
    )
    if volumes:
        instances = [i for i in instances if i.project_id == project.id]
    select_offers = partial(
        select_targeted_instance_offers,
        instances=instances,
        run_spec=run_spec,
        job=job,
        master_job_provisioning_data=master_job_provisioning_data,
        volumes=volumes,
        exclude_not_available=exclude_not_available,
        kept_blocks=kept_blocks,
        spot_fleet_ids=await get_spot_fleet_ids(session, project.id),
    )
    if not interrupt_jobs:
        return select_offers()
    instance_id_to_state = await get_instance_states_after_interruption(
        session, project, instances
    )
    with override_instance_states(instances, instance_id_to_state):
        instance_offers = select_offers()
        if _get_fitting_jobs_num(instance_offers) < required_jobs_num:
            return []
        return instance_offers


def select_targeted_instance_offers(
    instances: list[InstanceModel],
    run_spec: RunSpec,
    job: Job,
    spot_fleet_ids: Container[uuid.UUID],
    master_job_provisioning_data: Optional[JobProvisioningData] = None,
    volumes: Optional[list[list[Volume]]] = None,
    exclude_not_available: bool = False,
    kept_blocks: Optional[Mapping[uuid.UUID, int]] = None,
) -> list[tuple[InstanceModel, InstanceOfferWithAvailability]]:
    candidates: list[_TargetedInstanceOffersCandidate] = []
    for fleet_instances in _group_instances_by_fleet(instances).values():
        fleet = common_utils.get_or_error(fleet_instances[0].fleet)
        fleet_spec = get_fleet_spec(fleet)
        if (
            is_multinode_job(job)
            and fleet_spec.configuration.placement != InstanceGroupPlacement.CLUSTER
        ):
            continue
        all_offers = get_instance_offers_from_instances(
            instances=fleet_instances,
            run_spec=run_spec,
            job=job,
            master_job_provisioning_data=master_job_provisioning_data,
            volumes=volumes,
            exclude_not_available=False,
            kept_blocks=kept_blocks,
            spot_fleet_ids=spot_fleet_ids,
        )
        if len(all_offers) < _get_required_instance_offers(run_spec, job):
            continue
        available_offers = _exclude_non_available_instance_offers(all_offers)
        if exclude_not_available:
            all_offers = available_offers
        if all_offers:
            has_capacity = len(available_offers) >= _get_required_instance_offers(run_spec, job)
            candidates.append(
                _TargetedInstanceOffersCandidate(
                    lacks_capacity=not has_capacity,
                    available_price=_get_min_instance_offer_price(available_offers),
                    selected_price=_get_min_instance_offer_price(all_offers),
                    offers=all_offers,
                )
            )
    if not candidates:
        return []
    return min(candidates, key=lambda candidate: candidate.sort_key()).offers


@dataclass(frozen=True)
class _TargetedInstanceOffersCandidate:
    lacks_capacity: bool
    available_price: float
    selected_price: float
    offers: list[tuple[InstanceModel, InstanceOfferWithAvailability]]

    def sort_key(self) -> tuple[bool, float, float]:
        return self.lacks_capacity, self.available_price, self.selected_price


def _group_instances_by_fleet(
    instances: list[InstanceModel],
) -> dict[uuid.UUID, list[InstanceModel]]:
    instances_by_fleet: dict[uuid.UUID, list[InstanceModel]] = {}
    for instance in instances:
        if instance.fleet_id is None:
            continue
        instances_by_fleet.setdefault(instance.fleet_id, []).append(instance)
    return instances_by_fleet


def _get_required_instance_offers(run_spec: RunSpec, job: Job) -> int:
    if is_multinode_job(job) and is_master_job(job):
        return get_nodes_required_num(run_spec)
    return 1


def _run_can_fit_into_fleet(
    run_spec: RunSpec,
    fleet_model: FleetModel,
    fleet_spec: FleetSpec,
    kept_blocks: Optional[Mapping[uuid.UUID, int]] = None,
) -> bool:
    """
    Returns `False` if the run cannot fit into fleet for sure.
    This is helpful heuristic to avoid even considering fleets too small for a run.
    A run may not fit even if this function returns `True`.
    This will lead to some jobs failing due to exceeding `nodes.max`
    or more than `nodes.max` instances being provisioned
    and eventually removed by the fleet consolidation logic.
    """
    nodes_required_num = get_nodes_required_num(run_spec)
    if fleet_spec.configuration.ssh_config is not None:
        # SSH fleets cannot provision new instances for the run,
        # so only idle blocks of existing instances count.
        # Currently assume that each idle block can run a job.
        # TODO: Take resources / eligible offers into account.
        total_idle_blocks = 0
        for instance in fleet_model.instances:
            if (
                instance.status.is_available()
                and not instance.drain
                and instance.total_blocks is not None
            ):
                total_idle_blocks += max(instance.total_blocks - instance.busy_blocks, 0)
                if kept_blocks is not None:
                    total_idle_blocks -= kept_blocks.get(instance.id, 0)
        return total_idle_blocks >= nodes_required_num
    # No check for cloud fleets with blocks > 1 since we don't know
    # how many jobs such fleets can accommodate.
    if (
        fleet_spec.configuration.nodes is not None
        and fleet_spec.configuration.blocks == 1
        and fleet_spec.configuration.nodes.max is not None
    ):
        occupied_instances = _get_occupied_instances(fleet_model.instances)
        fleet_available_capacity = fleet_spec.configuration.nodes.max - len(occupied_instances)
        if fleet_available_capacity < nodes_required_num:
            return False
    return True


def _get_occupied_instances(instance_models: list[InstanceModel]) -> list[InstanceModel]:
    # A placeholder has busy_blocks == 0 but reserves a `nodes.max` slot
    # (unlike an IDLE instance, which can be reused by this run), so count
    # it here the same as a busy instance.
    return [i for i in instance_models if i.busy_blocks > 0 or is_placeholder_instance(i)]


async def _get_backend_offers_in_fleet(
    project: ProjectModel,
    fleet_model: FleetModel,
    run_spec: RunSpec,
    job: Job,
    volumes: Optional[list[list[Volume]]],
    fleet_spec: Optional[FleetSpec] = None,
    max_offers: Optional[int] = None,
    full_offers: bool = False,
    unallocated_resources: bool = False,
    *,
    plan: bool = False,
) -> Sequence[InstanceOfferWithAvailability]:
    """
    Set `plan` only for plans, see `get_plan_offers_by_requirements()`.
    """
    if fleet_spec is None:
        fleet_spec = get_fleet_spec(fleet_model)
    try:
        check_can_create_new_cloud_instance_in_fleet(fleet_model, fleet_spec)
        profile, requirements = get_run_profile_and_requirements_in_fleet(
            job=job,
            run_spec=run_spec,
            fleet_spec=fleet_spec,
        )
    except ValueError:
        backend_offers = []
    else:
        # Master job offers must be in the same cluster as existing instances.
        master_instance_provisioning_data = get_fleet_master_instance_provisioning_data(
            fleet_model=fleet_model,
            fleet_spec=fleet_spec,
        )
        # Handle multinode for old jobs that don't have requirements.multinode set.
        # TODO: Drop multinode param.
        multinode = requirements.multinode or is_multinode_job(job)
        create_instance_support = new_instances_in_fleet_require_create_instance_support(
            fleet_model, job_project_id=project.id
        )
        # Offers come from the fleet's project backends, which differ from
        # the run's project backends if the fleet is imported.
        if plan:
            backend_offers = await get_plan_offers_by_requirements(
                project=fleet_model.project,
                profile=profile,
                requirements=requirements,
                multinode=multinode,
                master_job_provisioning_data=master_instance_provisioning_data,
                volumes=volumes,
                privileged=job.job_spec.privileged,
                instance_mounts=check_run_spec_requires_instance_mounts(run_spec),
                create_instance_support=create_instance_support,
                max_offers=max_offers,
                full_offers=full_offers,
                unallocated_resources=unallocated_resources,
            )
        else:
            async with backends_cache.lease_project_backends(fleet_model.project) as backends:
                backends_with_offers = await get_offers_by_requirements(
                    backends=backends,
                    profile=profile,
                    requirements=requirements,
                    multinode=multinode,
                    master_job_provisioning_data=master_instance_provisioning_data,
                    volumes=volumes,
                    privileged=job.job_spec.privileged,
                    instance_mounts=check_run_spec_requires_instance_mounts(run_spec),
                    create_instance_support=create_instance_support,
                    max_offers=max_offers,
                    full_offers=full_offers,
                    unallocated_resources=unallocated_resources,
                )
            backend_offers = [offer for _, offer in backends_with_offers]
    return backend_offers


async def _get_pool_offers(
    session: AsyncSession,
    project: ProjectModel,
    run_spec: RunSpec,
    job: Job,
    volumes: Optional[list[list[Volume]]],
) -> list[tuple[InstanceModel, InstanceOfferWithAvailability]]:
    pool_offers: list[tuple[InstanceModel, InstanceOfferWithAvailability]] = []
    detaching_instances_ids = await get_instances_ids_with_detaching_volumes(session)
    pool_instances = await get_pool_instances(session, project)
    pool_instances = [i for i in pool_instances if i.id not in detaching_instances_ids]
    multinode = is_multinode_job(job)
    spot_fleet_ids = await get_spot_fleet_ids(session, project.id)
    shared_instances_with_offers = get_shared_instances_with_offers(
        instances=pool_instances,
        profile=run_spec.merged_profile,
        requirements=job.job_spec.requirements,
        volumes=volumes,
        multinode=multinode,
        spot_fleet_ids=spot_fleet_ids,
    )
    for offer in shared_instances_with_offers:
        pool_offers.append(offer)

    nonshared_instances = filter_instances(
        instances=pool_instances,
        profile=run_spec.merged_profile,
        requirements=job.job_spec.requirements,
        multinode=multinode,
        volumes=volumes,
        shared=False,
        spot_fleet_ids=spot_fleet_ids,
    )
    nonshared_instances_with_offers = _get_offers_from_instances(
        nonshared_instances, spot_fleet_ids
    )
    pool_offers.extend(nonshared_instances_with_offers)
    pool_offers.sort(key=lambda o: o[1].price)
    return pool_offers


async def get_non_fleet_offers(
    session: AsyncSession,
    project: ProjectModel,
    run_spec: RunSpec,
    job: Job,
    volumes: Optional[list[list[Volume]]] = None,
    skip_backend_offers: bool = False,
    full_offers: bool = False,
    unallocated_resources: bool = False,
) -> tuple[
    list[tuple[InstanceModel, InstanceOfferWithAvailability]],
    Sequence[InstanceOfferWithAvailability],
]:
    """
    Returns instance and backend offers for job irrespective of fleets or instances,
    i.e. all pool instances and project backends matching the spec.
    """
    instance_offers = await _get_pool_offers(
        session=session,
        project=project,
        run_spec=run_spec,
        job=job,
        volumes=volumes,
    )
    backend_offers: Sequence[InstanceOfferWithAvailability]
    if skip_backend_offers:
        backend_offers = []
    else:
        backend_offers = await get_plan_offers_by_requirements(
            project=project,
            profile=run_spec.merged_profile,
            requirements=job.job_spec.requirements,
            multinode=is_multinode_job(job),
            volumes=volumes,
            privileged=job.job_spec.privileged,
            instance_mounts=check_run_spec_requires_instance_mounts(run_spec),
            full_offers=full_offers,
            unallocated_resources=unallocated_resources,
        )
    return instance_offers, backend_offers


async def get_backend_offers_in_run_candidate_fleets(
    session: AsyncSession,
    project: ProjectModel,
    run_spec: RunSpec,
    job: Job,
    volumes: Optional[list[list[Volume]]],
    max_offers_per_fleet: Optional[int] = None,
    full_offers: bool = False,
    unallocated_resources: bool = False,
) -> list[InstanceOfferWithAvailability]:
    """
    Returns backend offers across the run's selected candidate fleets.

    Helper of `get_offers_in_run_candidate_fleets()` that collects the backend part of its offers.
    It resolves the selected fleets from `run_spec`, requests backend offers in each fleet,
    merges them, and deduplicates identical backend offers across fleets.
    """
    if run_spec.merged_profile.instances is not None:
        return []

    candidate_fleet_models = await _select_candidate_fleet_models(
        session=session,
        project=project,
        run_model=None,
        run_spec=run_spec,
    )
    seen_offer_identities = set()
    offers: list[InstanceOfferWithAvailability] = []
    for candidate_fleet_model in candidate_fleet_models:
        offers_from_fleet = []
        for offer in await _get_backend_offers_in_fleet(
            project=project,
            fleet_model=candidate_fleet_model,
            run_spec=run_spec,
            job=job,
            volumes=volumes,
            max_offers=max_offers_per_fleet,
            full_offers=full_offers,
            unallocated_resources=unallocated_resources,
            plan=True,
        ):
            offer_identity = _get_backend_offer_identity(offer)
            if offer_identity not in seen_offer_identities:
                offers_from_fleet.append(offer)
                seen_offer_identities.add(offer_identity)
        offers = list(heapq.merge(offers, offers_from_fleet, key=lambda o: o.price))
    return offers


async def get_offers_in_run_candidate_fleets(
    session: AsyncSession,
    project: ProjectModel,
    run_spec: RunSpec,
    job: Job,
    volumes: Optional[list[list[Volume]]] = None,
    skip_backend_offers: bool = False,
    full_offers: bool = False,
    unallocated_resources: bool = False,
) -> tuple[
    list[tuple[InstanceModel, InstanceOfferWithAvailability]],
    list[InstanceOfferWithAvailability],
]:
    """
    Returns existing-instance and backend offers across the run's candidate fleets.

    Used by `dstack offer --fleet ...` (with or without `--group-by`). Unlike normal
    `dstack apply`, it does not choose a single best fleet. Instead, it gathers existing-instance
    and backend offers from each selected fleet, keeps existing instances as separate reusable
    options, and deduplicates identical backend offers across fleets.
    """
    candidate_fleet_models = await _select_candidate_fleet_models(
        session=session,
        project=project,
        run_model=None,
        run_spec=run_spec,
        include_marketplace_fleets=True,
    )
    spot_fleet_ids = await get_spot_fleet_ids(session, project.id)
    instance_offers: list[tuple[InstanceModel, InstanceOfferWithAvailability]] = []
    for candidate_fleet_model in candidate_fleet_models:
        instance_offers.extend(
            get_instance_offers_in_fleet(
                fleet_model=candidate_fleet_model,
                run_spec=run_spec,
                job=job,
                volumes=volumes,
                exclude_not_available=False,
                spot_fleet_ids=spot_fleet_ids,
            )
        )
    instance_offers.sort(key=lambda offer: offer[1].price or 0)

    backend_offers: list[InstanceOfferWithAvailability]
    if skip_backend_offers:
        backend_offers = []
    else:
        # TODO: Intentionally pass `max_offers_per_fleet=None` here. `dstack offer --fleet ...`
        # is expected to return the exact `total_offers`, so capping backend offers per selected
        # fleet would make that total approximate. We already deduplicate identical backend offers
        # while merging selected fleets via `_get_backend_offer_identity()`. Revisit adding a cap
        # only if this path causes real performance or memory problems.
        backend_offers = await get_backend_offers_in_run_candidate_fleets(
            session=session,
            project=project,
            run_spec=run_spec,
            job=job,
            volumes=volumes,
            max_offers_per_fleet=None,
            full_offers=full_offers,
            unallocated_resources=unallocated_resources,
        )
    return instance_offers, backend_offers


def _get_backend_offer_identity(offer: InstanceOfferWithAvailability) -> Hashable:
    """
    Returns a hashable identity for a backend offer using the full offer payload.

    Needed to deduplicate identical backend offers when merging offers from multiple fleets for
    `dstack offer --fleet ...`.
    """
    return _freeze_offer_identity_value(offer.model_dump())


def _freeze_offer_identity_value(value: object) -> Hashable:
    """Converts nested offer payload values into a deterministic hashable form."""
    if isinstance(value, Mapping):
        return tuple(
            sorted(
                (
                    (
                        _freeze_offer_identity_value(key),
                        _freeze_offer_identity_value(nested_value),
                    )
                    for key, nested_value in value.items()
                ),
                key=repr,
            )
        )
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (list, tuple)):
        return tuple(_freeze_offer_identity_value(item) for item in value)
    if isinstance(value, (set, frozenset)):
        return tuple(sorted((_freeze_offer_identity_value(item) for item in value), key=repr))
    if not isinstance(value, Hashable):
        raise TypeError(f"Unsupported backend offer identity value: {type(value)!r}")
    return value


def _get_job_plan(
    instance_offers: list[tuple[InstanceModel, InstanceOfferWithAvailability]],
    backend_offers: Sequence[InstanceOfferWithAvailability],
    job: Job,
    max_offers: Optional[int],
    reverse_offers: bool = False,
    interrupts_jobs: bool = False,
) -> JobPlan:
    job_offers: list[InstanceOfferWithAvailability] = []
    job_offers.extend(offer for _, offer in instance_offers)
    job_offers.extend(backend_offers)
    if reverse_offers:
        job_offers.sort(key=lambda offer: (not offer.availability.is_available(), -offer.price))
    else:
        job_offers.sort(key=lambda offer: not offer.availability.is_available())
    remove_job_spec_sensitive_info(job.job_spec)
    return JobPlan(
        job_spec=job.job_spec,
        offers=job_offers[: (max_offers or _DEFAULT_MAX_OFFERS)],
        total_offers=len(job_offers),
        max_price=max((offer.get_price_range()[1] for offer in job_offers), default=None),
        interrupts_jobs=interrupts_jobs,
    )


def _get_offers_from_instances(
    instances: list[InstanceModel],
    spot_fleet_ids: Container[uuid.UUID],
    instance_data_cache: Optional[InstanceDataCache] = None,
) -> list[tuple[InstanceModel, InstanceOfferWithAvailability]]:
    instances_with_offers = []
    for instance in instances:
        # The cached offer is shared, and the availability is set on this one.
        offer = common_utils.get_or_error(
            get_effective_offer_for_project(instance, instance_data_cache, spot_fleet_ids)
        ).model_copy()
        offer.availability = InstanceAvailability.BUSY
        if instance.status == InstanceStatus.IDLE:
            offer.availability = InstanceAvailability.IDLE
        instances_with_offers.append((instance, offer))
    return instances_with_offers


def _get_min_instance_offer_price(
    instance_offers: list[tuple[InstanceModel, InstanceOfferWithAvailability]],
) -> float:
    min_offer_price = math.inf
    if len(instance_offers) > 0:
        min_offer_price = instance_offers[0][1].price
    return min_offer_price


def _get_min_backend_offer_price(backend_offers: Sequence[InstanceOfferWithAvailability]) -> float:
    min_offer_price = math.inf
    if len(backend_offers) > 0:
        min_offer_price = backend_offers[0].price
    return min_offer_price


def _exclude_non_available_instance_offers(
    instance_offers: list[tuple[InstanceModel, InstanceOfferWithAvailability]],
) -> list[tuple[InstanceModel, InstanceOfferWithAvailability]]:
    return [
        (instance, offer)
        for instance, offer in instance_offers
        if offer.availability.is_available()
    ]


def _exclude_non_available_backend_offers(
    backend_offers: Sequence[InstanceOfferWithAvailability],
) -> list[InstanceOfferWithAvailability]:
    return [offer for offer in backend_offers if offer.availability.is_available()]
