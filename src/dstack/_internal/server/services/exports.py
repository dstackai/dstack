from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager, nullcontext
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dstack._internal.core.errors import (
    ForbiddenError,
    ResourceExistsError,
    ResourceNotExistsError,
    ServerClientError,
)
from dstack._internal.core.models.exports import (
    Export,
    ExportedFleet,
    ExportedFleetPolicy,
    ExportedGateway,
    ExportedModel,
    ExportImport,
    ListExportsResponse,
)
from dstack._internal.core.models.users import GlobalRole
from dstack._internal.core.services import validate_dstack_resource_name
from dstack._internal.server import settings
from dstack._internal.server.const import GLOBAL_EXPORTS_LOCK_NAMESPACE
from dstack._internal.server.db import get_db, is_db_postgres, is_db_sqlite
from dstack._internal.server.models import (
    ExportedFleetModel,
    ExportedGatewayModel,
    ExportedModelModel,
    ExportModel,
    FleetModel,
    GatewayModel,
    ImportModel,
    ProjectModel,
    ProjectRole,
    UserModel,
)
from dstack._internal.server.services.exported_models import check_can_export_models
from dstack._internal.server.services.fleets import get_fleet_spec, list_project_fleet_models
from dstack._internal.server.services.gateways import list_project_gateway_models
from dstack._internal.server.services.locking import get_locker, string_to_lock_id
from dstack._internal.server.services.projects import (
    get_user_project_role,
    list_project_models,
    list_user_project_models,
)

_EXPORTS_ENABLED = False


def are_exports_enabled() -> bool:
    return _EXPORTS_ENABLED


def enable_exports() -> None:
    """Extension point for alternative dstack versions."""
    global _EXPORTS_ENABLED
    _EXPORTS_ENABLED = True


EXPORTS_NOT_SUPPORTED_MESSAGE = (
    "This dstack server does not support exports."
    " Export support is available in dstack Sky and dstack Factory."
)
EXPORTS_PHASE_OUT_MESSAGE = (
    "Exports are being phased out in the dstack server version you are running."
    " No new exports can be created, and existing exports can no longer be extended."
    " A future dstack release will automatically remove any remaining exports."
    " Please adjust your project organization to avoid relying on exports,"
    " or switch to dstack Sky or dstack Factory for full export support."
)


@asynccontextmanager
async def get_export_model_by_name_for_update(
    session: AsyncSession, project: ProjectModel, name: str
) -> AsyncGenerator[Optional[ExportModel], None]:
    """
    Fetch export from the database and lock it for update.

    **NOTE**: commit changes to the database before exiting from this context manager,
              so that in-memory locks are only released after commit.
    """
    filters = [
        ExportModel.project_id == project.id,
        ExportModel.name == name,
    ]
    res = await session.execute(select(ExportModel.id).where(*filters))
    export_id = res.scalars().one_or_none()
    if not export_id:
        yield None
    else:
        async with get_locker(get_db().dialect_name).lock_ctx(
            ExportModel.__tablename__, [export_id]
        ):
            # Refetch after lock
            res = await session.execute(
                select(ExportModel)
                .where(ExportModel.id == export_id, *filters)
                .options(
                    selectinload(
                        ExportModel.imports.and_(
                            ImportModel.project.has(ProjectModel.deleted == False)
                        )
                    )
                    .joinedload(ImportModel.project)
                    .load_only(ProjectModel.name),
                    selectinload(
                        ExportModel.exported_fleets.and_(
                            ExportedFleetModel.fleet.has(FleetModel.deleted == False)
                        )
                    )
                    .joinedload(ExportedFleetModel.fleet)
                    .load_only(FleetModel.name, FleetModel.spec),
                    selectinload(ExportModel.exported_gateways)
                    .joinedload(ExportedGatewayModel.gateway)
                    .load_only(GatewayModel.name),
                    selectinload(ExportModel.exported_models),
                )
                .with_for_update(key_share=True)
            )
            yield res.scalars().one_or_none()


async def export_exists(session: AsyncSession, project: ProjectModel, name: str) -> bool:
    res = await session.execute(
        select(func.count())
        .select_from(ExportModel)
        .where(ExportModel.project_id == project.id, ExportModel.name == name)
    )
    return res.scalar_one() > 0


async def create_export(
    session: AsyncSession,
    project: ProjectModel,
    user: UserModel,
    name: str,
    is_global: bool,
    importer_project_names: list[str],
    exported_fleet_names: list[str],
    exported_gateway_names: list[str],
    exported_model_names: list[str],
) -> Export:
    if not are_exports_enabled():
        raise ServerClientError(EXPORTS_NOT_SUPPORTED_MESSAGE)
    validate_dstack_resource_name(name)
    if is_global and importer_project_names:
        raise ServerClientError(
            "Do not specify any importer projects when creating a global export."
            " Global exports are automatically imported in all projects"
        )

    export_names_lock_namespace = f"export_names_{project.name}"
    if is_db_sqlite():
        # Start new transaction to see committed changes after lock
        await session.commit()
    elif is_db_postgres():
        await session.execute(
            select(func.pg_advisory_xact_lock(string_to_lock_id(export_names_lock_namespace)))
        )
    export_names_lock, _ = get_locker(get_db().dialect_name).get_lockset(
        export_names_lock_namespace
    )

    if is_global:
        if is_db_sqlite():
            # Start new transaction to see committed changes after lock
            await session.commit()
        elif is_db_postgres():
            await session.execute(
                select(
                    func.pg_advisory_xact_lock(string_to_lock_id(GLOBAL_EXPORTS_LOCK_NAMESPACE))
                )
            )
        global_exports_lock, _ = get_locker(get_db().dialect_name).get_lockset(
            GLOBAL_EXPORTS_LOCK_NAMESPACE
        )
    else:
        global_exports_lock = nullcontext()

    async with export_names_lock, global_exports_lock:
        if await export_exists(session, project, name):
            raise ResourceExistsError(
                f"Export {name!r} already exists in project {project.name!r}"
            )
        export = ExportModel(
            name=name,
            project=project,
            is_global=False,
            imports=[],
            exported_fleets=[],
            exported_gateways=[],
            exported_models=[],
        )
        await add_importer_projects(session, user, export, importer_project_names)
        await add_exported_fleets(session, export, exported_fleet_names)
        await add_exported_gateways(session, export, exported_gateway_names)
        await add_exported_models(session, export, exported_model_names)
        if is_global:
            await set_as_global(session, export, user)
        await _check_importers_have_same_policies(session, export)
        session.add(export)
        await session.commit()
    return export_model_to_export(export)


async def update_export(
    session: AsyncSession,
    project: ProjectModel,
    user: UserModel,
    name: str,
    set_global: bool,
    unset_global: bool,
    add_importer_project_names: list[str],
    remove_importer_project_names: list[str],
    add_exported_fleet_names: list[str],
    remove_exported_fleet_names: list[str],
    add_exported_gateway_names: list[str],
    remove_exported_gateway_names: list[str],
    add_exported_model_names: list[str],
    remove_exported_model_names: list[str],
) -> Export:
    if set_global:
        if is_db_sqlite():
            # Start new transaction to see committed changes after lock
            await session.commit()
        elif is_db_postgres():
            await session.execute(
                select(
                    func.pg_advisory_xact_lock(string_to_lock_id(GLOBAL_EXPORTS_LOCK_NAMESPACE))
                )
            )
        global_exports_lock, _ = get_locker(get_db().dialect_name).get_lockset(
            GLOBAL_EXPORTS_LOCK_NAMESPACE
        )
    else:
        global_exports_lock = nullcontext()

    async with (
        global_exports_lock,
        get_export_model_by_name_for_update(session, project, name) as export,
    ):
        if export is None:
            raise ResourceNotExistsError(f"Export {name!r} not found in project {project.name!r}")

        if not are_exports_enabled() and any(
            (
                add_importer_project_names,
                add_exported_fleet_names,
                add_exported_gateway_names,
                add_exported_model_names,
                set_global,
            )
        ):
            raise ServerClientError(EXPORTS_PHASE_OUT_MESSAGE)
        if (
            not set_global
            and not unset_global
            and not add_importer_project_names
            and not remove_importer_project_names
            and not add_exported_fleet_names
            and not remove_exported_fleet_names
            and not add_exported_gateway_names
            and not remove_exported_gateway_names
            and not add_exported_model_names
            and not remove_exported_model_names
        ):
            raise ServerClientError("No changes specified")
        if set_global and unset_global:
            raise ServerClientError("Cannot set and unset global at the same time")
        if (set_global or unset_global) and (
            add_importer_project_names or remove_importer_project_names
        ):
            raise ServerClientError(
                "Cannot change global status and add/remove importers at the same time"
            )

        add_importer_project_names = list(map(str.lower, add_importer_project_names))
        remove_importer_project_names = list(map(str.lower, remove_importer_project_names))

        add_remove_conflict_projects = set(add_importer_project_names) & set(
            remove_importer_project_names
        )
        if add_remove_conflict_projects:
            raise ServerClientError(
                f"Projects {add_remove_conflict_projects} are listed for both addition and removal."
                " Cannot add and remove at the same time"
            )
        add_remove_conflict_fleets = set(add_exported_fleet_names) & set(
            remove_exported_fleet_names
        )
        if add_remove_conflict_fleets:
            raise ServerClientError(
                f"Fleets {add_remove_conflict_fleets} are listed for both addition and removal."
                " Cannot add and remove at the same time"
            )
        add_remove_conflict_gateways = set(add_exported_gateway_names) & set(
            remove_exported_gateway_names
        )
        if add_remove_conflict_gateways:
            raise ServerClientError(
                f"Gateways {add_remove_conflict_gateways} are listed for both addition and removal."
                " Cannot add and remove at the same time"
            )
        add_remove_conflict_models = set(add_exported_model_names) & set(
            remove_exported_model_names
        )
        if add_remove_conflict_models:
            raise ServerClientError(
                f"Models {add_remove_conflict_models} are listed for both addition and removal."
                " Cannot add and remove at the same time"
            )

        await add_exported_fleets(session, export, add_exported_fleet_names)
        await add_exported_gateways(session, export, add_exported_gateway_names)
        await add_exported_models(session, export, add_exported_model_names)
        await remove_importer_projects(export, remove_importer_project_names)
        await remove_exported_fleets(export, remove_exported_fleet_names)
        await remove_exported_gateways(export, remove_exported_gateway_names)
        await remove_exported_models(export, remove_exported_model_names)
        # After the resources are changed: which projects can be added depends on them.
        await add_importer_projects(session, user, export, add_importer_project_names)
        _check_importers_allow_resources(export)
        if unset_global:
            # After the models are removed: an export with models cannot unset global.
            await unset_as_global(export)
        if set_global:
            await set_as_global(session, export, user)
        await _check_importers_have_same_policies(session, export)
        await session.commit()
    return export_model_to_export(export)


async def set_exported_fleet_policy(
    session: AsyncSession,
    project: ProjectModel,
    export_name: str,
    fleet_name: str,
    policy: ExportedFleetPolicy,
) -> ExportedFleetPolicy:
    """
    dstack does not call this function. dstack Factory uses it in its API.
    """
    async with get_export_model_by_name_for_update(session, project, export_name) as export:
        if export is None:
            raise ResourceNotExistsError(
                f"Export {export_name!r} not found in project {project.name!r}"
            )
        exported_fleet = next(
            (ef for ef in export.exported_fleets if ef.fleet.name == fleet_name), None
        )
        if exported_fleet is None:
            raise ResourceNotExistsError(
                f"Fleet {fleet_name!r} is not exported by export {export.name!r}"
            )
        if policy == (
            get_exported_fleet_policy(exported_fleet) or ExportedFleetPolicy(marketplace=False)
        ):
            return policy
        if policy.spot and not policy.marketplace:
            raise ServerClientError("'spot' can only be set with 'marketplace'")
        if (
            policy.marketplace
            and get_fleet_spec(exported_fleet.fleet).configuration.ssh_config is None
        ):
            raise ServerClientError("Only SSH fleets can be exported with a 'marketplace' policy")
        if policy.marketplace and not settings.SSHPROXY_ENABLED:
            # Without the SSH proxy, users can attach to their runs only through the host.
            raise ServerClientError(
                "Fleets can be exported with a 'marketplace' policy only if the server uses"
                " the SSH proxy"
            )
        if export.is_global or export.imports:
            raise ServerClientError(
                "Cannot change the policy of a fleet that is already imported."
                " Remove the importers first, or move the fleet to another export"
            )
        exported_fleet.marketplace = policy.marketplace
        exported_fleet.spot = policy.spot
        await session.commit()
    return policy


async def set_as_global(session: AsyncSession, export: ExportModel, user: UserModel) -> None:
    """
    **NOTE**:
        Should be called with the `GLOBAL_EXPORTS_LOCK_NAMESPACE` lock acquired to prevent new
        projects from being created while this export is being imported into existing ones.
    """
    if export.is_global:
        raise ServerClientError("The export is already global")
    if user.global_role != GlobalRole.ADMIN:
        raise ForbiddenError("Only global admins can make the export global")
    if any(ef.marketplace for ef in export.exported_fleets):
        # Every project would import the fleet without having allowed it or agreed on a payment.
        raise ServerClientError(
            "An export that has a fleet with a 'marketplace' policy cannot be global"
        )
    all_projects = await list_project_models(
        session, load_only_attrs=[ProjectModel.id, ProjectModel.name]
    )
    already_importing = {imp.project_id for imp in export.imports}
    for project in all_projects:
        if project.id == export.project.id:
            continue
        if project.id in already_importing:
            continue
        export.imports.append(ImportModel(project=project))
    export.is_global = True


async def unset_as_global(export: ExportModel) -> None:
    if not export.is_global:
        raise ServerClientError("The export is already not global")
    if export.exported_models:
        # The export would keep the import that it has for every project,
        # so every project would keep access to the models.
        raise ServerClientError(
            f"Cannot unset global on {export.name!r}: it exports models."
            " To stop offering them, remove them or delete the export;"
            " to offer them to some projects, create an export that names them."
        )
    export.is_global = False


async def add_importer_projects(
    session: AsyncSession, user: UserModel, export: ExportModel, names: list[str]
) -> None:
    if not names:
        return
    names = list(map(str.lower, names))
    if len(names) != len(set(names)):
        raise ServerClientError("Some importer projects are listed for addition more than once")
    already_importing = {imp.project.name.lower() for imp in export.imports} & set(names)
    if already_importing:
        raise ServerClientError(
            f"Projects {already_importing} are already importing export {export.name!r}"
        )
    if export.project.name.lower() in names:
        raise ServerClientError(f"Project {export.project.name!r} cannot import from itself")
    projects = await list_user_project_models(session, user, only_names=True, include_members=True)
    projects = [p for p in projects if p.name.lower() in names]
    if user.global_role != GlobalRole.ADMIN:
        projects = [p for p in projects if get_user_project_role(user, p) == ProjectRole.ADMIN]
    missing = set(names) - {p.name.lower() for p in projects}
    marketplace_projects: Sequence[ProjectModel] = []
    if missing and export.exported_fleets and _exports_only_marketplace_fleets(export):
        res = await session.execute(
            select(ProjectModel).where(
                ProjectModel.deleted == False,
                ProjectModel.allow_marketplace_fleet_imports == True,
                func.lower(ProjectModel.name).in_(missing),
            )
        )
        marketplace_projects = res.scalars().unique().all()
        missing -= {p.name.lower() for p in marketplace_projects}
        if missing:
            raise ServerClientError(
                f"Projects {missing} not found or do not allow marketplace fleet imports."
                " Project admins can allow them in the project settings"
            )
    if missing:
        raise ServerClientError(
            f"Projects {missing} not found or you are not allowed to add them as importers."
            " Only project admins can add a project as importer"
        )
    for project in projects:
        export.imports.append(ImportModel(project=project))
    for project in marketplace_projects:
        export.imports.append(ImportModel(project=project, marketplace_fleets_only=True))


async def add_exported_fleets(
    session: AsyncSession, export: ExportModel, names: list[str]
) -> None:
    if not names:
        return
    if len(names) != len(set(names)):
        raise ServerClientError("Some fleets are listed for addition more than once")
    already_exported = {ef.fleet.name for ef in export.exported_fleets} & set(names)
    if already_exported:
        raise ServerClientError(
            f"Fleets {already_exported} are already exported by export {export.name!r}"
        )
    fleets = await list_project_fleet_models(
        session=session,
        project=export.project,
        names=names,
        include_imported=False,
        include_deleted=False,
        include_instances=False,
    )
    if missing := set(names) - {f.name for f in fleets}:
        raise ResourceNotExistsError(
            f"Fleets {missing} not found in project {export.project.name!r}"
        )
    for fleet in fleets:
        export.exported_fleets.append(ExportedFleetModel(fleet=fleet))


async def remove_importer_projects(export: ExportModel, names: list[str]) -> None:
    if not names:
        return
    if export.is_global:
        raise ServerClientError("Cannot remove importers from a global export")
    names = list(map(str.lower, names))
    if len(names) != len(set(names)):
        raise ServerClientError("Some importer projects are listed for removal more than once")
    existing = {imp.project.name.lower() for imp in export.imports}
    if missing := set(names) - existing:
        raise ServerClientError(f"Projects {missing} are not importing export {export.name!r}")
    export.imports = [imp for imp in export.imports if imp.project.name.lower() not in names]


async def remove_exported_fleets(export: ExportModel, names: list[str]) -> None:
    if len(names) != len(set(names)):
        raise ServerClientError("Some fleets are listed for removal more than once")
    existing = {ef.fleet.name for ef in export.exported_fleets}
    if missing := set(names) - existing:
        raise ServerClientError(f"Fleets {missing} are not exported by export {export.name!r}")
    export.exported_fleets = [ef for ef in export.exported_fleets if ef.fleet.name not in names]


async def add_exported_gateways(
    session: AsyncSession, export: ExportModel, names: list[str]
) -> None:
    if not names:
        return
    if len(names) != len(set(names)):
        raise ServerClientError("Some gateways are listed for addition more than once")
    already_exported = {eg.gateway.name for eg in export.exported_gateways} & set(names)
    if already_exported:
        raise ServerClientError(
            f"Gateways {already_exported} are already exported by export {export.name!r}"
        )
    gateways = await list_project_gateway_models(
        session=session, project=export.project, load_backend_type=True
    )
    gateways = [g for g in gateways if g.name in names]
    if missing := set(names) - {g.name for g in gateways}:
        raise ResourceNotExistsError(
            f"Gateways {missing} not found in project {export.project.name!r}"
        )
    for gateway in gateways:
        export.exported_gateways.append(ExportedGatewayModel(gateway=gateway))


async def remove_exported_gateways(export: ExportModel, names: list[str]) -> None:
    if len(names) != len(set(names)):
        raise ServerClientError("Some gateways are listed for removal more than once")
    existing = {eg.gateway.name for eg in export.exported_gateways}
    if missing := set(names) - existing:
        raise ServerClientError(f"Gateways {missing} are not exported by export {export.name!r}")
    export.exported_gateways = [
        eg for eg in export.exported_gateways if eg.gateway.name not in names
    ]


async def add_exported_models(
    session: AsyncSession, export: ExportModel, names: list[str]
) -> None:
    if not names:
        return
    if any(not name.strip() for name in names):
        raise ServerClientError("Model names cannot be empty")
    if len(names) != len(set(names)):
        raise ServerClientError("Some models are listed for addition more than once")
    already_exported = {em.name for em in export.exported_models} & set(names)
    if already_exported:
        raise ServerClientError(
            f"Models {already_exported} are already exported by export {export.name!r}"
        )
    await check_can_export_models(session, export, names)
    for name in names:
        export.exported_models.append(ExportedModelModel(name=name))


async def remove_exported_models(export: ExportModel, names: list[str]) -> None:
    if len(names) != len(set(names)):
        raise ServerClientError("Some models are listed for removal more than once")
    existing = {em.name for em in export.exported_models}
    if missing := set(names) - existing:
        raise ServerClientError(f"Models {missing} are not exported by export {export.name!r}")
    export.exported_models = [em for em in export.exported_models if em.name not in names]


async def delete_export(session: AsyncSession, project: ProjectModel, name: str) -> None:
    async with get_export_model_by_name_for_update(session, project, name) as export:
        if export is None:
            raise ResourceNotExistsError(f"Export {name!r} not found in project {project.name!r}")
        await session.delete(export)
        await session.commit()


async def list_exports(session: AsyncSession, project: ProjectModel) -> ListExportsResponse:
    res = await session.execute(
        select(ExportModel)
        .where(ExportModel.project == project)
        .options(
            selectinload(
                ExportModel.imports.and_(ImportModel.project.has(ProjectModel.deleted == False))
            )
            .joinedload(ImportModel.project)
            .load_only(ProjectModel.name),
            selectinload(
                ExportModel.exported_fleets.and_(
                    ExportedFleetModel.fleet.has(FleetModel.deleted == False)
                )
            )
            .joinedload(ExportedFleetModel.fleet)
            .load_only(FleetModel.name),
            selectinload(ExportModel.exported_gateways)
            .joinedload(ExportedGatewayModel.gateway)
            .load_only(GatewayModel.name),
            selectinload(ExportModel.exported_models),
        )
        .order_by(ExportModel.created_at.desc())
    )
    export_models = res.scalars().all()
    exports = [export_model_to_export(export) for export in export_models]
    warnings = []
    if not are_exports_enabled():
        if not exports:
            raise ServerClientError(EXPORTS_NOT_SUPPORTED_MESSAGE)
        else:
            warnings.append(EXPORTS_PHASE_OUT_MESSAGE)
    return ListExportsResponse(
        exports=exports,
        warnings=warnings,
    )


def get_exported_fleet_policy(
    exported_fleet_model: ExportedFleetModel,
) -> Optional[ExportedFleetPolicy]:
    if not exported_fleet_model.marketplace:
        return None
    return ExportedFleetPolicy(marketplace=True, spot=exported_fleet_model.spot)


def export_model_to_export(export_model: ExportModel) -> Export:
    return Export(
        id=export_model.id,
        name=export_model.name,
        is_global=export_model.is_global,
        imports=[
            ExportImport(
                project_name=import_model.project.name,
            )
            for import_model in export_model.imports
        ],
        exported_fleets=[
            ExportedFleet(
                id=exported_fleet_model.fleet.id,
                name=exported_fleet_model.fleet.name,
                policy=get_exported_fleet_policy(exported_fleet_model),
            )
            for exported_fleet_model in export_model.exported_fleets
        ],
        exported_gateways=[
            ExportedGateway(
                id=exported_gateway_model.gateway.id,
                name=exported_gateway_model.gateway.name,
            )
            for exported_gateway_model in export_model.exported_gateways
        ],
        exported_models=[
            ExportedModel(name=exported_model_model.name)
            for exported_model_model in export_model.exported_models
        ],
    )


def _exports_only_marketplace_fleets(export: ExportModel) -> bool:
    """Also `True` if the export has no resources."""
    return (
        all(ef.marketplace for ef in export.exported_fleets)
        and not export.exported_gateways
        and not export.exported_models
    )


def _check_importers_allow_resources(export: ExportModel) -> None:
    marketplace_importers = {
        imp.project.name for imp in export.imports if imp.marketplace_fleets_only
    }
    if marketplace_importers and not _exports_only_marketplace_fleets(export):
        raise ServerClientError(
            f"Projects {marketplace_importers} only allow marketplace fleet imports."
            " Create another export for other fleets, gateways, and models"
        )


async def _check_importers_have_same_policies(session: AsyncSession, export: ExportModel) -> None:
    """
    A project can import a fleet through several exports only with the same policy, so that
    it's clear which policy applies to the project's runs.
    """
    importers = {imp.project.id: imp.project for imp in export.imports}
    exported_fleets = {ef.fleet.id: ef for ef in export.exported_fleets}
    res = await session.execute(
        select(ImportModel.project_id, ExportModel.name, ExportedFleetModel)
        .join(ImportModel.export)
        .join(ExportModel.exported_fleets)
        .where(ExportedFleetModel.fleet_id.in_(exported_fleets))
    )
    for project_id, export_name, other_exported_fleet in res.all():
        exported_fleet = exported_fleets[other_exported_fleet.fleet_id]
        if project_id in importers and (
            get_exported_fleet_policy(other_exported_fleet)
            != get_exported_fleet_policy(exported_fleet)
        ):
            raise ServerClientError(
                f"Project {importers[project_id].name!r} already imports fleet"
                f" {exported_fleet.fleet.name!r} through export {export_name!r}"
                " with a different policy."
                " Remove the project or the fleet from that export first"
            )
