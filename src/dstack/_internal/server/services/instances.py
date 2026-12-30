import operator
import uuid
from collections.abc import Container, Iterable
from datetime import datetime
from typing import Dict, List, Literal, Optional, Sequence, Union

from sqlalchemy import and_, exists, false, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import contains_eager, joinedload, load_only

from dstack._internal.core.backends.base.offers import OfferMatcher
from dstack._internal.core.backends.features import BACKENDS_WITH_MULTINODE_SUPPORT
from dstack._internal.core.errors import ResourceNotExistsError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.backends.orphans import OwnerType
from dstack._internal.core.models.common import EntityReference, validate_json_extra_ignore
from dstack._internal.core.models.envs import Env
from dstack._internal.core.models.health import HealthCheck, HealthEvent, HealthStatus
from dstack._internal.core.models.instances import (
    Instance,
    InstanceAvailability,
    InstanceConfiguration,
    InstanceOfferWithAvailability,
    InstanceStatus,
    InstanceTerminationReason,
    InstanceType,
    InstanceUser,
    RemoteConnectionInfo,
    Resources,
    SSHConnectionParams,
    SSHKey,
)
from dstack._internal.core.models.profiles import (
    DEFAULT_FLEET_TERMINATION_IDLE_TIME,
    FleetInstanceSelector,
    InstanceHostnameSelector,
    InstanceNameSelector,
    InstanceSelector,
    Profile,
    TerminationPolicy,
)
from dstack._internal.core.models.runs import JobProvisioningData, Requirements
from dstack._internal.core.models.users import GlobalRole
from dstack._internal.core.models.volumes import Volume, VolumeConfigurationWithRegion
from dstack._internal.core.services.profiles import get_termination
from dstack._internal.server import settings as server_settings
from dstack._internal.server.models import (
    ExportedFleetModel,
    FleetModel,
    ImportModel,
    InstanceHealthCheckModel,
    InstanceModel,
    JobModel,
    MemberModel,
    ProjectModel,
    RunModel,
    UserModel,
)
from dstack._internal.server.schemas.health.dcgm import DCGMHealthResponse
from dstack._internal.server.schemas.runner import InstanceHealthResponse, TaskStatus
from dstack._internal.server.services import events
from dstack._internal.server.services.logging import fmt
from dstack._internal.server.services.offers import generate_shared_offer
from dstack._internal.server.services.orphan_cleanup import issue_provider_ref
from dstack._internal.server.services.projects import list_user_project_models
from dstack._internal.server.services.runner.client import ShimClient
from dstack._internal.utils import common as common_utils
from dstack._internal.utils.common import get_or_error
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


def switch_instance_status(
    session: AsyncSession,
    instance_model: InstanceModel,
    new_status: InstanceStatus,
    actor: events.AnyActor = events.SystemActor(),
):
    """
    Switch instance status.

    **Usage notes**:

    - When switching to `TERMINATING` or `TERMINATED`,
      `instance_model.termination_reason` must be set

    - When `instance_model.termination_reason` is set to `ERROR`,
      the error must be further explained in `instance_model.termination_reason_message`
    """

    old_status = instance_model.status
    if old_status == new_status:
        return
    instance_model.status = new_status
    emit_instance_status_change_event(
        session=session,
        instance_model=instance_model,
        old_status=old_status,
        new_status=new_status,
        termination_reason=instance_model.termination_reason,
        termination_reason_message=instance_model.termination_reason_message,
        actor=actor,
    )


def emit_instance_status_change_event(
    session: AsyncSession,
    instance_model: InstanceModel,
    old_status: InstanceStatus,
    new_status: InstanceStatus,
    termination_reason: Optional[InstanceTerminationReason],
    termination_reason_message: Optional[str],
    actor: events.AnyActor = events.SystemActor(),
) -> None:
    if old_status == new_status:
        return
    msg = get_instance_status_change_message(
        old_status=old_status,
        new_status=new_status,
        termination_reason=termination_reason,
        termination_reason_message=termination_reason_message,
    )
    events.emit(session, msg, actor=actor, targets=[events.Target.from_model(instance_model)])


def get_instance_status_change_message(
    old_status: InstanceStatus,
    new_status: InstanceStatus,
    termination_reason: Optional[InstanceTerminationReason],
    termination_reason_message: Optional[str],
) -> str:
    msg = f"Instance status changed {old_status.upper()} -> {new_status.upper()}"
    if (
        new_status == InstanceStatus.TERMINATING
        or new_status == InstanceStatus.TERMINATED
        and old_status != InstanceStatus.TERMINATING
    ):
        if termination_reason is None:
            raise ValueError(
                f"termination_reason must be set when switching to {new_status.upper()} status"
            )
        if (
            termination_reason == InstanceTerminationReason.ERROR
            and not termination_reason_message
        ):
            raise ValueError(
                "termination_reason_message must be set when termination_reason is ERROR"
            )
        msg += f". Termination reason: {termination_reason.upper()}"
        if termination_reason_message:
            msg += f" ({termination_reason_message})"
    return msg


def format_instance_blocks_for_event(instance_model: InstanceModel) -> str:
    return f"{instance_model.busy_blocks}/{instance_model.total_blocks} busy"


async def get_instance_health_checks(
    session: AsyncSession,
    project: ProjectModel,
    fleet_name: str,
    instance_num: int,
    after: Optional[datetime] = None,
    before: Optional[datetime] = None,
    limit: Optional[int] = None,
) -> list[HealthCheck]:
    """
    Returns instance health checks ordered from the latest to the earliest.

    Expected usage:
        * limit=100 — get the latest 100 checks
        * after=<now - 1 hour> — get checks for the last hour
        * before=<earliest timestamp from the last batch>, limit=100 ­— paginate back in history
    """
    res = await session.execute(
        select(InstanceModel)
        .join(FleetModel)
        .where(
            ~InstanceModel.deleted,
            InstanceModel.project_id == project.id,
            InstanceModel.instance_num == instance_num,
            FleetModel.name == fleet_name,
        )
        .options(load_only(InstanceModel.id))
    )
    instance = res.scalar_one_or_none()
    if instance is None:
        raise ResourceNotExistsError()

    stmt = (
        select(InstanceHealthCheckModel)
        .where(InstanceHealthCheckModel.instance_id == instance.id)
        .order_by(InstanceHealthCheckModel.collected_at.desc())
    )
    if after is not None:
        stmt = stmt.where(InstanceHealthCheckModel.collected_at > after)
    if before is not None:
        stmt = stmt.where(InstanceHealthCheckModel.collected_at < before)
    if limit is not None:
        stmt = stmt.limit(limit)
    health_checks: list[HealthCheck] = []
    res = await session.execute(stmt)
    for health_check_model in res.scalars():
        health_check = instance_health_check_model_to_health_check(health_check_model)
        health_checks.append(health_check)
    return health_checks


async def get_instance(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    instance_id: uuid.UUID,
) -> Optional[Instance]:
    res = await session.execute(
        select(InstanceModel)
        .where(
            InstanceModel.id == instance_id,
            InstanceModel.project_id == project.id,
        )
        .options(
            joinedload(InstanceModel.fleet).load_only(FleetModel.name),
            joinedload(InstanceModel.project).load_only(ProjectModel.name),
        )
    )
    instance_model = res.scalar_one_or_none()
    if instance_model is None:
        return None
    instance = instance_model_to_instance(instance_model)
    await set_instances_users(session=session, user=user, instances=[instance])
    if user.global_role != GlobalRole.ADMIN:
        projects = await list_user_project_models(session=session, user=user, only_names=True)
        await set_instances_spot(session=session, projects=projects, instances=[instance])
    return instance


async def set_instances_users(
    session: AsyncSession,
    user: UserModel,
    instances: Iterable[Instance],
) -> None:
    """
    Sets `Instance.users`. Global admins and members of the instance's project see all the users.
    Members of a project that imports the fleet see only the users whose runs belong to their
    projects.
    """
    instances_by_id = {i.id: i for i in instances}
    if not instances_by_id:
        return
    stmt = (
        select(InstanceModel.id, ProjectModel.name, UserModel.name)
        .select_from(JobModel)
        .join(JobModel.instance)
        .join(JobModel.run)
        .join(RunModel.project)
        .join(RunModel.user)
        .where(JobModel.instance_id.in_(instances_by_id))
        .distinct()
        .order_by(ProjectModel.name, UserModel.name)
    )
    if user.global_role != GlobalRole.ADMIN:
        stmt = stmt.where(
            exists().where(
                MemberModel.user_id == user.id,
                MemberModel.project_id.in_([InstanceModel.project_id, RunModel.project_id]),
            )
        )
    res = await session.execute(stmt)
    for instance_id, project_name, username in res.all():
        instances_by_id[instance_id].users.append(
            InstanceUser(project_name=project_name, user=username)
        )


async def set_instances_spot(
    session: AsyncSession,
    projects: Iterable[ProjectModel],
    instances: Iterable[Instance],
) -> None:
    """
    Sets `spot` of the instances that the projects import with a `spot` policy.
    The projects' own instances don't change, even if another of the projects imports them.
    """
    project_ids_by_name = {p.name: p.id for p in projects}
    imported_instances = [i for i in instances if i.project_name not in project_ids_by_name]
    if not imported_instances:
        return
    project_id_to_fleet_ids = await get_projects_spot_fleet_ids(
        session, project_ids_by_name.values()
    )
    spot_fleet_ids = set().union(*project_id_to_fleet_ids.values())
    for instance in imported_instances:
        if instance.fleet_id in spot_fleet_ids and instance.instance_type is not None:
            instance.instance_type.resources.spot = True


def instance_model_to_instance(instance_model: InstanceModel) -> Instance:
    instance = Instance(
        id=instance_model.id,
        project_name=instance_model.project.name,
        name=instance_model.name,
        fleet_id=instance_model.fleet_id,
        fleet_name=instance_model.fleet.name if instance_model.fleet else None,
        instance_num=instance_model.instance_num,
        status=instance_model.status,
        unreachable=instance_model.unreachable,
        drain=instance_model.drain,
        health_status=instance_model.health,
        termination_reason=(
            instance_model.termination_reason.value if instance_model.termination_reason else None
        ),
        termination_reason_message=instance_model.termination_reason_message,
        created=instance_model.created_at,
        finished_at=instance_model.finished_at,
        total_blocks=instance_model.total_blocks,
        busy_blocks=instance_model.busy_blocks,
    )

    offer = get_instance_effective_offer(instance_model)
    if offer is not None:
        instance.backend = offer.backend
        instance.region = offer.region
        instance.price = offer.price

    jpd = get_instance_provisioning_data(instance_model)
    if jpd is not None:
        instance.instance_type = jpd.instance_type
        instance.hostname = jpd.hostname
        instance.availability_zone = jpd.availability_zone
        instance.gpu_driver = jpd.gpu_driver

    return instance


def instance_health_check_model_to_health_check(model: InstanceHealthCheckModel) -> HealthCheck:
    collected_at = model.collected_at
    status = HealthStatus.HEALTHY
    events: list[HealthEvent] = []
    instance_health_response = get_instance_health_response(model)
    if (dcgm := instance_health_response.dcgm) is not None:
        dcgm_health_check = dcgm_health_response_to_health_check(dcgm, collected_at)
        status = dcgm_health_check.status
        events.extend(dcgm_health_check.events)
    events.sort(key=operator.attrgetter("timestamp"), reverse=True)
    return HealthCheck(
        collected_at=collected_at,
        status=status,
        events=events,
    )


def dcgm_health_response_to_health_check(
    response: DCGMHealthResponse, collected_at: datetime
) -> HealthCheck:
    events: list[HealthEvent] = []
    for incident in response.incidents:
        events.append(
            HealthEvent(
                timestamp=collected_at,
                status=incident.health.to_health_status(),
                message=incident.error_message,
            )
        )
    return HealthCheck(
        collected_at=collected_at,
        status=response.overall_health.to_health_status(),
        events=events,
    )


def get_instance_health_response(
    instance_health_check_model: InstanceHealthCheckModel,
) -> InstanceHealthResponse:
    return validate_json_extra_ignore(InstanceHealthResponse, instance_health_check_model.response)


def get_instance_provisioning_data(instance_model: InstanceModel) -> Optional[JobProvisioningData]:
    if instance_model.job_provisioning_data is None:
        return None
    return validate_json_extra_ignore(JobProvisioningData, instance_model.job_provisioning_data)


def get_instance_offer(instance_model: InstanceModel) -> Optional[InstanceOfferWithAvailability]:
    """
    Returns the offer the instance was provisioned from. Use `get_instance_effective_offer()`
    unless the offer itself matters, e.g., to check if the instance would be provisioned again.
    """
    if instance_model.offer is None:
        return None
    return validate_json_extra_ignore(
        InstanceOfferWithAvailability, get_or_error(instance_model.offer)
    )


def get_instance_effective_offer(
    instance_model: InstanceModel,
) -> Optional[InstanceOfferWithAvailability]:
    """
    Returns the offer the instance was provisioned from, updated with the instance's provisioning
    data. The backend may provision something other than the offer, e.g., Kubernetes may run
    the pod on another node, and Runpod may give the pod more vCPUs and memory.
    """
    offer = get_instance_offer(instance_model)
    if offer is None:
        return None
    jpd = get_instance_provisioning_data(instance_model)
    if jpd is None:
        return offer
    # `backend` is kept: for instances provisioned via the `dstack` backend, `jpd.backend` is
    # `dstack`, while the offer has the base backend.
    offer.instance = jpd.instance_type
    offer.region = jpd.region
    offer.price = jpd.price
    if jpd.availability_zone is not None:
        offer.availability_zones = [jpd.availability_zone]
    return offer


class InstanceDataCache:
    """
    Parses the provisioning data and the effective offer of an instance once. Pass it to
    the functions that take `instance_data_cache` when the same instances are matched
    many times. The instances must not change while the cache is in use.
    The returned objects are shared between calls and must not be changed.
    The offers that these functions return share nested objects with the cache and with
    each other, so only their own fields may be set.
    """

    def __init__(self) -> None:
        self._provisioning_data: dict[uuid.UUID, Optional[JobProvisioningData]] = {}
        self._effective_offers: dict[uuid.UUID, Optional[InstanceOfferWithAvailability]] = {}

    def get_provisioning_data(
        self, instance_model: InstanceModel
    ) -> Optional[JobProvisioningData]:
        if instance_model.id not in self._provisioning_data:
            self._provisioning_data[instance_model.id] = get_instance_provisioning_data(
                instance_model
            )
        return self._provisioning_data[instance_model.id]

    def get_effective_offer(
        self, instance_model: InstanceModel
    ) -> Optional[InstanceOfferWithAvailability]:
        if instance_model.id not in self._effective_offers:
            self._effective_offers[instance_model.id] = get_instance_effective_offer(
                instance_model
            )
        return self._effective_offers[instance_model.id]


def get_effective_offer_for_project(
    instance_model: InstanceModel,
    instance_data_cache: Optional[InstanceDataCache],
    spot_fleet_ids: Container[uuid.UUID],
) -> Optional[InstanceOfferWithAvailability]:
    """
    Returns the effective offer as the project of `spot_fleet_ids` sees it: the instances
    of these fleets are spot. See `get_spot_fleet_ids()`.
    """
    if instance_data_cache is None:
        offer = get_instance_effective_offer(instance_model)
    else:
        offer = instance_data_cache.get_effective_offer(instance_model)
    fleet_id = instance_model.fleet_id
    if offer is None or fleet_id is None or fleet_id not in spot_fleet_ids:
        return offer
    # The cached offer is shared, so the copy is changed.
    resources = offer.instance.resources.model_copy(update={"spot": True})
    instance_type = offer.instance.model_copy(update={"resources": resources})
    return offer.model_copy(update={"instance": instance_type})


async def get_spot_fleet_ids(session: AsyncSession, project_id: uuid.UUID) -> set[uuid.UUID]:
    """
    Returns the fleets that the project imports with a `spot` policy. Their instances are
    spot for this project only, so this is not stored in the instances.
    """
    return (await get_projects_spot_fleet_ids(session, [project_id]))[project_id]


async def get_projects_spot_fleet_ids(
    session: AsyncSession, project_ids: Iterable[uuid.UUID]
) -> dict[uuid.UUID, set[uuid.UUID]]:
    """
    Returns the same as `get_spot_fleet_ids()` for each of the projects.
    """
    res = await session.execute(
        select(ImportModel.project_id, ExportedFleetModel.fleet_id)
        .join(ExportedFleetModel, ExportedFleetModel.export_id == ImportModel.export_id)
        .where(ImportModel.project_id.in_(project_ids), ExportedFleetModel.spot == True)
    )
    project_id_to_fleet_ids: dict[uuid.UUID, set[uuid.UUID]] = {i: set() for i in project_ids}
    for project_id, fleet_id in res.all():
        project_id_to_fleet_ids[project_id].add(fleet_id)
    return project_id_to_fleet_ids


def get_instance_configuration(instance_model: InstanceModel) -> InstanceConfiguration:
    return validate_json_extra_ignore(
        InstanceConfiguration, get_or_error(instance_model.instance_configuration)
    )


def get_instance_profile(instance_model: InstanceModel) -> Profile:
    return validate_json_extra_ignore(Profile, get_or_error(instance_model.profile))


def get_instance_requirements(instance_model: InstanceModel) -> Requirements:
    return validate_json_extra_ignore(Requirements, get_or_error(instance_model.requirements))


def is_ssh_instance(instance_model: InstanceModel) -> bool:
    return instance_model.remote_connection_info is not None


def is_placeholder_instance(instance_model: InstanceModel) -> bool:
    """A PENDING instance with `provisioning_job_id` set is a placeholder
    reserved by `JobSubmittedPipeline` during assignment and awaiting cloud
    provisioning. It reserves an `instance_num` and a `nodes.max` slot but
    has no backend, offer, or provisioning data until it is promoted.
    `InstancePipeline` ignores placeholders; only `JobSubmittedPipeline` and
    `JobTerminatingPipeline` act on them.
    """
    return (
        instance_model.status == InstanceStatus.PENDING
        and instance_model.provisioning_job_id is not None
    )


def filter_non_placeholder_instances(instance_models: list[InstanceModel]) -> list[InstanceModel]:
    return [i for i in instance_models if not is_placeholder_instance(i)]


def get_instance_remote_connection_info(
    instance_model: InstanceModel,
) -> Optional[RemoteConnectionInfo]:
    if instance_model.remote_connection_info is None:
        return None
    return validate_json_extra_ignore(RemoteConnectionInfo, instance_model.remote_connection_info)


def get_instance_ssh_private_keys(instance_model: InstanceModel) -> tuple[str, Optional[str]]:
    """
    Returns a pair of SSH private keys: host key and optional proxy jump key.
    """
    host_private_key = instance_model.project.ssh_private_key
    rci = get_instance_remote_connection_info(instance_model)
    if rci is None:
        # Cloud instance
        return host_private_key, None
    # SSH instance
    if rci.ssh_proxy is None:
        return host_private_key, None
    if rci.ssh_proxy_keys is None:
        # Inconsistent RemoteConnectionInfo structure - proxy without keys
        raise ValueError("Missing instance SSH proxy private keys")
    proxy_private_keys = [key.private for key in rci.ssh_proxy_keys if key.private is not None]
    if not proxy_private_keys:
        raise ValueError("No instance SSH proxy private key found")
    return host_private_key, proxy_private_keys[0]


async def select_instances_by_selectors(
    session: AsyncSession,
    project: ProjectModel,
    selectors: Sequence[InstanceSelector],
    *,
    fleets: Optional[Sequence[Union[EntityReference, str]]] = None,
    detaching_instance_ids: Optional[Sequence[uuid.UUID]] = None,
    fleet_id: Optional[uuid.UUID] = None,
    instance_ids: Optional[Sequence[uuid.UUID]] = None,
    lock_instances: bool = False,
    include_marketplace_fleets: bool = False,
) -> list[InstanceModel]:
    if instance_ids is not None and len(instance_ids) == 0:
        return []
    is_instance_imported_subquery = exists().where(
        ImportModel.project_id == project.id,
        ImportModel.export_id == ExportedFleetModel.export_id,
        ExportedFleetModel.fleet_id == InstanceModel.fleet_id,
    )
    if not include_marketplace_fleets:
        is_instance_imported_subquery = is_instance_imported_subquery.where(
            ExportedFleetModel.marketplace == False
        )
    filters = [
        or_(
            InstanceModel.project_id == project.id,
            is_instance_imported_subquery,
        ),
        FleetModel.deleted == False,
        InstanceModel.deleted == False,
    ]
    if detaching_instance_ids is not None:
        filters.append(InstanceModel.id.not_in(detaching_instance_ids))
    if fleet_id is not None:
        filters.append(InstanceModel.fleet_id == fleet_id)
    if instance_ids is not None:
        filters.append(InstanceModel.id.in_(instance_ids))
    if fleets is not None:
        filters.append(
            or_(
                *[
                    _get_fleet_reference_condition(project, EntityReference.parse(fleet))
                    for fleet in fleets
                ]
            )
        )
    selector_conditions = _get_instance_selector_conditions(project, selectors)
    if selector_conditions:
        filters.append(or_(*selector_conditions))

    stmt = (
        select(InstanceModel)
        .join(InstanceModel.fleet)
        .join(FleetModel.project)
        .where(*filters)
        .options(
            contains_eager(InstanceModel.fleet)
            .load_only(FleetModel.id, FleetModel.name, FleetModel.project_id, FleetModel.spec)
            .contains_eager(FleetModel.project)
            .load_only(ProjectModel.name)
        )
    )
    if lock_instances:
        # Instances may already be loaded in the session. Refresh them, so that the caller does not
        # overwrite concurrent changes (e.g. `busy_blocks`) based on values read before locking.
        stmt = stmt.execution_options(populate_existing=True)
        stmt = stmt.where(InstanceModel.lock_expires_at.is_(None))
        stmt = stmt.order_by(InstanceModel.id).with_for_update(
            skip_locked=True, key_share=True, of=InstanceModel
        )
    res = await session.execute(stmt)
    instances = list(res.unique().scalars().all())
    return [
        instance
        for instance in instances
        if instance_matches_selectors(instance, selectors, project=project)
    ]


def instance_matches_selectors(
    instance: InstanceModel,
    selectors: Sequence[InstanceSelector],
    *,
    project: ProjectModel,
) -> bool:
    return any(
        instance_matches_selector(instance, selector, project=project) for selector in selectors
    )


def instance_matches_selector(
    instance: InstanceModel,
    selector: InstanceSelector,
    *,
    project: ProjectModel,
) -> bool:
    if isinstance(selector, InstanceNameSelector):
        return instance.name == selector.name
    if isinstance(selector, InstanceHostnameSelector):
        return instance_matches_hostname_selector(instance, selector)
    if isinstance(selector, FleetInstanceSelector):
        return _instance_matches_fleet_instance_selector(instance, selector, project=project)
    return False


def instance_matches_hostname_selector(
    instance: InstanceModel, selector: InstanceHostnameSelector
) -> bool:
    candidates = set()
    jpd = get_instance_provisioning_data(instance)
    if jpd is not None:
        if jpd.hostname is not None:
            candidates.add(jpd.hostname.lower())
        if jpd.internal_ip is not None:
            candidates.add(jpd.internal_ip.lower())
    rci = get_instance_remote_connection_info(instance)
    if rci is not None:
        candidates.add(rci.host.lower())
    return selector.hostname.lower() in candidates


def _instance_matches_fleet_instance_selector(
    instance: InstanceModel,
    selector: FleetInstanceSelector,
    *,
    project: ProjectModel,
) -> bool:
    fleet = instance.fleet
    if fleet is None:
        return False
    if fleet.name != selector.fleet.name:
        return False
    if instance.instance_num != selector.instance:
        return False
    if selector.fleet.project is None:
        return fleet.project_id == project.id
    return fleet.project.name == selector.fleet.project


def _get_instance_selector_conditions(
    project: ProjectModel,
    selectors: Sequence[InstanceSelector],
) -> list:
    conditions = []
    for selector in selectors:
        if isinstance(selector, InstanceNameSelector):
            conditions.append(InstanceModel.name == selector.name)
        elif isinstance(selector, InstanceHostnameSelector):
            conditions.append(_get_hostname_selector_condition(selector))
        elif isinstance(selector, FleetInstanceSelector):
            conditions.append(
                and_(
                    _get_fleet_reference_condition(project, selector.fleet),
                    InstanceModel.instance_num == selector.instance,
                )
            )
    return conditions


def _get_fleet_reference_condition(project: ProjectModel, ref: EntityReference):
    if ref.project is None:
        return and_(
            FleetModel.name == ref.name,
            FleetModel.project_id == project.id,
        )
    return and_(
        FleetModel.name == ref.name,
        ProjectModel.name == ref.project,
    )


def _get_hostname_selector_condition(selector: InstanceHostnameSelector):
    # This is only a DB prefilter. `instance_matches_selector` parses these JSON columns
    # and performs the exact hostname/internal IP comparison in memory.
    return or_(
        InstanceModel.job_provisioning_data.icontains(selector.hostname, autoescape=True),
        InstanceModel.remote_connection_info.icontains(selector.hostname, autoescape=True),
    )


def instance_matches_constraints(
    instance: InstanceModel,
    *,
    backend_types: Optional[List[BackendType]] = None,
    regions: Optional[List[str]] = None,
    instance_types: Optional[List[str]] = None,
    zones: Optional[List[str]] = None,
    max_price: Optional[float] = None,
    offer_matcher: Optional[OfferMatcher] = None,
    instance_data_cache: Optional[InstanceDataCache] = None,
    spot_fleet_ids: Container[uuid.UUID] = (),
) -> bool:
    """
    Checks if the instance matches the given constraints as provisioned: the constraints are
    checked against the instance's provisioning data, and `offer_matcher` is matched against
    the effective offer (see `get_effective_offer_for_project()`). To check the offer the instance
    was provisioned from, match it with `get_instance_offer()` instead of passing `offer_matcher`.

    `max_price` is checked against the instance's price limit (`JobProvisioningData.max_price`),
    not against its price.
    """
    jpd = _get_provisioning_data(instance, instance_data_cache)
    if jpd is not None:
        if backend_types is not None and jpd.get_base_backend() not in backend_types:
            return False
        if regions is not None and jpd.region.lower() not in [r.lower() for r in regions]:
            return False
        if instance_types is not None and jpd.instance_type.name.lower() not in [
            i.lower() for i in instance_types
        ]:
            return False
        if (
            jpd.availability_zone is not None
            and zones is not None
            and jpd.availability_zone.lower() not in [z.lower() for z in zones]
        ):
            return False
        # TODO: The price of a spot instance without a limit can grow above `max_price`
        if max_price is not None and jpd.max_price is not None and jpd.max_price > max_price:
            return False

    if offer_matcher is not None:
        offer = get_effective_offer_for_project(instance, instance_data_cache, spot_fleet_ids)
        if offer is None:
            return False
        if not offer_matcher.matches(offer):
            return False

    return True


def filter_instances(
    instances: List[InstanceModel],
    profile: Profile,
    *,
    requirements: Optional[Requirements] = None,
    status: Optional[InstanceStatus] = None,
    multinode: bool = False,
    master_job_provisioning_data: Optional[JobProvisioningData] = None,
    volumes: Optional[List[List[Volume]]] = None,
    shared: bool = False,
    instance_data_cache: Optional[InstanceDataCache] = None,
    spot_fleet_ids: Container[uuid.UUID] = (),
) -> List[InstanceModel]:
    backend_types: Optional[list[BackendType]] = profile.backends
    regions: Optional[list[str]] = profile.regions
    zones: Optional[list[str]] = profile.availability_zones
    # (BackendType, region.lower() | None, availability_zone.lower() | None).
    # A None region matches any region; an empty string remains an exact region.
    volumes_locations: Optional[set[tuple[BackendType, Optional[str], Optional[str]]]] = None

    if volumes:
        volumes_locations = set()
        for volume in volumes[0]:
            volume_backend = volume.get_backend()
            volume_region = None
            if isinstance(volume.configuration, VolumeConfigurationWithRegion):
                volume_region = volume.get_region().lower()
            # If the volume has an AZ, it's added twice -- with and without an AZ.
            # When the instance location is checked against the available volumes locations (see
            # below) the instance with an AZ matches only the volume with the same AZ, while
            # the instance without an AZ matches any volume with the same region regardless of AZs.
            # This reflects the logic used before this stricter volumes_locations check was added.
            volumes_locations.add((volume_backend, volume_region, None))
            if (volume_zone := volume.get_availability_zone()) is not None:
                volumes_locations.add((volume_backend, volume_region, volume_zone.lower()))

    if multinode:
        if backend_types is None:
            backend_types = BACKENDS_WITH_MULTINODE_SUPPORT
        backend_types = [b for b in backend_types if b in BACKENDS_WITH_MULTINODE_SUPPORT]

    # For multi-node, restrict backend and region.
    # The default behavior is to provision all nodes in the same backend and region.
    if master_job_provisioning_data is not None:
        if backend_types is None:
            backend_types = [master_job_provisioning_data.get_base_backend()]
        backend_types = [
            b for b in backend_types if b == master_job_provisioning_data.get_base_backend()
        ]
        if regions is None:
            regions = [master_job_provisioning_data.region]
        regions = [r for r in regions if r == master_job_provisioning_data.region]

    instance_types = profile.instance_types
    offer_matcher = OfferMatcher(requirements) if requirements is not None else None

    filtered_instances: List[InstanceModel] = []
    for instance in instances:
        if instance.unreachable:
            continue
        if instance.drain:
            continue
        if instance.health.is_failure():
            continue
        if status is not None and instance.status != status:
            continue
        if instance.total_blocks is None:
            # Still provisioning, we don't know yet if it shared or not
            continue
        if (instance.total_blocks > 1) != shared:
            continue
        if not instance_matches_constraints(
            instance,
            backend_types=backend_types,
            regions=regions,
            instance_types=instance_types,
            zones=zones,
            max_price=profile.max_price,
            offer_matcher=offer_matcher,
            instance_data_cache=instance_data_cache,
            spot_fleet_ids=spot_fleet_ids,
        ):
            continue
        if volumes_locations is not None:
            jpd = _get_provisioning_data(instance, instance_data_cache)
            # instance_matches_constraints() also skips filtering if JPD is not set
            if jpd is not None:
                instance_backend = jpd.get_base_backend()
                instance_region = jpd.region.lower()
                instance_zone = jpd.availability_zone
                if instance_zone is not None:
                    instance_zone = instance_zone.lower()
                instance_location = (instance_backend, instance_region, instance_zone)
                regionless_location = (instance_backend, None, instance_zone)
                if (
                    instance_location not in volumes_locations
                    and regionless_location not in volumes_locations
                ):
                    continue
        filtered_instances.append(instance)
    return filtered_instances


def get_shared_instances_with_offers(
    instances: List[InstanceModel],
    profile: Profile,
    requirements: Requirements,
    *,
    spot_fleet_ids: Container[uuid.UUID],
    idle_only: bool = False,
    multinode: bool = False,
    volumes: Optional[List[List[Volume]]] = None,
    instance_data_cache: Optional[InstanceDataCache] = None,
) -> list[tuple[InstanceModel, InstanceOfferWithAvailability]]:
    instances_with_offers: list[tuple[InstanceModel, InstanceOfferWithAvailability]] = []
    offer_matcher = OfferMatcher(requirements)
    filtered_instances = filter_instances(
        instances=instances,
        profile=profile,
        multinode=multinode,
        volumes=volumes,
        shared=True,
        instance_data_cache=instance_data_cache,
    )
    for instance in filtered_instances:
        if idle_only and instance.status not in [InstanceStatus.IDLE, InstanceStatus.BUSY]:
            continue
        if multinode and instance.busy_blocks > 0:
            continue
        offer = get_effective_offer_for_project(instance, instance_data_cache, spot_fleet_ids)
        if offer is None:
            continue
        total_blocks = common_utils.get_or_error(instance.total_blocks)
        idle_blocks = total_blocks - instance.busy_blocks
        min_blocks = total_blocks if multinode else 1
        for blocks in range(min_blocks, total_blocks + 1):
            shared_offer = generate_shared_offer(offer, blocks, total_blocks)
            if offer_matcher.matches(shared_offer):
                if blocks <= idle_blocks:
                    shared_offer.availability = InstanceAvailability.IDLE
                else:
                    shared_offer.availability = InstanceAvailability.BUSY
                if shared_offer.availability == InstanceAvailability.IDLE or not idle_only:
                    instances_with_offers.append((instance, shared_offer))
                break
    return instances_with_offers


def _get_provisioning_data(
    instance_model: InstanceModel,
    instance_data_cache: Optional[InstanceDataCache],
) -> Optional[JobProvisioningData]:
    if instance_data_cache is None:
        return get_instance_provisioning_data(instance_model)
    return instance_data_cache.get_provisioning_data(instance_model)


async def get_pool_instances(
    session: AsyncSession,
    project: ProjectModel,
) -> List[InstanceModel]:
    res = await session.execute(
        select(InstanceModel)
        .where(
            or_(
                InstanceModel.project_id == project.id,
                exists().where(
                    ImportModel.project_id == project.id,
                    ImportModel.export_id == ExportedFleetModel.export_id,
                    ExportedFleetModel.fleet_id == InstanceModel.fleet_id,
                ),
            ),
            InstanceModel.deleted == False,
        )
        .options(joinedload(InstanceModel.fleet))
    )
    instance_models = list(res.unique().scalars().all())
    return instance_models


async def list_projects_instance_models(
    session: AsyncSession,
    projects: List[ProjectModel],
    fleet_ids: Optional[Iterable[uuid.UUID]],
    only_active: bool,
    include_imported: bool,
    prev_created_at: Optional[datetime],
    prev_id: Optional[uuid.UUID],
    limit: int,
    ascending: bool,
) -> List[InstanceModel]:
    project_ids = [p.id for p in projects]
    is_instance_imported_subquery = exists().where(
        ImportModel.project_id.in_(project_ids),
        ImportModel.export_id == ExportedFleetModel.export_id,
        ExportedFleetModel.fleet_id == InstanceModel.fleet_id,
    )
    filters: List = [
        or_(
            InstanceModel.project_id.in_(project_ids),
            is_instance_imported_subquery if include_imported else false(),
        )
    ]
    if fleet_ids is not None:
        filters.append(InstanceModel.fleet_id.in_(fleet_ids))
    if only_active:
        filters.extend(
            [
                InstanceModel.deleted == False,
                InstanceModel.status.in_([InstanceStatus.IDLE, InstanceStatus.BUSY]),
            ]
        )
    if prev_created_at is not None:
        if ascending:
            if prev_id is None:
                filters.append(InstanceModel.created_at > prev_created_at)
            else:
                # Redundant with the OR below, but unlike the OR it lets the database
                # start the index scan at the cursor instead of scanning from the start.
                filters.append(InstanceModel.created_at >= prev_created_at)
                filters.append(
                    or_(
                        InstanceModel.created_at > prev_created_at,
                        and_(
                            InstanceModel.created_at == prev_created_at,
                            InstanceModel.id < prev_id,
                        ),
                    )
                )
        else:
            if prev_id is None:
                filters.append(InstanceModel.created_at < prev_created_at)
            else:
                filters.append(InstanceModel.created_at <= prev_created_at)
                filters.append(
                    or_(
                        InstanceModel.created_at < prev_created_at,
                        and_(
                            InstanceModel.created_at == prev_created_at,
                            InstanceModel.id > prev_id,
                        ),
                    )
                )
    order_by = (InstanceModel.created_at.desc(), InstanceModel.id)
    if ascending:
        order_by = (InstanceModel.created_at.asc(), InstanceModel.id.desc())

    res = await session.execute(
        select(InstanceModel)
        .where(*filters)
        .order_by(*order_by)
        .limit(limit)
        .options(
            joinedload(InstanceModel.fleet),
            joinedload(InstanceModel.project).load_only(ProjectModel.name),
        )
    )
    instance_models = list(res.unique().scalars().all())
    return instance_models


async def list_user_instances(
    session: AsyncSession,
    user: UserModel,
    project_names: Optional[Container[str]],
    fleet_ids: Optional[Iterable[uuid.UUID]],
    only_active: bool,
    include_imported: bool,
    prev_created_at: Optional[datetime],
    prev_id: Optional[uuid.UUID],
    limit: int,
    ascending: bool,
) -> List[Instance]:
    projects = await list_user_project_models(
        session=session,
        user=user,
        only_names=True,
    )
    if project_names is not None:
        projects = [p for p in projects if p.name in project_names]
        if len(projects) == 0:
            return []
    instance_models = await list_projects_instance_models(
        session=session,
        projects=projects,
        fleet_ids=fleet_ids,
        only_active=only_active,
        include_imported=include_imported,
        prev_created_at=prev_created_at,
        prev_id=prev_id,
        limit=limit,
        ascending=ascending,
    )
    instances = []
    for instance in instance_models:
        instances.append(instance_model_to_instance(instance))
    await set_instances_users(session=session, user=user, instances=instances)
    await set_instances_spot(session=session, projects=projects, instances=instances)
    return instances


async def list_active_remote_instances(
    session: AsyncSession,
) -> List[InstanceModel]:
    filters: List = [InstanceModel.deleted == False, InstanceModel.backend == BackendType.REMOTE]

    res = await session.execute(
        select(InstanceModel).where(*filters).order_by(InstanceModel.created_at.asc())
    )
    instance_models = list(res.unique().scalars().all())
    return instance_models


def create_instance_model(
    session: AsyncSession,
    project: ProjectModel,
    username: str,
    profile: Profile,
    requirements: Requirements,
    instance_name: str,
    instance_num: int,
    reservation: Optional[str],
    blocks: Union[Literal["auto"], int],
    tags: Optional[Dict[str, str]],
    instance_id: Optional[uuid.UUID] = None,
) -> InstanceModel:
    termination_policy, termination_idle_time = get_termination(
        profile, DEFAULT_FLEET_TERMINATION_IDLE_TIME
    )
    if instance_id is None:
        instance_id = uuid.uuid4()
    provider_ref = issue_provider_ref(
        session=session,
        project_id=project.id,
        owner_type=OwnerType.INSTANCE,
        owner_id=instance_id,
        owner_name=instance_name,
    )
    project_ssh_key = SSHKey(
        public=project.ssh_public_key.strip(),
        private=project.ssh_private_key.strip(),
    )
    instance_config = InstanceConfiguration(
        project_name=project.name,
        instance_name=instance_name,
        user=username,
        ssh_keys=[project_ssh_key],
        instance_id=str(instance_id),
        reservation=reservation,
        max_price=requirements.max_price,
        tags=tags,
        provider_ref=provider_ref,
    )
    now = common_utils.get_current_datetime()
    instance = InstanceModel(
        id=instance_id,
        name=instance_name,
        instance_num=instance_num,
        project=project,
        created_at=now,
        last_processed_at=now,
        status=InstanceStatus.PENDING,
        unreachable=False,
        profile=profile.model_dump_json(),
        requirements=requirements.model_dump_json(),
        instance_configuration=instance_config.model_dump_json(),
        termination_policy=termination_policy,
        termination_idle_time=termination_idle_time,
        total_blocks=None if blocks == "auto" else blocks,
        busy_blocks=0,
        provider_ref=provider_ref,
    )
    session.add(instance)
    return instance


async def create_ssh_instance_model(
    project: ProjectModel,
    instance_name: str,
    instance_num: int,
    internal_ip: Optional[str],
    instance_network: Optional[str],
    region: Optional[str],
    host: str,
    port: int,
    ssh_user: str,
    ssh_keys: List[SSHKey],
    ssh_proxy: Optional[SSHConnectionParams],
    ssh_proxy_keys: Optional[list[SSHKey]],
    env: Env,
    blocks: Union[Literal["auto"], int],
) -> InstanceModel:
    # TODO: doc - will overwrite after remote connected
    instance_resource = Resources(cpus=2, memory_mib=8, gpus=[], spot=False)
    instance_type = InstanceType(name="ssh", resources=instance_resource)

    host_region = region if region is not None else "remote"

    remote = JobProvisioningData(
        backend=BackendType.REMOTE,
        instance_type=instance_type,
        instance_id=instance_name,
        hostname=host,
        region=host_region,
        internal_ip=internal_ip,
        instance_network=instance_network,
        price=0,
        username=ssh_user,
        ssh_port=port,
        dockerized=True,
        backend_data="",
        ssh_proxy=None,
    )
    offer = InstanceOfferWithAvailability(
        backend=BackendType.REMOTE,
        instance=instance_type,
        region=host_region,
        price=0.0,
        availability=InstanceAvailability.AVAILABLE,
    )
    remote_connection_info = RemoteConnectionInfo(
        host=host,
        port=port,
        ssh_user=ssh_user,
        ssh_keys=ssh_keys,
        ssh_proxy=ssh_proxy,
        ssh_proxy_keys=ssh_proxy_keys,
        env=env,
    )
    im = InstanceModel(
        id=uuid.uuid4(),
        name=instance_name,
        instance_num=instance_num,
        project=project,
        backend=BackendType.REMOTE,
        created_at=common_utils.get_current_datetime(),
        started_at=common_utils.get_current_datetime(),
        status=InstanceStatus.PENDING,
        unreachable=False,
        job_provisioning_data=remote.model_dump_json(),
        remote_connection_info=remote_connection_info.model_dump_json(),
        offer=offer.model_dump_json(),
        region=offer.region,
        price=offer.price,
        termination_policy=TerminationPolicy.DONT_DESTROY,
        termination_idle_time=0,
        total_blocks=None if blocks == "auto" else blocks,
        busy_blocks=0,
    )
    return im


def remove_dangling_tasks_from_instance(shim_client: ShimClient, instance: InstanceModel) -> None:
    if not shim_client.is_api_v2_supported():
        return
    assigned_to_instance_job_ids = {str(j.id) for j in instance.jobs}
    task_list_response = shim_client.list_tasks()
    tasks: list[tuple[str, Optional[TaskStatus]]]
    if task_list_response.tasks is not None:
        tasks = [(t.id, t.status) for t in task_list_response.tasks]
    elif task_list_response.ids is not None:
        # compatibility with pre-0.19.26 shim
        tasks = [(t_id, None) for t_id in task_list_response.ids]
    else:
        raise ValueError("Unexpected task list response, neither `tasks` nor `ids` is set")
    for task_id, task_status in tasks:
        if task_id in assigned_to_instance_job_ids:
            continue
        should_terminate = task_status != TaskStatus.TERMINATED
        should_remove = not server_settings.SERVER_KEEP_SHIM_TASKS
        if not (should_terminate or should_remove):
            continue
        logger.warning(
            "%s: dangling task found, id=%s, status=%s. Terminating and/or removing",
            fmt(instance),
            task_id,
            task_status or "<unknown>",
        )
        if should_terminate:
            shim_client.terminate_task(
                task_id=task_id,
                reason=None,
                message=None,
                timeout=0,
            )
        if should_remove:
            shim_client.remove_task(task_id=task_id)
