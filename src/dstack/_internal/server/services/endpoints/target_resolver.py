"""Resolve endpoint targets from trusted dstack identifiers only."""

from __future__ import annotations

import json
from typing import Optional
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from dstack._internal.core.models.endpoints import EndpointOwner, EndpointTarget
from dstack._internal.core.models.runs import JobProvisioningData, JobStatus
from dstack._internal.server.models import JobModel, RunModel
from dstack._internal.server.services.endpoints.errors import UntrustedTarget
from dstack._internal.server.services.jobs import get_job_provisioning_data, get_job_spec


async def resolve_trusted_target(
    session: AsyncSession,
    project_id: UUID,
    owner: EndpointOwner,
    *,
    port: Optional[int] = None,
) -> EndpointTarget:
    """
    Build a gateway target from run_id / job_id / replica index.

    Never accepts client-supplied private IPs or arbitrary URLs.
    """
    if owner.run_id is None:
        raise UntrustedTarget("owner.run_id is required")

    res = await session.execute(
        select(RunModel)
        .where(RunModel.id == owner.run_id, RunModel.project_id == project_id)
        .options(joinedload(RunModel.jobs))
    )
    run = res.unique().scalar_one_or_none()
    if run is None:
        raise UntrustedTarget(f"run {owner.run_id} not found in project")

    job: Optional[JobModel] = None
    if owner.job_id is not None:
        for j in run.jobs:
            if j.id == owner.job_id:
                job = j
                break
        if job is None:
            raise UntrustedTarget(f"job {owner.job_id} not found on run")
    else:
        candidates = [
            j
            for j in run.jobs
            if j.status not in (JobStatus.TERMINATED, JobStatus.ABORTED, JobStatus.DONE)
        ]
        if owner.replica_index is not None:
            for j in candidates:
                try:
                    spec = get_job_spec(j)
                except Exception:
                    continue
                if getattr(spec, "replica_num", None) == owner.replica_index:
                    job = j
                    break
        if job is None and candidates:
            job = sorted(candidates, key=lambda x: x.job_num)[0]

    if job is None:
        raise UntrustedTarget("no live job available for endpoint target")

    jpd: Optional[JobProvisioningData] = None
    try:
        jpd = get_job_provisioning_data(job)
    except Exception:
        jpd = None

    hostname = jpd.hostname if jpd is not None else None
    transport_id = job.id.hex
    app_port = port
    if app_port is None:
        try:
            job_spec = get_job_spec(job)
            app_port = getattr(job_spec, "app_port", None) or 80
        except Exception:
            app_port = 80

    return EndpointTarget(
        run_id=run.id,
        job_id=job.id,
        replica_index=owner.replica_index,
        transport_id=transport_id,
        port=int(app_port),
        hostname=hostname,
    )


def target_to_json(target: EndpointTarget) -> str:
    return target.model_dump_json()


def target_from_json(raw: Optional[str]) -> Optional[EndpointTarget]:
    if not raw:
        return None
    data = json.loads(raw)
    return EndpointTarget.model_validate(data)
