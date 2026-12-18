"""SSH tunnel to a job replica's service port, exposed as a local Unix domain socket."""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from dstack._internal.server.models import JobModel
from dstack._internal.server.services.jobs import get_job_spec
from dstack._internal.server.services.ssh_connections.spec import Forward
from dstack._internal.server.services.ssh_targets.containers import get_job_connection_spec
from dstack._internal.server.services.ssh_targets.pool import get_ssh_connection_pool
from dstack._internal.utils.common import get_or_error


@asynccontextmanager
async def get_service_replica_tunnel(job: JobModel) -> AsyncGenerator[Path, None]:
    """
    Yields the local Unix socket forwarded to the job's service port.

    The SSH connection is pooled (see `get_job_connection_spec()`) and is not closed after the
    block. If it died since the last use, requests fail and the next call reopens it.

    Raises:
        SSHError: the connection could not be opened.
    """
    service_port = get_or_error(get_job_spec(job).service_port)
    spec = get_job_connection_spec(job, ports=[service_port])
    async with get_ssh_connection_pool().aconnection(spec) as conn:
        yield conn.forwarded_path(Forward(host="localhost", port=service_port))
