import datetime as dt
import uuid
from dataclasses import dataclass
from itertools import count

import pytest
import pytest_asyncio
from httpx2 import AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.instances import InstanceStatus
from dstack._internal.core.models.users import GlobalRole, ProjectRole
from dstack._internal.server.models import UserModel
from dstack._internal.server.services.projects import add_project_member
from dstack._internal.server.testing.common import (
    create_export,
    create_fleet,
    create_instance,
    create_instance_health_check,
    create_job,
    create_project,
    create_repo,
    create_run,
    create_user,
    get_auth_headers,
    get_fleet_configuration,
    get_fleet_spec,
    get_ssh_fleet_configuration,
)


@dataclass
class PreparedData:
    users: list[UserModel]


SAMPLE_FLEET_IDS = [uuid.uuid4() for _ in range(3)]


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestListInstances:
    @pytest_asyncio.fixture
    async def data(self, session: AsyncSession) -> PreparedData:
        users = [
            await create_user(session, name="user0", global_role=GlobalRole.ADMIN),
            await create_user(session, name="user1", global_role=GlobalRole.USER),
            await create_user(session, name="user2", global_role=GlobalRole.USER),
        ]
        projects = [
            await create_project(session, owner=users[0], name="project0"),
            await create_project(session, owner=users[1], name="project1"),
            await create_project(session, owner=users[2], name="project2"),
        ]
        await add_project_member(
            session, project=projects[0], user=users[0], project_role=ProjectRole.ADMIN
        )
        await add_project_member(
            session, project=projects[1], user=users[1], project_role=ProjectRole.ADMIN
        )
        await add_project_member(
            session, project=projects[2], user=users[2], project_role=ProjectRole.ADMIN
        )
        await add_project_member(
            session, project=projects[2], user=users[1], project_role=ProjectRole.USER
        )
        fleets = [
            await create_fleet(
                session,
                projects[0],
                spec=get_fleet_spec(conf=get_fleet_configuration("fleet0")),
                fleet_id=SAMPLE_FLEET_IDS[0],
            ),
            await create_fleet(
                session,
                projects[1],
                spec=get_fleet_spec(conf=get_fleet_configuration("fleet1")),
                fleet_id=SAMPLE_FLEET_IDS[1],
            ),
            await create_fleet(
                session,
                projects[2],
                spec=get_fleet_spec(conf=get_fleet_configuration("fleet2")),
                fleet_id=SAMPLE_FLEET_IDS[2],
            ),
        ]
        _ = [
            await create_instance(
                session=session,
                project=projects[0],
                fleet=fleets[0],
                created_at=dt.datetime(2024, 1, 1, tzinfo=dt.timezone.utc),
                name="fleet0-0",
            ),
            await create_instance(
                session=session,
                project=projects[1],
                fleet=fleets[1],
                created_at=dt.datetime(2024, 1, 2, tzinfo=dt.timezone.utc),
                name="fleet1-0",
            ),
            await create_instance(
                session=session,
                project=projects[2],
                fleet=fleets[2],
                created_at=dt.datetime(2024, 1, 3, tzinfo=dt.timezone.utc),
                name="fleet2-0",
            ),
            await create_instance(
                session=session,
                project=projects[2],
                fleet=fleets[2],
                created_at=dt.datetime(2024, 1, 4, tzinfo=dt.timezone.utc),
                instance_num=1,
                name="fleet2-1",
                status=InstanceStatus.TERMINATED,
            ),
        ]
        return PreparedData(users=users)

    @pytest.mark.parametrize(
        ("user", "expected_instances"),
        [
            pytest.param(
                0,
                ["fleet0-0", "fleet1-0", "fleet2-0", "fleet2-1"],
                id="global-admin",
            ),
            pytest.param(
                1,
                ["fleet1-0", "fleet2-0", "fleet2-1"],
                id="admin-in-one-project-user-in-other",
            ),
            pytest.param(
                2,
                ["fleet2-0", "fleet2-1"],
                id="project-admin",
            ),
        ],
    )
    async def test_project_access(
        self, user: int, expected_instances: list[str], data: PreparedData, client: AsyncClient
    ) -> None:
        resp = await client.post(
            "/api/instances/list",
            headers=get_auth_headers(data.users[user].token),
            json={"ascending": True},
        )
        assert resp.status_code == 200
        instances = [instance["name"] for instance in resp.json()]
        assert instances == expected_instances

    @pytest.mark.parametrize(
        ("filters", "expected_instances"),
        [
            pytest.param(
                {"project_names": ["project1", "project2"]},
                ["fleet1-0", "fleet2-0", "fleet2-1"],
                id="two-projects",
            ),
            pytest.param(
                {"project_names": ["project1"]},
                ["fleet1-0"],
                id="one-project",
            ),
            pytest.param(
                {"project_names": ["project0"]},
                [],
                id="forbidden-project",
            ),
            pytest.param(
                {"project_names": ["nonexistent"]},
                [],
                id="nonexistent-project",
            ),
            pytest.param(
                {"fleet_ids": [str(SAMPLE_FLEET_IDS[1]), str(SAMPLE_FLEET_IDS[2])]},
                ["fleet1-0", "fleet2-0", "fleet2-1"],
                id="two-fleets",
            ),
            pytest.param(
                {"fleet_ids": [str(SAMPLE_FLEET_IDS[1])]},
                ["fleet1-0"],
                id="one-fleet",
            ),
            pytest.param(
                {"fleet_ids": [str(SAMPLE_FLEET_IDS[0])]},
                [],
                id="forbidden-fleet",
            ),
            pytest.param(
                {"fleet_ids": [str(uuid.uuid4())]},
                [],
                id="nonexistent-fleet",
            ),
            pytest.param(
                {"project_names": ["project1"], "fleet_ids": [str(SAMPLE_FLEET_IDS[1])]},
                ["fleet1-0"],
                id="project-and-fleet-match",
            ),
            pytest.param(
                {"project_names": ["project2"], "fleet_ids": [str(SAMPLE_FLEET_IDS[1])]},
                [],
                id="project-and-fleet-no-match",
            ),
            pytest.param(
                {"only_active": True, "project_names": ["project2"]},
                ["fleet2-0"],
                id="only-active",
            ),
        ],
    )
    async def test_filters(
        self,
        filters: dict,
        expected_instances: list[str],
        data: PreparedData,
        client: AsyncClient,
    ) -> None:
        resp = await client.post(
            "/api/instances/list",
            headers=get_auth_headers(data.users[1].token),
            json={"ascending": True, **filters},
        )
        assert resp.status_code == 200
        instances = [instance["name"] for instance in resp.json()]
        assert instances == expected_instances

    @pytest.mark.parametrize(
        ("is_ascending", "expected_pages"),
        [
            pytest.param(True, [["fleet1-0", "fleet2-0"], ["fleet2-1"]], id="ascending"),
            pytest.param(False, [["fleet2-1", "fleet2-0"], ["fleet1-0"]], id="descending"),
        ],
    )
    async def test_pagination(
        self,
        is_ascending: bool,
        expected_pages: list[list[str]],
        data: PreparedData,
        client: AsyncClient,
    ) -> None:
        pages = []
        prev_id = None
        prev_created_at = None
        for page_no in count():
            if page_no == 10:
                raise RuntimeError("Too many pages")
            resp = await client.post(
                "/api/instances/list",
                headers=get_auth_headers(data.users[1].token),
                json={
                    "ascending": is_ascending,
                    "limit": 2,
                    "project_names": ["project1", "project2"],
                    "prev_id": prev_id,
                    "prev_created_at": prev_created_at,
                },
            )
            assert resp.status_code == 200
            page = []
            for instance in resp.json():
                page.append(instance["name"])
                prev_id = instance["id"]
                prev_created_at = instance["created"]
            if not page:
                break
            pages.append(page)
        assert pages == expected_pages

    async def test_not_authenticated(self, client: AsyncClient, data) -> None:
        resp = await client.post("/api/instances/list", json={})
        assert resp.status_code in [401, 403]

    @pytest.mark.parametrize("with_project_name_filter", [True, False])
    async def test_returns_imported_instances_with_include_imported(
        self, session: AsyncSession, client: AsyncClient, with_project_name_filter: bool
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
        await create_instance(
            session=session, project=exporter_project, fleet=fleet, name="exported-fleet-0"
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        local_fleet = await create_fleet(
            session=session,
            project=importer_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="local-fleet")),
        )
        await create_instance(
            session=session, project=importer_project, fleet=local_fleet, name="local-fleet-0"
        )
        response = await client.post(
            "/api/instances/list",
            headers=get_auth_headers(importer_user.token),
            json={
                "include_imported": True,
                "project_names": ["importer-project"] if with_project_name_filter else None,
            },
        )
        assert response.status_code == 200
        response_json = response.json()
        response_json.sort(key=lambda i: i["name"])
        assert len(response_json) == 2
        assert response_json[0]["name"] == "exported-fleet-0"
        assert response_json[0]["project_name"] == "exporter-project"
        assert response_json[0]["fleet_name"] == "exported-fleet"
        assert response_json[1]["name"] == "local-fleet-0"
        assert response_json[1]["project_name"] == "importer-project"
        assert response_json[1]["fleet_name"] == "local-fleet"

    async def test_not_returns_imported_instances_without_include_imported(
        self, session: AsyncSession, client: AsyncClient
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
        await create_instance(
            session=session,
            project=exporter_project,
            fleet=fleet,
            name="exported-fleet-0",
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        local_fleet = await create_fleet(
            session=session,
            project=importer_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="local-fleet")),
        )
        await create_instance(
            session=session, project=importer_project, fleet=local_fleet, name="local-fleet-0"
        )
        response = await client.post(
            "/api/instances/list",
            headers=get_auth_headers(importer_user.token),
            json={},  # No include_imported
        )
        assert response.status_code == 200
        response_json = response.json()
        assert len(response_json) == 1
        assert response_json[0]["name"] == "local-fleet-0"
        assert response_json[0]["project_name"] == "importer-project"
        assert response_json[0]["fleet_name"] == "local-fleet"

    async def test_returns_imported_instances_once_when_user_member_of_both_projects(
        self, session: AsyncSession, client: AsyncClient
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
        await create_instance(
            session=session,
            project=exporter_project,
            fleet=fleet,
            name="shared-fleet-0",
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        local_exporter_fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="local-exporter-fleet")),
        )
        await create_instance(
            session=session,
            project=exporter_project,
            fleet=local_exporter_fleet,
            name="local-exported-fleet-0",
        )
        local_importer_fleet = await create_fleet(
            session=session,
            project=importer_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration(name="local-importer-fleet")),
        )
        await create_instance(
            session=session,
            project=importer_project,
            fleet=local_importer_fleet,
            name="local-importer-fleet-0",
        )
        response = await client.post(
            "/api/instances/list",
            headers=get_auth_headers(user.token),
            json={"include_imported": True},
        )
        assert response.status_code == 200
        response_json = response.json()
        response_json.sort(key=lambda i: i["name"])
        assert len(response_json) == 3
        assert response_json[0]["name"] == "local-exported-fleet-0"
        assert response_json[0]["project_name"] == "exporter-project"
        assert response_json[0]["fleet_name"] == "local-exporter-fleet"
        assert response_json[1]["name"] == "local-importer-fleet-0"
        assert response_json[1]["project_name"] == "importer-project"
        assert response_json[1]["fleet_name"] == "local-importer-fleet"
        assert response_json[2]["name"] == "shared-fleet-0"
        assert response_json[2]["project_name"] == "exporter-project"
        assert response_json[2]["fleet_name"] == "shared-fleet"

    async def test_returns_users_of_instances(self, session: AsyncSession, client: AsyncClient):
        alice = await create_user(session, name="alice", global_role=GlobalRole.USER)
        bob = await create_user(session, name="bob", global_role=GlobalRole.USER)
        carol = await create_user(session, name="carol", global_role=GlobalRole.USER)
        exporter_project = await create_project(session, name="exporter-project", owner=alice)
        bob_project = await create_project(session, name="bob-project", owner=bob)
        carol_project = await create_project(session, name="carol-project", owner=carol)
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        shared = await create_instance(
            session=session, project=exporter_project, fleet=fleet, instance_num=0
        )
        await create_instance(
            session=session, project=exporter_project, fleet=fleet, instance_num=1
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[bob_project, carol_project],
            exported_fleets=[fleet],
        )
        repo = await create_repo(session=session, project_id=exporter_project.id)
        for user, project, jobs in [
            (alice, exporter_project, 1),
            (bob, bob_project, 2),
            (carol, carol_project, 1),
        ]:
            await add_project_member(
                session=session, project=project, user=user, project_role=ProjectRole.USER
            )
            run = await create_run(
                session=session, project=project, repo=repo, user=user, run_name=f"{user.name}-run"
            )
            for job_num in range(jobs):
                await create_job(session=session, run=run, job_num=job_num, instance=shared)

        async def get_users(user: UserModel) -> dict[int, list]:
            response = await client.post(
                "/api/instances/list",
                headers=get_auth_headers(user.token),
                json={"include_imported": True},
            )
            assert response.status_code == 200
            return {i["instance_num"]: i["users"] for i in response.json()}

        bob_user = {"project_name": "bob-project", "user": "bob"}
        carol_user = {"project_name": "carol-project", "user": "carol"}
        alice_user = {"project_name": "exporter-project", "user": "alice"}
        assert await get_users(alice) == {0: [bob_user, carol_user, alice_user], 1: []}
        assert await get_users(bob) == {0: [bob_user], 1: []}

        for project_name, user, users in [
            ("exporter-project", alice, [bob_user, carol_user, alice_user]),
            ("bob-project", bob, [bob_user]),
        ]:
            response = await client.post(
                f"/api/project/{project_name}/fleets/list",
                headers=get_auth_headers(user.token),
                json={"include_imported": True},
            )
            assert response.status_code == 200
            assert [i["users"] for i in response.json()[0]["instances"]] == [users, []]

    async def test_instances_are_spot_only_for_importer_if_exported_as_spot(
        self, session: AsyncSession, client: AsyncClient
    ):
        alice = await create_user(session, name="alice", global_role=GlobalRole.USER)
        bob = await create_user(session, name="bob", global_role=GlobalRole.USER)
        exporter_project = await create_project(session, name="exporter-project", owner=alice)
        importer_project = await create_project(session, name="importer-project", owner=bob)
        # Alice is a member of both projects.
        for project, user in [
            (exporter_project, alice),
            (importer_project, alice),
            (importer_project, bob),
        ]:
            await add_project_member(
                session=session, project=project, user=user, project_role=ProjectRole.USER
            )
        fleet = await create_fleet(
            session=session,
            project=exporter_project,
            spec=get_fleet_spec(get_ssh_fleet_configuration()),
        )
        instance = await create_instance(session=session, project=exporter_project, fleet=fleet)
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
            marketplace=True,
            spot=True,
        )

        async def get_spot(user: UserModel, path: str, body: dict) -> bool:
            response = await client.post(
                f"/api/{path}", headers=get_auth_headers(user.token), json=body
            )
            assert response.status_code == 200, response.json()
            [res] = response.json() if isinstance(response.json(), list) else [response.json()]
            [res] = res.get("instances", [res])
            return res["instance_type"]["resources"]["spot"]

        imported = {"include_imported": True}
        exporter_url, importer_url = "project/exporter-project", "project/importer-project"
        for user, is_spot in [(alice, False), (bob, True)]:
            assert await get_spot(user, "instances/list", imported) == is_spot
            assert await get_spot(user, "fleets/list", imported) == is_spot
            body = {"id": str(instance.id)}
            assert await get_spot(user, f"{exporter_url}/instances/get", body) == is_spot
            body = {"id": str(fleet.id)}
            assert await get_spot(user, f"{exporter_url}/fleets/get", body) == is_spot
        # What a project's list shows depends on the project.
        assert await get_spot(alice, f"{importer_url}/fleets/list", imported)
        assert not await get_spot(alice, f"{exporter_url}/fleets/list", imported)

    async def test_returns_instance_once_if_imported_twice(
        self, session: AsyncSession, client: AsyncClient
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
        await create_instance(
            session=session,
            project=exporter_project,
            fleet=fleet,
            name="exported-fleet-0",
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
            "/api/instances/list",
            headers=get_auth_headers(importer_user.token),
            json={"include_imported": True},
        )
        assert response.status_code == 200
        response_json = response.json()
        assert len(response_json) == 1
        assert response_json[0]["name"] == "exported-fleet-0"
        assert response_json[0]["project_name"] == "exporter-project"
        assert response_json[0]["fleet_name"] == "exported-fleet"


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
@pytest.mark.usefixtures("test_db")
class TestGetInstanceHealthChecks:
    async def test_returns_403_if_not_project_member(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        response = await client.post(
            f"/api/project/{project.name}/instances/get_instance_health_checks",
            headers=get_auth_headers(user.token),
            json={
                "fleet_name": "test",
                "instance_num": 0,
            },
        )
        assert response.status_code == 403

    async def test_returns_400_if_instance_not_found(
        self, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session, project=project, user=user, project_role=ProjectRole.USER
        )

        response = await client.post(
            f"/api/project/{project.name}/instances/get_instance_health_checks",
            headers=get_auth_headers(user.token),
            json={
                "fleet_name": "test",
                "instance_num": 0,
            },
        )
        assert response.status_code == 400

    async def test_returns_health_checks(self, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session, project=project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=project)
        instance = await create_instance(
            session=session,
            project=project,
            fleet=fleet,
        )
        await create_instance_health_check(
            session=session,
            instance=instance,
            collected_at=dt.datetime(2025, 1, 1, 12, 0, tzinfo=dt.timezone.utc),
            response="{}",
        )
        health_response_with_dcgm = """
            {
                "dcgm": {
                    "overall_health": 20,
                    "incidents": [{
                        "system": 16,
                        "health": 20,
                        "error_message": "Detected 333 volatile double-bit ECC error(s) in GPU 0.",
                        "error_code": 4,
                        "entity_group_id": 1,
                        "entity_id": 0
                    }]
                }
            }
        """
        await create_instance_health_check(
            session=session,
            instance=instance,
            collected_at=dt.datetime(2025, 1, 1, 12, 1, tzinfo=dt.timezone.utc),
            response=health_response_with_dcgm,
        )

        response = await client.post(
            f"/api/project/{project.name}/instances/get_instance_health_checks",
            headers=get_auth_headers(user.token),
            json={
                "fleet_name": fleet.name,
                "instance_num": instance.instance_num,
            },
        )

        assert response.status_code == 200
        assert response.json() == {
            "health_checks": [
                {
                    "collected_at": "2025-01-01T12:01:00Z",
                    "status": "failure",
                    "events": [
                        {
                            "timestamp": "2025-01-01T12:01:00Z",
                            "status": "failure",
                            "message": "Detected 333 volatile double-bit ECC error(s) in GPU 0.",
                        }
                    ],
                },
                {"collected_at": "2025-01-01T12:00:00Z", "status": "healthy", "events": []},
            ]
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
@pytest.mark.usefixtures("test_db")
class TestCompatibility:
    async def test_converts_legacy_termination_reason_string(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session)
        project = await create_project(session, owner=user)
        fleet = await create_fleet(session, project)
        await create_instance(session=session, project=project, fleet=fleet)
        await session.execute(
            text("UPDATE instances SET termination_reason = 'Fleet has too many instances'")
        )
        await session.commit()
        resp = await client.post(
            "/api/instances/list", headers=get_auth_headers(user.token), json={}
        )
        # Must convert legacy "Fleet has too many instances" to "max_instances_limit"
        assert resp.json()[0]["termination_reason"] == "max_instances_limit"


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestGetInstance:
    async def test_returns_instance_by_id(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session, owner=user)
        await add_project_member(
            session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        fleet = await create_fleet(session, project)
        instance = await create_instance(session=session, project=project, fleet=fleet)

        resp = await client.post(
            f"/api/project/{project.name}/instances/get",
            headers=get_auth_headers(user.token),
            json={"id": str(instance.id)},
        )
        assert resp.status_code == 200
        resp_data = resp.json()
        assert resp_data["id"] == str(instance.id)
        assert resp_data["project_name"] == project.name
        assert resp_data["fleet_name"] == fleet.name

    async def test_returns_instance_to_global_admin(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        admin = await create_user(session, global_role=GlobalRole.ADMIN, name="global-admin")
        project = await create_project(session)
        fleet = await create_fleet(session, project)
        instance = await create_instance(session=session, project=project, fleet=fleet)

        resp = await client.post(
            f"/api/project/{project.name}/instances/get",
            headers=get_auth_headers(admin.token),
            json={"id": str(instance.id)},
        )
        assert resp.status_code == 200
        resp_data = resp.json()
        assert resp_data["id"] == str(instance.id)

    async def test_returns_400_if_instance_not_found(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session, global_role=GlobalRole.USER)
        project = await create_project(session, owner=user)
        await add_project_member(
            session, project=project, user=user, project_role=ProjectRole.ADMIN
        )

        resp = await client.post(
            f"/api/project/{project.name}/instances/get",
            headers=get_auth_headers(user.token),
            json={"id": str(uuid.uuid4())},
        )
        assert resp.status_code == 400
        assert resp.json()["detail"][0]["code"] == "resource_not_exists"

    async def test_returns_400_if_instance_exists_in_different_project(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session, global_role=GlobalRole.USER)

        project1 = await create_project(session, owner=user, name="p1")
        project2 = await create_project(session, owner=user, name="p2")

        await add_project_member(
            session, project=project1, user=user, project_role=ProjectRole.ADMIN
        )
        await add_project_member(
            session, project=project2, user=user, project_role=ProjectRole.ADMIN
        )

        fleet = await create_fleet(session, project2)
        instance = await create_instance(session=session, project=project2, fleet=fleet)

        resp = await client.post(
            f"/api/project/{project1.name}/instances/get",
            headers=get_auth_headers(user.token),
            json={"id": str(instance.id)},
        )
        assert resp.status_code == 400
        assert resp.json()["detail"][0]["code"] == "resource_not_exists"

    async def test_returns_403_if_not_project_member(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session, name="non_member", global_role=GlobalRole.USER)
        project = await create_project(session)
        fleet = await create_fleet(session, project)
        instance = await create_instance(session=session, project=project, fleet=fleet)

        resp = await client.post(
            f"/api/project/{project.name}/instances/get",
            headers=get_auth_headers(user.token),
            json={"id": str(instance.id)},
        )
        assert resp.status_code == 403

    async def test_returns_403_if_not_project_member_and_instance_not_exists(
        self, session: AsyncSession, client: AsyncClient
    ) -> None:
        user = await create_user(session, name="non_member", global_role=GlobalRole.USER)
        project = await create_project(session)

        resp = await client.post(
            f"/api/project/{project.name}/instances/get",
            headers=get_auth_headers(user.token),
            json={"id": str(uuid.uuid4())},
        )
        assert resp.status_code == 403

    async def test_returns_imported_instance(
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
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        response = await client.post(
            "/api/project/exporter-project/instances/get",
            headers=get_auth_headers(importer_user.token),
            json={"id": str(instance.id)},
        )
        assert response.status_code == 200
        response_json = response.json()
        assert response_json["id"] == str(instance.id)
        assert response_json["project_name"] == "exporter-project"
        assert response_json["fleet_name"] == "exported-fleet"

    async def test_returns_403_on_foreign_instance_if_not_imported(
        self, test_db, session: AsyncSession, client: AsyncClient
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
        response = await client.post(
            "/api/project/exporter-project/instances/get",
            headers=get_auth_headers(not_importer_user.token),
            json={"id": str(instance.id)},
        )
        assert response.status_code == 403
