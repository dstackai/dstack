"""Endpoint bind / recover / drain / release lifecycle."""

from __future__ import annotations

import json
import uuid
from datetime import timedelta
from typing import Optional

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.endpoints import (
    Endpoint,
    EndpointDesiredAction,
    EndpointOwner,
    EndpointState,
)
from dstack._internal.server import settings
from dstack._internal.server.models import EndpointBindingModel, EndpointSlotModel, ProjectModel
from dstack._internal.server.services.endpoints import metrics
from dstack._internal.server.services.endpoints.auth import revoke_epoch
from dstack._internal.server.services.endpoints.errors import (
    EndpointNotFound,
    EndpointNotReusable,
    EndpointsDisabled,
    GenerationMismatch,
    ReservationExpired,
)
from dstack._internal.server.services.endpoints.target_resolver import (
    resolve_trusted_target,
    target_from_json,
    target_to_json,
)
from dstack._internal.utils.common import get_current_datetime
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


def _require_enabled() -> None:
    if not settings.ENDPOINTS_ENABLED:
        raise EndpointsDisabled()


def serialize_endpoint(slot: EndpointSlotModel, project_name: str = "") -> Endpoint:
    domain_url = f"https://{slot.hostname}"
    desired = None
    if slot.desired_target:
        try:
            desired = json.loads(slot.desired_target)
        except json.JSONDecodeError:
            desired = None
    return Endpoint(
        id=slot.id,
        project_name=project_name,
        hostname=slot.hostname,
        url=domain_url,
        state=EndpointState(slot.state),
        generation=slot.generation,
        route_revision=slot.route_revision,
        auth_epoch=slot.auth_epoch,
        pool=slot.pool,
        gateway_id=slot.gateway_id,
        owner_session_id=slot.owner_session_id,
        owner_run_id=slot.owner_run_id,
        owner_job_id=slot.owner_job_id,
        replica_group=slot.replica_group,
        replica_index=slot.replica_index,
        desired_target=desired,
        desired_action=EndpointDesiredAction(slot.desired_action),
        created_at=slot.created_at,
        updated_at=slot.updated_at,
    )


async def get_endpoint_for_update(
    session: AsyncSession,
    project_id: uuid.UUID,
    endpoint_id: uuid.UUID,
) -> EndpointSlotModel:
    result = await session.execute(
        select(EndpointSlotModel)
        .where(
            EndpointSlotModel.id == endpoint_id,
            EndpointSlotModel.project_id == project_id,
        )
        .with_for_update()
    )
    slot = result.scalar_one_or_none()
    if slot is None:
        raise EndpointNotFound()
    return slot


async def bind_endpoint(
    session: AsyncSession,
    project: ProjectModel,
    *,
    endpoint_id: uuid.UUID,
    expected_generation: int,
    deployment_session_id: uuid.UUID,
    owner: EndpointOwner,
    port: Optional[int] = None,
) -> EndpointSlotModel:
    _require_enabled()
    now = get_current_datetime()
    slot = await get_endpoint_for_update(session, project.id, endpoint_id)

    if slot.generation != expected_generation:
        raise GenerationMismatch(
            f"expected generation {expected_generation}, got {slot.generation}"
        )
    if slot.state != EndpointState.RESERVED.value:
        raise EndpointNotReusable(f"endpoint state is {slot.state}, expected reserved")
    if slot.reserved_until is not None and slot.reserved_until < now:
        raise ReservationExpired()

    target = await resolve_trusted_target(
        session, project.id, owner, port=port
    )

    slot.generation += 1
    slot.route_revision = 1
    slot.auth_epoch = revoke_epoch(slot.auth_epoch)
    slot.owner_session_id = deployment_session_id
    slot.owner_run_id = owner.run_id
    slot.owner_job_id = owner.job_id
    slot.replica_group = owner.replica_group
    slot.replica_index = owner.replica_index
    slot.desired_target = target_to_json(target)
    slot.desired_action = EndpointDesiredAction.UPSERT.value
    slot.state = EndpointState.BINDING.value
    slot.reserved_until = None
    slot.updated_at = now

    session.add(
        EndpointBindingModel(
            id=uuid.uuid4(),
            endpoint_id=slot.id,
            generation=slot.generation,
            session_id=deployment_session_id,
            run_id=owner.run_id,
            job_id=owner.job_id,
            replica_group=owner.replica_group,
            replica_index=owner.replica_index,
            bound_at=now,
        )
    )
    await session.flush()
    metrics.incr("endpoint_bind")
    logger.info(
        "Bound endpoint %s gen=%s to run=%s job=%s",
        slot.hostname,
        slot.generation,
        owner.run_id,
        owner.job_id,
    )
    return slot


async def recover_endpoint_route(
    session: AsyncSession,
    project: ProjectModel,
    *,
    endpoint_id: uuid.UUID,
    expected_generation: int,
    owner: EndpointOwner,
    port: Optional[int] = None,
) -> EndpointSlotModel:
    """Keep generation; bump route_revision; re-resolve target (recoverable restart)."""
    _require_enabled()
    now = get_current_datetime()
    slot = await get_endpoint_for_update(session, project.id, endpoint_id)

    if slot.generation != expected_generation:
        raise GenerationMismatch()
    if slot.state not in (
        EndpointState.ACTIVE.value,
        EndpointState.RECOVERING.value,
        EndpointState.BINDING.value,
    ):
        raise EndpointNotReusable(f"cannot recover from state {slot.state}")

    target = await resolve_trusted_target(session, project.id, owner, port=port)
    slot.route_revision += 1
    slot.owner_job_id = owner.job_id
    slot.desired_target = target_to_json(target)
    slot.desired_action = EndpointDesiredAction.UPSERT.value
    slot.state = EndpointState.RECOVERING.value
    slot.updated_at = now
    await session.flush()
    metrics.incr("endpoint_recover")
    return slot


async def release_endpoint(
    session: AsyncSession,
    project: ProjectModel,
    *,
    endpoint_id: uuid.UUID,
    expected_generation: int,
    reason: str = "session_completed",
    quarantine_seconds: Optional[int] = None,
) -> EndpointSlotModel:
    """Drain → remove route desired → quarantine after ACKs (reconciler finishes)."""
    _require_enabled()
    now = get_current_datetime()
    slot = await get_endpoint_for_update(session, project.id, endpoint_id)

    if slot.generation != expected_generation:
        raise GenerationMismatch()
    if slot.state in (
        EndpointState.AVAILABLE.value,
        EndpointState.QUARANTINED.value,
        EndpointState.RELEASING.value,
    ):
        return slot

    q_secs = quarantine_seconds
    if q_secs is None:
        q_secs = settings.ENDPOINT_QUARANTINE_SECONDS

    slot.desired_action = EndpointDesiredAction.DRAIN.value
    slot.state = EndpointState.DRAINING.value
    slot.drain_deadline_at = now + timedelta(seconds=30)
    slot.updated_at = now
    # Stash quarantine duration via quarantine_until tentatively; reconciler
    # moves to RELEASING/REMOVE then QUARANTINED after ACKs.
    slot.quarantine_until = now + timedelta(seconds=q_secs)
    slot.last_error = reason

    result = await session.execute(
        select(EndpointBindingModel).where(
            EndpointBindingModel.endpoint_id == slot.id,
            EndpointBindingModel.generation == slot.generation,
            EndpointBindingModel.released_at.is_(None),
        )
    )
    for binding in result.scalars().all():
        binding.released_at = now
        binding.release_reason = reason

    await session.flush()
    metrics.incr("endpoint_release")
    logger.info("Releasing endpoint %s gen=%s reason=%s", slot.hostname, slot.generation, reason)
    return slot


async def force_release_endpoint(
    session: AsyncSession,
    project: ProjectModel,
    *,
    endpoint_id: uuid.UUID,
    reason: str = "admin_force_release",
) -> EndpointSlotModel:
    _require_enabled()
    slot = await get_endpoint_for_update(session, project.id, endpoint_id)
    return await release_endpoint(
        session,
        project,
        endpoint_id=endpoint_id,
        expected_generation=slot.generation,
        reason=reason,
    )


async def mark_active_after_acks(slot: EndpointSlotModel) -> None:
    now = get_current_datetime()
    if slot.state in (EndpointState.BINDING.value, EndpointState.RECOVERING.value):
        slot.state = EndpointState.ACTIVE.value
        slot.updated_at = now
        metrics.incr("endpoint_active")


async def advance_release_after_drain(slot: EndpointSlotModel) -> None:
    """Move draining → releasing (desired remove) after drain window."""
    now = get_current_datetime()
    if slot.state != EndpointState.DRAINING.value:
        return
    if slot.drain_deadline_at is not None and slot.drain_deadline_at > now:
        return
    slot.desired_action = EndpointDesiredAction.REMOVE.value
    slot.state = EndpointState.RELEASING.value
    slot.auth_epoch = revoke_epoch(slot.auth_epoch)
    slot.updated_at = now


async def finalize_release_after_acks(slot: EndpointSlotModel) -> None:
    """After remove ACKs: clear ownership and quarantine (or AVAILABLE)."""
    now = get_current_datetime()
    if slot.state != EndpointState.RELEASING.value:
        return
    slot.owner_session_id = None
    slot.owner_run_id = None
    slot.owner_job_id = None
    slot.replica_group = None
    slot.replica_index = None
    slot.desired_target = None
    slot.desired_action = EndpointDesiredAction.REMOVE.value
    slot.drain_deadline_at = None
    if slot.quarantine_until is not None and slot.quarantine_until > now:
        slot.state = EndpointState.QUARANTINED.value
    else:
        slot.state = EndpointState.AVAILABLE.value
        slot.quarantine_until = None
    slot.updated_at = now
    metrics.incr("endpoint_released")


def get_desired_target(slot: EndpointSlotModel):
    return target_from_json(slot.desired_target)
