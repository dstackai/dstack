import asyncio
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Awaitable, Callable, Optional, Sequence

import httpx2
from httpx2 import HTTPStatusError
from sqlalchemy import and_, delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import (
    InstrumentedAttribute,
    aliased,
    joinedload,
    load_only,
    raiseload,
    with_loader_criteria,
)
from sqlalchemy.sql.base import ExecutableOption

from dstack._internal.core.backends.base.compute import (
    ComputeWithGatewayLoadBalancerSupport,
    ComputeWithGatewaySupport,
)
from dstack._internal.core.errors import BackendError, GatewayError
from dstack._internal.core.models.common import validate_json_extra_ignore
from dstack._internal.core.models.gateways import GatewayReplicaStatus, GatewayStatus
from dstack._internal.core.models.instances import RemoteConnectionInfo
from dstack._internal.core.models.runs import JobSpec, JobStatus, ServiceSpec
from dstack._internal.proxy.gateway.schemas.registry import (
    ImportListItem,
    ReplicaProxyJumpKeyUpdate,
)
from dstack._internal.proxy.gateway.schemas.services import ServiceListItem
from dstack._internal.proxy.gateway.schemas.state import StateSummaryResponse
from dstack._internal.proxy.lib.services.service_connection import (
    REPLICA_DRAIN_GRACE_PERIOD,
    REPLICA_DRAIN_TIMEOUT,
)
from dstack._internal.server import settings
from dstack._internal.server.background.pipeline_tasks.base import (
    Fetcher,
    Heartbeater,
    ItemUpdateMap,
    Pipeline,
    PipelineItem,
    Worker,
    log_lock_token_changed_after_processing,
    log_lock_token_mismatch,
    resolve_now_placeholders,
    set_processed_update_map_fields,
    set_unlock_update_map_fields,
)
from dstack._internal.server.db import get_db, get_session_ctx
from dstack._internal.server.models import (
    BackendModel,
    ExportedModelModel,
    ExportModel,
    GatewayModel,
    GatewayReplicaModel,
    ImportModel,
    InstanceModel,
    JobModel,
    ProjectModel,
    RunModel,
    ServiceRegistrationModel,
    ServiceReplicaRegistrationModel,
)
from dstack._internal.server.services import events
from dstack._internal.server.services import gateways as gateways_services
from dstack._internal.server.services.backends import cache as backends_cache
from dstack._internal.server.services.exported_models import (
    can_serve_importer_projects,
    get_running_service_filters,
    get_service_model,
)
from dstack._internal.server.services.exports import are_exports_enabled
from dstack._internal.server.services.gateways import (
    get_gateway_configuration,
    get_gateway_lb_configuration,
    get_gateway_replica_configuration,
)
from dstack._internal.server.services.gateways.client import GatewayClient
from dstack._internal.server.services.gateways.connection import GatewayConnection
from dstack._internal.server.services.gateways.pool import gateway_connections_pool
from dstack._internal.server.services.instances import get_instance_remote_connection_info
from dstack._internal.server.services.jobs import job_model_to_job_submission
from dstack._internal.server.services.locking import get_locker
from dstack._internal.server.services.logging import fmt
from dstack._internal.server.services.pipelines import PipelineHinterProtocol
from dstack._internal.server.services.runs import get_run_spec
from dstack._internal.server.services.services import (
    should_configure_gateway_endpoint_https_on_gateway_replica,
    should_configure_service_https_on_gateway_replica,
)
from dstack._internal.server.utils import tracing
from dstack._internal.utils import ssh as ssh_utils
from dstack._internal.utils.common import get_current_datetime, get_or_error, run_async
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


@dataclass
class GatewayReplicaPipelineItem(PipelineItem):
    status: GatewayReplicaStatus


class GatewayReplicaPipeline(Pipeline[GatewayReplicaPipelineItem]):
    def __init__(
        self,
        workers_num: int = 10,
        queue_lower_limit_factor: float = 0.5,
        queue_upper_limit_factor: float = 2.0,
        min_processing_interval: timedelta = timedelta(seconds=15),
        lock_timeout: timedelta = timedelta(seconds=30),
        heartbeat_trigger: timedelta = timedelta(seconds=15),
        *,
        pipeline_hinter: PipelineHinterProtocol,
    ) -> None:
        super().__init__(
            workers_num=workers_num,
            queue_lower_limit_factor=queue_lower_limit_factor,
            queue_upper_limit_factor=queue_upper_limit_factor,
            min_processing_interval=min_processing_interval,
            lock_timeout=lock_timeout,
            heartbeat_trigger=heartbeat_trigger,
        )
        self.__heartbeater = Heartbeater[GatewayReplicaPipelineItem](
            model_type=GatewayReplicaModel,
            lock_timeout=self._lock_timeout,
            heartbeat_trigger=self._heartbeat_trigger,
        )
        self.__fetcher = GatewayReplicaFetcher(
            queue=self._queue,
            queue_desired_minsize=self._queue_desired_minsize,
            min_processing_interval=self._min_processing_interval,
            lock_timeout=self._lock_timeout,
            heartbeater=self._heartbeater,
        )
        self.__workers = [
            GatewayReplicaWorker(
                queue=self._queue,
                heartbeater=self._heartbeater,
                pipeline_hinter=pipeline_hinter,
            )
            for _ in range(self._workers_num)
        ]

    @property
    def hint_fetch_model_name(self) -> str:
        return GatewayReplicaModel.__name__

    @property
    def _heartbeater(self) -> Heartbeater[GatewayReplicaPipelineItem]:
        return self.__heartbeater

    @property
    def _fetcher(self) -> Fetcher[GatewayReplicaPipelineItem]:
        return self.__fetcher

    @property
    def _workers(self) -> Sequence["GatewayReplicaWorker"]:
        return self.__workers


class GatewayReplicaFetcher(Fetcher[GatewayReplicaPipelineItem]):
    def __init__(
        self,
        queue: asyncio.Queue[GatewayReplicaPipelineItem],
        queue_desired_minsize: int,
        min_processing_interval: timedelta,
        lock_timeout: timedelta,
        heartbeater: Heartbeater[GatewayReplicaPipelineItem],
        queue_check_delay: float = 1.0,
    ) -> None:
        super().__init__(
            queue=queue,
            queue_desired_minsize=queue_desired_minsize,
            min_processing_interval=min_processing_interval,
            lock_timeout=lock_timeout,
            heartbeater=heartbeater,
            queue_check_delay=queue_check_delay,
        )

    @tracing.instrument_pipeline_task("GatewayReplicaFetcher.fetch")
    async def fetch(self, limit: int) -> list[GatewayReplicaPipelineItem]:
        replica_lock, _ = get_locker(get_db().dialect_name).get_lockset(
            GatewayReplicaModel.__tablename__
        )
        async with replica_lock:
            async with get_session_ctx() as session:
                now = get_current_datetime()
                res = await session.execute(
                    select(GatewayReplicaModel)
                    .outerjoin(
                        GatewayModel,
                        or_(
                            GatewayModel.id == GatewayReplicaModel.gateway_id,
                            GatewayModel.gateway_replica_id == GatewayReplicaModel.id,
                        ),
                    )
                    .where(
                        GatewayReplicaModel.deleted == False,
                        or_(
                            GatewayReplicaModel.status.in_(
                                [
                                    GatewayReplicaStatus.SUBMITTED,
                                    GatewayReplicaStatus.PROVISIONING,
                                    GatewayReplicaStatus.RUNNING,
                                    GatewayReplicaStatus.TERMINATING,
                                ]
                            ),
                        ),
                        or_(
                            GatewayReplicaModel.last_processed_at
                            <= now - self._min_processing_interval,
                            GatewayReplicaModel.last_processed_at
                            == GatewayReplicaModel.created_at,
                            GatewayReplicaModel.skip_min_processing_interval == True,
                        ),
                        or_(
                            GatewayReplicaModel.lock_expires_at.is_(None),
                            GatewayReplicaModel.lock_expires_at < now,
                        ),
                        or_(
                            GatewayReplicaModel.lock_owner.is_(None),
                            GatewayReplicaModel.lock_owner == GatewayReplicaPipeline.__name__,
                        ),
                    )
                    .order_by(GatewayReplicaModel.last_processed_at.asc())
                    .limit(limit)
                    .with_for_update(skip_locked=True, key_share=True, of=GatewayReplicaModel)
                    .options(
                        load_only(
                            GatewayReplicaModel.id,
                            GatewayReplicaModel.lock_token,
                            GatewayReplicaModel.lock_expires_at,
                            GatewayReplicaModel.status,
                            GatewayReplicaModel.skip_min_processing_interval,
                        )
                    )
                )
                replica_models = list(res.scalars().all())
                lock_expires_at = get_current_datetime() + self._lock_timeout
                lock_token = uuid.uuid4()
                items = []
                for replica_model in replica_models:
                    prev_lock_expired = replica_model.lock_expires_at is not None
                    replica_model.lock_expires_at = lock_expires_at
                    replica_model.lock_token = lock_token
                    replica_model.lock_owner = GatewayReplicaPipeline.__name__
                    replica_model.skip_min_processing_interval = False
                    items.append(
                        GatewayReplicaPipelineItem(
                            __tablename__=GatewayReplicaModel.__tablename__,
                            id=replica_model.id,
                            lock_expires_at=lock_expires_at,
                            lock_token=lock_token,
                            prev_lock_expired=prev_lock_expired,
                            status=replica_model.status,
                        )
                    )
                await session.commit()
        return items


class GatewayReplicaWorker(Worker[GatewayReplicaPipelineItem]):
    def __init__(
        self,
        queue: asyncio.Queue[GatewayReplicaPipelineItem],
        heartbeater: Heartbeater[GatewayReplicaPipelineItem],
        pipeline_hinter: PipelineHinterProtocol,
    ) -> None:
        super().__init__(
            queue=queue,
            heartbeater=heartbeater,
            pipeline_hinter=pipeline_hinter,
        )

    @tracing.instrument_pipeline_task("GatewayReplicaWorker.process")
    async def process(self, item: GatewayReplicaPipelineItem):
        if item.status == GatewayReplicaStatus.SUBMITTED:
            await _process_submitted_item(item)
        elif item.status == GatewayReplicaStatus.PROVISIONING:
            await _process_provisioning_item(item)
        elif item.status == GatewayReplicaStatus.RUNNING:
            await _process_running_item(item)
        elif item.status == GatewayReplicaStatus.TERMINATING:
            await _process_terminating_item(item)


class _GatewayReplicaUpdateMap(ItemUpdateMap, total=False):
    status: GatewayReplicaStatus
    status_message: Optional[str]
    active: bool
    deleted: bool
    instance_id: Optional[str]
    ip_address: Optional[str]
    region: Optional[str]
    backend_data: Optional[str]


_REPLICA_FIELDS_MIN: list[InstrumentedAttribute[Any]] = [
    GatewayReplicaModel.id,
    GatewayReplicaModel.lock_token,
    GatewayReplicaModel.status,
    GatewayReplicaModel.replica_num,
    GatewayReplicaModel.name,
]

_GATEWAY_FIELDS_MIN: list[InstrumentedAttribute[Any]] = [
    GatewayModel.id,
    GatewayModel.name,
    GatewayModel.to_be_deleted,
    GatewayModel.status,
    GatewayModel.project_id,
]


async def _load_gateway_replica(
    item: GatewayReplicaPipelineItem,
    replica_fields: list[InstrumentedAttribute[Any]],
    gateway_fields: list[InstrumentedAttribute[Any]],
    load_backends: bool = False,
    load_gateway_project: bool = False,
    load_gateway_backend_type: bool = False,
) -> Optional[GatewayReplicaModel]:
    def build_gateway_options(
        gateway_attr: InstrumentedAttribute[GatewayModel | None],
    ) -> list[ExecutableOption]:
        gateway_load = joinedload(gateway_attr).load_only(*gateway_fields)
        options: list[ExecutableOption] = [gateway_load]
        if load_gateway_project or load_backends:
            project_load = gateway_load.joinedload(GatewayModel.project)
            if load_backends:
                project_load = project_load.selectinload(ProjectModel.backends)
            options.append(project_load)
        if load_gateway_backend_type:
            options.append(
                gateway_load.joinedload(GatewayModel.backend).load_only(BackendModel.type)
            )
        return options

    async with get_session_ctx() as session:
        stmt = (
            select(GatewayReplicaModel)
            .where(
                GatewayReplicaModel.id == item.id,
                GatewayReplicaModel.lock_token == item.lock_token,
            )
            .options(
                load_only(*replica_fields),
                *build_gateway_options(GatewayReplicaModel.gateway),
                *build_gateway_options(GatewayReplicaModel.legacy_gateway),
            )
        )
        res = await session.execute(stmt)
        replica_model = res.unique().scalar_one_or_none()

    if replica_model is None:
        log_lock_token_mismatch(logger, item)
        return None
    return replica_model


def _get_loaded_gateway_model(replica_model: GatewayReplicaModel) -> Optional[GatewayModel]:
    gateway_model = replica_model.gateway or replica_model.legacy_gateway
    if gateway_model is None:
        logger.error("Gateway replica %s is not attached to a gateway", replica_model.id)
    return gateway_model


def _mark_terminating_if_needed(
    gateway_model: GatewayModel, replica_model: GatewayReplicaModel
) -> Optional[_GatewayReplicaUpdateMap]:
    if gateway_model.to_be_deleted or gateway_model.status == GatewayStatus.FAILED:
        status_message = None
    elif replica_model.scale_in:
        status_message = "Scaled in"
    else:
        return
    if replica_model.status == GatewayReplicaStatus.SUBMITTED:
        new_status = GatewayReplicaStatus.TERMINATED
        deleted = True
    else:
        new_status = GatewayReplicaStatus.TERMINATING
        deleted = False
    update_map = _GatewayReplicaUpdateMap(status=new_status, active=False, deleted=deleted)
    if status_message:
        update_map["status_message"] = status_message
    return update_map


# TODO: Consider refactoring the pipeline for consistency with other pipelines - split into process
# and apply phases instead of calling the `_commit_update()` helper from everywhere
async def _commit_update(
    item: GatewayReplicaPipelineItem,
    replica_model: GatewayReplicaModel,
    update_map: _GatewayReplicaUpdateMap,
) -> None:
    async with get_session_ctx() as session:
        await _apply_update(session, item, replica_model, update_map)


async def _apply_update(
    session: AsyncSession,
    item: GatewayReplicaPipelineItem,
    replica_model: GatewayReplicaModel,
    update_map: _GatewayReplicaUpdateMap,
) -> bool:
    set_processed_update_map_fields(update_map)
    set_unlock_update_map_fields(update_map)
    now = get_current_datetime()
    resolve_now_placeholders(update_map, now=now)
    res = await session.execute(
        update(GatewayReplicaModel)
        .where(
            GatewayReplicaModel.id == replica_model.id,
            GatewayReplicaModel.lock_token == replica_model.lock_token,
        )
        .values(**update_map)
        .returning(GatewayReplicaModel.id)
    )
    updated_ids = list(res.scalars().all())
    if len(updated_ids) == 0:
        log_lock_token_changed_after_processing(logger, item)
        return False
    gateways_services.emit_gateway_replica_status_change_event(
        session=session,
        replica_model=replica_model,
        old_status=replica_model.status,
        new_status=update_map.get("status", replica_model.status),
        status_message=update_map.get("status_message"),
    )
    if update_map.get("deleted"):
        await session.execute(
            delete(ServiceRegistrationModel).where(
                ServiceRegistrationModel.gateway_replica_id == replica_model.id
            )
        )
        await session.execute(
            delete(ServiceReplicaRegistrationModel).where(
                ServiceReplicaRegistrationModel.gateway_replica_id == replica_model.id
            )
        )
    return True


async def _process_submitted_item(item: GatewayReplicaPipelineItem):
    replica_model = await _load_gateway_replica(
        item,
        replica_fields=_REPLICA_FIELDS_MIN
        + [
            GatewayReplicaModel.backend_id,
            GatewayReplicaModel.configuration,
            GatewayReplicaModel.ssh_public_key,
            GatewayReplicaModel.scale_in,
        ],
        gateway_fields=_GATEWAY_FIELDS_MIN
        + [
            GatewayModel.configuration,
            GatewayModel.region,
            GatewayModel.wildcard_domain,
            GatewayModel.backend_data,
        ],
        load_backends=True,
        load_gateway_backend_type=True,
    )
    if replica_model is None:
        return
    gateway_model = _get_loaded_gateway_model(replica_model)
    if gateway_model is None:
        await _commit_update(item, replica_model, update_map={})
        return
    if update_map := _mark_terminating_if_needed(gateway_model, replica_model):
        await _commit_update(item, replica_model, update_map=update_map)
        return
    update_map = await _provision_gateway_replica(gateway_model, replica_model)
    await _commit_update(item, replica_model, update_map)


async def _provision_gateway_replica(
    gateway_model: GatewayModel,
    replica_model: GatewayReplicaModel,
) -> _GatewayReplicaUpdateMap:
    async with backends_cache.lease_project_backend_by_id(
        project=gateway_model.project, backend_id=replica_model.backend_id
    ) as backend:
        if backend is None:
            return _GatewayReplicaUpdateMap(
                status=GatewayReplicaStatus.TERMINATED,
                status_message="Backend not available",
                active=False,
                deleted=True,
            )
        compute = backend.compute()
        assert isinstance(compute, ComputeWithGatewaySupport)
        replica_configuration = get_gateway_replica_configuration(replica_model, gateway_model)

        logger.debug("%s: creating gateway replica", fmt(replica_model))
        try:
            gpd = await run_async(
                compute.create_gateway_replica, replica_configuration, gateway_model.backend_data
            )
        except BackendError as e:
            status_message = f"Backend error: {repr(e)}"
            if len(e.args) > 0:
                status_message = str(e.args[0])
            return _GatewayReplicaUpdateMap(
                status=GatewayReplicaStatus.TERMINATED,
                status_message=status_message,
                active=False,
                deleted=True,
            )
        except Exception:
            logger.exception(
                "%s: unexpected error when creating gateway replica", fmt(replica_model)
            )
            return _GatewayReplicaUpdateMap(
                status=GatewayReplicaStatus.TERMINATED,
                status_message="Unexpected error",
                active=False,
                deleted=True,
            )

    return _GatewayReplicaUpdateMap(
        status=GatewayReplicaStatus.PROVISIONING,
        active=True,
        instance_id=gpd.instance_id,
        ip_address=gpd.ip_address,
        region=gpd.region,
        backend_data=gpd.backend_data,
    )


async def _process_provisioning_item(item: GatewayReplicaPipelineItem):
    replica_model = await _load_gateway_replica(
        item,
        replica_fields=_REPLICA_FIELDS_MIN
        + [
            GatewayReplicaModel.ip_address,
            GatewayReplicaModel.ssh_private_key,
            GatewayReplicaModel.scale_in,
            GatewayReplicaModel.instance_id,
            GatewayReplicaModel.backend_id,
            GatewayReplicaModel.configuration,
            GatewayReplicaModel.region,
        ],
        gateway_fields=_GATEWAY_FIELDS_MIN
        + [
            GatewayModel.configuration,
            GatewayModel.region,
            GatewayModel.wildcard_domain,
            GatewayModel.hostname,
            GatewayModel.backend_data,
        ],
        load_backends=True,
        load_gateway_backend_type=True,
    )
    if replica_model is None:
        return
    gateway_model = _get_loaded_gateway_model(replica_model)
    if gateway_model is None:
        await _commit_update(item, replica_model, update_map={})
        return
    if update_map := _mark_terminating_if_needed(gateway_model, replica_model):
        await _commit_update(item, replica_model, update_map=update_map)
        return
    if _is_legacy_aws_acm_gateway_with_pending_migration(gateway_model):
        await _commit_update(item, replica_model, update_map={})
        return
    connection, error = await _connect_to_gateway_replica(replica_model)
    if connection is None:
        await _commit_update(
            item,
            replica_model,
            _GatewayReplicaUpdateMap(
                status=GatewayReplicaStatus.TERMINATING, status_message=error, active=False
            ),
        )
        return

    # Sync before the replica gets traffic from the load balancer, so that it serves
    # all services from the start. Fatal, like the other provisioning steps.
    replica_state = await _get_gateway_replica_state(connection, replica_model)
    state_sync = None
    if replica_state is not None:
        state_sync = await _sync_gateway_replica_state(
            connection, gateway_model, replica_model, replica_state
        )
    if state_sync is None:
        await _commit_update(
            item,
            replica_model,
            _GatewayReplicaUpdateMap(
                status=GatewayReplicaStatus.TERMINATING,
                status_message="Failed to sync gateway replica state",
                active=False,
            ),
        )
        return

    if gateway_model.hostname is not None:
        reg_error = await _register_replica_with_load_balancer(gateway_model, replica_model)
        if reg_error is not None:
            await _commit_update(
                item,
                replica_model,
                _GatewayReplicaUpdateMap(
                    status=GatewayReplicaStatus.TERMINATING,
                    status_message=reg_error,
                    active=False,
                ),
            )
            return

    async with get_session_ctx() as session:
        if not await _apply_update(
            session,
            item,
            replica_model,
            _GatewayReplicaUpdateMap(status=GatewayReplicaStatus.RUNNING, active=True),
        ):
            return
        await _save_state_sync(session, replica_model, state_sync)


async def _register_replica_with_load_balancer(
    gateway_model: GatewayModel,
    replica_model: GatewayReplicaModel,
) -> Optional[str]:
    """Registers the replica instance with the gateway's load balancer.
    Returns an error message on failure, None on success.
    """
    if replica_model.instance_id is None:
        return "instance_id is None, cannot register with load balancer"
    async with backends_cache.lease_project_backend_by_id(
        project=gateway_model.project, backend_id=replica_model.backend_id
    ) as backend:
        if backend is None:
            return "Backend not available"
        compute = backend.compute()
        if not isinstance(compute, ComputeWithGatewayLoadBalancerSupport):
            return "Backend does not support load balancer operations"
        lb_configuration = get_gateway_lb_configuration(gateway_model)
        try:
            await run_async(
                compute.register_gateway_replica_with_load_balancer,
                replica_model.instance_id,
                lb_configuration,
                gateway_model.backend_data,
            )
        except Exception:
            logger.exception("%s: error registering with load balancer", fmt(replica_model))
            return "Error registering with load balancer"
    logger.info("%s: registered with load balancer", fmt(replica_model))
    return None


async def _connect_to_gateway_replica(
    gateway_replica: GatewayReplicaModel,
) -> tuple[Optional[GatewayConnection], Optional[str]]:
    """Returns the connection on success, or `None` and an error message on failure."""
    logger.debug("%s: connecting to gateway replica", fmt(gateway_replica))
    # TODO: do only one connection/configuration attempt per pipeline tick.
    # Blocking on connect_to_gateway_replica_with_retry and wait_for_gateway_replica_app now has
    # these cons:
    # - cannot terminate the gateway replica before it is provisioned because the DB model is locked
    # - connection retry counter is reset on server restart
    # - only one server replica is processing the gateway replica
    connection = await gateways_services.connect_to_gateway_replica_with_retry(gateway_replica)
    if connection is None:
        return None, "Failed to connect to gateway replica"
    try:
        await gateways_services.wait_for_gateway_replica_app(connection)
    except Exception:
        logger.exception("%s: gateway replica app is not available", fmt(gateway_replica))
        return None, "Gateway replica app is not available"
    logger.info("%s: gateway replica connected", fmt(gateway_replica))
    return connection, None


async def _process_running_item(item: GatewayReplicaPipelineItem):
    replica_model = await _load_gateway_replica(
        item,
        replica_fields=_REPLICA_FIELDS_MIN
        + [
            GatewayReplicaModel.scale_in,
            GatewayReplicaModel.ip_address,
            GatewayReplicaModel.ssh_private_key,
            GatewayReplicaModel.region,
        ],
        gateway_fields=_GATEWAY_FIELDS_MIN
        + [
            GatewayModel.configuration,
            GatewayModel.region,
            GatewayModel.wildcard_domain,
        ],
        load_gateway_project=True,
        load_gateway_backend_type=True,
    )
    if replica_model is None:
        return
    gateway_model = _get_loaded_gateway_model(replica_model)
    if gateway_model is None:
        await _commit_update(item, replica_model, update_map={})
        return
    if update_map := _mark_terminating_if_needed(gateway_model, replica_model):
        await _commit_update(item, replica_model, update_map=update_map)
        return
    try:
        connection = await gateway_connections_pool.get_or_add(
            hostname=get_or_error(replica_model.ip_address),
            id_rsa=replica_model.ssh_private_key,
        )
    except Exception as e:
        logger.warning("%s: failed to connect to gateway: %s", fmt(replica_model), e)
        await _commit_update(item, replica_model, update_map={})
        return
    replica_state = await _get_gateway_replica_state(connection, replica_model)
    if replica_state is None:
        await _commit_update(item, replica_model, update_map={})
        return
    await _run_process_running_gateway_replica_hooks(replica_model, connection)
    state_sync = await _sync_gateway_replica_state(
        connection, gateway_model, replica_model, replica_state
    )
    if state_sync is None:
        await _commit_update(item, replica_model, update_map={})
        return
    async with get_session_ctx() as session:
        if not await _apply_update(session, item, replica_model, update_map={}):
            return
        await _save_state_sync(session, replica_model, state_sync)


_PROCESS_RUNNING_GATEWAY_REPLICA_HOOKS: list[
    Callable[[uuid.UUID, GatewayConnection], Awaitable[None]]
] = []


def register_process_running_gateway_replica_hook(
    func: Callable[[uuid.UUID, GatewayConnection], Awaitable[None]],
):
    """
    Registers `func` to be called with the ID of a running gateway replica and the connection
    to it each time `GatewayReplicaPipeline` processes the replica and the replica responds.

    The pipeline keeps the replica locked during the call, so server replicas do not call `func`
    for the same gateway replica at once, unless the lock expires. `func` should not take long,
    since the replica's services are synced only after it returns. If `func` raises,
    the error is logged, and the replica is processed further.
    """
    _PROCESS_RUNNING_GATEWAY_REPLICA_HOOKS.append(func)


async def _run_process_running_gateway_replica_hooks(
    replica_model: GatewayReplicaModel, connection: GatewayConnection
) -> None:
    for hook in _PROCESS_RUNNING_GATEWAY_REPLICA_HOOKS:
        try:
            await hook(replica_model.id, connection)
        except Exception:
            logger.exception("%s: process running gateway replica hook failed", fmt(replica_model))


@dataclass
class _GatewayReplicaState:
    state_summary: Optional[StateSummaryResponse]
    """`None` for gateways that cannot report it. The config is not synced then."""
    services: list[ServiceListItem]
    imports: Optional[list[ImportListItem]]
    """`None` if the imports are not synced."""


async def _get_gateway_replica_state(
    connection: GatewayConnection, replica_model: GatewayReplicaModel
) -> Optional[_GatewayReplicaState]:
    """Returns `None` if the state cannot be fetched."""
    async with connection.client() as client:
        try:
            state_summary = await client.get_state_summary()
            if state_summary is not None:
                services = state_summary.services
            else:
                services = await client.list_services()
        except Exception as e:
            if isinstance(e, HTTPStatusError) and e.response.status_code == 404:
                logger.warning(
                    (
                        "%s: got error 404 when listing services, which indicates a"
                        " pre-0.21.0 gateway. Skipping state sync until the gateway is updated"
                    ),
                    fmt(replica_model),
                )
            else:
                logger.warning("%s: failed to get gateway state: %r", fmt(replica_model), e)
            return None
        # Imports are synced only where exports are enabled.
        imports = None
        if are_exports_enabled():
            imports = await _list_imports(client, replica_model)
    return _GatewayReplicaState(state_summary=state_summary, services=services, imports=imports)


async def _list_imports(
    client: GatewayClient, replica_model: GatewayReplicaModel
) -> Optional[list[ImportListItem]]:
    """Returns `None` if the imports cannot be listed. They are not synced then."""
    try:
        return await client.list_imports()
    except Exception as e:
        if isinstance(e, HTTPStatusError) and e.response.status_code == 404:
            logger.debug(
                (
                    "%s: got error 404 when listing imports, which indicates a gateway"
                    " that is not updated yet. Skipping imports sync until the gateway is updated"
                ),
                fmt(replica_model),
            )
        else:
            logger.warning("%s: failed to list imports: %r", fmt(replica_model), e)
        return None


@dataclass
class _PerformedStateSync:
    """A state sync performed on the gateway replica, to be saved to the DB."""

    initially_registered_services: list[ServiceListItem]
    run_models_by_id: dict[uuid.UUID, RunModel]
    job_models_by_id: dict[uuid.UUID, JobModel]
    result: "_StateSyncResult"


async def _sync_gateway_replica_state(
    connection: GatewayConnection,
    gateway_model: GatewayModel,
    replica_model: GatewayReplicaModel,
    replica_state: _GatewayReplicaState,
) -> Optional[_PerformedStateSync]:
    """
    Syncs the gateway config, then the services, replicas, and imports.
    Returns `None` if the services were not synced. Failed registrations of individual services
    or replicas do not prevent the sync, they are recorded in the result.
    """
    state_summary = replica_state.state_summary
    if state_summary is not None:
        try:
            config_submitted = await _sync_gateway_config(
                connection, gateway_model, replica_model, state_summary.config_hash
            )
        except Exception as e:
            logger.warning("%s: failed to submit gateway config: %r", fmt(replica_model), e)
            # Do not attempt service registration - we failed to submit the config,
            # so the gateway may attempt to request certificates from the wrong ACME server
            return None
        if config_submitted and state_summary.config_hash is not None:
            # Do nothing else in this pipeline tick - the gateway app may be temporarily down
            # if the OTel config has changed.
            return None
    run_filters = (RunModel.gateway_id == gateway_model.id, *get_running_service_filters())
    job_filters = (JobModel.status == JobStatus.RUNNING, JobModel.registered == True)
    run_fields: list[InstrumentedAttribute[Any]] = [RunModel.id]
    if replica_state.imports is not None:
        # The imports that the replica should have follow from the models of its services.
        run_fields += [RunModel.project_id, RunModel.service_spec]
    stmt = (
        select(RunModel)
        .where(*run_filters)
        .options(
            load_only(*run_fields),
            joinedload(RunModel.jobs).load_only(JobModel.id, JobModel.instance_id),
            with_loader_criteria(JobModel, and_(*job_filters)),
        )
    )
    async with get_session_ctx() as session:
        res = await session.execute(stmt)
        expected_runs = res.scalars().unique().all()
        # Fetch SSH connection data once per instance, not once per service replica.
        # Cloud instances have no remote_connection_info and return no key data.
        res = await session.execute(
            select(InstanceModel.id, InstanceModel.remote_connection_info).where(
                InstanceModel.remote_connection_info.is_not(None),
                InstanceModel.id.in_(
                    select(JobModel.instance_id)
                    .join(RunModel, JobModel.run_id == RunModel.id)
                    .where(*run_filters, *job_filters)
                ),
            )
        )
        instance_connection_info = res.all()
        expected_imports: set[_ImportRef] = set()
        if replica_state.imports is not None:
            expected_imports = await _get_expected_imports(session, gateway_model, expected_runs)

    # Parse keys and compare gateway state without holding a DB connection.
    instance_proxy_jump_public_keys = {}
    for instance_id, connection_info in instance_connection_info:
        rci = validate_json_extra_ignore(RemoteConnectionInfo, get_or_error(connection_info))
        if rci.ssh_proxy is not None:
            key = get_or_error(rci.ssh_proxy_keys)[0]
            public_key = " ".join(key.public.split()[:2])
            # Existing API requests may provide only the private key.
            if not public_key:
                public_key = await run_async(
                    ssh_utils.get_public_key_from_private_key, get_or_error(key.private)
                )
            instance_proxy_jump_public_keys[instance_id] = public_key
    plan = _plan_state_sync(
        currently_registered=replica_state.services,
        expected=expected_runs,
        instance_proxy_jump_public_keys=instance_proxy_jump_public_keys,
        currently_registered_imports=replica_state.imports,
        expected_imports=expected_imports,
    )
    async with get_session_ctx() as session:
        run_models_by_id, job_models_by_id = await _load_runs_and_jobs_for_state_sync(
            session, plan
        )

    sync_result = await _perform_state_sync(
        connection, gateway_model, replica_model, run_models_by_id, job_models_by_id, plan
    )

    return _PerformedStateSync(
        initially_registered_services=replica_state.services,
        run_models_by_id=run_models_by_id,
        job_models_by_id=job_models_by_id,
        result=sync_result,
    )


async def _save_state_sync(
    session: AsyncSession, replica_model: GatewayReplicaModel, state_sync: _PerformedStateSync
) -> None:
    reconcile_records_result = await _reconcile_registration_records(
        session, replica_model, state_sync.initially_registered_services, state_sync.result
    )
    await _emit_state_sync_events(
        session,
        replica_model,
        state_sync.run_models_by_id,
        state_sync.job_models_by_id,
        state_sync.result,
        reconcile_records_result,
    )


async def _get_expected_imports(
    session: AsyncSession, gateway_model: GatewayModel, expected_runs: Sequence[RunModel]
) -> set["_ImportRef"]:
    """
    Returns the imports that the replicas of the gateway should have: for each of the runs
    that can serve its model to importer projects, one per export of the run's project
    that holds the model and per importer project of that export.

    If a project imports models with the same name from several exports, only the import
    from the oldest export is returned, since a gateway keeps one import per project and name.
    """
    # (project ID, model name) of the services that can serve their models to importer projects
    served_models: set[tuple[uuid.UUID, str]] = set()
    for run_model in expected_runs:
        model = get_service_model(run_model)
        if model is not None and can_serve_importer_projects(model, gateway_model):
            served_models.add((run_model.project_id, model.name))
    if not served_models:
        return set()
    exporter_project_alias = aliased(ProjectModel)
    importer_project_alias = aliased(ProjectModel)
    res = await session.execute(
        select(
            ExportModel.id,
            ExportModel.project_id,
            exporter_project_alias.name,
            ExportedModelModel.name,
            importer_project_alias.name,
        )
        .join(ExportModel.project.of_type(exporter_project_alias))
        .join(ExportModel.exported_models)
        .join(ExportModel.imports)
        .join(ImportModel.project.of_type(importer_project_alias))
        .where(
            ExportModel.project_id.in_({project_id for project_id, _ in served_models}),
            ExportedModelModel.name.in_({name for _, name in served_models}),
            importer_project_alias.deleted == False,
        )
        .order_by(ExportModel.created_at, ExportModel.id)
    )
    rows = res.all()
    # (importer project, model name) -> import
    imports: dict[tuple[str, str], _ImportRef] = {}
    for export_id, project_id, exporter_project_name, model_name, importer_project_name in rows:
        if (project_id, model_name) not in served_models:
            continue
        # The gateway keeps project names in lower case.
        import_ref = _ImportRef(
            importer_project=importer_project_name.lower(),
            export_id=export_id,
            exporter_project=exporter_project_name.lower(),
            name=model_name,
        )
        # The rows start with the oldest export, whose import is the one to stay.
        imports.setdefault((import_ref.importer_project, import_ref.name), import_ref)
    return set(imports.values())


async def _sync_gateway_config(
    connection: GatewayConnection,
    gateway_model: GatewayModel,
    replica_model: GatewayReplicaModel,
    current_config_hash: Optional[str],
) -> bool:
    async with get_session_ctx() as session:
        config = await gateways_services.get_gateway_replica_config(
            session, gateway_model, replica_model
        )
    if config.config_hash == current_config_hash:
        return False
    logger.debug("%s: submitting gateway config", fmt(replica_model))
    async with connection.client() as client:
        await client.submit_gateway_config(config)
    logger.info("%s: gateway config submitted", fmt(replica_model))
    return True


async def _perform_state_sync(
    connection: GatewayConnection,
    gateway_model: GatewayModel,
    replica_model: GatewayReplicaModel,
    run_models_by_id: dict[uuid.UUID, RunModel],
    job_models_by_id: dict[uuid.UUID, JobModel],
    plan: "_StateSyncPlan",
) -> "_StateSyncResult":
    result = _StateSyncResult()
    for service_ref, run_id in plan.set_run_ids.items():
        logger.debug(
            "%s: setting id %s for service %s/%s",
            fmt(replica_model),
            run_id,
            service_ref.project_name,
            service_ref.run_name,
        )
        try:
            async with connection.client() as client:
                await client.set_service_id(
                    project=service_ref.project_name,
                    run_name=service_ref.run_name,
                    run_id=run_id,
                )
        except Exception:
            logger.exception(
                "%s: failed to set id %s for service %s/%s",
                fmt(replica_model),
                run_id,
                service_ref.project_name,
                service_ref.run_name,
            )
            continue
        logger.info(
            "%s: id %s set for service %s/%s",
            fmt(replica_model),
            run_id,
            service_ref.project_name,
            service_ref.run_name,
        )
    for service_ref in plan.unregister_services:
        logger.debug(
            "%s: unregistering service %s/%s",
            fmt(replica_model),
            service_ref.project_name,
            service_ref.run_name,
        )
        try:
            async with connection.client() as client:
                await client.unregister_service(
                    project=service_ref.project_name,
                    run_name=service_ref.run_name,
                )
        except GatewayError as e:
            if service_ref.id is not None:
                result.failed_service_unregistrations[service_ref.id] = e.msg
            else:
                logger.warning(
                    "%s: failed to unregister legacy service %s/%s with unknown ID: %s",
                    fmt(replica_model),
                    service_ref.project_name,
                    service_ref.run_name,
                    e.msg,
                )
            continue
        except Exception:
            logger.exception(
                "%s: failed to unregister service %s/%s",
                fmt(replica_model),
                service_ref.project_name,
                service_ref.run_name,
            )
            if service_ref.id is not None:
                result.failed_service_unregistrations[service_ref.id] = "Unexpected error"
            continue
        if service_ref.id is not None:
            result.unregistered_services.add(service_ref.id)
        else:
            logger.warning(
                "%s: unregistered legacy service %s/%s with unknown ID",
                fmt(replica_model),
                service_ref.project_name,
                service_ref.run_name,
            )
        # Service replicas implicitly unregistered along with the service
        result.unregistered_replicas.update(plan.unregister_replicas.get(service_ref, set()))
    for service_ref, replica_ids in plan.unregister_replicas.items():
        if service_ref.id in result.unregistered_services:
            continue  # already unregistered along with the service
        for replica_id in replica_ids:
            logger.debug(
                "%s: unregistering replica %s for service %s/%s",
                fmt(replica_model),
                replica_id,
                service_ref.project_name,
                service_ref.run_name,
            )
            try:
                async with connection.client() as client:
                    await client.unregister_replica(
                        project=service_ref.project_name,
                        run_name=service_ref.run_name,
                        job_id=replica_id,
                    )
            except GatewayError as e:
                result.failed_replica_unregistrations[replica_id] = e.msg
                continue
            except Exception:
                logger.exception(
                    "%s: failed to unregister replica %s for service %s/%s",
                    fmt(replica_model),
                    replica_id,
                    service_ref.project_name,
                    service_ref.run_name,
                )
                result.failed_replica_unregistrations[replica_id] = "Unexpected error"
                continue
            result.unregistered_replicas.add(replica_id)
    for run_id in plan.register_services:
        run_model = run_models_by_id.get(run_id)
        if run_model is None:
            error_message = "Run not found"
            logger.error(
                "%s: run %s not found, cannot register service", fmt(replica_model), run_id
            )
            result.failed_service_registrations[run_id] = error_message
            continue
        try:
            async with connection.client() as client:
                await _register_service(client, gateway_model, replica_model, run_model)
        except GatewayError as e:
            result.failed_service_registrations[run_id] = e.msg
            continue
        except Exception:
            logger.exception(
                "%s: failed to register service for run %s", fmt(replica_model), run_id
            )
            result.failed_service_registrations[run_id] = "Unexpected error"
            continue
        result.registered_services.add(run_id)
    for run_id, replica_ids in plan.register_replicas.items():
        if run_id in result.failed_service_registrations:
            continue
        run_model = run_models_by_id.get(run_id)
        if run_model is None:
            logger.error(
                "%s: run %s not found, cannot register replicas", fmt(replica_model), run_id
            )
            for replica_id in replica_ids:
                result.failed_replica_registrations[replica_id] = "Run not found"
            continue
        for replica_id in replica_ids:
            job_model = job_models_by_id.get(replica_id)
            if job_model is None:
                logger.error(
                    "%s: job %s not found, cannot register replica", fmt(replica_model), replica_id
                )
                result.failed_replica_registrations[replica_id] = "Job not found"
                continue
            try:
                async with connection.client() as client:
                    await _register_replica(client, replica_model, run_model, job_model)
            except GatewayError as e:
                result.failed_replica_registrations[replica_id] = e.msg
                continue
            except Exception:
                logger.exception(
                    "%s: failed to register replica %s", fmt(replica_model), replica_id
                )
                result.failed_replica_registrations[replica_id] = "Unexpected error"
                continue
            result.registered_replicas.add(replica_id)
    # Imports are registered before the others are unregistered. When the import of a model
    # moves to another export, registering replaces it on the gateway, and unregistering
    # the previous one then changes nothing, so the model stays imported all along.
    # Failures are only logged: the next sync lists the imports and tries again.
    for import_ref in plan.register_imports:
        logger.debug("%s: registering import %s", fmt(replica_model), import_ref)
        try:
            async with connection.client() as client:
                await client.register_import(
                    importer_project=import_ref.importer_project,
                    export_id=import_ref.export_id,
                    exporter_project=import_ref.exporter_project,
                    name=import_ref.name,
                )
        except Exception as e:
            logger.warning(
                "%s: failed to register import %s: %r", fmt(replica_model), import_ref, e
            )
    for import_ref in plan.unregister_imports:
        logger.debug("%s: unregistering import %s", fmt(replica_model), import_ref)
        try:
            async with connection.client() as client:
                await client.unregister_import(
                    importer_project=import_ref.importer_project,
                    export_id=import_ref.export_id,
                    name=import_ref.name,
                )
        except Exception as e:
            logger.warning(
                "%s: failed to unregister import %s: %r", fmt(replica_model), import_ref, e
            )
    # Send all replacements together. The gateway keeps working tunnels open and
    # saves its state once, rather than rewriting the full state for each replica.
    key_updates = []
    for run_id, job_ids in plan.update_replica_proxy_jump_keys.items():
        run = run_models_by_id.get(run_id)
        if run is None:
            continue
        for job_id in job_ids:
            job = job_models_by_id.get(job_id)
            if job is None or job.instance is None:
                continue
            rci = get_instance_remote_connection_info(job.instance)
            if rci is None or rci.ssh_proxy is None:
                continue
            key_updates.append(
                ReplicaProxyJumpKeyUpdate(
                    project_name=run.project.name,
                    run_name=run.run_name,
                    job_id=job_id.hex,
                    ssh_proxy_jump_private_key=get_or_error(
                        get_or_error(rci.ssh_proxy_keys)[0].private
                    ),
                )
            )
    if key_updates:
        try:
            async with connection.client() as client:
                failures = await client.update_replica_proxy_jump_keys(key_updates)
        except Exception as exc:
            logger.warning(
                "%s: could not update service proxy_jump SSH keys: %r", fmt(replica_model), exc
            )
        else:
            for job_id, error in failures.items():
                logger.warning(
                    "%s: could not update replica %s proxy_jump SSH key: %s",
                    fmt(replica_model),
                    job_id,
                    error,
                )
        # Poll actual gateway keys again next time, including after a lost response
        # or a partial failure. No separate retry state is required.
    return result


def _get_or_create_service_registration(
    session: AsyncSession,
    existing_by_id: dict[uuid.UUID, ServiceRegistrationModel],
    run_id: uuid.UUID,
    gateway_replica_id: uuid.UUID,
) -> ServiceRegistrationModel:
    if registration := existing_by_id.get(run_id):
        return registration
    registration = ServiceRegistrationModel(
        run_id=run_id,
        gateway_replica_id=gateway_replica_id,
        register_attempt=0,
        register_status_message=None,
        unregister_attempt=0,
        unregister_status_message=None,
    )
    session.add(registration)
    return registration


def _get_or_create_service_replica_registration(
    session: AsyncSession,
    existing_by_id: dict[uuid.UUID, ServiceReplicaRegistrationModel],
    job_id: uuid.UUID,
    gateway_replica_id: uuid.UUID,
) -> ServiceReplicaRegistrationModel:
    if registration := existing_by_id.get(job_id):
        return registration
    registration = ServiceReplicaRegistrationModel(
        job_id=job_id,
        gateway_replica_id=gateway_replica_id,
        register_attempt=0,
        register_status_message=None,
        unregister_attempt=0,
        unregister_status_message=None,
    )
    session.add(registration)
    return registration


@dataclass
class _ReconcileRegistrationRecordsResult:
    services_with_new_registration_error: set[uuid.UUID] = field(default_factory=set)
    replicas_with_new_registration_error: set[uuid.UUID] = field(default_factory=set)
    services_with_new_unregistration_error: set[uuid.UUID] = field(default_factory=set)
    replicas_with_new_unregistration_error: set[uuid.UUID] = field(default_factory=set)


async def _reconcile_registration_records(
    session: AsyncSession,
    replica_model: GatewayReplicaModel,
    initially_registered: list[ServiceListItem],
    sync_result: "_StateSyncResult",
) -> _ReconcileRegistrationRecordsResult:
    result = _ReconcileRegistrationRecordsResult()
    initially_registered_run_ids = {
        uuid.UUID(s.id) for s in initially_registered if s.id is not None
    }
    initially_registered_replica_ids = {
        uuid.UUID(r.id) for s in initially_registered for r in s.replicas
    }
    registered_run_ids = (
        initially_registered_run_ids - sync_result.unregistered_services
    ) | sync_result.registered_services
    registered_replica_ids = (
        initially_registered_replica_ids - sync_result.unregistered_replicas
    ) | sync_result.registered_replicas

    keep_run_ids = registered_run_ids | sync_result.failed_service_registrations.keys()
    keep_replica_ids = registered_replica_ids | sync_result.failed_replica_registrations.keys()

    await session.execute(
        delete(ServiceRegistrationModel).where(
            ServiceRegistrationModel.gateway_replica_id == replica_model.id,
            ServiceRegistrationModel.run_id.not_in(keep_run_ids),
        )
    )
    await session.execute(
        delete(ServiceReplicaRegistrationModel).where(
            ServiceReplicaRegistrationModel.gateway_replica_id == replica_model.id,
            ServiceReplicaRegistrationModel.job_id.not_in(keep_replica_ids),
        )
    )

    service_registrations_by_run_id: dict[uuid.UUID, ServiceRegistrationModel] = {}
    if keep_run_ids:
        res = await session.execute(
            select(ServiceRegistrationModel).where(
                ServiceRegistrationModel.gateway_replica_id == replica_model.id,
            )
        )
        service_registrations_by_run_id = {r.run_id: r for r in res.scalars().all()}
    replica_registrations_by_job_id: dict[uuid.UUID, ServiceReplicaRegistrationModel] = {}
    if keep_replica_ids:
        res = await session.execute(
            select(ServiceReplicaRegistrationModel).where(
                ServiceReplicaRegistrationModel.gateway_replica_id == replica_model.id,
            )
        )
        replica_registrations_by_job_id = {r.job_id: r for r in res.scalars().all()}

    for run_id in registered_run_ids:
        registration = _get_or_create_service_registration(
            session=session,
            existing_by_id=service_registrations_by_run_id,
            run_id=run_id,
            gateway_replica_id=replica_model.id,
        )
        registration.is_registered = True
        registration.register_attempt = 0
        registration.register_status_message = None
        unregister_error_message = sync_result.failed_service_unregistrations.get(run_id)
        if unregister_error_message is None:
            registration.unregister_attempt = 0
            registration.unregister_status_message = None
        else:
            registration.unregister_attempt += 1
            if unregister_error_message != registration.unregister_status_message:
                registration.unregister_status_message = unregister_error_message
                result.services_with_new_unregistration_error.add(run_id)
    for job_id in registered_replica_ids:
        registration = _get_or_create_service_replica_registration(
            session=session,
            existing_by_id=replica_registrations_by_job_id,
            job_id=job_id,
            gateway_replica_id=replica_model.id,
        )
        registration.is_registered = True
        registration.register_attempt = 0
        registration.register_status_message = None
        unregister_error_message = sync_result.failed_replica_unregistrations.get(job_id)
        if unregister_error_message is None:
            registration.unregister_attempt = 0
            registration.unregister_status_message = None
        else:
            registration.unregister_attempt += 1
            if unregister_error_message != registration.unregister_status_message:
                registration.unregister_status_message = unregister_error_message
                result.replicas_with_new_unregistration_error.add(job_id)
    for run_id, error_message in sync_result.failed_service_registrations.items():
        registration = _get_or_create_service_registration(
            session=session,
            existing_by_id=service_registrations_by_run_id,
            run_id=run_id,
            gateway_replica_id=replica_model.id,
        )
        registration.is_registered = False
        registration.register_attempt += 1
        if error_message != registration.register_status_message:
            registration.register_status_message = error_message
            result.services_with_new_registration_error.add(run_id)
    for job_id, error_message in sync_result.failed_replica_registrations.items():
        registration = _get_or_create_service_replica_registration(
            session=session,
            existing_by_id=replica_registrations_by_job_id,
            job_id=job_id,
            gateway_replica_id=replica_model.id,
        )
        registration.is_registered = False
        registration.register_attempt += 1
        if error_message != registration.register_status_message:
            registration.register_status_message = error_message
            result.replicas_with_new_registration_error.add(job_id)
    return result


async def _emit_state_sync_events(
    session,
    replica_model: GatewayReplicaModel,
    run_models_by_id: dict[uuid.UUID, RunModel],
    job_models_by_id: dict[uuid.UUID, JobModel],
    sync_result: "_StateSyncResult",
    reconcile_records_result: _ReconcileRegistrationRecordsResult,
) -> None:
    for run_id in sync_result.unregistered_services:
        run_model = run_models_by_id.get(run_id)
        if run_model is None:
            logger.error(
                "%s: run %s not found, cannot emit service unregistration event",
                fmt(replica_model),
                run_id,
            )
            continue
        events.emit(
            session,
            "Service unregistered",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(run_model), events.Target.from_model(replica_model)],
        )
    for job_id in sync_result.unregistered_replicas:
        job_model = job_models_by_id.get(job_id)
        if job_model is None:
            logger.error(
                "%s: job %s not found, cannot emit replica unregistration event",
                fmt(replica_model),
                job_id,
            )
            continue
        events.emit(
            session,
            "Service replica unregistered",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(job_model), events.Target.from_model(replica_model)],
        )
    for run_id in sync_result.registered_services:
        run_model = run_models_by_id.get(run_id)
        if run_model is None:
            logger.error(
                "%s: run %s not found, cannot emit service registration event",
                fmt(replica_model),
                run_id,
            )
            continue
        events.emit(
            session,
            "Service registered",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(run_model), events.Target.from_model(replica_model)],
        )
    for job_id in sync_result.registered_replicas:
        job_model = job_models_by_id.get(job_id)
        if job_model is None:
            logger.error(
                "%s: job %s not found, cannot emit replica registration event",
                fmt(replica_model),
                job_id,
            )
            continue
        events.emit(
            session,
            "Service replica registered",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(job_model), events.Target.from_model(replica_model)],
        )
    for run_id, error_message in sync_result.failed_service_registrations.items():
        if run_id not in reconcile_records_result.services_with_new_registration_error:
            continue  # same error as before, do not emit duplicate event
        run_model = run_models_by_id.get(run_id)
        if run_model is None:
            logger.error(
                "%s: run %s not found, cannot emit service registration event",
                fmt(replica_model),
                run_id,
            )
            continue
        events.emit(
            session,
            f"Encountered service registration error: {error_message}",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(run_model), events.Target.from_model(replica_model)],
        )
    for job_id, error_message in sync_result.failed_replica_registrations.items():
        if job_id not in reconcile_records_result.replicas_with_new_registration_error:
            continue  # same error as before, do not emit duplicate event
        job_model = job_models_by_id.get(job_id)
        if job_model is None:
            logger.error(
                "%s: job %s not found, cannot emit replica registration event",
                fmt(replica_model),
                job_id,
            )
            continue
        events.emit(
            session,
            f"Encountered service replica registration error: {error_message}",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(job_model), events.Target.from_model(replica_model)],
        )
    for run_id, error_message in sync_result.failed_service_unregistrations.items():
        if run_id not in reconcile_records_result.services_with_new_unregistration_error:
            continue  # same error as before, do not emit duplicate event
        run_model = run_models_by_id.get(run_id)
        if run_model is None:
            logger.error(
                "%s: run %s not found, cannot emit service unregistration event",
                fmt(replica_model),
                run_id,
            )
            continue
        events.emit(
            session,
            f"Encountered service unregistration error: {error_message}",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(run_model), events.Target.from_model(replica_model)],
        )
    for job_id, error_message in sync_result.failed_replica_unregistrations.items():
        if job_id not in reconcile_records_result.replicas_with_new_unregistration_error:
            continue  # same error as before, do not emit duplicate event
        job_model = job_models_by_id.get(job_id)
        if job_model is None:
            logger.error(
                "%s: job %s not found, cannot emit replica unregistration event",
                fmt(replica_model),
                job_id,
            )
            continue
        events.emit(
            session,
            f"Encountered service replica unregistration error: {error_message}",
            actor=events.SystemActor(),
            targets=[events.Target.from_model(job_model), events.Target.from_model(replica_model)],
        )


async def _load_runs_and_jobs_for_state_sync(
    session: AsyncSession,
    plan: "_StateSyncPlan",
) -> tuple[dict[uuid.UUID, RunModel], dict[uuid.UUID, JobModel]]:
    run_ids = (
        plan.register_services
        | plan.register_replicas.keys()
        | plan.update_replica_proxy_jump_keys.keys()
        | {s.id for s in plan.unregister_services if s.id is not None}
    )
    run_models_by_id: dict[uuid.UUID, RunModel] = {}
    if run_ids:
        res = await session.execute(
            select(RunModel)
            .where(RunModel.id.in_(run_ids))
            .options(joinedload(RunModel.project), raiseload(RunModel.jobs))
        )
        run_models_by_id = {run.id: run for run in res.unique().scalars().all()}

    job_ids: set[uuid.UUID] = set()
    for replica_ids in plan.register_replicas.values():
        job_ids |= replica_ids
    for replica_ids in plan.unregister_replicas.values():
        job_ids |= replica_ids
    for replica_ids in plan.update_replica_proxy_jump_keys.values():
        job_ids |= replica_ids
    job_models_by_id: dict[uuid.UUID, JobModel] = {}
    if job_ids:
        res = await session.execute(
            select(JobModel)
            .where(JobModel.id.in_(job_ids))
            .options(
                joinedload(JobModel.instance).joinedload(InstanceModel.project),
                joinedload(JobModel.project).load_only(ProjectModel.id, ProjectModel.name),
            )
        )
        job_models_by_id = {job.id: job for job in res.unique().scalars().all()}

    return run_models_by_id, job_models_by_id


async def _register_service(
    client: GatewayClient,
    gateway_model: GatewayModel,
    replica_model: GatewayReplicaModel,
    run_model: RunModel,
) -> None:
    run_spec = get_run_spec(run_model)
    if run_spec.configuration.type != "service":
        message = f"Run {run_model.id} is not a service, cannot register"
        logger.error("%s: %s", fmt(replica_model), message)
        raise RuntimeError(message)
    if run_model.service_spec is None:
        message = f"Run {run_model.id} has no service spec, cannot register"
        logger.error("%s: %s", fmt(replica_model), message)
        raise RuntimeError(message)
    service_spec = validate_json_extra_ignore(ServiceSpec, run_model.service_spec)
    domain = service_spec.get_domain()
    if domain is None:
        message = f"Run {run_model.id} service spec has no domain, cannot register"
        logger.error("%s: %s", fmt(replica_model), message)
        raise RuntimeError(message)

    gateway_configuration = get_gateway_configuration(gateway_model)
    has_replica_group_router = any(
        g.router is not None for g in run_spec.configuration.replica_groups
    )
    logger.debug(
        "%s: registering service %s/%s",
        fmt(replica_model),
        run_model.project.name,
        run_model.run_name,
    )
    await client.register_service(
        project=run_model.project.name,
        run_id=run_model.id,
        run_name=run_model.run_name,
        domain=domain,
        service_https=should_configure_service_https_on_gateway_replica(
            run_spec, gateway_configuration
        ),
        gateway_https=should_configure_gateway_endpoint_https_on_gateway_replica(
            gateway_configuration
        ),
        auth=run_spec.configuration.auth,
        client_max_body_size=settings.DEFAULT_SERVICE_CLIENT_MAX_BODY_SIZE,
        read_timeout=settings.SERVICE_CLIENT_TIMEOUT,
        options=service_spec.options,
        rate_limits=run_spec.configuration.rate_limits,
        ssh_private_key=run_model.project.ssh_private_key,
        has_router_replica=has_replica_group_router,
    )


async def _register_replica(
    client: GatewayClient,
    replica_model: GatewayReplicaModel,
    run_model: RunModel,
    job_model: JobModel,
) -> None:
    run_spec = get_run_spec(run_model)
    if run_spec.configuration.type != "service":
        message = f"Run {run_model.id} is not a service, cannot register replica"
        logger.error("%s: %s", fmt(replica_model), message)
        raise RuntimeError(message)
    instance = job_model.instance
    if instance is None:
        message = f"Job {job_model.id} has no instance, cannot register replica"
        logger.error("%s: %s", fmt(replica_model), message)
        raise RuntimeError(message)
    job_spec = validate_json_extra_ignore(JobSpec, job_model.job_spec_data)
    job_submission = job_model_to_job_submission(job_model)

    instance_project_ssh_private_key = None
    if job_model.project_id != instance.project_id:
        instance_project_ssh_private_key = instance.project.ssh_private_key
    ssh_head_proxy = None
    ssh_head_proxy_private_key = None
    rci = get_instance_remote_connection_info(instance)
    if rci is not None and rci.ssh_proxy is not None:
        ssh_head_proxy = rci.ssh_proxy
        ssh_head_proxy_private_key = get_or_error(rci.ssh_proxy_keys)[0].private

    logger.debug(
        "%s: registering replica %s for service %s/%s",
        fmt(replica_model),
        job_model.id,
        run_model.project.name,
        run_model.run_name,
    )
    await client.register_replica(
        project=run_model.project.name,
        run_name=run_model.run_name,
        configuration=run_spec.configuration,
        job_spec=job_spec,
        job_submission=job_submission,
        instance_project_ssh_private_key=instance_project_ssh_private_key,
        ssh_head_proxy=ssh_head_proxy,
        ssh_head_proxy_private_key=ssh_head_proxy_private_key,
    )


@dataclass(frozen=True)
class _ServiceRef:
    id: uuid.UUID | None
    project_name: str
    run_name: str


@dataclass(frozen=True)
class _ImportRef:
    importer_project: str
    export_id: uuid.UUID
    exporter_project: str
    name: str
    """The model's name in the exporter project."""


@dataclass
class _StateSyncPlan:
    register_services: set[uuid.UUID] = field(default_factory=set)
    unregister_services: set[_ServiceRef] = field(default_factory=set)
    # run ID -> set[job ID]
    register_replicas: dict[uuid.UUID, set[uuid.UUID]] = field(default_factory=dict)
    unregister_replicas: dict[_ServiceRef, set[uuid.UUID]] = field(default_factory=dict)
    set_run_ids: dict[_ServiceRef, uuid.UUID] = field(default_factory=dict)
    update_replica_proxy_jump_keys: dict[uuid.UUID, set[uuid.UUID]] = field(default_factory=dict)
    """Run IDs mapped to registered job IDs whose saved gateway proxy_jump key needs replacing."""
    register_imports: set[_ImportRef] = field(default_factory=set)
    unregister_imports: set[_ImportRef] = field(default_factory=set)


@dataclass
class _StateSyncResult:
    registered_services: set[uuid.UUID] = field(default_factory=set)
    registered_replicas: set[uuid.UUID] = field(default_factory=set)
    unregistered_services: set[uuid.UUID] = field(default_factory=set)
    unregistered_replicas: set[uuid.UUID] = field(default_factory=set)

    # run ID -> error message
    failed_service_registrations: dict[uuid.UUID, str] = field(default_factory=dict)
    failed_replica_registrations: dict[uuid.UUID, str] = field(default_factory=dict)
    failed_service_unregistrations: dict[uuid.UUID, str] = field(default_factory=dict)
    failed_replica_unregistrations: dict[uuid.UUID, str] = field(default_factory=dict)


def _plan_state_sync(
    currently_registered: list[ServiceListItem],
    expected: Sequence[RunModel],
    instance_proxy_jump_public_keys: dict[uuid.UUID, str],
    currently_registered_imports: Optional[list[ImportListItem]],
    expected_imports: set[_ImportRef],
) -> _StateSyncPlan:
    """
    `currently_registered_imports` is `None` if the gateway replica could not list them.
    The plan then leaves the imports as they are.
    """
    plan = _StateSyncPlan()
    expected_run_id_to_run = {run.id: run for run in expected}
    expected_job_id_to_run = {job.id: run for run in expected for job in run.jobs}
    expected_run_ids = {run.id for run in expected}
    currently_registered_run_ids: set[uuid.UUID] = set()

    for service in currently_registered:
        service_ref = _ServiceRef(
            id=uuid.UUID(service.id) if service.id is not None else None,
            project_name=service.project_name,
            run_name=service.run_name,
        )
        if service.id is not None:
            run_id = uuid.UUID(service.id)
        else:
            # Try to recover ID for legacy pre-0.21.0 service
            for replica in service.replicas:
                if run := expected_job_id_to_run.get(uuid.UUID(replica.id)):
                    run_id = run.id
                    plan.set_run_ids[service_ref] = run_id
                    break
            else:
                # Could not recover ID, and none of the current replicas are relevant - unregister.
                # If the service is relevant, we'll re-register it with ID.
                plan.unregister_services.add(service_ref)
                continue
        currently_registered_run_ids.add(run_id)
        if run := expected_run_id_to_run.get(run_id):
            currently_registered_job_ids = {uuid.UUID(replica.id) for replica in service.replicas}
            expected_job_ids = {job.id for job in run.jobs}
            plan.register_replicas[run.id] = expected_job_ids - currently_registered_job_ids
            plan.unregister_replicas[service_ref] = currently_registered_job_ids - expected_job_ids
            gateway_proxy_jump_public_keys = {
                uuid.UUID(r.id): r.ssh_proxy_jump_public_key for r in service.replicas
            }
            for job in run.jobs:
                if job.id not in currently_registered_job_ids or job.instance_id is None:
                    continue
                public_key = instance_proxy_jump_public_keys.get(job.instance_id)
                if public_key is None:
                    continue
                if gateway_proxy_jump_public_keys[job.id] != public_key:
                    plan.update_replica_proxy_jump_keys.setdefault(run.id, set()).add(job.id)
        else:
            plan.unregister_services.add(service_ref)
            plan.unregister_replicas[service_ref] = {
                uuid.UUID(replica.id) for replica in service.replicas
            }

    for run_id in expected_run_ids - currently_registered_run_ids:
        plan.register_services.add(run_id)
        plan.register_replicas[run_id] = {job.id for job in expected_run_id_to_run[run_id].jobs}

    if currently_registered_imports is not None:
        currently_registered_import_refs = {
            _ImportRef(
                importer_project=imported_model.importer_project,
                export_id=uuid.UUID(imported_model.export_id),
                exporter_project=imported_model.exporter_project,
                name=imported_model.name,
            )
            for imported_model in currently_registered_imports
        }
        plan.register_imports = expected_imports - currently_registered_import_refs
        plan.unregister_imports = currently_registered_import_refs - expected_imports

    return plan


async def _process_terminating_item(item: GatewayReplicaPipelineItem):
    replica_model = await _load_gateway_replica(
        item,
        replica_fields=_REPLICA_FIELDS_MIN
        + [
            GatewayReplicaModel.instance_id,
            GatewayReplicaModel.ip_address,
            GatewayReplicaModel.backend_id,
            GatewayReplicaModel.configuration,
            GatewayReplicaModel.backend_data,
            GatewayReplicaModel.ssh_public_key,
            GatewayReplicaModel.ssh_private_key,
            GatewayReplicaModel.scale_in,
        ],
        gateway_fields=_GATEWAY_FIELDS_MIN
        + [
            GatewayModel.configuration,
            GatewayModel.region,
            GatewayModel.wildcard_domain,
            GatewayModel.hostname,
            GatewayModel.backend_data,
        ],
        load_backends=True,
        load_gateway_backend_type=True,
    )
    if replica_model is None:
        return
    gateway_model = _get_loaded_gateway_model(replica_model)
    if gateway_model is None:
        await _commit_update(item, replica_model, update_map={})
        return
    mark_terminated_update_map = _GatewayReplicaUpdateMap(
        status=GatewayReplicaStatus.TERMINATED, active=False, deleted=True
    )
    async with backends_cache.lease_project_backend_by_id(
        project=gateway_model.project,
        backend_id=replica_model.backend_id,
    ) as backend:
        if backend is None:
            logger.error(
                "%s: backend not available, cannot terminate."
                " Marking TERMINATED without termination",
                fmt(replica_model),
            )
            await _commit_update(item, replica_model, mark_terminated_update_map)
            return
        compute = backend.compute()
        assert isinstance(compute, ComputeWithGatewaySupport)
        replica_configuration = get_gateway_replica_configuration(replica_model, gateway_model)
        if replica_model.instance_id is None:
            logger.warning(
                "%s: instance_id is None, skipping gateway replica termination", fmt(replica_model)
            )
            await _commit_update(item, replica_model, mark_terminated_update_map)
            return
        if _is_legacy_aws_acm_gateway_with_pending_migration(gateway_model):
            await _commit_update(item, replica_model, update_map={})
            return

        if gateway_model.hostname is not None:
            await _deregister_gateway_replica_from_load_balancer(
                compute, gateway_model, replica_model
            )

        if replica_model.scale_in:
            try:
                await _drain_gateway_replica(replica_model)
            except (GatewayError, HTTPStatusError, httpx2.RequestError) as e:
                logger.warning(
                    "%s: failed to drain gateway connections: %s", fmt(replica_model), e
                )
                await _commit_update(item, replica_model, update_map={})
                return

        logger.debug("%s: terminating gateway replica", fmt(replica_model))
        try:
            await run_async(
                compute.terminate_gateway_replica,
                replica_model.instance_id,
                replica_configuration,
                replica_model.backend_data,
            )
        except Exception:
            logger.exception("%s: error when terminating gateway replica", fmt(replica_model))
            await _commit_update(item, replica_model, update_map={})
            return

    if replica_model.ip_address is not None:
        await gateway_connections_pool.remove(replica_model.ip_address)

    await _commit_update(item, replica_model, mark_terminated_update_map)


async def _drain_gateway_replica(replica_model: GatewayReplicaModel) -> None:
    connection, error = await _connect_to_gateway_replica(replica_model)
    if connection is None:
        raise GatewayError(error or "Failed to connect to gateway replica")

    async with connection.client() as client:
        drain_supported = await client.drain_connections()
    if not drain_supported:
        drain_timeout = REPLICA_DRAIN_TIMEOUT + REPLICA_DRAIN_GRACE_PERIOD
        logger.warning(
            "%s: gateway does not support connection draining; waiting %ss",
            fmt(replica_model),
            drain_timeout,
        )
        await asyncio.sleep(drain_timeout)


async def _deregister_gateway_replica_from_load_balancer(
    compute: ComputeWithGatewaySupport,
    gateway_model: GatewayModel,
    replica_model: GatewayReplicaModel,
) -> None:
    if not isinstance(compute, ComputeWithGatewayLoadBalancerSupport):
        logger.error(
            (
                "%s: cannot deregister from load balancer,"
                " backend does not support load balancer operations"
            ),
            fmt(replica_model),
        )
        return
    if replica_model.instance_id is None:
        logger.error(
            "%s: cannot deregister from load balancer, instance_id is None", fmt(replica_model)
        )
        return
    logger.debug("%s: deregistering from load balancer", fmt(replica_model))
    try:
        await run_async(
            compute.deregister_gateway_replica_from_load_balancer,
            replica_model.instance_id,
            get_gateway_lb_configuration(gateway_model),
            gateway_model.backend_data,
        )
        logger.info("%s: deregistered from load balancer", fmt(replica_model))
    except Exception:
        logger.exception(
            (
                "%s: error deregistering from load balancer."
                " Proceeding with gateway replica termination,"
                " relying on automatic deregistration by the load balancer"
            ),
            fmt(replica_model),
        )


def _is_legacy_aws_acm_gateway_with_pending_migration(gateway_model: GatewayModel) -> bool:
    """
    If `True`, the gateway cannot be used for replica (de)register operations until the migration
    completes, since its `backend_data` does not yet have the relevant load balancer details.
    """
    configuration = get_gateway_configuration(gateway_model)
    if (
        configuration.certificate is not None
        and configuration.certificate.type == "acm"
        and gateway_model.hostname is None
    ):
        logger.warning(
            "Found AWS ACM gateway %s without a hostname, which should indicate a pre-0.21.0"
            " gateway not yet migrated to the 0.21.0 format. Waiting for the gateway pipeline to"
            " perform the migration",
            gateway_model.id,
        )
        return True
    return False
