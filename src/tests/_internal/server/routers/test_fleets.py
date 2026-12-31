import json
from datetime import datetime, timezone
from typing import Any, Literal, Optional, Union
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest
import time_machine
from httpx2 import AsyncClient, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import EntityReference
from dstack._internal.core.models.envs import Env
from dstack._internal.core.models.fleets import (
    FleetConfiguration,
    FleetNodesSpec,
    FleetSpec,
    FleetStatus,
    InstanceGroupPlacement,
    SSHHostParams,
    SSHParams,
)
from dstack._internal.core.models.instances import (
    InstanceAvailability,
    InstanceOfferWithAvailability,
    InstanceStatus,
    InstanceType,
    Resources,
    SSHKey,
)
from dstack._internal.core.models.profiles import Profile
from dstack._internal.core.models.users import GlobalRole, ProjectRole
from dstack._internal.server import settings
from dstack._internal.server.models import FleetModel, InstanceModel, ProjectModel, UserModel
from dstack._internal.server.services import fleets as fleets_services
from dstack._internal.server.services.fleets import fleet_model_to_fleet
from dstack._internal.server.services.permissions import DefaultPermissions
from dstack._internal.server.services.projects import add_project_member
from dstack._internal.server.testing.common import (
    create_export,
    create_fleet,
    create_instance,
    create_job,
    create_project,
    create_repo,
    create_run,
    create_user,
    default_permissions_context,
    get_auth_headers,
    get_fleet_configuration,
    get_fleet_spec,
    get_instance_offer_with_availability,
    get_job_provisioning_data,
    get_private_key_string,
    get_remote_connection_info,
    get_ssh_fleet_configuration,
    list_events,
    mock_lease,
)
from dstack._internal.server.testing.matchers import SomeUUID4Str

pytestmark = pytest.mark.usefixtures("image_config_mock")


class TestListFleets:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/fleets/list")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_lists_fleets_across_projects(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.ADMIN)
        project1 = await create_project(session, name="project1", owner=user)
        fleet1_spec = get_fleet_spec()
        fleet1_spec.configuration.name = "fleet1"
        await create_fleet(
            session=session,
            project=project1,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            spec=fleet1_spec,
        )
        project2 = await create_project(session, name="project2", owner=user)
        fleet2_spec = get_fleet_spec()
        fleet2_spec.configuration.name = "fleet2"
        await create_fleet(
            session=session,
            project=project2,
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
            spec=fleet2_spec,
        )
        response = await client.post(
            "/api/fleets/list",
            headers=get_auth_headers(user.token),
            json={},
        )
        response_json = response.json()
        assert response.status_code == 200, response_json
        assert len(response_json) == 2
        assert response_json[0]["name"] == "fleet2"
        assert response_json[1]["name"] == "fleet1"
        response = await client.post(
            "/api/fleets/list",
            headers=get_auth_headers(user.token),
            json={"prev_created_at": response_json[0]["created_at"]},
        )
        response_json = response.json()
        assert response.status_code == 200, response_json
        assert len(response_json) == 1
        assert response_json[0]["name"] == "fleet1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_non_admin_cannot_see_others_projects(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user1 = await create_user(session, name="user1", global_role=GlobalRole.USER)
        user2 = await create_user(session, name="user2", global_role=GlobalRole.USER)
        project1 = await create_project(session, name="project1", owner=user1)
        project2 = await create_project(session, name="project2", owner=user2)
        await add_project_member(
            session=session, project=project1, user=user1, project_role=ProjectRole.USER
        )
        await add_project_member(
            session=session, project=project2, user=user2, project_role=ProjectRole.USER
        )
        await create_fleet(
            session=session,
            project=project1,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await create_fleet(
            session=session,
            project=project2,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        response = await client.post(
            "/api/fleets/list",
            headers=get_auth_headers(user1.token),
            json={},
        )
        response_json = response.json()
        assert response.status_code == 200, response_json
        assert len(response_json) == 1
        assert response_json[0]["project_name"] == "project1"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize("with_project_name_filter", [True, False])
    async def test_returns_imported_fleet_with_include_imported(
        self, test_db, session: AsyncSession, client: AsyncClient, with_project_name_filter: bool
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(session, name="exporter-project")
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer_user,
            project_role=ProjectRole.ADMIN,
        )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet")),
        )
        instance = await create_instance(
            session=session,
            project=exporter_project,
            fleet=fleet,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        await create_fleet(
            session=session,
            project=importer_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="local-fleet")),
        )
        response = await client.post(
            "/api/fleets/list",
            headers=get_auth_headers(importer_user.token),
            json={
                "include_imported": True,
                "project_name": "importer-project" if with_project_name_filter else None,
            },
        )
        assert response.status_code == 200
        response_json = response.json()
        response_json.sort(key=lambda f: f["name"])
        assert len(response_json) == 2
        assert response_json[0]["name"] == "exported-fleet"
        assert response_json[0]["project_name"] == "exporter-project"
        assert len(response_json[0]["instances"]) == 1
        assert response_json[0]["instances"][0]["id"] == str(instance.id)
        assert response_json[1]["name"] == "local-fleet"
        assert response_json[1]["project_name"] == "importer-project"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_not_returns_imported_fleet_without_include_imported(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(session, name="exporter-project")
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer_user,
            project_role=ProjectRole.ADMIN,
        )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet")),
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        await create_fleet(
            session=session,
            project=importer_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="local-fleet")),
        )
        response = await client.post(
            "/api/fleets/list",
            headers=get_auth_headers(importer_user.token),
            json={},
        )
        assert response.status_code == 200
        response_json = response.json()
        assert len(response_json) == 1
        assert response_json[0]["name"] == "local-fleet"
        assert response_json[0]["project_name"] == "importer-project"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_imported_fleet_once_when_user_member_of_both_projects(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, name="user", global_role=GlobalRole.USER)
        exporter_project = await create_project(session, name="exporter-project", owner=user)
        importer_project = await create_project(session, name="importer-project", owner=user)
        await add_project_member(
            session=session,
            project=exporter_project,
            user=user,
            project_role=ProjectRole.USER,
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=user,
            project_role=ProjectRole.USER,
        )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="shared-fleet")),
        )
        instance = await create_instance(
            session=session,
            project=exporter_project,
            fleet=fleet,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="local-exporter-fleet")),
        )
        await create_fleet(
            session=session,
            project=importer_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="local-importer-fleet")),
        )
        response = await client.post(
            "/api/fleets/list",
            headers=get_auth_headers(user.token),
            json={"include_imported": True},
        )
        assert response.status_code == 200
        response_json = response.json()
        response_json.sort(key=lambda f: f["name"])
        assert len(response_json) == 3
        assert response_json[0]["name"] == "local-exporter-fleet"
        assert response_json[0]["project_name"] == "exporter-project"
        assert response_json[1]["name"] == "local-importer-fleet"
        assert response_json[1]["project_name"] == "importer-project"
        assert response_json[2]["name"] == "shared-fleet"
        assert response_json[2]["project_name"] == "exporter-project"
        assert len(response_json[2]["instances"]) == 1
        assert response_json[2]["instances"][0]["id"] == str(instance.id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_fleet_once_if_imported_twice(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(session, name="exporter-project")
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer_user,
            project_role=ProjectRole.USER,
        )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet")),
        )
        instance = await create_instance(
            session=session,
            project=exporter_project,
            fleet=fleet,
        )
        for name in ["export-1", "export-2"]:
            await create_export(
                session=session,
                exporter_project=exporter_project,
                importer_projects=[importer_project],
                exported_fleets=[fleet],
                name=name,
            )
        response = await client.post(
            "/api/fleets/list",
            headers=get_auth_headers(importer_user.token),
            json={"include_imported": True},
        )
        assert response.status_code == 200
        response_json = response.json()
        assert len(response_json) == 1
        assert response_json[0]["name"] == "exported-fleet"
        assert response_json[0]["project_name"] == "exporter-project"
        assert len(response_json[0]["instances"]) == 1
        assert response_json[0]["instances"][0]["id"] == str(instance.id)


class TestListProjectFleets:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/project/main/fleets/list")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_lists_fleets(self, test_db, session: AsyncSession, client: AsyncClient):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(
            session=session,
            project=project,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        response = await client.post(
            f"/api/project/{project.name}/fleets/list",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        assert response.json() == [
            {
                "id": str(fleet.id),
                "name": fleet.name,
                "project_name": project.name,
                "spec": json.loads(fleet.spec),
                "created_at": "2023-01-02T03:04:00Z",
                "status": fleet.status.value,
                "status_message": None,
                "instances": [],
            }
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_lists_fleets_newest_first(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        for name, day in [("oldest", 1), ("newest", 3), ("middle", 2)]:
            await create_fleet(
                session=session,
                project=project,
                name=name,
                created_at=datetime(2023, 1, day, tzinfo=timezone.utc),
            )
        response = await client.post(
            f"/api/project/{project.name}/fleets/list",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        assert [f["name"] for f in response.json()] == ["newest", "middle", "oldest"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_imported_fleet_with_include_imported(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(session, name="exporter-project")
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer_user,
            project_role=ProjectRole.ADMIN,
        )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet")),
        )
        instance = await create_instance(
            session=session,
            project=exporter_project,
            fleet=fleet,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        await create_fleet(
            session=session,
            project=importer_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="local-fleet")),
        )
        response = await client.post(
            f"/api/project/{importer_project.name}/fleets/list",
            headers=get_auth_headers(importer_user.token),
            json={"include_imported": True},
        )
        assert response.status_code == 200
        response_json = response.json()
        response_json.sort(key=lambda f: f["name"])
        assert len(response_json) == 2
        assert response_json[0]["name"] == "exported-fleet"
        assert response_json[0]["project_name"] == "exporter-project"
        assert len(response_json[0]["instances"]) == 1
        assert response_json[0]["instances"][0]["id"] == str(instance.id)
        assert response_json[1]["name"] == "local-fleet"
        assert response_json[1]["project_name"] == "importer-project"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_not_returns_imported_fleet_without_include_imported(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(session, name="exporter-project")
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer_user,
            project_role=ProjectRole.ADMIN,
        )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet")),
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        await create_fleet(
            session=session,
            project=importer_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="local-fleet")),
        )
        response = await client.post(
            f"/api/project/{importer_project.name}/fleets/list",
            headers=get_auth_headers(importer_user.token),
            json={},  # No include_imported parameter
        )
        assert response.status_code == 200
        response_json = response.json()
        assert len(response_json) == 1
        assert response_json[0]["name"] == "local-fleet"
        assert response_json[0]["project_name"] == "importer-project"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_fleet_once_if_imported_twice(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(session, name="exporter-project")
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer_user,
            project_role=ProjectRole.USER,
        )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet")),
        )
        instance = await create_instance(
            session=session,
            project=exporter_project,
            fleet=fleet,
        )
        for name in ["export-1", "export-2"]:
            await create_export(
                session=session,
                exporter_project=exporter_project,
                importer_projects=[importer_project],
                exported_fleets=[fleet],
                name=name,
            )
        response = await client.post(
            f"/api/project/{importer_project.name}/fleets/list",
            headers=get_auth_headers(importer_user.token),
            json={"include_imported": True},
        )
        assert response.status_code == 200
        response_json = response.json()
        assert len(response_json) == 1
        assert response_json[0]["name"] == "exported-fleet"
        assert response_json[0]["project_name"] == "exporter-project"
        assert len(response_json[0]["instances"]) == 1
        assert response_json[0]["instances"][0]["id"] == str(instance.id)


class TestGetFleet:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/project/main/fleets/get")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(
        "by_id", [pytest.param(False, id="by-name"), pytest.param(True, id="by-id")]
    )
    async def test_returns_403_on_nonexistent_fleet_in_foreign_project(
        self, test_db, session: AsyncSession, client: AsyncClient, by_id: bool
    ):
        await create_project(session, name="test-project")
        user = await create_user(session, global_role=GlobalRole.USER)  # not a project member
        if by_id:
            body = {"id": str(uuid4())}
        else:
            body = {"name": "nonexistent"}
        response = await client.post(
            "/api/project/test-project/fleets/get",
            headers=get_auth_headers(user.token),
            json=body,
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(
        "by_id", [pytest.param(False, id="by-name"), pytest.param(True, id="by-id")]
    )
    async def test_returns_403_on_deleted_fleet_in_foreign_project(
        self, test_db, session: AsyncSession, client: AsyncClient, by_id: bool
    ):
        project = await create_project(session, name="test-project")
        user = await create_user(session, global_role=GlobalRole.USER)  # not a project member
        fleet = await create_fleet(
            session=session, project=project, deleted=True, name="deleted-fleet"
        )
        if by_id:
            body = {"id": str(fleet.id)}
        else:
            body = {"name": "deleted-fleet"}
        response = await client.post(
            "/api/project/test-project/fleets/get",
            headers=get_auth_headers(user.token),
            json=body,
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize("deleted", [False, True])
    async def test_returns_fleet_by_id(
        self, test_db, session: AsyncSession, client: AsyncClient, deleted: bool
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(
            session=session,
            project=project,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            deleted=deleted,
        )
        response = await client.post(
            f"/api/project/{project.name}/fleets/get",
            headers=get_auth_headers(user.token),
            json={"id": str(fleet.id)},
        )
        assert response.status_code == 200
        assert response.json() == {
            "id": str(fleet.id),
            "name": fleet.name,
            "project_name": project.name,
            "spec": json.loads(fleet.spec),
            "created_at": "2023-01-02T03:04:00Z",
            "status": fleet.status.value,
            "status_message": None,
            "instances": [],
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_not_deleted_fleet_by_name(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        active_fleet = await create_fleet(
            session=session,
            project=project,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            fleet_id=uuid4(),
        )
        deleted_fleet = await create_fleet(
            session=session,
            project=project,
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
            fleet_id=uuid4(),
            deleted=True,
        )
        assert active_fleet.name == deleted_fleet.name
        assert active_fleet.id != deleted_fleet.id
        response = await client.post(
            f"/api/project/{project.name}/fleets/get",
            headers=get_auth_headers(user.token),
            json={"name": active_fleet.name},
        )
        assert response.status_code == 200
        assert response.json() == {
            "id": str(active_fleet.id),
            "name": active_fleet.name,
            "project_name": project.name,
            "spec": json.loads(active_fleet.spec),
            "created_at": "2023-01-02T03:04:00Z",
            "status": active_fleet.status.value,
            "status_message": None,
            "instances": [],
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_not_returns_by_name_if_fleet_deleted(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project, deleted=True)
        response = await client.post(
            f"/api/project/{project.name}/fleets/get",
            headers=get_auth_headers(user.token),
            json={"name": fleet.name},
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_not_returns_by_name_if_fleet_does_not_exist(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        response = await client.post(
            f"/api/project/{project.name}/fleets/get",
            headers=get_auth_headers(user.token),
            json={"name": "some_fleet"},
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(
        "by_id", [pytest.param(False, id="by-name"), pytest.param(True, id="by-id")]
    )
    async def test_returns_foreign_fleet_to_global_admin(
        self, test_db, session: AsyncSession, client: AsyncClient, by_id: bool
    ):
        admin = await create_user(session, global_role=GlobalRole.ADMIN)
        project = await create_project(session, name="test-project")
        fleet = await create_fleet(session=session, project=project, name="test-fleet")
        if by_id:
            body = {"id": str(fleet.id)}
        else:
            body = {"name": "test-fleet"}
        response = await client.post(
            "/api/project/test-project/fleets/get",
            headers=get_auth_headers(admin.token),
            json=body,
        )
        assert response.status_code == 200
        assert response.json()["name"] == "test-fleet"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(
        "by_id", [pytest.param(False, id="by-name"), pytest.param(True, id="by-id")]
    )
    async def test_returns_imported_fleet(
        self, test_db, session: AsyncSession, client: AsyncClient, by_id: bool
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(session, name="exporter-project")
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer_user,
            project_role=ProjectRole.ADMIN,
        )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet")),
        )
        instance = await create_instance(
            session=session,
            project=exporter_project,
            fleet=fleet,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        if by_id:
            body = {"id": str(fleet.id)}
        else:
            body = {"name": "exported-fleet"}
        response = await client.post(
            "/api/project/exporter-project/fleets/get",
            headers=get_auth_headers(importer_user.token),
            json=body,
        )
        assert response.status_code == 200
        assert response.json()["id"] == str(fleet.id)
        assert response.json()["name"] == "exported-fleet"
        assert response.json()["project_name"] == "exporter-project"
        assert len(response.json()["instances"]) == 1
        assert response.json()["instances"][0]["id"] == str(instance.id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(
        "by_id", [pytest.param(False, id="by-name"), pytest.param(True, id="by-id")]
    )
    async def test_returns_403_on_foreign_fleet_if_not_imported(
        self, test_db, session: AsyncSession, client: AsyncClient, by_id: bool
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        not_importer_user = await create_user(
            session, name="not-importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(
            session, name="exporter-project", owner=importer_user
        )
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        not_importer_project = await create_project(
            session, name="not-importer-project", owner=not_importer_user
        )
        await add_project_member(
            session=session,
            project=not_importer_project,
            user=not_importer_user,
            project_role=ProjectRole.USER,
        )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet")),
        )
        await create_instance(
            session=session,
            project=exporter_project,
            fleet=fleet,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        if by_id:
            body = {"id": str(fleet.id)}
        else:
            body = {"name": "exported-fleet"}
        response = await client.post(
            "/api/project/exporter-project/fleets/get",
            headers=get_auth_headers(not_importer_user.token),
            json=body,
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "client_version,expected_fleets",
        [
            (
                "0.20.13",
                [
                    "my-fleet",
                    "other-project/other-fleet",
                ],
            ),
            (
                "0.20.14",
                [
                    {"project": None, "name": "my-fleet"},
                    {"project": "other-project", "name": "other-fleet"},
                ],
            ),
            (
                None,
                [
                    {"project": None, "name": "my-fleet"},
                    {"project": "other-project", "name": "other-fleet"},
                ],
            ),
        ],
    )
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_patches_profile_fleets_for_old_clients(
        self,
        test_db,
        session: AsyncSession,
        client: AsyncClient,
        client_version: Optional[str],
        expected_fleets: list,
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)

        fleets: list[Union[EntityReference, str]] = [
            EntityReference(project=None, name="my-fleet"),
            EntityReference(project="other-project", name="other-fleet"),
        ]
        spec = get_fleet_spec(
            profile=Profile(fleets=fleets),
        )
        fleet = await create_fleet(session=session, project=project, spec=spec)

        headers = get_auth_headers(user.token)
        if client_version is not None:
            headers["X-API-Version"] = client_version
        response = await client.post(
            f"/api/project/{project.name}/fleets/get",
            headers=headers,
            json={"id": str(fleet.id)},
        )

        assert response.status_code == 200
        assert response.json()["spec"]["profile"]["fleets"] == expected_fleets


class TestApplyFleetPlan:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/project/main/fleets/apply")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @time_machine.travel(datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc), tick=False)
    async def test_creates_fleet(self, test_db, session: AsyncSession, client: AsyncClient):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        spec = get_fleet_spec(conf=get_fleet_configuration())
        response = await client.post(
            f"/api/project/{project.name}/fleets/apply",
            headers=get_auth_headers(user.token),
            json={"plan": {"spec": spec.model_dump()}, "force": False},
        )
        assert response.status_code == 200
        assert response.json() == {
            "id": SomeUUID4Str(),
            "name": spec.configuration.name,
            "project_name": project.name,
            "spec": {
                "configuration_path": spec.configuration_path,
                "configuration": {
                    "nodes": {"min": 1, "max": 1},
                    "placement": None,
                    "env": {},
                    "ssh_config": None,
                    "resources": None,
                    "backends": None,
                    "regions": None,
                    "availability_zones": None,
                    "instance_types": None,
                    "spot_policy": None,
                    "retry": None,
                    "max_price": None,
                    "idle_duration": None,
                    "type": "fleet",
                    "name": "test-fleet",
                    "reservation": None,
                    "blocks": 1,
                    "tags": None,
                    "backend_options": None,
                },
                "profile": {
                    "backends": None,
                    "regions": None,
                    "availability_zones": None,
                    "instance_types": None,
                    "spot_policy": None,
                    "retry": None,
                    "max_duration": None,
                    "stop_duration": None,
                    "volume_detach_duration": None,
                    "max_price": None,
                    "creation_policy": None,
                    "idle_duration": None,
                    "utilization_policy": None,
                    "startup_order": None,
                    "stop_criteria": None,
                    "schedule": None,
                    "name": "",
                    "default": False,
                    "reservation": None,
                    "fleets": None,
                    "tags": None,
                    "backend_options": None,
                    "instances": None,
                },
                "autocreated": False,
            },
            "created_at": "2023-01-02T03:04:00Z",
            "status": "active",
            "status_message": None,
            "instances": [
                {
                    "id": SomeUUID4Str(),
                    "project_name": project.name,
                    "name": f"{spec.configuration.name}-0",
                    "fleet_id": SomeUUID4Str(),
                    "fleet_name": spec.configuration.name,
                    "instance_num": 0,
                    "job_name": None,
                    "hostname": None,
                    "status": "pending",
                    "unreachable": False,
                    "drain": False,
                    "health_status": "healthy",
                    "termination_reason": None,
                    "termination_reason_message": None,
                    "created": "2023-01-02T03:04:00Z",
                    "finished_at": None,
                    "backend": None,
                    "region": None,
                    "availability_zone": None,
                    "instance_type": None,
                    "price": None,
                    "total_blocks": 1,
                    "busy_blocks": 0,
                    "gpu_driver": None,
                    "users": [],
                }
            ],
        }
        for instance in response.json()["instances"]:
            assert instance["fleet_id"] == response.json()["id"]
        res = await session.execute(select(FleetModel))
        assert res.scalar_one()
        res = await session.execute(select(InstanceModel))
        assert res.unique().scalar_one()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @time_machine.travel(datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc), tick=False)
    async def test_creates_ssh_fleet(self, test_db, session: AsyncSession, client: AsyncClient):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        conf = get_ssh_fleet_configuration(
            name="test-ssh-fleet",
            user="ubuntu",
            ssh_key=SSHKey(public="", private=get_private_key_string()),
            hosts=["1.1.1.1"],
            network=None,
        )
        spec = get_fleet_spec(conf=conf)
        response = await client.post(
            f"/api/project/{project.name}/fleets/apply",
            headers=get_auth_headers(user.token),
            json={"plan": {"spec": spec.model_dump()}, "force": False},
        )
        assert response.status_code == 200, response.json()
        assert response.json() == {
            "id": SomeUUID4Str(),
            "name": spec.configuration.name,
            "project_name": project.name,
            "spec": {
                "configuration_path": spec.configuration_path,
                "configuration": {
                    "env": {},
                    "ssh_config": {
                        "user": "ubuntu",
                        "port": None,
                        "identity_file": None,
                        "ssh_key": None,  # should not return ssh_key
                        "proxy_jump": None,
                        "hosts": ["1.1.1.1"],
                        "network": None,
                    },
                    "nodes": None,
                    "placement": None,
                    "resources": None,
                    "backends": None,
                    "regions": None,
                    "availability_zones": None,
                    "instance_types": None,
                    "spot_policy": None,
                    "retry": None,
                    "max_price": None,
                    "idle_duration": None,
                    "type": "fleet",
                    "name": spec.configuration.name,
                    "reservation": None,
                    "blocks": 1,
                    "tags": None,
                    "backend_options": None,
                },
                "profile": {
                    "backends": None,
                    "regions": None,
                    "availability_zones": None,
                    "instance_types": None,
                    "spot_policy": None,
                    "retry": None,
                    "max_duration": None,
                    "stop_duration": None,
                    "volume_detach_duration": None,
                    "max_price": None,
                    "creation_policy": None,
                    "idle_duration": None,
                    "utilization_policy": None,
                    "startup_order": None,
                    "stop_criteria": None,
                    "schedule": None,
                    "name": "",
                    "default": False,
                    "reservation": None,
                    "fleets": None,
                    "tags": None,
                    "backend_options": None,
                    "instances": None,
                },
                "autocreated": False,
            },
            "created_at": "2023-01-02T03:04:00Z",
            "status": "active",
            "status_message": None,
            "instances": [
                {
                    "id": SomeUUID4Str(),
                    "project_name": project.name,
                    "backend": "remote",
                    "instance_type": {
                        "name": "ssh",
                        "resources": {
                            "cpu_arch": None,
                            "cpus": 2,
                            "memory_mib": 8,
                            "gpus": [],
                            "spot": False,
                            "disk": {"size_mib": 102400},
                            "description": "",
                        },
                    },
                    "name": f"{spec.configuration.name}-0",
                    "fleet_id": SomeUUID4Str(),
                    "fleet_name": spec.configuration.name,
                    "instance_num": 0,
                    "job_name": None,
                    "hostname": "1.1.1.1",
                    "status": "pending",
                    "unreachable": False,
                    "drain": False,
                    "health_status": "healthy",
                    "termination_reason": None,
                    "termination_reason_message": None,
                    "created": "2023-01-02T03:04:00Z",
                    "finished_at": None,
                    "region": "remote",
                    "availability_zone": None,
                    "price": 0.0,
                    "total_blocks": 1,
                    "busy_blocks": 0,
                    "gpu_driver": None,
                    "users": [],
                }
            ],
        }
        for instance in response.json()["instances"]:
            assert instance["fleet_id"] == response.json()["id"]
        res = await session.execute(select(FleetModel))
        assert res.scalar_one()
        res = await session.execute(select(InstanceModel))
        instance = res.unique().scalar_one()
        assert instance.remote_connection_info is not None

    @pytest.mark.parametrize(
        ["top_level_blocks", "host_blocks", "host_type", "expected_blocks"],
        [
            pytest.param(None, None, str, 1, id="global-default-string"),
            pytest.param(None, None, SSHHostParams, 1, id="global-default-object"),
            pytest.param(4, None, str, 4, id="top-level-int-string"),
            pytest.param(4, None, SSHHostParams, 4, id="top-level-int-object"),
            pytest.param("auto", None, str, None, id="top-level-auto-string"),
            pytest.param("auto", None, SSHHostParams, None, id="top-level-auto-object"),
            pytest.param("auto", 4, SSHHostParams, 4, id="host-level-int"),
            pytest.param(4, "auto", SSHHostParams, None, id="host-level-auto"),
        ],
    )
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_creates_ssh_fleet_with_blocks(
        self,
        test_db,
        session: AsyncSession,
        client: AsyncClient,
        top_level_blocks: Optional[Union[int, Literal["auto"]]],
        host_blocks: Optional[Union[int, Literal["auto"]]],
        host_type: Union[type[str], type[SSHHostParams]],
        expected_blocks: Optional[int],
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        if host_type is str:
            host = "1.1.1.1"
        elif host_blocks is None:
            host = SSHHostParams(hostname="1.1.1.1")
        else:
            host = SSHHostParams(hostname="1.1.1.1", blocks=host_blocks)
        conf = get_ssh_fleet_configuration(blocks=top_level_blocks, hosts=[host])
        spec = get_fleet_spec(conf=conf)
        response = await client.post(
            f"/api/project/{project.name}/fleets/apply",
            headers=get_auth_headers(user.token),
            json={"plan": {"spec": spec.model_dump()}, "force": False},
        )
        assert response.status_code == 200, response.json()
        res = await session.execute(select(FleetModel))
        assert len(res.scalars().all()) == 1
        res = await session.execute(select(InstanceModel))
        instance = res.scalar_one()
        assert instance.total_blocks == expected_blocks

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @time_machine.travel(datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc), tick=False)
    async def test_updates_ssh_fleet(self, test_db, session: AsyncSession, client: AsyncClient):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        current_conf = get_ssh_fleet_configuration(
            name="test-ssh-fleet",
            user="ubuntu",
            ssh_key=SSHKey(public="", private=get_private_key_string()),
            hosts=["10.0.0.100"],
            network=None,
        )
        current_spec = get_fleet_spec(conf=current_conf)
        spec = current_spec.model_copy(deep=True)
        # 10.0.0.100 removed, 10.0.0.101 added
        assert spec.configuration.ssh_config is not None
        spec.configuration.ssh_config.hosts = ["10.0.0.101"]

        fleet = await create_fleet(session=session, project=project, spec=current_spec)
        instance_type = InstanceType(
            name="ssh",
            resources=Resources(cpus=2, memory_mib=8, gpus=[], spot=False),
        )
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            backend=BackendType.REMOTE,
            name="test-ssh-fleet-0",
            region="remote",
            price=0.0,
            status=InstanceStatus.IDLE,
            offer=get_instance_offer_with_availability(
                backend=BackendType.REMOTE,
                region="remote",
                price=0.0,
            ),
            job_provisioning_data=get_job_provisioning_data(
                backend=BackendType.REMOTE,
                region="remote",
                price=0.0,
                instance_type=instance_type,
                hostname="10.0.0.100",
            ),
            remote_connection_info=get_remote_connection_info(host="10.0.0.100"),
        )

        response = await client.post(
            f"/api/project/{project.name}/fleets/apply",
            headers=get_auth_headers(user.token),
            json={
                "plan": {
                    "spec": spec.model_dump(),
                    "current_resource": _fleet_model_to_json_dict(fleet),
                },
                "force": False,
            },
        )

        assert response.status_code == 200, response.json()
        assert response.json() == {
            "id": str(fleet.id),
            "name": spec.configuration.name,
            "project_name": project.name,
            "spec": {
                "configuration_path": spec.configuration_path,
                "configuration": {
                    "env": {},
                    "ssh_config": {
                        "user": "ubuntu",
                        "port": None,
                        "identity_file": None,
                        "ssh_key": None,  # should not return ssh_key
                        "proxy_jump": None,
                        "hosts": ["10.0.0.101"],
                        "network": None,
                    },
                    "nodes": None,
                    "placement": None,
                    "resources": None,
                    "backends": None,
                    "regions": None,
                    "availability_zones": None,
                    "instance_types": None,
                    "spot_policy": None,
                    "retry": None,
                    "max_price": None,
                    "idle_duration": None,
                    "type": "fleet",
                    "name": spec.configuration.name,
                    "reservation": None,
                    "blocks": 1,
                    "tags": None,
                    "backend_options": None,
                },
                "profile": {
                    "backends": None,
                    "regions": None,
                    "availability_zones": None,
                    "instance_types": None,
                    "spot_policy": None,
                    "retry": None,
                    "max_duration": None,
                    "stop_duration": None,
                    "volume_detach_duration": None,
                    "max_price": None,
                    "creation_policy": None,
                    "idle_duration": None,
                    "utilization_policy": None,
                    "startup_order": None,
                    "stop_criteria": None,
                    "schedule": None,
                    "name": "",
                    "default": False,
                    "reservation": None,
                    "fleets": None,
                    "tags": None,
                    "backend_options": None,
                    "instances": None,
                },
                "autocreated": False,
            },
            "created_at": "2023-01-02T03:04:00Z",
            "status": "active",
            "status_message": None,
            "instances": [
                {
                    "id": str(instance.id),
                    "project_name": project.name,
                    "backend": "remote",
                    "instance_type": {
                        "name": "ssh",
                        "resources": {
                            "cpu_arch": None,
                            "cpus": 2,
                            "memory_mib": 8,
                            "gpus": [],
                            "spot": False,
                            "disk": {"size_mib": 102400},
                            "description": "",
                        },
                    },
                    "name": "test-ssh-fleet-0",
                    "fleet_id": str(fleet.id),
                    "fleet_name": "test-ssh-fleet",
                    "instance_num": 0,
                    "job_name": None,
                    "hostname": "10.0.0.100",
                    "status": "terminating",
                    "unreachable": False,
                    "drain": False,
                    "health_status": "healthy",
                    "termination_reason": "terminated_by_user",
                    "termination_reason_message": None,
                    "created": "2023-01-02T03:04:00Z",
                    "finished_at": None,
                    "region": "remote",
                    "availability_zone": None,
                    "price": 0.0,
                    "total_blocks": 1,
                    "busy_blocks": 0,
                    "gpu_driver": None,
                    "users": [],
                },
                {
                    "id": SomeUUID4Str(),
                    "project_name": project.name,
                    "backend": "remote",
                    "instance_type": {
                        "name": "ssh",
                        "resources": {
                            "cpu_arch": None,
                            "cpus": 2,
                            "memory_mib": 8,
                            "gpus": [],
                            "spot": False,
                            "disk": {"size_mib": 102400},
                            "description": "",
                        },
                    },
                    "name": "test-ssh-fleet-1",
                    "fleet_id": str(fleet.id),
                    "fleet_name": "test-ssh-fleet",
                    "instance_num": 1,
                    "job_name": None,
                    "hostname": "10.0.0.101",
                    "status": "pending",
                    "unreachable": False,
                    "drain": False,
                    "health_status": "healthy",
                    "termination_reason": None,
                    "termination_reason_message": None,
                    "created": "2023-01-02T03:04:00Z",
                    "finished_at": None,
                    "region": "remote",
                    "availability_zone": None,
                    "price": 0.0,
                    "total_blocks": 1,
                    "busy_blocks": 0,
                    "gpu_driver": None,
                    "users": [],
                },
            ],
        }
        res = await session.execute(select(FleetModel))
        assert res.scalar_one()
        await session.refresh(instance)
        assert instance.status == InstanceStatus.TERMINATING
        res = await session.execute(
            select(InstanceModel).where(InstanceModel.id == response.json()["instances"][1]["id"])
        )
        instance = res.unique().scalar_one()
        assert instance.status == InstanceStatus.PENDING
        assert instance.remote_connection_info is not None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_updates_cloud_fleet_nodes_in_place_when_fleet_in_use(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        current_spec = get_fleet_spec(
            conf=get_fleet_configuration(nodes=FleetNodesSpec(min=0, target=0, max=2))
        )
        fleet = await create_fleet(session=session, project=project, spec=current_spec)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user, fleet=fleet)
        job = await create_job(session=session, run=run, fleet=fleet)
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            job=job,
            status=InstanceStatus.BUSY,
            instance_num=0,
        )
        spec = current_spec.model_copy(deep=True)
        spec.configuration.nodes = FleetNodesSpec(min=1, target=1, max=3)

        response = await client.post(
            f"/api/project/{project.name}/fleets/apply",
            headers=get_auth_headers(user.token),
            json={
                "plan": {
                    "spec": spec.model_dump(),
                    "current_resource": _fleet_model_to_json_dict(fleet),
                },
                "force": False,
            },
        )

        response_json = response.json()
        assert response.status_code == 200, response_json
        assert response_json["id"] == str(fleet.id)
        assert response_json["spec"]["configuration"]["nodes"] == {"min": 1, "max": 3}

        await session.refresh(fleet)
        await session.refresh(instance)
        assert json.loads(fleet.spec)["configuration"]["nodes"] == {"min": 1, "max": 3}
        assert instance.status == InstanceStatus.BUSY

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_updates_cloud_fleet_nodes_target_without_changing_instance_count(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        current_spec = get_fleet_spec(
            conf=get_fleet_configuration(nodes=FleetNodesSpec(min=0, target=0, max=1))
        )
        fleet = await create_fleet(session=session, project=project, spec=current_spec)
        spec = current_spec.model_copy(deep=True)
        spec.configuration.nodes = FleetNodesSpec(min=0, target=1, max=1)

        response = await client.post(
            f"/api/project/{project.name}/fleets/apply",
            headers=get_auth_headers(user.token),
            json={
                "plan": {
                    "spec": spec.model_dump(),
                    "current_resource": _fleet_model_to_json_dict(fleet),
                },
                "force": False,
            },
        )

        response_json = response.json()
        assert response.status_code == 200, response_json
        assert response_json["id"] == str(fleet.id)
        assert response_json["spec"]["configuration"]["nodes"] == {
            "min": 0,
            "target": 1,
            "max": 1,
        }

        await session.refresh(fleet)
        assert json.loads(fleet.spec)["configuration"]["nodes"] == {
            "min": 0,
            "target": 1,
            "max": 1,
        }
        res = await session.execute(
            select(InstanceModel).where(
                InstanceModel.fleet_id == fleet.id,
                InstanceModel.deleted == False,
            )
        )
        assert list(res.scalars().all()) == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @time_machine.travel(datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc), tick=False)
    async def test_errors_if_ssh_key_is_bad(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        spec = get_fleet_spec(
            conf=FleetConfiguration(
                name="test-ssh-fleet",
                ssh_config=SSHParams(
                    user="ubuntu",
                    ssh_key=SSHKey(public="", private="123"),
                    hosts=["1.1.1.1"],
                    network=None,
                ),
            )
        )
        response = await client.post(
            f"/api/project/{project.name}/fleets/apply",
            headers=get_auth_headers(user.token),
            json={"plan": {"spec": spec.model_dump()}, "force": False},
        )
        assert response.status_code == 400

    @pytest.mark.parametrize(
        ["field_name", "field_value"],
        [
            pytest.param("backends", [BackendType.AWS], id="backends"),
            pytest.param("regions", ["eu-west-1"], id="regions"),
            pytest.param("instance_types", ["g6e.24xlarge"], id="instance_types"),
            pytest.param("idle_duration", 60, id="idle_duration"),
            pytest.param("tags", {}, id="tags"),  # falsy value
        ],
    )
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_errors_if_ssh_fleet_uses_backend_only_field(
        self,
        test_db,
        session: AsyncSession,
        client: AsyncClient,
        field_name: str,
        field_value: Any,
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        conf = get_ssh_fleet_configuration(name="test-ssh-fleet", hosts=["1.1.1.1"])
        setattr(conf, field_name, field_value)
        spec = get_fleet_spec(conf=conf)
        response = await client.post(
            f"/api/project/{project.name}/fleets/apply",
            headers=get_auth_headers(user.token),
            json={"plan": {"spec": spec.model_dump()}, "force": False},
        )
        assert response.status_code == 400, response.json()
        assert response.json()["detail"][0]["msg"] == (
            f"SSH fleet configuration does not support the following fields: ['{field_name}']"
        )

    @pytest.mark.parametrize(
        ["field_name", "field_value"],
        [
            pytest.param("env", Env.model_validate({"K": "V"}), id="env"),
        ],
    )
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_errors_if_backend_fleet_uses_ssh_only_field(
        self,
        test_db,
        session: AsyncSession,
        client: AsyncClient,
        field_name: str,
        field_value: Any,
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        conf = get_fleet_configuration()
        setattr(conf, field_name, field_value)
        spec = get_fleet_spec(conf=conf)
        response = await client.post(
            f"/api/project/{project.name}/fleets/apply",
            headers=get_auth_headers(user.token),
            json={"plan": {"spec": spec.model_dump()}, "force": False},
        )
        assert response.status_code == 400, response.json()
        assert response.json()["detail"][0]["msg"] == (
            f"Backend fleet configuration does not support the following fields: ['{field_name}']"
        )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_forbids_if_no_permission_to_manage_ssh_fleets(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        spec = get_fleet_spec(
            conf=FleetConfiguration(
                name="test-ssh-fleet",
                ssh_config=SSHParams(
                    user="ubuntu",
                    ssh_key=SSHKey(public="", private=get_private_key_string()),
                    hosts=["1.1.1.1"],
                    network=None,
                ),
            )
        )
        with default_permissions_context(
            DefaultPermissions(allow_non_admins_manage_ssh_fleets=False)
        ):
            response = await client.post(
                f"/api/project/{project.name}/fleets/apply",
                headers=get_auth_headers(user.token),
                json={"plan": {"spec": spec.model_dump()}, "force": False},
            )
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_importer_member_cannot_apply_plan_on_imported_fleet(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(session, name="exporter-project")
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer_user,
            project_role=ProjectRole.ADMIN,
        )
        spec = get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet"))
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=spec,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        response = await client.post(
            f"/api/project/{exporter_project.name}/fleets/apply",
            headers=get_auth_headers(importer_user.token),
            json={"plan": {"spec": spec.model_dump()}, "force": False},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_errors_if_fleets_per_project_limit_reached(
        self, test_db, session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(settings, "SERVER_FLEETS_PER_PROJECT_LIMIT", 2)
        user = await create_user(session, global_role=GlobalRole.ADMIN)
        project = await create_project(session)
        await create_fleet(session=session, project=project, name="fleet-1")
        await create_fleet(
            session=session, project=project, name="fleet-2", status=FleetStatus.TERMINATING
        )
        spec = get_fleet_spec(conf=get_fleet_configuration(name="fleet-3"))
        response = await client.post(
            f"/api/project/{project.name}/fleets/apply",
            headers=get_auth_headers(user.token),
            json={"plan": {"spec": spec.model_dump()}, "force": False},
        )
        assert response.status_code == 400
        assert "Project fleet limit reached (2)" in response.text
        res = await session.execute(select(FleetModel))
        assert len(res.scalars().all()) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_fleets_per_project_limit_ignores_deleted_and_other_projects_fleets(
        self, test_db, session: AsyncSession, client: AsyncClient, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(settings, "SERVER_FLEETS_PER_PROJECT_LIMIT", 1)
        user = await create_user(session, global_role=GlobalRole.ADMIN)
        project = await create_project(session, owner=user, name="project")
        other_project = await create_project(session, owner=user, name="other-project")
        await create_fleet(session=session, project=project, name="fleet-1", deleted=True)
        await create_fleet(session=session, project=other_project, name="fleet-2")
        spec = get_fleet_spec(conf=get_fleet_configuration(name="fleet-3"))
        response = await client.post(
            f"/api/project/{project.name}/fleets/apply",
            headers=get_auth_headers(user.token),
            json={"plan": {"spec": spec.model_dump()}, "force": False},
        )
        assert response.status_code == 200
        assert response.json()["name"] == "fleet-3"


@pytest.fixture
def no_lock_retry_wait(monkeypatch: pytest.MonkeyPatch):
    """Makes tests asserting lock contention errors exhaust the retries without waiting."""
    monkeypatch.setattr(fleets_services, "_LOCK_RETRY_INTERVAL", 0)


class TestDeleteFleets:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/project/main/fleets/delete")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_terminates_fleet_instances(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session,
            project=project,
        )
        fleet.instances.append(instance)
        await session.commit()
        response = await client.post(
            f"/api/project/{project.name}/fleets/delete",
            headers=get_auth_headers(user.token),
            json={"names": [fleet.name]},
        )
        assert response.status_code == 200
        await session.refresh(fleet)
        await session.refresh(instance)
        assert not fleet.deleted  # should not be deleted yet
        assert fleet.status == FleetStatus.TERMINATING
        assert fleet.skip_min_processing_interval
        assert instance.status == InstanceStatus.TERMINATING

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_400_when_fleet_in_use(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project)
        repo = await create_repo(
            session=session,
            project_id=project.id,
        )
        await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            fleet=fleet,
        )
        response = await client.post(
            f"/api/project/{project.name}/fleets/delete",
            headers=get_auth_headers(user.token),
            json={"names": [fleet.name]},
        )
        assert response.status_code == 400
        await session.refresh(fleet)
        assert not fleet.deleted

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_400_when_fleet_instance_in_use(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project)
        repo = await create_repo(
            session=session,
            project_id=project.id,
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
        )
        job = await create_job(
            session=session,
            run=run,
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
            job=job,
        )
        fleet.instances.append(instance)
        await session.commit()
        response = await client.post(
            f"/api/project/{project.name}/fleets/delete",
            headers=get_auth_headers(user.token),
            json={"names": [fleet.name]},
        )
        assert response.status_code == 400
        await session.refresh(fleet)
        assert not fleet.deleted
        assert instance.status == InstanceStatus.BUSY

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_400_when_fleet_locked(
        self, test_db, session: AsyncSession, client: AsyncClient, no_lock_retry_wait
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session,
            project=project,
        )
        fleet.instances.append(instance)
        fleet.lock_expires_at = datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc)
        await session.commit()

        response = await client.post(
            f"/api/project/{project.name}/fleets/delete",
            headers=get_auth_headers(user.token),
            json={"names": [fleet.name]},
        )
        assert response.status_code == 400

        await session.refresh(fleet)
        await session.refresh(instance)
        assert fleet.status != FleetStatus.TERMINATING
        assert instance.status != InstanceStatus.TERMINATING

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_forbids_if_no_permission_to_manage_ssh_fleets(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        spec = get_fleet_spec(
            conf=FleetConfiguration(
                name="test-ssh-fleet",
                ssh_config=SSHParams(
                    user="ubuntu",
                    ssh_key=SSHKey(public="", private=get_private_key_string()),
                    hosts=["1.1.1.1"],
                    network=None,
                ),
            )
        )
        fleet = await create_fleet(session=session, project=project, spec=spec)
        with default_permissions_context(
            DefaultPermissions(allow_non_admins_manage_ssh_fleets=False)
        ):
            response = await client.post(
                f"/api/project/{project.name}/fleets/delete",
                headers=get_auth_headers(user.token),
                json={"names": [fleet.name]},
            )
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_importer_member_cannot_delete_imported_fleet(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(session, name="exporter-project")
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer_user,
            project_role=ProjectRole.ADMIN,
        )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet")),
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        response = await client.post(
            f"/api/project/{exporter_project.name}/fleets/delete",
            headers=get_auth_headers(importer_user.token),
            json={"names": [fleet.name]},
        )
        assert response.status_code == 403


class TestDeleteFleetInstances:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/project/main/fleets/delete_instances")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_terminates_fleet_instances(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project)
        instance1 = await create_instance(
            session=session,
            project=project,
            instance_num=1,
        )
        instance2 = await create_instance(
            session=session,
            project=project,
            instance_num=2,
            status=InstanceStatus.IDLE,
        )
        instance3 = await create_instance(
            session=session,
            project=project,
            instance_num=3,
            status=InstanceStatus.BUSY,
        )
        fleet.instances.append(instance1)
        fleet.instances.append(instance2)
        fleet.instances.append(instance3)
        repo = await create_repo(
            session=session,
            project_id=project.id,
        )
        # Run assigned to instance 3. Should not interfere with deleting instance 1.
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            fleet=fleet,
        )
        await create_job(
            session=session,
            run=run,
            instance=instance3,
        )
        response = await client.post(
            f"/api/project/{project.name}/fleets/delete_instances",
            headers=get_auth_headers(user.token),
            json={"name": fleet.name, "instance_nums": [1]},
        )
        assert response.status_code == 200
        await session.refresh(fleet)
        await session.refresh(instance1)
        await session.refresh(instance2)

        assert instance1.status == InstanceStatus.TERMINATING
        assert instance2.status != InstanceStatus.TERMINATING
        assert fleet.status != FleetStatus.TERMINATING

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_ignores_lock_on_non_selected_instances(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project)
        instance1 = await create_instance(
            session=session,
            project=project,
            instance_num=1,
        )
        instance2 = await create_instance(
            session=session,
            project=project,
            instance_num=2,
        )
        fleet.instances.append(instance1)
        fleet.instances.append(instance2)
        instance2.lock_expires_at = datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc)
        await session.commit()

        response = await client.post(
            f"/api/project/{project.name}/fleets/delete_instances",
            headers=get_auth_headers(user.token),
            json={"name": fleet.name, "instance_nums": [1]},
        )
        assert response.status_code == 200
        await session.refresh(fleet)
        await session.refresh(instance1)
        await session.refresh(instance2)
        assert instance1.status == InstanceStatus.TERMINATING
        assert instance2.status != InstanceStatus.TERMINATING
        assert fleet.status != FleetStatus.TERMINATING

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_400_when_selected_instance_locked(
        self, test_db, session: AsyncSession, client: AsyncClient, no_lock_retry_wait
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project)
        instance1 = await create_instance(
            session=session,
            project=project,
            instance_num=1,
        )
        instance2 = await create_instance(
            session=session,
            project=project,
            instance_num=2,
        )
        fleet.instances.append(instance1)
        fleet.instances.append(instance2)
        instance1.lock_expires_at = datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc)
        await session.commit()

        response = await client.post(
            f"/api/project/{project.name}/fleets/delete_instances",
            headers=get_auth_headers(user.token),
            json={"name": fleet.name, "instance_nums": [1]},
        )
        assert response.status_code == 400
        await session.refresh(fleet)
        await session.refresh(instance1)
        await session.refresh(instance2)
        assert instance1.status != InstanceStatus.TERMINATING
        assert instance2.status != InstanceStatus.TERMINATING
        assert fleet.status != FleetStatus.TERMINATING

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_400_when_deleting_busy_instances(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project)
        repo = await create_repo(
            session=session,
            project_id=project.id,
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
        )
        job = await create_job(
            session=session,
            run=run,
        )
        instance = await create_instance(
            session=session,
            project=project,
            instance_num=1,
            status=InstanceStatus.BUSY,
            job=job,
        )
        fleet.instances.append(instance)
        await session.commit()
        response = await client.post(
            f"/api/project/{project.name}/fleets/delete_instances",
            headers=get_auth_headers(user.token),
            json={"name": fleet.name, "instance_nums": [1]},
        )
        assert response.status_code == 400
        await session.refresh(fleet)
        await session.refresh(instance)

        assert instance.status != InstanceStatus.TERMINATING
        assert fleet.status != FleetStatus.TERMINATING

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_400_when_fleet_locked(
        self, test_db, session: AsyncSession, client: AsyncClient, no_lock_retry_wait
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session,
            project=project,
            instance_num=1,
        )
        fleet.instances.append(instance)
        fleet.lock_expires_at = datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc)
        await session.commit()

        response = await client.post(
            f"/api/project/{project.name}/fleets/delete_instances",
            headers=get_auth_headers(user.token),
            json={"name": fleet.name, "instance_nums": [1]},
        )
        assert response.status_code == 400

        await session.refresh(fleet)
        await session.refresh(instance)
        assert fleet.status != FleetStatus.TERMINATING
        assert instance.status != InstanceStatus.TERMINATING

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_importer_member_cannot_delete_imported_fleet_instances(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(session, name="exporter-project")
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer_user,
            project_role=ProjectRole.ADMIN,
        )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet")),
        )
        await create_instance(
            session=session,
            project=exporter_project,
            fleet=fleet,
            instance_num=1,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        response = await client.post(
            f"/api/project/{exporter_project.name}/fleets/delete_instances",
            headers=get_auth_headers(importer_user.token),
            json={"name": fleet.name, "instance_nums": [1]},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_rejects_deleting_placeholder_instance(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project)
        await create_instance(
            session=session,
            project=project,
            fleet=fleet,
            instance_num=0,
            status=InstanceStatus.PENDING,
            provisioning_job_id=uuid4(),
            offer=None,
            job_provisioning_data=None,
        )
        response = await client.post(
            f"/api/project/{project.name}/fleets/delete_instances",
            headers=get_auth_headers(user.token),
            json={"name": fleet.name, "instance_nums": [0]},
        )
        assert response.status_code == 400
        assert "provisioning" in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestDrainFleetInstances:
    async def _create_fleet(
        self, session: AsyncSession, spec: Optional[FleetSpec] = None
    ) -> tuple[UserModel, ProjectModel, FleetModel, list[InstanceModel]]:
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(
            session=session,
            project=project,
            spec=spec or get_fleet_spec(get_ssh_fleet_configuration()),
        )
        instances = [
            await create_instance(session=session, project=project, fleet=fleet, instance_num=num)
            for num in range(2)
        ]
        return user, project, fleet, instances

    async def _post(
        self,
        client: AsyncClient,
        user: UserModel,
        project: ProjectModel,
        action: str,
        instance_nums: list[int],
    ) -> Response:
        return await client.post(
            f"/api/project/{project.name}/fleets/{action}",
            headers=get_auth_headers(user.token),
            json={"name": "test-fleet", "instance_nums": instance_nums},
        )

    async def test_drains_and_resumes(self, test_db, session: AsyncSession, client: AsyncClient):
        user, project, _, instances = await self._create_fleet(session)
        for action, drain, message in [
            ("drain_instances", True, "Instance marked for draining"),
            ("resume_instances", False, "Instance resumed"),
        ]:
            for _ in range(2):  # Repeating changes nothing
                response = await self._post(client, user, project, action, [1])
                assert response.status_code == 200
            for instance in instances:
                await session.refresh(instance)
            assert [i.drain for i in instances] == [False, drain]
            # Resuming makes the runs waiting for capacity retry
            assert [i.last_job_processed_at is None for i in instances] == [True, drain]
            events = await list_events(session)
            assert [e.message for e in events].count(message) == 1
            assert events[-1].actor_user_id == user.id

    async def test_changes_nothing_if_instance_does_not_exist(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user, project, _, instances = await self._create_fleet(session)
        response = await self._post(client, user, project, "drain_instances", [0, 7])
        assert response.status_code == 400
        assert response.json()["detail"][0]["msg"] == "Fleet test-fleet has no instances [7]"
        await session.refresh(instances[0])
        assert not instances[0].drain

    async def test_returns_400_if_not_ssh_fleet(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user, project, _, _ = await self._create_fleet(session, spec=get_fleet_spec())
        response = await self._post(client, user, project, "drain_instances", [0])
        assert response.status_code == 400
        assert "Only instances of SSH fleets" in response.json()["detail"][0]["msg"]

    async def test_member_cannot_drain_if_only_admins_manage_ssh_fleets(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user, project, _, instances = await self._create_fleet(session)
        with default_permissions_context(
            DefaultPermissions(allow_non_admins_manage_ssh_fleets=False)
        ):
            response = await self._post(client, user, project, "drain_instances", [0])
        assert response.status_code == 403
        await session.refresh(instances[0])
        assert not instances[0].drain

    async def test_importer_cannot_drain(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        _, exporter_project, fleet, instances = await self._create_fleet(session)
        importer = await create_user(session, name="importer", global_role=GlobalRole.USER)
        importer_project = await create_project(session, name="importer-project", owner=importer)
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer,
            project_role=ProjectRole.ADMIN,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        for project, status_code in [(exporter_project, 403), (importer_project, 400)]:
            response = await self._post(client, importer, project, "drain_instances", [0])
            assert response.status_code == status_code
        await session.refresh(instances[0])
        assert not instances[0].drain


class TestGetPlan:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/project/main/fleets/get_plan")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_create_plan_for_new_fleet(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        offers = [
            InstanceOfferWithAvailability(
                backend=BackendType.AWS,
                instance=InstanceType(
                    name="instance",
                    resources=Resources(cpus=1, memory_mib=512, spot=False, gpus=[]),
                ),
                region="us",
                price=1.0,
                availability=InstanceAvailability.AVAILABLE,
            )
        ]
        spec = get_fleet_spec()
        backend_mock = Mock()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            backend_mock.TYPE = BackendType.AWS
            backend_mock.compute.return_value.get_offers.return_value = offers
            response = await client.post(
                f"/api/project/{project.name}/fleets/get_plan",
                headers=get_auth_headers(user.token),
                json={"spec": spec.model_dump()},
            )
            backend_mock.compute.return_value.get_offers.assert_called_once()

        assert response.status_code == 200
        assert response.json() == {
            "project_name": project.name,
            "user": user.name,
            "spec": json.loads(spec.model_dump_json()),
            "effective_spec": json.loads(spec.model_dump_json()),
            "current_resource": None,
            "offers": [json.loads(o.model_dump_json()) for o in offers],
            "total_offers": len(offers),
            "max_offer_price": 1.0,
            "action": "create",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_reuses_cached_offers_across_plans(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        vm_offer = get_instance_offer_with_availability(backend=BackendType.AWS)
        container_offer = get_instance_offer_with_availability(backend=BackendType.RUNPOD)
        vm_backend = Mock()
        vm_backend.TYPE = BackendType.AWS
        vm_backend.compute.return_value.get_offers.return_value = [vm_offer]
        container_backend = Mock()
        container_backend.TYPE = BackendType.RUNPOD
        container_backend.compute.return_value.get_offers.return_value = [container_offer]
        elastic_spec = get_fleet_spec()
        elastic_spec.configuration.nodes = FleetNodesSpec(min=0, target=0, max=2)
        spec = get_fleet_spec()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([vm_backend, container_backend]),
        ):
            responses = [
                await client.post(
                    f"/api/project/{project.name}/fleets/get_plan",
                    headers=get_auth_headers(user.token),
                    json={"spec": s.model_dump()},
                )
                for s in [elastic_spec, spec, elastic_spec]
            ]

        assert [r.status_code for r in responses] == [200, 200, 200]
        offer_backends = [[o["backend"] for o in r.json()["offers"]] for r in responses]
        # Fleets with nodes to provision get offers only from backends that can create instances.
        assert offer_backends == [["aws", "runpod"], ["aws"], ["aws", "runpod"]]
        vm_backend.compute.return_value.get_offers.assert_called_once()
        container_backend.compute.return_value.get_offers.assert_called_once()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_offers_for_elastic_container_backend_fleet(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        offer = get_instance_offer_with_availability(
            backend=BackendType.RUNPOD,
            region="US-OR-1",
            price=0.7185,
        )
        spec = get_fleet_spec(
            conf=get_fleet_configuration(nodes=FleetNodesSpec(min=0, target=0, max=1))
        )
        backend_mock = Mock()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            backend_mock.TYPE = BackendType.RUNPOD
            backend_mock.compute.return_value.get_offers.return_value = [offer]
            response = await client.post(
                f"/api/project/{project.name}/fleets/get_plan",
                headers=get_auth_headers(user.token),
                json={"spec": spec.model_dump()},
            )
            backend_mock.compute.return_value.get_offers.assert_called_once()

        response_json = response.json()
        assert response.status_code == 200, response_json
        assert response_json["offers"] == [json.loads(offer.model_dump_json())]
        assert response_json["total_offers"] == 1
        assert response_json["max_offer_price"] == offer.price

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_no_offers_for_non_elastic_container_backend_fleet(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        offer = get_instance_offer_with_availability(
            backend=BackendType.RUNPOD,
            region="US-OR-1",
            price=0.7185,
        )
        spec = get_fleet_spec(
            conf=get_fleet_configuration(nodes=FleetNodesSpec(min=0, target=1, max=1))
        )
        backend_mock = Mock()
        with patch(
            "dstack._internal.server.services.backends.cache.lease_project_backends",
            mock_lease([backend_mock]),
        ):
            backend_mock.TYPE = BackendType.RUNPOD
            backend_mock.compute.return_value.get_offers.return_value = [offer]
            response = await client.post(
                f"/api/project/{project.name}/fleets/get_plan",
                headers=get_auth_headers(user.token),
                json={"spec": spec.model_dump()},
            )
            backend_mock.compute.return_value.get_offers.assert_called_once()

        response_json = response.json()
        assert response.status_code == 200, response_json
        assert response_json["offers"] == []
        assert response_json["total_offers"] == 0
        assert response_json["max_offer_price"] is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_update_plan_for_existing_fleet(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        conf = get_ssh_fleet_configuration(hosts=["10.0.0.100"])
        spec = get_fleet_spec(conf=conf)
        effective_spec = spec.model_copy(deep=True)
        assert effective_spec.configuration.ssh_config is not None
        effective_spec.configuration.ssh_config.ssh_key = None
        current_spec = spec.model_copy(deep=True)
        # `hosts` can be updated in-place
        assert current_spec.configuration.ssh_config is not None
        current_spec.configuration.ssh_config.hosts = ["10.0.0.100", "10.0.0.101"]
        fleet = await create_fleet(session=session, project=project, spec=current_spec)

        response = await client.post(
            f"/api/project/{project.name}/fleets/get_plan",
            headers=get_auth_headers(user.token),
            json={"spec": spec.model_dump()},
        )

        assert response.status_code == 200
        assert response.json() == {
            "project_name": project.name,
            "user": user.name,
            "spec": spec.model_dump(),
            "effective_spec": effective_spec.model_dump(),
            "current_resource": _fleet_model_to_json_dict(fleet),
            "offers": [],
            "total_offers": 0,
            "max_offer_price": None,
            "action": "update",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_update_plan_for_existing_cloud_fleet_nodes_update(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        current_spec = get_fleet_spec(
            conf=get_fleet_configuration(nodes=FleetNodesSpec(min=0, target=0, max=1))
        )
        spec = current_spec.model_copy(deep=True)
        spec.configuration.nodes = FleetNodesSpec(min=1, target=1, max=1)
        fleet = await create_fleet(session=session, project=project, spec=current_spec)

        response = await client.post(
            f"/api/project/{project.name}/fleets/get_plan",
            headers=get_auth_headers(user.token),
            json={"spec": spec.model_dump()},
        )

        response_json = response.json()
        assert response.status_code == 200, response_json
        assert response_json["current_resource"]["id"] == str(fleet.id)
        assert response_json["action"] == "update"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_create_plan_for_existing_cloud_fleet_blocks_update(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        current_spec = get_fleet_spec(
            conf=get_fleet_configuration(nodes=FleetNodesSpec(min=0, target=0, max=1))
        )
        spec = current_spec.model_copy(deep=True)
        spec.configuration.blocks = 2
        fleet = await create_fleet(session=session, project=project, spec=current_spec)

        response = await client.post(
            f"/api/project/{project.name}/fleets/get_plan",
            headers=get_auth_headers(user.token),
            json={"spec": spec.model_dump()},
        )

        response_json = response.json()
        assert response.status_code == 200, response_json
        assert response_json["current_resource"]["id"] == str(fleet.id)
        assert response_json["action"] == "create"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_update_plan_for_existing_cloud_fleet_provisioning_fields_update(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        current_spec = get_fleet_spec(
            conf=get_fleet_configuration(nodes=FleetNodesSpec(min=0, target=0, max=1))
        )
        spec = current_spec.model_copy(deep=True)
        spec.configuration.backends = [BackendType.AWS]
        spec.configuration.regions = ["us-east-1"]
        fleet = await create_fleet(session=session, project=project, spec=current_spec)

        response = await client.post(
            f"/api/project/{project.name}/fleets/get_plan",
            headers=get_auth_headers(user.token),
            json={"spec": spec.model_dump()},
        )

        response_json = response.json()
        assert response.status_code == 200, response_json
        assert response_json["current_resource"]["id"] == str(fleet.id)
        assert response_json["action"] == "update"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_create_plan_for_existing_fleet(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        conf = get_ssh_fleet_configuration(placement=InstanceGroupPlacement.ANY)
        spec = get_fleet_spec(conf=conf)
        effective_spec = spec.model_copy(deep=True)
        assert effective_spec.configuration.ssh_config is not None
        effective_spec.configuration.ssh_config.ssh_key = None
        current_spec = spec.model_copy(deep=True)
        # `placement` cannot be updated in-place
        current_spec.configuration.placement = InstanceGroupPlacement.CLUSTER
        fleet = await create_fleet(session=session, project=project, spec=current_spec)

        response = await client.post(
            f"/api/project/{project.name}/fleets/get_plan",
            headers=get_auth_headers(user.token),
            json={"spec": spec.model_dump()},
        )

        assert response.status_code == 200
        assert response.json() == {
            "project_name": project.name,
            "user": user.name,
            "spec": spec.model_dump(),
            "effective_spec": effective_spec.model_dump(),
            "current_resource": _fleet_model_to_json_dict(fleet),
            "offers": [],
            "total_offers": 0,
            "max_offer_price": None,
            "action": "create",
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_importer_member_cannot_get_plan_for_imported_fleet(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        importer_user = await create_user(
            session, name="importer-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(session, name="exporter-project")
        importer_project = await create_project(
            session, name="importer-project", owner=importer_user
        )
        await add_project_member(
            session=session,
            project=importer_project,
            user=importer_user,
            project_role=ProjectRole.ADMIN,
        )
        spec = get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet"))
        fleet = await create_fleet(session=session, project=exporter_project, spec=spec)
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        response = await client.post(
            f"/api/project/{exporter_project.name}/fleets/get_plan",
            headers=get_auth_headers(importer_user.token),
            json={"spec": spec.model_dump()},
        )
        assert response.status_code == 403


def _fleet_model_to_json_dict(fleet: FleetModel) -> dict:
    return json.loads(fleet_model_to_fleet(fleet).model_dump_json())
