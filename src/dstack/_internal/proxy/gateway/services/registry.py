import asyncio
from asyncio import Lock
from pathlib import Path
from typing import Iterable, Optional

import dstack._internal.proxy.gateway.schemas.registry as schemas
from dstack._internal.core.models.instances import SSHConnectionParams
from dstack._internal.proxy.gateway import models as gateway_models
from dstack._internal.proxy.gateway.const import SERVICE_ALREADY_REGISTERED_ERROR_TEMPLATE
from dstack._internal.proxy.gateway.repo.repo import GatewayProxyRepo
from dstack._internal.proxy.gateway.services.nginx import (
    LimitReqConfig,
    LimitReqZoneConfig,
    LocationConfig,
    ModelEntrypointConfig,
    Nginx,
    ReplicaConfig,
    ServiceConfig,
)
from dstack._internal.proxy.lib import models
from dstack._internal.proxy.lib.const import ROUTER_WHITELISTED_PATHS
from dstack._internal.proxy.lib.errors import ProxyError, UnexpectedProxyError
from dstack._internal.proxy.lib.repo import BaseProxyRepo
from dstack._internal.proxy.lib.services.service_connection import (
    ServiceConnection,
    ServiceConnectionPool,
)
from dstack._internal.utils.common import get_current_datetime
from dstack._internal.utils.logging import get_logger

ACCESS_LOG_PATH = Path("/var/log/nginx/dstack.access.log")
logger = get_logger(__name__)
lock = Lock()


async def register_service(
    project_name: str,
    run_id: Optional[str],
    run_name: str,
    domain: str,
    https: bool,
    rate_limits: tuple[models.RateLimit, ...],
    auth: bool,
    client_max_body_size: int,
    read_timeout: int,
    model: Optional[schemas.AnyModel],
    ssh_private_key: str,
    repo: GatewayProxyRepo,
    nginx: Nginx,
    service_conn_pool: ServiceConnectionPool,
    has_router_replica: bool = False,
) -> None:
    cors_enabled = model is not None and model.type == "chat" and model.format == "openai"
    service = models.Service(
        id=run_id,
        project_name=project_name,
        run_name=run_name,
        domain=domain,
        https=https,
        rate_limits=rate_limits,
        auth=auth,
        client_max_body_size=client_max_body_size,
        replicas=(),
        has_router_replica=has_router_replica,
        cors_enabled=cors_enabled,
        proxy_buffering=model is None,
        read_timeout=read_timeout,
    )

    async with lock:
        if await repo.get_service(project_name, run_name) is not None:
            raise ProxyError(SERVICE_ALREADY_REGISTERED_ERROR_TEMPLATE.format(ref=service.fmt()))
        if await repo.get_service_by_domain(domain) is not None:
            raise ProxyError(f"Domain name {domain!r} is already taken by another service")

        old_project = await repo.get_project(project_name)
        new_project = models.Project(name=project_name, ssh_private_key=ssh_private_key)
        if old_project is not None and old_project.ssh_private_key != new_project.ssh_private_key:
            logger.warning(
                "SSH key for service %s is different from the previous one", service.fmt()
            )
        await repo.set_project(new_project)

        logger.debug("Registering service %s", service.fmt())

        await apply_service(
            service=service,
            old_service=None,
            repo=repo,
            nginx=nginx,
            service_conn_pool=service_conn_pool,
        )
        await repo.set_service(service)

        if model is not None:
            await repo.set_model(
                models.ChatModel(
                    project_name=project_name,
                    name=model.name,
                    created_at=get_current_datetime(),
                    run_name=run_name,
                    format_spec=model_schema_to_format_spec(model),
                ),
            )

    logger.info("Service %s is registered now", service.fmt())


async def unregister_service(
    project_name: str,
    run_name: str,
    repo: GatewayProxyRepo,
    nginx: Nginx,
    service_conn_pool: ServiceConnectionPool,
) -> None:
    async with lock:
        service = await repo.get_service(project_name, run_name)
        if service is None:
            raise ProxyError(
                f"Service {project_name}/{run_name} is not registered, cannot unregister"
            )

        logger.debug("Unregistering service %s", service.fmt())

        await nginx.unregister(service)
        # Only after the reload, so that Nginx stops routing requests to the replicas
        await stop_replica_connections(
            ids=(r.id for r in service.replicas),
            service_conn_pool=service_conn_pool,
            drain=True,
        )
        await repo.delete_models_by_run(project_name, run_name)
        await repo.delete_service(project_name, run_name)
        # After the service is deleted, so that no request gets a new client.
        await service_conn_pool.remove_nginx_client(service.domain_safe)

    logger.info("Service %s is unregistered now", service.fmt())


async def set_service_id(
    project_name: str,
    run_name: str,
    run_id: str,
    repo: GatewayProxyRepo,
) -> None:
    async with lock:
        service = await repo.get_service(project_name, run_name)
        if service is None:
            raise ProxyError(f"Service {project_name}/{run_name} does not exist, cannot set ID")
        if service.id is not None:
            raise ProxyError(f"Service {project_name}/{run_name} already has an ID")

        service = service.with_id(run_id)
        await repo.set_service(service)

    logger.info("Service %s id is set to %s", service.fmt(), run_id)


async def register_replica(
    project_name: str,
    run_name: str,
    replica_id: str,
    app_port: int,
    ssh_destination: str,
    ssh_port: int,
    ssh_proxy: Optional[SSHConnectionParams],
    ssh_proxy_private_key: Optional[str],
    ssh_head_proxy: Optional[SSHConnectionParams],
    ssh_head_proxy_private_key: Optional[str],
    repo: GatewayProxyRepo,
    nginx: Nginx,
    service_conn_pool: ServiceConnectionPool,
    internal_ip: Optional[str] = None,
) -> None:
    replica = models.Replica(
        id=replica_id,
        app_port=app_port,
        ssh_destination=ssh_destination,
        ssh_port=ssh_port,
        ssh_proxy=ssh_proxy,
        ssh_proxy_private_key=ssh_proxy_private_key,
        ssh_head_proxy=ssh_head_proxy,
        ssh_head_proxy_private_key=ssh_head_proxy_private_key,
        internal_ip=internal_ip,
    )

    async with lock:
        old_service = await repo.get_service(project_name, run_name)
        if old_service is None:
            raise ProxyError(
                f"Service {project_name}/{run_name} does not exist, cannot register replica"
            )

        if old_service.find_replica(replica_id) is not None:
            # NOTE: as of 0.19.25, the dstack server relies on the exact text of this error.
            # See dstack._internal.server.services.services.register_replica
            raise ProxyError(f"Replica {replica_id} already exists in service {old_service.fmt()}")

        service = old_service.with_replicas(old_service.replicas + (replica,))

        logger.debug("Registering replica %s in service %s", replica.id, service.fmt())
        failures = await apply_service(
            service=service,
            old_service=old_service,
            repo=repo,
            nginx=nginx,
            service_conn_pool=service_conn_pool,
        )
        if replica in failures:
            raise ProxyError(
                f"Cannot register replica {replica.id}"
                f" in service {service.fmt()}: {failures[replica]}"
            )
        await repo.set_service(service)

    logger.info("Replica %s in service %s is registered now", replica.id, service.fmt())


async def update_replica_proxy_jump_keys(
    updates: list[schemas.ReplicaProxyJumpKeyUpdate],
    repo: GatewayProxyRepo,
    service_conn_pool: ServiceConnectionPool,
) -> dict[str, str]:
    """Replace replicas' SSH fleet `proxy_jump` keys in one gateway synchronization batch.

    Keep existing tunnels, registrations, and Nginx configuration. Save successful
    replacements once, including across services/projects. Return failures by job ID
    so one removed replica or failed key-file write cannot block the other updates.
    Update only existing pooled connections; save keys for missing connections without opening them.
    Repeating the same keys is a no-op; the next sync retries any remaining differences.
    """
    by_service: dict[tuple[str, str], dict[str, schemas.ReplicaProxyJumpKeyUpdate]] = {}
    for item in updates:
        by_service.setdefault((item.project_name.lower(), item.run_name.lower()), {})[
            item.job_id
        ] = item
    failures = {}
    changed_services = []
    async with lock:
        for (project_name, run_name), pending in by_service.items():
            service = await repo.get_service(project_name, run_name)
            if service is None:
                for job_id in pending:
                    failures[job_id] = f"Service {project_name}/{run_name} not found"
                continue
            replicas = list(service.replicas)
            changed = False
            for index, replica in enumerate(replicas):
                item = pending.pop(replica.id, None)
                if item is None:
                    continue
                if replica.ssh_head_proxy is None:
                    failures[replica.id] = "Replica has no proxy_jump"
                    continue
                if replica.ssh_head_proxy_private_key == item.ssh_proxy_jump_private_key:
                    continue
                # A fresh Replica discards its cached old public key. Preserve the
                # unchanged Replica objects so polling does not reparse their keys.
                updated_replica = models.Replica(
                    **{
                        **replica.model_dump(),
                        "ssh_head_proxy_private_key": item.ssh_proxy_jump_private_key,
                    }
                )
                try:
                    connection = await service_conn_pool.get(replica.id)
                    if connection is not None:
                        await connection.update_proxy_jump_key(updated_replica)
                except Exception as exc:
                    logger.warning(
                        "Could not update replica %s proxy_jump SSH key: %r", replica.id, exc
                    )
                    failures[replica.id] = "Could not update proxy_jump key"
                    continue
                replicas[index] = updated_replica
                changed = True
            for job_id in pending:
                failures[job_id] = f"Replica not found in service {project_name}/{run_name}"
            if changed:
                changed_services.append(service.model_copy(update={"replicas": tuple(replicas)}))
        if changed_services:
            await repo.set_services(changed_services)
    return failures


async def unregister_replica(
    project_name: str,
    run_name: str,
    replica_id: str,
    repo: GatewayProxyRepo,
    nginx: Nginx,
    service_conn_pool: ServiceConnectionPool,
) -> None:
    async with lock:
        old_service = await repo.get_service(project_name, run_name)
        if old_service is None:
            raise ProxyError(
                f"Service {project_name}/{run_name} does not exist, cannot unregister replica"
            )

        replica = old_service.find_replica(replica_id)
        if replica is None:
            raise ProxyError(
                f"Replica {replica_id} does not exist in service {old_service.fmt()},"
                " cannot unregister"
            )

        service = old_service.with_replicas(tuple(r for r in old_service.replicas if r != replica))

        logger.debug("Unregistering replica %s in service %s", replica.id, service.fmt())

        await apply_service(
            service=service,
            old_service=old_service,
            repo=repo,
            nginx=nginx,
            service_conn_pool=service_conn_pool,
        )
        await repo.set_service(service)

    logger.info("Replica %s in service %s is unregistered now", replica_id, service.fmt())


async def register_model_entrypoint(
    project_name: str,
    domain: str,
    https: bool,
    read_timeout: int,
    repo: GatewayProxyRepo,
    nginx: Nginx,
) -> None:
    entrypoint = gateway_models.ModelEntrypoint(
        project_name=project_name,
        domain=domain,
        https=https,
        read_timeout=read_timeout,
    )
    logger.debug("Registering entrypoint %s in project %s", domain, project_name)
    await apply_entrypoint(entrypoint, repo, nginx)
    await repo.set_entrypoint(entrypoint)
    logger.info("Entrypoint %s is now registered in project %s", domain, project_name)


async def register_import(
    importer_project: str,
    export_id: str,
    exporter_project: str,
    name: str,
    repo: GatewayProxyRepo,
) -> None:
    imported_model = gateway_models.ImportedModel(
        importer_project=importer_project,
        export_id=export_id,
        exporter_project=exporter_project,
        name=name,
    )
    await repo.set_import(imported_model)
    logger.info(
        "Import of model %s from project %s is now registered in project %s",
        name,
        exporter_project,
        importer_project,
    )


async def unregister_import(
    importer_project: str,
    export_id: str,
    name: str,
    repo: GatewayProxyRepo,
) -> None:
    await repo.delete_import(importer_project, export_id, name)
    logger.info(
        "Import of model %s through export %s is now unregistered in project %s",
        name,
        export_id,
        importer_project,
    )


async def apply_service(
    service: models.Service,
    old_service: Optional[models.Service],
    repo: GatewayProxyRepo,
    nginx: Nginx,
    service_conn_pool: ServiceConnectionPool,
) -> dict[models.Replica, BaseException]:
    removed_replica_ids = []
    if old_service is not None:
        if service.domain != old_service.domain:
            raise UnexpectedProxyError(
                f"Did not expect service {service.fmt()}"
                f" domain name to change ({old_service.domain} -> {service.domain})"
            )
        removed_replica_ids = [
            replica.id for replica in old_service.replicas if replica not in service.replicas
        ]
    replica_conns, replica_failures = await get_or_add_replica_connections(
        service, repo, service_conn_pool
    )
    replica_configs = [
        ReplicaConfig(
            id=replica.id,
            socket=conn.app_socket_path,
            port=replica.app_port,
            internal_ip=replica.internal_ip,
        )
        for replica, conn in replica_conns.items()
    ]
    service_config = await get_nginx_service_config(service, replica_configs)
    await nginx.register(service_config, (await repo.get_config()).acme_settings)
    # Only after the reload, so that Nginx stops routing requests to the removed replicas
    await stop_replica_connections(
        ids=removed_replica_ids, service_conn_pool=service_conn_pool, drain=True
    )
    return replica_failures


async def get_or_add_replica_connections(
    service: models.Service, repo: BaseProxyRepo, service_conn_pool: ServiceConnectionPool
) -> tuple[dict[models.Replica, ServiceConnection], dict[models.Replica, BaseException]]:
    project = await repo.get_project(service.project_name)
    if project is None:
        raise UnexpectedProxyError(
            f"Project {service.project_name} unexpectedly missing, even though service"
            f" {service.fmt()} exists."
        )
    replica_conns, replica_failures = {}, {}
    tasks = [
        service_conn_pool.get_or_add(project, service, replica) for replica in service.replicas
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    for replica, conn_or_err in zip(service.replicas, results):
        if isinstance(conn_or_err, BaseException):
            replica_failures[replica] = conn_or_err
            logger.warning(
                "Failed starting connection to replica %s in service %s: %s",
                replica.id,
                service.fmt(),
                conn_or_err,
            )
        else:
            replica_conns[replica] = conn_or_err
    return replica_conns, replica_failures


async def stop_replica_connections(
    ids: Iterable[str], service_conn_pool: ServiceConnectionPool, drain: bool = False
) -> None:
    """
    With `drain`, return right away and close each connection once requests already sent
    through it finish. See `ServiceConnectionPool.remove`.
    """
    ids = list(ids)
    results = await asyncio.gather(
        *(service_conn_pool.remove(replica_id, drain=drain) for replica_id in ids),
        return_exceptions=True,
    )
    for replica_id, exc in zip(ids, results):
        if isinstance(exc, Exception):
            logger.error("Error stopping connection to replica %s: %s", replica_id, exc)


async def get_nginx_service_config(
    service: models.Service, replicas: Iterable[ReplicaConfig]
) -> ServiceConfig:
    limit_req_zones: list[LimitReqZoneConfig] = []
    locations: list[LocationConfig] = []
    router_limits: dict[str, LimitReqConfig] = {}
    router_prefix_lengths: dict[str, int] = {}  # Track prefix lengths for most-specific selection

    for i, rate_limit in enumerate(service.rate_limits):
        zone_name = f"{i}.{service.domain_safe}"
        if isinstance(rate_limit.key, models.IPAddressPartitioningKey):
            key = "$binary_remote_addr"
        elif isinstance(rate_limit.key, models.HeaderPartitioningKey):
            key = f"$http_{rate_limit.key.header.lower().replace('-', '_')}"
        else:
            raise TypeError(f"Unexpected key type {type(rate_limit.key)}")
        limit_req_zones.append(
            LimitReqZoneConfig(name=zone_name, key=key, rpm=round(rate_limit.rps * 60))
        )
        if service.has_router_replica:
            for path in ROUTER_WHITELISTED_PATHS:
                if rate_limit.prefix == path or path.startswith(rate_limit.prefix):
                    # Use the longest prefix if multiple prefixes match the same path
                    current_prefix_len = len(rate_limit.prefix)
                    if path not in router_limits or current_prefix_len > router_prefix_lengths.get(
                        path, 0
                    ):
                        router_limits[path] = LimitReqConfig(
                            zone=zone_name, burst=rate_limit.burst
                        )
                        router_prefix_lengths[path] = current_prefix_len
        else:
            locations.append(
                LocationConfig(
                    prefix=rate_limit.prefix,
                    limit_req=LimitReqConfig(zone=zone_name, burst=rate_limit.burst),
                )
            )

    # Add router whitelisted paths as locations
    if service.has_router_replica:
        for path in ROUTER_WHITELISTED_PATHS:
            # Use prefix match for paths that end with a slash and exact match for paths that don't
            if path.endswith("/"):
                locations.append(LocationConfig(prefix=path, limit_req=router_limits.get(path)))
            else:
                locations.append(
                    LocationConfig(prefix=f"= {path}", limit_req=router_limits.get(path))
                )

    # Don't auto-add / location for router-based services (catch-all 403 handles it)
    if (
        not any(location.prefix == "/" for location in locations)
        and not service.has_router_replica
    ):
        locations.append(LocationConfig(prefix="/", limit_req=None))
    return ServiceConfig(
        domain=service.domain_safe,
        https=service.https_safe,
        project_name=service.project_name,
        auth=service.auth,
        client_max_body_size=service.client_max_body_size,
        access_log_path=ACCESS_LOG_PATH,
        limit_req_zones=limit_req_zones,
        locations=locations,
        replicas=sorted(replicas, key=lambda r: r.id),  # sort for reproducible configs
        has_router_replica=service.has_router_replica,
        cors_enabled=service.cors_enabled,
        proxy_buffering=service.proxy_buffering,
        read_timeout=service.read_timeout,
    )


async def apply_entrypoint(
    entrypoint: gateway_models.ModelEntrypoint, repo: GatewayProxyRepo, nginx: Nginx
) -> None:
    config = ModelEntrypointConfig(
        domain=entrypoint.domain,
        https=entrypoint.https,
        read_timeout=entrypoint.read_timeout,
    )
    acme = (await repo.get_config()).acme_settings
    await nginx.register(config, acme)


async def _migrate_cors_enabled(repo: GatewayProxyRepo) -> None:
    """Migrate services registered before the cors_enabled field was added.

    Old gateway versions didn't persist cors_enabled on services. This derives it
    from the associated model's format so that CORS is enabled for openai-format
    models on gateway restart without requiring service re-registration.
    """
    services = await repo.list_services()
    openai_run_names: set[tuple[str, str]] = set()
    for service in services:
        for model in await repo.list_models(service.project_name):
            if (
                model.project_name == service.project_name  # not a model the project imports
                and model.run_name == service.run_name
                and isinstance(model.format_spec, models.OpenAIChatModelFormat)
            ):
                openai_run_names.add((service.project_name, service.run_name))
    for service in services:
        if (
            not service.cors_enabled
            and (service.project_name, service.run_name) in openai_run_names
        ):
            updated = models.Service(**{**service.model_dump(), "cors_enabled": True})
            await repo.set_service(updated)


async def apply_all(
    repo: GatewayProxyRepo, nginx: Nginx, service_conn_pool: ServiceConnectionPool
) -> None:
    await _migrate_cors_enabled(repo)
    service_tasks = [
        apply_service(
            service=service,
            old_service=None,
            repo=repo,
            nginx=nginx,
            service_conn_pool=service_conn_pool,
        )
        for service in await repo.list_services()
    ]
    entrypoint_tasks = [
        apply_entrypoint(entrypoint, repo, nginx) for entrypoint in await repo.list_entrypoints()
    ]
    results = await asyncio.gather(*service_tasks, *entrypoint_tasks, return_exceptions=True)
    for exc in results:
        if isinstance(exc, Exception):
            logger.error("Exception restoring gateway: %s", exc)


def model_schema_to_format_spec(model: schemas.AnyModel) -> models.AnyModelFormat:
    if model.type == "chat":
        if model.format == "openai":
            return models.OpenAIChatModelFormat(prefix=model.prefix)
        elif model.format == "tgi":
            return models.TGIChatModelFormat(
                chat_template=model.chat_template,
                eos_token=model.eos_token,
            )
        else:
            raise UnexpectedProxyError(f"Unexpected model format {model.format}")
    else:
        raise UnexpectedProxyError(f"Unexpected model type {model.type}")


# --- Per-endpoint routes (Endpoint Controller) ---
# In-process fencing table (generation, route_revision) + tombstones.
# Kept local to the gateway process to avoid importing server packages.

import hashlib
from dataclasses import dataclass, field
from typing import Dict
from uuid import UUID


@dataclass
class _EndpointTombstone:
    generation: int
    route_revision: int


@dataclass
class _EndpointRouteEntry:
    endpoint_id: str
    hostname: str
    generation: int
    route_revision: int
    target: dict
    auth: dict


@dataclass
class _EndpointRouteTable:
    routes: Dict[str, _EndpointRouteEntry] = field(default_factory=dict)
    tombstones: Dict[str, _EndpointTombstone] = field(default_factory=dict)

    def upsert(self, entry: _EndpointRouteEntry) -> str:
        key = entry.endpoint_id
        tomb = self.tombstones.get(key)
        if tomb is not None and (entry.generation, entry.route_revision) <= (
            tomb.generation,
            tomb.route_revision,
        ):
            raise ProxyError(
                f"stale upsert behind tombstone {tomb.generation}/{tomb.route_revision}"
            )
        existing = self.routes.get(key)
        if existing is not None and (entry.generation, entry.route_revision) < (
            existing.generation,
            existing.route_revision,
        ):
            raise ProxyError("stale upsert rejected")
        self.routes[key] = entry
        self.tombstones.pop(key, None)
        payload = (
            f"{entry.endpoint_id}:{entry.hostname}:{entry.generation}:"
            f"{entry.route_revision}:{entry.target}"
        )
        return hashlib.sha256(payload.encode()).hexdigest()[:32]

    def remove(self, endpoint_id: str, generation: int, route_revision: int) -> None:
        key = endpoint_id
        existing = self.routes.get(key)
        if existing is not None and (generation, route_revision) < (
            existing.generation,
            existing.route_revision,
        ):
            raise ProxyError("stale remove rejected")
        self.routes.pop(key, None)
        self.tombstones[key] = _EndpointTombstone(
            generation=generation, route_revision=route_revision
        )


_ENDPOINT_ROUTES = _EndpointRouteTable()


async def upsert_endpoint_route(
    project_name: str,
    body: dict,
) -> dict:
    """Apply upsert with generation/route_revision fencing."""
    endpoint_id = body["endpoint_id"]
    if isinstance(endpoint_id, UUID):
        endpoint_id = endpoint_id.hex
    entry = _EndpointRouteEntry(
        endpoint_id=str(endpoint_id),
        hostname=body["hostname"],
        generation=body["generation"],
        route_revision=body["route_revision"],
        target=body["target"],
        auth=body.get("auth") or {},
    )
    h = _ENDPOINT_ROUTES.upsert(entry)
    logger.info(
        "Endpoint route upserted %s gen=%s rev=%s project=%s",
        entry.hostname,
        entry.generation,
        entry.route_revision,
        project_name,
    )
    return {"status": "installed", "route_hash": h, "active_connections": 0}


async def remove_endpoint_route(
    project_name: str,
    body: dict,
) -> dict:
    endpoint_id = body["endpoint_id"]
    if isinstance(endpoint_id, UUID):
        endpoint_id = endpoint_id.hex
    _ENDPOINT_ROUTES.remove(
        str(endpoint_id), body["generation"], body["route_revision"]
    )
    logger.info(
        "Endpoint route removed %s gen=%s rev=%s project=%s",
        body["hostname"],
        body["generation"],
        body["route_revision"],
        project_name,
    )
    return {"status": "removed", "route_hash": None, "active_connections": 0}
