"""Converge desired DNS + host routes for Direct-Origin endpoints."""

from __future__ import annotations

import logging
from typing import Optional
from uuid import UUID

from sqlalchemy import select

from dstack._internal.core.models.direct_endpoints import DirectEndpointState
from dstack._internal.server import settings
from dstack._internal.server.db import get_session_ctx, is_db_postgres
from dstack._internal.server.models import (
    DirectEndpointDnsModel,
    DirectEndpointHostRouteModel,
    DirectEndpointModel,
    ProjectModel,
)
from dstack._internal.server.services.direct_endpoints.activation import (
    activate_bound_endpoint,
    teardown_endpoint_infra,
)
from dstack._internal.server.services.direct_endpoints.lifecycle import finalize_quarantine
from dstack._internal.utils.common import get_current_datetime

logger = logging.getLogger(__name__)


async def reconcile_direct_endpoint_routes(
    endpoint_id: Optional[UUID] = None,
) -> int:
    if not settings.DIRECT_ORIGINS_ENABLED or not is_db_postgres():
        return 0
    count = 0
    async with get_session_ctx() as session:
        q = select(DirectEndpointModel).where(
            DirectEndpointModel.state.in_(
                [
                    DirectEndpointState.BINDING.value,
                    DirectEndpointState.VERIFYING.value,
                    DirectEndpointState.ACTIVE.value,
                    DirectEndpointState.RECOVERING.value,
                    DirectEndpointState.DRAINING.value,
                ]
            )
        )
        if endpoint_id is not None:
            q = q.where(DirectEndpointModel.id == endpoint_id)
        result = await session.execute(q.limit(50))
        endpoints = list(result.scalars().all())

    for ep in endpoints:
        try:
            if ep.state == DirectEndpointState.DRAINING.value:
                dns = None
                async with get_session_ctx() as session:
                    dns = await session.get(DirectEndpointDnsModel, ep.id)
                    record_id = dns.cloudflare_record_id if dns else None
                    hostname = ep.hostname
                    generation = ep.generation
                    route_revision = ep.route_revision
                    eid = ep.id
                await teardown_endpoint_infra(
                    hostname=hostname,
                    origin_record_id=record_id,
                    generation=generation,
                    route_revision=route_revision,
                )
                async with get_session_ctx() as session:
                    row = await session.get(DirectEndpointModel, eid)
                    if row is not None:
                        finalize_quarantine(row)
                        await session.commit()
                count += 1
                continue

            if ep.state in (
                DirectEndpointState.BINDING.value,
                DirectEndpointState.VERIFYING.value,
                DirectEndpointState.RECOVERING.value,
            ):
                async with get_session_ctx() as session:
                    project = await session.get(ProjectModel, ep.project_id)
                    if project is None:
                        continue
                    await activate_bound_endpoint(session, project, ep.id)
                    await session.commit()
                count += 1
                continue

            # ACTIVE: ensure route ACK present
            async with get_session_ctx() as session:
                route = await session.get(DirectEndpointHostRouteModel, ep.id)
                if route is not None and route.desired_state == "upsert" and route.observed_state != "present":
                    project = await session.get(ProjectModel, ep.project_id)
                    if project is not None:
                        await activate_bound_endpoint(session, project, ep.id)
                        await session.commit()
                        count += 1
        except Exception:
            logger.exception("Reconcile failed for direct endpoint %s", ep.id)
    return count


async def process_direct_endpoint_quarantines() -> int:
    if not settings.DIRECT_ORIGINS_ENABLED or not is_db_postgres():
        return 0
    now = get_current_datetime()
    cleared = 0
    async with get_session_ctx() as session:
        result = await session.execute(
            select(DirectEndpointModel)
            .where(DirectEndpointModel.state == DirectEndpointState.QUARANTINED.value)
            .limit(100)
        )
        for ep in result.scalars().all():
            if ep.quarantine_until is None or ep.quarantine_until <= now:
                ep.state = DirectEndpointState.AVAILABLE.value
                ep.quarantine_until = None
                ep.updated_at = now
                cleared += 1
        await session.commit()
    return cleared
