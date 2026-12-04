"""Atomic endpoint slot allocation."""

from __future__ import annotations

import secrets
import uuid
from datetime import timedelta
from typing import Optional

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.endpoints import EndpointState
from dstack._internal.server import settings
from dstack._internal.server.models import EndpointSlotModel, ProjectModel
from dstack._internal.server.services.endpoints import metrics
from dstack._internal.server.services.endpoints.errors import (
    EndpointNotReusable,
    EndpointsDisabled,
)
from dstack._internal.utils.common import get_current_datetime
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


def generate_hostname(domain: str, requested_label: Optional[str] = None) -> str:
    if requested_label:
        label = requested_label.strip().lower().replace(" ", "-")
        return f"{label}.{domain}"
    return f"ep-{secrets.token_hex(12)}.{domain}"


def _require_enabled() -> None:
    if not settings.ENDPOINTS_ENABLED:
        raise EndpointsDisabled()


def _endpoint_domain() -> str:
    domain = settings.ENDPOINT_DOMAIN
    if not domain:
        raise EndpointNotReusable(
            "DSTACK_ENDPOINT_DOMAIN is required when Endpoint Controller is enabled"
        )
    return domain.lstrip("*.")


async def create_endpoint_slot(
    session: AsyncSession,
    project: ProjectModel,
    *,
    pool: str = "default",
    gateway_id: Optional[uuid.UUID] = None,
    requested_label: Optional[str] = None,
) -> EndpointSlotModel:
    """Create a new AVAILABLE slot (pool expansion)."""
    _require_enabled()
    domain = _endpoint_domain()
    hostname = generate_hostname(domain, requested_label)
    now = get_current_datetime()
    slot = EndpointSlotModel(
        id=uuid.uuid4(),
        project_id=project.id,
        gateway_id=gateway_id,
        hostname=hostname,
        pool=pool,
        state=EndpointState.AVAILABLE.value,
        generation=0,
        route_revision=0,
        auth_epoch=0,
        desired_action="remove",
        created_at=now,
        updated_at=now,
    )
    session.add(slot)
    await session.flush()
    metrics.incr("endpoint_slots_created")
    return slot


async def allocate_endpoint(
    session: AsyncSession,
    project: ProjectModel,
    *,
    pool: str = "default",
    gateway_id: Optional[uuid.UUID] = None,
    requested_label: Optional[str] = None,
    create_if_empty: bool = True,
) -> EndpointSlotModel:
    """
    Atomically reserve an AVAILABLE (or expired quarantine) slot.

    Uses FOR UPDATE SKIP LOCKED when the dialect supports it; falls back to
    an optimistic claim otherwise (SQLite tests).
    """
    _require_enabled()
    now = get_current_datetime()
    reserved_until = now + timedelta(seconds=settings.ENDPOINT_RESERVATION_SECONDS)

    # Promote expired quarantines first.
    await session.execute(
        update(EndpointSlotModel)
        .where(
            EndpointSlotModel.project_id == project.id,
            EndpointSlotModel.state == EndpointState.QUARANTINED.value,
            EndpointSlotModel.quarantine_until.is_not(None),
            EndpointSlotModel.quarantine_until <= now,
        )
        .values(
            state=EndpointState.AVAILABLE.value,
            quarantine_until=None,
            updated_at=now,
        )
    )

    dialect = session.bind.dialect.name if session.bind is not None else ""
    slot: Optional[EndpointSlotModel] = None

    if dialect == "postgresql":
        # Native SKIP LOCKED reservation.
        result = await session.execute(
            text(
                """
                WITH candidate AS (
                    SELECT id FROM endpoint_slots
                    WHERE project_id = :project_id
                      AND pool = :pool
                      AND state = 'available'
                    ORDER BY updated_at ASC
                    FOR UPDATE SKIP LOCKED
                    LIMIT 1
                )
                UPDATE endpoint_slots
                SET state = 'reserved',
                    reserved_until = :reserved_until,
                    updated_at = :now
                WHERE id = (SELECT id FROM candidate)
                RETURNING id
                """
            ),
            {
                "project_id": str(project.id),
                "pool": pool,
                "reserved_until": reserved_until.replace(tzinfo=None),
                "now": now.replace(tzinfo=None),
            },
        )
        row = result.first()
        if row is not None:
            slot = await session.get(EndpointSlotModel, row[0])
    else:
        result = await session.execute(
            select(EndpointSlotModel)
            .where(
                EndpointSlotModel.project_id == project.id,
                EndpointSlotModel.pool == pool,
                EndpointSlotModel.state == EndpointState.AVAILABLE.value,
            )
            .order_by(EndpointSlotModel.updated_at.asc())
            .limit(1)
            .with_for_update()
        )
        slot = result.scalar_one_or_none()
        if slot is not None:
            slot.state = EndpointState.RESERVED.value
            slot.reserved_until = reserved_until
            slot.updated_at = now

    if slot is None and create_if_empty:
        slot = await create_endpoint_slot(
            session,
            project,
            pool=pool,
            gateway_id=gateway_id,
            requested_label=requested_label,
        )
        slot.state = EndpointState.RESERVED.value
        slot.reserved_until = reserved_until
        slot.gateway_id = gateway_id
        slot.updated_at = now
    elif slot is None:
        raise EndpointNotReusable("No available endpoints in pool")
    else:
        if gateway_id is not None:
            slot.gateway_id = gateway_id
        if requested_label:
            # Friendly label only applies when creating; ignore on reuse.
            pass

    metrics.incr("endpoint_allocate")
    logger.info(
        "Allocated endpoint %s (%s) for project %s",
        slot.hostname,
        slot.id,
        project.name,
    )
    return slot
