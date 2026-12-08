"""Recovery never releases; threshold → RECOVERING."""

import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from dstack._internal.core.models.direct_endpoints import DirectEndpointState


@pytest.mark.asyncio
async def test_mark_recovering_preserves_ownership():
    from dstack._internal.server.services.direct_endpoints.recovery import mark_recovering_if_needed

    ep = MagicMock()
    ep.id = uuid.uuid4()
    ep.project_id = uuid.uuid4()
    ep.state = DirectEndpointState.ACTIVE.value
    ep.hostname = "ep-x.winsli.com"
    ep.owner_run_id = uuid.uuid4()

    session = AsyncMock()
    session.get = AsyncMock(return_value=ep)
    session.commit = AsyncMock()

    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=None)

    with patch(
        "dstack._internal.server.services.direct_endpoints.recovery.settings"
    ) as settings_mock, patch(
        "dstack._internal.server.services.direct_endpoints.recovery.is_db_postgres",
        return_value=True,
    ), patch(
        "dstack._internal.server.services.direct_endpoints.recovery.get_session_ctx",
        return_value=ctx,
    ), patch(
        "dstack._internal.server.services.direct_endpoints.recovery.record_audit",
        new=AsyncMock(),
    ):
        settings_mock.DIRECT_ORIGINS_ENABLED = True
        settings_mock.DIRECT_ORIGIN_HEALTH_FAILURE_THRESHOLD = 3
        ok = await mark_recovering_if_needed(ep.id, consecutive_failures=3)

    assert ok is True
    assert ep.state == DirectEndpointState.RECOVERING.value
    assert ep.owner_run_id is not None  # ownership preserved
