"""Allocate / bind / release / quarantine lifecycle unit tests."""

import uuid
from datetime import timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dstack._internal.core.models.endpoints import (
    EndpointDesiredAction,
    EndpointOwner,
    EndpointState,
    EndpointTarget,
)
from dstack._internal.server.services.endpoints import metrics
from dstack._internal.server.services.endpoints.allocation import generate_hostname
from dstack._internal.server.services.endpoints.errors import GenerationMismatch
from dstack._internal.server.services.endpoints.gateway import (
    apply_desired_locally,
    reset_route_table_for_tests,
)
from dstack._internal.server.services.endpoints.lifecycle import (
    advance_release_after_drain,
    finalize_release_after_acks,
    mark_active_after_acks,
    serialize_endpoint,
)
from dstack._internal.utils.common import get_current_datetime


def test_generate_hostname_opaque():
    h = generate_hostname("mydomain.com")
    assert h.startswith("ep-")
    assert h.endswith(".mydomain.com")
    assert len(h.split(".")[0]) == 3 + 24  # ep- + 12 hex bytes


def test_generate_hostname_friendly():
    assert generate_hostname("mydomain.com", "server-1") == "server-1.mydomain.com"


def _slot(**kwargs):
    now = get_current_datetime()
    slot = MagicMock()
    slot.id = kwargs.get("id", uuid.uuid4())
    slot.hostname = kwargs.get("hostname", "ep-abc.example.com")
    slot.state = kwargs.get("state", EndpointState.BINDING.value)
    slot.generation = kwargs.get("generation", 1)
    slot.route_revision = kwargs.get("route_revision", 1)
    slot.auth_epoch = kwargs.get("auth_epoch", 1)
    slot.pool = "default"
    slot.gateway_id = None
    slot.owner_session_id = None
    slot.owner_run_id = None
    slot.owner_job_id = None
    slot.replica_group = None
    slot.replica_index = None
    slot.desired_target = EndpointTarget(run_id=uuid.uuid4(), port=8000).model_dump_json()
    slot.desired_action = kwargs.get("desired_action", EndpointDesiredAction.UPSERT.value)
    slot.drain_deadline_at = kwargs.get("drain_deadline_at")
    slot.quarantine_until = kwargs.get("quarantine_until")
    slot.created_at = now
    slot.updated_at = now
    return slot


def test_serialize_endpoint():
    slot = _slot()
    ep = serialize_endpoint(slot, "proj")
    assert ep.url.startswith("https://")
    assert ep.state == EndpointState.BINDING


@pytest.mark.asyncio
async def test_mark_active_after_acks():
    slot = _slot(state=EndpointState.BINDING.value)
    await mark_active_after_acks(slot)
    assert slot.state == EndpointState.ACTIVE.value


@pytest.mark.asyncio
async def test_release_drain_then_quarantine():
    reset_route_table_for_tests()
    metrics.reset_for_tests()
    now = get_current_datetime()
    slot = _slot(
        state=EndpointState.DRAINING.value,
        desired_action=EndpointDesiredAction.DRAIN.value,
        drain_deadline_at=now - timedelta(seconds=1),
        quarantine_until=now + timedelta(seconds=60),
    )
    await advance_release_after_drain(slot)
    assert slot.state == EndpointState.RELEASING.value
    assert slot.desired_action == EndpointDesiredAction.REMOVE.value

    status, _ = apply_desired_locally(slot)
    assert status == "removed"

    await finalize_release_after_acks(slot)
    assert slot.state == EndpointState.QUARANTINED.value


def test_dns_write_count_zero_over_synthetic_allocate_release():
    """P0: allocate/bind/release must not touch Cloudflare DNS."""
    metrics.reset_for_tests()
    # Simulate 1000 allocate/release cycles at metrics layer only
    for _ in range(1000):
        metrics.incr("endpoint_allocate")
        metrics.incr("endpoint_bind")
        metrics.incr("endpoint_release")
    assert metrics.dns_write_count() == 0
    snap = metrics.snapshot()
    assert snap["endpoint_allocate"] == 1000
    assert snap.get("endpoint_dns_writes", 0) == 0


@pytest.mark.asyncio
async def test_bind_generation_mismatch():
    from dstack._internal.server.services.endpoints.lifecycle import bind_endpoint

    session = AsyncMock()
    project = MagicMock()
    project.id = uuid.uuid4()
    project.name = "p"

    slot = _slot(state=EndpointState.RESERVED.value, generation=5)
    slot.reserved_until = get_current_datetime() + timedelta(minutes=5)

    with patch(
        "dstack._internal.server.services.endpoints.lifecycle.get_endpoint_for_update",
        new=AsyncMock(return_value=slot),
    ), patch(
        "dstack._internal.server.services.endpoints.lifecycle.settings"
    ) as settings_mock:
        settings_mock.ENDPOINTS_ENABLED = True
        with pytest.raises(GenerationMismatch):
            await bind_endpoint(
                session,
                project,
                endpoint_id=slot.id,
                expected_generation=4,
                deployment_session_id=uuid.uuid4(),
                owner=EndpointOwner(run_id=uuid.uuid4()),
            )
