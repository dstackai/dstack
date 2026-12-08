"""Persist local/public health checks for Direct-Origin endpoints."""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from typing import Optional

from sqlalchemy import delete, select

from dstack._internal.core.models.direct_endpoints import DirectEndpointState
from dstack._internal.server import settings
from dstack._internal.server.db import get_session_ctx, is_db_postgres
from dstack._internal.server.models import (
    DirectEndpointHealthCurrentModel,
    DirectEndpointHealthHistoryModel,
    DirectEndpointModel,
)
from dstack._internal.server.services.direct_endpoints.health import (
    check_local_via_agent,
    check_public_https,
)
from dstack._internal.server.services.direct_endpoints.recovery import mark_recovering_if_needed
from dstack._internal.utils.common import get_current_datetime

logger = logging.getLogger(__name__)


async def _upsert_health(
    *,
    endpoint_id,
    generation: int,
    check_type: str,
    ok: bool,
    http_status: Optional[int],
    latency_ms: Optional[int],
    error: Optional[str],
) -> int:
    """Returns consecutive_failures after update."""
    now = get_current_datetime()
    async with get_session_ctx() as session:
        current = await session.get(
            DirectEndpointHealthCurrentModel, {"endpoint_id": endpoint_id, "check_type": check_type}
        )
        # Composite PK get may need tuple depending on SA version
        if current is None:
            result = await session.execute(
                select(DirectEndpointHealthCurrentModel).where(
                    DirectEndpointHealthCurrentModel.endpoint_id == endpoint_id,
                    DirectEndpointHealthCurrentModel.check_type == check_type,
                )
            )
            current = result.scalar_one_or_none()
        if current is None:
            current = DirectEndpointHealthCurrentModel(
                endpoint_id=endpoint_id,
                check_type=check_type,
                status="healthy" if ok else "unhealthy",
                consecutive_failures=0 if ok else 1,
                last_http_status=http_status,
                last_latency_ms=latency_ms,
                last_checked_at=now,
                last_healthy_at=now if ok else None,
            )
            session.add(current)
        else:
            if ok:
                current.status = "healthy"
                current.consecutive_failures = 0
                current.last_healthy_at = now
            else:
                current.status = "unhealthy"
                current.consecutive_failures = int(current.consecutive_failures) + 1
            current.last_http_status = http_status
            current.last_latency_ms = latency_ms
            current.last_checked_at = now

        session.add(
            DirectEndpointHealthHistoryModel(
                endpoint_id=endpoint_id,
                generation=generation,
                checked_at=now,
                check_type=check_type,
                status="healthy" if ok else "unhealthy",
                http_status=http_status,
                latency_ms=latency_ms,
                error_code=None if ok else "check_failed",
                error_message=error,
            )
        )
        failures = int(current.consecutive_failures)
        await session.commit()
        return failures


async def run_public_health_pass(limit: int = 50) -> int:
    if not settings.DIRECT_ORIGINS_ENABLED or not is_db_postgres():
        return 0
    checked = 0
    async with get_session_ctx() as session:
        result = await session.execute(
            select(DirectEndpointModel)
            .where(
                DirectEndpointModel.state.in_(
                    [
                        DirectEndpointState.ACTIVE.value,
                        DirectEndpointState.VERIFYING.value,
                        DirectEndpointState.RECOVERING.value,
                    ]
                )
            )
            .limit(limit)
        )
        endpoints = list(result.scalars().all())

    for ep in endpoints:
        started = time.monotonic()
        ok, status, err = await check_public_https(
            ep.hostname, path=ep.readiness_path or "/healthz"
        )
        latency = int((time.monotonic() - started) * 1000)
        failures = await _upsert_health(
            endpoint_id=ep.id,
            generation=ep.generation,
            check_type="public_https",
            ok=ok,
            http_status=status,
            latency_ms=latency,
            error=err,
        )
        if not ok:
            await mark_recovering_if_needed(ep.id, consecutive_failures=failures)
        checked += 1
    return checked


async def run_local_health_pass(limit: int = 50) -> int:
    if not settings.DIRECT_ORIGINS_ENABLED or not is_db_postgres():
        return 0
    checked = 0
    agent_url = settings.DIRECT_ORIGIN_HOST_AGENT_BASE_URL
    async with get_session_ctx() as session:
        result = await session.execute(
            select(DirectEndpointModel)
            .where(
                DirectEndpointModel.state.in_(
                    [
                        DirectEndpointState.ACTIVE.value,
                        DirectEndpointState.VERIFYING.value,
                        DirectEndpointState.RECOVERING.value,
                    ]
                )
            )
            .limit(limit)
        )
        endpoints = list(result.scalars().all())

    for ep in endpoints:
        ok, err = await check_local_via_agent(
            agent_url, ep.hostname, path=ep.readiness_path or "/healthz"
        )
        failures = await _upsert_health(
            endpoint_id=ep.id,
            generation=ep.generation,
            check_type="container_local",
            ok=ok,
            http_status=200 if ok else None,
            latency_ms=None,
            error=err,
        )
        if not ok:
            await mark_recovering_if_needed(ep.id, consecutive_failures=failures)
        checked += 1
    return checked


async def retain_health_history(days: int = 7) -> int:
    if not settings.DIRECT_ORIGINS_ENABLED or not is_db_postgres():
        return 0
    cutoff = get_current_datetime() - timedelta(days=days)
    async with get_session_ctx() as session:
        result = await session.execute(
            delete(DirectEndpointHealthHistoryModel).where(
                DirectEndpointHealthHistoryModel.checked_at < cutoff
            )
        )
        await session.commit()
        return int(result.rowcount or 0)
