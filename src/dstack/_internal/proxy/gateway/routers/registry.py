from typing import Annotated

from fastapi import APIRouter, Depends

import dstack._internal.proxy.gateway.services.registry as registry_services
from dstack._internal.proxy.gateway.deps import (
    get_gateway_proxy_quotas,
    get_gateway_proxy_repo,
    get_nginx,
)
from dstack._internal.proxy.gateway.repo.repo import GatewayProxyRepo
from dstack._internal.proxy.gateway.schemas.common import OkResponse
from dstack._internal.proxy.gateway.schemas.registry import (
    ImportListItem,
    ImportListResponse,
    RegisterEntrypointRequest,
    RegisterImportRequest,
    RegisterReplicaRequest,
    RegisterServiceRequest,
    SetImportQuotasRequest,
    SetServiceIdRequest,
    UnregisterImportRequest,
    UpdateReplicaProxyJumpKeysRequest,
    UpdateReplicaProxyJumpKeysResponse,
)
from dstack._internal.proxy.gateway.services.nginx import Nginx
from dstack._internal.proxy.gateway.services.quotas import GatewayProxyQuotas
from dstack._internal.proxy.lib.deps import get_service_connection_pool
from dstack._internal.proxy.lib.services.service_connection import ServiceConnectionPool

router = APIRouter()


@router.post("/drain")
async def drain_connections(
    service_conn_pool: Annotated[ServiceConnectionPool, Depends(get_service_connection_pool)],
) -> OkResponse:
    await registry_services.drain_connections(service_conn_pool)
    return OkResponse()


@router.post("/{project_name}/services/register")
async def register_service(
    project_name: str,
    body: RegisterServiceRequest,
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
    nginx: Annotated[Nginx, Depends(get_nginx)],
    service_conn_pool: Annotated[ServiceConnectionPool, Depends(get_service_connection_pool)],
) -> OkResponse:
    await registry_services.register_service(
        project_name=project_name.lower(),
        run_id=body.id,
        run_name=body.run_name.lower(),
        domain=body.domain.lower(),
        https=body.https,
        rate_limits=body.rate_limits,
        auth=body.auth,
        client_max_body_size=body.client_max_body_size,
        read_timeout=body.read_timeout,
        model=body.options.openai.model if body.options.openai is not None else None,
        ssh_private_key=body.ssh_private_key,
        repo=repo,
        has_router_replica=body.has_router_replica,
        nginx=nginx,
        service_conn_pool=service_conn_pool,
    )
    return OkResponse()


@router.post("/{project_name}/services/{run_name}/unregister")
async def unregister_service(
    project_name: str,
    run_name: str,
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
    nginx: Annotated[Nginx, Depends(get_nginx)],
    service_conn_pool: Annotated[ServiceConnectionPool, Depends(get_service_connection_pool)],
) -> OkResponse:
    await registry_services.unregister_service(
        project_name=project_name.lower(),
        run_name=run_name.lower(),
        repo=repo,
        nginx=nginx,
        service_conn_pool=service_conn_pool,
    )
    return OkResponse()


@router.post("/{project_name}/services/{run_name}/set_id")
async def set_service_id(
    project_name: str,
    run_name: str,
    body: SetServiceIdRequest,
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
) -> OkResponse:
    """Populate a missing ID for a service registered before 0.21.0"""
    await registry_services.set_service_id(
        project_name=project_name.lower(),
        run_name=run_name.lower(),
        run_id=body.id,
        repo=repo,
    )
    return OkResponse()


@router.post("/{project_name}/services/{run_name}/replicas/register")
async def register_replica(
    project_name: str,
    run_name: str,
    body: RegisterReplicaRequest,
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
    nginx: Annotated[Nginx, Depends(get_nginx)],
    service_conn_pool: Annotated[ServiceConnectionPool, Depends(get_service_connection_pool)],
) -> OkResponse:
    await registry_services.register_replica(
        project_name=project_name.lower(),
        run_name=run_name.lower(),
        replica_id=body.job_id,
        app_port=body.app_port,
        ssh_destination=body.ssh_host,
        ssh_port=body.ssh_port,
        ssh_proxy=body.ssh_proxy,
        ssh_proxy_private_key=body.ssh_proxy_private_key,
        ssh_head_proxy=body.ssh_head_proxy,
        ssh_head_proxy_private_key=body.ssh_head_proxy_private_key,
        internal_ip=body.internal_ip,
        repo=repo,
        nginx=nginx,
        service_conn_pool=service_conn_pool,
    )
    return OkResponse()


@router.post("/replicas/proxy_jump_keys")
async def update_replica_proxy_jump_keys(
    body: UpdateReplicaProxyJumpKeysRequest,
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
    service_conn_pool: Annotated[ServiceConnectionPool, Depends(get_service_connection_pool)],
) -> UpdateReplicaProxyJumpKeysResponse:
    failures = await registry_services.update_replica_proxy_jump_keys(
        updates=body.replicas, repo=repo, service_conn_pool=service_conn_pool
    )
    return UpdateReplicaProxyJumpKeysResponse(failures=failures)


@router.post("/{project_name}/services/{run_name}/replicas/{job_id}/unregister")
async def unregister_replica(
    project_name: str,
    run_name: str,
    job_id: str,
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
    nginx: Annotated[Nginx, Depends(get_nginx)],
    service_conn_pool: Annotated[ServiceConnectionPool, Depends(get_service_connection_pool)],
) -> OkResponse:
    await registry_services.unregister_replica(
        project_name=project_name.lower(),
        run_name=run_name.lower(),
        replica_id=job_id,
        repo=repo,
        nginx=nginx,
        service_conn_pool=service_conn_pool,
    )
    return OkResponse()


@router.post("/{project_name}/entrypoints/register")
async def register_entrypoint(
    project_name: str,
    body: RegisterEntrypointRequest,
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
    nginx: Annotated[Nginx, Depends(get_nginx)],
) -> OkResponse:
    await registry_services.register_model_entrypoint(
        project_name=project_name.lower(),
        domain=body.domain.lower(),
        https=body.https,
        read_timeout=body.read_timeout,
        repo=repo,
        nginx=nginx,
    )
    return OkResponse()


@router.get("/imports/list")
async def list_imports(
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
) -> ImportListResponse:
    return ImportListResponse(
        imports=[
            ImportListItem(
                importer_project=imported_model.importer_project,
                export_id=imported_model.export_id,
                exporter_project=imported_model.exporter_project,
                name=imported_model.name,
            )
            for imported_model in await repo.list_imports()
        ]
    )


@router.post("/imports/quotas/set")
async def set_import_quotas(
    body: SetImportQuotasRequest,
    quotas: Annotated[GatewayProxyQuotas, Depends(get_gateway_proxy_quotas)],
) -> OkResponse:
    quotas.set(body.quotas, body.owners_with_balance)
    return OkResponse()


@router.post("/{importer_project}/imports/register")
async def register_import(
    importer_project: str,
    body: RegisterImportRequest,
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
) -> OkResponse:
    await registry_services.register_import(
        importer_project=importer_project.lower(),
        export_id=body.export_id,
        exporter_project=body.exporter_project.lower(),
        name=body.name,
        repo=repo,
    )
    return OkResponse()


@router.post("/{importer_project}/imports/unregister")
async def unregister_import(
    importer_project: str,
    body: UnregisterImportRequest,
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
) -> OkResponse:
    await registry_services.unregister_import(
        importer_project=importer_project.lower(),
        export_id=body.export_id,
        name=body.name,
        repo=repo,
    )
    return OkResponse()


@router.post("/global-imports/register")
async def register_global_import(
    body: RegisterImportRequest,
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
) -> OkResponse:
    await registry_services.register_import(
        importer_project=None,
        export_id=body.export_id,
        exporter_project=body.exporter_project.lower(),
        name=body.name,
        repo=repo,
    )
    return OkResponse()


@router.post("/global-imports/unregister")
async def unregister_global_import(
    body: UnregisterImportRequest,
    repo: Annotated[GatewayProxyRepo, Depends(get_gateway_proxy_repo)],
) -> OkResponse:
    await registry_services.unregister_import(
        importer_project=None,
        export_id=body.export_id,
        name=body.name,
        repo=repo,
    )
    return OkResponse()
