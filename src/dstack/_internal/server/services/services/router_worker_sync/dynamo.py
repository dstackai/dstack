"""Check that Dynamo frontends route requests to workers (async, SSH-tunneled)."""

import enum
from typing import Annotated, Optional
from urllib.parse import urlsplit
from uuid import UUID

from httpx2 import AsyncClient, RequestError
from prometheus_client.parser import text_string_to_metric_families
from pydantic import Field, OnErrorOmit, TypeAdapter, ValidationError

# > Because of runtime limitations, Pydantic will require using the TypedDict type from
# > typing_extensions when using Python 3.12 and lower.
from typing_extensions import NotRequired, TypedDict

from dstack._internal.core.errors import SSHError
from dstack._internal.core.models.configurations import ServiceConfiguration
from dstack._internal.core.models.runs import JobStatus
from dstack._internal.server.models import JobModel, RunModel
from dstack._internal.server.services.jobs import get_job_spec
from dstack._internal.server.services.jobs.replica_connections.http_client import (
    ResponseTooLargeError,
    format_response_body,
    get_service_replica_client,
    request_limited,
)
from dstack._internal.server.services.logging import fmt
from dstack._internal.server.services.readiness_gates import (
    DYNAMO_SYSTEM_PORT_ENV,
    ROUTABLE_READINESS_GATE_OPENED_EVENT_MESSAGE,
    ROUTABLE_READINESS_GATE_TYPE,
)
from dstack._internal.server.services.runs import get_run_spec
from dstack._internal.server.services.runs.replicas import job_belongs_to_group
from dstack._internal.server.utils.common import gather_map_async
from dstack._internal.utils.logging import get_logger

logger = get_logger(__name__)


async def get_routable_workers(run_model: RunModel) -> dict[UUID, str]:
    """
    Finds the running worker jobs with a closed routable gate that every running frontend
    replica routes requests to.

    A worker also counts if a frontend replica excludes it because its model configuration
    differs from that of the workers the frontend replica routes requests to now: the frontend
    replica routes requests to it once they are gone, so the rolling deployment must replace
    them. A worker also counts if a frontend replica doesn't report its worker states (Dynamo
    < 1.7.0) but has discovered the worker.

    Returns:
        The ids of the worker jobs, mapped to the messages of the events to emit when opening
        their gates. Empty if any running frontend replica doesn't return its worker states.
    """
    run_spec = get_run_spec(run_model)
    configuration = run_spec.configuration
    if not isinstance(configuration, ServiceConfiguration):
        return {}
    router_group = next((g for g in configuration.replica_groups if g.router is not None), None)
    if router_group is None:
        return {}
    assert router_group.name is not None, "Replica group name is set by validation"
    frontend_jobs = [
        j
        for j in run_model.jobs
        if job_belongs_to_group(j, router_group.name) and j.status == JobStatus.RUNNING
    ]
    worker_group_names = {g.name for g in configuration.worker_replica_groups}
    worker_jobs = [
        j
        for j in run_model.jobs
        if j.status == JobStatus.RUNNING
        and get_job_spec(j).replica_group in worker_group_names
        and _has_closed_routable_gate(j)
    ]
    if not frontend_jobs or not worker_jobs:
        return {}

    job_id_to_worker_ids: dict[UUID, frozenset[int]] = {}
    for worker_job, worker_ids in await gather_map_async(
        worker_jobs, _get_worker_ids, max_concurrency=_MAX_REPLICA_CONCURRENCY
    ):
        if worker_ids:
            job_id_to_worker_ids[worker_job.id] = worker_ids
    if not job_id_to_worker_ids:
        return {}
    worker_ids = frozenset().union(*job_id_to_worker_ids.values())

    async def get_frontend_routabilities(
        frontend_job: JobModel,
    ) -> Optional[dict[int, _Routability]]:
        return await _get_frontend_routabilities(frontend_job, worker_ids=worker_ids)

    frontends_routabilities: list[dict[int, _Routability]] = []
    for _, routabilities in await gather_map_async(
        frontend_jobs, get_frontend_routabilities, max_concurrency=_MAX_REPLICA_CONCURRENCY
    ):
        # A frontend replica that didn't return its worker states may not route requests to
        # any of them
        if routabilities is None:
            return {}
        frontends_routabilities.append(routabilities)

    job_id_to_event_message: dict[UUID, str] = {}
    for worker_job in worker_jobs:
        job_worker_ids = job_id_to_worker_ids.get(worker_job.id)
        if job_worker_ids is None:
            continue
        job_routabilities = {
            routabilities.get(worker_id, _Routability.NOT_ROUTABLE)
            for routabilities in frontends_routabilities
            for worker_id in job_worker_ids
        }
        if _Routability.NOT_ROUTABLE in job_routabilities:
            continue
        if _Routability.EXCLUDED_AS_INCOMPATIBLE in job_routabilities:
            logger.warning(
                "Worker %s: a frontend replica excludes the worker as incompatible with the"
                " workers it routes requests to (checksum_mismatch)",
                fmt(worker_job),
            )
            job_id_to_event_message[worker_job.id] = _EXCLUDED_AS_INCOMPATIBLE_EVENT_MESSAGE
        elif _Routability.UNREPORTED in job_routabilities:
            logger.warning(
                "Worker %s: a frontend replica doesn't report its worker states", fmt(worker_job)
            )
            job_id_to_event_message[worker_job.id] = _UNREPORTED_EVENT_MESSAGE
        else:
            job_id_to_event_message[worker_job.id] = ROUTABLE_READINESS_GATE_OPENED_EVENT_MESSAGE
    return job_id_to_event_message


class _Routability(enum.Enum):
    ROUTABLE = enum.auto()
    EXCLUDED_AS_INCOMPATIBLE = enum.auto()
    """
    The frontend excludes the worker because its model deployment card checksum differs from
    that of the workers it routes requests to. It routes requests to the worker once they are
    gone.
    """
    UNREPORTED = enum.auto()
    """The frontend has discovered the worker, but doesn't report its worker states."""
    NOT_ROUTABLE = enum.auto()


_EXCLUDED_AS_INCOMPATIBLE_EVENT_MESSAGE = (
    "Worker considered ready, though router replicas route requests to it only once the current"
    " workers are gone: its model configuration differs from theirs (checksum_mismatch)"
)
_UNREPORTED_EVENT_MESSAGE = (
    "Worker considered ready, though a router replica doesn't report whether it routes requests"
    " to it (requires Dynamo 1.7.0 or later)"
)

_MAX_REPLICA_CONCURRENCY = 8

# Requests are made over a UDS tunnel to the replica, so the authority is a placeholder
# for debugging purposes only
_FRONTEND_BASE_URL = "http://frontend"
_FRONTEND_MAX_METRICS_RESPONSE_BYTES = 16 * 1024 * 1024
_FRONTEND_MAX_HEALTH_RESPONSE_BYTES = 4 * 1024 * 1024
_FRONTEND_MAX_HEALTH_INSTANCES = 65536
# https://github.com/ai-dynamo/dynamo/blob/v1.7.1/lib/llm/src/http/service/worker_metrics.rs
_FRONTEND_WORKER_STATE_METRIC = "dynamo_frontend_router_worker_state"
_FRONTEND_WORKER_STATE_AVAILABLE = "available"
_FRONTEND_WORKER_STATE_EXCLUDED = "excluded"
_FRONTEND_WORKER_REASON_CHECKSUM_MISMATCH = "checksum_mismatch"

_WORKER_BASE_URL = "http://worker"
_WORKER_MAX_METRICS_RESPONSE_BYTES = 16 * 1024 * 1024
# https://github.com/ai-dynamo/dynamo/blob/v1.7.1/lib/runtime/src/metrics.rs
# The hex instance ID that the runtime adds to all metrics of the worker
_WORKER_ID_LABEL = "worker_id"


def _has_closed_routable_gate(job: JobModel) -> bool:
    return any(
        gate.type == ROUTABLE_READINESS_GATE_TYPE and not gate.opened
        for gate in job.readiness_gates
    )


async def _get_worker_ids(job: JobModel) -> Optional[frozenset[int]]:
    """
    Returns the instance IDs of the Dynamo worker processes that serve their system server on
    the service port. A worker gets one ID when it connects to discovery, before it has loaded
    the model.
    """
    log_prefix = f"Worker {fmt(job)}"
    try:
        async with get_service_replica_client(job) as client:
            metrics = await _get_metrics(
                client,
                log_prefix=log_prefix,
                url=f"{_WORKER_BASE_URL}/metrics",
                max_response_bytes=_WORKER_MAX_METRICS_RESPONSE_BYTES,
            )
    except _RequestFailedError:
        return None
    except SSHError as e:
        _log_unreachable_replica(log_prefix=log_prefix, error=e)
        return None
    except Exception:
        logger.exception("%s: unexpected error when getting the worker ID", log_prefix)
        return None
    worker_ids: set[int] = set()
    try:
        for family in text_string_to_metric_families(metrics):
            for sample in family.samples:
                worker_id = sample.labels.get(_WORKER_ID_LABEL)
                if worker_id is not None:
                    worker_ids.add(int(worker_id, 16))
    except ValueError as e:
        logger.warning("%s: GET /metrics: parsing failed: %r", log_prefix, e)
        return None
    if not worker_ids:
        logger.debug(
            "%s: GET /metrics: no %s label, is %s set to the service port?",
            log_prefix,
            _WORKER_ID_LABEL,
            DYNAMO_SYSTEM_PORT_ENV,
        )
        return None
    return frozenset(worker_ids)


async def _get_frontend_routabilities(
    job: JobModel, *, worker_ids: frozenset[int]
) -> Optional[dict[int, _Routability]]:
    """
    Returns whether the frontend replica routes requests to each of the workers, or `None` if
    it doesn't return its worker states.
    """
    log_prefix = f"Router {fmt(job)}"
    try:
        async with get_service_replica_client(job) as client:
            worker_states = await _get_frontend_worker_states(client, log_prefix=log_prefix)
            if worker_states is not None:
                return _get_routabilities(worker_states, worker_ids=worker_ids)
            # A frontend reports no worker states before Dynamo 1.7.0, but also before it has
            # discovered any worker. The worker states are requested again after listing the
            # discovered workers, since the frontend could discover workers in between.
            # Workers register their model card before their endpoints, so a frontend that
            # lists a worker but reports no worker states doesn't report them at all.
            discovered_worker_ids = await _get_frontend_discovered_worker_ids(
                client, log_prefix=log_prefix
            )
            worker_states = await _get_frontend_worker_states(client, log_prefix=log_prefix)
            if worker_states is not None:
                return _get_routabilities(worker_states, worker_ids=worker_ids)
    except _RequestFailedError:
        return None
    except SSHError as e:
        _log_unreachable_replica(log_prefix=log_prefix, error=e)
        return None
    except Exception:
        logger.exception("%s: unexpected error when getting worker states", log_prefix)
        return None
    if worker_ids & discovered_worker_ids:
        logger.debug("%s: GET /metrics: no worker states", log_prefix)
    return {
        worker_id: _Routability.UNREPORTED
        if worker_id in discovered_worker_ids
        else _Routability.NOT_ROUTABLE
        for worker_id in worker_ids
    }


class _RequestFailedError(Exception):
    """A request to a replica failed. The reason is already logged."""


_WorkerStates = dict[int, set[tuple[str, str]]]
"""The (state, reason) pairs of each worker, by its instance ID."""


async def _get_frontend_worker_states(
    client: AsyncClient, *, log_prefix: str
) -> Optional[_WorkerStates]:
    """Returns `None` if the frontend reports no worker states."""
    metrics = await _get_metrics(
        client,
        log_prefix=log_prefix,
        url=f"{_FRONTEND_BASE_URL}/metrics",
        max_response_bytes=_FRONTEND_MAX_METRICS_RESPONSE_BYTES,
    )
    try:
        family = next(
            (
                f
                for f in text_string_to_metric_families(metrics)
                if f.name == _FRONTEND_WORKER_STATE_METRIC
            ),
            None,
        )
        if family is None:
            return None
        worker_states: _WorkerStates = {}
        for sample in family.samples:
            # Dynamo 1.7 reports only the current states, set to 1. Others are skipped in
            # case a later version reports them too
            if sample.value != 1:
                continue
            worker_id = int(sample.labels["router_worker_id"])
            state = (sample.labels["state"], sample.labels["reason"])
            worker_states.setdefault(worker_id, set()).add(state)
    except (ValueError, KeyError) as e:
        logger.warning("%s: GET /metrics: parsing failed: %r", log_prefix, e)
        raise _RequestFailedError() from e
    return worker_states


def _get_routabilities(
    worker_states: _WorkerStates, *, worker_ids: frozenset[int]
) -> dict[int, _Routability]:
    return {
        worker_id: _get_routability(worker_states.get(worker_id, set()))
        for worker_id in worker_ids
    }


def _get_routability(states: set[tuple[str, str]]) -> _Routability:
    # A frontend reports a state for each model a worker serves, such as each LoRA adapter
    # it has loaded
    if not states:
        return _Routability.NOT_ROUTABLE
    available = {s for s in states if s[0] == _FRONTEND_WORKER_STATE_AVAILABLE}
    if available == states:
        return _Routability.ROUTABLE
    incompatible = {
        s
        for s in states
        if s == (_FRONTEND_WORKER_STATE_EXCLUDED, _FRONTEND_WORKER_REASON_CHECKSUM_MISMATCH)
    }
    if available | incompatible == states:
        return _Routability.EXCLUDED_AS_INCOMPATIBLE
    return _Routability.NOT_ROUTABLE


# https://github.com/ai-dynamo/dynamo/blob/v1.7.1/lib/llm/src/http/service/health.rs
# Only fields used to identify the discovered workers are included
class _Instance(TypedDict):
    instance_id: int


class _HealthResponse(TypedDict):
    instances: NotRequired[
        Annotated[list[OnErrorOmit[_Instance]], Field(max_length=_FRONTEND_MAX_HEALTH_INSTANCES)]
    ]


_health_response_ta = TypeAdapter(_HealthResponse)


async def _get_frontend_discovered_worker_ids(client: AsyncClient, *, log_prefix: str) -> set[int]:
    """Returns the instance IDs of all processes that the frontend has discovered."""
    # Dynamo >= 1.7.0 lists the instances only if asked to, earlier versions always do
    url = f"{_FRONTEND_BASE_URL}/health?instances=true"
    status_code, raw_response = await _request(
        client,
        log_prefix=log_prefix,
        url=url,
        max_response_bytes=_FRONTEND_MAX_HEALTH_RESPONSE_BYTES,
        ok_status_codes=(200, 503),
    )
    # The frontend answers 503 without instances until it's ready
    if status_code == 503:
        return set()
    try:
        response = _health_response_ta.validate_json(raw_response)
    except ValidationError as e:
        logger.warning("%s: GET /health: response validation failed: %s", log_prefix, e)
        raise _RequestFailedError() from e
    return {instance["instance_id"] for instance in response.get("instances", [])}


async def _get_metrics(
    client: AsyncClient, *, log_prefix: str, url: str, max_response_bytes: int
) -> str:
    _, raw_response = await _request(
        client, log_prefix=log_prefix, url=url, max_response_bytes=max_response_bytes
    )
    return raw_response.decode(errors="replace")


async def _request(
    client: AsyncClient,
    *,
    log_prefix: str,
    url: str,
    max_response_bytes: int,
    ok_status_codes: tuple[int, ...] = (200,),
) -> tuple[int, bytes]:
    path = urlsplit(url).path
    try:
        status_code, raw_response = await request_limited(
            client, "GET", url, max_response_bytes=max_response_bytes
        )
    except RequestError as e:
        logger.debug("%s: GET %s: request failed: %r", log_prefix, path, e)
        raise _RequestFailedError() from e
    except ResponseTooLargeError as e:
        logger.warning("%s: GET %s: response too large", log_prefix, path)
        raise _RequestFailedError() from e
    if status_code not in ok_status_codes:
        logger.warning(
            "%s: GET %s: unexpected status code: %d: %s",
            log_prefix,
            path,
            status_code,
            format_response_body(raw_response),
        )
        raise _RequestFailedError()
    return status_code, raw_response


def _log_unreachable_replica(log_prefix: str, error: SSHError) -> None:
    # A job only reaches `RUNNING` after the server has talked to its runner over SSH, so an
    # unreachable replica is always a regression
    logger.warning("%s: failed to connect: %r", log_prefix, error)
