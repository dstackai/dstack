"""Direct-Origin Endpoint Controller REST API (project-scoped)."""

from typing import List, Optional, Tuple

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.direct_endpoints import (
    AllocateDirectEndpointRequest,
    BindDirectEndpointRequest,
    DirectEndpoint,
    DirectEndpointHealthCurrent,
    DirectEndpointHealthHistoryEntry,
    DirectEndpointHealthHistoryRequest,
    DirectEndpointHealthRequest,
    ForceReleaseDirectEndpointRequest,
    GetDirectEndpointRequest,
    ListDirectEndpointsRequest,
    ReconcileDirectEndpointRequest,
    ReleaseDirectEndpointRequest,
    TransferDirectEndpointRequest,
)
from dstack._internal.server import settings
from dstack._internal.server.db import get_session, is_db_postgres
from dstack._internal.server.models import (
    DirectEndpointHealthCurrentModel,
    DirectEndpointHealthHistoryModel,
    DirectEndpointModel,
    ProjectModel,
    UserModel,
)
from dstack._internal.server.security.permissions import ProjectMember
from dstack._internal.server.services.direct_endpoints.allocation import allocate_direct_endpoint
from dstack._internal.server.services.direct_endpoints.errors import (
    DirectOriginsDisabled,
    DirectOriginsRequirePostgres,
)
from dstack._internal.server.services.direct_endpoints.lifecycle import (
    bind_direct_endpoint,
    force_release_direct_endpoint,
    get_direct_endpoint,
    release_direct_endpoint,
    serialize_direct_endpoint,
)
from dstack._internal.server.utils.routers import (
    CustomJSONResponse,
    get_base_api_additional_responses,
)

router = APIRouter(
    prefix="/api/project/{project_name}/direct_endpoints",
    tags=["direct_endpoints"],
    responses=get_base_api_additional_responses(),
)


def _ensure_enabled_postgres() -> None:
    if not settings.DIRECT_ORIGINS_ENABLED:
        raise DirectOriginsDisabled()
    if not is_db_postgres():
        raise DirectOriginsRequirePostgres()


@router.post("/allocate", summary="Allocate Direct-Origin endpoint", response_model=DirectEndpoint)
async def allocate(
    body: AllocateDirectEndpointRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    ep = await allocate_direct_endpoint(
        session,
        project,
        deployment_session_id=body.deployment_session_id,
        run_id=body.run_id,
        replica_num=body.replica_num,
        domain=body.domain,
        machine_id=body.machine_id,
    )
    await session.commit()
    return CustomJSONResponse(serialize_direct_endpoint(ep, project.name))


@router.post("/bind", summary="Bind Direct-Origin endpoint", response_model=DirectEndpoint)
async def bind(
    body: BindDirectEndpointRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    ep = await bind_direct_endpoint(
        session,
        project,
        endpoint_id=body.endpoint_id,
        expected_generation=body.expected_generation,
        private_http_target=body.private_http_target,
        machine_id=body.machine_id,
        origin_ip=body.origin_ip,
        owner_run_id=body.owner_run_id,
        owner_job_id=body.owner_job_id,
        replica_index=body.replica_index,
        readiness_path=body.readiness_path,
    )
    await session.commit()
    return CustomJSONResponse(serialize_direct_endpoint(ep, project.name))


@router.post("/get", summary="Get Direct-Origin endpoint", response_model=DirectEndpoint)
async def get_endpoint(
    body: GetDirectEndpointRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    ep = await get_direct_endpoint(
        session, project, endpoint_id=body.endpoint_id, hostname=body.hostname
    )
    return CustomJSONResponse(serialize_direct_endpoint(ep, project.name))


@router.post("/list", summary="List Direct-Origin endpoints", response_model=List[DirectEndpoint])
async def list_endpoints(
    body: Optional[ListDirectEndpointsRequest] = None,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    if body is None:
        body = ListDirectEndpointsRequest()
    q = select(DirectEndpointModel).where(DirectEndpointModel.project_id == project.id)
    if body.state is not None:
        q = q.where(DirectEndpointModel.state == body.state.value)
    if body.owner_run_id is not None:
        q = q.where(DirectEndpointModel.owner_run_id == body.owner_run_id)
    q = q.limit(body.limit)
    result = await session.execute(q)
    eps = list(result.scalars().all())
    return CustomJSONResponse([serialize_direct_endpoint(e, project.name) for e in eps])


@router.post("/release", summary="Release Direct-Origin endpoint", response_model=DirectEndpoint)
async def release(
    body: ReleaseDirectEndpointRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    ep = await release_direct_endpoint(
        session,
        project,
        endpoint_id=body.endpoint_id,
        expected_generation=body.expected_generation,
        reason=body.reason,
    )
    await session.commit()
    return CustomJSONResponse(serialize_direct_endpoint(ep, project.name))


@router.post(
    "/force_release",
    summary="Force-release Direct-Origin endpoint",
    response_model=DirectEndpoint,
)
async def force_release(
    body: ForceReleaseDirectEndpointRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    ep = await force_release_direct_endpoint(
        session,
        project,
        endpoint_id=body.endpoint_id,
        reason=body.reason,
    )
    await session.commit()
    return CustomJSONResponse(serialize_direct_endpoint(ep, project.name))


@router.post("/reconcile", summary="Reconcile Direct-Origin routes/DNS")
async def reconcile(
    body: Optional[ReconcileDirectEndpointRequest] = None,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    from dstack._internal.server.services.direct_endpoints.reconciliation import (
        reconcile_direct_endpoint_routes,
    )

    _ = session
    _ = user_project
    endpoint_id = body.endpoint_id if body else None
    count = await reconcile_direct_endpoint_routes(endpoint_id=endpoint_id)
    return CustomJSONResponse({"reconciled": count})


@router.post(
    "/health/current",
    summary="Current Direct-Origin health",
    response_model=List[DirectEndpointHealthCurrent],
)
async def health_current(
    body: DirectEndpointHealthRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    # Ensure endpoint belongs to project
    await get_direct_endpoint(session, project, endpoint_id=body.endpoint_id)
    result = await session.execute(
        select(DirectEndpointHealthCurrentModel).where(
            DirectEndpointHealthCurrentModel.endpoint_id == body.endpoint_id
        )
    )
    rows = list(result.scalars().all())
    return CustomJSONResponse(
        [
            DirectEndpointHealthCurrent(
                endpoint_id=r.endpoint_id,
                check_type=r.check_type,
                status=r.status,
                consecutive_failures=r.consecutive_failures,
                last_http_status=r.last_http_status,
                last_latency_ms=r.last_latency_ms,
                last_checked_at=r.last_checked_at,
                last_healthy_at=r.last_healthy_at,
            )
            for r in rows
        ]
    )


@router.post(
    "/health/history",
    summary="Direct-Origin health history",
    response_model=List[DirectEndpointHealthHistoryEntry],
)
async def health_history(
    body: DirectEndpointHealthHistoryRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    await get_direct_endpoint(session, project, endpoint_id=body.endpoint_id)
    result = await session.execute(
        select(DirectEndpointHealthHistoryModel)
        .where(DirectEndpointHealthHistoryModel.endpoint_id == body.endpoint_id)
        .order_by(DirectEndpointHealthHistoryModel.checked_at.desc())
        .limit(body.limit)
    )
    rows = list(result.scalars().all())
    return CustomJSONResponse(
        [
            DirectEndpointHealthHistoryEntry(
                id=r.id,
                endpoint_id=r.endpoint_id,
                generation=r.generation,
                checked_at=r.checked_at,
                check_type=r.check_type,
                status=r.status,
                http_status=r.http_status,
                latency_ms=r.latency_ms,
                error_code=r.error_code,
                error_message=r.error_message,
            )
            for r in rows
        ]
    )


@router.post("/transfer", summary="Transfer Direct-Origin to another machine")
async def transfer(
    body: TransferDirectEndpointRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled_postgres()
    _, project = user_project
    ep = await bind_direct_endpoint(
        session,
        project,
        endpoint_id=body.endpoint_id,
        expected_generation=body.expected_generation,
        private_http_target=body.new_private_http_target,
        machine_id=body.new_machine_id,
        origin_ip=body.new_origin_ip,
    )
    await session.commit()
    return CustomJSONResponse(serialize_direct_endpoint(ep, project.name))
