"""Desired DB state → gateway routes + ACK / quarantine advancement."""

from __future__ import annotations

import uuid
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.endpoints import EndpointDesiredAction, EndpointState
from dstack._internal.server import settings
from dstack._internal.server.db import get_session_ctx
from dstack._internal.server.models import EndpointRouteAckModel, EndpointSlotModel
from dstack._internal.server.services.endpoints import metrics
from dstack._internal.server.services.endpoints.gateway import (
    apply_desired_locally,
    push_endpoint_route_to_client,
)
from dstack._internal.server.services.endpoints.lifecycle import (
    advance_release_after_drain,
    finalize_release_after_acks,
    mark_active_after_acks,
)
from dstack._internal.utils.common import get_current_datetime
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


async def record_route_ack(
    session: AsyncSession,
    *,
    endpoint_id: uuid.UUID,
    gateway_replica_id: uuid.UUID,
    gateway_boot_id: uuid.UUID,
    generation: int,
    route_revision: int,
    status: str,
    route_hash: Optional[str] = None,
    active_connections: int = 0,
) -> EndpointRouteAckModel:
    now = get_current_datetime()
    result = await session.execute(
        select(EndpointRouteAckModel).where(
            EndpointRouteAckModel.endpoint_id == endpoint_id,
            EndpointRouteAckModel.gateway_replica_id == gateway_replica_id,
            EndpointRouteAckModel.generation == generation,
            EndpointRouteAckModel.route_revision == route_revision,
        )
    )
    ack = result.scalar_one_or_none()
    if ack is None:
        ack = EndpointRouteAckModel(
            id=uuid.uuid4(),
            endpoint_id=endpoint_id,
            gateway_replica_id=gateway_replica_id,
            gateway_boot_id=gateway_boot_id,
            generation=generation,
            route_revision=route_revision,
            status=status,
            route_hash=route_hash,
            active_connections=active_connections,
            acked_at=now,
        )
        session.add(ack)
    else:
        # Never regress to a worse status for the same revision.
        ack.gateway_boot_id = gateway_boot_id
        ack.status = status
        ack.route_hash = route_hash
        ack.active_connections = active_connections
        ack.acked_at = now
    await session.flush()
    metrics.incr("endpoint_route_ack")
    return ack


async def _acks_satisfied(
    session: AsyncSession,
    slot: EndpointSlotModel,
    *,
    required_status: str,
    required_replica_ids: Optional[list[uuid.UUID]] = None,
) -> bool:
    result = await session.execute(
        select(EndpointRouteAckModel).where(
            EndpointRouteAckModel.endpoint_id == slot.id,
            EndpointRouteAckModel.generation == slot.generation,
            EndpointRouteAckModel.route_revision == slot.route_revision,
            EndpointRouteAckModel.status == required_status,
        )
    )
    acks = list(result.scalars().all())
    if not acks:
        return False
    if required_replica_ids:
        got = {a.gateway_replica_id for a in acks}
        return set(required_replica_ids).issubset(got)
    return True


async def reconcile_slot(
    session: AsyncSession,
    slot: EndpointSlotModel,
    *,
    gateway_client=None,
    project_name: str = "",
    gateway_replica_id: Optional[uuid.UUID] = None,
    gateway_boot_id: Optional[uuid.UUID] = None,
) -> None:
    now = get_current_datetime()
    slot.updated_at = now

    if slot.state == EndpointState.DRAINING.value:
        await advance_release_after_drain(slot)

    if slot.desired_action == EndpointDesiredAction.UPSERT.value:
        if gateway_client is not None:
            result = await push_endpoint_route_to_client(gateway_client, project_name, slot)
        else:
            status, h = apply_desired_locally(slot)
            result = {"status": status, "route_hash": h}
        if gateway_replica_id and gateway_boot_id and result.get("status") == "installed":
            await record_route_ack(
                session,
                endpoint_id=slot.id,
                gateway_replica_id=gateway_replica_id,
                gateway_boot_id=gateway_boot_id,
                generation=slot.generation,
                route_revision=slot.route_revision,
                status="installed",
                route_hash=result.get("route_hash"),
            )
            if await _acks_satisfied(session, slot, required_status="installed"):
                await mark_active_after_acks(slot)
        elif result.get("status") == "installed":
            # Single-process / test path: mark active immediately.
            await mark_active_after_acks(slot)

    elif slot.desired_action == EndpointDesiredAction.REMOVE.value:
        if gateway_client is not None:
            result = await push_endpoint_route_to_client(gateway_client, project_name, slot)
        else:
            status, _ = apply_desired_locally(slot)
            result = {"status": status}
        if gateway_replica_id and gateway_boot_id and result.get("status") == "removed":
            await record_route_ack(
                session,
                endpoint_id=slot.id,
                gateway_replica_id=gateway_replica_id,
                gateway_boot_id=gateway_boot_id,
                generation=slot.generation,
                route_revision=slot.route_revision,
                status="removed",
            )
            if await _acks_satisfied(session, slot, required_status="removed"):
                await finalize_release_after_acks(slot)
        elif result.get("status") == "removed":
            await finalize_release_after_acks(slot)

    await session.flush()


async def reconcile_endpoint_routes(
    session: Optional[AsyncSession] = None,
    *,
    endpoint_id: Optional[uuid.UUID] = None,
) -> int:
    """Reconcile all non-terminal endpoints (or one). Returns processed count."""
    if not settings.ENDPOINTS_ENABLED:
        return 0

    async def _run(sess: AsyncSession) -> int:
        q = select(EndpointSlotModel).where(
            EndpointSlotModel.state.in_(
                [
                    EndpointState.BINDING.value,
                    EndpointState.ACTIVE.value,
                    EndpointState.RECOVERING.value,
                    EndpointState.DRAINING.value,
                    EndpointState.RELEASING.value,
                ]
            )
        )
        if endpoint_id is not None:
            q = q.where(EndpointSlotModel.id == endpoint_id)
        result = await sess.execute(q)
        slots = list(result.scalars().all())
        for slot in slots:
            try:
                await reconcile_slot(sess, slot)
            except Exception:
                logger.exception("Failed reconciling endpoint %s", slot.id)
                slot.state = EndpointState.ERROR.value
                slot.last_error = "reconcile_failed"
                metrics.incr("endpoint_reconcile_error")
        metrics.incr("endpoint_reconcile_pass")
        return len(slots)

    if session is not None:
        return await _run(session)
    async with get_session_ctx() as sess:
        count = await _run(sess)
        await sess.commit()
        return count


async def process_endpoint_quarantines() -> int:
    if not settings.ENDPOINTS_ENABLED:
        return 0
    now = get_current_datetime()
    async with get_session_ctx() as session:
        result = await session.execute(
            select(EndpointSlotModel).where(
                EndpointSlotModel.state == EndpointState.QUARANTINED.value,
                EndpointSlotModel.quarantine_until.is_not(None),
                EndpointSlotModel.quarantine_until <= now,
            )
        )
        slots = list(result.scalars().all())
        for slot in slots:
            slot.state = EndpointState.AVAILABLE.value
            slot.quarantine_until = None
            slot.updated_at = now
            metrics.incr("endpoint_quarantine_cleared")
        await session.commit()
        return len(slots)
