import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import timedelta
from typing import Optional

from dstack._internal.core.consts import DSTACK_RUNNER_SSH_PORT
from dstack._internal.core.models.instances import SSHConnectionParams
from dstack._internal.core.models.runs import JobRuntimeData
from dstack._internal.core.services.ssh.tunnel import SSH_DEFAULT_OPTIONS
from dstack._internal.server import settings
from dstack._internal.server.models import JobModel
from dstack._internal.server.services.instances import (
    get_instance_remote_connection_info,
    get_instance_ssh_private_keys,
)
from dstack._internal.server.services.jobs import get_job_provisioning_data, get_job_runtime_data
from dstack._internal.server.services.ssh_connections.spec import (
    Forward,
    SSHConnectionSpec,
    SSHHop,
)
from dstack._internal.server.services.ssh_targets.instances import get_instance_connection_spec
from dstack._internal.utils.common import get_or_error
from dstack._internal.utils.path import FileContent

JOB_SSH_CONNECT_TIMEOUT = timedelta(seconds=10)


@dataclass(frozen=True)
class JobOwner:
    """Owns the connections to a job's container."""

    job_id: uuid.UUID


def get_container_ssh_credentials(
    job: JobModel,
    job_runtime_data: Optional[JobRuntimeData] = None,
) -> list[tuple[SSHConnectionParams, FileContent]]:
    """
    Returns the information needed to connect to the SSH server inside the job container.

    The user of the target host (container) is set to:
        * VM-based backends and SSH instances: "root"
        * container-based backends: `JobProvisioningData.username`, which is, as of 2026-03-10,
        is always "root" on all supported backends (Runpod, Vast.ai, Kubernetes)

    Args:
        job: `JobModel` with `project`, `instance` and `instance.project` fields loaded.
        job_runtime_data: Runtime data to use before it has been persisted to `job`.

    Returns:
        A list of hosts credentials as (host's `SSHConnectionParams`, private key's `FileContent`)
        pairs ordered from the first proxy jump (if any) to the target host (container).
    """
    hosts: list[tuple[SSHConnectionParams, FileContent]] = []

    instance = get_or_error(job.instance)

    rci = get_instance_remote_connection_info(instance)
    if rci is not None and (head_proxy := rci.ssh_proxy) is not None:
        head_key = FileContent(get_or_error(get_or_error(rci.ssh_proxy_keys)[0].private))
        hosts.append((head_proxy, head_key))

    jpd = get_job_provisioning_data(job)
    assert jpd is not None
    assert jpd.hostname is not None
    assert jpd.ssh_port is not None

    job_project_key = FileContent(job.project.ssh_private_key)

    if jpd.dockerized:
        instance_proxy = SSHConnectionParams(
            hostname=jpd.hostname,
            username=jpd.username,
            port=jpd.ssh_port,
        )
        instance_project_key = FileContent(instance.project.ssh_private_key)
        hosts.append((instance_proxy, instance_project_key))
        jrd = job_runtime_data or get_job_runtime_data(job)
        target_host = SSHConnectionParams(
            hostname="localhost",
            username="root",
            port=_get_container_ssh_port(jrd),
        )
        hosts.append((target_host, job_project_key))
    else:
        if jpd.ssh_proxy is not None:
            # As of 2026-03-13, the only container-based backend with SSH proxy is Kubernetes,
            # which is implemented as follows: the jump pod (JobProvisioningData.ssh_proxy)
            # is created once per project via Compute.run_job() with a public key submitted as
            # a method argument, that is, with the public key of the fleet's project. It is the
            # job's project, since container-based backends are not used for importers' jobs
            # (see `new_instances_in_fleet_require_create_instance_support()`).
            hosts.append((jpd.ssh_proxy, job_project_key))
        target_host = SSHConnectionParams(
            hostname=jpd.hostname,
            username=jpd.username,
            port=jpd.ssh_port,
        )
        hosts.append((target_host, job_project_key))

    return hosts


def get_job_connection_spec(job: JobModel, ports: Iterable[int]) -> SSHConnectionSpec:
    """
    Returns the spec of a connection to the SSH server inside the job container that forwards
    `ports` of the container.

    On VM-based backends and SSH instances, the connection goes through the instance's
    connection (see `get_instance_connection_spec()`), so that runner calls and job
    connections share one SSH connection to the instance.

    Args:
        job: `JobModel` with `project`, `instance` and `instance.project` fields loaded.
        ports: The container ports to forward. Connections are reused only for the same
            `ports`, so callers should pass the same `ports` for the same purpose.
    """
    instance = get_or_error(job.instance)
    jpd = get_job_provisioning_data(job)
    assert jpd is not None
    assert jpd.hostname is not None
    assert jpd.ssh_port is not None
    jrd = get_job_runtime_data(job)
    job_project_key = FileContent(job.project.ssh_private_key)
    reusable = settings.SERVER_SSH_POOL_ENABLED
    forwards = tuple(Forward(host="localhost", port=port) for port in ports)
    options = {
        **SSH_DEFAULT_OPTIONS,
        "ConnectTimeout": str(int(JOB_SSH_CONNECT_TIMEOUT.total_seconds())),
        # Auto-close half-opened connections (the container not responding).
        "ServerAliveInterval": "10",
        "ServerAliveCountMax": "3",
        # Set ControlPersist to auto-close orphaned background ssh process
        # in case dstack server shutdown is not graceful.
        "ControlPersist": "2m",
    }

    if jpd.dockerized:
        # The instance connection reaches the SSH instance's head proxy, if any, since it is
        # also set as `JobProvisioningData.ssh_proxy`.
        instance_spec = get_instance_connection_spec(
            get_instance_ssh_private_keys(instance), jpd, jrd
        )
        return SSHConnectionSpec(
            target=SSHConnectionParams(
                hostname="localhost",
                username="root",
                port=_get_container_ssh_port(jrd),
            ),
            identity=job_project_key,
            forwards=forwards,
            owner=JobOwner(job.id),
            reusable=reusable and instance_spec.reusable,
            via=instance_spec,
            options=options,
        )

    hops: tuple[SSHHop, ...] = ()
    if jpd.ssh_proxy is not None:
        # See `get_container_ssh_credentials()` on why the job's project key is used.
        hops = (SSHHop(params=jpd.ssh_proxy, identity=job_project_key),)
    return SSHConnectionSpec(
        target=SSHConnectionParams(
            hostname=jpd.hostname,
            username=jpd.username,
            port=jpd.ssh_port,
        ),
        identity=job_project_key,
        forwards=forwards,
        owner=JobOwner(job.id),
        reusable=reusable,
        hops=hops,
        options=options,
    )


def _get_container_ssh_port(jrd: Optional[JobRuntimeData]) -> int:
    """Returns the host port of the container's SSH server on VM-based backends."""
    if jrd is not None and jrd.ports is not None:
        return jrd.ports.get(DSTACK_RUNNER_SSH_PORT, DSTACK_RUNNER_SSH_PORT)
    return DSTACK_RUNNER_SSH_PORT
