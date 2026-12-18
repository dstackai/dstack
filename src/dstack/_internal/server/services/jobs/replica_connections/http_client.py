"""SSH-tunneled async HTTP client to a job's service port (same path as probes)."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from httpx2 import AsyncClient

from dstack._internal.server.models import JobModel
from dstack._internal.server.services.jobs.replica_connections.tunnel import (
    get_service_replica_tunnel,
)
from dstack._internal.utils.http import AsyncHTTPClient, make_async_uds_transport

# Callers pass longer per-request timeouts where needed.
_TIMEOUT = 5


@asynccontextmanager
async def get_service_replica_http_client_over_uds(
    uds_path: Path,
) -> AsyncGenerator[AsyncClient, None]:
    async with AsyncHTTPClient(
        transport=make_async_uds_transport(str(uds_path)), timeout=_TIMEOUT
    ) as client:
        yield client


@asynccontextmanager
async def get_service_replica_client(
    job: JobModel,
) -> AsyncGenerator[AsyncClient, None]:
    async with get_service_replica_tunnel(job) as uds_path:
        async with get_service_replica_http_client_over_uds(uds_path) as client:
            yield client
