"""Direct-Origin bind / release / serialize."""

from __future__ import annotations

import uuid
from datetime import timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.direct_endpoints import (
    DirectEndpoint,
    DirectEndpointAuthMode,
    DirectEndpointHttpInfo,
    DirectEndpointMachineInfo,
    DirectEndpointState,
)
from dstack._internal.server import settings
from dstack._internal.server.db import is_db_sqlite
from dstack._internal.server.models import (
    DirectEndpointBindingHistoryModel,
    DirectEndpointDnsModel,
    DirectEndpointHostRouteModel,
    DirectEndpointModel,
    DirectOriginMachineModel,
    ProjectModel,
)
from dstack._internal.server.services.direct_endpoints.audit import record_audit
from dstack._internal.server.services.direct_endpoints.errors import (
    DirectEndpointNotFound,
    DirectGenerationMismatch,
    DirectOriginsDisabled,
    DirectOriginsRequirePostgres,
)
from dstack._internal.utils.common import get_current_datetime


def _require_enabled_postgres() -> None:
    if not settings.DIRECT_ORIGINS_ENABLED:
        raise DirectOriginsDisabled()
    if is_db_sqlite():
        raise DirectOriginsRequirePostgres()


def serialize_direct_endpoint(ep: DirectEndpointModel, project_name: str) -> DirectEndpoint:
    machine = None
    if ep.machine_id or ep.origin_ip:
        machine = DirectEndpointMachineInfo(
            id=ep.machine_id or "",
            public_ip=ep.origin_ip,
        )
    http = None
    if ep.private_http_target:
        http = DirectEndpointHttpInfo(
            origin_port=443,
            private_target=ep.private_http_target,
        )
    return DirectEndpoint(
        id=ep.id,
        project_name=project_name,
        hostname=ep.hostname,
        url=f"https://{ep.hostname}",
        state=DirectEndpointState(ep.state),
        generation=ep.generation,
        route_revision=ep.route_revision,
        deployment_session_id=ep.deployment_session_id,
        owner_run_id=ep.owner_run_id,
        owner_job_id=ep.owner_job_id,
        replica_index=ep.owner_replica_num,
        machine=machine,
        http=http,
        auth_policy=DirectEndpointAuthMode(ep.auth_policy or "application"),
        created_at=ep.created_at,
        updated_at=ep.updated_at,
        last_error=ep.last_error,
    )


async def get_direct_endpoint(
    session: AsyncSession,
    project: ProjectModel,
    *,
    endpoint_id: Optional[uuid.UUID] = None,
    hostname: Optional[str] = None,
) -> DirectEndpointModel:
    _require_enabled_postgres()
    q = select(DirectEndpointModel).where(DirectEndpointModel.project_id == project.id)
    if endpoint_id is not None:
        q = q.where(DirectEndpointModel.id == endpoint_id)
    elif hostname is not None:
        q = q.where(DirectEndpointModel.hostname == hostname)
    else:
        raise DirectEndpointNotFound("endpoint_id or hostname required")
    result = await session.execute(q)
    ep = result.scalar_one_or_none()
    if ep is None:
        raise DirectEndpointNotFound()
    return ep


async def bind_direct_endpoint(
    session: AsyncSession,
    project: ProjectModel,
    *,
    endpoint_id: uuid.UUID,
    expected_generation: int,
    private_http_target: str,
    machine_id: str,
    origin_ip: str,
    owner_run_id: Optional[uuid.UUID] = None,
    owner_job_id: Optional[uuid.UUID] = None,
    replica_index: Optional[int] = None,
    readiness_path: str = "/healthz",
) -> DirectEndpointModel:
    _require_enabled_postgres()
    result = await session.execute(
        select(DirectEndpointModel)
        .where(
            DirectEndpointModel.id == endpoint_id,
            DirectEndpointModel.project_id == project.id,
        )
        .with_for_update()
    )
    ep = result.scalar_one_or_none()
    if ep is None:
        raise DirectEndpointNotFound()
    if ep.generation != expected_generation:
        raise DirectGenerationMismatch()

    # Ensure machine inventory row exists BEFORE setting endpoint.machine_id FK.
    machine = await session.get(DirectOriginMachineModel, machine_id)
    if machine is None:
        machine = DirectOriginMachineModel(
            machine_id=machine_id,
            provider="unknown",
            public_ipv4=origin_ip,
            ingress_type="caddy",
            direct_origin_capable=True,
            capabilities_json="{}",
        )
        session.add(machine)
        await session.flush()  # insert parent before FK update on direct_endpoints
    else:
        machine.public_ipv4 = origin_ip or machine.public_ipv4
        machine.direct_origin_capable = True
        machine.updated_at = get_current_datetime()
        await session.flush()

    ep.state = DirectEndpointState.BINDING.value
    ep.machine_id = machine_id
    ep.origin_ip = origin_ip
    ep.private_http_target = private_http_target
    ep.owner_run_id = owner_run_id or ep.owner_run_id
    ep.owner_job_id = owner_job_id
    ep.owner_replica_num = replica_index
    ep.readiness_path = readiness_path
    ep.route_revision = int(ep.route_revision) + 1
    ep.updated_at = get_current_datetime()
    ep.quarantine_until = None

    route = await session.get(DirectEndpointHostRouteModel, ep.id)
    if route is None:
        route = DirectEndpointHostRouteModel(
            endpoint_id=ep.id,
            machine_id=machine_id,
            hostname=ep.hostname,
            private_target=private_http_target,
            generation=ep.generation,
            route_revision=ep.route_revision,
            desired_state="upsert",
        )
        session.add(route)
    else:
        route.machine_id = machine_id
        route.hostname = ep.hostname
        route.private_target = private_http_target
        route.generation = ep.generation
        route.route_revision = ep.route_revision
        route.desired_state = "upsert"
        route.observed_state = None
        route.acknowledged_at = None

    session.add(
        DirectEndpointBindingHistoryModel(
            endpoint_id=ep.id,
            generation=ep.generation,
            route_revision=ep.route_revision,
            machine_id=machine_id,
            private_http_target=private_http_target,
            owner_run_id=ep.owner_run_id,
            owner_job_id=ep.owner_job_id,
        )
    )
    await record_audit(
        session,
        project_id=project.id,
        endpoint_id=ep.id,
        event_type="bind",
        message=f"Bound {ep.hostname} -> {private_http_target}",
        details={"generation": ep.generation, "route_revision": ep.route_revision},
    )
    return ep


async def mark_verifying(ep: DirectEndpointModel) -> None:
    ep.state = DirectEndpointState.VERIFYING.value
    ep.updated_at = get_current_datetime()


async def mark_active(ep: DirectEndpointModel) -> None:
    ep.state = DirectEndpointState.ACTIVE.value
    ep.updated_at = get_current_datetime()
    ep.last_error = None


async def release_direct_endpoint(
    session: AsyncSession,
    project: ProjectModel,
    *,
    endpoint_id: uuid.UUID,
    expected_generation: int,
    reason: str = "session_completed",
) -> DirectEndpointModel:
    _require_enabled_postgres()
    result = await session.execute(
        select(DirectEndpointModel)
        .where(
            DirectEndpointModel.id == endpoint_id,
            DirectEndpointModel.project_id == project.id,
        )
        .with_for_update()
    )
    ep = result.scalar_one_or_none()
    if ep is None:
        raise DirectEndpointNotFound()
    if ep.generation != expected_generation:
        raise DirectGenerationMismatch()

    ep.state = DirectEndpointState.DRAINING.value
    ep.updated_at = get_current_datetime()
    ep.released_at = get_current_datetime()
    ep.last_error = reason

    route = await session.get(DirectEndpointHostRouteModel, ep.id)
    if route is not None:
        route.desired_state = "remove"
        route.observed_state = None
        route.acknowledged_at = None

    dns = await session.get(DirectEndpointDnsModel, ep.id)
    if dns is not None:
        dns.sync_status = "delete_pending"

    await record_audit(
        session,
        project_id=project.id,
        endpoint_id=ep.id,
        event_type="release",
        message=f"Releasing {ep.hostname}: {reason}",
        details={"generation": ep.generation},
    )
    return ep


async def force_release_direct_endpoint(
    session: AsyncSession,
    project: ProjectModel,
    *,
    endpoint_id: uuid.UUID,
    reason: str = "admin_force_release",
) -> DirectEndpointModel:
    _require_enabled_postgres()
    result = await session.execute(
        select(DirectEndpointModel)
        .where(
            DirectEndpointModel.id == endpoint_id,
            DirectEndpointModel.project_id == project.id,
        )
        .with_for_update()
    )
    ep = result.scalar_one_or_none()
    if ep is None:
        raise DirectEndpointNotFound()
    return await release_direct_endpoint(
        session,
        project,
        endpoint_id=ep.id,
        expected_generation=ep.generation,
        reason=reason,
    )


async def finalize_quarantine(ep: DirectEndpointModel) -> None:
    """Call after DNS+route removal confirmed."""
    now = get_current_datetime()
    ep.state = DirectEndpointState.QUARANTINED.value
    ep.quarantine_until = now + timedelta(seconds=settings.DIRECT_ORIGIN_QUARANTINE_SECONDS)
    ep.owner_run_id = None
    ep.owner_job_id = None
    ep.owner_replica_num = None
    ep.private_http_target = None
    ep.updated_at = now
