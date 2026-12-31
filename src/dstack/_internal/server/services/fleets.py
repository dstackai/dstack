import asyncio
import time
import uuid
from collections.abc import Callable, Sequence
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from functools import wraps
from typing import AsyncGenerator, List, Literal, Optional, Tuple, TypeVar, Union

from sqlalchemy import and_, exists, false, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, joinedload, selectinload

from dstack._internal.core.backends.base.backend import Backend
from dstack._internal.core.backends.features import BACKENDS_WITH_CREATE_INSTANCE_SUPPORT
from dstack._internal.core.errors import (
    ForbiddenError,
    ResourceExistsError,
    ResourceNotExistsError,
    ServerClientError,
)
from dstack._internal.core.models.common import ApplyAction, CoreModel, validate_json_extra_ignore
from dstack._internal.core.models.envs import Env
from dstack._internal.core.models.fleets import (
    ApplyFleetPlanInput,
    BackendFleetConfiguraionProps,
    Fleet,
    FleetConfiguration,
    FleetPlan,
    FleetSpec,
    FleetStatus,
    InstanceGroupPlacement,
    SSHFleetConfigurationProps,
    SSHHostParams,
    SSHParams,
)
from dstack._internal.core.models.instances import (
    InstanceOfferWithAvailability,
    InstanceStatus,
    InstanceTerminationReason,
    SSHConnectionParams,
    SSHKey,
)
from dstack._internal.core.models.placement import PlacementGroup
from dstack._internal.core.models.profiles import (
    Profile,
    SpotPolicy,
)
from dstack._internal.core.models.projects import Project
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import (
    JobProvisioningData,
    Requirements,
    RunStatus,
    get_policy_map,
)
from dstack._internal.core.models.users import GlobalRole
from dstack._internal.core.services import validate_dstack_resource_name
from dstack._internal.core.services.diff import ModelDiff, copy_model, diff_models
from dstack._internal.server import settings
from dstack._internal.server.db import get_db, is_db_postgres, is_db_sqlite, sqlite_commit
from dstack._internal.server.models import (
    ExportedFleetModel,
    FleetModel,
    ImportModel,
    InstanceModel,
    JobModel,
    MemberModel,
    ProjectModel,
    RunModel,
    UserModel,
)
from dstack._internal.server.services import events
from dstack._internal.server.services import instances as instances_services
from dstack._internal.server.services import offers as offers_services
from dstack._internal.server.services.instances import (
    get_instance_remote_connection_info,
    is_placeholder_instance,
    list_active_remote_instances,
    switch_instance_status,
)
from dstack._internal.server.services.locking import (
    get_locker,
    string_to_lock_id,
)
from dstack._internal.server.services.pipelines import PipelineHinterProtocol
from dstack._internal.server.services.plugins import apply_plugin_policies
from dstack._internal.server.services.projects import (
    get_member,
    get_member_permissions,
    list_user_project_models,
    project_model_to_project,
)
from dstack._internal.server.services.resources import set_default_gpu_spec
from dstack._internal.utils import random_names
from dstack._internal.utils import ssh as ssh_utils
from dstack._internal.utils.common import (
    EntityID,
    EntityName,
    EntityNameOrID,
    get_current_datetime,
    get_lowest_unused_nums,
)
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)

# How hard to retry row locks before reporting the fleet as busy.
_LOCK_RETRY_ATTEMPTS = 10
_LOCK_RETRY_INTERVAL = 0.5


def switch_fleet_status(
    session: AsyncSession,
    fleet_model: FleetModel,
    new_status: FleetStatus,
    actor: events.AnyActor = events.SystemActor(),
):
    """
    Switch fleet status.
    """
    old_status = fleet_model.status
    if old_status == new_status:
        return

    fleet_model.status = new_status
    emit_fleet_status_change_event(
        session=session,
        fleet_model=fleet_model,
        old_status=old_status,
        new_status=new_status,
        status_message=fleet_model.status_message,
        actor=actor,
    )


def emit_fleet_status_change_event(
    session: AsyncSession,
    fleet_model: FleetModel,
    old_status: FleetStatus,
    new_status: FleetStatus,
    status_message: Optional[str],
    actor: events.AnyActor = events.SystemActor(),
) -> None:
    if old_status == new_status:
        return
    msg = get_fleet_status_change_message(
        old_status=old_status,
        new_status=new_status,
        status_message=status_message,
    )
    events.emit(session, msg, actor=actor, targets=[events.Target.from_model(fleet_model)])


def get_fleet_status_change_message(
    old_status: FleetStatus,
    new_status: FleetStatus,
    status_message: Optional[str],
) -> str:
    msg = f"Fleet status changed {old_status.upper()} -> {new_status.upper()}"
    if status_message is not None:
        msg += f" ({status_message})"
    return msg


async def list_projects_with_no_active_fleets(
    session: AsyncSession,
    user: UserModel,
) -> List[Project]:
    """
    Returns all projects where the user is a member that have no active fleets,
    neither owned nor imported.

    Active fleets are those with `deleted == False`. Projects with only deleted fleets
    (or no fleets) are included. Deleted projects are excluded.

    Applies to all users (both regular users and admins require membership).
    """
    active_fleet_alias = aliased(FleetModel)
    member_alias = aliased(MemberModel)

    query = (
        select(ProjectModel)
        .join(
            member_alias,
            and_(
                member_alias.project_id == ProjectModel.id,
                member_alias.user_id == user.id,
            ),
        )
        .outerjoin(
            active_fleet_alias,
            and_(
                or_(
                    active_fleet_alias.project_id == ProjectModel.id,
                    exists().where(
                        ImportModel.project_id == ProjectModel.id,
                        ImportModel.export_id == ExportedFleetModel.export_id,
                        ExportedFleetModel.fleet_id == active_fleet_alias.id,
                    ),
                ),
                active_fleet_alias.deleted == False,
            ),
        )
        .where(
            ProjectModel.deleted == False,
            active_fleet_alias.id.is_(None),
        )
        .order_by(ProjectModel.created_at)
        .options(joinedload(ProjectModel.owner))
    )

    res = await session.execute(query)
    project_models = list(res.scalars().unique().all())

    return [
        project_model_to_project(p, include_backends=False, include_members=False)
        for p in project_models
    ]


async def list_fleets(
    session: AsyncSession,
    user: UserModel,
    project_name: Optional[str],
    only_active: bool,
    include_imported: bool,
    prev_created_at: Optional[datetime],
    prev_id: Optional[uuid.UUID],
    limit: int,
    ascending: bool,
) -> List[Fleet]:
    projects = await list_user_project_models(
        session=session,
        user=user,
        only_names=True,
    )
    if project_name is not None:
        projects = [p for p in projects if p.name == project_name]
    fleet_models = await list_projects_fleet_models(
        session=session,
        projects=projects,
        only_active=only_active,
        include_imported=include_imported,
        prev_created_at=prev_created_at,
        prev_id=prev_id,
        limit=limit,
        ascending=ascending,
    )
    return await _fleet_models_to_fleets(
        session=session, user=user, projects=projects, fleet_models=fleet_models
    )


async def list_projects_fleet_models(
    session: AsyncSession,
    projects: List[ProjectModel],
    only_active: bool,
    include_imported: bool,
    prev_created_at: Optional[datetime],
    prev_id: Optional[uuid.UUID],
    limit: int,
    ascending: bool,
) -> List[FleetModel]:
    filters = []
    project_ids = {p.id for p in projects}
    is_fleet_imported_subquery = exists().where(
        ImportModel.project_id.in_(project_ids),
        ImportModel.export_id == ExportedFleetModel.export_id,
        ExportedFleetModel.fleet_id == FleetModel.id,
    )
    filters.append(
        or_(
            FleetModel.project_id.in_(project_ids),
            is_fleet_imported_subquery if include_imported else false(),
        )
    )
    if only_active:
        filters.append(FleetModel.deleted == False)
    if prev_created_at is not None:
        if ascending:
            if prev_id is None:
                filters.append(FleetModel.created_at > prev_created_at)
            else:
                # Redundant with the OR below, but unlike the OR it lets the database
                # start the index scan at the cursor instead of scanning from the start.
                filters.append(FleetModel.created_at >= prev_created_at)
                filters.append(
                    or_(
                        FleetModel.created_at > prev_created_at,
                        and_(FleetModel.created_at == prev_created_at, FleetModel.id < prev_id),
                    )
                )
        else:
            if prev_id is None:
                filters.append(FleetModel.created_at < prev_created_at)
            else:
                filters.append(FleetModel.created_at <= prev_created_at)
                filters.append(
                    or_(
                        FleetModel.created_at < prev_created_at,
                        and_(FleetModel.created_at == prev_created_at, FleetModel.id > prev_id),
                    )
                )
    order_by = (FleetModel.created_at.desc(), FleetModel.id)
    if ascending:
        order_by = (FleetModel.created_at.asc(), FleetModel.id.desc())
    res = await session.execute(
        select(FleetModel)
        .where(*filters)
        .order_by(*order_by)
        .limit(limit)
        .options(
            joinedload(FleetModel.project).load_only(ProjectModel.name),
            selectinload(FleetModel.instances.and_(InstanceModel.deleted == False)),
        )
    )
    fleet_models = list(res.unique().scalars().all())
    return fleet_models


async def list_project_fleets(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    names: Optional[List[str]] = None,
    include_imported: bool = False,
) -> List[Fleet]:
    fleet_models = await list_project_fleet_models(
        session=session, project=project, names=names, include_imported=include_imported
    )
    return await _fleet_models_to_fleets(
        session=session, user=user, projects=[project], fleet_models=fleet_models
    )


async def _fleet_models_to_fleets(
    session: AsyncSession,
    user: UserModel,
    projects: List[ProjectModel],
    fleet_models: List[FleetModel],
) -> List[Fleet]:
    fleets = [fleet_model_to_fleet(v) for v in fleet_models]
    instances = [i for f in fleets for i in f.instances]
    await instances_services.set_instances_users(session=session, user=user, instances=instances)
    await instances_services.set_instances_spot(
        session=session, projects=projects, instances=instances
    )
    return fleets


async def list_project_fleet_models(
    session: AsyncSession,
    project: ProjectModel,
    names: Optional[List[str]] = None,
    include_imported: bool = False,
    include_deleted: bool = False,
    include_instances: bool = True,
) -> List[FleetModel]:
    filters = []
    is_fleet_imported_subquery = exists().where(
        ImportModel.project_id == project.id,
        ImportModel.export_id == ExportedFleetModel.export_id,
        ExportedFleetModel.fleet_id == FleetModel.id,
    )
    filters.append(
        or_(
            FleetModel.project_id == project.id,
            is_fleet_imported_subquery if include_imported else false(),
        )
    )
    if names is not None:
        filters.append(FleetModel.name.in_(names))
    if not include_deleted:
        filters.append(FleetModel.deleted == False)
    options = [joinedload(FleetModel.project).load_only(ProjectModel.name)]
    if include_instances:
        options.append(selectinload(FleetModel.instances.and_(InstanceModel.deleted == False)))
    res = await session.execute(
        select(FleetModel)
        .where(*filters)
        .order_by(FleetModel.created_at.desc(), FleetModel.id)
        .options(*options)
    )
    return list(res.unique().scalars().all())


async def get_fleet(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    name_or_id: EntityNameOrID,
    include_sensitive: bool = False,
) -> Optional[Fleet]:
    if isinstance(name_or_id, EntityID):
        fleet_model = await get_project_fleet_model_by_id(
            session=session, project=project, fleet_id=name_or_id.id
        )
    else:
        fleet_model = await get_project_fleet_model_by_name(
            session=session, project=project, name=name_or_id.name
        )
    if fleet_model is None:
        return None
    fleet = fleet_model_to_fleet(fleet_model, include_sensitive=include_sensitive)
    await instances_services.set_instances_users(
        session=session, user=user, instances=fleet.instances
    )
    if user.global_role != GlobalRole.ADMIN:
        projects = await list_user_project_models(session=session, user=user, only_names=True)
        await instances_services.set_instances_spot(
            session=session, projects=projects, instances=fleet.instances
        )
    return fleet


async def get_project_fleet_model_by_id(
    session: AsyncSession,
    project: ProjectModel,
    fleet_id: uuid.UUID,
) -> Optional[FleetModel]:
    filters = [
        FleetModel.id == fleet_id,
        FleetModel.project_id == project.id,
    ]
    res = await session.execute(
        select(FleetModel)
        .where(*filters)
        .options(
            joinedload(FleetModel.instances.and_(InstanceModel.deleted == False)),
            joinedload(FleetModel.project).load_only(ProjectModel.name),
        )
    )
    return res.unique().scalar_one_or_none()


async def get_project_fleet_model_by_name(
    session: AsyncSession,
    project: ProjectModel,
    name: str,
    include_deleted: bool = False,
) -> Optional[FleetModel]:
    filters = [
        FleetModel.name == name,
        FleetModel.project_id == project.id,
    ]
    if not include_deleted:
        filters.append(FleetModel.deleted == False)
    res = await session.execute(
        select(FleetModel)
        .where(*filters)
        .options(
            joinedload(FleetModel.instances.and_(InstanceModel.deleted == False)),
            joinedload(FleetModel.project).load_only(ProjectModel.name),
        )
    )
    return res.unique().scalar_one_or_none()


async def get_plan(
    session: AsyncSession,
    project: ProjectModel,
    user: UserModel,
    spec: FleetSpec,
) -> FleetPlan:
    effective_spec = copy_model(spec)
    effective_spec = await apply_plugin_policies(
        user=user.name,
        project=project.name,
        spec=effective_spec,
    )
    # Spec must be copied by parsing to calculate merged_profile
    effective_spec = copy_model(effective_spec)
    _validate_fleet_spec_and_set_defaults(effective_spec)

    action = ApplyAction.CREATE
    current_fleet: Optional[Fleet] = None
    current_fleet_id: Optional[uuid.UUID] = None

    if effective_spec.configuration.name is not None:
        current_fleet = await get_fleet(
            session=session,
            user=user,
            project=project,
            name_or_id=EntityName(effective_spec.configuration.name),
            include_sensitive=True,
        )
        if current_fleet is not None:
            _set_fleet_spec_defaults(current_fleet.spec)
            if _can_update_fleet_spec(current_fleet.spec, effective_spec):
                action = ApplyAction.UPDATE
            current_fleet_id = current_fleet.id
    await _check_ssh_hosts_not_yet_added(session, effective_spec, current_fleet_id)

    offers: Sequence[InstanceOfferWithAvailability] = []
    if effective_spec.configuration.ssh_config is None:
        requirements = get_fleet_requirements(effective_spec)
        nodes = effective_spec.configuration.nodes
        include_only_create_instance_supported_backends = True
        if nodes is not None:
            include_only_create_instance_supported_backends = nodes.target != 0
        # Same offers as `get_fleet_offers()` gives for a new fleet, but possibly cached.
        offers = await offers_services.get_plan_offers_by_requirements(
            project=project,
            profile=effective_spec.merged_profile,
            requirements=requirements,
            multinode=effective_spec.configuration.placement == InstanceGroupPlacement.CLUSTER,
            blocks=effective_spec.configuration.blocks,
        )
        if include_only_create_instance_supported_backends:
            offers = [
                offer for offer in offers if offer.backend in BACKENDS_WITH_CREATE_INSTANCE_SUPPORT
            ]

    _remove_fleet_spec_sensitive_info(effective_spec)
    if current_fleet is not None:
        _remove_fleet_spec_sensitive_info(current_fleet.spec)
    plan = FleetPlan(
        project_name=project.name,
        user=user.name,
        spec=spec,
        effective_spec=effective_spec,
        current_resource=current_fleet,
        offers=list(offers[:50]),
        total_offers=len(offers),
        max_offer_price=max((offer.get_price_range()[1] for offer in offers), default=None),
        action=action,
    )
    return plan


async def get_fleet_offers(
    backends: List[Backend],
    profile: Profile,
    requirements: Requirements,
    placement_group: Optional[PlacementGroup] = None,
    fleet_spec: Optional[FleetSpec] = None,
    fleet_model: Optional[FleetModel] = None,
    blocks: Union[int, Literal["auto"]] = 1,
    exclude_not_available: bool = False,
    master_job_provisioning_data: Optional[JobProvisioningData] = None,
    infer_master_job_provisioning_data_from_fleet_instances: bool = True,
    include_only_create_instance_supported_backends: bool = True,
) -> List[Tuple[Backend, InstanceOfferWithAvailability]]:
    """
    Return offers for fleet planning and provisioning.

    By default, restricts to backends that support `create_instance`.
    Set `include_only_create_instance_supported_backends=False` to include
    all matching backends.
    """
    multinode = False
    if fleet_spec is not None:
        multinode = fleet_spec.configuration.placement == InstanceGroupPlacement.CLUSTER
    if fleet_model is not None:
        fleet_spec_from_model = get_fleet_spec(fleet_model)
        multinode = fleet_spec_from_model.configuration.placement == InstanceGroupPlacement.CLUSTER
        # The caller may override the current cluster master explicitly instead
        # of inferring placement restrictions from the loaded fleet instances.
        if (
            master_job_provisioning_data is None
            and infer_master_job_provisioning_data_from_fleet_instances
        ):
            for instance in fleet_model.instances:
                jpd = instances_services.get_instance_provisioning_data(instance)
                if jpd is not None:
                    master_job_provisioning_data = jpd
                    break

    offers = await offers_services.get_offers_by_requirements(
        backends=backends,
        profile=profile,
        requirements=requirements,
        exclude_not_available=exclude_not_available,
        multinode=multinode,
        master_job_provisioning_data=master_job_provisioning_data,
        placement_group=placement_group,
        blocks=blocks,
    )
    if include_only_create_instance_supported_backends:
        offers = [
            (backend, offer)
            for backend, offer in offers
            if offer.backend in BACKENDS_WITH_CREATE_INSTANCE_SUPPORT
        ]
    return offers


async def apply_plan(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    plan: ApplyFleetPlanInput,
    force: bool,
    pipeline_hinter: PipelineHinterProtocol,
) -> Fleet:
    spec = await apply_plugin_policies(
        user=user.name,
        project=project.name,
        spec=plan.spec,
    )
    # Spec must be copied by parsing to calculate merged_profile
    spec = copy_model(spec)
    _validate_fleet_spec_and_set_defaults(spec)

    if spec.configuration.ssh_config is not None:
        _check_can_manage_ssh_fleets(user=user, project=project)

    configuration = spec.configuration
    if configuration.name is None:
        return await _create_fleet(
            session=session,
            project=project,
            user=user,
            spec=spec,
            pipeline_hinter=pipeline_hinter,
        )

    fleet_model = await get_project_fleet_model_by_name(
        session=session,
        project=project,
        name=configuration.name,
    )
    if fleet_model is None:
        return await _create_fleet(
            session=session,
            project=project,
            user=user,
            spec=spec,
            pipeline_hinter=pipeline_hinter,
        )

    instances_ids = sorted(i.id for i in fleet_model.instances if not i.deleted)
    await session.commit()
    async with (
        get_locker(get_db().dialect_name).lock_ctx(FleetModel.__tablename__, [fleet_model.id]),
        get_locker(get_db().dialect_name).lock_ctx(InstanceModel.__tablename__, instances_ids),
    ):
        # Refetch after lock
        # _update_fleet also locks instances and checks their pipeline locks before changing keys.
        res = await session.execute(
            select(FleetModel)
            .where(
                FleetModel.project_id == project.id,
                FleetModel.id == fleet_model.id,
                FleetModel.deleted == False,
            )
            .options(
                selectinload(FleetModel.instances)
                .joinedload(InstanceModel.jobs)
                .load_only(JobModel.id)
            )
            # `is_fleet_in_use()` only needs active run presence/status.
            .options(
                selectinload(
                    FleetModel.runs.and_(RunModel.status.not_in(RunStatus.finished_statuses()))
                ).load_only(RunModel.id, RunModel.status)
            )
            .execution_options(populate_existing=True)
            .order_by(FleetModel.id)  # take locks in order
            .with_for_update(key_share=True)
        )
        fleet_model = res.scalars().unique().one_or_none()
        if fleet_model is not None:
            if fleet_model.lock_expires_at is not None:
                # TODO: Make the endpoint fully async so we don't need to lock and error:
                # put the request in queue and process in the background.
                raise ServerClientError(
                    "Failed to update fleet: fleet is being processed currently. Try again later."
                )
            return await _update_fleet(
                session=session,
                user=user,
                project=project,
                spec=spec,
                current_resource=plan.current_resource,
                force=force,
                fleet_model=fleet_model,
            )

    return await _create_fleet(
        session=session,
        project=project,
        user=user,
        spec=spec,
        pipeline_hinter=pipeline_hinter,
    )


async def create_fleet(
    session: AsyncSession,
    project: ProjectModel,
    user: UserModel,
    spec: FleetSpec,
    pipeline_hinter: PipelineHinterProtocol,
) -> Fleet:
    spec = await apply_plugin_policies(
        user=user.name,
        project=project.name,
        spec=spec,
    )
    # Spec must be copied by parsing to calculate merged_profile
    spec = copy_model(spec)
    _validate_fleet_spec_and_set_defaults(spec)

    if spec.configuration.ssh_config is not None:
        _check_can_manage_ssh_fleets(user=user, project=project)

    return await _create_fleet(
        session=session, project=project, user=user, spec=spec, pipeline_hinter=pipeline_hinter
    )


def create_fleet_instance_model(
    session: AsyncSession,
    project: ProjectModel,
    username: str,
    spec: FleetSpec,
    instance_num: int,
    instance_id: Optional[uuid.UUID] = None,
) -> InstanceModel:
    profile = spec.merged_profile
    requirements = get_fleet_requirements(spec)
    instance_model = instances_services.create_instance_model(
        session=session,
        project=project,
        username=username,
        profile=profile,
        requirements=requirements,
        instance_name=f"{spec.configuration.name}-{instance_num}",
        instance_num=instance_num,
        instance_id=instance_id,
        reservation=spec.merged_profile.reservation,
        blocks=spec.configuration.blocks,
        tags=spec.configuration.tags,
    )
    return instance_model


async def create_fleet_ssh_instance_model(
    project: ProjectModel,
    spec: FleetSpec,
    ssh_params: SSHParams,
    env: Env,
    blocks: Union[int, Literal["auto"]],
    instance_num: int,
    host: Union[SSHHostParams, str],
) -> InstanceModel:
    if isinstance(host, str):
        hostname = host
        ssh_user = ssh_params.user
        ssh_key = ssh_params.ssh_key
        port = ssh_params.port
        proxy_jump = ssh_params.proxy_jump
        internal_ip = None
    else:
        hostname = host.hostname
        ssh_user = host.user or ssh_params.user
        ssh_key = host.ssh_key or ssh_params.ssh_key
        port = host.port or ssh_params.port
        proxy_jump = host.proxy_jump or ssh_params.proxy_jump
        internal_ip = host.internal_ip
        if host.blocks is not None:
            blocks = host.blocks

    if ssh_user is None or ssh_key is None:
        # This should not be reachable but checked by fleet spec validation
        raise ServerClientError("ssh key or user not specified")

    if proxy_jump is not None:
        assert proxy_jump.ssh_key is not None
        ssh_proxy = SSHConnectionParams(
            hostname=proxy_jump.hostname,
            port=proxy_jump.port or 22,
            username=proxy_jump.user,
        )
        ssh_proxy_keys = [proxy_jump.ssh_key]
    else:
        ssh_proxy = None
        ssh_proxy_keys = None

    instance_model = await instances_services.create_ssh_instance_model(
        project=project,
        instance_name=f"{spec.configuration.name}-{instance_num}",
        instance_num=instance_num,
        region="remote",
        host=hostname,
        ssh_user=ssh_user,
        ssh_keys=[ssh_key],
        ssh_proxy=ssh_proxy,
        ssh_proxy_keys=ssh_proxy_keys,
        env=env,
        internal_ip=internal_ip,
        instance_network=ssh_params.network,
        port=port or 22,
        blocks=blocks,
    )
    return instance_model


async def delete_fleets(
    session: AsyncSession,
    project: ProjectModel,
    user: UserModel,
    names: List[str],
    instance_nums: Optional[List[int]] = None,
    pipeline_hinter: Optional[PipelineHinterProtocol] = None,
):
    res = await session.execute(
        select(FleetModel.id)
        .where(
            FleetModel.project_id == project.id,
            FleetModel.name.in_(names),
            FleetModel.deleted == False,
        )
        .order_by(FleetModel.id)
    )
    fleets_ids = list(res.scalars().unique().all())
    stmt = (
        select(InstanceModel.id)
        .where(
            InstanceModel.fleet_id.in_(fleets_ids),
            InstanceModel.deleted == False,
        )
        .order_by(InstanceModel.id)
    )
    if instance_nums is not None:
        stmt = stmt.where(InstanceModel.instance_num.in_(instance_nums))
    res = await session.execute(stmt)
    instances_ids = list(res.scalars().unique().all())
    await sqlite_commit(session)
    async with (
        get_locker(get_db().dialect_name).lock_ctx(FleetModel.__tablename__, fleets_ids),
        get_locker(get_db().dialect_name).lock_ctx(InstanceModel.__tablename__, instances_ids),
    ):
        # Retry locking fleets to increase lock acquisition chances.
        # This hack is needed until requests are queued.
        fleet_models = []
        for attempt in range(_LOCK_RETRY_ATTEMPTS):
            res = await session.execute(
                select(FleetModel)
                .where(
                    FleetModel.project_id == project.id,
                    FleetModel.id.in_(fleets_ids),
                    FleetModel.deleted == False,
                    FleetModel.lock_expires_at.is_(None),
                )
                .options(
                    selectinload(FleetModel.instances.and_(InstanceModel.id.in_(instances_ids)))
                    .selectinload(InstanceModel.jobs)
                    .load_only(JobModel.id)
                )
                .options(
                    selectinload(
                        FleetModel.runs.and_(RunModel.status.not_in(RunStatus.finished_statuses()))
                    ).load_only(RunModel.status)
                )
                .order_by(FleetModel.id)  # take locks in order
                .with_for_update(key_share=True, of=FleetModel)
                .execution_options(populate_existing=True)
            )
            fleet_models = res.scalars().unique().all()
            if len(fleet_models) == len(fleets_ids):
                break
            if attempt < _LOCK_RETRY_ATTEMPTS - 1:
                await asyncio.sleep(_LOCK_RETRY_INTERVAL)
        if len(fleet_models) != len(fleets_ids):
            # TODO: Make the endpoint fully async so we don't need to lock and error.
            msg = (
                "Failed to delete fleets: fleets are being processed currently. Try again later."
                if instance_nums is None
                else "Failed to delete fleet instances: fleets are being processed currently. Try again later."
            )
            raise ServerClientError(msg)
        # Retry locking instances to increase lock acquisition chances.
        # This hack is needed until requests are queued.
        instances_left_to_lock = set(instances_ids)
        for attempt in range(_LOCK_RETRY_ATTEMPTS):
            res = await session.execute(
                select(InstanceModel.id)
                .where(
                    InstanceModel.id.in_(instances_left_to_lock),
                    InstanceModel.deleted == False,
                    InstanceModel.lock_expires_at.is_(None),
                )
                .order_by(InstanceModel.id)  # take locks in order
                .with_for_update(key_share=True, of=InstanceModel)
                .execution_options(populate_existing=True)
            )
            instances_left_to_lock.difference_update(res.scalars().unique().all())
            if len(instances_left_to_lock) == 0:
                break
            if attempt < _LOCK_RETRY_ATTEMPTS - 1:
                await asyncio.sleep(_LOCK_RETRY_INTERVAL)
        if len(instances_left_to_lock) > 0:
            msg = (
                "Failed to delete fleets: fleet instances are being processed currently. Try again later."
                if instance_nums is None
                else "Failed to delete fleet instances: fleet instances are being processed currently. Try again later."
            )
            raise ServerClientError(msg)
        for fleet_model in fleet_models:
            fleet_spec = get_fleet_spec(fleet_model)
            if fleet_spec.configuration.ssh_config is not None:
                _check_can_manage_ssh_fleets(user=user, project=project)
        if instance_nums is None:
            logger.info("Deleting fleets: %s", [f.name for f in fleet_models])
        else:
            logger.info(
                "Deleting fleets %s instances %s", [f.name for f in fleet_models], instance_nums
            )
        hint_instance_pipeline = False
        for fleet_model in fleet_models:
            hint_instance_pipeline |= _terminate_fleet_instances(
                session=session,
                fleet_model=fleet_model,
                instance_nums=instance_nums,
                actor=user,
            )
            # TERMINATING fleets are deleted by FleetPipeline after instances are terminated
            if instance_nums is None:
                switch_fleet_status(
                    session,
                    fleet_model,
                    FleetStatus.TERMINATING,
                    actor=events.UserActor.from_user(user),
                )
                # Process the fleet ASAP so that an empty fleet is deleted without delay.
                fleet_model.skip_min_processing_interval = True
        await session.commit()
    if pipeline_hinter is not None:
        if hint_instance_pipeline:
            pipeline_hinter.hint_fetch(InstanceModel.__name__)
        if instance_nums is None:
            pipeline_hinter.hint_fetch(FleetModel.__name__)


async def set_fleet_instances_drain(
    session: AsyncSession,
    project: ProjectModel,
    user: UserModel,
    name: str,
    instance_nums: List[int],
    drain: bool,
) -> None:
    fleet_model = await get_project_fleet_model_by_name(
        session=session, project=project, name=name
    )
    if fleet_model is None:
        raise ResourceNotExistsError(f"Fleet {name} not found")
    if get_fleet_spec(fleet_model).configuration.ssh_config is None:
        raise ServerClientError("Only instances of SSH fleets can be drained and resumed")
    _check_can_manage_ssh_fleets(user=user, project=project)
    instance_models = {i.instance_num: i for i in fleet_model.instances}
    missing_nums = sorted(set(instance_nums) - set(instance_models))
    if missing_nums:
        raise ResourceNotExistsError(f"Fleet {name} has no instances {missing_nums}")
    # No need to lock the instances: pipelines do not change `drain`, and set
    # `last_job_processed_at` only to the current time, as it is done here.
    for instance_num in sorted(set(instance_nums)):
        instance_model = instance_models[instance_num]
        if instance_model.drain == drain:
            continue
        instance_model.drain = drain
        if not drain and instance_model.status == InstanceStatus.IDLE:
            # Retry the runs waiting for capacity right away, as when a job releases the instance.
            instance_model.last_job_processed_at = get_current_datetime()
        events.emit(
            session,
            "Instance marked for draining" if drain else "Instance resumed",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(instance_model)],
        )
    await session.commit()


def fleet_model_to_fleet(
    fleet_model: FleetModel,
    include_deleted_instances: bool = False,
    include_sensitive: bool = False,
) -> Fleet:
    instance_models = fleet_model.instances
    if not include_deleted_instances:
        instance_models = [i for i in instance_models if not i.deleted]
    instances = [instances_services.instance_model_to_instance(i) for i in instance_models]
    instances = sorted(instances, key=lambda i: i.instance_num)
    spec = get_fleet_spec(fleet_model)
    if not include_sensitive:
        _remove_fleet_spec_sensitive_info(spec)
    return Fleet(
        id=fleet_model.id,
        name=fleet_model.name,
        project_name=fleet_model.project.name,
        spec=spec,
        created_at=fleet_model.created_at,
        status=fleet_model.status,
        status_message=fleet_model.status_message,
        instances=instances,
    )


def get_fleet_spec(fleet_model: FleetModel) -> FleetSpec:
    return validate_json_extra_ignore(FleetSpec, fleet_model.spec)


async def generate_fleet_name(session: AsyncSession, project: ProjectModel) -> str:
    res = await session.execute(
        select(FleetModel.name).where(
            FleetModel.project_id == project.id,
            FleetModel.deleted == False,
        )
    )
    names = set(res.scalars().all())
    while True:
        name = random_names.generate_name()
        if name not in names:
            return name


def is_fleet_in_use(fleet_model: FleetModel, instance_nums: Optional[List[int]] = None) -> bool:
    instances_in_use = [i for i in fleet_model.instances if i.jobs and not i.deleted]
    selected_instance_in_use = instances_in_use
    if instance_nums is not None:
        selected_instance_in_use = [i for i in instances_in_use if i.instance_num in instance_nums]
    active_runs = [r for r in fleet_model.runs if not r.status.is_finished()]
    return len(selected_instance_in_use) > 0 or (
        instance_nums is None and len(instances_in_use) == 0 and len(active_runs) > 0
    )


def is_fleet_empty(fleet_model: FleetModel) -> bool:
    active_instances = [i for i in fleet_model.instances if not i.deleted]
    return len(active_instances) == 0


def is_cloud_cluster(fleet_model: FleetModel) -> bool:
    fleet_spec = get_fleet_spec(fleet_model)
    return (
        fleet_spec.configuration.placement == InstanceGroupPlacement.CLUSTER
        and fleet_spec.configuration.ssh_config is None
    )


def get_fleet_requirements(fleet_spec: FleetSpec) -> Requirements:
    profile = fleet_spec.merged_profile
    resources = fleet_spec.configuration.resources
    if resources is None:
        resources = ResourcesSpec.unconstrained()
    requirements = Requirements(
        resources=resources,
        max_price=profile.max_price,
        spot=get_policy_map(profile.spot_policy, default=SpotPolicy.ONDEMAND),
        reservation=fleet_spec.configuration.reservation,
        multinode=fleet_spec.configuration.placement == InstanceGroupPlacement.CLUSTER,
        backend_options=profile.backend_options,
    )
    return requirements


def get_next_instance_num(taken_instance_nums: set[int]) -> int:
    return next(get_lowest_unused_nums(used_nums=taken_instance_nums))


def get_fleet_master_instance_provisioning_data(
    fleet_model: FleetModel,
    fleet_spec: FleetSpec,
) -> Optional[JobProvisioningData]:
    if fleet_spec.configuration.placement != InstanceGroupPlacement.CLUSTER:
        return None

    if fleet_model.current_master_instance_id is not None:
        for instance_model in fleet_model.instances:
            if (
                instance_model.id == fleet_model.current_master_instance_id
                and not instance_model.deleted
                # A terminating master is about to be replaced by `FleetPipeline`.
                and instance_model.status not in InstanceStatus.finished_statuses()
                and instance_model.job_provisioning_data is not None
            ):
                return validate_json_extra_ignore(
                    JobProvisioningData, instance_model.job_provisioning_data
                )

    return None


async def skip_fleet_min_processing_interval(session: AsyncSession, fleet_id: uuid.UUID) -> None:
    """
    Makes `FleetPipeline` process the fleet without waiting for `min_processing_interval`.
    Callers should also hint `FleetPipeline` after commit.
    """
    await session.execute(
        update(FleetModel)
        .where(FleetModel.id == fleet_id)
        .values(skip_min_processing_interval=True)
    )


def can_create_new_cloud_instance_in_fleet(fleet_model: FleetModel, fleet_spec: FleetSpec) -> bool:
    if fleet_spec.configuration.ssh_config is not None:
        return False
    active_instances = [i for i in fleet_model.instances if i.status.is_active()]
    # nodes.max is a soft limit that can be exceeded when provisioning concurrently.
    # The fleet consolidation logic will remove redundant nodes eventually.
    if (
        fleet_spec.configuration.nodes is not None
        and fleet_spec.configuration.nodes.max is not None
        and len(active_instances) >= fleet_spec.configuration.nodes.max
    ):
        return False
    return True


def check_can_create_new_cloud_instance_in_fleet(fleet_model: FleetModel, fleet_spec: FleetSpec):
    if not can_create_new_cloud_instance_in_fleet(fleet_model, fleet_spec):
        raise ValueError("Cannot fit new cloud instance into fleet")


def new_instances_in_fleet_require_create_instance_support(
    fleet_model: FleetModel, job_project_id: uuid.UUID
) -> bool:
    # In imported fleets, only VM-based backends can provision new instances for importers' jobs.
    # This limitation is to be lifted after further consideration and testing.
    return fleet_model.project_id != job_project_id


async def _check_fleets_per_project_limit(session: AsyncSession, project: ProjectModel):
    limit = settings.SERVER_FLEETS_PER_PROJECT_LIMIT
    if limit is None:
        return
    res = await session.execute(
        select(func.count(FleetModel.id)).where(
            FleetModel.project_id == project.id,
            FleetModel.deleted == False,
        )
    )
    if res.scalar_one() >= limit:
        raise ServerClientError(
            f"Project fleet limit reached ({limit}). Delete unused fleets to create new ones."
        )


async def _create_fleet(
    session: AsyncSession,
    project: ProjectModel,
    user: UserModel,
    spec: FleetSpec,
    pipeline_hinter: PipelineHinterProtocol,
) -> Fleet:
    lock_namespace = f"fleet_names_{project.name}"
    if is_db_sqlite():
        # Start new transaction to see committed changes after lock
        await session.commit()
    elif is_db_postgres():
        await session.execute(
            select(func.pg_advisory_xact_lock(string_to_lock_id(lock_namespace)))
        )
    lock, _ = get_locker(get_db().dialect_name).get_lockset(lock_namespace)
    async with lock:
        await _check_fleets_per_project_limit(session=session, project=project)
        if spec.configuration.name is not None:
            fleet_model = await get_project_fleet_model_by_name(
                session=session,
                project=project,
                name=spec.configuration.name,
            )
            if fleet_model is not None:
                raise ResourceExistsError()
        else:
            spec.configuration.name = await generate_fleet_name(session=session, project=project)

        now = get_current_datetime()
        fleet_model = FleetModel(
            id=uuid.uuid4(),
            name=spec.configuration.name,
            project=project,
            status=FleetStatus.ACTIVE,
            spec=spec.model_dump_json(),
            instances=[],
            created_at=now,
            last_processed_at=now,
        )
        session.add(fleet_model)
        events.emit(
            session,
            f"Fleet created. Status: {fleet_model.status.upper()}",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(fleet_model)],
        )
        if spec.configuration.ssh_config is not None:
            for i, host in enumerate(spec.configuration.ssh_config.hosts):
                instance_model = await create_fleet_ssh_instance_model(
                    project=project,
                    spec=spec,
                    ssh_params=spec.configuration.ssh_config,
                    env=spec.configuration.env,
                    blocks=spec.configuration.blocks,
                    instance_num=i,
                    host=host,
                )
                fleet_model.instances.append(instance_model)
                events.emit(
                    session,
                    (
                        "Instance created on fleet submission."
                        f" Status: {instance_model.status.upper()}"
                    ),
                    actor=events.UserActor.from_user(user),
                    targets=[events.Target.from_model(instance_model)],
                )
        else:
            for i in range(_get_fleet_nodes_to_provision(spec)):
                instance_model = create_fleet_instance_model(
                    session=session,
                    project=project,
                    username=user.name,
                    spec=spec,
                    instance_num=i,
                )
                fleet_model.instances.append(instance_model)
                events.emit(
                    session,
                    (
                        "Instance created on fleet submission."
                        f" Status: {instance_model.status.upper()}"
                    ),
                    # Set `SystemActor` for consistency with other places where cloud instances can be
                    # created (fleet spec consolidation, job provisioning, etc). Think of the fleet as being
                    # created by the user, while the cloud instance is created by the system to satisfy the
                    # fleet spec.
                    actor=events.SystemActor(),
                    targets=[events.Target.from_model(instance_model)],
                )
        await session.commit()
        if spec.configuration.ssh_config is None:
            pipeline_hinter.hint_fetch(FleetModel.__name__)
        pipeline_hinter.hint_fetch(InstanceModel.__name__)
        return fleet_model_to_fleet(fleet_model)


async def _update_fleet(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    spec: FleetSpec,
    current_resource: Optional[Fleet],
    force: bool,
    fleet_model: FleetModel,
) -> Fleet:
    fleet = fleet_model_to_fleet(fleet_model)
    _set_fleet_spec_defaults(fleet.spec)
    fleet_sensitive = fleet_model_to_fleet(fleet_model, include_sensitive=True)
    _set_fleet_spec_defaults(fleet_sensitive.spec)

    if not force:
        if current_resource is not None:
            _set_fleet_spec_defaults(current_resource.spec)
        if (
            current_resource is None
            or current_resource.id != fleet.id
            or current_resource.spec != fleet.spec
        ):
            raise ServerClientError(
                "Failed to apply plan. Resource has been changed. Try again or use force apply."
            )

    _check_can_update_fleet_spec(fleet_sensitive.spec, spec)

    async with _lock_ssh_key_update_instances(
        session, fleet_model, spec.configuration.ssh_config
    ) as key_updates:
        for instance_model, connection_info in key_updates:
            instance_model.remote_connection_info = connection_info

        fleet_model.spec = spec.model_dump_json()
        # Reset consolidation attempt so the next pipeline pass picks up the spec change promptly.
        fleet_model.consolidation_attempt = 0

        if (
            fleet_sensitive.spec.configuration.ssh_config is not None
            and spec.configuration.ssh_config is not None
        ):
            added_hosts, removed_hosts, changed_hosts = _calculate_ssh_hosts_changes(
                current=fleet_sensitive.spec.configuration.ssh_config.hosts,
                new=spec.configuration.ssh_config.hosts,
            )
            # `_check_can_update_fleet_spec` ensures hosts are not changed
            assert not changed_hosts, changed_hosts
            active_instance_nums: set[int] = set()
            removed_instance_nums: list[int] = []
            if removed_hosts or added_hosts:
                for instance_model in fleet_model.instances:
                    if instance_model.deleted:
                        continue
                    active_instance_nums.add(instance_model.instance_num)
                    rci = get_instance_remote_connection_info(instance_model)
                    if rci is None:
                        logger.error(
                            "Cloud instance %s in SSH fleet %s",
                            instance_model.id,
                            fleet_model.id,
                        )
                        continue
                    if rci.host in removed_hosts:
                        removed_instance_nums.append(instance_model.instance_num)
            if added_hosts:
                await _check_ssh_hosts_not_yet_added(session, spec, fleet.id)
                for host in added_hosts.values():
                    instance_num = get_next_instance_num(active_instance_nums)
                    instance_model = await create_fleet_ssh_instance_model(
                        project=project,
                        spec=spec,
                        ssh_params=spec.configuration.ssh_config,
                        env=spec.configuration.env,
                        blocks=spec.configuration.blocks,
                        instance_num=instance_num,
                        host=host,
                    )
                    fleet_model.instances.append(instance_model)
                    events.emit(
                        session,
                        f"Instance created on fleet update. Status: {instance_model.status.upper()}",
                        actor=events.UserActor.from_user(user),
                        targets=[events.Target.from_model(instance_model)],
                    )
                    active_instance_nums.add(instance_num)
            if removed_instance_nums:
                _terminate_fleet_instances(session, fleet_model, removed_instance_nums, actor=user)

        await session.commit()
    fleets = await _fleet_models_to_fleets(
        session=session, user=user, projects=[project], fleet_models=[fleet_model]
    )
    return fleets[0]


_SSH_KEY_UPDATE_WAIT_SECONDS = 30


@asynccontextmanager
async def _lock_ssh_key_update_instances(
    session: AsyncSession, fleet_model: FleetModel, ssh_config: Optional[SSHParams]
) -> AsyncGenerator[list[tuple[InstanceModel, str]], None]:
    """Let instance processing finish before atomically updating SSH keys.

    `_update_fleet` already holds the fleet row lock. If keys change, reserve the
    fleet using its existing lease fields so instance fetchers stop taking new
    locks. Release the DB connection between attempts, and leave the keys unchanged
    on timeout or cancellation. The lease expires after a crashed API process.
    """
    if ssh_config is None or not _get_ssh_instance_key_updates(fleet_model.instances, ssh_config):
        yield []
        return

    fleet_id, previous_spec = fleet_model.id, fleet_model.spec
    lock_token = uuid.uuid4()
    deadline = time.monotonic() + _SSH_KEY_UPDATE_WAIT_SECONDS
    # Leave enough time after the wait for the final DB-only update. No connection
    # is held while sleeping, and an abandoned lease is recovered by the pipelines.
    lease_duration = timedelta(seconds=_SSH_KEY_UPDATE_WAIT_SECONDS + 30)
    await session.commit()
    try:
        res = await session.execute(
            update(FleetModel)
            .where(
                FleetModel.id == fleet_id,
                FleetModel.spec == previous_spec,
                FleetModel.deleted == False,
                FleetModel.lock_expires_at.is_(None),
            )
            .values(lock_token=lock_token, lock_expires_at=get_current_datetime() + lease_duration)
            .returning(FleetModel.id)
            .execution_options(synchronize_session=False)
        )
        if res.scalar_one_or_none() is None:
            raise ServerClientError(
                "Failed to update SSH keys: fleet changed or is being processed. Try again later."
            )
        await session.commit()

        while True:
            # Start with a write so SQLite cannot acquire a stale read snapshot
            # before renewing the lease. The same guard detects a lost lease on Postgres.
            res = await session.execute(
                update(FleetModel)
                .where(
                    FleetModel.id == fleet_id,
                    FleetModel.lock_token == lock_token,
                    FleetModel.lock_expires_at > get_current_datetime(),
                )
                .values(lock_expires_at=get_current_datetime() + lease_duration)
                .returning(FleetModel.id)
                .execution_options(synchronize_session=False)
            )
            if res.scalar_one_or_none() is None:
                raise ServerClientError(
                    "Failed to update SSH keys: fleet lock was lost. Try again later."
                )
            res = await session.execute(
                select(InstanceModel)
                .where(InstanceModel.fleet_id == fleet_id, InstanceModel.deleted == False)
                .order_by(InstanceModel.id)
                .with_for_update(key_share=True)
                .execution_options(populate_existing=True)
            )
            key_updates = _get_ssh_instance_key_updates(list(res.scalars()), ssh_config)
            locked = [i for i, _ in key_updates if i.lock_expires_at is not None]
            if not locked:
                # Instance processing may have completed or deleted instances during
                # the wait. Refetch the relationship before applying host-list changes.
                await session.execute(
                    select(FleetModel)
                    .where(FleetModel.id == fleet_id)
                    .options(selectinload(FleetModel.instances))
                    .execution_options(populate_existing=True)
                )
                fleet_model.lock_token = None
                fleet_model.lock_expires_at = None
                yield key_updates
                return
            await session.commit()
            if time.monotonic() >= deadline:
                raise ServerClientError(
                    f"Timed out waiting to update SSH keys: instance {locked[0].name!r} is still being processed. Try again later."
                )
            await asyncio.sleep(0.1)
    finally:
        # Roll back before releasing the lease so exceptions cannot persist only
        # part of a fleet update. A stale caller must never unlock another owner.
        await session.rollback()
        await session.execute(
            update(FleetModel)
            .where(FleetModel.id == fleet_id, FleetModel.lock_token == lock_token)
            .values(lock_token=None, lock_expires_at=None)
            .execution_options(synchronize_session=False)
        )
        await session.commit()


def _get_ssh_instance_key_updates(
    instances: list[InstanceModel], ssh_config: SSHParams
) -> list[tuple[InstanceModel, str]]:
    hosts = {h if isinstance(h, str) else h.hostname: h for h in ssh_config.hosts}
    updates = []
    for instance in instances:
        rci = get_instance_remote_connection_info(instance)
        if instance.deleted or rci is None or (host := hosts.get(rci.host)) is None:
            continue
        ssh_key, proxy_jump = ssh_config.ssh_key, ssh_config.proxy_jump
        if not isinstance(host, str):
            ssh_key, proxy_jump = host.ssh_key or ssh_key, host.proxy_jump or proxy_jump
        assert ssh_key is not None
        if proxy_jump is not None:
            assert proxy_jump.ssh_key is not None
        updated = rci.model_copy(
            update={
                "ssh_keys": [ssh_key],
                "ssh_proxy_keys": [proxy_jump.ssh_key] if proxy_jump is not None else None,
            }
        )
        if updated != rci:
            updates.append((instance, updated.model_dump_json()))
    return updates


def _can_update_fleet_spec(current_fleet_spec: FleetSpec, new_fleet_spec: FleetSpec) -> bool:
    try:
        _check_can_update_fleet_spec(current_fleet_spec, new_fleet_spec)
    except ServerClientError as e:
        logger.debug("Run cannot be updated: %s", repr(e))
        return False
    return True


M = TypeVar("M", bound=CoreModel)


def _check_can_update(*updatable_fields: str):
    def decorator(fn: Callable[[M, M, ModelDiff], None]) -> Callable[[M, M], None]:
        @wraps(fn)
        def inner(current: M, new: M):
            diff = _check_can_update_inner(current, new, updatable_fields)
            fn(current, new, diff)

        return inner

    return decorator


def _check_can_update_inner(current: M, new: M, updatable_fields: tuple[str, ...]) -> ModelDiff:
    diff = diff_models(current, new)
    changed_fields = diff.keys()
    if not (changed_fields <= set(updatable_fields)):
        raise ServerClientError(
            f"Failed to update fields {list(changed_fields)}."
            f" Can only update {list(updatable_fields)}."
        )
    return diff


@_check_can_update("configuration", "configuration_path", "merged_profile")
def _check_can_update_fleet_spec(current: FleetSpec, new: FleetSpec, diff: ModelDiff):
    # Allow `merged_profile` only to absorb derived changes from supported configuration updates
    # such as `configuration.reservation` and `configuration.tags`.
    # Direct `profile` updates are still not in-place updatable.
    if "configuration" in diff:
        _check_can_update_fleet_configuration(current.configuration, new.configuration)


def _check_can_update_fleet_configuration(current: FleetConfiguration, new: FleetConfiguration):
    diff = diff_models(current, new)
    current_ssh_config = current.ssh_config
    new_ssh_config = new.ssh_config
    if current_ssh_config is None:
        if new_ssh_config is not None:
            raise ServerClientError("Fleet type changed from Cloud to SSH, cannot update")
        # TODO: Support best-effort `nodes.target` apply semantics:
        # create missing instances and terminate extra idle instances.
        # Current in-place update only persists `target`; FleetPipeline reconciles `min`/`max`.
        #
        # For `reservation` and `tags`, update affects only future provisioning.
        _check_can_update_inner(
            current,
            new,
            (
                "nodes",
                "reservation",
                "tags",
                "resources",
                "backends",
                "regions",
                "availability_zones",
                "instance_types",
                "spot_policy",
                "max_price",
            ),
        )
        return

    if new_ssh_config is None:
        raise ServerClientError("Fleet type changed from SSH to Cloud, cannot update")

    _check_can_update_inner(current, new, ("ssh_config",))
    if "ssh_config" in diff:
        _check_can_update_ssh_config(current_ssh_config, new_ssh_config)


@_check_can_update("hosts", "identity_file", "ssh_key", "proxy_jump")
def _check_can_update_ssh_config(current: SSHParams, new: SSHParams, diff: ModelDiff):
    if "proxy_jump" in diff:
        if current.proxy_jump is None or new.proxy_jump is None:
            raise ServerClientError("Adding or removing proxy_jump cannot be updated in-place")
        _check_can_update_inner(current.proxy_jump, new.proxy_jump, ("identity_file", "ssh_key"))
    if "hosts" in diff:
        _, _, changed_hosts = _calculate_ssh_hosts_changes(current.hosts, new.hosts)
        if changed_hosts:
            raise ServerClientError(
                f"Hosts configuration changed, cannot update: {list(changed_hosts)}"
            )


def _calculate_ssh_hosts_changes(
    current: list[Union[SSHHostParams, str]], new: list[Union[SSHHostParams, str]]
) -> tuple[dict[str, Union[SSHHostParams, str]], set[str], set[str]]:
    current_hosts = {h if isinstance(h, str) else h.hostname: h for h in current}
    new_hosts = {h if isinstance(h, str) else h.hostname: h for h in new}
    added_hosts = {h: new_hosts[h] for h in new_hosts.keys() - current_hosts}
    removed_hosts = current_hosts.keys() - new_hosts
    changed_hosts: set[str] = set()
    for host in current_hosts.keys() & new_hosts:
        current_host = current_hosts[host]
        new_host = new_hosts[host]
        if isinstance(current_host, str) or isinstance(new_host, str):
            if current_host != new_host:
                changed_hosts.add(host)
        else:
            current_host = copy_model(current_host, reset={"identity_file", "ssh_key"})
            new_host = copy_model(new_host, reset={"identity_file", "ssh_key"})
            # XXX: cannot use copy_model() or diff_models() with
            # `reset={..., "proxy_jump": {"identity_file"}}`
            # as SSHProxyParams.identity_file has no default value
            if current_host.proxy_jump is not None:
                current_host.proxy_jump.identity_file = ""
                current_host.proxy_jump.ssh_key = None
            if new_host.proxy_jump is not None:
                new_host.proxy_jump.identity_file = ""
                new_host.proxy_jump.ssh_key = None
            if diff_models(current_host, new_host):
                changed_hosts.add(host)
    return added_hosts, removed_hosts, changed_hosts


def _check_can_manage_ssh_fleets(user: UserModel, project: ProjectModel):
    if user.global_role == GlobalRole.ADMIN:
        return
    member = get_member(user=user, project=project)
    if member is None:
        raise ForbiddenError()
    permissions = get_member_permissions(member)
    if permissions.can_manage_ssh_fleets:
        return
    raise ForbiddenError()


async def _check_ssh_hosts_not_yet_added(
    session: AsyncSession, spec: FleetSpec, current_fleet_id: Optional[uuid.UUID] = None
):
    if spec.configuration.ssh_config and spec.configuration.ssh_config.hosts:
        # there are manually listed hosts, need to check them for existence
        active_instances = await list_active_remote_instances(session=session)

        existing_hosts = set()
        for instance in active_instances:
            # ignore instances belonging to the same fleet -- in-place update/recreate
            if current_fleet_id is not None and instance.fleet_id == current_fleet_id:
                continue
            instance_conn_info = get_instance_remote_connection_info(instance)
            assert instance_conn_info is not None
            existing_hosts.add(instance_conn_info.host)

        instances_already_in_fleet = []
        for new_instance in spec.configuration.ssh_config.hosts:
            hostname = new_instance if isinstance(new_instance, str) else new_instance.hostname
            if hostname in existing_hosts:
                instances_already_in_fleet.append(hostname)

        if instances_already_in_fleet:
            raise ServerClientError(
                msg=f"Instances [{', '.join(instances_already_in_fleet)}] are already assigned to a fleet."
            )


def _remove_fleet_spec_sensitive_info(spec: FleetSpec):
    if spec.configuration.ssh_config is not None:
        ssh_config = spec.configuration.ssh_config
        ssh_config.ssh_key = None
        if ssh_config.proxy_jump is not None:
            ssh_config.proxy_jump.ssh_key = None
        for host in spec.configuration.ssh_config.hosts:
            if not isinstance(host, str):
                host.ssh_key = None
                if host.proxy_jump is not None:
                    host.proxy_jump.ssh_key = None


def _validate_fleet_spec_and_set_defaults(spec: FleetSpec):
    # Callers do not reparse afterwards, so the defaults set here must not touch any field that
    # `ProfileParams` also declares — `spec.merged_profile` is computed at parse time and would
    # silently keep the pre-default value. Only `configuration.resources` is written, which
    # `ProfileParams` does not declare.
    # TODO: Make callers reparse if this changes.
    if spec.configuration.name is not None:
        validate_dstack_resource_name(spec.configuration.name)
    _validate_fleet_configuration_subtype_specific_fields(spec.configuration)
    if spec.configuration.ssh_config is not None:
        _validate_all_ssh_params_specified(spec.configuration.ssh_config)
        if spec.configuration.ssh_config.ssh_key is not None:
            _validate_ssh_key(spec.configuration.ssh_config.ssh_key)
        for host in spec.configuration.ssh_config.hosts:
            if isinstance(host, SSHHostParams) and host.ssh_key is not None:
                _validate_ssh_key(host.ssh_key)
        _validate_internal_ips(spec.configuration.ssh_config)
    _set_fleet_spec_defaults(spec)


def _validate_fleet_configuration_subtype_specific_fields(conf: FleetConfiguration):
    if conf.ssh_config is None and conf.nodes is None:
        raise ServerClientError("No ssh_config or nodes specified")
    if conf.ssh_config is not None and conf.nodes is not None:
        raise ServerClientError("ssh_config and nodes are mutually exclusive")
    subtype: str
    props_model: type[CoreModel]
    if conf.ssh_config is not None:
        subtype = "SSH"
        props_model = BackendFleetConfiguraionProps
    else:
        subtype = "Backend"
        props_model = SSHFleetConfigurationProps
    non_default_fields: list[str] = []
    for name, field in props_model.model_fields.items():
        # `FieldInfo` has no `.name` in pydantic v2, and `.default` is `PydanticUndefined` rather
        # than `None` for a required field — comparing against it directly would silently report
        # every required field as non-default. No props field is required today, but that would
        # arm itself the moment one is added.
        default = None if field.is_required() else field.get_default(call_default_factory=True)
        if getattr(conf, name) != default:
            non_default_fields.append(name)
    if non_default_fields:
        raise ServerClientError(
            f"{subtype} fleet configuration does not support the following fields:"
            f" {non_default_fields}"
        )
    return conf


def _set_fleet_spec_defaults(spec: FleetSpec):
    resources_spec = spec.configuration.resources
    if resources_spec is not None:
        set_default_gpu_spec(resources_spec)


def _validate_all_ssh_params_specified(ssh_config: SSHParams):
    for host in ssh_config.hosts:
        if isinstance(host, str):
            if ssh_config.ssh_key is None:
                raise ServerClientError(f"No ssh key specified for host {host}")
            if ssh_config.user is None:
                raise ServerClientError(f"No ssh user specified for host {host}")
        else:
            if ssh_config.ssh_key is None and host.ssh_key is None:
                raise ServerClientError(f"No ssh key specified for host {host.hostname}")
            if ssh_config.user is None and host.user is None:
                raise ServerClientError(f"No ssh user specified for host {host.hostname}")


def _validate_ssh_key(ssh_key: SSHKey):
    if ssh_key.private is None:
        raise ServerClientError("Private key not provided")
    try:
        ssh_utils.pkey_from_str(ssh_key.private)
    except ValueError:
        raise ServerClientError(
            "Unsupported key type. "
            "The key type should be RSA, ECDSA, or Ed25519 and should not be encrypted with passphrase."
        )


def _validate_internal_ips(ssh_config: SSHParams):
    internal_ips_num = 0
    for host in ssh_config.hosts:
        if not isinstance(host, str) and host.internal_ip is not None:
            internal_ips_num += 1
    if internal_ips_num != 0 and internal_ips_num != len(ssh_config.hosts):
        raise ServerClientError("internal_ip must be specified for all hosts")
    if internal_ips_num > 0 and ssh_config.network is not None:
        raise ServerClientError("internal_ip is mutually exclusive with network")


def _get_fleet_nodes_to_provision(spec: FleetSpec) -> int:
    if spec.configuration.nodes is None:
        return 0
    return spec.configuration.nodes.target


def _terminate_fleet_instances(
    session: AsyncSession,
    fleet_model: FleetModel,
    instance_nums: Optional[List[int]],
    actor: UserModel,
) -> bool:
    hint_instance_pipeline = False
    if is_fleet_in_use(fleet_model, instance_nums=instance_nums):
        if instance_nums is not None:
            raise ServerClientError(
                f"Failed to delete fleet {fleet_model.name} instances {instance_nums}. Fleet instances are in use."
            )
        raise ServerClientError(f"Failed to delete fleet {fleet_model.name}. Fleet is in use.")
    for instance in fleet_model.instances:
        if instance_nums is not None and instance.instance_num not in instance_nums:
            continue
        if is_placeholder_instance(instance):
            raise ServerClientError("Failed to delete instance while the job is provisioning.")
        if instance.status == InstanceStatus.TERMINATED:
            instance.deleted = True
        else:
            instance.termination_reason = InstanceTerminationReason.TERMINATED_BY_USER
            if instance.status != InstanceStatus.TERMINATING:
                instance.skip_min_processing_interval = True
                hint_instance_pipeline = True
            switch_instance_status(
                session,
                instance,
                InstanceStatus.TERMINATING,
                actor=events.UserActor.from_user(actor),
            )
    return hint_instance_pipeline
