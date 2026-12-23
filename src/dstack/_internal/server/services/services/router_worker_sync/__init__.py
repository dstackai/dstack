"""
Sync of service router workers, done by `ServiceRouterWorkerSyncPipeline`: which runs it
processes, and their sync rows. The router-specific parts are in the `smg` and `dynamo` modules.
"""

import uuid
from datetime import datetime
from typing import Optional, TypedDict

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

import dstack._internal.utils.common as common_utils
from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.routers import RouterType
from dstack._internal.core.models.runs import RunSpec
from dstack._internal.server.models import RunModel, ServiceRouterWorkerSyncModel


def get_synced_router_type(run_spec: RunSpec) -> Optional[RouterType]:
    """
    Returns the type of the run's router if `ServiceRouterWorkerSyncPipeline` processes the run.
    It registers SMG workers with the router and opens their routable gates. It only opens the
    routable gates of Dynamo workers, so Dynamo runs are processed only if they have workers.
    """
    configuration = run_spec.configuration
    if not isinstance(configuration, ServiceConfiguration):
        return None
    router_group = next((g for g in configuration.replica_groups if g.router is not None), None)
    if router_group is None or router_group.router is None:
        return None
    router_type = router_group.router.type
    if router_type == RouterType.DYNAMO and not configuration.worker_replica_groups:
        return None
    return router_type


async def ensure_service_router_worker_sync_row(
    session: AsyncSession,
    run_model: RunModel,
    run_spec: RunSpec,
) -> None:
    if get_synced_router_type(run_spec) is None:
        return
    res = await session.execute(
        select(ServiceRouterWorkerSyncModel).where(
            ServiceRouterWorkerSyncModel.run_id == run_model.id
        )
    )
    sync_row = res.scalar_one_or_none()
    now = common_utils.get_current_datetime()
    if sync_row is not None:
        if sync_row.deleted:
            # If a re-apply makes the run need the sync again, e.g. by reintroducing the router
            # replica group, reactivate the existing sync row so the background pipeline resumes.
            update_map = _reactivate_sync_row_update_map(now=now)
            await session.execute(
                update(ServiceRouterWorkerSyncModel)
                .where(ServiceRouterWorkerSyncModel.id == sync_row.id)
                .values(**update_map)
            )
        return
    session.add(
        ServiceRouterWorkerSyncModel(
            id=uuid.uuid4(),
            run_id=run_model.id,
            deleted=False,
            created_at=now,
            last_processed_at=now,
        )
    )


class _SyncRowUpdateMap(TypedDict, total=False):
    deleted: bool
    last_processed_at: datetime
    lock_expires_at: Optional[datetime]
    lock_token: Optional[uuid.UUID]
    lock_owner: Optional[str]


def _reactivate_sync_row_update_map(*, now: datetime) -> _SyncRowUpdateMap:
    return {
        "deleted": False,
        "last_processed_at": now,
        "lock_expires_at": None,
        "lock_token": None,
        "lock_owner": None,
    }
