"""Endpoint Controller REST API (project-scoped)."""

from typing import List, Optional, Tuple

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.endpoints import (
    AllocateEndpointRequest,
    BindEndpointRequest,
    Endpoint,
    ForceReleaseEndpointRequest,
    GetEndpointRequest,
    ListEndpointsRequest,
    ReconcileEndpointRequest,
    ReleaseEndpointRequest,
)
from dstack._internal.server import settings
from dstack._internal.server.db import get_session
from dstack._internal.server.models import EndpointSlotModel, ProjectModel, UserModel
from dstack._internal.server.security.permissions import ProjectMember
from dstack._internal.server.services.endpoints.allocation import allocate_endpoint
from dstack._internal.server.services.endpoints.errors import EndpointNotFound, EndpointsDisabled
from dstack._internal.server.services.endpoints.lifecycle import (
    bind_endpoint,
    force_release_endpoint,
    release_endpoint,
    serialize_endpoint,
)
from dstack._internal.server.services.endpoints.reconciliation import reconcile_endpoint_routes
from dstack._internal.server.utils.routers import (
    CustomJSONResponse,
    get_base_api_additional_responses,
)

router = APIRouter(
    prefix="/api/project/{project_name}/endpoints",
    tags=["endpoints"],
    responses=get_base_api_additional_responses(),
)


def _ensure_enabled() -> None:
    if not settings.ENDPOINTS_ENABLED:
        raise EndpointsDisabled()


@router.post("/allocate", summary="Allocate endpoint", response_model=Endpoint)
async def allocate(
    body: AllocateEndpointRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled()
    _, project = user_project
    slot = await allocate_endpoint(
        session,
        project,
        pool=body.pool,
        requested_label=body.requested_label,
    )
    await session.commit()
    return CustomJSONResponse(serialize_endpoint(slot, project.name))


@router.post("/bind", summary="Bind endpoint", response_model=Endpoint)
async def bind(
    body: BindEndpointRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled()
    _, project = user_project
    slot = await bind_endpoint(
        session,
        project,
        endpoint_id=body.endpoint_id,
        expected_generation=body.expected_generation,
        deployment_session_id=body.deployment_session_id,
        owner=body.owner,
    )
    await session.commit()
    return CustomJSONResponse(serialize_endpoint(slot, project.name))


@router.post("/get", summary="Get endpoint", response_model=Endpoint)
async def get_endpoint(
    body: GetEndpointRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled()
    _, project = user_project
    q = select(EndpointSlotModel).where(EndpointSlotModel.project_id == project.id)
    if body.endpoint_id is not None:
        q = q.where(EndpointSlotModel.id == body.endpoint_id)
    elif body.hostname is not None:
        q = q.where(EndpointSlotModel.hostname == body.hostname)
    else:
        raise EndpointNotFound("endpoint_id or hostname required")
    result = await session.execute(q)
    slot = result.scalar_one_or_none()
    if slot is None:
        raise EndpointNotFound()
    return CustomJSONResponse(serialize_endpoint(slot, project.name))


@router.post("/list", summary="List endpoints", response_model=List[Endpoint])
async def list_endpoints(
    body: Optional[ListEndpointsRequest] = None,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled()
    _, project = user_project
    if body is None:
        body = ListEndpointsRequest()
    q = select(EndpointSlotModel).where(EndpointSlotModel.project_id == project.id)
    if body.state is not None:
        q = q.where(EndpointSlotModel.state == body.state.value)
    q = q.limit(body.limit)
    result = await session.execute(q)
    slots = list(result.scalars().all())
    return CustomJSONResponse([serialize_endpoint(s, project.name) for s in slots])


@router.post("/release", summary="Release endpoint", response_model=Endpoint)
async def release(
    body: ReleaseEndpointRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled()
    _, project = user_project
    slot = await release_endpoint(
        session,
        project,
        endpoint_id=body.endpoint_id,
        expected_generation=body.expected_generation,
        reason=body.reason,
    )
    await session.commit()
    return CustomJSONResponse(serialize_endpoint(slot, project.name))


@router.post("/force_release", summary="Force-release endpoint", response_model=Endpoint)
async def force_release(
    body: ForceReleaseEndpointRequest,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled()
    _, project = user_project
    slot = await force_release_endpoint(
        session,
        project,
        endpoint_id=body.endpoint_id,
        reason=body.reason,
    )
    await session.commit()
    return CustomJSONResponse(serialize_endpoint(slot, project.name))


@router.post("/reconcile", summary="Reconcile endpoint routes")
async def reconcile(
    body: Optional[ReconcileEndpointRequest] = None,
    session: AsyncSession = Depends(get_session),
    user_project: Tuple[UserModel, ProjectModel] = Depends(ProjectMember()),
):
    _ensure_enabled()
    endpoint_id = body.endpoint_id if body else None
    count = await reconcile_endpoint_routes(session, endpoint_id=endpoint_id)
    await session.commit()
    return CustomJSONResponse({"reconciled": count})
