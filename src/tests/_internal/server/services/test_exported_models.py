from datetime import datetime, timezone
from typing import Optional

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.runs import RunStatus
from dstack._internal.core.models.services import OpenAIChatModel
from dstack._internal.server.models import (
    BackendModel,
    ExportModel,
    GatewayModel,
    ProjectModel,
    RunModel,
    UserModel,
)
from dstack._internal.server.services.exported_models import (
    GatewayImportedModel,
    get_gateway_imported_models,
    get_imported_model_export_ids,
)
from dstack._internal.server.testing.common import (
    create_backend,
    create_export,
    create_gateway,
    create_project,
    create_repo,
    create_service_run,
    create_user,
)


async def _create_gateway(
    session: AsyncSession,
    project: ProjectModel,
    backend: BackendModel,
    name: str = "test-gateway",
    domain: str = "example.com",
) -> GatewayModel:
    return await create_gateway(
        session=session,
        project_id=project.id,
        backend_id=backend.id,
        name=name,
        wildcard_domain=domain,
    )


async def _create_service_run(
    session: AsyncSession,
    project: ProjectModel,
    user: UserModel,
    gateway: Optional[GatewayModel],
    model_name: str,
    status: RunStatus = RunStatus.RUNNING,
) -> RunModel:
    run_name = f"{model_name}-service"
    repo = await create_repo(session=session, project_id=project.id, repo_name=run_name)
    return await create_service_run(
        session=session,
        project=project,
        repo=repo,
        user=user,
        gateway=gateway,
        run_name=run_name,
        model=OpenAIChatModel(name=model_name, format="openai"),
        status=status,
    )


async def _create_export(
    session: AsyncSession,
    exporter_project: ProjectModel,
    importer_projects: list[ProjectModel],
    exported_models: list[str],
    name: str = "test-export",
    is_global: bool = False,
    created_at: Optional[datetime] = None,
) -> ExportModel:
    export = await create_export(
        session=session,
        exporter_project=exporter_project,
        importer_projects=importer_projects,
        exported_fleets=[],
        exported_models=exported_models,
        name=name,
        is_global=is_global,
    )
    if created_at is not None:
        export.created_at = created_at
        await session.commit()
    return export


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestGetGatewayImports:
    async def test_returns_import_per_importer_project_and_one_per_model_of_global_export(
        self, test_db, session: AsyncSession
    ):
        user = await create_user(session=session)
        exporter_project = await create_project(session=session, owner=user, name="Exporter")
        importer_projects = [
            await create_project(session=session, owner=user, name=name)
            for name in ("Importer-1", "Importer-2")
        ]
        backend = await create_backend(session=session, project_id=exporter_project.id)
        gateway = await _create_gateway(session, exporter_project, backend)
        for model_name in ("model-1", "model-2"):
            await _create_service_run(session, exporter_project, user, gateway, model_name)
        # An export that names no importer project yet gives no import.
        await _create_export(session, exporter_project, [], ["model-1"], name="new-export")
        export = await _create_export(
            session, exporter_project, importer_projects, ["model-1"], name="named-export"
        )
        # A global export has an import for every project, like the exports that name them.
        global_export = await _create_export(
            session,
            exporter_project,
            importer_projects,
            ["model-1", "model-2"],
            name="global-export",
            is_global=True,
        )

        imports = await get_gateway_imported_models(session, gateway)

        assert len(imports) == 4
        assert set(imports) == {
            *(
                GatewayImportedModel(
                    importer_project_id=importer_project.id,
                    importer_project_name=importer_project.name,
                    export_id=export.id,
                    exporter_project_name="Exporter",
                    name="model-1",
                )
                for importer_project in importer_projects
            ),
            *(
                GatewayImportedModel(
                    importer_project_id=None,
                    importer_project_name=None,
                    export_id=global_export.id,
                    exporter_project_name="Exporter",
                    name=model_name,
                )
                for model_name in ("model-1", "model-2")
            ),
        }

    async def test_returns_global_import_from_older_export(self, test_db, session: AsyncSession):
        user = await create_user(session=session)
        exporter_project = await create_project(session=session, owner=user, name="exporter")
        importer_project = await create_project(session=session, owner=user, name="importer")
        backend = await create_backend(session=session, project_id=exporter_project.id)
        gateway = await _create_gateway(session, exporter_project, backend)
        await _create_service_run(session, exporter_project, user, gateway, "test-model")
        await _create_export(
            session,
            exporter_project,
            [importer_project],
            ["test-model"],
            name="newer-export",
            is_global=True,
            created_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
        )
        older_export = await _create_export(
            session,
            exporter_project,
            [importer_project],
            ["test-model"],
            name="older-export",
            is_global=True,
            created_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )

        imports = await get_gateway_imported_models(session, gateway)

        assert [(i.importer_project_name, i.export_id) for i in imports] == [
            (None, older_export.id)
        ]

    async def test_returns_no_import_for_model_that_no_running_service_on_gateway_can_serve(
        self, test_db, session: AsyncSession
    ):
        user = await create_user(session=session)
        exporter_project = await create_project(session=session, owner=user, name="exporter")
        importer_project = await create_project(session=session, owner=user, name="importer")
        other_project = await create_project(session=session, owner=user, name="other")
        backend = await create_backend(session=session, project_id=exporter_project.id)
        gateway = await _create_gateway(session, exporter_project, backend)
        other_gateway = await _create_gateway(
            session, exporter_project, backend, name="other-gateway"
        )
        await _create_service_run(session, exporter_project, user, gateway, "served-model")
        await _create_service_run(
            session, exporter_project, user, other_gateway, "other-gateway-model"
        )
        await _create_service_run(session, exporter_project, user, None, "no-gateway-model")
        await _create_service_run(
            session, exporter_project, user, gateway, "stopped-model", status=RunStatus.TERMINATING
        )
        # Only another project serves a model with this name.
        await _create_service_run(session, other_project, user, gateway, "other-project-model")
        export = await _create_export(
            session,
            exporter_project,
            [importer_project],
            [
                "served-model",
                "other-gateway-model",
                "no-gateway-model",
                "stopped-model",
                "other-project-model",
                "no-service-model",
            ],
            # Services are looked at the same way for an export that names its importer projects.
            is_global=True,
        )

        imports = await get_gateway_imported_models(session, gateway)

        assert [(i.export_id, i.name) for i in imports] == [(export.id, "served-model")]


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestGetImportedModelExportIds:
    async def test_returns_export_that_names_project_before_global_and_older_export_first(
        self, test_db, session: AsyncSession
    ):
        user = await create_user(session=session)
        exporter_project = await create_project(session=session, owner=user, name="exporter")
        importer_project = await create_project(session=session, owner=user, name="importer")
        other_project = await create_project(session=session, owner=user, name="other")
        all_projects = [importer_project, other_project]
        exports = {}
        for name, created_at, importer_projects, exported_models in [
            ("newer-named", datetime(2026, 4, 1), [importer_project], ["model-2"]),
            ("older-named", datetime(2026, 3, 1), [importer_project], ["model-1", "model-2"]),
            ("newer-global", datetime(2026, 2, 1), all_projects, ["model-3"]),
            ("older-global", datetime(2026, 1, 1), all_projects, ["model-1", "model-3"]),
            ("other-named", datetime(2026, 1, 1), [other_project], ["model-4"]),
        ]:
            exports[name] = await _create_export(
                session,
                exporter_project,
                importer_projects,
                exported_models,
                name=name,
                is_global=name.endswith("-global"),
                created_at=created_at.replace(tzinfo=timezone.utc),
            )

        export_ids = await get_imported_model_export_ids(session, importer_project.id)

        assert export_ids == {
            # The export that names the project, although the global one is older
            "model-1": exports["older-named"].id,
            "model-2": exports["older-named"].id,
            "model-3": exports["older-global"].id,
        }
