from dataclasses import dataclass
from typing import Optional, Union

from dstack._internal.core.consts import DSTACK_RUNNER_HTTP_PORT, DSTACK_SHIM_HTTP_PORT
from dstack._internal.core.models.common import validate_json_extra_ignore
from dstack._internal.core.models.instances import SSHConnectionParams
from dstack._internal.core.models.runs import JobProvisioningData, JobRuntimeData, JobSpec
from dstack._internal.core.services.ssh.tunnel import SSH_DEFAULT_OPTIONS
from dstack._internal.server import settings
from dstack._internal.server.models import JobModel
from dstack._internal.server.services.ssh_connections.spec import (
    Forward,
    SSHConnectionSpec,
    SSHHop,
)
from dstack._internal.utils.path import FileContent

PrivateKeyOrPair = Union[str, tuple[str, Optional[str]]]
"""A host private key or pair of (host private key, optional proxy jump private key)"""


@dataclass(frozen=True)
class InstanceOwner:
    """
    Owns the connections to an instance's SSH endpoint.
    Not keyed by `JobProvisioningData.instance_id`: it is not unique for SSH fleet instances.
    """

    hostname: str
    port: int


def get_instance_owner(jpd: JobProvisioningData) -> Optional[InstanceOwner]:
    """Returns `None` if the instance's SSH endpoint is not known yet."""
    if jpd.hostname is None or jpd.ssh_port is None:
        return None
    return InstanceOwner(hostname=jpd.hostname, port=jpd.ssh_port)


def get_container_to_host_port_map(
    jpd: JobProvisioningData,
    jrd: Optional[JobRuntimeData],
) -> dict[int, int]:
    """
    Returns the shim and runner ports to forward, as a mapping from the container port to
    the port on the SSH target:
    * VM-based backends: the shim and runner ports on the host.
    * Container-based backends: only the runner port.
    * `jrd.ports` may remap the runner port (blocks case).
    """
    runner_host_port = DSTACK_RUNNER_HTTP_PORT
    if jrd is not None and jrd.ports is not None:
        runner_host_port = jrd.ports.get(DSTACK_RUNNER_HTTP_PORT, runner_host_port)
    port_map = {DSTACK_RUNNER_HTTP_PORT: runner_host_port}
    if jpd.dockerized:
        port_map[DSTACK_SHIM_HTTP_PORT] = DSTACK_SHIM_HTTP_PORT
    return port_map


def get_instance_connection_spec(
    ssh_private_key: PrivateKeyOrPair,
    jpd: JobProvisioningData,
    jrd: Optional[JobRuntimeData],
    job: Optional[JobModel] = None,
) -> SSHConnectionSpec:
    """
    Returns the spec of a connection to the instance's host sshd (VM-based)
    or runner sshd (container-based) that forwards the shim and runner ports
    (see `get_container_to_host_port_map()`).

    The same ports are always forwarded for the given instance/job so that the connection
    is reused across all calls. In case of blocks, each job uses a separate connection
    as the runner host port differs.

    Connections to container-based backends are reused only for services (`job` must be
    passed). Connections from dstack-server to runner's sshd are expected
    to be short as the `inactivity_duration` feature of dev environments distinguishes user
    and server connections based on duration. And services are easy to distinguish from `JobModel`.
    TODO: Drop `inactivity_duration` dependence on connection duration and re-use connections.

    Args:
        job: The job the connection is for. `job_spec_data` must be loaded.
    """
    owner = get_instance_owner(jpd)
    assert owner is not None
    port_map = get_container_to_host_port_map(jpd, jrd)
    return SSHConnectionSpec(
        target=SSHConnectionParams(
            hostname=owner.hostname,
            port=owner.port,
            username=jpd.username,
        ),
        identity=FileContent(_get_host_private_key(ssh_private_key)),
        forwards=tuple(Forward(host="localhost", port=port) for port in port_map.values()),
        owner=owner,
        reusable=settings.SERVER_SSH_POOL_ENABLED
        and (jpd.dockerized or (job is not None and _job_allows_reuse(job))),
        hops=_get_hops(ssh_private_key, jpd),
        options=get_connection_options(connect_timeout=settings.SERVER_SSH_CONNECT_TIMEOUT),
    )


def get_connection_options(connect_timeout: int) -> dict[str, str]:
    """Returns the `ssh -o` options for the server's connections to instances and jobs."""
    return {
        **SSH_DEFAULT_OPTIONS,
        "ConnectTimeout": str(connect_timeout),
        # Auto-close half-opened connections (the peer not responding).
        "ServerAliveInterval": "10",
        "ServerAliveCountMax": "3",
        # Set ControlPersist to auto-close orphaned background ssh process
        # in case dstack server shutdown is not graceful.
        "ControlPersist": "2m",
    }


def _job_allows_reuse(job: JobModel) -> bool:
    return validate_json_extra_ignore(JobSpec, job.job_spec_data).service_port is not None


def _get_host_private_key(ssh_private_key: PrivateKeyOrPair) -> str:
    if isinstance(ssh_private_key, tuple):
        ssh_private_key, _ = ssh_private_key
    return ssh_private_key


def _get_hops(ssh_private_key: PrivateKeyOrPair, jpd: JobProvisioningData) -> tuple[SSHHop, ...]:
    if jpd.ssh_proxy is None:
        return ()

    if isinstance(ssh_private_key, str):
        ssh_proxy_private_key = ssh_private_key
    else:
        ssh_proxy_private_key = ssh_private_key[1]
        if ssh_proxy_private_key is None:
            # In case proxy key is None, fallback to main key (k8s case).
            ssh_proxy_private_key = ssh_private_key[0]

    return (SSHHop(params=jpd.ssh_proxy, identity=FileContent(ssh_proxy_private_key)),)
