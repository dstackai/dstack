import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.errors import ServerClientError
from dstack._internal.core.models.exports import ExportedFleetPolicy
from dstack._internal.server.services.exports import set_exported_fleet_policy
from dstack._internal.server.testing.common import (
    create_export,
    create_fleet,
    create_project,
    create_user,
    get_fleet_spec,
    get_ssh_fleet_configuration,
)

pytestmark = [
    pytest.mark.asyncio,
    pytest.mark.usefixtures("test_db"),
    pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True),
]

MARKETPLACE_POLICY = ExportedFleetPolicy(marketplace=True)


@pytest.fixture(autouse=True)
def sshproxy_enabled(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("dstack._internal.server.settings.SSHPROXY_ENABLED", True)


class TestSetExportedFleetPolicy:
    async def test_sets_and_removes_policy(self, session: AsyncSession):
        project = await create_project(session)
        fleet = await create_fleet(
            session, project, spec=get_fleet_spec(get_ssh_fleet_configuration()), name="fleet"
        )
        export = await create_export(session, project, [], [fleet], name="export")

        await set_exported_fleet_policy(session, project, "export", "fleet", MARKETPLACE_POLICY)

        await session.refresh(export.exported_fleets[0])
        assert export.exported_fleets[0].marketplace

        await set_exported_fleet_policy(
            session, project, "export", "fleet", ExportedFleetPolicy(marketplace=False)
        )

        await session.refresh(export.exported_fleets[0])
        assert not export.exported_fleets[0].marketplace

    async def test_rejects_non_ssh_fleet(self, session: AsyncSession):
        project = await create_project(session)
        fleet = await create_fleet(session, project, name="fleet")
        await create_export(session, project, [], [fleet], name="export")

        with pytest.raises(ServerClientError, match="Only SSH fleets"):
            await set_exported_fleet_policy(
                session, project, "export", "fleet", MARKETPLACE_POLICY
            )

    async def test_requires_sshproxy(self, session: AsyncSession, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr("dstack._internal.server.settings.SSHPROXY_ENABLED", False)
        project = await create_project(session)
        fleet = await create_fleet(
            session, project, spec=get_fleet_spec(get_ssh_fleet_configuration()), name="fleet"
        )
        await create_export(session, project, [], [fleet], name="export")

        with pytest.raises(ServerClientError, match="only if the server uses the SSH proxy"):
            await set_exported_fleet_policy(
                session, project, "export", "fleet", MARKETPLACE_POLICY
            )

    @pytest.mark.parametrize("is_global", [False, True])
    async def test_rejects_export_with_importers(self, session: AsyncSession, is_global: bool):
        user = await create_user(session)
        project = await create_project(session, owner=user)
        importer = await create_project(session, name="importer", owner=user)
        fleet = await create_fleet(
            session, project, spec=get_fleet_spec(get_ssh_fleet_configuration()), name="fleet"
        )
        export = await create_export(
            session,
            project,
            [] if is_global else [importer],
            [fleet],
            is_global=is_global,
            name="export",
        )

        with pytest.raises(ServerClientError, match="already imported"):
            await set_exported_fleet_policy(
                session, project, "export", "fleet", MARKETPLACE_POLICY
            )

        await session.refresh(export.exported_fleets[0])
        assert not export.exported_fleets[0].marketplace
