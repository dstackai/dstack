import logging
from datetime import datetime, timezone

import pytest
import time_machine
from httpx2 import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.users import GlobalRole, ProjectRole
from dstack._internal.server.models import SecretModel
from dstack._internal.server.services.permissions import DefaultPermissions
from dstack._internal.server.services.projects import add_project_member
from dstack._internal.server.testing.common import (
    create_project,
    create_secret,
    create_user,
    default_permissions_context,
    get_auth_headers,
    list_events,
)
from dstack._internal.utils.interpolator import VariablesInterpolator


class TestListSecrets:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_if_not_authorized(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/list",
            headers=get_auth_headers(user.token),
            json={},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_for_manager_by_default(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        manager = await create_user(session=session, name="manager", global_role=GlobalRole.USER)
        await add_project_member(
            session=session, project=project, user=manager, project_role=ProjectRole.MANAGER
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/list",
            headers=get_auth_headers(manager.token),
            json={},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_manager_can_list_when_allowed(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        manager = await create_user(session=session, name="manager", global_role=GlobalRole.USER)
        await add_project_member(
            session=session, project=project, user=manager, project_role=ProjectRole.MANAGER
        )
        with default_permissions_context(DefaultPermissions(allow_managers_manage_secrets=True)):
            response = await client.post(
                f"/api/project/{project.name}/secrets/list",
                headers=get_auth_headers(manager.token),
                json={},
            )
        assert response.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_lists_secrets(self, test_db, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        secret1 = await create_secret(
            session=session, project=project, name="secret1", value="123456"
        )
        secret2 = await create_secret(
            session=session, project=project, name="secret2", value="123456"
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/list",
            headers=get_auth_headers(user.token),
            json={},
        )
        assert response.status_code == 200
        assert response.json() == [
            {
                "id": str(secret2.id),
                "name": "secret2",
                "value": None,
            },
            {
                "id": str(secret1.id),
                "name": "secret1",
                "value": None,
            },
        ]


class TestGetSecret:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_if_not_authorized(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/get",
            headers=get_auth_headers(user.token),
            json={"name": "my_secret"},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_for_manager_by_default(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        manager = await create_user(session=session, name="manager", global_role=GlobalRole.USER)
        await add_project_member(
            session=session, project=project, user=manager, project_role=ProjectRole.MANAGER
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/get",
            headers=get_auth_headers(manager.token),
            json={"name": "my_secret"},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_manager_can_get_when_allowed(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        manager = await create_user(session=session, name="manager", global_role=GlobalRole.USER)
        await add_project_member(
            session=session, project=project, user=manager, project_role=ProjectRole.MANAGER
        )
        await create_secret(session=session, project=project, name="secret1", value="123456")
        with default_permissions_context(DefaultPermissions(allow_managers_manage_secrets=True)):
            response = await client.post(
                f"/api/project/{project.name}/secrets/get",
                headers=get_auth_headers(manager.token),
                json={"name": "secret1"},
            )
        assert response.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_secret_with_value(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        secret = await create_secret(
            session=session, project=project, name="secret1", value="123456"
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/get",
            headers=get_auth_headers(user.token),
            json={"name": "secret1"},
        )
        assert response.status_code == 200
        assert response.json() == {
            "id": str(secret.id),
            "name": "secret1",
            "value": "123456",
        }


class TestCreateOrUpdateSecret:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_if_not_authorized(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/create_or_update",
            headers=get_auth_headers(user.token),
            json={"name": "my_secret"},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_for_manager_by_default(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        manager = await create_user(session=session, name="manager", global_role=GlobalRole.USER)
        await add_project_member(
            session=session, project=project, user=manager, project_role=ProjectRole.MANAGER
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/create_or_update",
            headers=get_auth_headers(manager.token),
            json={"name": "my_secret", "value": "123456"},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_manager_can_create_when_allowed(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        manager = await create_user(session=session, name="manager", global_role=GlobalRole.USER)
        await add_project_member(
            session=session, project=project, user=manager, project_role=ProjectRole.MANAGER
        )
        with default_permissions_context(DefaultPermissions(allow_managers_manage_secrets=True)):
            response = await client.post(
                f"/api/project/{project.name}/secrets/create_or_update",
                headers=get_auth_headers(manager.token),
                json={"name": "secret1", "value": "123456"},
            )
        assert response.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_creates_secret(self, test_db, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/create_or_update",
            headers=get_auth_headers(user.token),
            json={"name": "secret1", "value": "123456"},
        )
        assert response.status_code == 200
        res = await session.execute(select(SecretModel))
        secret_model = res.scalar()
        assert secret_model is not None
        events = await list_events(session)
        assert len(events) == 1
        assert events[0].message == "Secret created"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite"], indirect=True)
    @pytest.mark.parametrize("name", ["_token", "HF_TOKEN_2", "a" * 200])
    async def test_accepts_referenceable_names(
        self, test_db, session: AsyncSession, client: AsyncClient, name: str
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/create_or_update",
            headers=get_auth_headers(user.token),
            json={"name": name, "value": "123456"},
        )
        assert response.status_code == 200
        interpolator = VariablesInterpolator({"secrets": {name: "123456"}})
        assert interpolator.interpolate(f"${{{{ secrets.{name} }}}}") == "123456"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_updates_secret(
        self,
        test_db,
        session: AsyncSession,
        client: AsyncClient,
        caplog: pytest.LogCaptureFixture,
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        with time_machine.travel(datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc), tick=False):
            secret = await create_secret(
                session=session, project=project, name="secret1", value="old_value"
            )
        with (
            time_machine.travel(datetime(2023, 1, 3, 3, 4, tzinfo=timezone.utc), tick=False),
            caplog.at_level(logging.INFO, logger="dstack._internal.server.services.events"),
        ):
            response = await client.post(
                f"/api/project/{project.name}/secrets/create_or_update",
                headers=get_auth_headers(user.token),
                json={"name": "secret1", "value": "new_value"},
            )
        assert response.status_code == 200
        await session.refresh(secret)
        assert secret.value.get_plaintext_or_error() == "new_value"
        assert secret.created_at == datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc)
        assert secret.updated_at == datetime(2023, 1, 3, 3, 4, tzinfo=timezone.utc)
        events = await list_events(session)
        assert len(events) == 1
        assert events[0].message == "Secret updated"
        assert "Secret created" not in caplog.text
        assert "Secret updated" in caplog.text

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_no_event_if_value_unchanged(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        with time_machine.travel(datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc), tick=False):
            secret = await create_secret(
                session=session, project=project, name="secret1", value="value"
            )
        with time_machine.travel(datetime(2023, 1, 3, 3, 4, tzinfo=timezone.utc), tick=False):
            response = await client.post(
                f"/api/project/{project.name}/secrets/create_or_update",
                headers=get_auth_headers(user.token),
                json={"name": "secret1", "value": "value"},
            )
        assert response.status_code == 200
        events = await list_events(session)
        assert len(events) == 0
        await session.refresh(secret)
        assert secret.updated_at == datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    @pytest.mark.parametrize(
        "name, value",
        [
            ("too_long_secret_value", "a" * 5001),
            ("", "empty_name"),
            ("@7&.", "wierd_name_chars"),
            ("hf-token", "dash_in_name"),
            ("1token", "leading_digit"),
            ("a" * 201, "too_long_name"),
        ],
    )
    async def test_rejects_bad_names_values(
        self,
        test_db,
        session: AsyncSession,
        client: AsyncClient,
        name: str,
        value,
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/create_or_update",
            headers=get_auth_headers(user.token),
            json={"name": name, "value": value},
        )
        assert response.status_code == 400
        res = await session.execute(select(SecretModel))
        secret_model = res.scalar()
        assert secret_model is None


class TestDeleteSecrets:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_if_not_authorized(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/delete",
            headers=get_auth_headers(user.token),
            json={"secrets_names": ["my_secret"]},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_for_manager_by_default(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        manager = await create_user(session=session, name="manager", global_role=GlobalRole.USER)
        await add_project_member(
            session=session, project=project, user=manager, project_role=ProjectRole.MANAGER
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/delete",
            headers=get_auth_headers(manager.token),
            json={"secrets_names": ["my_secret"]},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_manager_can_delete_when_allowed(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        manager = await create_user(session=session, name="manager", global_role=GlobalRole.USER)
        await add_project_member(
            session=session, project=project, user=manager, project_role=ProjectRole.MANAGER
        )
        await create_secret(session=session, project=project, name="secret1", value="123456")
        with default_permissions_context(DefaultPermissions(allow_managers_manage_secrets=True)):
            response = await client.post(
                f"/api/project/{project.name}/secrets/delete",
                headers=get_auth_headers(manager.token),
                json={"secrets_names": ["secret1"]},
            )
        assert response.status_code == 200

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_deletes_secrets(self, test_db, session: AsyncSession, client: AsyncClient):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        # Create two secrets
        await create_secret(session=session, project=project, name="secret1", value="123456")
        await create_secret(session=session, project=project, name="secret2", value="abcdef")

        # Verify both secrets exist
        res = await session.execute(
            select(SecretModel).where(SecretModel.project_id == project.id)
        )
        secrets = res.scalars().all()
        assert len(secrets) == 2

        # Delete one secret
        response = await client.post(
            f"/api/project/{project.name}/secrets/delete",
            headers=get_auth_headers(user.token),
            json={"secrets_names": ["secret1"]},
        )
        assert response.status_code == 200

        # Verify only one secret remains
        res = await session.execute(
            select(SecretModel).where(SecretModel.project_id == project.id)
        )
        secrets = res.scalars().all()
        assert len(secrets) == 1
        assert secrets[0].name == "secret2"

        # Verify event was emitted
        events = await list_events(session)
        assert len(events) == 1
        assert events[0].message == "Secret deleted"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_delete_nonexistent_secret_raises_error(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.ADMIN
        )
        response = await client.post(
            f"/api/project/{project.name}/secrets/delete",
            headers=get_auth_headers(user.token),
            json={"secrets_names": ["nonexistent_secret"]},
        )
        assert response.status_code == 400  # ResourceNotExistsError should return 404
