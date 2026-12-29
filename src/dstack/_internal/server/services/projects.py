import re
import secrets
import uuid
from datetime import datetime
from typing import Awaitable, Callable, List, Optional, Tuple

from sqlalchemy import and_, delete, literal_column, or_, select, update
from sqlalchemy import func as safunc
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import QueryableAttribute, joinedload, load_only

from dstack._internal.core.backends.base.configurator import Configurator
from dstack._internal.core.backends.configurators import get_configurator
from dstack._internal.core.backends.dstack.models import (
    DSTACK_CREDS_TYPE,
    DstackBackendConfig,
    DstackBaseBackendConfig,
)
from dstack._internal.core.backends.models import BackendInfo
from dstack._internal.core.errors import ForbiddenError, ResourceExistsError, ServerClientError
from dstack._internal.core.models.projects import (
    Member,
    MemberPermissions,
    Project,
    ProjectHookConfig,
    ProjectsInfoList,
    ProjectsInfoListOrProjectsList,
)
from dstack._internal.core.models.runs import RunStatus
from dstack._internal.core.models.users import GlobalRole, ProjectRole
from dstack._internal.server.const import GLOBAL_EXPORTS_LOCK_NAMESPACE
from dstack._internal.server.db import get_db, is_db_postgres, is_db_sqlite
from dstack._internal.server.models import (
    BackendModel,
    ExportModel,
    FleetModel,
    ImportModel,
    MemberModel,
    ProjectModel,
    RunModel,
    UserModel,
    VolumeModel,
)
from dstack._internal.server.schemas.projects import MemberSetting
from dstack._internal.server.services import events, users
from dstack._internal.server.services import templates as templates_service
from dstack._internal.server.services.backends.store import (
    get_backend_config_with_creds_from_backend_model,
    get_backend_config_without_creds_from_backend_model,
)
from dstack._internal.server.services.locking import (
    get_locker,
    string_to_lock_id,
)
from dstack._internal.server.services.permissions import get_default_permissions
from dstack._internal.server.settings import DEFAULT_PROJECT_NAME
from dstack._internal.utils import crypto
from dstack._internal.utils.common import get_current_datetime, run_async
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


async def get_or_create_default_project(
    session: AsyncSession,
    user: UserModel,
) -> Tuple[Project, bool]:
    default_project = await get_project_by_name(
        session=session,
        project_name=DEFAULT_PROJECT_NAME,
    )
    if default_project is not None:
        return default_project, False
    default_project = await create_project(
        session=session,
        user=user,
        project_name=DEFAULT_PROJECT_NAME,
    )
    return default_project, True


async def list_user_accessible_projects(
    session: AsyncSession,
    user: UserModel,
    include_not_joined: bool,
    return_total_count: bool,
    name_pattern: Optional[str],
    prev_created_at: Optional[datetime],
    prev_id: Optional[uuid.UUID],
    limit: int,
    ascending: bool,
    username: Optional[str] = None,
) -> ProjectsInfoListOrProjectsList:
    """
    Returns all projects accessible to the authenticated `user`:
    - All projects for global admins
    - Projects where user is a member (public or private)
    - if `include_not_joined`: Public projects where user is NOT a member

    `username` optionally filters to projects owned or joined by the profile user and
    includes only their membership. Access is still checked for `user`.
    """
    filters = [ProjectModel.deleted == False]
    user_id = None
    if username is not None:
        user_id = select(UserModel.id).where(UserModel.name == username).scalar_subquery()
        # TODO: Add a members.user_id index for this filter and global run/event lists;
        # these lookups can scan the membership table as it grows.
        filters.append(
            or_(
                ProjectModel.owner_id == user_id,
                ProjectModel.id.in_(
                    select(MemberModel.project_id).where(MemberModel.user_id == user_id)
                ),
            )
        )
    if name_pattern:
        name_pattern = name_pattern.replace("_", "/_")
        filters.append(ProjectModel.name.ilike(f"%{name_pattern}%", escape="/"))
    stmt = select(ProjectModel).where(*filters)
    if user.global_role != GlobalRole.ADMIN:
        stmt = stmt.outerjoin(
            MemberModel,
            onclause=and_(
                MemberModel.project_id == ProjectModel.id,
                MemberModel.user_id == user.id,
            ),
        )
        if include_not_joined:
            stmt = stmt.where(
                or_(
                    ProjectModel.is_public == True,
                    MemberModel.user_id.is_not(None),
                )
            )
        else:
            stmt = stmt.where(MemberModel.user_id.is_not(None))
    pagination_filters = []
    if prev_created_at is not None:
        if ascending:
            if prev_id is None:
                pagination_filters.append(ProjectModel.created_at > prev_created_at)
            else:
                # Redundant with the OR below, but unlike the OR it lets the database
                # start the index scan at the cursor instead of scanning from the start.
                pagination_filters.append(ProjectModel.created_at >= prev_created_at)
                pagination_filters.append(
                    or_(
                        ProjectModel.created_at > prev_created_at,
                        and_(
                            ProjectModel.created_at == prev_created_at, ProjectModel.id < prev_id
                        ),
                    )
                )
        else:
            if prev_id is None:
                pagination_filters.append(ProjectModel.created_at < prev_created_at)
            else:
                pagination_filters.append(ProjectModel.created_at <= prev_created_at)
                pagination_filters.append(
                    or_(
                        ProjectModel.created_at < prev_created_at,
                        and_(
                            ProjectModel.created_at == prev_created_at, ProjectModel.id > prev_id
                        ),
                    )
                )
    order_by = (ProjectModel.created_at.desc(), ProjectModel.id)
    if ascending:
        order_by = (ProjectModel.created_at.asc(), ProjectModel.id.desc())
    total_count = None
    if return_total_count:
        res = await session.execute(stmt.with_only_columns(safunc.count(literal_column("1"))))
        total_count = res.scalar_one()
    options = [joinedload(ProjectModel.owner)]
    if user_id is not None:
        options.append(joinedload(ProjectModel.members.and_(MemberModel.user_id == user_id)))
    res = await session.execute(
        stmt.where(*pagination_filters).order_by(*order_by).limit(limit).options(*options)
    )
    project_models = res.unique().scalars().all()
    projects = [
        project_model_to_project(p, include_backends=False, include_members=user_id is not None)
        for p in project_models
    ]
    if total_count is None:
        return projects
    return ProjectsInfoList(total_count=total_count, projects=projects)


async def get_project_by_name(
    session: AsyncSession,
    project_name: str,
) -> Optional[Project]:
    project_model = await get_project_model_by_name(session=session, project_name=project_name)
    if project_model is None:
        return None
    return project_model_to_project(project_model)


async def create_project(
    session: AsyncSession,
    user: UserModel,
    project_name: str,
    is_public: bool = False,
    templates_repo: Optional[str] = None,
    config: Optional[ProjectHookConfig] = None,
) -> Project:
    user_permissions = users.get_user_permissions(user)
    if not user_permissions.can_create_projects:
        raise ForbiddenError("User cannot create projects")
    project = await get_project_model_by_name(
        session=session, project_name=project_name, ignore_case=True
    )
    if project is not None:
        raise ResourceExistsError()
    await _check_projects_quota(session=session, user=user)
    project = await create_project_model(
        session=session,
        owner=user,
        project_name=project_name,
        is_public=is_public,
        templates_repo=templates_repo,
    )
    await add_project_member(
        session=session,
        project=project,
        user=user,
        project_role=ProjectRole.ADMIN,
        member_num=0,
    )
    project_model = await get_project_model_by_name_or_error(
        session=session, project_name=project_name
    )
    for hook in _CREATE_PROJECT_HOOKS:
        await hook(session, project_model, config)
    # a hook may change project
    session.expire(project_model)
    project_model = await get_project_model_by_name_or_error(
        session=session, project_name=project_name
    )
    return project_model_to_project(project_model)


async def update_project(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    is_public: Optional[bool] = None,
    templates_repo: Optional[str] = None,
    reset_templates_repo: bool = False,
    allow_marketplace_fleet_imports: Optional[bool] = None,
    owner: Optional[str] = None,
):
    updated_fields = []
    if owner is not None and owner != project.owner.name:
        await _update_project_owner(session=session, user=user, project=project, username=owner)
        updated_fields.append(f"owner={owner}")
    if is_public is not None and is_public != project.is_public:
        project.is_public = is_public
        updated_fields.append(f"is_public={is_public}")
    if (
        allow_marketplace_fleet_imports is not None
        and allow_marketplace_fleet_imports != project.allow_marketplace_fleet_imports
    ):
        project.allow_marketplace_fleet_imports = allow_marketplace_fleet_imports
        updated_fields.append(f"allow_marketplace_fleet_imports={allow_marketplace_fleet_imports}")

    update_templates_repo, new_templates_repo = await _resolve_new_templates_repo(
        project=project,
        templates_repo=templates_repo,
        reset_templates_repo=reset_templates_repo,
    )
    if update_templates_repo:
        templates_service.invalidate_templates_cache(
            project.id, project.templates_repo, new_templates_repo
        )
        project.templates_repo = new_templates_repo
        updated_fields.append(f"templates_repo={new_templates_repo}")
    events.emit(
        session,
        f"Project updated. Updated fields: {', '.join(updated_fields) or '<none>'}",
        actor=events.UserActor.from_user(user),
        targets=[events.Target.from_model(project)],
    )
    await session.commit()


async def delete_projects(
    session: AsyncSession,
    user: UserModel,
    projects_names: List[str],
):
    if user.global_role != GlobalRole.ADMIN:
        user_projects = await list_member_project_models(
            session=session, user=user, include_members=True
        )
        user_project_names = [p.name for p in user_projects]
        for project_name in projects_names:
            if project_name not in user_project_names:
                raise ForbiddenError()
        projects_to_delete = [p for p in user_projects if p.name in projects_names]
        for project in projects_to_delete:
            if not _is_project_admin(user=user, project=project):
                raise ForbiddenError()

    res = await session.execute(
        select(ProjectModel)
        .where(
            ProjectModel.name.in_(projects_names),
            ProjectModel.deleted == False,
        )
        .options(load_only(ProjectModel.id, ProjectModel.name))
    )
    projects = res.scalars().all()
    if len(projects) != len(projects_names):
        raise ServerClientError("Failed to delete non-existent projects")

    for p in projects:
        # FIXME: The checks are not under lock,
        # so there can be dangling active resources due to race conditions.
        await _check_project_has_active_resources(session=session, project_id=p.id)

    project_ids = {p.id for p in projects}
    timestamp = str(int(get_current_datetime().timestamp()))
    updates = []
    for p in projects:
        updates.append(
            {
                "id": p.id,
                "name": f"_deleted_{timestamp}_{secrets.token_hex(8)}",
                "original_name": p.name,
                "deleted": True,
            }
        )
        events.emit(
            session,
            "Project deleted",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(p)],
        )
    await session.execute(update(ProjectModel), updates)
    await session.execute(delete(ExportModel).where(ExportModel.project_id.in_(project_ids)))
    await session.execute(delete(ImportModel).where(ImportModel.project_id.in_(project_ids)))
    await session.commit()


async def set_project_members(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    members: List[MemberSetting],
):
    usernames = {m.username for m in members}
    if len(usernames) != len(members):
        raise ServerClientError("Cannot add same user multiple times")

    project = await get_project_model_by_name_or_error(
        session=session,
        project_name=project.name,
    )
    project_role = get_user_project_role(user=user, project=project)
    if user.global_role != GlobalRole.ADMIN and project_role == ProjectRole.MANAGER:
        new_admins_members = {
            (m.username, m.project_role) for m in members if m.project_role == ProjectRole.ADMIN
        }
        current_admins_members = {
            (m.user.name, m.project_role)
            for m in project.members
            if m.project_role == ProjectRole.ADMIN
        }
        if new_admins_members != current_admins_members:
            raise ForbiddenError("Access denied: changing project admins")

    # FIXME: potentially long write transaction
    # clear_project_members() issues DELETE without commit
    await clear_project_members(session=session, project=project)
    names = [m.username for m in members]
    res = await session.execute(
        select(UserModel).where(
            (UserModel.name.in_(names)) | (UserModel.email.in_(names)),
            UserModel.deleted == False,
        )
    )
    users = res.scalars().all()
    username_to_user = {user.name: user for user in users}
    email_to_user = {user.email: user for user in users if user.email}
    for i, member in enumerate(members):
        user_to_add = username_to_user.get(member.username) or email_to_user.get(member.username)
        if user_to_add is None:
            continue
        await add_project_member(
            session=session,
            project=project,
            user=user_to_add,
            project_role=member.project_role,
            member_num=i,
            commit=False,
        )
    await session.commit()


async def add_project_members(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    members: List[MemberSetting],
):
    """Add multiple members to a project."""
    usernames = {m.username for m in members}
    if len(usernames) != len(members):
        raise ServerClientError("Cannot add same user multiple times")

    project = await get_project_model_by_name_or_error(
        session=session,
        project_name=project.name,
    )
    requesting_user_role = get_user_project_role(user=user, project=project)

    is_self_join_to_public = (
        len(members) == 1
        and project.is_public
        and (members[0].username == user.name or members[0].username == user.email)
        and requesting_user_role is None
    )

    if not is_self_join_to_public:
        if user.global_role != GlobalRole.ADMIN and requesting_user_role not in [
            ProjectRole.ADMIN,
            ProjectRole.MANAGER,
        ]:
            raise ForbiddenError("Access denied: insufficient permissions to add members")

        if user.global_role != GlobalRole.ADMIN and requesting_user_role == ProjectRole.MANAGER:
            for member in members:
                if member.project_role == ProjectRole.ADMIN:
                    raise ForbiddenError(
                        "Access denied: only global admins can add project admins"
                    )
    else:
        if members[0].project_role != ProjectRole.USER:
            raise ForbiddenError("Access denied: can only join public projects as user role")

    res = await session.execute(
        select(UserModel).where(
            (UserModel.name.in_(usernames)) | (UserModel.email.in_(usernames)),
            UserModel.deleted == False,
        )
    )
    users_found = res.scalars().all()

    username_to_user = {user.name: user for user in users_found}
    email_to_user = {user.email: user for user in users_found if user.email}

    member_by_user_id = {m.user_id: m for m in project.members}

    for member_setting in members:
        user_to_add = username_to_user.get(member_setting.username) or email_to_user.get(
            member_setting.username
        )
        if user_to_add is None:
            raise ServerClientError(f"User not found: {member_setting.username}")

        if user_to_add.id in member_by_user_id:
            existing_member = member_by_user_id[user_to_add.id]
            if existing_member.project_role != member_setting.project_role:
                existing_member.project_role = member_setting.project_role
        else:
            await add_project_member(
                session=session,
                project=project,
                user=user_to_add,
                project_role=member_setting.project_role,
                member_num=None,
                commit=False,
            )

    await session.commit()


async def add_project_member(
    session: AsyncSession,
    project: ProjectModel,
    user: UserModel,
    project_role: ProjectRole,
    member_num: Optional[int] = None,
    commit: bool = True,
) -> MemberModel:
    member = MemberModel(
        user_id=user.id,
        project_id=project.id,
        project_role=project_role,
        member_num=member_num,
    )
    session.add(member)
    if commit:
        await session.commit()
    return member


async def clear_project_members(
    session: AsyncSession,
    project: ProjectModel,
):
    await session.execute(delete(MemberModel).where(MemberModel.project_id == project.id))


async def list_user_project_models(
    session: AsyncSession,
    user: UserModel,
    only_names: bool = False,
    include_members: bool = False,
    project_names: Optional[List[str]] = None,
) -> List[ProjectModel]:
    load_only_attrs = []
    if only_names:
        load_only_attrs += [ProjectModel.id, ProjectModel.name]
    if user.global_role == GlobalRole.ADMIN:
        return await list_project_models(
            session=session,
            load_only_attrs=load_only_attrs,
            include_members=include_members,
            project_names=project_names,
        )
    return await list_member_project_models(
        session=session,
        user=user,
        load_only_attrs=load_only_attrs,
        include_members=include_members,
        project_names=project_names,
    )


async def list_member_project_models(
    session: AsyncSession,
    user: UserModel,
    include_members: bool = False,
    load_only_attrs: Optional[List[QueryableAttribute]] = None,
    project_names: Optional[List[str]] = None,
) -> List[ProjectModel]:
    """
    List project models for a user where they are a member.
    """
    options = []
    if include_members:
        options.append(joinedload(ProjectModel.members))
    if load_only_attrs:
        options.append(load_only(*load_only_attrs))
    filters = [
        MemberModel.project_id == ProjectModel.id,
        MemberModel.user_id == user.id,
        ProjectModel.deleted == False,
    ]
    if project_names is not None:
        filters.append(ProjectModel.name.in_(project_names))
    res = await session.execute(select(ProjectModel).where(*filters).options(*options))
    return list(res.scalars().unique().all())


async def list_user_owned_project_models(
    session: AsyncSession, user: UserModel, include_deleted: bool = False
) -> List[ProjectModel]:
    filters = [
        ProjectModel.owner_id == user.id,
        ProjectModel.deleted == False,
    ]
    if not include_deleted:
        filters.append(ProjectModel.deleted == False)
    res = await session.execute(select(ProjectModel).where(*filters))
    return list(res.scalars().all())


async def list_project_models(
    session: AsyncSession,
    load_only_attrs: Optional[List[QueryableAttribute]] = None,
    include_members: bool = False,
    project_names: Optional[List[str]] = None,
) -> List[ProjectModel]:
    options = []
    if include_members:
        options.append(joinedload(ProjectModel.members))
    if load_only_attrs:
        options.append(load_only(*load_only_attrs))
    filters = [ProjectModel.deleted == False]
    if project_names is not None:
        filters.append(ProjectModel.name.in_(project_names))
    res = await session.execute(select(ProjectModel).where(*filters).options(*options))
    return list(res.scalars().unique().all())


# TODO: Do not load ProjectModel.backends and ProjectModel.members by default when getting project


async def get_project_model_by_name(
    session: AsyncSession, project_name: str, ignore_case: bool = True
) -> Optional[ProjectModel]:
    filters = [ProjectModel.deleted == False]
    if ignore_case:
        filters.append(safunc.lower(ProjectModel.name) == safunc.lower(project_name))
    else:
        filters.append(ProjectModel.name == project_name)
    res = await session.execute(
        select(ProjectModel)
        .where(*filters)
        .options(joinedload(ProjectModel.owner))
        .options(joinedload(ProjectModel.backends))
        .options(joinedload(ProjectModel.members))
    )
    return res.unique().scalar()


async def get_project_model_by_name_or_error(
    session: AsyncSession,
    project_name: str,
) -> ProjectModel:
    res = await session.execute(
        select(ProjectModel)
        .where(
            ProjectModel.name == project_name,
            ProjectModel.deleted == False,
        )
        .options(joinedload(ProjectModel.owner))
        .options(joinedload(ProjectModel.backends))
        .options(joinedload(ProjectModel.members))
    )
    return res.unique().scalar_one()


async def create_project_model(
    session: AsyncSession,
    owner: UserModel,
    project_name: str,
    is_public: bool = False,
    templates_repo: Optional[str] = None,
) -> ProjectModel:
    validate_project_name(project_name)
    templates_repo = await _normalize_templates_repo_url(templates_repo)
    private_bytes, public_bytes = await run_async(
        crypto.generate_rsa_key_pair_bytes, f"{project_name}@dstack"
    )
    project = ProjectModel(
        id=uuid.uuid4(),
        owner_id=owner.id,
        name=project_name,
        ssh_private_key=private_bytes.decode(),
        ssh_public_key=public_bytes.decode(),
        is_public=is_public,
        templates_repo=templates_repo,
    )

    if is_db_sqlite():
        # Start new transaction to see committed changes after lock
        await session.commit()
    elif is_db_postgres():
        await session.execute(
            select(safunc.pg_advisory_xact_lock(string_to_lock_id(GLOBAL_EXPORTS_LOCK_NAMESPACE)))
        )
    global_exports_lock, _ = get_locker(get_db().dialect_name).get_lockset(
        GLOBAL_EXPORTS_LOCK_NAMESPACE
    )

    async with global_exports_lock:
        res = await session.execute(select(ExportModel.id).where(ExportModel.is_global == True))
        for export_id in res.scalars().all():
            session.add(ImportModel(project=project, export_id=export_id))
        session.add(project)
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(owner),
            targets=[events.Target.from_model(project)],
        )
        await session.commit()
    return project


def get_user_project_role(user: UserModel, project: ProjectModel) -> Optional[ProjectRole]:
    for member in project.members:
        if member.user_id == user.id:
            return member.project_role
    return None


def get_member(user: UserModel, project: ProjectModel) -> Optional[MemberModel]:
    for member in project.members:
        if member.user_id == user.id:
            return member
    return None


def project_model_to_project(
    project_model: ProjectModel,
    include_backends: bool = True,
    include_members: bool = True,
) -> Project:
    members = []
    if include_members:
        for m in project_model.members:
            members.append(
                Member(
                    user=users.user_model_to_user(m.user),
                    project_role=m.project_role,
                    permissions=get_member_permissions(m),
                )
            )
    backends = []
    if include_backends:
        for b in project_model.backends:
            configurator = get_configurator(b.type)
            if configurator is None:
                logger.warning("Configurator for backend %s not found", b.type)
                continue
            if not b.auth.decrypted:
                logger.warning(
                    "Failed to decrypt creds for %s backend. Backend will be ignored.",
                    b.type.value,
                )
                continue
            backend_config = get_backend_config_without_creds_from_backend_model(configurator, b)
            if isinstance(backend_config, DstackBackendConfig):
                for backend_type in backend_config.base_backends:
                    backends.append(
                        BackendInfo(
                            name=backend_type,
                            config=DstackBaseBackendConfig(type=backend_type),
                            creds_type=DSTACK_CREDS_TYPE,
                        )
                    )
            else:
                backends.append(
                    BackendInfo(
                        name=b.type,
                        config=backend_config,
                        creds_type=_get_backend_creds_type(configurator, b),
                    )
                )
    return Project(
        project_id=project_model.id,
        project_name=project_model.name,
        owner=users.user_model_to_user(project_model.owner),
        created_at=project_model.created_at,
        backends=backends,
        members=members,
        is_public=project_model.is_public,
        allow_marketplace_fleet_imports=project_model.allow_marketplace_fleet_imports,
        **(
            {"templates_repo": project_model.templates_repo}
            if project_model.templates_repo is not None
            else {}
        ),
    )


def _get_backend_creds_type(
    configurator: Configurator, backend_model: BackendModel
) -> Optional[str]:
    config = get_backend_config_with_creds_from_backend_model(configurator, backend_model)
    creds = getattr(config, "creds", None)
    return getattr(creds, "type", None)


def get_member_permissions(member_model: MemberModel) -> MemberPermissions:
    default_permissions = get_default_permissions()
    user_model = member_model.user
    can_manage_ssh_fleets = True
    if not default_permissions.allow_non_admins_manage_ssh_fleets:
        if (
            user_model.global_role != GlobalRole.ADMIN
            and member_model.project_role != ProjectRole.ADMIN
        ):
            can_manage_ssh_fleets = False
    can_manage_secrets = (
        user_model.global_role == GlobalRole.ADMIN
        or member_model.project_role == ProjectRole.ADMIN
        or (
            member_model.project_role == ProjectRole.MANAGER
            and default_permissions.allow_managers_manage_secrets
        )
    )
    return MemberPermissions(
        can_manage_ssh_fleets=can_manage_ssh_fleets,
        can_manage_secrets=can_manage_secrets,
    )


def validate_project_name(project_name: str):
    if not is_valid_project_name(project_name):
        raise ServerClientError("Project name should match regex '^[a-zA-Z0-9-_]{1,50}$'")


def is_valid_project_name(project_name: str) -> bool:
    return re.match("^[a-zA-Z0-9-_]{1,50}$", project_name) is not None


async def _normalize_templates_repo_url(templates_repo: Optional[str]) -> Optional[str]:
    if templates_repo is None:
        return None
    templates_repo = templates_repo.strip()
    if templates_repo == "":
        return None
    try:
        await run_async(templates_service.validate_templates_repo_access, templates_repo)
    except ValueError as e:
        raise ServerClientError(str(e))
    return templates_repo


async def _resolve_new_templates_repo(
    project: ProjectModel,
    templates_repo: Optional[str],
    reset_templates_repo: bool,
) -> Tuple[bool, Optional[str]]:
    if reset_templates_repo:
        return project.templates_repo is not None, None
    if templates_repo is None:
        return False, None
    normalized_templates_repo = await _normalize_templates_repo_url(templates_repo)
    if normalized_templates_repo is None:
        return False, None
    if normalized_templates_repo == project.templates_repo:
        return False, None
    return True, normalized_templates_repo


_CREATE_PROJECT_HOOKS = []


def register_create_project_hook(
    func: Callable[[AsyncSession, ProjectModel, Optional[ProjectHookConfig]], Awaitable[None]],
):
    _CREATE_PROJECT_HOOKS.append(func)


_UPDATE_PROJECT_OWNER_HOOKS: list[
    Callable[[AsyncSession, ProjectModel, UserModel], Awaitable[None]]
] = []


def register_update_project_owner_hook(
    func: Callable[[AsyncSession, ProjectModel, UserModel], Awaitable[None]],
):
    """
    Registers a hook called with the project and the new owner before the project owner
    is changed. The hook rejects the change by raising `ServerClientError`.
    """
    _UPDATE_PROJECT_OWNER_HOOKS.append(func)


async def _update_project_owner(
    session: AsyncSession, user: UserModel, project: ProjectModel, username: str
):
    if user.global_role != GlobalRole.ADMIN:
        raise ForbiddenError("Access denied: only global admins can change the project owner")
    new_owner = None
    for member in project.members:
        if member.user.name == username and member.project_role == ProjectRole.ADMIN:
            new_owner = member.user
    if new_owner is None:
        raise ServerClientError(f"User is not an admin of this project: {username}")
    for hook in _UPDATE_PROJECT_OWNER_HOOKS:
        await hook(session, project, new_owner)
    project.owner = new_owner


async def _check_projects_quota(session: AsyncSession, user: UserModel):
    if user.global_role == GlobalRole.ADMIN:
        return
    owned_projects = await list_user_owned_project_models(session=session, user=user)
    if len(owned_projects) >= user.projects_quota:
        raise ServerClientError("User project quota exceeded")


def _is_project_admin(
    user: UserModel,
    project: ProjectModel,
) -> bool:
    if user.id == project.owner_id:
        return True

    for m in project.members:
        if user.id == m.user_id:
            if m.project_role == ProjectRole.ADMIN:
                return True
    return False


async def _check_project_has_active_resources(session: AsyncSession, project_id: uuid.UUID):
    res = await session.execute(
        select(RunModel.run_name).where(
            RunModel.project_id == project_id,
            RunModel.status.not_in(RunStatus.finished_statuses()),
        )
    )
    run_names = list(res.scalars().all())
    if len(run_names) > 0:
        raise ServerClientError(f"Failed to delete project with active runs: {run_names}")
    res = await session.execute(
        select(FleetModel.name).where(
            FleetModel.project_id == project_id,
            FleetModel.deleted.is_(False),
        )
    )
    fleet_names = list(res.scalars().all())
    if len(fleet_names) > 0:
        raise ServerClientError(f"Failed to delete project with active fleets: {fleet_names}")
    res = await session.execute(
        select(VolumeModel.name).where(
            VolumeModel.project_id == project_id,
            VolumeModel.deleted.is_(False),
        )
    )
    volume_names = list(res.scalars().all())
    if len(volume_names) > 0:
        raise ServerClientError(f"Failed to delete project with active volumes: {volume_names}")


async def remove_project_members(
    session: AsyncSession,
    user: UserModel,
    project: ProjectModel,
    usernames: List[str],
):
    """Remove multiple members from a project."""
    project = await get_project_model_by_name_or_error(
        session=session,
        project_name=project.name,
    )
    requesting_user_role = get_user_project_role(user=user, project=project)

    is_self_leave = (
        len(usernames) == 1
        and (usernames[0] == user.name or usernames[0] == user.email)
        and requesting_user_role is not None
    )

    if not is_self_leave:
        if user.global_role != GlobalRole.ADMIN and requesting_user_role not in [
            ProjectRole.ADMIN,
            ProjectRole.MANAGER,
        ]:
            raise ForbiddenError("Access denied: insufficient permissions to remove members")

    res = await session.execute(
        select(UserModel).where(
            (UserModel.name.in_(usernames)) | (UserModel.email.in_(usernames)),
            UserModel.deleted == False,
        )
    )
    users_found = res.scalars().all()

    username_to_user = {user.name: user for user in users_found}
    email_to_user = {user.email: user for user in users_found if user.email}

    member_by_user_id = {m.user_id: m for m in project.members}

    members_to_remove = []
    admin_removals = 0

    for username in usernames:
        user_to_remove = username_to_user.get(username) or email_to_user.get(username)
        if user_to_remove is None:
            raise ServerClientError(f"User not found: {username}")

        if user_to_remove.id not in member_by_user_id:
            raise ServerClientError(f"User is not a member of this project: {username}")

        member_to_remove = member_by_user_id[user_to_remove.id]

        if member_to_remove.project_role == ProjectRole.ADMIN:
            if is_self_leave:
                total_admins = sum(
                    1 for member in project.members if member.project_role == ProjectRole.ADMIN
                )
                if total_admins <= 1:
                    raise ServerClientError("Cannot leave project: you are the last admin")
            else:
                if user.global_role != GlobalRole.ADMIN:
                    raise ForbiddenError(
                        f"Access denied: only global admins can remove project admins (user: {username})"
                    )
            admin_removals += 1

        members_to_remove.append(member_to_remove)

    if not is_self_leave:
        total_admins = sum(
            1 for member in project.members if member.project_role == ProjectRole.ADMIN
        )
        if admin_removals > 0 and admin_removals >= total_admins:
            raise ServerClientError("Cannot remove all project admins")

    for member in members_to_remove:
        await session.delete(member)

    await session.commit()
