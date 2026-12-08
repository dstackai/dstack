"""Wire Direct-Origin into service/run lifecycle (parallel to legacy endpoints)."""

from __future__ import annotations

import logging
import uuid
from typing import Any, Dict, List, Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.direct_endpoints import DirectEndpointConfig, DirectEndpointMode
from dstack._internal.core.models.runs import ServiceSpec
from dstack._internal.server import settings
from dstack._internal.server.db import is_db_sqlite
from dstack._internal.server.models import DirectEndpointModel, JobModel, ProjectModel, RunModel
from dstack._internal.server.services.direct_endpoints.allocation import allocate_direct_endpoint
from dstack._internal.server.services.direct_endpoints.errors import DirectOriginsRequirePostgres
from dstack._internal.server.services.direct_endpoints.lifecycle import (
    bind_direct_endpoint,
    force_release_direct_endpoint,
    release_direct_endpoint,
)
from dstack._internal.server.services.jobs import get_job_spec

logger = logging.getLogger(__name__)


def get_direct_endpoint_config(configuration: Any) -> Optional[DirectEndpointConfig]:
    if not isinstance(configuration, ServiceConfiguration):
        return None
    direct = getattr(configuration, "direct_endpoints", None)
    if direct is None:
        return None
    if isinstance(direct, DirectEndpointConfig):
        return direct
    return DirectEndpointConfig.model_validate(direct)


def direct_endpoints_active(configuration: Any) -> bool:
    if not settings.DIRECT_ORIGINS_ENABLED:
        return False
    cfg = get_direct_endpoint_config(configuration)
    return cfg is not None and cfg.enabled


async def allocate_for_service_submit(
    session: AsyncSession,
    run_model: RunModel,
    run_spec_configuration: ServiceConfiguration,
    service_spec: ServiceSpec,
) -> ServiceSpec:
    """Pre-allocate Direct-Origin hostname(s); skip native gateway as public origin."""
    cfg = get_direct_endpoint_config(run_spec_configuration)
    if not settings.DIRECT_ORIGINS_ENABLED or cfg is None or not cfg.enabled:
        return service_spec
    if is_db_sqlite():
        raise DirectOriginsRequirePostgres()

    session_id = uuid.uuid4()
    slot = await allocate_direct_endpoint(
        session,
        run_model.project,
        deployment_session_id=session_id,
        run_id=run_model.id,
        domain=cfg.domain,
    )
    urls: List[Dict[str, Any]] = [
        {
            "endpoint_id": str(slot.id),
            "hostname": slot.hostname,
            "url": f"https://{slot.hostname}",
            "generation": slot.generation,
            "state": slot.state,
            "kind": "direct_origin",
        }
    ]
    options = dict(service_spec.options or {})
    options["direct_endpoints"] = urls
    # Clear legacy gateway URL surfacing when Direct-Origin owns public access
    options.pop("gateway", None)
    service_spec.options = options
    logger.info(
        "Pre-allocated Direct-Origin endpoint %s for run %s",
        slot.hostname,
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
    private_http_target: str,
    machine_id: str,
    origin_ip: str,
) -> Optional[DirectEndpointModel]:
    cfg = get_direct_endpoint_config(configuration)
    if not settings.DIRECT_ORIGINS_ENABLED or cfg is None or not cfg.enabled:
        return None
    if is_db_sqlite():
        raise DirectOriginsRequirePostgres()

    try:
        job_spec = get_job_spec(job)
        replica_index = getattr(job_spec, "replica_num", None)
    except Exception:
        replica_index = None

    result = await session.execute(
        select(DirectEndpointModel)
        .where(
            DirectEndpointModel.project_id == project.id,
            DirectEndpointModel.owner_run_id == run.id,
            DirectEndpointModel.state.in_(
                ["reserved", "active", "binding", "verifying", "recovering"]
            ),
        )
        .order_by(DirectEndpointModel.created_at.asc())
    )
    slots = list(result.scalars().all())

    active = [
        s
        for s in slots
        if s.state in ("active", "recovering", "binding", "verifying")
        and (s.owner_job_id == job.id or s.owner_replica_num == replica_index)
    ]
    if active and cfg.lifecycle.preserve_hostname:
        slot = active[0]
        return await bind_direct_endpoint(
            session,
            project,
            endpoint_id=slot.id,
            expected_generation=slot.generation,
            private_http_target=private_http_target,
            machine_id=machine_id,
            origin_ip=origin_ip,
            owner_run_id=run.id,
            owner_job_id=job.id,
            replica_index=replica_index,
        )

    reserved = [s for s in slots if s.state == "reserved"]
    if not reserved:
        if cfg.mode == DirectEndpointMode.PER_REPLICA or not slots:
            slot = await allocate_direct_endpoint(
                session,
                project,
                run_id=run.id,
                replica_num=replica_index,
                domain=cfg.domain,
                machine_id=machine_id,
            )
        else:
            slot = slots[0]
    else:
        unbound = [s for s in reserved if s.owner_job_id is None]
        slot = unbound[0] if unbound else reserved[0]

    return await bind_direct_endpoint(
        session,
        project,
        endpoint_id=slot.id,
        expected_generation=slot.generation,
        private_http_target=private_http_target,
        machine_id=machine_id,
        origin_ip=origin_ip,
        owner_run_id=run.id,
        owner_job_id=job.id,
        replica_index=replica_index,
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
    cfg = get_direct_endpoint_config(configuration)
    if not settings.DIRECT_ORIGINS_ENABLED or cfg is None or not cfg.enabled:
        return
    if not cfg.lifecycle.release_on_session_end:
        return

    result = await session.execute(
        select(DirectEndpointModel).where(
            DirectEndpointModel.project_id == project.id,
            DirectEndpointModel.owner_run_id == run.id,
            DirectEndpointModel.owner_job_id == job.id,
            DirectEndpointModel.state.in_(
                ["binding", "verifying", "active", "recovering", "draining", "reserved"]
            ),
        )
    )
    for ep in result.scalars().all():
        try:
            await release_direct_endpoint(
                session,
                project,
                endpoint_id=ep.id,
                expected_generation=ep.generation,
                reason=reason,
            )
        except Exception:
            logger.exception("Failed releasing direct endpoint %s on stop", ep.id)


async def on_run_stopped(
    session: AsyncSession,
    *,
    project: ProjectModel,
    run: RunModel,
    configuration: Any,
    reason: str = "run_stopped",
) -> None:
    cfg = get_direct_endpoint_config(configuration)
    if not settings.DIRECT_ORIGINS_ENABLED or cfg is None or not cfg.enabled:
        return
    result = await session.execute(
        select(DirectEndpointModel).where(
            DirectEndpointModel.project_id == project.id,
            DirectEndpointModel.owner_run_id == run.id,
            DirectEndpointModel.state.notin_(["available", "quarantined"]),
        )
    )
    for ep in result.scalars().all():
        try:
            await force_release_direct_endpoint(
                session,
                project,
                endpoint_id=ep.id,
                reason=reason,
            )
        except Exception:
            logger.exception("Failed releasing direct endpoint %s on run stop", ep.id)
