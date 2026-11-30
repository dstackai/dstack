import uuid
from datetime import datetime
from unittest.mock import patch

import pytest
import pytest_asyncio
import time_machine
from httpx2 import AsyncClient
from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.users import GlobalRole, ProjectRole
from dstack._internal.server.models import GatewayModel, InstanceModel, JobModel
from dstack._internal.server.services import events
from dstack._internal.server.services.projects import add_project_member
from dstack._internal.server.testing.common import (
    create_backend,
    create_export,
    create_fleet,
    create_gateway,
    create_gateway_replica,
    create_instance,
    create_job,
    create_project,
    create_repo,
    create_run,
    create_user,
    get_auth_headers,
    get_fleet_spec,
    get_ssh_fleet_configuration,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("test_db", "image_config_mock"),
    pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True),
]


class TestListEventsGeneral:
    async def test_response_format(self, session: AsyncSession, client: AsyncClient) -> None:
        user = await create_user(session=session, name="test_user")
        project = await create_project(session=session, owner=user, name="test_project")
        await add_project_member(
            session=session,
            project=project,
            user=user,
            project_role=ProjectRole.ADMIN,
        )
        event_ids = [uuid.uuid4() for _ in range(2)]
        with patch("uuid.uuid4", side_effect=event_ids):
            with time_machine.travel(datetime(2026, 1, 1, 12, 0, 0), tick=False):
                events.emit(
                    session,
                    "User added to project",
                    actor=events.UserActor.from_user(user),
                    targets=[events.Target.from_model(user), events.Target.from_model(project)],
                )
            with time_machine.travel(datetime(2026, 1, 1, 12, 0, 1), tick=False):
                events.emit(
                    session,
                    "Project updated",
                    actor=events.SystemActor(),
                    targets=[events.Target.from_model(project)],
                )
        await session.commit()

        resp = await client.post("/api/events/list", headers=get_auth_headers(user.token), json={})
        resp.raise_for_status()
        resp_data = resp.json()
        for event in resp_data:
            event["targets"].sort(key=lambda t: t["type"])  # for consistent comparison
        assert resp_data == [
            {
                "id": str(event_ids[1]),
                "message": "Project updated",
                "recorded_at": "2026-01-01T12:00:01Z",
                "actor_user_id": None,
                "actor_user": None,
                "is_actor_user_deleted": None,
                "targets": [
                    {
                        "type": "project",
                        "project_id": str(project.id),
                        "project_name": "test_project",
                        "is_project_deleted": False,
                        "id": str(project.id),
                        "name": "test_project",
                    },
                ],
            },
            {
                "id": str(event_ids[0]),
                "message": "User added to project",
                "recorded_at": "2026-01-01T12:00:00Z",
                "actor_user_id": str(user.id),
                "actor_user": "test_user",
                "is_actor_user_deleted": False,
                "targets": [
                    {
                        "type": "project",
                        "project_id": str(project.id),
                        "project_name": "test_project",
                        "is_project_deleted": False,
                        "id": str(project.id),
                        "name": "test_project",
                    },
                    {
                        "type": "user",
                        "project_id": None,
                        "project_name": None,
                        "is_project_deleted": None,
                        "id": str(user.id),
                        "name": "test_user",
                    },
                ],
            },
        ]

    async def test_deleted_actor_and_project(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session=session, name="test_user")
        project = await create_project(session=session, owner=user, name="test_project")
        events.emit(
            session,
            "Project deleted",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(project)],
        )
        user.original_name = user.name
        user.name = "_deleted_user_placeholder"
        user.deleted = True
        project.original_name = project.name
        project.name = "_deleted_project_placeholder"
        project.deleted = True
        await session.commit()
        other_user = await create_user(session=session, name="other_user")

        resp = await client.post(
            "/api/events/list", headers=get_auth_headers(other_user.token), json={}
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["actor_user_id"] == str(user.id)
        assert resp.json()[0]["actor_user"] == "test_user"
        assert resp.json()[0]["is_actor_user_deleted"] == True
        assert len(resp.json()[0]["targets"]) == 1
        assert resp.json()[0]["targets"][0]["project_id"] == str(project.id)
        assert resp.json()[0]["targets"][0]["project_name"] == "test_project"
        assert resp.json()[0]["targets"][0]["is_project_deleted"] == True

    async def test_empty_response_when_no_events(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session=session)
        resp = await client.post("/api/events/list", headers=get_auth_headers(user.token), json={})
        resp.raise_for_status()
        assert resp.json() == []


class TestListEventsAccessControl:
    async def test_user_sees_events_about_themselves(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        admin_user = await create_user(
            session=session,
            name="admin",
            global_role=GlobalRole.ADMIN,
        )
        regular_user = await create_user(
            session=session,
            name="regular",
            global_role=GlobalRole.USER,
        )
        events.emit(
            session,
            "User created",
            actor=events.UserActor.from_user(admin_user),
            targets=[events.Target.from_model(admin_user)],
        )
        events.emit(
            session,
            "User created",
            actor=events.UserActor.from_user(admin_user),
            targets=[events.Target.from_model(regular_user)],
        )
        await session.commit()

        # Regular user only sees the event about themselves
        resp = await client.post(
            "/api/events/list", headers=get_auth_headers(regular_user.token), json={}
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(regular_user.id)

        # Admin sees all events
        resp = await client.post(
            "/api/events/list", headers=get_auth_headers(admin_user.token), json={}
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

    async def test_user_sees_events_within_their_project(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        admin_user = await create_user(
            session=session,
            name="admin",
            global_role=GlobalRole.ADMIN,
        )
        regular_user = await create_user(
            session=session,
            name="regular",
            global_role=GlobalRole.USER,
        )
        admin_project = await create_project(
            session=session,
            name="admin",
            owner=admin_user,
        )
        regular_project = await create_project(
            session=session,
            name="regular",
            owner=regular_user,
        )
        await add_project_member(
            session=session,
            project=admin_project,
            user=admin_user,
            project_role=ProjectRole.ADMIN,
        )
        await add_project_member(
            session=session,
            project=regular_project,
            user=regular_user,
            project_role=ProjectRole.USER,
        )
        admin_fleet = await create_fleet(
            session=session,
            project=admin_project,
            name="admin",
        )
        regular_fleet = await create_fleet(
            session=session,
            project=regular_project,
            name="regular",
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(admin_user),
            targets=[events.Target.from_model(admin_project)],
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(admin_user),
            targets=[events.Target.from_model(regular_project)],
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(admin_user),
            targets=[events.Target.from_model(admin_fleet)],
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(admin_user),
            targets=[events.Target.from_model(regular_fleet)],
        )
        await session.commit()

        # Regular user only sees the events within their project
        resp = await client.post(
            "/api/events/list", headers=get_auth_headers(regular_user.token), json={}
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2
        assert {resp.json()[0]["targets"][0]["id"], resp.json()[1]["targets"][0]["id"]} == {
            str(regular_project.id),
            str(regular_fleet.id),
        }

        # Admin sees all events
        resp = await client.post(
            "/api/events/list", headers=get_auth_headers(admin_user.token), json={}
        )
        resp.raise_for_status()
        assert len(resp.json()) == 4

    async def test_filters_do_not_bypass_access_control(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        admin = await create_user(
            session=session,
            name="admin",
            global_role=GlobalRole.ADMIN,
        )
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session)
        fleet = await create_fleet(session=session, project=project)
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(admin),
            targets=[events.Target.from_model(project)],
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(admin),
            targets=[events.Target.from_model(fleet)],
        )
        await session.commit()

        # Regular user can't see events from a project they are not a member of
        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_projects": [str(project.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 0
        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_projects": [str(project.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 0
        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_fleets": [str(fleet.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 0

        # Admin can see the events
        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(admin.token),
            json={"within_projects": [str(project.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2
        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(admin.token),
            json={"target_projects": [str(project.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(admin.token),
            json={"target_fleets": [str(fleet.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1


class TestListEventsFilters:
    async def test_target_projects(self, session: AsyncSession, client: AsyncClient) -> None:
        user = await create_user(session=session)
        project_a = await create_project(session=session, name="project_a", owner=user)
        project_b = await create_project(session=session, name="project_b", owner=user)
        fleet_a = await create_fleet(session=session, project=project_a)
        events.emit(
            session,
            "User created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(user)],
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(project_a)],
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(project_b)],
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(fleet_a)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_projects": [str(project_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(project_a.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_projects": [str(project_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(project_b.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_projects": [str(project_a.id), str(project_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

    async def test_target_users(self, session: AsyncSession, client: AsyncClient) -> None:
        user_a = await create_user(session=session, name="user_a")
        user_b = await create_user(session=session, name="user_b")
        project_a = await create_project(session=session, name="project_a", owner=user_a)
        events.emit(
            session,
            "User created",
            actor=events.UserActor.from_user(user_a),
            targets=[events.Target.from_model(user_a)],
        )
        events.emit(
            session,
            "User created",
            actor=events.UserActor.from_user(user_b),
            targets=[events.Target.from_model(user_b)],
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user_a),
            targets=[events.Target.from_model(project_a)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user_a.token),
            json={"target_users": [str(user_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(user_a.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user_b.token),
            json={"target_users": [str(user_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(user_b.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user_a.token),
            json={"target_users": [str(user_a.id), str(user_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

    async def test_target_fleets(self, session: AsyncSession, client: AsyncClient) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        fleet_a = await create_fleet(
            session=session,
            project=project,
            name="fleet_a",
        )
        fleet_b = await create_fleet(
            session=session,
            project=project,
            name="fleet_b",
        )
        instance_a = await create_instance(
            session=session,
            project=project,
            fleet=fleet_a,
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(fleet_a)],
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(fleet_b)],
        )
        events.emit(
            session,
            "Instance created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(instance_a)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_fleets": [str(fleet_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(fleet_a.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_fleets": [str(fleet_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(fleet_b.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_fleets": [str(fleet_a.id), str(fleet_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

    async def test_target_instances(self, session: AsyncSession, client: AsyncClient) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        fleet = await create_fleet(session=session, project=project)
        instance_a = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
        )
        instance_b = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(fleet)],
        )
        events.emit(
            session,
            "Instance created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(instance_a)],
        )
        events.emit(
            session,
            "Instance created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(instance_b)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_instances": [str(instance_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(instance_a.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_instances": [str(instance_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(instance_b.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_instances": [str(instance_a.id), str(instance_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

    async def test_target_runs(self, session: AsyncSession, client: AsyncClient) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        run_a = await create_run(
            session=session,
            project=project,
            run_name="run_a",
            repo=repo,
            user=user,
        )
        run_b = await create_run(
            session=session,
            project=project,
            run_name="run_b",
            repo=repo,
            user=user,
        )
        job_a = await create_job(
            session=session,
            run=run_a,
        )
        events.emit(
            session,
            "Run created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(run_a)],
        )
        events.emit(
            session,
            "Run created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(run_b)],
        )
        events.emit(
            session,
            "Job created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(job_a)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_runs": [str(run_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(run_a.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_runs": [str(run_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(run_b.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_runs": [str(run_a.id), str(run_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

    async def test_target_jobs(self, session: AsyncSession, client: AsyncClient) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            run_name="run",
            repo=repo,
            user=user,
        )
        job_a = await create_job(
            session=session,
            run=run,
        )
        job_b = await create_job(
            session=session,
            run=run,
        )
        events.emit(
            session,
            "Run created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(run)],
        )
        events.emit(
            session,
            "Job created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(job_a)],
        )
        events.emit(
            session,
            "Job created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(job_b)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_jobs": [str(job_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(job_a.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_jobs": [str(job_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(job_b.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_jobs": [str(job_a.id), str(job_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

    async def test_target_gateway_replicas(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        backend = await create_backend(session=session, project_id=project.id)
        gateway = await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id
        )
        replica_a = await create_gateway_replica(
            session=session, backend=backend, gateway_id=gateway.id, replica_num=0
        )
        replica_b = await create_gateway_replica(
            session=session, backend=backend, gateway_id=gateway.id, replica_num=1
        )
        # Target.from_model requires the gateway relationship to be loaded.
        replica_a.gateway = gateway
        replica_b.gateway = gateway
        events.emit(
            session,
            "Gateway replica provisioned",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(replica_a)],
        )
        events.emit(
            session,
            "Gateway replica provisioned",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(replica_b)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_gateway_replicas": [str(replica_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(replica_a.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_gateway_replicas": [str(replica_a.id), str(replica_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

    async def test_within_projects(self, session: AsyncSession, client: AsyncClient) -> None:
        user = await create_user(session=session)
        project_a = await create_project(session=session, name="project_a", owner=user)
        project_b = await create_project(session=session, name="project_b", owner=user)
        fleet_a = await create_fleet(session=session, project=project_a)
        instance_a = await create_instance(
            session=session,
            project=project_a,
            fleet=fleet_a,
        )
        events.emit(
            session,
            "User created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(user)],
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(project_a)],
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(project_b)],
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(fleet_a)],
        )
        events.emit(
            session,
            "Instance created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(instance_a)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_projects": [str(project_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 3

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_projects": [str(project_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_projects": [str(project_a.id), str(project_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 4

    async def test_within_fleets(self, session: AsyncSession, client: AsyncClient) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        fleet_a = await create_fleet(
            session=session,
            project=project,
            name="fleet_a",
        )
        fleet_b = await create_fleet(
            session=session,
            project=project,
            name="fleet_b",
        )
        isinstance_a = await create_instance(
            session=session,
            project=project,
            fleet=fleet_a,
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(project)],
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(fleet_a)],
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(fleet_b)],
        )
        events.emit(
            session,
            "Instance created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(isinstance_a)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_fleets": [str(fleet_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_fleets": [str(fleet_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_fleets": [str(fleet_a.id), str(fleet_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 3

    async def test_within_fleets_finds_events_of_deleted_instances(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(session=session, project=project, fleet=fleet)
        events.emit(
            session,
            "Instance created for job",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(instance)],
        )
        await session.commit()
        # Placeholder instances that never provisioned are deleted on job termination
        await session.execute(delete(InstanceModel).where(InstanceModel.id == instance.id))
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_fleets": [str(fleet.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1

    async def test_within_runs(self, session: AsyncSession, client: AsyncClient) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        run_a = await create_run(
            session=session,
            project=project,
            run_name="run_a",
            repo=repo,
            user=user,
        )
        run_b = await create_run(
            session=session,
            project=project,
            run_name="run_b",
            repo=repo,
            user=user,
        )
        job_a = await create_job(
            session=session,
            run=run_a,
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(project)],
        )
        events.emit(
            session,
            "Run created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(run_a)],
        )
        events.emit(
            session,
            "Run created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(run_b)],
        )
        events.emit(
            session,
            "Job created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(job_a)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_runs": [str(run_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_runs": [str(run_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_runs": [str(run_a.id), str(run_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 3

    async def test_within_runs_finds_events_of_deleted_jobs(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        job = await create_job(session=session, run=run)
        events.emit(
            session,
            "Job created on new submission",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(job)],
        )
        await session.commit()
        # Superseded no-capacity submissions are deleted on resubmission
        await session.execute(delete(JobModel).where(JobModel.id == job.id))
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_runs": [str(run.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1

    async def test_within_gateways(self, session: AsyncSession, client: AsyncClient) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        backend = await create_backend(session=session, project_id=project.id)
        gateway_a = await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id, name="gateway_a"
        )
        gateway_b = await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id, name="gateway_b"
        )
        replica_a = await create_gateway_replica(
            session=session, backend=backend, gateway_id=gateway_a.id, replica_num=0
        )
        replica_a.gateway = gateway_a
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(project)],
        )
        events.emit(
            session,
            "Gateway created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(gateway_a)],
        )
        events.emit(
            session,
            "Gateway created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(gateway_b)],
        )
        events.emit(
            session,
            "Gateway replica provisioned",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(replica_a)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_gateways": [str(gateway_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_gateways": [str(gateway_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_gateways": [str(gateway_a.id), str(gateway_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 3

    async def test_within_gateways_finds_events_of_hard_deleted_gateway(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        backend = await create_backend(session=session, project_id=project.id)
        gateway = await create_gateway(
            session=session, project_id=project.id, backend_id=backend.id
        )
        replica = await create_gateway_replica(
            session=session, backend=backend, gateway_id=gateway.id
        )
        replica.gateway = gateway
        events.emit(
            session,
            "Gateway created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(gateway)],
        )
        events.emit(
            session,
            "Gateway replica provisioned",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(replica)],
        )
        await session.commit()
        gateway_id = gateway.id
        await session.execute(delete(GatewayModel).where(GatewayModel.id == gateway_id))
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"within_gateways": [str(gateway_id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2

    async def test_include_target_types(self, session: AsyncSession, client: AsyncClient) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(project)],
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(fleet)],
        )
        events.emit(
            session,
            "Instance created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(instance)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"include_target_types": ["fleet"]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["type"] == "fleet"

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"include_target_types": ["instance"]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["type"] == "instance"

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"include_target_types": ["project", "fleet"]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2
        assert {resp.json()[0]["targets"][0]["type"], resp.json()[1]["targets"][0]["type"]} == {
            "project",
            "fleet",
        }

    async def test_within_projects_and_include_target_types(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session=session)
        project_a = await create_project(session=session, name="project_a", owner=user)
        project_b = await create_project(session=session, name="project_b", owner=user)
        fleet_a = await create_fleet(session=session, project=project_a)
        instance_a = await create_instance(
            session=session,
            project=project_a,
            fleet=fleet_a,
        )
        fleet_b = await create_fleet(session=session, project=project_b)
        instance_b = await create_instance(
            session=session,
            project=project_b,
            fleet=fleet_b,
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(project_a)],
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(fleet_a)],
        )
        events.emit(
            session,
            "Instance created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(instance_a)],
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(project_b)],
        )
        events.emit(
            session,
            "Fleet created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(fleet_b)],
        )
        events.emit(
            session,
            "Instance created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(instance_b)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={
                "within_projects": [str(project_a.id)],
                "include_target_types": ["fleet"],
            },
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["type"] == "fleet"
        assert resp.json()[0]["targets"][0]["id"] == str(fleet_a.id)

    async def test_actors(self, session: AsyncSession, client: AsyncClient) -> None:
        user_a = await create_user(session=session, name="user_a")
        user_b = await create_user(session=session, name="user_b")
        project_a = await create_project(session=session, owner=user_a, name="project_a")
        project_b = await create_project(session=session, owner=user_b, name="project_b")
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user_a),
            targets=[events.Target.from_model(project_a)],
        )
        events.emit(
            session,
            "Project created",
            actor=events.UserActor.from_user(user_b),
            targets=[events.Target.from_model(project_b)],
        )
        events.emit(
            session,
            "Project updated",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(project_a)],
        )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user_a.token),
            json={"actors": [str(user_a.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["message"] == "Project created"
        assert resp.json()[0]["targets"][0]["id"] == str(project_a.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user_a.token),
            json={"actors": [str(user_b.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["message"] == "Project created"
        assert resp.json()[0]["targets"][0]["id"] == str(project_b.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user_a.token),
            json={"actors": [None]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["message"] == "Project updated"
        assert resp.json()[0]["targets"][0]["id"] == str(project_a.id)

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user_a.token),
            json={"actors": [str(user_a.id), None]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2
        assert {resp.json()[0]["targets"][0]["id"], resp.json()[1]["targets"][0]["id"]} == {
            str(project_a.id)
        }

    async def test_event_included_if_at_least_one_target_is_within_filters(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        fleet = await create_fleet(session=session, project=project)
        instance_a = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
        )
        instance_b = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
        )
        events.emit(
            session,
            "Fleet instances created",
            actor=events.UserActor.from_user(user),
            targets=[
                events.Target.from_model(instance_a),
                events.Target.from_model(instance_b),
            ],
        )
        instance_c = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
        )
        events.emit(
            session,
            "Instance created",
            actor=events.UserActor.from_user(user),
            targets=[events.Target.from_model(instance_c)],
        )
        await session.commit()

        for target_instances in [[instance_a.id], [instance_b.id], [instance_a.id, instance_b.id]]:
            resp = await client.post(
                "/api/events/list",
                headers=get_auth_headers(user.token),
                json={"target_instances": list(map(str, target_instances))},
            )
            resp.raise_for_status()
            assert len(resp.json()) == 1
            assert resp.json()[0]["message"] == "Fleet instances created"
            assert len(resp.json()[0]["targets"]) == 2

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_instances": [str(instance_c.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["message"] == "Instance created"
        assert len(resp.json()[0]["targets"]) == 1

        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(user.token),
            json={"target_instances": [str(instance_a.id), str(instance_c.id)]},
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2


class TestListEventsPagination:
    @pytest.mark.parametrize("ascending", [True, False])
    async def test_pagination(
        self, session: AsyncSession, client: AsyncClient, ascending: bool
    ) -> None:
        users = []
        for i in range(5):
            user = await create_user(session=session, name=f"user_{i}")
            users.append(user)
            with time_machine.travel(datetime(2026, 1, 1, 12, 0, 0, i), tick=False):
                events.emit(
                    session,
                    "User created",
                    actor=events.UserActor.from_user(user),
                    targets=[events.Target.from_model(user)],
                )
        await session.commit()

        if not ascending:
            users.reverse()

        resp = await client.post(
            "/api/events/list",
            json={
                "limit": 2,
                "ascending": ascending,
            },
            headers=get_auth_headers(users[0].token),
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2
        assert resp.json()[0]["targets"][0]["name"] == users[0].name
        assert resp.json()[1]["targets"][0]["name"] == users[1].name

        resp = await client.post(
            "/api/events/list",
            json={
                "limit": 2,
                "ascending": ascending,
                "prev_id": resp.json()[-1]["id"],
                "prev_recorded_at": resp.json()[-1]["recorded_at"],
            },
            headers=get_auth_headers(users[0].token),
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2
        assert resp.json()[0]["targets"][0]["name"] == users[2].name
        assert resp.json()[1]["targets"][0]["name"] == users[3].name

        resp = await client.post(
            "/api/events/list",
            json={
                "limit": 2,
                "ascending": ascending,
                "prev_id": resp.json()[-1]["id"],
                "prev_recorded_at": resp.json()[-1]["recorded_at"],
            },
            headers=get_auth_headers(users[0].token),
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["targets"][0]["name"] == users[4].name

        resp = await client.post(
            "/api/events/list",
            json={
                "limit": 2,
                "ascending": ascending,
                "prev_id": resp.json()[-1]["id"],
                "prev_recorded_at": resp.json()[-1]["recorded_at"],
            },
            headers=get_auth_headers(users[0].token),
        )
        resp.raise_for_status()
        assert len(resp.json()) == 0

    @pytest.mark.parametrize("ascending", [True, False])
    async def test_pagination_with_same_recorded_at(
        self, session: AsyncSession, client: AsyncClient, ascending: bool
    ) -> None:
        users = [await create_user(session=session, name=f"user_{i}") for i in range(3)]
        with time_machine.travel(datetime(2026, 1, 1, 12, 0, 0), tick=False):
            for user in users:
                events.emit(
                    session,
                    "User created",
                    actor=events.UserActor.from_user(user),
                    targets=[events.Target.from_model(user)],
                )
        await session.commit()

        listed = []
        pagination = {}
        for _ in range(len(users) + 1):
            resp = await client.post(
                "/api/events/list",
                json={"limit": 1, "ascending": ascending, **pagination},
                headers=get_auth_headers(users[0].token),
            )
            resp.raise_for_status()
            if not resp.json():
                break
            listed.extend(resp.json())
            pagination = {
                "prev_id": resp.json()[-1]["id"],
                "prev_recorded_at": resp.json()[-1]["recorded_at"],
            }
        ids = [event["id"] for event in listed]
        # Events with the same `recorded_at` are ordered by `id`, descending when ascending.
        assert ids == sorted(ids, reverse=ascending)
        assert len(set(ids)) == len(users)

    async def test_limits_events_regardless_number_of_targets(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        users = [await create_user(session=session, name=f"user_{i}") for i in range(3)]
        with time_machine.travel(datetime(2026, 1, 1, 12, 0, 0, 0), tick=False):
            events.emit(
                session,
                "Users batch created",
                actor=events.SystemActor(),
                targets=[events.Target.from_model(users[0]), events.Target.from_model(users[1])],
            )
        with time_machine.travel(datetime(2026, 1, 1, 12, 0, 0, 1), tick=False):
            events.emit(
                session,
                "User created",
                actor=events.SystemActor(),
                targets=[events.Target.from_model(users[2])],
            )
        await session.commit()

        resp = await client.post(
            "/api/events/list",
            json={
                "limit": 1,
                "ascending": True,
            },
            headers=get_auth_headers(users[0].token),
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["message"] == "Users batch created"
        assert len(resp.json()[0]["targets"]) == 2
        assert {resp.json()[0]["targets"][0]["id"], resp.json()[0]["targets"][1]["id"]} == {
            str(users[0].id),
            str(users[1].id),
        }

        resp = await client.post(
            "/api/events/list",
            json={
                "limit": 1,
                "ascending": True,
                "prev_id": resp.json()[-1]["id"],
                "prev_recorded_at": resp.json()[-1]["recorded_at"],
            },
            headers=get_auth_headers(users[0].token),
        )
        resp.raise_for_status()
        assert len(resp.json()) == 1
        assert resp.json()[0]["message"] == "User created"
        assert len(resp.json()[0]["targets"]) == 1
        assert resp.json()[0]["targets"][0]["id"] == str(users[2].id)

        resp = await client.post(
            "/api/events/list",
            json={
                "limit": 2,
                "ascending": True,
            },
            headers=get_auth_headers(users[0].token),
        )
        resp.raise_for_status()
        assert len(resp.json()) == 2


class TestListEventsWithExportedFleet:
    @pytest_asyncio.fixture
    async def exported_fleet_setup(self, session: AsyncSession):
        # Create exporter user and project
        exporter_user = await create_user(
            session, name="exporter-user", global_role=GlobalRole.USER
        )
        exporter_project = await create_project(
            session, name="exporter-project", owner=exporter_user
        )
        await add_project_member(
            session=session,
            project=exporter_project,
            user=exporter_user,
            project_role=ProjectRole.USER,
        )

        # Create first importer user and project
        importer_user_1 = await create_user(
            session, name="importer-user-1", global_role=GlobalRole.USER
        )
        importer_project_1 = await create_project(
            session, name="importer-project-1", owner=importer_user_1
        )
        await add_project_member(
            session=session,
            project=importer_project_1,
            user=importer_user_1,
            project_role=ProjectRole.USER,
        )

        # Create second importer user and project
        importer_user_2 = await create_user(
            session, name="importer-user-2", global_role=GlobalRole.USER
        )
        importer_project_2 = await create_project(
            session, name="importer-project-2", owner=importer_user_2
        )
        await add_project_member(
            session=session,
            project=importer_project_2,
            user=importer_user_2,
            project_role=ProjectRole.USER,
        )

        # Create fleet and instance
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="exported-fleet")),
        )
        events.emit(
            session=session,
            message="Fleet created",
            actor=events.UserActor.from_user(exporter_user),
            targets=[events.Target.from_model(fleet)],
        )
        instance = await create_instance(
            session=session, project=exporter_project, fleet=fleet, name="exported-fleet-0"
        )
        events.emit(
            session=session,
            message="Instance created",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(instance)],
        )

        # Create export
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project_1, importer_project_2],
            exported_fleets=[fleet],
        )

        # Create first importer run and job
        importer_run_1 = await create_run(
            session=session,
            project=importer_project_1,
            user=importer_user_1,
            repo=await create_repo(session=session, project_id=importer_project_1.id),
            run_name="importer-run-1",
        )
        events.emit(
            session=session,
            message="Run created",
            actor=events.UserActor.from_user(importer_user_1),
            targets=[events.Target.from_model(importer_run_1)],
        )
        importer_job_1 = await create_job(
            session=session,
            run=importer_run_1,
            fleet=fleet,
            instance=instance,
        )
        events.emit(
            session=session,
            message="Job assigned to instance",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(importer_job_1), events.Target.from_model(instance)],
        )

        # Create second importer run and job
        importer_run_2 = await create_run(
            session=session,
            project=importer_project_2,
            user=importer_user_2,
            repo=await create_repo(session=session, project_id=importer_project_2.id),
            run_name="importer-run-2",
        )
        events.emit(
            session=session,
            message="Run created",
            actor=events.UserActor.from_user(importer_user_2),
            targets=[events.Target.from_model(importer_run_2)],
        )
        importer_job_2 = await create_job(
            session=session,
            run=importer_run_2,
            fleet=fleet,
            instance=instance,
        )
        events.emit(
            session=session,
            message="Job assigned to instance",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(importer_job_2), events.Target.from_model(instance)],
        )

        await session.commit()

        return {
            "exporter_user": exporter_user,
            "importer_user_1": importer_user_1,
            "importer_user_2": importer_user_2,
            "exported_fleet": fleet,
        }

    @pytest.mark.parametrize("with_filter", [True, False])
    async def test_exporter_user_sees_all_events_targeting_exported_fleet(
        self,
        session: AsyncSession,
        client: AsyncClient,
        exported_fleet_setup: dict,
        with_filter: bool,
    ) -> None:
        filters = {}
        if with_filter:
            filters = {"within_fleets": [str(exported_fleet_setup["exported_fleet"].id)]}
        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(exported_fleet_setup["exporter_user"].token),
            json={"ascending": True, **filters},
        )
        resp.raise_for_status()
        assert resp.json()[0]["message"] == "Fleet created"
        assert resp.json()[1]["message"] == "Instance created"
        assert resp.json()[2]["message"] == "Job assigned to instance"
        assert {t["name"] for t in resp.json()[2]["targets"]} == {
            "exported-fleet-0",
            "importer-run-1-0-0",
        }
        assert resp.json()[3]["message"] == "Job assigned to instance"
        assert {t["name"] for t in resp.json()[3]["targets"]} == {
            "exported-fleet-0",
            "importer-run-2-0-0",
        }
        assert len(resp.json()) == 4

    @pytest.mark.parametrize(
        ("user_key", "job_name"),
        [
            ("importer_user_1", "importer-run-1-0-0"),
            ("importer_user_2", "importer-run-2-0-0"),
        ],
    )
    async def test_importer_user_sees_only_events_about_their_own_run(
        self,
        session: AsyncSession,
        client: AsyncClient,
        exported_fleet_setup: dict,
        user_key: str,
        job_name: str,
    ) -> None:
        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(exported_fleet_setup[user_key].token),
            json={"ascending": True},
        )
        resp.raise_for_status()
        assert resp.json()[0]["message"] == "Run created"
        assert resp.json()[1]["message"] == "Job assigned to instance"
        assert {t["name"] for t in resp.json()[1]["targets"]} == {"exported-fleet-0", job_name}
        assert len(resp.json()) == 2

    @pytest.mark.parametrize(
        ("user_key", "job_name"),
        [
            ("importer_user_1", "importer-run-1-0-0"),
            ("importer_user_2", "importer-run-2-0-0"),
        ],
    )
    async def test_importer_user_can_filter_by_imported_fleet(
        self,
        session: AsyncSession,
        client: AsyncClient,
        exported_fleet_setup: dict,
        user_key: str,
        job_name: str,
    ) -> None:
        resp = await client.post(
            "/api/events/list",
            headers=get_auth_headers(exported_fleet_setup[user_key].token),
            json={
                "ascending": True,
                "within_fleets": [str(exported_fleet_setup["exported_fleet"].id)],
            },
        )
        resp.raise_for_status()
        assert resp.json()[0]["message"] == "Job assigned to instance"
        assert {t["name"] for t in resp.json()[0]["targets"]} == {"exported-fleet-0", job_name}
        assert len(resp.json()) == 1
