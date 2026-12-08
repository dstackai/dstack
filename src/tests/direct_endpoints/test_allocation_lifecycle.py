"""Direct-Origin allocate / bind / release unit tests (mocked DB)."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dstack._internal.core.models.direct_endpoints import DirectEndpointState
from dstack._internal.server.services.direct_endpoints.allocation import generate_direct_hostname
from dstack._internal.server.services.direct_endpoints.errors import (
    DirectGenerationMismatch,
    DirectOriginsDisabled,
    DirectOriginsRequirePostgres,
)
from dstack._internal.server.services.direct_endpoints.lifecycle import serialize_direct_endpoint
from dstack._internal.utils.common import get_current_datetime


def test_generate_direct_hostname_opaque():
    h = generate_direct_hostname("winsli.com")
    assert h.startswith("ep-")
    assert h.endswith(".winsli.com")


def test_generate_direct_hostname_label():
    assert generate_direct_hostname("winsli.com", "api-1") == "api-1.winsli.com"


def _ep(**kwargs):
    now = get_current_datetime()
    ep = MagicMock()
    ep.id = kwargs.get("id", uuid.uuid4())
    ep.hostname = kwargs.get("hostname", "ep-abc.winsli.com")
    ep.state = kwargs.get("state", DirectEndpointState.RESERVED.value)
    ep.generation = kwargs.get("generation", 1)
    ep.route_revision = kwargs.get("route_revision", 0)
    ep.deployment_session_id = None
    ep.owner_run_id = None
    ep.owner_job_id = None
    ep.owner_replica_num = None
    ep.machine_id = None
    ep.origin_ip = None
    ep.private_http_target = None
    ep.auth_policy = "application"
    ep.created_at = now
    ep.updated_at = now
    ep.last_error = None
    return ep


def test_serialize_direct_endpoint():
    ep = serialize_direct_endpoint(_ep(), "proj")
    assert ep.url.startswith("https://")
    assert ep.state == DirectEndpointState.RESERVED


@pytest.mark.asyncio
async def test_allocate_rejects_sqlite():
    from dstack._internal.server.services.direct_endpoints.allocation import (
        allocate_direct_endpoint,
    )

    session = AsyncMock()
    project = MagicMock()
    project.id = uuid.uuid4()
    with patch(
        "dstack._internal.server.services.direct_endpoints.allocation.settings"
    ) as settings_mock, patch(
        "dstack._internal.server.services.direct_endpoints.allocation.is_db_sqlite",
        return_value=True,
    ):
        settings_mock.DIRECT_ORIGINS_ENABLED = True
        settings_mock.DIRECT_ORIGIN_DOMAIN = "winsli.com"
        with pytest.raises(DirectOriginsRequirePostgres):
            await allocate_direct_endpoint(session, project)


@pytest.mark.asyncio
async def test_allocate_rejects_when_disabled():
    from dstack._internal.server.services.direct_endpoints.allocation import (
        allocate_direct_endpoint,
    )

    session = AsyncMock()
    project = MagicMock()
    project.id = uuid.uuid4()
    with patch(
        "dstack._internal.server.services.direct_endpoints.allocation.settings"
    ) as settings_mock, patch(
        "dstack._internal.server.services.direct_endpoints.allocation.is_db_sqlite",
        return_value=False,
    ):
        settings_mock.DIRECT_ORIGINS_ENABLED = False
        with pytest.raises(DirectOriginsDisabled):
            await allocate_direct_endpoint(session, project)


@pytest.mark.asyncio
async def test_bind_generation_mismatch():
    from dstack._internal.server.services.direct_endpoints.lifecycle import bind_direct_endpoint

    session = AsyncMock()
    project = MagicMock()
    project.id = uuid.uuid4()
    ep = _ep(generation=5)
    result = MagicMock()
    result.scalar_one_or_none.return_value = ep
    session.execute = AsyncMock(return_value=result)
    session.get = AsyncMock(return_value=None)

    with patch(
        "dstack._internal.server.services.direct_endpoints.lifecycle.settings"
    ) as settings_mock, patch(
        "dstack._internal.server.services.direct_endpoints.lifecycle.is_db_sqlite",
        return_value=False,
    ):
        settings_mock.DIRECT_ORIGINS_ENABLED = True
        with pytest.raises(DirectGenerationMismatch):
            await bind_direct_endpoint(
                session,
                project,
                endpoint_id=ep.id,
                expected_generation=4,
                private_http_target="127.0.0.1:8000",
                machine_id="m1",
                origin_ip="1.2.3.4",
            )


@pytest.mark.asyncio
async def test_activation_host_before_dns_order():
    from dstack._internal.server.services.direct_endpoints.activation import activate_bound_endpoint

    session = AsyncMock()
    project = MagicMock()
    project.id = uuid.uuid4()
    ep = _ep(state=DirectEndpointState.BINDING.value, generation=1, route_revision=1)
    ep.hostname = "ep-test.winsli.com"
    ep.private_http_target = "10.0.0.2:8080"
    ep.origin_ip = "203.0.113.10"
    ep.readiness_path = "/healthz"
    ep.project_id = project.id

    result = MagicMock()
    result.scalar_one_or_none.return_value = ep
    session.execute = AsyncMock(return_value=result)

    route = MagicMock()
    route.generation = 1
    route.route_revision = 1
    dns_row = None

    async def get_side(model, key):
        name = getattr(model, "__name__", str(model))
        if "HostRoute" in name:
            return route
        if "Dns" in name:
            return dns_row
        return None

    session.get = AsyncMock(side_effect=get_side)
    session.flush = AsyncMock()
    session.add = MagicMock()

    calls = []

    class FakeAgent:
        async def upsert_http_route(self, **kwargs):
            calls.append(("route", kwargs))
            return {
                "ok": True,
                "generation": kwargs["generation"],
                "route_revision": kwargs["route_revision"],
                "agent_boot_id": "boot-1",
            }

    class FakeDns:
        async def upsert_a_record(self, **kwargs):
            calls.append(("dns", kwargs))
            return "cf-rec-1"

    with patch(
        "dstack._internal.server.services.direct_endpoints.activation.check_public_https",
        new=AsyncMock(return_value=(True, 200, None)),
    ), patch(
        "dstack._internal.server.services.direct_endpoints.activation.record_audit",
        new=AsyncMock(),
    ), patch(
        "dstack._internal.server.services.direct_endpoints.activation.settings"
    ) as settings_mock:
        settings_mock.DIRECT_ORIGIN_HOST_AGENT_BASE_URL = "http://127.0.0.1:7420"
        settings_mock.DIRECT_ORIGIN_CF_ZONE_ID = "zone"
        await activate_bound_endpoint(
            session,
            project,
            ep.id,
            agent_client=FakeAgent(),
            dns_client=FakeDns(),
        )

    assert [c[0] for c in calls] == ["route", "dns"]
    assert ep.state == DirectEndpointState.ACTIVE.value
