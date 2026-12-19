import functools
from collections.abc import Mapping
from typing import Callable, Concatenate, Optional, ParamSpec, TypeVar

from dstack._internal.core.models.runs import JobProvisioningData, JobRuntimeData
from dstack._internal.server.models import JobModel
from dstack._internal.server.services.runner.client import LocalAddress
from dstack._internal.server.services.ssh_connections.calls import with_connection
from dstack._internal.server.services.ssh_connections.connection import SSHMasterConnection
from dstack._internal.server.services.ssh_connections.errors import PeerConnectionError
from dstack._internal.server.services.ssh_connections.spec import Forward
from dstack._internal.server.services.ssh_targets.instances import (
    PrivateKeyOrPair,
    get_container_to_host_port_map,
    get_instance_connection_spec,
)
from dstack._internal.server.services.ssh_targets.pool import get_ssh_connection_pool

P = ParamSpec("P")
R = TypeVar("R")


def runner_ssh_tunnel(
    func: Callable[Concatenate[Mapping[int, LocalAddress], P], R],
) -> Callable[
    Concatenate[
        PrivateKeyOrPair,
        JobProvisioningData,
        Optional[JobRuntimeData],
        Optional[JobModel],
        P,
    ],
    R,
]:
    """
    A decorator that opens an SSH tunnel to the runner instance for port forwarding.
    `func` gets a mapping from container ports to local addresses.

    The optional `JobModel` may be used to hint that the ssh connection
    for container-based backends can be re-used.

    Forwarded ports and connection reuse: see `get_instance_connection_spec()`.

    In high-latency setups, tune `DSTACK_SERVER_SSH_CONNECT_TIMEOUT`.

    Raises:
        PeerConnectionError: the peer could not be reached. Errors reported by the peer's API
            (`ShimError`, `RunnerError`) mean the shim or the runner was reached and answered,
            so they propagate as they are, and the wrapped function or its caller must decide
            what they mean for the job.
    """

    @functools.wraps(func)
    def wrapper(
        ssh_private_key: PrivateKeyOrPair,
        job_provisioning_data: JobProvisioningData,
        job_runtime_data: Optional[JobRuntimeData],
        job: Optional[JobModel],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> R:
        if job_provisioning_data.hostname is None or job_provisioning_data.ssh_port is None:
            # The callers may try to establish tunnels even before the instance is fully
            # provisioned, and rely on this being reported as an unreachable peer.
            raise PeerConnectionError("the instance hostname or SSH port is not known yet")

        spec = get_instance_connection_spec(
            ssh_private_key, job_provisioning_data, job_runtime_data, job
        )
        port_map = get_container_to_host_port_map(job_provisioning_data, job_runtime_data)

        def call(conn: SSHMasterConnection) -> R:
            addresses: dict[int, LocalAddress] = {
                container_port: conn.forwarded_path(Forward(host="localhost", port=host_port))
                for container_port, host_port in port_map.items()
            }
            return func(addresses, *args, **kwargs)

        return with_connection(get_ssh_connection_pool(), spec, call)

    return wrapper
