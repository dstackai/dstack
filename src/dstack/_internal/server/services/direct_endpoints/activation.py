"""Activate a Direct-Origin endpoint: host route THEN DNS, then public verify.

Network I/O is outside DB transactions.
"""

from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.direct_endpoints import DirectEndpointState
from dstack._internal.server import settings
from dstack._internal.server.models import (
    DirectEndpointDnsModel,
    DirectEndpointHostRouteModel,
    DirectEndpointModel,
    ProjectModel,
)
from dstack._internal.server.services.direct_endpoints import metrics
from dstack._internal.server.services.direct_endpoints.audit import record_audit
from dstack._internal.server.services.direct_endpoints.dns_controller import CloudflareDnsClient
from dstack._internal.server.services.direct_endpoints.errors import (
    DirectGenerationMismatch,
    DirectHostAgentError,
    DirectOriginError,
)
from dstack._internal.server.services.direct_endpoints.health import check_public_https
from dstack._internal.server.services.direct_endpoints.host_routes import HostAgentClient
from dstack._internal.server.services.direct_endpoints.lifecycle import mark_active, mark_verifying
from dstack._internal.utils.common import get_current_datetime

logger = logging.getLogger(__name__)


async def apply_host_route(
    *,
    agent: HostAgentClient,
    hostname: str,
    private_target: str,
    generation: int,
    route_revision: int,
    readiness_path: str = "/healthz",
) -> dict:
    ack = await agent.upsert_http_route(
        hostname=hostname,
        private_target=private_target,
        generation=generation,
        route_revision=route_revision,
        readiness_path=readiness_path,
    )
    if not ack.get("ok", True):
        raise DirectHostAgentError(ack.get("message") or "upsert rejected")
    # Fencing: reject stale ACK
    if int(ack.get("generation", generation)) != generation:
        raise DirectGenerationMismatch("stale host-route ACK generation")
    if int(ack.get("route_revision", route_revision)) != route_revision:
        raise DirectGenerationMismatch("stale host-route ACK route_revision")
    return ack


async def apply_dns(
    *,
    hostname: str,
    origin_ip: str,
    existing_record_id: Optional[str] = None,
    client: Optional[CloudflareDnsClient] = None,
) -> str:
    dns = client or CloudflareDnsClient()
    record_id = await dns.upsert_a_record(
        hostname=hostname,
        ipv4=origin_ip,
        existing_record_id=existing_record_id,
    )
    metrics.incr("direct_origin_dns_writes")
    return record_id


async def activate_bound_endpoint(
    session: AsyncSession,
    project: ProjectModel,
    endpoint_id,
    *,
    agent_base_url: Optional[str] = None,
    skip_public_verify: bool = False,
    dns_client: Optional[CloudflareDnsClient] = None,
    agent_client: Optional[HostAgentClient] = None,
) -> DirectEndpointModel:
    """
    Load endpoint, apply host route (network), persist ACK, apply DNS (network),
    persist DNS id, optionally verify public HTTPS, mark ACTIVE.

    Callers should not hold long-lived locks across this whole function — we
    re-load rows in short sessions conceptually (single session OK if no nested
    network during with_for_update critical sections beyond the initial load).
    """
    result = await session.execute(
        select(DirectEndpointModel).where(
            DirectEndpointModel.id == endpoint_id,
            DirectEndpointModel.project_id == project.id,
        )
    )
    ep = result.scalar_one_or_none()
    if ep is None:
        raise DirectOriginError("endpoint not found")
    if ep.state not in (
        DirectEndpointState.BINDING.value,
        DirectEndpointState.VERIFYING.value,
        DirectEndpointState.RECOVERING.value,
        DirectEndpointState.ACTIVE.value,
    ):
        raise DirectOriginError(f"cannot activate from state {ep.state}")
    if not ep.private_http_target or not ep.origin_ip or not ep.hostname:
        raise DirectOriginError("bind fields incomplete")

    generation = ep.generation
    route_revision = ep.route_revision
    hostname = ep.hostname
    private_target = ep.private_http_target
    origin_ip = ep.origin_ip
    readiness_path = ep.readiness_path or "/healthz"

    # --- network: host route (outside fencing lock) ---
    agent = agent_client or HostAgentClient(
        agent_base_url or settings.DIRECT_ORIGIN_HOST_AGENT_BASE_URL
    )
    try:
        ack = await apply_host_route(
            agent=agent,
            hostname=hostname,
            private_target=private_target,
            generation=generation,
            route_revision=route_revision,
            readiness_path=readiness_path,
        )
    except Exception as e:
        ep.state = DirectEndpointState.ERROR.value
        ep.last_error = f"host route failed: {e}"
        ep.updated_at = get_current_datetime()
        metrics.incr("direct_origin_host_route_errors")
        raise

    route = await session.get(DirectEndpointHostRouteModel, ep.id)
    if route is not None:
        if route.generation != generation or route.route_revision != route_revision:
            raise DirectGenerationMismatch("route row advanced during apply")
        route.observed_state = "present"
        route.acknowledged_at = get_current_datetime()
        route.agent_boot_id = ack.get("agent_boot_id")

    await mark_verifying(ep)
    await session.flush()

    # --- DNS row prep ---
    dns_row = await session.get(DirectEndpointDnsModel, ep.id)
    existing_id = dns_row.cloudflare_record_id if dns_row else None
    zone = settings.DIRECT_ORIGIN_CF_ZONE_ID or ""
    if dns_row is None:
        dns_row = DirectEndpointDnsModel(
            endpoint_id=ep.id,
            cloudflare_zone_id=zone,
            record_type="A",
            desired_origin_ip=origin_ip,
            desired_generation=generation,
            sync_status="pending",
        )
        session.add(dns_row)
    else:
        dns_row.desired_origin_ip = origin_ip
        dns_row.desired_generation = generation
        dns_row.sync_status = "pending"
    await session.flush()
    # Commit before Cloudflare network call is preferred; flush is minimum.
    # Callers using get_session typically commit after router returns; for
    # background pipelines, commit before calling activate or pass a short session.

    dns_ok = False
    try:
        record_id = await apply_dns(
            hostname=hostname,
            origin_ip=origin_ip,
            existing_record_id=existing_id,
            client=dns_client,
        )
        dns_row.cloudflare_record_id = record_id
        dns_row.observed_origin_ip = origin_ip
        dns_row.sync_status = "synced"
        dns_row.last_synced_at = get_current_datetime()
        dns_row.last_error = None
        dns_ok = True
    except Exception as e:
        # Wildcard zones may already resolve the hostname. Keep going so public
        # verify can still succeed; reconcile can retry exact DNS later.
        dns_row.sync_status = "error"
        dns_row.last_error = str(e)
        ep.last_error = f"dns failed (continuing): {e}"
        ep.updated_at = get_current_datetime()
        metrics.incr("direct_origin_dns_errors")
        logger.warning("DNS upsert failed for %s: %s", hostname, e)

    if not skip_public_verify:
        ok, status, err = await check_public_https(hostname, path=readiness_path)
        if not ok:
            ep.last_error = err or f"public verify failed status={status}"
            ep.updated_at = get_current_datetime()
            metrics.incr("direct_origin_verify_failures")
            # Stay VERIFYING — recovery pipeline will retry
            await record_audit(
                session,
                project_id=project.id,
                endpoint_id=ep.id,
                event_type="verify_failed",
                message=ep.last_error or "verify failed",
            )
            return ep

    await mark_active(ep)
    metrics.incr("direct_origin_activate")
    await record_audit(
        session,
        project_id=project.id,
        endpoint_id=ep.id,
        event_type="activate",
        message=f"ACTIVE {hostname}",
        details={"generation": generation, "route_revision": route_revision},
    )
    return ep


async def teardown_endpoint_infra(
    *,
    hostname: str,
    origin_record_id: Optional[str],
    generation: int,
    route_revision: int,
    agent_base_url: Optional[str] = None,
    dns_client: Optional[CloudflareDnsClient] = None,
    agent_client: Optional[HostAgentClient] = None,
) -> None:
    """Remove host route then DNS (network). Persist quarantine separately."""
    agent = agent_client or HostAgentClient(
        agent_base_url or settings.DIRECT_ORIGIN_HOST_AGENT_BASE_URL
    )
    try:
        await agent.remove_http_route(
            hostname=hostname,
            generation=generation,
            route_revision=route_revision,
        )
    except Exception:
        logger.exception("Failed removing host route for %s", hostname)
    dns = dns_client or CloudflareDnsClient()
    try:
        if origin_record_id:
            await dns.delete_record(origin_record_id)
            metrics.incr("direct_origin_dns_writes")
    except Exception:
        logger.exception("Failed deleting DNS for %s", hostname)
