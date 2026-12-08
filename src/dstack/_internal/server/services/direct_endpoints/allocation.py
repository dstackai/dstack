"""Atomic Direct-Origin hostname allocation (PostgreSQL required)."""

from __future__ import annotations

import secrets
import uuid
from datetime import timedelta
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.direct_endpoints import (
    DirectEndpointAuthMode,
    DirectEndpointState,
)
from dstack._internal.server import settings
from dstack._internal.server.db import is_db_sqlite
from dstack._internal.server.models import DirectEndpointModel, ProjectModel
from dstack._internal.server.services.direct_endpoints.audit import record_audit
from dstack._internal.server.services.direct_endpoints.errors import (
    DirectDnsQuotaExceeded,
    DirectOriginsDisabled,
    DirectOriginsRequirePostgres,
)
from dstack._internal.utils.common import get_current_datetime


def generate_direct_hostname(domain: str, requested_label: Optional[str] = None) -> str:
    apex = domain.lstrip("*.")
    if requested_label:
        label = requested_label.strip(".").lower()
        return f"{label}.{apex}"
    return f"ep-{secrets.token_hex(12)}.{apex}"


def _require_enabled_postgres() -> None:
    if not settings.DIRECT_ORIGINS_ENABLED:
        raise DirectOriginsDisabled()
    if is_db_sqlite():
        raise DirectOriginsRequirePostgres()


async def _count_active_dns_usage(session: AsyncSession) -> int:
    result = await session.execute(
        select(func.count())
        .select_from(DirectEndpointModel)
        .where(
            DirectEndpointModel.state.notin_(
                [
                    DirectEndpointState.AVAILABLE.value,
                    DirectEndpointState.QUARANTINED.value,
                ]
            )
        )
    )
    return int(result.scalar_one())


async def allocate_direct_endpoint(
    session: AsyncSession,
    project: ProjectModel,
    *,
    deployment_session_id: Optional[uuid.UUID] = None,
    run_id: Optional[uuid.UUID] = None,
    replica_num: Optional[int] = None,
    domain: Optional[str] = None,
    machine_id: Optional[str] = None,
    requested_label: Optional[str] = None,
) -> DirectEndpointModel:
    _require_enabled_postgres()
    apex = domain or settings.DIRECT_ORIGIN_DOMAIN
    if not apex:
        raise DirectOriginsDisabled(
            "DSTACK_DIRECT_ORIGIN_DOMAIN (or request domain) is required"
        )

    usage = await _count_active_dns_usage(session)
    if usage >= settings.DIRECT_ORIGIN_DNS_SOFT_LIMIT:
        raise DirectDnsQuotaExceeded(
            f"Active Direct-Origin endpoints ({usage}) at soft limit "
            f"{settings.DIRECT_ORIGIN_DNS_SOFT_LIMIT}"
        )

    # Prefer reclaiming quarantined-past-due or available rows.
    now = get_current_datetime()
    result = await session.execute(
        select(DirectEndpointModel)
        .where(
            DirectEndpointModel.project_id == project.id,
            DirectEndpointModel.state.in_(
                [
                    DirectEndpointState.AVAILABLE.value,
                    DirectEndpointState.QUARANTINED.value,
                ]
            ),
        )
        .order_by(DirectEndpointModel.updated_at.asc())
        .limit(8)
        .with_for_update(skip_locked=True)
    )
    candidates = list(result.scalars().all())
    slot: Optional[DirectEndpointModel] = None
    for c in candidates:
        if c.state == DirectEndpointState.QUARANTINED.value:
            if c.quarantine_until and c.quarantine_until > now:
                continue
        slot = c
        break

    if slot is None:
        hostname = generate_direct_hostname(apex, requested_label)
        slot = DirectEndpointModel(
            project_id=project.id,
            hostname=hostname,
            state=DirectEndpointState.RESERVED.value,
            generation=1,
            route_revision=0,
            auth_policy=DirectEndpointAuthMode.APPLICATION.value,
        )
        session.add(slot)
    else:
        slot.generation = int(slot.generation) + 1
        slot.route_revision = 0
        slot.state = DirectEndpointState.RESERVED.value
        slot.hostname = slot.hostname  # preserve on reclaim
        if requested_label:
            slot.hostname = generate_direct_hostname(apex, requested_label)
        slot.quarantine_until = None
        slot.released_at = None
        slot.last_error = None

    slot.deployment_session_id = deployment_session_id or uuid.uuid4()
    slot.owner_run_id = run_id
    slot.owner_replica_num = replica_num
    slot.owner_kind = "replica"
    slot.machine_id = machine_id
    slot.assigned_at = now
    slot.updated_at = now
    # Hold reservation briefly
    slot.quarantine_until = now + timedelta(seconds=settings.DIRECT_ORIGIN_QUARANTINE_SECONDS)

    await record_audit(
        session,
        project_id=project.id,
        endpoint_id=None,
        event_type="allocate",
        message=f"Reserved {slot.hostname}",
        details={"generation": slot.generation, "run_id": str(run_id) if run_id else None},
    )
    await session.flush()
    await record_audit(
        session,
        project_id=project.id,
        endpoint_id=slot.id,
        event_type="allocate",
        message=f"Allocated {slot.hostname}",
        details={"generation": slot.generation},
    )
    return slot
