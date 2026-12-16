from collections.abc import Iterable

from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.routers import RouterType
from dstack._internal.core.models.runs import JobSpec, RunSpec
from dstack._internal.server.models import ReadinessGateModel

ROUTABLE_READINESS_GATE_TYPE = "dstack.ai/routable"
"""Opened once every running router replica of the service lists the worker replica as ready,
that is, routes requests to it. Only SMG routers are supported.
"""


def get_readiness_gate_types(run_spec: RunSpec, job_spec: JobSpec) -> list[str]:
    """Returns the types of the gates that the job gets once it starts running."""
    configuration = run_spec.configuration
    if not isinstance(configuration, ServiceConfiguration):
        return []
    # Only the first node of a replica receives requests, and only its readiness is tracked
    if job_spec.job_num != 0:
        return []
    router_group = next((g for g in configuration.replica_groups if g.router is not None), None)
    if (
        router_group is None
        or router_group.router is None
        or router_group.router.type != RouterType.SMG
    ):
        return []
    if job_spec.replica_group not in {g.name for g in configuration.worker_replica_groups}:
        return []
    return [ROUTABLE_READINESS_GATE_TYPE]


def are_readiness_gates_open(readiness_gates: Iterable[ReadinessGateModel]) -> bool:
    return all(gate.opened for gate in readiness_gates)
