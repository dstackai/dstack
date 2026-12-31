from typing import Optional

import pytest
from httpx2 import AsyncClient, Response
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.services import AnyModel, OpenAIChatModel, TGIChatModel
from dstack._internal.core.models.users import GlobalRole, ProjectRole
from dstack._internal.server.models import ExportModel, ImportModel
from dstack._internal.server.services import exports as exports_service
from dstack._internal.server.services.exports import (
    EXPORTS_NOT_SUPPORTED_MESSAGE,
    EXPORTS_PHASE_OUT_MESSAGE,
)
from dstack._internal.server.services.projects import add_project_member
from dstack._internal.server.testing.common import (
    create_backend,
    create_export,
    create_fleet,
    create_gateway,
    create_project,
    create_repo,
    create_service_run,
    create_user,
    get_auth_headers,
    get_fleet_spec,
    get_ssh_fleet_configuration,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("test_db"),
    pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True),
]


@pytest.fixture(autouse=True)
def enable_exports(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(exports_service, "_EXPORTS_ENABLED", True)


class TestCreateExport:
    async def test_returns_403_if_not_authenticated(self, client: AsyncClient):
        response = await client.post(
            "/api/project/TestProject/exports/create",
            json={
                "name": "test-export",
                "importer_projects": ["OtherProject"],
                "exported_fleets": ["fleet1"],
            },
        )
        assert response.status_code in [401, 403]

    async def test_returns_403_if_not_admin(self, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        response = await client.post(
            f"/api/project/{project.name}/exports/create",
            headers=get_auth_headers(user.token),
            json={
                "name": "test-export",
                "importer_projects": ["OtherProject"],
                "exported_fleets": ["fleet1"],
            },
        )
        assert response.status_code == 403

    async def test_create_global_returns_403_if_not_global_admin(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        response = await client.post(
            f"/api/project/{project.name}/exports/create",
            headers=get_auth_headers(user.token),
            json={"name": "my-export", "is_global": True},
        )
        assert response.status_code == 403

    @pytest.mark.parametrize(
        ("global_role", "importer_project_role"),
        [(GlobalRole.ADMIN, None), (GlobalRole.USER, ProjectRole.ADMIN)],
    )
    async def test_creates_export(
        self,
        session: AsyncSession,
        client: AsyncClient,
        global_role: GlobalRole,
        importer_project_role: Optional[ProjectRole],
    ):
        user = await create_user(session=session, global_role=global_role)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )

        importer_project = await create_project(
            session=session, name="ImporterProject", owner=user
        )
        if importer_project_role is not None:
            await add_project_member(
                session=session,
                project=importer_project,
                user=user,
                project_role=importer_project_role,
            )
        await create_fleet(
            session=session,
            project=project,
            name="ssh-fleet",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        await create_fleet(session=session, project=project, name="cloud-fleet")
        backend = await create_backend(session=session, project_id=project.id)
        await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id, name="gateway1"
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/create",
            headers=get_auth_headers(user.token),
            json={
                "name": "test-export",
                "importer_projects": ["ImporterProject"],
                "exported_fleets": ["ssh-fleet", "cloud-fleet"],
                "exported_gateways": ["gateway1"],
            },
        )
        assert response.status_code == 200
        export_response = response.json()
        assert export_response["name"] == "test-export"
        assert export_response["is_global"] == False
        assert len(export_response["imports"]) == 1
        assert export_response["imports"][0]["project_name"] == "ImporterProject"
        assert sorted(f["name"] for f in export_response["exported_fleets"]) == [
            "cloud-fleet",
            "ssh-fleet",
        ]
        assert len(export_response["exported_gateways"]) == 1
        assert export_response["exported_gateways"][0]["name"] == "gateway1"

        res = await session.execute(select(ExportModel).where(ExportModel.name == "test-export"))
        assert res.scalar() is not None

    async def test_creates_empty_export(self, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/create",
            headers=get_auth_headers(user.token),
            json={
                "name": "empty-export",
            },
        )
        assert response.status_code == 200
        export_response = response.json()
        assert export_response["name"] == "empty-export"
        assert len(export_response["imports"]) == 0
        assert len(export_response["exported_fleets"]) == 0

        res = await session.execute(select(ExportModel).where(ExportModel.name == "empty-export"))
        assert res.scalar() is not None

    async def test_creates_export_with_models(self, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        repo = await create_repo(session=session, project_id=project.id)
        backend = await create_backend(session=session, project_id=project.id)
        gateway = await create_gateway(
            session=session,
            project_id=project.id,
            backend_id=backend.id,
            wildcard_domain="example.com",
        )
        # It is enough that one of the services that declare the model can serve it
        # to importer projects.
        for run_name, run_gateway in [("service-on-gateway", gateway), ("service", None)]:
            await create_service_run(
                session=session,
                project=project,
                user=user,
                repo=repo,
                gateway=run_gateway,
                model=OpenAIChatModel(name="running-model", format="openai"),
                run_name=run_name,
            )

        response = await client.post(
            f"/api/project/{project.name}/exports/create",
            headers=get_auth_headers(user.token),
            json={
                "name": "test-export",
                # A model can be exported before any service declares it.
                "exported_models": ["running-model", "not-running-model"],
            },
        )
        assert response.status_code == 200
        assert sorted(m["name"] for m in response.json()["exported_models"]) == [
            "not-running-model",
            "running-model",
        ]

        res = await session.execute(select(ExportModel).where(ExportModel.name == "test-export"))
        export = res.scalar_one()
        await session.refresh(export, ["exported_models"])
        assert sorted(m.name for m in export.exported_models) == [
            "not-running-model",
            "running-model",
        ]

    @pytest.mark.parametrize(
        ("model", "gateway_domain", "error"),
        [
            pytest.param(
                TGIChatModel(
                    name="test-model", format="tgi", chat_template="test", eos_token="</s>"
                ),
                "example.com",
                "'test-service' declares it with format tgi, not openai",
                id="tgi-format",
            ),
            pytest.param(
                OpenAIChatModel(name="test-model", format="openai"),
                "${{ run.project_name }}.example.com",
                "'test-service' runs on 'test-gateway',"
                " which has ${{ run.project_name }} in its domain",
                id="project-name-in-gateway-domain",
            ),
            pytest.param(
                OpenAIChatModel(name="test-model", format="openai"),
                None,
                "'test-service' runs without a gateway",
                id="no-gateway",
            ),
        ],
    )
    async def test_rejects_model_if_no_running_service_can_serve_it(
        self,
        session: AsyncSession,
        client: AsyncClient,
        model: AnyModel,
        gateway_domain: Optional[str],
        error: str,
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        repo = await create_repo(session=session, project_id=project.id)
        gateway = None
        if gateway_domain is not None:
            backend = await create_backend(session=session, project_id=project.id)
            gateway = await create_gateway(
                session=session,
                project_id=project.id,
                backend_id=backend.id,
                name="test-gateway",
                wildcard_domain=gateway_domain,
            )
        await create_service_run(
            session=session, project=project, user=user, repo=repo, gateway=gateway, model=model
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/create",
            headers=get_auth_headers(user.token),
            json={"name": "test-export", "exported_models": ["test-model"]},
        )
        assert response.status_code == 400
        assert (
            response.json()["detail"][0]["msg"]
            == f"Cannot add 'test-model' to 'test-export': {error}"
        )
        res = await session.execute(select(func.count()).select_from(ExportModel))
        assert res.scalar_one() == 0

    async def test_creates_global_export(self, session: AsyncSession, client: AsyncClient):
        admin = await create_user(session=session, global_role=GlobalRole.ADMIN)
        exporter_project = await create_project(
            session=session, name="ExporterProject", owner=admin
        )
        await add_project_member(
            session=session, project=exporter_project, user=admin, project_role=ProjectRole.ADMIN
        )
        project_a = await create_project(session=session, name="ProjectA", owner=admin)
        project_b = await create_project(session=session, name="ProjectB", owner=admin)

        response = await client.post(
            f"/api/project/{exporter_project.name}/exports/create",
            headers=get_auth_headers(admin.token),
            json={"name": "my-export", "is_global": True},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["is_global"] is True
        imported_names = {imp["project_name"] for imp in data["imports"]}
        assert imported_names == {project_a.name, project_b.name}
        assert exporter_project.name not in imported_names
        res = await session.execute(select(func.count()).select_from(ExportModel))
        assert res.scalar_one() == 1
        res = await session.execute(select(func.count()).select_from(ImportModel))
        assert res.scalar_one() == 2

    async def test_creates_global_export_with_models(
        self, session: AsyncSession, client: AsyncClient
    ):
        admin = await create_user(session=session, global_role=GlobalRole.ADMIN)
        exporter_project = await create_project(
            session=session, name="ExporterProject", owner=admin
        )
        importer_project = await create_project(
            session=session, name="ImporterProject", owner=admin
        )

        response = await client.post(
            f"/api/project/{exporter_project.name}/exports/create",
            headers=get_auth_headers(admin.token),
            json={"name": "my-export", "is_global": True, "exported_models": ["test-model"]},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["is_global"] is True
        assert [m["name"] for m in data["exported_models"]] == ["test-model"]
        assert [imp["project_name"] for imp in data["imports"]] == [importer_project.name]

    @pytest.mark.parametrize(
        "body,error",
        [
            pytest.param(
                {
                    "name": "test-export",
                    "importer_projects": ["nonexistent"],
                },
                "Projects {'nonexistent'} not found or you are not allowed to add them as importers",
                id="nonexistent-project",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "importer_projects": ["NotPermittedProject"],
                },
                "Projects {'notpermittedproject'} not found or you are not allowed to add them as importers",
                id="not-permitted-project",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "exported_fleets": ["nonexistent-fleet"],
                },
                "Fleets {'nonexistent-fleet'} not found in project 'ExporterProject'",
                id="nonexistent-fleet",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "exported_gateways": ["nonexistent-gateway"],
                },
                "Gateways {'nonexistent-gateway'} not found in project 'ExporterProject'",
                id="nonexistent-gateway",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "importer_projects": [
                        "ImporterProject",
                        "iMpOrTeRpRoJeCt",
                    ],  # case-insensitive
                },
                "Some importer projects are listed for addition more than once",
                id="duplicate-project",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "exported_fleets": ["exported-fleet", "exported-fleet"],
                },
                "Some fleets are listed for addition more than once",
                id="duplicate-fleet",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "exported_gateways": ["exported-gateway", "exported-gateway"],
                },
                "Some gateways are listed for addition more than once",
                id="duplicate-gateway",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "importer_projects": ["eXpOrTeRpRoJeCt"],  # case-insensitive
                },
                "Project 'ExporterProject' cannot import from itself",
                id="self-import",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "exported_models": ["test-model", " "],
                },
                "Model names cannot be empty",
                id="empty-model-name",
            ),
            pytest.param(
                {
                    "name": "",
                },
                "Resource name should match regex '^[a-z][a-z0-9-]{1,40}$'",
                id="empty-name",
            ),
            pytest.param(
                {
                    "name": "a" * 256,
                },
                "Resource name should match regex '^[a-z][a-z0-9-]{1,40}$'",
                id="long-name",
            ),
            pytest.param(
                {
                    "name": "!@#$",
                },
                "Resource name should match regex '^[a-z][a-z0-9-]{1,40}$'",
                id="invalid-name",
            ),
        ],
    )
    async def test_rejects_invalid_export(
        self, session: AsyncSession, client: AsyncClient, body: dict, error: str
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, name="ExporterProject", owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        importer_project = await create_project(
            session=session, name="ImporterProject", owner=user
        )
        await add_project_member(
            session=session, project=importer_project, user=user, project_role=ProjectRole.ADMIN
        )
        await create_fleet(
            session=session,
            project=project,
            name="exported-fleet",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        backend = await create_backend(session=session, project_id=project.id)
        await create_gateway(
            session=session,
            project_id=project.id,
            backend_id=backend.id,
            name="exported-gateway",
        )
        not_permitted_project = await create_project(
            session=session, name="NotPermittedProject", owner=user
        )
        await add_project_member(
            session=session,
            project=not_permitted_project,
            user=user,
            project_role=ProjectRole.USER,
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/create",
            headers=get_auth_headers(user.token),
            json=body,
        )
        assert response.status_code == 400
        assert error in response.json()["detail"][0]["msg"]
        res = await session.execute(select(func.count()).select_from(ExportModel))
        assert res.scalar_one() == 0

    async def test_rejects_invalid_global_export_with_importer_projects(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)
        project = await create_project(session=session, name="ExporterProject", owner=user)
        response = await client.post(
            f"/api/project/{project.name}/exports/create",
            headers=get_auth_headers(user.token),
            json={
                "name": "test-export",
                "is_global": True,
                "importer_projects": ["ImporterProject"],
            },
        )
        assert response.status_code == 400
        assert (
            "Do not specify any importer projects when creating a global export"
            in response.json()["detail"][0]["msg"]
        )
        res = await session.execute(select(func.count()).select_from(ExportModel))
        assert res.scalar_one() == 0

    async def test_rejects_export_on_name_conflict(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, name="Project")
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            name="test-export",
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/create",
            headers=get_auth_headers(user.token),
            json={"name": "test-export"},
        )
        assert response.status_code == 400
        assert response.json()["detail"][0]["code"] == "resource_exists"
        assert (
            response.json()["detail"][0]["msg"]
            == "Export 'test-export' already exists in project 'Project'"
        )
        res = await session.execute(select(func.count()).select_from(ExportModel))
        assert res.scalar_one() == 1

    async def test_returns_400_when_disabled(
        self, session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(exports_service, "_EXPORTS_ENABLED", False)
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/create",
            headers=get_auth_headers(user.token),
            json={"name": "test-export"},
        )
        assert response.status_code == 400
        assert EXPORTS_NOT_SUPPORTED_MESSAGE in response.json()["detail"][0]["msg"]
        res = await session.execute(select(func.count()).select_from(ExportModel))
        assert res.scalar_one() == 0


class TestUpdateExport:
    async def test_returns_403_if_not_authenticated(self, client: AsyncClient):
        response = await client.post(
            "/api/project/TestProject/exports/update",
            json={
                "name": "test-export",
            },
        )
        assert response.status_code in [401, 403]

    async def test_returns_403_if_not_admin(self, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={
                "name": "test-export",
            },
        )
        assert response.status_code == 403

    @pytest.mark.parametrize(
        ("global_role", "importer_project_role"),
        [(GlobalRole.ADMIN, None), (GlobalRole.USER, ProjectRole.ADMIN)],
    )
    async def test_updates_export(
        self,
        session: AsyncSession,
        client: AsyncClient,
        global_role: GlobalRole,
        importer_project_role: Optional[ProjectRole],
    ):
        user = await create_user(session=session, global_role=global_role)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )

        other_project = await create_project(session=session, name="OtherProject", owner=user)
        another_project = await create_project(session=session, name="AnotherProject", owner=user)
        fleet1 = await create_fleet(
            session=session,
            project=project,
            name="fleet1",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        fleet2 = await create_fleet(
            session=session,
            project=project,
            name="fleet2",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        backend = await create_backend(session=session, project_id=project.id)
        gateway1 = await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id, name="gateway1"
        )
        gateway2 = await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id, name="gateway2"
        )
        export = await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[other_project, another_project],
            exported_fleets=[fleet1, fleet2],
            exported_gateways=[gateway1, gateway2],
            name="test-export",
        )

        new_project1 = await create_project(session=session, name="NewProject1", owner=user)
        new_project2 = await create_project(session=session, name="NewProject2", owner=user)
        await create_fleet(
            session=session,
            project=project,
            name="fleet3",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        await create_fleet(
            session=session,
            project=project,
            name="fleet4",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id, name="gateway3"
        )
        if importer_project_role is not None:
            await add_project_member(
                session=session, project=new_project1, user=user, project_role=ProjectRole.ADMIN
            )
            await add_project_member(
                session=session, project=new_project2, user=user, project_role=ProjectRole.ADMIN
            )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={
                "name": "test-export",
                "add_importer_projects": ["NewProject1", "NewProject2"],
                "remove_importer_projects": ["AnotherProject"],
                "add_exported_fleets": ["fleet3", "fleet4"],
                "remove_exported_fleets": ["fleet2"],
                "add_exported_gateways": ["gateway3"],
                "remove_exported_gateways": ["gateway2"],
            },
        )
        assert response.status_code == 200
        export_response = response.json()

        assert export_response["name"] == "test-export"
        assert len(export_response["imports"]) == 3
        assert {imp["project_name"] for imp in export_response["imports"]} == {
            "OtherProject",
            "NewProject1",
            "NewProject2",
        }
        assert len(export_response["exported_fleets"]) == 3
        assert {fleet["name"] for fleet in export_response["exported_fleets"]} == {
            "fleet1",
            "fleet3",
            "fleet4",
        }
        assert len(export_response["exported_gateways"]) == 2
        assert {g["name"] for g in export_response["exported_gateways"]} == {
            "gateway1",
            "gateway3",
        }

        await session.refresh(export, ["imports", "exported_fleets", "exported_gateways"])
        assert len(export.imports) == 3
        assert len(export.exported_fleets) == 3
        assert len(export.exported_gateways) == 2

        response = await client.post(
            f"/api/project/{project.name}/exports/list", headers=get_auth_headers(user.token)
        )
        assert response.status_code == 200
        export_list = response.json()["exports"]
        assert len(export_list) == 1
        export_response["imports"].sort(key=lambda i: i["project_name"])
        export_list[0]["imports"].sort(key=lambda i: i["project_name"])
        export_response["exported_fleets"].sort(key=lambda f: f["name"])
        export_list[0]["exported_fleets"].sort(key=lambda f: f["name"])
        export_response["exported_gateways"].sort(key=lambda g: g["name"])
        export_list[0]["exported_gateways"].sort(key=lambda g: g["name"])
        assert export_list[0] == export_response

    async def test_can_add_same_entities_as_existing_deleted_ones(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )

        deleted_importer_project = await create_project(
            session=session, name="_deleted_ImporterProject", owner=user, deleted=True
        )
        importer_project = await create_project(
            session=session, name="ImporterProject", owner=user
        )
        await add_project_member(
            session=session, project=importer_project, user=user, project_role=ProjectRole.ADMIN
        )
        deleted_fleet = await create_fleet(
            session=session,
            project=project,
            name="fleet",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
            deleted=True,
        )
        fleet = await create_fleet(
            session=session,
            project=project,
            name=deleted_fleet.name,
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        export = await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[deleted_importer_project],
            exported_fleets=[deleted_fleet],
            name="test-export",
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={
                "name": "test-export",
                "add_importer_projects": ["ImporterProject"],
                "add_exported_fleets": ["fleet"],
            },
        )
        assert response.status_code == 200
        export_response = response.json()

        assert export_response["name"] == "test-export"
        assert len(export_response["imports"]) == 1
        assert export_response["imports"][0]["project_name"] == "ImporterProject"
        assert len(export_response["exported_fleets"]) == 1
        assert export_response["exported_fleets"][0]["name"] == "fleet"
        assert export_response["exported_fleets"][0]["id"] == str(fleet.id)

        await session.refresh(export, ["imports", "exported_fleets"])
        # deleted imports and fleets are still in the database, just not returned in the response
        assert len(export.imports) == 2
        assert len(export.exported_fleets) == 2

        response = await client.post(
            f"/api/project/{project.name}/exports/list", headers=get_auth_headers(user.token)
        )
        assert response.status_code == 200
        assert len(response.json()["exports"]) == 1
        assert response.json()["exports"][0] == export_response

    @pytest.mark.parametrize(
        "body,error",
        [
            pytest.param(
                {
                    "name": "nonexistent-export",
                    "add_importer_projects": ["NotImporterProject"],
                },
                "Export 'nonexistent-export' not found in project 'ExporterProject'",
                id="nonexistent-export",
            ),
            pytest.param(
                {
                    "name": "test-export",
                },
                "No changes specified",
                id="no-changes",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_importer_projects": ["nonexistent"],
                },
                "Projects {'nonexistent'} not found or you are not allowed to add them as importers",
                id="add-nonexistent-project",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_importer_projects": ["NotPermittedProject"],
                },
                "Projects {'notpermittedproject'} not found or you are not allowed to add them as importers",
                id="add-not-permitted-project",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_exported_fleets": ["nonexistent-fleet"],
                },
                "Fleets {'nonexistent-fleet'} not found in project 'ExporterProject'",
                id="add-nonexistent-fleet",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_exported_gateways": ["nonexistent-gateway"],
                },
                "Gateways {'nonexistent-gateway'} not found in project 'ExporterProject'",
                id="add-nonexistent-gateway",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_importer_projects": ["iMpOrTeRpRoJeCt"],  # case-insensitive
                },
                "Projects {'importerproject'} are already importing export 'test-export'",
                id="add-already-added-project",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_importer_projects": [
                        "ImporterProject",
                        "iMpOrTeRpRoJeCt",
                    ],  # case-insensitive
                },
                "Some importer projects are listed for addition more than once",
                id="add-duplicate-project",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_exported_fleets": ["exported-fleet"],
                },
                "Fleets {'exported-fleet'} are already exported by export 'test-export'",
                id="add-already-added-fleet",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_exported_fleets": ["exported-fleet", "exported-fleet"],
                },
                "Some fleets are listed for addition more than once",
                id="add-duplicate-fleet",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_exported_gateways": ["exported-gateway"],
                },
                "Gateways {'exported-gateway'} are already exported by export 'test-export'",
                id="add-already-added-gateway",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_exported_gateways": ["not-exported-gateway", "not-exported-gateway"],
                },
                "Some gateways are listed for addition more than once",
                id="add-duplicate-gateway",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_importer_projects": ["eXpOrTeRpRoJeCt"],  # case-insensitive
                },
                "Project 'ExporterProject' cannot import from itself",
                id="add-self-import",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "remove_importer_projects": ["NotImporterProject"],
                },
                "Projects {'notimporterproject'} are not importing export 'test-export'",
                id="remove-not-added-project",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "remove_importer_projects": ["nonexistent"],
                },
                "Projects {'nonexistent'} are not importing export 'test-export'",
                id="remove-nonexistent-project",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "remove_exported_fleets": ["not-exported-fleet"],
                },
                "Fleets {'not-exported-fleet'} are not exported by export 'test-export'",
                id="remove-not-exported-fleet",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "remove_exported_fleets": ["nonexistent-fleet"],
                },
                "Fleets {'nonexistent-fleet'} are not exported by export 'test-export'",
                id="remove-nonexistent-fleet",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "remove_exported_gateways": ["not-exported-gateway"],
                },
                "Gateways {'not-exported-gateway'} are not exported by export 'test-export'",
                id="remove-not-exported-gateway",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "remove_exported_gateways": ["nonexistent-gateway"],
                },
                "Gateways {'nonexistent-gateway'} are not exported by export 'test-export'",
                id="remove-nonexistent-gateway",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "remove_importer_projects": [
                        "ImporterProject",
                        "iMpOrTeRpRoJeCt",
                    ],  # case-insensitive
                },
                "Some importer projects are listed for removal more than once",
                id="remove-duplicate-project",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "remove_exported_fleets": ["exported-fleet", "exported-fleet"],
                },
                "Some fleets are listed for removal more than once",
                id="remove-duplicate-fleet",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "remove_exported_gateways": ["exported-gateway", "exported-gateway"],
                },
                "Some gateways are listed for removal more than once",
                id="remove-duplicate-gateway",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_importer_projects": ["NotImporterProject"],
                    "remove_importer_projects": ["NoTiMpOrTeRpRoJeCt"],  # case-insensitive
                },
                "Projects {'notimporterproject'} are listed for both addition and removal. Cannot add and remove at the same time",
                id="add-remove-same-project",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_exported_fleets": ["not-exported-fleet"],
                    "remove_exported_fleets": ["not-exported-fleet"],
                },
                "Fleets {'not-exported-fleet'} are listed for both addition and removal. Cannot add and remove at the same time",
                id="add-remove-same-fleet",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "add_exported_gateways": ["not-exported-gateway"],
                    "remove_exported_gateways": ["not-exported-gateway"],
                },
                "Gateways {'not-exported-gateway'} are listed for both addition and removal. Cannot add and remove at the same time",
                id="add-remove-same-gateway",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "set_global": True,
                    "unset_global": True,
                },
                "Cannot set and unset global at the same time",
                id="set-and-unset-global",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "unset_global": True,
                },
                "The export is already not global",
                id="unset-non-global",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "set_global": True,
                    "add_importer_projects": ["NotImporterProject"],
                },
                "Cannot change global status and add/remove importers at the same time",
                id="set-global-with-importer-changes",
            ),
            pytest.param(
                {
                    "name": "test-export",
                    "unset_global": True,
                    "remove_importer_projects": ["ImporterProject"],
                },
                "Cannot change global status and add/remove importers at the same time",
                id="unset-global-with-importer-changes",
            ),
        ],
    )
    async def test_rejects_invalid_update(
        self, session: AsyncSession, client: AsyncClient, body: dict, error: str
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, name="ExporterProject", owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        importer_project = await create_project(
            session=session, name="ImporterProject", owner=user
        )
        await add_project_member(
            session=session, project=importer_project, user=user, project_role=ProjectRole.ADMIN
        )
        exported_fleet = await create_fleet(
            session=session,
            project=project,
            name="exported-fleet",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        backend = await create_backend(session=session, project_id=project.id)
        exported_gateway = await create_gateway(
            session=session,
            project_id=project.id,
            backend_id=backend.id,
            name="exported-gateway",
        )
        await create_gateway(
            session=session,
            project_id=project.id,
            backend_id=backend.id,
            name="not-exported-gateway",
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[importer_project],
            exported_fleets=[exported_fleet],
            exported_gateways=[exported_gateway],
            name="test-export",
        )
        await create_fleet(
            session=session,
            project=project,
            name="not-exported-fleet",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        not_importer_project = await create_project(
            session=session, name="NotImporterProject", owner=user
        )
        await add_project_member(
            session=session,
            project=not_importer_project,
            user=user,
            project_role=ProjectRole.ADMIN,
        )
        not_permitted_project = await create_project(
            session=session, name="NotPermittedProject", owner=user
        )
        await add_project_member(
            session=session,
            project=not_permitted_project,
            user=user,
            project_role=ProjectRole.USER,
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/list", headers=get_auth_headers(user.token)
        )
        assert response.status_code == 200
        canonical_exports = response.json()

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json=body,
        )
        assert response.status_code == 400
        assert error in response.json()["detail"][0]["msg"]

        response = await client.post(
            f"/api/project/{project.name}/exports/list",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        assert response.json() == canonical_exports

    async def test_set_global_returns_403_if_not_global_admin(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            name="my-export",
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={"name": "my-export", "set_global": True},
        )
        assert response.status_code == 403

    async def test_project_admin_can_unset_global(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            name="my-export",
            is_global=True,
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={"name": "my-export", "unset_global": True},
        )
        assert response.status_code == 200
        assert response.json()["is_global"] is False

    async def test_set_global(self, session: AsyncSession, client: AsyncClient):
        admin = await create_user(session=session, global_role=GlobalRole.ADMIN)
        exporter_project = await create_project(
            session=session, name="ExporterProject", owner=admin
        )
        already_importing = await create_project(
            session=session, name="AlreadyImporting", owner=admin
        )
        not_yet_importing = await create_project(
            session=session, name="NotYetImporting", owner=admin
        )
        export = await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[already_importing],
            exported_fleets=[],
            name="my-export",
        )

        response = await client.post(
            f"/api/project/{exporter_project.name}/exports/update",
            headers=get_auth_headers(admin.token),
            json={"name": "my-export", "set_global": True},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["is_global"] is True
        imported_names = {imp["project_name"] for imp in data["imports"]}
        assert imported_names == {already_importing.name, not_yet_importing.name}
        assert exporter_project.name not in imported_names
        await session.refresh(export, ["imports"])
        assert len(export.imports) == 2

    async def test_unset_global_keeps_imports(self, session: AsyncSession, client: AsyncClient):
        admin = await create_user(session=session, global_role=GlobalRole.ADMIN)
        exporter_project = await create_project(
            session=session, name="ExporterProject", owner=admin
        )
        importer = await create_project(session=session, name="ImporterProject", owner=admin)
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer],
            exported_fleets=[],
            name="my-export",
            is_global=True,
        )

        response = await client.post(
            f"/api/project/{exporter_project.name}/exports/update",
            headers=get_auth_headers(admin.token),
            json={"name": "my-export", "unset_global": True},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["is_global"] is False
        # imports still present
        assert len(data["imports"]) == 1
        assert data["imports"][0]["project_name"] == importer.name

    async def test_cannot_remove_importer_from_global_export(
        self, session: AsyncSession, client: AsyncClient
    ):
        admin = await create_user(session=session, global_role=GlobalRole.ADMIN)
        exporter_project = await create_project(session=session, owner=admin)
        importer = await create_project(session=session, name="ImporterProject", owner=admin)
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer],
            exported_fleets=[],
            name="my-export",
            is_global=True,
        )

        response = await client.post(
            f"/api/project/{exporter_project.name}/exports/update",
            headers=get_auth_headers(admin.token),
            json={
                "name": "my-export",
                "remove_importer_projects": [importer.name],
            },
        )
        assert response.status_code == 400
        assert (
            "Cannot remove importers from a global export" in response.json()["detail"][0]["msg"]
        )

    async def test_can_add_missing_importer_to_global_export(
        self, session: AsyncSession, client: AsyncClient
    ):
        """
        Global exports should always be imported in all projects, but in case this invariant
        is ever violated (e.g., due to bugs or unforeseen race conditions), adding a missing
        importer is still allowed.
        """
        admin = await create_user(session=session, global_role=GlobalRole.ADMIN)
        exporter_project = await create_project(session=session, owner=admin)
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[],
            exported_fleets=[],
            name="my-export",
            is_global=True,
        )
        importer = await create_project(session=session, name="ImporterProject", owner=admin)

        response = await client.post(
            f"/api/project/{exporter_project.name}/exports/update",
            headers=get_auth_headers(admin.token),
            json={
                "name": "my-export",
                "add_importer_projects": [importer.name],
            },
        )
        assert response.status_code == 200
        export_response = response.json()
        assert len(export_response["imports"]) == 1
        assert export_response["imports"][0]["project_name"] == importer.name

    async def test_cannot_set_global_on_export_with_marketplace_policy(
        self, session: AsyncSession, client: AsyncClient
    ):
        admin = await create_user(session=session, global_role=GlobalRole.ADMIN)
        project = await create_project(session=session, name="Exporter", owner=admin)
        await create_project(session=session, name="Importer", owner=admin)
        fleet = await create_fleet(
            session=session,
            project=project,
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        export = await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[fleet],
            marketplace=True,
            name="my-export",
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(admin.token),
            json={"name": "my-export", "set_global": True},
        )

        assert response.status_code == 400, response.json()
        assert "cannot be global" in response.json()["detail"][0]["msg"]
        await session.refresh(export, ["is_global", "imports"])
        assert not export.is_global
        assert not export.imports

    async def test_set_global_already_global_returns_400(
        self, session: AsyncSession, client: AsyncClient
    ):
        admin = await create_user(session=session, global_role=GlobalRole.ADMIN)
        project = await create_project(session=session, owner=admin)
        await add_project_member(
            session=session, project=project, user=admin, project_role=ProjectRole.ADMIN
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            name="my-export",
            is_global=True,
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(admin.token),
            json={"name": "my-export", "set_global": True},
        )
        assert response.status_code == 400
        assert "The export is already global" in response.json()["detail"][0]["msg"]

    async def test_adds_and_removes_models(self, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            exported_models=["model1", "model2"],
            name="test-export",
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={
                "name": "test-export",
                "add_exported_models": ["model3"],
                "remove_exported_models": ["model2"],
            },
        )
        assert response.status_code == 200
        assert sorted(m["name"] for m in response.json()["exported_models"]) == [
            "model1",
            "model3",
        ]

        response = await client.post(
            f"/api/project/{project.name}/exports/list", headers=get_auth_headers(user.token)
        )
        assert response.status_code == 200
        assert sorted(m["name"] for m in response.json()["exports"][0]["exported_models"]) == [
            "model1",
            "model3",
        ]

    async def test_adds_model_to_global_export(self, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            name="my-export",
            is_global=True,
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={"name": "my-export", "add_exported_models": ["test-model"]},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["is_global"] is True
        assert [m["name"] for m in data["exported_models"]] == ["test-model"]

    async def test_set_global_export_with_models(self, session: AsyncSession, client: AsyncClient):
        admin = await create_user(session=session, global_role=GlobalRole.ADMIN)
        project = await create_project(session=session, name="ExporterProject", owner=admin)
        importer_project = await create_project(
            session=session, name="ImporterProject", owner=admin
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            exported_models=["test-model"],
            name="my-export",
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(admin.token),
            json={"name": "my-export", "set_global": True},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["is_global"] is True
        assert [m["name"] for m in data["exported_models"]] == ["test-model"]
        assert [imp["project_name"] for imp in data["imports"]] == [importer_project.name]

    async def test_cannot_unset_global_export_with_models(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        export = await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            exported_models=["test-model"],
            name="public-models",
            is_global=True,
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={"name": "public-models", "unset_global": True},
        )
        assert response.status_code == 400
        assert response.json()["detail"][0]["msg"] == (
            "Cannot unset global on 'public-models': it exports models."
            " To stop offering them, remove them or delete the export;"
            " to offer them to some projects, create an export that names them."
        )
        await session.refresh(export)
        assert export.is_global

    async def test_unsets_global_export_and_removes_all_its_models_in_one_update(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            exported_models=["model1", "model2"],
            name="public-models",
            is_global=True,
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={
                "name": "public-models",
                "unset_global": True,
                "remove_exported_models": ["model1", "model2"],
            },
        )
        assert response.status_code == 200
        data = response.json()
        assert data["is_global"] is False
        assert data["exported_models"] == []

    @pytest.mark.parametrize(
        "body",
        [
            pytest.param({"add_importer_projects": ["ImporterProject"]}, id="add-importer"),
            pytest.param({"add_exported_fleets": ["fleet"]}, id="add-fleet"),
            pytest.param({"add_exported_gateways": ["gateway"]}, id="add-gateway"),
            pytest.param({"add_exported_models": ["model"]}, id="add-model"),
        ],
    )
    async def test_rejects_additions_when_disabled(
        self,
        session: AsyncSession,
        client: AsyncClient,
        monkeypatch: pytest.MonkeyPatch,
        body: dict,
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, name="ExporterProject", owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        importer_project = await create_project(
            session=session, name="ImporterProject", owner=user
        )
        await add_project_member(
            session=session, project=importer_project, user=user, project_role=ProjectRole.ADMIN
        )
        await create_fleet(
            session=session,
            project=project,
            name="fleet",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        backend = await create_backend(session=session, project_id=project.id)
        await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id, name="gateway"
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            name="test-export",
        )

        monkeypatch.setattr(exports_service, "_EXPORTS_ENABLED", False)
        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={"name": "test-export", **body},
        )
        assert response.status_code == 400
        assert EXPORTS_PHASE_OUT_MESSAGE in response.json()["detail"][0]["msg"]

    async def test_allows_removals_when_disabled(
        self, session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, name="ExporterProject", owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        importer_project = await create_project(
            session=session, name="ImporterProject", owner=user
        )
        await add_project_member(
            session=session, project=importer_project, user=user, project_role=ProjectRole.ADMIN
        )
        fleet = await create_fleet(
            session=session,
            project=project,
            name="fleet",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        backend = await create_backend(session=session, project_id=project.id)
        gateway = await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id, name="gateway"
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
            exported_gateways=[gateway],
            name="test-export",
        )

        monkeypatch.setattr(exports_service, "_EXPORTS_ENABLED", False)
        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={
                "name": "test-export",
                "remove_importer_projects": ["ImporterProject"],
                "remove_exported_fleets": ["fleet"],
                "remove_exported_gateways": ["gateway"],
            },
        )
        assert response.status_code == 200
        export_response = response.json()
        assert export_response["imports"] == []
        assert export_response["exported_fleets"] == []
        assert export_response["exported_gateways"] == []

    @pytest.mark.parametrize(
        ("marketplace", "exported_models", "added_fleets", "allowed", "error"),
        [
            pytest.param(True, [], [], True, None, id="allowed"),
            pytest.param(
                True,
                [],
                [],
                False,
                "do not allow marketplace fleet imports",
                id="not-allowed",
            ),
            pytest.param(
                True,
                ["my-model"],
                [],
                True,
                "Only project admins can add",
                id="export-with-model",
            ),
            pytest.param(
                False, [], [], True, "Only project admins can add", id="fleet-without-policy"
            ),
            pytest.param(
                True,
                [],
                ["normal-fleet"],
                True,
                "Only project admins can add",
                id="fleet-without-policy-in-same-request",
            ),
        ],
    )
    async def test_adds_importer_that_allows_marketplace_fleet_imports_without_its_admin(
        self,
        session: AsyncSession,
        client: AsyncClient,
        marketplace: bool,
        exported_models: list[str],
        added_fleets: list[str],
        allowed: bool,
        error: Optional[str],
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, name="Exporter", owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        importer = await create_project(session=session, name="Importer", owner=user)
        importer.allow_marketplace_fleet_imports = allowed
        fleet = await create_fleet(
            session=session,
            project=project,
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        await create_fleet(session=session, project=project, name="normal-fleet")
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[fleet],
            exported_models=exported_models,
            marketplace=marketplace,
            name="test-export",
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/update",
            headers=get_auth_headers(user.token),
            json={
                "name": "test-export",
                "add_importer_projects": ["Importer"],
                "add_exported_fleets": added_fleets,
            },
        )

        if error is None:
            assert response.status_code == 200, response.json()
            assert response.json()["imports"] == [{"project_name": "Importer"}]
            assert response.json()["exported_fleets"][0]["policy"] == {
                "marketplace": True,
                "spot": False,
            }
        else:
            assert response.status_code == 400
            assert error in response.json()["detail"][0]["msg"]

    @pytest.mark.parametrize(
        ("is_importer_admin", "added_resources", "status_code"),
        [
            pytest.param(False, {"add_exported_fleets": ["normal-fleet"]}, 400, id="fleet"),
            pytest.param(False, {"add_exported_gateways": ["gateway"]}, 400, id="gateway"),
            pytest.param(False, {"add_exported_models": ["my-model"]}, 400, id="model"),
            pytest.param(
                False,
                {
                    "add_exported_fleets": ["normal-fleet"],
                    "remove_exported_fleets": ["marketplace-fleet"],
                },
                400,
                id="fleet-instead-of-marketplace-fleet",
            ),
            pytest.param(
                True, {"add_exported_fleets": ["normal-fleet"]}, 200, id="importer-added-by-admin"
            ),
        ],
    )
    async def test_adds_only_marketplace_fleets_for_importer_that_allows_only_them(
        self,
        session: AsyncSession,
        client: AsyncClient,
        is_importer_admin: bool,
        added_resources: dict,
        status_code: int,
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, name="Exporter", owner=user)
        importer = await create_project(session=session, name="Importer", owner=user)
        importer.allow_marketplace_fleet_imports = True
        for p in [project, importer] if is_importer_admin else [project]:
            await add_project_member(
                session=session, project=p, user=user, project_role=ProjectRole.ADMIN
            )
        fleet = await create_fleet(
            session=session,
            project=project,
            name="marketplace-fleet",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        await create_fleet(session=session, project=project, name="normal-fleet")
        backend = await create_backend(session=session, project_id=project.id)
        await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id, name="gateway"
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[fleet],
            marketplace=True,
            name="test-export",
        )

        async def update_export(**changes) -> Response:
            return await client.post(
                f"/api/project/{project.name}/exports/update",
                headers=get_auth_headers(user.token),
                json={"name": "test-export", **changes},
            )

        response = await update_export(add_importer_projects=["Importer"])
        assert response.status_code == 200, response.json()
        # Not even once the project does not allow the imports anymore
        importer.allow_marketplace_fleet_imports = False
        await session.commit()

        response = await update_export(**added_resources)

        assert response.status_code == status_code, response.json()
        if status_code == 400:
            assert "only allow marketplace fleet imports" in response.json()["detail"][0]["msg"]


class TestExportsOfSameFleet:
    @pytest.mark.parametrize(
        ("path", "body", "marketplace", "status_code"),
        [
            pytest.param(
                "create",
                {"name": "new", "importer_projects": ["Importer"], "exported_fleets": ["fleet"]},
                False,
                400,
                id="create",
            ),
            pytest.param(
                "create",
                {"name": "new", "is_global": True, "exported_fleets": ["fleet"]},
                False,
                400,
                id="create-global",
            ),
            pytest.param(
                "update",
                {"name": "other", "add_importer_projects": ["Importer"]},
                False,
                400,
                id="update",
            ),
            pytest.param(
                "update",
                {"name": "other", "add_importer_projects": ["Importer"]},
                True,
                200,
                id="update-same-policy",
            ),
        ],
    )
    async def test_project_can_import_them_only_with_same_policy(
        self,
        session: AsyncSession,
        client: AsyncClient,
        path: str,
        body: dict,
        marketplace: bool,
        status_code: int,
    ):
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)
        project = await create_project(session=session, name="Exporter", owner=user)
        importer = await create_project(session=session, name="Importer", owner=user)
        fleet = await create_fleet(session=session, project=project, name="fleet")
        await create_export(
            session, project, [importer], [fleet], name="marketplace-export", marketplace=True
        )
        await create_export(session, project, [], [fleet], name="other", marketplace=marketplace)

        response = await client.post(
            f"/api/project/{project.name}/exports/{path}",
            headers=get_auth_headers(user.token),
            json=body,
        )

        assert response.status_code == status_code, response.json()
        if status_code == 400:
            assert response.json()["detail"][0]["msg"] == (
                "Project 'Importer' already imports fleet 'fleet'"
                " through export 'marketplace-export' with a different policy."
                " Remove the project or the fleet from that export first"
            )


class TestDeleteExport:
    async def test_returns_403_if_not_authenticated(self, client: AsyncClient):
        response = await client.post(
            "/api/project/TestProject/exports/delete",
            json={"name": "test-export"},
        )
        assert response.status_code in [401, 403]

    async def test_returns_403_if_not_admin(self, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        response = await client.post(
            f"/api/project/{project.name}/exports/delete",
            headers=get_auth_headers(user.token),
            json={"name": "test-export"},
        )
        assert response.status_code == 403

    async def test_deletes_export(self, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )

        other_project = await create_project(session=session, name="OtherProject", owner=user)
        fleet = await create_fleet(
            session=session,
            project=project,
            name="fleet1",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[other_project],
            exported_fleets=[fleet],
            name="test-export",
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/delete",
            headers=get_auth_headers(user.token),
            json={"name": "test-export"},
        )
        assert response.status_code == 200

        res = await session.execute(select(ExportModel).where(ExportModel.name == "test-export"))
        assert res.scalar() is None

    async def test_returns_400_for_nonexistent_export(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        response = await client.post(
            f"/api/project/{project.name}/exports/delete",
            headers=get_auth_headers(user.token),
            json={"name": "nonexistent-export"},
        )
        assert response.status_code == 400
        assert response.json()["detail"][0]["code"] == "resource_not_exists"

    async def test_project_admin_can_delete_global_export(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        export = await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            name="my-export",
            is_global=True,
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/delete",
            headers=get_auth_headers(user.token),
            json={"name": export.name},
        )
        assert response.status_code == 200

        res = await session.execute(select(ExportModel))
        assert res.scalar() is None


class TestListExports:
    async def test_returns_403_if_not_authenticated(self, client: AsyncClient):
        response = await client.post(
            "/api/project/TestProject/exports/list",
        )
        assert response.status_code in [401, 403]

    async def test_returns_403_if_not_member(self, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        response = await client.post(
            f"/api/project/{project.name}/exports/list",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 403

    @pytest.mark.parametrize(
        "global_role, project_role",
        [
            (GlobalRole.ADMIN, None),
            (GlobalRole.USER, ProjectRole.USER),
        ],
    )
    async def test_lists_exports(
        self,
        session: AsyncSession,
        client: AsyncClient,
        global_role: GlobalRole,
        project_role: Optional[ProjectRole],
    ):
        user = await create_user(session=session, global_role=global_role)
        project = await create_project(session=session, owner=user)
        if project_role:
            await add_project_member(
                session=session, project=project, user=user, project_role=project_role
            )

        other_project = await create_project(session=session, name="OtherProject", owner=user)
        fleet1 = await create_fleet(
            session=session,
            project=project,
            name="fleet1",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        fleet2 = await create_fleet(
            session=session,
            project=project,
            name="fleet2",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        backend = await create_backend(session=session, project_id=project.id)
        gateway1 = await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id, name="gateway1"
        )
        gateway2 = await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id, name="gateway2"
        )
        for name, fleet, gateway in (
            ("export1", fleet1, gateway1),
            ("export2", fleet2, gateway2),
        ):
            await create_export(
                session=session,
                exporter_project=project,
                importer_projects=[other_project],
                exported_fleets=[fleet],
                exported_gateways=[gateway],
                name=name,
            )

        response = await client.post(
            f"/api/project/{project.name}/exports/list",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        exports = response.json()["exports"]
        assert len(exports) == 2
        exports.sort(key=lambda e: e["name"])

        assert exports[0]["name"] == "export1"
        assert len(exports[0]["imports"]) == 1
        assert exports[0]["imports"][0]["project_name"] == "OtherProject"
        assert len(exports[0]["exported_fleets"]) == 1
        assert exports[0]["exported_fleets"][0]["name"] == "fleet1"
        assert len(exports[0]["exported_gateways"]) == 1
        assert exports[0]["exported_gateways"][0]["name"] == "gateway1"

        assert exports[1]["name"] == "export2"
        assert len(exports[1]["imports"]) == 1
        assert exports[1]["imports"][0]["project_name"] == "OtherProject"
        assert len(exports[1]["exported_fleets"]) == 1
        assert exports[1]["exported_fleets"][0]["name"] == "fleet2"
        assert len(exports[1]["exported_gateways"]) == 1
        assert exports[1]["exported_gateways"][0]["name"] == "gateway2"

    async def test_not_includes_deleted_entities(self, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )

        importer_project = await create_project(
            session=session, name="ImporterProject", owner=user
        )
        deleted_importer_project = await create_project(
            session=session, name="DeletedImporterProject", owner=user, deleted=True
        )
        fleet = await create_fleet(
            session=session,
            project=project,
            name="fleet",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        deleted_fleet = await create_fleet(
            session=session,
            project=project,
            name="deleted-fleet",
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
            deleted=True,
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[importer_project, deleted_importer_project],
            exported_fleets=[fleet, deleted_fleet],
            name="test-export",
        )

        response = await client.post(
            f"/api/project/{project.name}/exports/list",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        exports = response.json()["exports"]
        assert len(exports) == 1
        assert exports[0]["name"] == "test-export"
        assert len(exports[0]["imports"]) == 1
        assert exports[0]["imports"][0]["project_name"] == "ImporterProject"
        assert len(exports[0]["exported_fleets"]) == 1
        assert exports[0]["exported_fleets"][0]["name"] == "fleet"

    async def test_returns_400_when_disabled_and_no_exports(
        self, session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )

        monkeypatch.setattr(exports_service, "_EXPORTS_ENABLED", False)
        response = await client.post(
            f"/api/project/{project.name}/exports/list",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 400
        assert EXPORTS_NOT_SUPPORTED_MESSAGE in response.json()["detail"][0]["msg"]

    async def test_warns_when_disabled_but_exports_exist(
        self, session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[],
            name="test-export",
        )

        monkeypatch.setattr(exports_service, "_EXPORTS_ENABLED", False)
        response = await client.post(
            f"/api/project/{project.name}/exports/list",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        data = response.json()
        assert len(data["exports"]) == 1
        assert data["exports"][0]["name"] == "test-export"
        assert data["warnings"] == [EXPORTS_PHASE_OUT_MESSAGE]
