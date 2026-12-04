"""Wire Endpoint Controller into service/run lifecycle."""

from __future__ import annotations

import uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.endpoints import EndpointConfig, EndpointMode, EndpointOwner
from dstack._internal.core.models.runs import ServiceSpec
from dstack._internal.server import settings
from dstack._internal.server.models import EndpointSlotModel, JobModel, ProjectModel, RunModel
from dstack._internal.server.services.endpoints.allocation import allocate_endpoint
from dstack._internal.server.services.endpoints.lifecycle import (
    bind_endpoint,
    recover_endpoint_route,
    release_endpoint,
    serialize_endpoint,
)
from dstack._internal.server.services.jobs import get_job_spec
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


def get_endpoint_config(configuration: Any) -> Optional[EndpointConfig]:
    if not isinstance(configuration, ServiceConfiguration):
        return None
    endpoints = getattr(configuration, "endpoints", None)
    if endpoints is None:
        return None
    if isinstance(endpoints, EndpointConfig):
        return endpoints
    return EndpointConfig.model_validate(endpoints)


def endpoints_active(configuration: Any) -> bool:
    if not settings.ENDPOINTS_ENABLED:
        return False
    cfg = get_endpoint_config(configuration)
    return cfg is not None and cfg.enabled


async def allocate_for_service_submit(
    session: AsyncSession,
    run_model: RunModel,
    run_spec_configuration: ServiceConfiguration,
    service_spec: ServiceSpec,
) -> ServiceSpec:
    """Pre-allocate endpoint(s) at assign_service time; URLs surfaced in options."""
    cfg = get_endpoint_config(run_spec_configuration)
    if not settings.ENDPOINTS_ENABLED or cfg is None or not cfg.enabled:
        return service_spec

    pool = cfg.pool
    gateway_id = run_model.gateway_id
    session_id = uuid.uuid4()

    # service mode: one endpoint; per-replica: allocate one placeholder (more on ready)
    count = 1
    if cfg.mode == EndpointMode.PER_REPLICA:
        # Allocate one now; additional replicas allocate on ready.
        count = 1

    urls: List[Dict[str, Any]] = []
    for _ in range(count):
        slot = await allocate_endpoint(
            session,
            run_model.project,
            pool=pool,
            gateway_id=gateway_id,
            requested_label=cfg.requested_label,
        )
        # Soft-bind ownership to run (full bind on replica ready).
        slot.owner_run_id = run_model.id
        slot.owner_session_id = session_id
        urls.append(
            {
                "endpoint_id": str(slot.id),
                "hostname": slot.hostname,
                "url": f"https://{slot.hostname}",
                "generation": slot.generation,
                "state": slot.state,
            }
        )

    options = dict(service_spec.options or {})
    options["endpoints"] = urls
    service_spec.options = options
    logger.info(
        "Pre-allocated %s endpoint(s) for run %s",
        len(urls),
        run_model.run_name,
    )
    return service_spec


async def on_replica_ready(
    session: AsyncSession,
    *,
    project: ProjectModel,
    run: RunModel,
    job: JobModel,
    configuration: ServiceConfiguration,
) -> Optional[EndpointSlotModel]:
    """Allocate (if needed) and bind when a replica becomes ready/registered."""
    cfg = get_endpoint_config(configuration)
    if not settings.ENDPOINTS_ENABLED or cfg is None or not cfg.enabled:
        return None

    try:
        job_spec = get_job_spec(job)
        replica_index = getattr(job_spec, "replica_num", None)
    except Exception:
        replica_index = None

    owner = EndpointOwner(
        run_id=run.id,
        job_id=job.id,
        replica_index=replica_index,
    )

    # Prefer existing reserved slot for this run.
    result = await session.execute(
        select(EndpointSlotModel)
        .where(
            EndpointSlotModel.project_id == project.id,
            EndpointSlotModel.owner_run_id == run.id,
            EndpointSlotModel.state.in_(["reserved", "active", "binding", "recovering"]),
        )
        .order_by(EndpointSlotModel.created_at.asc())
    )
    slots = list(result.scalars().all())

    # Recoverable restart: same generation, bump route.
    active = [
        s
        for s in slots
        if s.state in ("active", "recovering", "binding")
        and (s.owner_job_id == job.id or s.replica_index == replica_index)
    ]
    if active and cfg.preserve_on_restart:
        slot = active[0]
        return await recover_endpoint_route(
            session,
            project,
            endpoint_id=slot.id,
            expected_generation=slot.generation,
            owner=owner,
        )

    reserved = [s for s in slots if s.state == "reserved"]
    if not reserved:
        slot = await allocate_endpoint(
            session,
            project,
            pool=cfg.pool,
            gateway_id=run.gateway_id,
            requested_label=cfg.requested_label,
        )
        slot.owner_run_id = run.id
    else:
        # Prefer unbound reserved slot without job
        unbound = [s for s in reserved if s.owner_job_id is None]
        slot = unbound[0] if unbound else reserved[0]

    session_id = slot.owner_session_id or uuid.uuid4()
    return await bind_endpoint(
        session,
        project,
        endpoint_id=slot.id,
        expected_generation=slot.generation,
        deployment_session_id=session_id,
        owner=owner,
    )


async def on_replica_stopped(
    session: AsyncSession,
    *,
    project: ProjectModel,
    run: RunModel,
    job: JobModel,
    configuration: ServiceConfiguration,
    reason: str = "replica_stopped",
) -> None:
    cfg = get_endpoint_config(configuration)
    if not settings.ENDPOINTS_ENABLED or cfg is None or not cfg.enabled:
        return

    result = await session.execute(
        select(EndpointSlotModel).where(
            EndpointSlotModel.project_id == project.id,
            EndpointSlotModel.owner_run_id == run.id,
            EndpointSlotModel.owner_job_id == job.id,
            EndpointSlotModel.state.in_(
                ["binding", "active", "recovering", "draining", "reserved"]
            ),
        )
    )
    for slot in result.scalars().all():
        try:
            await release_endpoint(
                session,
                project,
                endpoint_id=slot.id,
                expected_generation=slot.generation,
                reason=reason,
                quarantine_seconds=cfg.quarantine_seconds,
            )
        except Exception:
            logger.exception("Failed releasing endpoint %s on stop", slot.id)


async def on_run_stopped(
    session: AsyncSession,
    *,
    project: ProjectModel,
    run: RunModel,
    configuration: Any,
    reason: str = "run_stopped",
) -> None:
    cfg = get_endpoint_config(configuration)
    if not settings.ENDPOINTS_ENABLED or cfg is None or not cfg.enabled:
        return
    result = await session.execute(
        select(EndpointSlotModel).where(
            EndpointSlotModel.project_id == project.id,
            EndpointSlotModel.owner_run_id == run.id,
            EndpointSlotModel.state.notin_(["available", "quarantined"]),
        )
    )
    for slot in result.scalars().all():
        try:
            await release_endpoint(
                session,
                project,
                endpoint_id=slot.id,
                expected_generation=slot.generation,
                reason=reason,
                quarantine_seconds=cfg.quarantine_seconds,
            )
        except Exception:
            logger.exception("Failed releasing endpoint %s on run stop", slot.id)


def endpoint_urls_for_spec(slots: List[EndpointSlotModel], project_name: str) -> List[dict]:
    return [
        serialize_endpoint(s, project_name).model_dump(mode="json") for s in slots
    ]
