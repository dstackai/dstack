"""Health-failure recovery: never release ownership; restart then redeploy."""

from __future__ import annotations

import logging
from typing import Optional
from uuid import UUID

from sqlalchemy import select

from dstack._internal.core.models.direct_endpoints import DirectEndpointState
from dstack._internal.server import settings
from dstack._internal.server.db import get_session_ctx, is_db_postgres
from dstack._internal.server.models import DirectEndpointModel
from dstack._internal.server.services.direct_endpoints import metrics
from dstack._internal.server.services.direct_endpoints.audit import record_audit
from dstack._internal.utils.common import get_current_datetime

logger = logging.getLogger(__name__)


async def mark_recovering_if_needed(
    endpoint_id: UUID,
    *,
    consecutive_failures: int,
    failure_threshold: Optional[int] = None,
) -> bool:
    """Transition ACTIVE -> RECOVERING when failures exceed threshold. Never releases."""
    threshold = failure_threshold or settings.DIRECT_ORIGIN_HEALTH_FAILURE_THRESHOLD
    if consecutive_failures < threshold:
        return False
    if not settings.DIRECT_ORIGINS_ENABLED or not is_db_postgres():
        return False
    async with get_session_ctx() as session:
        ep = await session.get(DirectEndpointModel, endpoint_id)
        if ep is None:
            return False
        if ep.state not in (
            DirectEndpointState.ACTIVE.value,
            DirectEndpointState.VERIFYING.value,
        ):
            return False
        ep.state = DirectEndpointState.RECOVERING.value
        ep.updated_at = get_current_datetime()
        ep.last_error = f"health failure threshold ({consecutive_failures})"
        await record_audit(
            session,
            project_id=ep.project_id,
            endpoint_id=ep.id,
            event_type="recovering",
            message=ep.last_error,
            details={"consecutive_failures": consecutive_failures},
        )
        await session.commit()
    metrics.incr("direct_origin_recovering")
    logger.warning("Direct endpoint %s entered RECOVERING (ownership preserved)", endpoint_id)
    return True


async def list_recovering_endpoints(limit: int = 50) -> list[DirectEndpointModel]:
    if not settings.DIRECT_ORIGINS_ENABLED or not is_db_postgres():
        return []
    async with get_session_ctx() as session:
        result = await session.execute(
            select(DirectEndpointModel)
            .where(DirectEndpointModel.state == DirectEndpointState.RECOVERING.value)
            .limit(limit)
        )
        return list(result.scalars().all())
