from datetime import datetime, timezone
from unittest.mock import patch
from uuid import UUID

import pytest
import time_machine
from httpx2 import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.fleets import FleetStatus
from dstack._internal.core.models.runs import RunStatus
from dstack._internal.core.models.users import GlobalRole, ProjectRole
from dstack._internal.server.models import ExportModel, ImportModel, MemberModel, ProjectModel
from dstack._internal.server.services.permissions import DefaultPermissions
from dstack._internal.server.services.projects import add_project_member
from dstack._internal.server.testing.common import (
    create_backend,
    create_export,
    create_fleet,
    create_project,
    create_repo,
    create_run,
    create_user,
    create_volume,
    default_permissions_context,
    get_auth_headers,
)


class TestListProjects:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/projects/list")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_projects(self, test_db, session: AsyncSession, client: AsyncClient):
        user = await create_user(
            session=session,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        project = await create_project(
            session=session,
            owner=user,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        response = await client.post("/api/projects/list", headers=get_auth_headers(user.token))
        assert response.status_code in [200]
        assert response.json() == [
            {
                "project_id": str(project.id),
                "project_name": project.name,
                "owner": {
                    "id": str(user.id),
                    "username": user.name,
                    "created_at": "2023-01-02T03:04:00Z",
                    "global_role": user.global_role,
                    "email": None,
                    "active": True,
                    "permissions": {
                        "can_create_projects": True,
                    },
                    "ssh_public_key": None,
                },
                "created_at": "2023-01-02T03:04:00Z",
                "backends": [],
                "members": [],
                "is_public": False,
                "templates_repo": None,
                "allow_marketplace_fleet_imports": False,
            }
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_public_projects_to_non_members(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Create project owner
        owner = await create_user(
            session=session,
            name="owner",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            global_role=GlobalRole.USER,
        )

        # Create a different user who is not a member
        non_member = await create_user(
            session=session,
            name="non_member",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            global_role=GlobalRole.USER,
        )

        # Create a public project
        public_project = await create_project(
            session=session,
            owner=owner,
            name="public_project",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            is_public=True,
        )

        # Create a private project
        private_project = await create_project(
            session=session,
            owner=owner,
            name="private_project",
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
            is_public=False,
        )

        # Add owner as admin to both projects
        await add_project_member(
            session=session, project=public_project, user=owner, project_role=ProjectRole.ADMIN
        )
        await add_project_member(
            session=session, project=private_project, user=owner, project_role=ProjectRole.ADMIN
        )

        # List projects as non-member - should only see public project
        response = await client.post(
            "/api/projects/list", headers=get_auth_headers(non_member.token)
        )
        assert response.status_code == 200
        projects = response.json()

        # Should only see the public project
        assert len(projects) == 1
        assert projects[0]["project_name"] == "public_project"
        assert projects[0]["is_public"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_member_sees_both_public_and_private_projects(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Create project owner
        owner = await create_user(
            session=session,
            name="owner",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            global_role=GlobalRole.USER,
        )

        # Create a user who will be a member
        member = await create_user(
            session=session,
            name="member",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            global_role=GlobalRole.USER,
        )

        # Create a public project
        public_project = await create_project(
            session=session,
            owner=owner,
            name="public_project",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            is_public=True,
        )

        # Create a private project
        private_project = await create_project(
            session=session,
            owner=owner,
            name="private_project",
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
            is_public=False,
        )

        # Add member to the private project only
        await add_project_member(
            session=session, project=private_project, user=member, project_role=ProjectRole.USER
        )

        # Add owner as admin to both projects
        await add_project_member(
            session=session, project=public_project, user=owner, project_role=ProjectRole.ADMIN
        )
        await add_project_member(
            session=session, project=private_project, user=owner, project_role=ProjectRole.ADMIN
        )

        # List projects as member - should see both projects
        response = await client.post("/api/projects/list", headers=get_auth_headers(member.token))
        assert response.status_code == 200
        projects = response.json()

        # Should see both projects, sorted by created_at
        assert len(projects) == 2
        project_names = [p["project_name"] for p in projects]
        assert "public_project" in project_names
        assert "private_project" in project_names

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_paginated_projects(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(
            session=session,
            created_at=datetime(2023, 1, 2, 3, 0, tzinfo=timezone.utc),
            global_role=GlobalRole.ADMIN,
        )
        project1 = await create_project(
            session=session,
            name="project1",
            owner=user,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        project2 = await create_project(
            session=session,
            name="project2",
            owner=user,
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
        )
        project3 = await create_project(
            session=session,
            name="project3",
            owner=user,
            created_at=datetime(2023, 1, 2, 3, 6, tzinfo=timezone.utc),
        )
        response = await client.post(
            "/api/projects/list",
            headers=get_auth_headers(user.token),
            json={"limit": 1},
        )
        assert response.status_code == 200
        assert response.json() == [
            {
                "project_id": str(project3.id),
                "project_name": project3.name,
                "owner": {
                    "id": str(user.id),
                    "username": user.name,
                    "created_at": "2023-01-02T03:00:00Z",
                    "global_role": user.global_role,
                    "email": None,
                    "active": True,
                    "permissions": {
                        "can_create_projects": True,
                    },
                    "ssh_public_key": None,
                },
                "created_at": "2023-01-02T03:06:00Z",
                "backends": [],
                "members": [],
                "is_public": False,
                "templates_repo": None,
                "allow_marketplace_fleet_imports": False,
            }
        ]
        response = await client.post(
            "/api/projects/list",
            headers=get_auth_headers(user.token),
            json={
                "prev_created_at": "2023-01-02T03:06:00Z",
                "prev_id": str(project3.id),
                "limit": 1,
            },
        )
        assert response.status_code == 200
        assert response.json() == [
            {
                "project_id": str(project2.id),
                "project_name": project2.name,
                "owner": {
                    "id": str(user.id),
                    "username": user.name,
                    "created_at": "2023-01-02T03:00:00Z",
                    "global_role": user.global_role,
                    "email": None,
                    "active": True,
                    "permissions": {
                        "can_create_projects": True,
                    },
                    "ssh_public_key": None,
                },
                "created_at": "2023-01-02T03:05:00Z",
                "backends": [],
                "members": [],
                "is_public": False,
                "templates_repo": None,
                "allow_marketplace_fleet_imports": False,
            }
        ]
        response = await client.post(
            "/api/projects/list",
            headers=get_auth_headers(user.token),
            json={
                "prev_created_at": "2023-01-02T03:05:00Z",
                "prev_id": str(project2.id),
                "limit": 1,
            },
        )
        assert response.status_code == 200
        assert response.json() == [
            {
                "project_id": str(project1.id),
                "project_name": project1.name,
                "owner": {
                    "id": str(user.id),
                    "username": user.name,
                    "created_at": "2023-01-02T03:00:00Z",
                    "global_role": user.global_role,
                    "email": None,
                    "active": True,
                    "permissions": {
                        "can_create_projects": True,
                    },
                    "ssh_public_key": None,
                },
                "created_at": "2023-01-02T03:04:00Z",
                "backends": [],
                "members": [],
                "is_public": False,
                "templates_repo": None,
                "allow_marketplace_fleet_imports": False,
            }
        ]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_total_count(self, test_db, session: AsyncSession, client: AsyncClient):
        user = await create_user(
            session=session,
            created_at=datetime(2023, 1, 2, 3, 0, tzinfo=timezone.utc),
            global_role=GlobalRole.ADMIN,
        )
        await create_project(
            session=session,
            name="project1",
            owner=user,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        project3 = await create_project(
            session=session,
            name="project3",
            owner=user,
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
        )
        response = await client.post(
            "/api/projects/list",
            headers=get_auth_headers(user.token),
            json={"limit": 1, "return_total_count": True},
        )
        assert response.status_code == 200
        assert response.json() == {
            "total_count": 2,
            "projects": [
                {
                    "project_id": str(project3.id),
                    "project_name": project3.name,
                    "owner": {
                        "id": str(user.id),
                        "username": user.name,
                        "created_at": "2023-01-02T03:00:00Z",
                        "global_role": user.global_role,
                        "email": None,
                        "active": True,
                        "permissions": {
                            "can_create_projects": True,
                        },
                        "ssh_public_key": None,
                    },
                    "created_at": "2023-01-02T03:05:00Z",
                    "backends": [],
                    "members": [],
                    "is_public": False,
                    "templates_repo": None,
                    "allow_marketplace_fleet_imports": False,
                }
            ],
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_filters_by_owner_or_member_before_pagination(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        admin = await create_user(session=session, name="admin")
        user = await create_user(session=session, name="member")
        await create_project(session=session, owner=user, name="owned")
        joined = await create_project(
            session=session,
            owner=admin,
            name="joined",
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
        )
        for member in (user, admin):
            await add_project_member(
                session=session, project=joined, user=member, project_role=ProjectRole.MANAGER
            )
        await create_project(
            session=session,
            owner=admin,
            name="unrelated",
            created_at=datetime(2023, 1, 2, 3, 6, tzinfo=timezone.utc),
        )

        params = {"username": user.name, "return_total_count": True, "limit": 1}
        for expected_name in ("joined", "owned"):
            response = await client.post(
                "/api/projects/list", headers=get_auth_headers(admin.token), json=params
            )
            assert response.status_code == 200
            data = response.json()
            assert data["total_count"] == 2
            assert len(data["projects"]) == 1
            project_data = data["projects"][0]
            assert project_data["project_name"] == expected_name
            if expected_name == "joined":
                members = project_data["members"]
                assert len(members) == 1
                assert members[0]["user"]["username"] == user.name
                assert members[0]["project_role"] == "manager"
            params.update(
                prev_created_at=project_data["created_at"], prev_id=project_data["project_id"]
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_username_filter_preserves_visibility(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        viewer = await create_user(session=session, name="viewer", global_role=GlobalRole.USER)
        owner = await create_user(session=session, name="owner")
        await create_project(session=session, owner=owner, name="private")
        public = await create_project(session=session, owner=owner, name="public", is_public=True)
        shared = await create_project(session=session, owner=owner, name="shared")
        await add_project_member(
            session=session, project=shared, user=viewer, project_role=ProjectRole.USER
        )

        response = await client.post(
            "/api/projects/list",
            headers=get_auth_headers(viewer.token),
            json={"username": owner.name},
        )
        assert response.status_code == 200
        assert {p["project_name"] for p in response.json()} == {public.name, shared.name}


class TestListOnlyNoFleets:
    @pytest.mark.asyncio
    async def test_list_only_no_fleets_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/projects/list_only_no_fleets")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_only_no_fleets_returns_projects_without_active_fleets(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)

        # Create project with no fleets
        project_no_fleets = await create_project(
            session=session,
            owner=user,
            name="project_no_fleets",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project_no_fleets, user=user, project_role=ProjectRole.ADMIN
        )

        # Create project with active fleet
        project_with_active_fleet = await create_project(
            session=session,
            owner=user,
            name="project_with_active_fleet",
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session,
            project=project_with_active_fleet,
            user=user,
            project_role=ProjectRole.ADMIN,
        )
        await create_fleet(
            session=session,
            project=project_with_active_fleet,
            deleted=False,
        )

        # Create project with deleted fleet (should be included)
        project_with_deleted_fleet = await create_project(
            session=session,
            owner=user,
            name="project_with_deleted_fleet",
            created_at=datetime(2023, 1, 2, 3, 6, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session,
            project=project_with_deleted_fleet,
            user=user,
            project_role=ProjectRole.ADMIN,
        )
        deleted_fleet = await create_fleet(
            session=session,
            project=project_with_deleted_fleet,
            deleted=True,
        )
        deleted_fleet.status = FleetStatus.TERMINATED
        await session.commit()

        # Test with list_only_no_fleets endpoint
        response = await client.post(
            "/api/projects/list_only_no_fleets",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        projects = response.json()

        # Should only return projects without active fleets
        assert len(projects) == 2
        project_names = {p["project_name"] for p in projects}
        assert "project_no_fleets" in project_names
        assert "project_with_deleted_fleet" in project_names
        assert "project_with_active_fleet" not in project_names

        # Test with regular list endpoint (default)
        response = await client.post(
            "/api/projects/list",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        projects = response.json()

        # Should return all projects
        assert len(projects) == 3
        project_names = {p["project_name"] for p in projects}
        assert "project_no_fleets" in project_names
        assert "project_with_active_fleet" in project_names
        assert "project_with_deleted_fleet" in project_names

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_only_no_fleets_with_multiple_fleets(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        """Test project with multiple fleets - some active, some deleted"""
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)

        # Create project with both active and deleted fleets
        project_mixed = await create_project(
            session=session,
            owner=user,
            name="project_mixed",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project_mixed, user=user, project_role=ProjectRole.ADMIN
        )
        # Add active fleet - should exclude project
        await create_fleet(
            session=session,
            project=project_mixed,
            deleted=False,
        )
        # Add deleted fleet - should not affect exclusion
        deleted_fleet = await create_fleet(
            session=session,
            project=project_mixed,
            deleted=True,
        )
        deleted_fleet.status = FleetStatus.TERMINATED
        await session.commit()

        # Project should NOT be included because it has an active fleet
        response = await client.post(
            "/api/projects/list_only_no_fleets",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        projects = response.json()
        project_names = {p["project_name"] for p in projects}
        assert "project_mixed" not in project_names

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_only_no_fleets_not_includes_project_with_imported_fleets(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        exporter_project = await create_project(
            session=session, owner=user, name="exporter_project"
        )
        await add_project_member(
            session=session, project=exporter_project, user=user, project_role=ProjectRole.USER
        )
        fleet = await create_fleet(session=session, project=exporter_project)
        importer_project = await create_project(
            session=session, owner=user, name="importer_project"
        )
        await add_project_member(
            session=session, project=importer_project, user=user, project_role=ProjectRole.USER
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )
        project_no_fleets = await create_project(
            session=session, owner=user, name="project_no_fleets"
        )
        await add_project_member(
            session=session, project=project_no_fleets, user=user, project_role=ProjectRole.USER
        )

        response = await client.post(
            "/api/projects/list_only_no_fleets",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        projects = response.json()

        assert len(projects) == 1
        assert projects[0]["project_name"] == "project_no_fleets"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_only_no_fleets_respects_user_permissions(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Create regular user (not admin)
        user = await create_user(session=session, global_role=GlobalRole.USER)

        # Create another user
        owner = await create_user(session=session, name="owner", global_role=GlobalRole.USER)

        # Create project where user is a member (no fleets)
        project_member = await create_project(
            session=session,
            owner=owner,
            name="project_member",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project_member, user=user, project_role=ProjectRole.USER
        )
        await add_project_member(
            session=session, project=project_member, user=owner, project_role=ProjectRole.ADMIN
        )

        # Create public project where user is NOT a member (no fleets)
        public_project = await create_project(
            session=session,
            owner=owner,
            name="public_project",
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
            is_public=True,
        )
        await add_project_member(
            session=session, project=public_project, user=owner, project_role=ProjectRole.ADMIN
        )

        # Create private project where user is NOT a member (should not see this)
        private_project = await create_project(
            session=session,
            owner=owner,
            name="private_project",
            created_at=datetime(2023, 1, 2, 3, 6, tzinfo=timezone.utc),
            is_public=False,
        )
        await add_project_member(
            session=session, project=private_project, user=owner, project_role=ProjectRole.ADMIN
        )

        # Test with list_only_no_fleets endpoint
        response = await client.post(
            "/api/projects/list_only_no_fleets",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        projects = response.json()

        # Should only return member projects without active fleets
        # (public projects where user is not a member are no longer included)
        assert len(projects) == 1
        project_names = {p["project_name"] for p in projects}
        assert "project_member" in project_names
        assert "public_project" not in project_names
        assert "private_project" not in project_names

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_only_no_fleets_filters_active_fleets_correctly(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        """Test that projects with active fleets are correctly filtered out"""
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)

        # Create project with active fleet
        project_with_active = await create_project(
            session=session,
            owner=user,
            name="project_with_active",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project_with_active, user=user, project_role=ProjectRole.ADMIN
        )
        active_fleet = await create_fleet(
            session=session,
            project=project_with_active,
            deleted=False,
        )
        active_fleet.status = FleetStatus.ACTIVE
        await session.commit()

        # Create project with terminated but not deleted fleet (still active)
        project_with_terminated = await create_project(
            session=session,
            owner=user,
            name="project_with_terminated",
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session,
            project=project_with_terminated,
            user=user,
            project_role=ProjectRole.ADMIN,
        )
        terminated_fleet = await create_fleet(
            session=session,
            project=project_with_terminated,
            deleted=False,
        )
        terminated_fleet.status = FleetStatus.TERMINATED
        await session.commit()

        # Both should be excluded
        response = await client.post(
            "/api/projects/list_only_no_fleets",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        projects = response.json()
        project_names = {p["project_name"] for p in projects}
        assert "project_with_active" not in project_names
        assert "project_with_terminated" not in project_names

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_only_no_fleets_sorted_by_created_at(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        """Test that results are sorted by created_at"""
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)

        # Create projects in reverse order
        project_3 = await create_project(
            session=session,
            owner=user,
            name="project_3",
            created_at=datetime(2023, 1, 2, 3, 6, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project_3, user=user, project_role=ProjectRole.ADMIN
        )

        project_1 = await create_project(
            session=session,
            owner=user,
            name="project_1",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project_1, user=user, project_role=ProjectRole.ADMIN
        )

        project_2 = await create_project(
            session=session,
            owner=user,
            name="project_2",
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project_2, user=user, project_role=ProjectRole.ADMIN
        )

        # Results should be sorted by created_at ascending
        response = await client.post(
            "/api/projects/list_only_no_fleets",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        projects = response.json()
        assert len(projects) == 3
        assert projects[0]["project_name"] == "project_1"
        assert projects[1]["project_name"] == "project_2"
        assert projects[2]["project_name"] == "project_3"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_only_no_fleets_admin_requires_membership(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        """Test that admins also require membership (unified behavior)"""
        # Create admin user
        admin = await create_user(session=session, global_role=GlobalRole.ADMIN)

        # Create another user
        owner = await create_user(session=session, name="owner", global_role=GlobalRole.USER)

        # Create project where admin is a member (no fleets) - should be included
        project_with_membership = await create_project(
            session=session,
            owner=owner,
            name="project_with_membership",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session,
            project=project_with_membership,
            user=admin,
            project_role=ProjectRole.ADMIN,
        )

        # Create project where admin is NOT a member (no fleets) - should NOT be included
        project_without_membership = await create_project(
            session=session,
            owner=owner,
            name="project_without_membership",
            created_at=datetime(2023, 1, 2, 3, 5, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session,
            project=project_without_membership,
            user=owner,
            project_role=ProjectRole.ADMIN,
        )

        # Test with list_only_no_fleets endpoint
        response = await client.post(
            "/api/projects/list_only_no_fleets",
            headers=get_auth_headers(admin.token),
        )
        assert response.status_code == 200
        projects = response.json()

        # Should only return project where admin is a member
        assert len(projects) == 1
        project_names = {p["project_name"] for p in projects}
        assert "project_with_membership" in project_names
        assert "project_without_membership" not in project_names


class TestCreateProject:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/projects/create")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @time_machine.travel(datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc), tick=False)
    async def test_creates_project(self, test_db, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session)
        project_id = UUID("1b0e1b45-2f8c-4ab6-8010-a0d1a3e44e0e")
        project_name = "test_project"
        body = {"project_name": project_name}
        with patch("uuid.uuid4") as m:
            m.return_value = project_id
            response = await client.post(
                "/api/projects/create",
                headers=get_auth_headers(user.token),
                json=body,
            )
        assert response.status_code == 200, response.json()
        assert response.json() == {
            "project_id": str(project_id),
            "project_name": project_name,
            "owner": {
                "id": str(user.id),
                "username": user.name,
                "created_at": "2023-01-02T03:04:00Z",
                "global_role": user.global_role,
                "email": None,
                "active": True,
                "permissions": {
                    "can_create_projects": True,
                },
                "ssh_public_key": user.ssh_public_key,
            },
            "created_at": "2023-01-02T03:04:00Z",
            "backends": [],
            "members": [
                {
                    "user": {
                        "id": str(user.id),
                        "username": user.name,
                        "created_at": "2023-01-02T03:04:00Z",
                        "global_role": user.global_role,
                        "email": None,
                        "active": True,
                        "permissions": {
                            "can_create_projects": True,
                        },
                        "ssh_public_key": user.ssh_public_key,
                    },
                    "project_role": ProjectRole.ADMIN,
                    "permissions": {
                        "can_manage_ssh_fleets": True,
                        "can_manage_secrets": True,
                    },
                }
            ],
            "is_public": False,
            "templates_repo": None,
            "allow_marketplace_fleet_imports": False,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_400_if_project_name_is_taken(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session)
        with patch("uuid.uuid4") as m:
            m.return_value = UUID("1b0e1b45-2f8c-4ab6-8010-a0d1a3e44e0e")
            response = await client.post(
                "/api/projects/create",
                headers=get_auth_headers(user.token),
                json={"project_name": "TestProject"},
            )
        assert response.status_code == 200
        # Project name uniqueness check should be case insensitive
        for project_name in ["testproject", "TestProject", "TESTPROJECT"]:
            with patch("uuid.uuid4") as m:
                m.return_value = UUID("2b0e1b45-2f8c-4ab6-8010-a0d1a3e44e0e")
                response = await client.post(
                    "/api/projects/create",
                    headers=get_auth_headers(user.token),
                    json={"project_name": project_name},
                )
            assert response.status_code == 400
        res = await session.execute(
            select(ProjectModel).where(
                ProjectModel.name.in_(["TestProject", "testproject", "TestProject", "TESTPROJECT"])
            )
        )
        assert len(res.scalars().all()) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_400_if_user_project_quota_exceeded(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, name="owner", global_role=GlobalRole.USER)
        for i in range(10):
            response = await client.post(
                "/api/projects/create",
                headers=get_auth_headers(user.token),
                json={"project_name": f"project{i}"},
            )
            assert response.status_code == 200, response.json()
        response = await client.post(
            "/api/projects/create",
            headers=get_auth_headers(user.token),
            json={"project_name": "project11"},
        )
        assert response.status_code == 400
        assert response.json() == {
            "detail": [{"code": "error", "msg": "User project quota exceeded"}]
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_no_project_quota_for_global_admins(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, name="owner", global_role=GlobalRole.ADMIN)
        for i in range(12):
            response = await client.post(
                "/api/projects/create",
                headers=get_auth_headers(user.token),
                json={"project_name": f"project{i}"},
            )
            assert response.status_code == 200, response.json()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_forbids_if_no_permission_to_create_projects(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        with default_permissions_context(
            DefaultPermissions(allow_non_admins_create_projects=False)
        ):
            response = await client.post(
                "/api/projects/create",
                headers=get_auth_headers(user.token),
                json={"project_name": "new_project"},
            )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @time_machine.travel(datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc), tick=False)
    async def test_creates_public_project(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session)
        project_id = UUID("1b0e1b45-2f8c-4ab6-8010-a0d1a3e44e0e")
        project_name = "test_public_project"
        body = {"project_name": project_name, "is_public": True}
        with patch("uuid.uuid4") as m:
            m.return_value = project_id
            response = await client.post(
                "/api/projects/create",
                headers=get_auth_headers(user.token),
                json=body,
            )
        assert response.status_code == 200, response.json()

        # Check that the response includes is_public=True
        response_data = response.json()
        assert "is_public" in response_data
        assert response_data["is_public"] is True

        # Verify the project was created as public in the database
        res = await session.execute(select(ProjectModel).where(ProjectModel.name == project_name))
        project = res.scalar_one()
        assert project.is_public is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @time_machine.travel(datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc), tick=False)
    async def test_creates_private_project_by_default(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session)
        project_id = UUID("1b0e1b45-2f8c-4ab6-8010-a0d1a3e44e0e")
        project_name = "test_private_project"
        body = {"project_name": project_name}

        with patch("uuid.uuid4", return_value=project_id):
            response = await client.post(
                "/api/projects/create",
                headers=get_auth_headers(user.token),
                json=body,
            )
        assert response.status_code == 200, response.json()

        # Check that the response includes is_public=False (default)
        response_data = response.json()
        assert "is_public" in response_data
        assert response_data["is_public"] is False

        # Verify the project was created as private in the database
        res = await session.execute(select(ProjectModel).where(ProjectModel.name == project_name))
        project = res.scalar_one()
        assert project.is_public is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @time_machine.travel(datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc), tick=False)
    async def test_creates_private_project_explicitly(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session)
        project_id = UUID("1b0e1b45-2f8c-4ab6-8010-a0d1a3e44e0e")
        project_name = "test_explicit_private_project"
        body = {"project_name": project_name, "is_public": False}

        with patch("uuid.uuid4", return_value=project_id):
            response = await client.post(
                "/api/projects/create",
                headers=get_auth_headers(user.token),
                json=body,
            )
        assert response.status_code == 200, response.json()

        # Check that the response includes is_public=False (explicit)
        response_data = response.json()
        assert "is_public" in response_data
        assert response_data["is_public"] is False

        # Verify the project was created as private in the database
        res = await session.execute(select(ProjectModel).where(ProjectModel.name == project_name))
        project = res.scalar_one()
        assert project.is_public is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_new_project_imports_global_exports(
        self, session: AsyncSession, client: AsyncClient
    ):
        exporter_project = await create_project(session=session, name="ExporterProject")
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[],
            exported_fleets=[],
            name="non-global",
            is_global=False,
        )
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[],
            exported_fleets=[],
            name="global-export",
            is_global=True,
        )
        user = await create_user(session=session, global_role=GlobalRole.USER)

        response = await client.post(
            "/api/projects/create",
            headers=get_auth_headers(user.token),
            json={"project_name": "new-project"},
        )
        assert response.status_code == 200

        response = await client.post(
            "/api/project/new-project/imports/list",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200
        imports = response.json()["imports"]
        assert len(imports) == 1
        assert imports[0]["export"]["name"] == "global-export"


class TestDeleteProject:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/projects/delete")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_deletes_the_only_project(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [project.name]},
        )
        assert response.status_code == 200
        await session.refresh(project)
        assert project.deleted

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize("project_name", ["project1", "a" * 50])
    async def test_deletes_projects(
        self, test_db, session: AsyncSession, client: AsyncClient, project_name: str
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project1 = await create_project(session=session, owner=user, name=project_name)
        await add_project_member(
            session=session, project=project1, user=user, project_role=ProjectRole.ADMIN
        )
        project2 = await create_project(session=session, owner=user, name="project2")
        await add_project_member(
            session=session, project=project2, user=user, project_role=ProjectRole.ADMIN
        )
        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [project1.name]},
        )
        assert response.status_code == 200
        await session.refresh(project1)
        await session.refresh(project2)
        assert project1.deleted
        assert not project2.deleted
        # Validate an event is emitted
        response = await client.post(
            "/api/events/list", headers=get_auth_headers(user.token), json={}
        )
        assert response.status_code == 200
        assert len(response.json()) == 1
        assert response.json()[0]["message"] == "Project deleted"
        assert len(response.json()[0]["targets"]) == 1
        assert response.json()[0]["targets"][0]["id"] == str(project1.id)
        assert response.json()[0]["targets"][0]["name"] == project_name

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_400_if_project_does_not_exist(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)
        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": ["random_project"]},
        )
        assert response.status_code == 400

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_if_not_project_admin(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        owner = await create_user(session=session, name="owner", global_role=GlobalRole.USER)
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project1 = await create_project(session=session, name="project1", owner=owner)
        project2 = await create_project(session=session, name="project2", owner=owner)
        await add_project_member(
            session=session, project=project1, user=user, project_role=ProjectRole.ADMIN
        )
        await add_project_member(
            session=session, project=project2, user=user, project_role=ProjectRole.USER
        )
        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [project1.name, project2.name]},
        )
        assert response.status_code == 403
        res = await session.execute(select(ProjectModel).where(ProjectModel.deleted.is_(False)))
        assert len(res.all()) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_if_not_project_member(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, name="project")
        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [project.name]},
        )
        assert response.status_code == 403
        res = await session.execute(select(ProjectModel).where(ProjectModel.deleted.is_(False)))
        assert len(res.all()) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_errors_if_project_has_active_runs(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)
        project = await create_project(session=session, name="project")
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
            status=RunStatus.SUBMITTED,
        )
        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [project.name]},
        )
        assert response.status_code == 400
        res = await session.execute(select(ProjectModel).where(ProjectModel.deleted.is_(False)))
        assert len(res.all()) == 1
        run.status = RunStatus.TERMINATED
        await session.commit()
        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [project.name]},
        )
        assert response.status_code == 200
        res = await session.execute(select(ProjectModel).where(ProjectModel.deleted.is_(False)))
        assert len(res.all()) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_errors_if_project_has_active_fleets(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)
        project = await create_project(session=session, name="project")
        fleet = await create_fleet(
            session=session,
            project=project,
            deleted=False,
        )
        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [project.name]},
        )
        assert response.status_code == 400
        res = await session.execute(select(ProjectModel).where(ProjectModel.deleted.is_(False)))
        assert len(res.all()) == 1
        fleet.status = FleetStatus.TERMINATED
        fleet.deleted = True
        await session.commit()
        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [project.name]},
        )
        assert response.status_code == 200
        res = await session.execute(select(ProjectModel).where(ProjectModel.deleted.is_(False)))
        assert len(res.all()) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_errors_if_project_has_active_volumes(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)
        project = await create_project(session=session, name="project")
        volume = await create_volume(
            session=session,
            project=project,
            user=user,
        )
        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [project.name]},
        )
        assert response.status_code == 400
        res = await session.execute(select(ProjectModel).where(ProjectModel.deleted.is_(False)))
        assert len(res.all()) == 1
        volume.deleted = True
        await session.commit()
        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [project.name]},
        )
        assert response.status_code == 200
        res = await session.execute(select(ProjectModel).where(ProjectModel.deleted.is_(False)))
        assert len(res.all()) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_deletes_export_models_on_project_delete(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)
        project = await create_project(session=session, owner=user)
        fleet = await create_fleet(session=session, project=project, deleted=True)
        await create_export(
            session=session,
            exporter_project=project,
            importer_projects=[],
            exported_fleets=[fleet],
        )

        res = await session.execute(select(ExportModel))
        assert len(res.scalars().all()) == 1

        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [project.name]},
        )
        assert response.status_code == 200

        res = await session.execute(select(ExportModel))
        assert len(res.scalars().all()) == 0

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_deletes_import_models_on_project_delete(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)
        exporter_project = await create_project(session=session, owner=user, name="exporter")
        importer_project = await create_project(session=session, owner=user, name="importer")
        fleet = await create_fleet(session=session, project=exporter_project, deleted=True)
        await create_export(
            session=session,
            exporter_project=exporter_project,
            importer_projects=[importer_project],
            exported_fleets=[fleet],
        )

        res = await session.execute(select(ImportModel))
        assert len(res.scalars().all()) == 1

        response = await client.post(
            "/api/projects/delete",
            headers=get_auth_headers(user.token),
            json={"projects_names": [importer_project.name]},
        )
        assert response.status_code == 200

        res = await session.execute(select(ImportModel))
        assert len(res.scalars().all()) == 0


class TestGetProject:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/projects/test_project/get")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_404_if_project_does_not_exist(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session)
        response = await client.post(
            "/api/projects/test_project/get",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 404, response.json()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_project(self, test_db, session: AsyncSession, client: AsyncClient):
        user = await create_user(
            session=session,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        project = await create_project(
            session=session,
            owner=user,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        response = await client.post(
            "/api/projects/test_project/get",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200, response.json()
        assert response.json() == {
            "project_id": str(project.id),
            "project_name": project.name,
            "owner": {
                "id": str(user.id),
                "username": user.name,
                "created_at": "2023-01-02T03:04:00Z",
                "global_role": user.global_role,
                "email": None,
                "active": True,
                "permissions": {
                    "can_create_projects": True,
                },
                "ssh_public_key": None,
            },
            "created_at": "2023-01-02T03:04:00Z",
            "backends": [],
            "members": [
                {
                    "user": {
                        "id": str(user.id),
                        "username": user.name,
                        "created_at": "2023-01-02T03:04:00Z",
                        "global_role": user.global_role,
                        "email": None,
                        "active": True,
                        "permissions": {
                            "can_create_projects": True,
                        },
                        "ssh_public_key": None,
                    },
                    "project_role": ProjectRole.ADMIN,
                    "permissions": {
                        "can_manage_ssh_fleets": True,
                        "can_manage_secrets": True,
                    },
                }
            ],
            "is_public": False,
            "templates_repo": None,
            "allow_marketplace_fleet_imports": False,
        }

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_backends_with_creds_type(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        await create_backend(session=session, project_id=project.id)
        await create_backend(
            session=session,
            project_id=project.id,
            backend_type=BackendType.KUBERNETES,
            config={"kubeconfig": {"filename": "config", "data": "apiVersion: v1"}},
            auth={},
        )
        response = await client.post(
            "/api/projects/test_project/get",
            headers=get_auth_headers(user.token),
        )
        assert response.status_code == 200, response.json()
        creds_types = {b["name"]: b["creds_type"] for b in response.json()["backends"]}
        assert creds_types == {"aws": "access_key", "kubernetes": None}

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_non_member_can_access_public_project(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Create project owner
        owner = await create_user(
            session=session,
            name="owner",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            global_role=GlobalRole.USER,  # Make owner a regular user
        )

        # Create public project
        project = await create_project(
            session=session,
            owner=owner,
            name="public_project",
            is_public=True,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project, user=owner, project_role=ProjectRole.ADMIN
        )

        # Create non-member user as regular user (not global admin)
        non_member = await create_user(
            session=session,
            name="non_member",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            global_role=GlobalRole.USER,  # Make non_member a regular user
        )

        # Non-member should be able to access public project details
        response = await client.post(
            f"/api/projects/{project.name}/get",
            headers=get_auth_headers(non_member.token),
        )
        assert response.status_code == 200, response.json()

        # Verify response includes is_public=True
        response_data = response.json()
        assert response_data["is_public"] is True
        assert response_data["project_name"] == "public_project"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_non_member_cannot_access_private_project(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Create project owner
        owner = await create_user(
            session=session,
            name="owner",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            global_role=GlobalRole.USER,  # Make owner a regular user
        )

        # Create private project
        project = await create_project(
            session=session,
            owner=owner,
            name="private_project",
            is_public=False,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project, user=owner, project_role=ProjectRole.ADMIN
        )

        # Create non-member user as regular user (not global admin)
        non_member = await create_user(
            session=session,
            name="non_member",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            global_role=GlobalRole.USER,  # Make non_member a regular user
        )

        # Non-member should NOT be able to access private project details
        response = await client.post(
            f"/api/projects/{project.name}/get",
            headers=get_auth_headers(non_member.token),
        )
        assert response.status_code == 403, response.json()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_member_can_access_both_public_and_private_projects(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Create project owner
        owner = await create_user(
            session=session,
            name="owner",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            global_role=GlobalRole.USER,  # Make owner a regular user
        )

        # Create public project
        public_project = await create_project(
            session=session,
            owner=owner,
            name="public_project",
            is_public=True,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=public_project, user=owner, project_role=ProjectRole.ADMIN
        )

        # Create private project
        private_project = await create_project(
            session=session,
            owner=owner,
            name="private_project",
            is_public=False,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=private_project, user=owner, project_role=ProjectRole.ADMIN
        )

        # Create member user as regular user (not global admin) and add to both projects
        member = await create_user(
            session=session,
            name="member",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            global_role=GlobalRole.USER,  # Make member a regular user
        )
        await add_project_member(
            session=session, project=public_project, user=member, project_role=ProjectRole.USER
        )
        await add_project_member(
            session=session, project=private_project, user=member, project_role=ProjectRole.USER
        )

        # Member should be able to access both public and private projects
        response = await client.post(
            f"/api/projects/{public_project.name}/get",
            headers=get_auth_headers(member.token),
        )
        assert response.status_code == 200, response.json()
        assert response.json()["is_public"] is True

        response = await client.post(
            f"/api/projects/{private_project.name}/get",
            headers=get_auth_headers(member.token),
        )
        assert response.status_code == 200, response.json()
        assert response.json()["is_public"] is False


class TestSetProjectMembers:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/projects/test_project/set_members")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_sets_project_members(self, test_db, session: AsyncSession, client: AsyncClient):
        project = await create_project(
            session=session,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        admin = await create_user(
            session=session,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session,
            project=project,
            user=admin,
            project_role=ProjectRole.ADMIN,
        )
        user1 = await create_user(
            session=session,
            name="user1",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        user2 = await create_user(
            session=session,
            name="user2",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        members = [
            {
                "username": admin.name,
                "project_role": ProjectRole.ADMIN,
            },
            {
                "username": user1.name,
                "project_role": ProjectRole.ADMIN,
            },
            {
                "username": user2.name,
                "project_role": ProjectRole.USER,
            },
        ]
        body = {"members": members}
        response = await client.post(
            f"/api/projects/{project.name}/set_members",
            headers=get_auth_headers(admin.token),
            json=body,
        )
        assert response.status_code == 200, response.json()
        assert response.json()["members"] == [
            {
                "user": {
                    "id": str(admin.id),
                    "username": admin.name,
                    "created_at": "2023-01-02T03:04:00Z",
                    "global_role": admin.global_role,
                    "email": None,
                    "active": True,
                    "permissions": {
                        "can_create_projects": True,
                    },
                    "ssh_public_key": admin.ssh_public_key,
                },
                "project_role": ProjectRole.ADMIN,
                "permissions": {
                    "can_manage_ssh_fleets": True,
                    "can_manage_secrets": True,
                },
            },
            {
                "user": {
                    "id": str(user1.id),
                    "username": user1.name,
                    "created_at": "2023-01-02T03:04:00Z",
                    "global_role": user1.global_role,
                    "email": None,
                    "active": True,
                    "permissions": {
                        "can_create_projects": True,
                    },
                    "ssh_public_key": user1.ssh_public_key,
                },
                "project_role": ProjectRole.ADMIN,
                "permissions": {
                    "can_manage_ssh_fleets": True,
                    "can_manage_secrets": True,
                },
            },
            {
                "user": {
                    "id": str(user2.id),
                    "username": user2.name,
                    "created_at": "2023-01-02T03:04:00Z",
                    "global_role": user2.global_role,
                    "email": None,
                    "active": True,
                    "permissions": {
                        "can_create_projects": True,
                    },
                    "ssh_public_key": user2.ssh_public_key,
                },
                "project_role": ProjectRole.USER,
                "permissions": {
                    "can_manage_ssh_fleets": True,
                    "can_manage_secrets": True,
                },
            },
        ]
        res = await session.execute(select(MemberModel))
        members = res.scalars().all()
        assert len(members) == 3

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_sets_project_members_by_email(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        project = await create_project(
            session=session,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        admin = await create_user(
            session=session,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            global_role=GlobalRole.ADMIN,
        )
        user1 = await create_user(
            session=session,
            name="user1",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            email="testemail@example.com",
        )
        members = [
            {
                "username": user1.email,
                "project_role": ProjectRole.ADMIN,
            },
        ]
        body = {"members": members}
        response = await client.post(
            f"/api/projects/{project.name}/set_members",
            headers=get_auth_headers(admin.token),
            json=body,
        )
        assert response.status_code == 200, response.json()
        assert response.json()["members"] == [
            {
                "user": {
                    "id": str(user1.id),
                    "username": user1.name,
                    "created_at": "2023-01-02T03:04:00Z",
                    "global_role": user1.global_role,
                    "email": user1.email,
                    "active": True,
                    "permissions": {
                        "can_create_projects": True,
                    },
                    "ssh_public_key": user1.ssh_public_key,
                },
                "project_role": ProjectRole.ADMIN,
                "permissions": {
                    "can_manage_ssh_fleets": True,
                    "can_manage_secrets": True,
                },
            },
        ]
        res = await session.execute(select(MemberModel))
        members = res.scalars().all()
        assert len(members) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_manager_cannot_set_project_admins(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        project = await create_project(session=session)
        user = await create_user(session=session, global_role=GlobalRole.USER)
        await add_project_member(
            session=session,
            project=project,
            user=user,
            project_role=ProjectRole.MANAGER,
        )
        user1 = await create_user(session=session, name="user1")
        members = [
            {
                "username": user.name,
                "project_role": ProjectRole.ADMIN,
            },
            {
                "username": user1.name,
                "project_role": ProjectRole.ADMIN,
            },
        ]
        body = {"members": members}
        response = await client.post(
            f"/api/projects/{project.name}/set_members",
            headers=get_auth_headers(user.token),
            json=body,
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_global_admin_manager_can_set_project_admins(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        project = await create_project(session=session)
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)
        await add_project_member(
            session=session,
            project=project,
            user=user,
            project_role=ProjectRole.MANAGER,
        )
        user1 = await create_user(session=session, name="user1")
        members = [
            {
                "username": user.name,
                "project_role": ProjectRole.ADMIN,
            },
            {
                "username": user1.name,
                "project_role": ProjectRole.ADMIN,
            },
        ]
        body = {"members": members}
        response = await client.post(
            f"/api/projects/{project.name}/set_members",
            headers=get_auth_headers(user.token),
            json=body,
        )
        assert response.status_code == 200
        res = await session.execute(select(MemberModel))
        members = res.scalars().all()
        assert len(members) == 2

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_cannot_set_same_user_twice(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        project = await create_project(session=session)
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)
        user1 = await create_user(session=session, name="user1")
        members = [
            {
                "username": user1.name,
                "project_role": ProjectRole.ADMIN,
            },
            {
                "username": user1.name,
                "project_role": ProjectRole.ADMIN,
            },
        ]
        body = {"members": members}
        response = await client.post(
            f"/api/projects/{project.name}/set_members",
            headers=get_auth_headers(user.token),
            json=body,
        )
        assert response.status_code == 400
        res = await session.execute(select(MemberModel))
        members = res.scalars().all()
        assert len(members) == 0


class TestAddProjectMembers:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_add_member_errors_on_nonexistent_user(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Setup project and admin
        project = await create_project(
            session=session, created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc)
        )
        admin = await create_user(
            session=session, created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc)
        )
        await add_project_member(
            session=session, project=project, user=admin, project_role=ProjectRole.ADMIN
        )

        # Try to add non-existent user - should now error instead of silently skipping
        body = {"members": [{"username": "nonexistent", "project_role": "user"}]}
        response = await client.post(
            f"/api/projects/{project.name}/add_members",
            headers=get_auth_headers(admin.token),
            json=body,
        )

        # Operation should fail with 400 error for non-existent user
        assert response.status_code == 400
        response_json = response.json()
        assert "User not found: nonexistent" in str(response_json)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_add_member_manager_cannot_add_admin_without_global_admin(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Setup project with manager (not global admin)
        project = await create_project(
            session=session, created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc)
        )
        manager = await create_user(
            session=session,
            global_role=GlobalRole.USER,
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )
        await add_project_member(
            session=session, project=project, user=manager, project_role=ProjectRole.MANAGER
        )

        # Create user to add
        _new_user = await create_user(
            session=session,
            name="newuser",
            created_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
        )

        # Try to add admin
        body = {"members": [{"username": "newuser", "project_role": "admin"}]}
        response = await client.post(
            f"/api/projects/{project.name}/add_members",
            headers=get_auth_headers(manager.token),
            json=body,
        )

        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_cannot_add_same_user_twice(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        project = await create_project(session=session)
        user = await create_user(session=session, global_role=GlobalRole.ADMIN)
        user1 = await create_user(session=session, name="user1")
        members = [
            {
                "username": user1.name,
                "project_role": ProjectRole.ADMIN,
            },
            {
                "username": user1.name,
                "project_role": ProjectRole.ADMIN,
            },
        ]
        body = {"members": members}
        response = await client.post(
            f"/api/projects/{project.name}/add_members",
            headers=get_auth_headers(user.token),
            json=body,
        )
        assert response.status_code == 400, response.json()
        res = await session.execute(select(MemberModel))
        members = res.scalars().all()
        assert len(members) == 0


class TestRemoveProjectMembers:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_removes_member_from_project_without_admins(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        project = await create_project(session=session)
        global_admin = await create_user(session=session, global_role=GlobalRole.ADMIN)
        user1 = await create_user(session=session, name="user1", global_role=GlobalRole.USER)
        await add_project_member(
            session=session, project=project, user=user1, project_role=ProjectRole.USER
        )

        response = await client.post(
            f"/api/projects/{project.name}/remove_members",
            headers=get_auth_headers(global_admin.token),
            json={"usernames": ["user1"]},
        )

        assert response.status_code == 200, response.json()
        res = await session.execute(select(MemberModel))
        assert res.scalars().all() == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_refuses_to_remove_last_admin(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        project = await create_project(session=session)
        global_admin = await create_user(session=session, global_role=GlobalRole.ADMIN)
        admin1 = await create_user(session=session, name="admin1", global_role=GlobalRole.USER)
        await add_project_member(
            session=session, project=project, user=admin1, project_role=ProjectRole.ADMIN
        )

        response = await client.post(
            f"/api/projects/{project.name}/remove_members",
            headers=get_auth_headers(global_admin.token),
            json={"usernames": ["admin1"]},
        )

        assert response.status_code == 400
        assert "Cannot remove all project admins" in str(response.json())


class TestUpdateProjectVisibility:
    @pytest.mark.asyncio
    async def test_returns_40x_if_not_authenticated(self, client: AsyncClient):
        response = await client.post("/api/projects/test/update")
        assert response.status_code in [401, 403]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_404_if_project_does_not_exist(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session)
        response = await client.post(
            "/api/projects/nonexistent/update",
            headers=get_auth_headers(user.token),
            json={"is_public": True},
        )
        assert response.status_code == 404

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_project_admin_can_update_visibility(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Setup project with admin
        admin_user = await create_user(session=session, name="admin", global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=admin_user, is_public=False)
        await add_project_member(
            session=session, project=project, user=admin_user, project_role=ProjectRole.ADMIN
        )

        # Admin should be able to make project public
        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(admin_user.token),
            json={"is_public": True},
        )
        assert response.status_code == 200
        assert response.json()["is_public"] == True

        # Admin should be able to make project private again
        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(admin_user.token),
            json={"is_public": False},
        )
        assert response.status_code == 200
        assert response.json()["is_public"] == False

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_regular_user_cannot_update_visibility(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Setup project with admin and regular user
        admin_user = await create_user(session=session, name="admin", global_role=GlobalRole.USER)
        regular_user = await create_user(session=session, name="user", global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=admin_user, is_public=False)
        await add_project_member(
            session=session, project=project, user=admin_user, project_role=ProjectRole.ADMIN
        )
        await add_project_member(
            session=session, project=project, user=regular_user, project_role=ProjectRole.USER
        )

        # Regular user should not be able to update visibility
        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(regular_user.token),
            json={"is_public": True},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_non_member_cannot_update_visibility(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Setup project with admin and separate non-member user
        admin_user = await create_user(session=session, name="admin", global_role=GlobalRole.USER)
        non_member_user = await create_user(
            session=session, name="nonmember", global_role=GlobalRole.USER
        )
        project = await create_project(session=session, owner=admin_user, is_public=False)
        await add_project_member(
            session=session, project=project, user=admin_user, project_role=ProjectRole.ADMIN
        )

        # Non-member should not be able to update visibility
        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(non_member_user.token),
            json={"is_public": True},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_global_admin_can_update_any_project_visibility(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        # Setup project with regular owner and global admin
        project_owner = await create_user(
            session=session, name="owner", global_role=GlobalRole.USER
        )
        global_admin = await create_user(
            session=session, name="admin", global_role=GlobalRole.ADMIN
        )
        project = await create_project(session=session, owner=project_owner, is_public=False)
        await add_project_member(
            session=session, project=project, user=project_owner, project_role=ProjectRole.ADMIN
        )

        # Global admin should be able to update any project's visibility
        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(global_admin.token),
            json={"is_public": True},
        )
        assert response.status_code == 200
        assert response.json()["is_public"] == True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_can_update_templates_repo(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        admin_user = await create_user(session=session, name="admin", global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=admin_user, is_public=False)
        await add_project_member(
            session=session, project=project, user=admin_user, project_role=ProjectRole.ADMIN
        )

        with patch(
            "dstack._internal.server.services.projects.templates_service.validate_templates_repo_access"
        ):
            response = await client.post(
                f"/api/projects/{project.name}/update",
                headers=get_auth_headers(admin_user.token),
                json={"templates_repo": "https://github.com/org/templates.git"},
            )
        assert response.status_code == 200
        assert response.json()["templates_repo"] == "https://github.com/org/templates.git"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_omitted_templates_repo_does_not_clear_existing_value(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        admin_user = await create_user(session=session, name="admin", global_role=GlobalRole.USER)
        project = await create_project(
            session=session,
            owner=admin_user,
            is_public=False,
            templates_repo="https://github.com/org/templates.git",
        )
        await add_project_member(
            session=session, project=project, user=admin_user, project_role=ProjectRole.ADMIN
        )

        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(admin_user.token),
            json={"is_public": True},
        )
        assert response.status_code == 200
        assert response.json()["templates_repo"] == "https://github.com/org/templates.git"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_can_reset_templates_repo_with_explicit_flag(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        admin_user = await create_user(session=session, name="admin", global_role=GlobalRole.USER)
        project = await create_project(
            session=session,
            owner=admin_user,
            is_public=False,
            templates_repo="https://github.com/org/templates.git",
        )
        await add_project_member(
            session=session, project=project, user=admin_user, project_role=ProjectRole.ADMIN
        )

        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(admin_user.token),
            json={"reset_templates_repo": True},
        )
        assert response.status_code == 200
        assert response.json().get("templates_repo") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_only_project_admin_allows_marketplace_fleet_imports(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        admin_user = await create_user(session=session, name="admin", global_role=GlobalRole.USER)
        manager_user = await create_user(
            session=session, name="manager", global_role=GlobalRole.USER
        )
        project = await create_project(session=session, owner=admin_user)
        await add_project_member(
            session=session, project=project, user=admin_user, project_role=ProjectRole.ADMIN
        )
        await add_project_member(
            session=session, project=project, user=manager_user, project_role=ProjectRole.MANAGER
        )
        body = {"allow_marketplace_fleet_imports": True}

        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(manager_user.token),
            json=body,
        )
        assert response.status_code == 403

        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(admin_user.token),
            json=body,
        )
        assert response.status_code == 200
        assert response.json()["allow_marketplace_fleet_imports"] is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_null_templates_repo_without_reset_does_not_clear_existing_value(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        admin_user = await create_user(session=session, name="admin", global_role=GlobalRole.USER)
        project = await create_project(
            session=session,
            owner=admin_user,
            is_public=False,
            templates_repo="https://github.com/org/templates.git",
        )
        await add_project_member(
            session=session, project=project, user=admin_user, project_role=ProjectRole.ADMIN
        )

        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(admin_user.token),
            json={"templates_repo": None},
        )
        assert response.status_code == 200
        assert response.json()["templates_repo"] == "https://github.com/org/templates.git"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_normalizes_empty_templates_repo_to_null(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        admin_user = await create_user(session=session, name="admin", global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=admin_user, is_public=False)
        await add_project_member(
            session=session, project=project, user=admin_user, project_role=ProjectRole.ADMIN
        )

        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(admin_user.token),
            json={"templates_repo": "   "},
        )
        assert response.status_code == 200
        assert response.json().get("templates_repo") is None

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_trims_templates_repo_url(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        admin_user = await create_user(session=session, name="admin", global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=admin_user, is_public=False)
        await add_project_member(
            session=session, project=project, user=admin_user, project_role=ProjectRole.ADMIN
        )

        with patch(
            "dstack._internal.server.services.projects.templates_service.validate_templates_repo_access"
        ):
            response = await client.post(
                f"/api/projects/{project.name}/update",
                headers=get_auth_headers(admin_user.token),
                json={"templates_repo": "  https://github.com/org/templates.git  "},
            )
        assert response.status_code == 200
        assert response.json()["templates_repo"] == "https://github.com/org/templates.git"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_rejects_unreachable_templates_repo(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        admin_user = await create_user(session=session, name="admin", global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=admin_user, is_public=False)
        await add_project_member(
            session=session, project=project, user=admin_user, project_role=ProjectRole.ADMIN
        )

        with patch(
            "dstack._internal.server.services.projects.templates_service.validate_templates_repo_access",
            side_effect=ValueError(
                "Cannot access templates repo: https://github.com/dstackai/dstack-sky-templates11"
            ),
        ):
            response = await client.post(
                f"/api/projects/{project.name}/update",
                headers=get_auth_headers(admin_user.token),
                json={"templates_repo": "https://github.com/dstackai/dstack-sky-templates11"},
            )

        assert response.status_code == 400
        assert response.json() == {
            "detail": [
                {
                    "code": "error",
                    "msg": "Cannot access templates repo: https://github.com/dstackai/dstack-sky-templates11",
                }
            ]
        }


class TestUpdateProjectOwner:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_global_admin_can_change_owner(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        global_admin = await create_user(
            session=session, name="admin", global_role=GlobalRole.ADMIN
        )
        owner = await create_user(session=session, name="owner", global_role=GlobalRole.USER)
        new_owner = await create_user(
            session=session, name="new_owner", global_role=GlobalRole.USER
        )
        project = await create_project(session=session, owner=owner)
        for user in [owner, new_owner]:
            await add_project_member(
                session=session, project=project, user=user, project_role=ProjectRole.ADMIN
            )

        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(global_admin.token),
            json={"owner": new_owner.name},
        )

        assert response.status_code == 200
        assert response.json()["owner"]["username"] == new_owner.name
        await session.refresh(project)
        assert project.owner_id == new_owner.id

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_project_admin_cannot_change_owner(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        owner = await create_user(session=session, name="owner", global_role=GlobalRole.USER)
        new_owner = await create_user(
            session=session, name="new_owner", global_role=GlobalRole.USER
        )
        project = await create_project(session=session, owner=owner)
        for user in [owner, new_owner]:
            await add_project_member(
                session=session, project=project, user=user, project_role=ProjectRole.ADMIN
            )

        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(owner.token),
            json={"owner": new_owner.name},
        )

        assert response.status_code == 403
        await session.refresh(project)
        assert project.owner_id == owner.id

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_new_owner_must_be_project_admin(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        global_admin = await create_user(
            session=session, name="admin", global_role=GlobalRole.ADMIN
        )
        owner = await create_user(session=session, name="owner", global_role=GlobalRole.USER)
        manager = await create_user(session=session, name="manager", global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=owner)
        await add_project_member(
            session=session, project=project, user=owner, project_role=ProjectRole.ADMIN
        )
        await add_project_member(
            session=session, project=project, user=manager, project_role=ProjectRole.MANAGER
        )

        response = await client.post(
            f"/api/projects/{project.name}/update",
            headers=get_auth_headers(global_admin.token),
            json={"owner": manager.name},
        )

        assert response.status_code == 400
        await session.refresh(project)
        assert project.owner_id == owner.id
