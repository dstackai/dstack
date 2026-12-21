import uuid
from collections.abc import AsyncGenerator, Generator, Sequence
from contextlib import asynccontextmanager, contextmanager
from typing import Optional

import httpx2
import pytest
from httpx2 import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from dstack._internal.core.errors import SSHError
from dstack._internal.core.models.configurations import parse_run_configuration
from dstack._internal.core.models.runs import JobStatus, RunStatus
from dstack._internal.server.models import JobModel, RunModel
from dstack._internal.server.services.readiness_gates import (
    ROUTABLE_READINESS_GATE_OPENED_EVENT_MESSAGE,
)
from dstack._internal.server.services.services.router_worker_sync import dynamo
from dstack._internal.server.services.services.router_worker_sync.dynamo import (
    _EXCLUDED_AS_INCOMPATIBLE_EVENT_MESSAGE,
    _UNREPORTED_EVENT_MESSAGE,
    get_routable_workers,
)
from dstack._internal.server.testing.common import (
    create_job,
    create_project,
    create_readiness_gate,
    create_repo,
    create_run,
    create_user,
    get_run_spec,
)

# Instance IDs as seen in a Dynamo 1.7.1 deployment
_WORKER_IDS = [7587899658001146394, 7587899658001146735, 7587899658001146999]


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
class TestGetRoutableWorkers:
    async def test_returns_workers_available_on_every_frontend(
        self, test_db, session: AsyncSession
    ):
        run, frontend_jobs, worker_jobs = await _create_dynamo_service_run(
            session, frontend_count=2, worker_count=3
        )
        frontend_states = [
            (_WORKER_IDS[0], "available", "none"),
            (_WORKER_IDS[1], "available", "none"),
        ]
        replicas = {
            frontend_jobs[0].id: _FakeReplica(metrics=_frontend_metrics(frontend_states)),
            # The second frontend hasn't committed the second worker yet, and neither frontend
            # has discovered the third one
            frontend_jobs[1].id: _FakeReplica(
                metrics=_frontend_metrics(
                    [frontend_states[0], (_WORKER_IDS[1], "pending", "initializing")]
                )
            ),
            **_worker_replicas(worker_jobs),
        }

        with _fake_replicas(replicas):
            result = await get_routable_workers(run)

        assert result == {worker_jobs[0].id: ROUTABLE_READINESS_GATE_OPENED_EVENT_MESSAGE}

    @pytest.mark.parametrize(
        ("states", "expected_message"),
        [
            pytest.param(
                [("excluded", "checksum_mismatch")],
                _EXCLUDED_AS_INCOMPATIBLE_EVENT_MESSAGE,
                id="checksum-mismatch",
            ),
            pytest.param(
                [("available", "none"), ("excluded", "checksum_mismatch")],
                _EXCLUDED_AS_INCOMPATIBLE_EVENT_MESSAGE,
                id="checksum-mismatch-in-one-group",
            ),
            pytest.param(
                [("available", "none"), ("available", "none")],
                ROUTABLE_READINESS_GATE_OPENED_EVENT_MESSAGE,
                id="available-in-every-group",
            ),
            pytest.param([("available", "none"), ("pending", "initializing")], None, id="pending"),
            pytest.param([("excluded", "unavailable")], None, id="unavailable"),
            pytest.param([("excluded", "invalid_config")], None, id="invalid-config"),
        ],
    )
    async def test_evaluates_worker_states(
        self,
        test_db,
        session: AsyncSession,
        states: list[tuple[str, str]],
        expected_message: Optional[str],
    ):
        # A worker has a state in each worker group it belongs to, here one per model
        run, [frontend_job], [worker_job] = await _create_dynamo_service_run(session)
        frontend_states = [
            (_WORKER_IDS[0], state, reason, f"model-{i}")
            for i, (state, reason) in enumerate(states)
        ]
        replicas = {
            frontend_job.id: _FakeReplica(metrics=_frontend_metrics(frontend_states)),
            **_worker_replicas([worker_job]),
        }

        with _fake_replicas(replicas):
            result = await get_routable_workers(run)

        if expected_message is None:
            assert result == {}
        else:
            assert result == {worker_job.id: expected_message}

    async def test_opens_gates_of_workers_discovered_by_frontend_without_worker_states(
        self, test_db, session: AsyncSession
    ):
        # Frontends before Dynamo 1.7.0 don't report worker states
        run, [frontend_job], worker_jobs = await _create_dynamo_service_run(
            session, worker_count=2
        )
        frontend = _FakeReplica(
            metrics=_OTHER_METRICS,
            health=_health([_WORKER_IDS[0]]),
        )
        replicas = {frontend_job.id: frontend, **_worker_replicas(worker_jobs)}

        with _fake_replicas(replicas):
            result = await get_routable_workers(run)

        assert result == {worker_jobs[0].id: _UNREPORTED_EVENT_MESSAGE}
        assert frontend.paths == ["/metrics", "/health?instances=true", "/metrics"]

    async def test_rereads_worker_states_after_listing_discovered_workers(
        self, test_db, session: AsyncSession
    ):
        # The frontend discovers the worker after reporting no worker states
        run, [frontend_job], [worker_job] = await _create_dynamo_service_run(session)
        replicas = {
            frontend_job.id: _FakeReplica(
                metrics=[
                    _OTHER_METRICS,
                    _frontend_metrics([(_WORKER_IDS[0], "pending", "initializing")]),
                ],
                health=_health([_WORKER_IDS[0]]),
            ),
            **_worker_replicas([worker_job]),
        }

        with _fake_replicas(replicas):
            result = await get_routable_workers(run)

        assert result == {}

    async def test_does_not_open_gates_when_frontend_is_not_ready(
        self, test_db, session: AsyncSession
    ):
        run, [frontend_job], [worker_job] = await _create_dynamo_service_run(session)
        replicas = {
            frontend_job.id: _FakeReplica(
                metrics=_OTHER_METRICS,
                health={"status": "not_ready", "stage": "starting"},
                health_status_code=503,
            ),
            **_worker_replicas([worker_job]),
        }

        with _fake_replicas(replicas):
            result = await get_routable_workers(run)

        assert result == {}

    @pytest.mark.parametrize(
        "failing_frontend",
        ["connect-error", "status-code", "invalid-metrics", "invalid-health"],
    )
    async def test_returns_nothing_when_a_frontend_does_not_return_worker_states(
        self, test_db, session: AsyncSession, failing_frontend: str
    ):
        run, frontend_jobs, [worker_job] = await _create_dynamo_service_run(
            session, frontend_count=2
        )
        available = _frontend_metrics([(_WORKER_IDS[0], "available", "none")])
        failing = {
            "connect-error": _FakeReplica(connect_error=SSHError("Connection refused")),
            "status-code": _FakeReplica(metrics=available, metrics_status_code=500),
            "invalid-metrics": _FakeReplica(metrics="dynamo_frontend_router_worker_state{"),
            "invalid-health": _FakeReplica(metrics=_OTHER_METRICS, health={"instances": "x"}),
        }[failing_frontend]
        replicas = {
            frontend_jobs[0].id: _FakeReplica(metrics=available),
            frontend_jobs[1].id: failing,
            **_worker_replicas([worker_job]),
        }

        with _fake_replicas(replicas):
            result = await get_routable_workers(run)

        assert result == {}

    async def test_skips_workers_that_do_not_report_worker_id(
        self, test_db, session: AsyncSession
    ):
        # E.g. `DYN_SYSTEM_PORT` is not the service port, or the worker hasn't started yet
        run, [frontend_job], worker_jobs = await _create_dynamo_service_run(
            session, worker_count=3
        )
        replicas = {
            frontend_job.id: _FakeReplica(
                metrics=_frontend_metrics(
                    [(worker_id, "available", "none") for worker_id in _WORKER_IDS]
                )
            ),
            worker_jobs[0].id: _FakeReplica(metrics=_worker_metrics(_WORKER_IDS[0])),
            worker_jobs[1].id: _FakeReplica(metrics=_OTHER_METRICS),
            worker_jobs[2].id: _FakeReplica(connect_error=SSHError("Connection refused")),
        }

        with _fake_replicas(replicas):
            result = await get_routable_workers(run)

        assert result == {worker_jobs[0].id: ROUTABLE_READINESS_GATE_OPENED_EVENT_MESSAGE}

    async def test_checks_only_running_workers_with_closed_gates(
        self, test_db, session: AsyncSession
    ):
        run, [frontend_job], worker_jobs = await _create_dynamo_service_run(
            session, worker_count=2, opened_gate_indexes=[1]
        )
        etcd_job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            replica_num=10,
            replica_group_name="etcd",
        )
        run = await _load_run(session, run.id)
        opened_gate_worker = _FakeReplica(metrics=_worker_metrics(_WORKER_IDS[1]))
        etcd = _FakeReplica()
        replicas = {
            frontend_job.id: _FakeReplica(
                metrics=_frontend_metrics(
                    [(worker_id, "available", "none") for worker_id in _WORKER_IDS]
                )
            ),
            worker_jobs[0].id: _FakeReplica(metrics=_worker_metrics(_WORKER_IDS[0])),
            worker_jobs[1].id: opened_gate_worker,
            etcd_job.id: etcd,
        }

        with _fake_replicas(replicas):
            result = await get_routable_workers(run)

        assert result == {worker_jobs[0].id: ROUTABLE_READINESS_GATE_OPENED_EVENT_MESSAGE}
        assert opened_gate_worker.paths == []
        assert etcd.paths == []


class _FakeReplica:
    def __init__(
        self,
        *,
        metrics: str | Sequence[str] = "",
        metrics_status_code: int = 200,
        health: Optional[dict] = None,
        health_status_code: int = 200,
        connect_error: Optional[Exception] = None,
    ) -> None:
        """
        Args:
            metrics: The response to `GET /metrics`, or successive responses, the last one
                repeated.
            health: The response to `GET /health`. 404 if not set.
        """
        self._metrics = [metrics] if isinstance(metrics, str) else list(metrics)
        self._metrics_status_code = metrics_status_code
        self._health = health
        self._health_status_code = health_status_code
        self.connect_error = connect_error
        self.paths: list[str] = []

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.raw_path.decode()
        self.paths.append(path)
        if request.url.path == "/metrics":
            metrics = self._metrics.pop(0) if len(self._metrics) > 1 else self._metrics[0]
            return httpx2.Response(self._metrics_status_code, text=metrics)
        if request.url.path == "/health" and self._health is not None:
            return httpx2.Response(self._health_status_code, json=self._health)
        return httpx2.Response(404)


@contextmanager
def _fake_replicas(replicas: dict[uuid.UUID, _FakeReplica]) -> Generator[None, None, None]:
    """Route each job's client to its fake replica, keyed by the job id"""

    @asynccontextmanager
    async def get_service_replica_client(job: JobModel) -> AsyncGenerator[AsyncClient, None]:
        replica = replicas[job.id]
        if replica.connect_error is not None:
            raise replica.connect_error
        async with AsyncClient(transport=httpx2.MockTransport(replica.handle)) as client:
            yield client

    with pytest.MonkeyPatch.context() as monkeypatch:
        monkeypatch.setattr(dynamo, "get_service_replica_client", get_service_replica_client)
        yield


def _worker_replicas(worker_jobs: Sequence[JobModel]) -> dict[uuid.UUID, _FakeReplica]:
    return {
        job.id: _FakeReplica(metrics=_worker_metrics(worker_id))
        for job, worker_id in zip(worker_jobs, _WORKER_IDS)
    }


# A metric of no interest, to make sure that the worker states are not found by chance
_OTHER_METRICS = """\
# HELP dynamo_frontend_requests_total Total number of LLM requests processed
# TYPE dynamo_frontend_requests_total counter
dynamo_frontend_requests_total{endpoint="chat_completions",model="qwen",status="success"} 3
"""


def _frontend_metrics(states: Sequence[tuple]) -> str:
    """
    Args:
        states: (worker ID, state, reason) or (worker ID, state, reason, model) of the workers.
    """
    lines = [
        _OTHER_METRICS,
        "# HELP dynamo_frontend_router_worker_state"
        " Current router state of a discovered worker (1 = current state)",
        "# TYPE dynamo_frontend_router_worker_state gauge",
    ]
    for worker_id, state, reason, *model in states:
        labels = (
            f'model="{model[0] if model else "qwen"}",reason="{reason}",'
            f'router_worker_id="{worker_id}",state="{state}",target_component="backend",'
            'target_endpoint="generate",target_namespace="dynamo",worker_type="decode"'
        )
        lines.append(f"dynamo_frontend_router_worker_state{{{labels}}} 1")
    return "\n".join(lines) + "\n"


def _worker_metrics(worker_id: int) -> str:
    return f"""\
# HELP dynamo_component_uptime_seconds Total uptime of the DistributedRuntime in seconds
# TYPE dynamo_component_uptime_seconds gauge
dynamo_component_uptime_seconds 42.5
# HELP dynamo_component_requests_total Total number of requests processed by work handler
# TYPE dynamo_component_requests_total counter
dynamo_component_requests_total{{dynamo_component="backend",dynamo_endpoint="generate",dynamo_namespace="dynamo",worker_id="{worker_id:x}"}} 3
"""


def _health(instance_ids: Sequence[int]) -> dict:
    return {
        "status": "healthy",
        "endpoints": ["dyn://dynamo.backend.generate"],
        "instances": [
            {
                "component": "backend",
                "endpoint": "generate",
                "namespace": "dynamo",
                "instance_id": instance_id,
                "transport": {"tcp": f"10.0.0.1:41331/{instance_id:x}/dynamo/backend/generate"},
            }
            for instance_id in instance_ids
        ],
    }


async def _create_dynamo_service_run(
    session: AsyncSession,
    *,
    frontend_count: int = 1,
    worker_count: int = 1,
    opened_gate_indexes: Sequence[int] = (),
) -> tuple[RunModel, list[JobModel], list[JobModel]]:
    """
    Creates a running Dynamo service run with running frontend and worker jobs. Worker `i`
    reports worker ID `_WORKER_IDS[i]` and has a routable gate, opened if `i` is in
    `opened_gate_indexes`.

    Returns:
        The run, with its jobs and their gates loaded, its frontend jobs, and its worker jobs.
    """
    project = await create_project(session=session)
    user = await create_user(session=session)
    repo = await create_repo(session=session, project_id=project.id)
    configuration = parse_run_configuration(
        {
            "type": "service",
            "port": 8000,
            "gateway": False,
            "replicas": [
                {
                    "name": "frontend",
                    "count": 1,
                    "commands": ["python -m dynamo.frontend"],
                    "router": {"type": "dynamo"},
                },
                {"name": "etcd", "count": 1, "commands": ["etcd"]},
                {"name": "worker", "count": 1, "commands": ["worker"], "worker": True},
            ],
        }
    )
    run = await create_run(
        session=session,
        project=project,
        repo=repo,
        user=user,
        status=RunStatus.RUNNING,
        run_spec=get_run_spec(repo_id=repo.name, run_name="test-run", configuration=configuration),
    )
    frontend_jobs = [
        await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            replica_num=replica_num,
            replica_group_name="frontend",
        )
        for replica_num in range(frontend_count)
    ]
    worker_jobs = []
    for i in range(worker_count):
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            replica_num=frontend_count + i,
            replica_group_name="worker",
        )
        await create_readiness_gate(session=session, job=job, opened=i in opened_gate_indexes)
        worker_jobs.append(job)
    return await _load_run(session, run.id), frontend_jobs, worker_jobs


async def _load_run(session: AsyncSession, run_id: uuid.UUID) -> RunModel:
    res = await session.execute(
        select(RunModel)
        .where(RunModel.id == run_id)
        .options(selectinload(RunModel.jobs).selectinload(JobModel.readiness_gates))
        .execution_options(populate_existing=True)
    )
    return res.scalar_one()
