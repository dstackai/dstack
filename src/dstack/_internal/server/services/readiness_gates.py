from collections.abc import Iterable

from dstack._internal.core.models.configurations import AnyRunConfiguration, ServiceConfiguration
from dstack._internal.core.models.routers import RouterType
from dstack._internal.core.models.runs import JobSpec, RunSpec
from dstack._internal.server.models import ReadinessGateModel

ROUTABLE_READINESS_GATE_TYPE = "dstack.ai/routable"
"""Opened once every running router replica of the service routes requests to the worker
replica. Workers of SMG and Dynamo routers get it.
"""

ROUTABLE_READINESS_GATE_OPENED_EVENT_MESSAGE = "Worker ready on all router replicas"

DYNAMO_SYSTEM_PORT_ENV = "DYN_SYSTEM_PORT"
"""The port of a Dynamo worker's system server, which is disabled if the variable is unset. The
server's `/metrics` carry the worker's instance ID, which the Dynamo frontend's per-worker states
refer to. Dynamo workers get the service port, since the replica tunnel only forwards that port.
"""

DYNAMO_MAX_SYSTEM_PORT = 32767
"""Dynamo reads `DYN_SYSTEM_PORT` as a 16-bit signed integer and fails to start if it's higher."""


def get_readiness_gate_types(run_spec: RunSpec, job_spec: JobSpec) -> list[str]:
    """Returns the types of the gates that the job gets once it starts running."""
    configuration = run_spec.configuration
    if not isinstance(configuration, ServiceConfiguration):
        return []
    # Only the first node of a replica receives requests, and only its readiness is tracked
    if job_spec.job_num != 0:
        return []
    if job_spec.replica_group not in {g.name for g in configuration.worker_replica_groups}:
        return []
    return [ROUTABLE_READINESS_GATE_TYPE]


def get_readiness_gate_env(
    configuration: AnyRunConfiguration, replica_group_name: str
) -> dict[str, str]:
    """
    Returns the environment variables that the replicas of the group need for their gates to be
    opened. The configuration may set them in `env`, but only to the same values.
    """
    if not isinstance(configuration, ServiceConfiguration):
        return {}
    router_group = next((g for g in configuration.replica_groups if g.router is not None), None)
    if (
        router_group is None
        or router_group.router is None
        or router_group.router.type != RouterType.DYNAMO
    ):
        return {}
    if replica_group_name not in {g.name for g in configuration.worker_replica_groups}:
        return {}
    return {DYNAMO_SYSTEM_PORT_ENV: str(configuration.port.container_port)}


def are_readiness_gates_open(readiness_gates: Iterable[ReadinessGateModel]) -> bool:
    return all(gate.opened for gate in readiness_gates)
