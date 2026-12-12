import asyncio
from collections.abc import Generator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from unittest.mock import AsyncMock, Mock, patch

import pytest
import pytest_asyncio
import time_machine
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.instances import InstanceStatus
from dstack._internal.core.models.runs import JobStatus
from dstack._internal.core.models.users import GlobalRole, ProjectRole
from dstack._internal.server.background.scheduled_tasks import prometheus_metrics
from dstack._internal.server.background.scheduled_tasks.prometheus_metrics import (
    collect_prometheus_metrics,
    delete_prometheus_metrics,
)
from dstack._internal.server.db import Database
from dstack._internal.server.models import JobModel, JobPrometheusMetrics
from dstack._internal.server.services.projects import add_project_member
from dstack._internal.server.testing.common import (
    create_instance,
    create_job,
    create_job_prometheus_metrics,
    create_project,
    create_repo,
    create_run,
    create_user,
    get_job_provisioning_data,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
@pytest.mark.usefixtures("test_db", "image_config_mock")
class TestCollectPrometheusMetrics:
    @pytest_asyncio.fixture
    async def job(self, request: pytest.FixtureRequest, session: AsyncSession) -> JobModel:
        dockerized: bool
        marker = request.node.get_closest_marker("dockerized")
        if marker is None:
            dockerized = True
        else:
            dockerized = marker.args[0]
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        repo = await create_repo(
            session=session,
            project_id=project.id,
        )
        instance = await create_instance(
            session=session,
            project=project,
            status=InstanceStatus.BUSY,
        )
        run = await create_run(
            session=session,
            project=project,
            repo=repo,
            user=user,
        )
        job = await create_job(
            session=session,
            run=run,
            status=JobStatus.RUNNING,
            job_provisioning_data=get_job_provisioning_data(dockerized=dockerized),
            instance_assigned=True,
            instance=instance,
        )
        return job

    @pytest.fixture
    def ssh_tunnel_mock(self) -> Generator[Mock, None, None]:
        with patch("dstack._internal.server.services.runner.pool.SSHTunnel") as SSHTunnelMock:
            yield SSHTunnelMock

    @pytest.fixture
    def shim_client_mock(self) -> Generator[Mock, None, None]:
        with patch(
            "dstack._internal.server.services.runner.client.ShimClient.from_address"
        ) as ShimClientMock:
            yield ShimClientMock.return_value

    @time_machine.travel(datetime(2023, 1, 2, 3, 5, 20, tzinfo=timezone.utc), tick=False)
    async def test_inserts_new_record(
        self, session: AsyncSession, job: JobModel, ssh_tunnel_mock: Mock, shim_client_mock: Mock
    ):
        shim_client_mock.get_task_metrics.return_value = "# prom response"

        await collect_prometheus_metrics()

        ssh_tunnel_mock.assert_called_once()
        shim_client_mock.get_task_metrics.assert_called_once()
        res = await session.execute(
            select(JobPrometheusMetrics).where(JobPrometheusMetrics.job_id == job.id)
        )
        metrics = res.scalar_one()
        assert metrics.text == "# prom response"
        assert metrics.collected_at == datetime(2023, 1, 2, 3, 5, 20, tzinfo=timezone.utc)

    @time_machine.travel(datetime(2023, 1, 2, 3, 5, 20, tzinfo=timezone.utc), tick=False)
    async def test_updates_record(
        self, session: AsyncSession, job: JobModel, ssh_tunnel_mock: Mock, shim_client_mock: Mock
    ):
        metrics = await create_job_prometheus_metrics(
            session=session,
            job=job,
            collected_at=datetime(2023, 1, 2, 3, 5, 0),
            text="# prom old response",
        )
        shim_client_mock.get_task_metrics.return_value = "# prom new response"

        await collect_prometheus_metrics()

        ssh_tunnel_mock.assert_called_once()
        shim_client_mock.get_task_metrics.assert_called_once()
        res = await session.execute(
            select(JobPrometheusMetrics)
            .where(JobPrometheusMetrics.job_id == job.id)
            .execution_options(populate_existing=True)
        )
        metrics = res.scalar_one()
        assert metrics.text == "# prom new response"
        assert metrics.collected_at == datetime(2023, 1, 2, 3, 5, 20, tzinfo=timezone.utc)

    @time_machine.travel(datetime(2023, 1, 2, 3, 5, 20, tzinfo=timezone.utc), tick=False)
    async def test_skips_recently_updated(
        self, session: AsyncSession, job: JobModel, ssh_tunnel_mock: Mock, shim_client_mock: Mock
    ):
        metrics = await create_job_prometheus_metrics(
            session=session,
            job=job,
            collected_at=datetime(2023, 1, 2, 3, 5, 15),
            text="# prom old response",
        )
        shim_client_mock.get_task_metrics.return_value = "# prom new response"

        await collect_prometheus_metrics()

        ssh_tunnel_mock.assert_not_called()
        shim_client_mock.get_task_metrics.assert_not_called()
        res = await session.execute(
            select(JobPrometheusMetrics)
            .where(JobPrometheusMetrics.job_id == job.id)
            .execution_options(populate_existing=True)
        )
        metrics = res.scalar_one()
        assert metrics.text == "# prom old response"
        assert metrics.collected_at == datetime(2023, 1, 2, 3, 5, 15, tzinfo=timezone.utc)

    @time_machine.travel(datetime(2023, 1, 2, 3, 5, 20, tzinfo=timezone.utc), tick=False)
    @pytest.mark.dockerized(False)
    async def test_skips_non_dockerized_jobs(
        self, session: AsyncSession, job: JobModel, ssh_tunnel_mock: Mock, shim_client_mock: Mock
    ):
        await collect_prometheus_metrics()

        ssh_tunnel_mock.assert_not_called()
        shim_client_mock.get_task_metrics.assert_not_called()
        res = await session.execute(
            select(JobPrometheusMetrics).where(JobPrometheusMetrics.job_id == job.id)
        )
        metrics = res.scalar_one_or_none()
        assert metrics is None


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["postgres"], indirect=True)
@pytest.mark.usefixtures("image_config_mock")
class TestCollectJobsMetrics:
    async def test_concurrent_batches_do_not_deadlock(
        self, test_db: Database, session: AsyncSession, monkeypatch: pytest.MonkeyPatch
    ):
        # Real Postgres is needed here: SQLite serializes writers and cannot expose
        # the row-lock cycle between two collectors writing overlapping batches.
        user = await create_user(session=session)
        project = await create_project(session=session, owner=user)
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(session=session, project=project, repo=repo, user=user)
        jobs = [await create_job(session=session, run=run, job_num=i) for i in range(2)]
        jobs.sort(key=lambda job: job.id)
        for job in jobs:
            await create_job_prometheus_metrics(session=session, job=job)

        first_updated = asyncio.Event()
        release_first = asyncio.Event()
        second_started = asyncio.Event()
        writer_pids: list[int] = []

        @asynccontextmanager
        async def get_session_ctx():
            async with test_db.get_session() as writer:
                pid = (await writer.execute(select(func.pg_backend_pid()))).scalar_one()
                writer_pids.append(pid)
                is_first = len(writer_pids) == 1
                # Fail promptly if inconsistent ordering reintroduces the deadlock.
                await writer.execute(text("SET LOCAL deadlock_timeout = '1ms'"))
                execute = writer.execute

                async def execute_and_pause(*args, **kwargs):
                    result = await execute(*args, **kwargs)
                    if is_first and not first_updated.is_set():
                        first_updated.set()
                        await release_first.wait()
                    return result

                if not is_first:
                    second_started.set()
                with patch.object(writer, "execute", side_effect=execute_and_pause):
                    yield writer
                await writer.commit()

        monkeypatch.setattr(prometheus_metrics, "get_session_ctx", get_session_ctx)
        monkeypatch.setattr(
            prometheus_metrics,
            "_collect_job_metrics",
            AsyncMock(side_effect=lambda job: f"# metrics for {job.id}"),
        )
        collected_at = datetime(2023, 1, 2, 3, 5, 20, tzinfo=timezone.utc)
        async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
            tasks.create_task(prometheus_metrics._collect_jobs_metrics(jobs, collected_at))
            await first_updated.wait()
            tasks.create_task(prometheus_metrics._collect_jobs_metrics(jobs[::-1], collected_at))
            await second_started.wait()
            # Wait for actual DB contention, without sleeps. With opposite write
            # orders, the second collector holds the other row before it blocks.
            async with test_db.get_session() as observer:
                while True:
                    blockers = (
                        await observer.execute(select(func.pg_blocking_pids(writer_pids[1])))
                    ).scalar_one()
                    if writer_pids[0] in blockers:
                        break
            release_first.set()

        metrics = (await session.execute(select(JobPrometheusMetrics))).scalars().all()
        assert {point.job_id: point.text for point in metrics} == {
            job.id: f"# metrics for {job.id}" for job in jobs
        }
        assert all(point.collected_at == collected_at for point in metrics)


@pytest.mark.asyncio
@pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
@pytest.mark.usefixtures("test_db", "image_config_mock")
class TestDeletePrometheusMetrics:
    @time_machine.travel(datetime(2023, 1, 2, 3, 5, 20, tzinfo=timezone.utc), tick=False)
    async def test_deletes_old_metrics(self, session: AsyncSession):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        repo = await create_repo(session=session, project_id=project.id)
        run_1 = await create_run(
            session=session, project=project, repo=repo, user=user, run_name="run-1"
        )
        job_1 = await create_job(session=session, run=run_1)
        # old metrics
        await create_job_prometheus_metrics(
            session=session,
            job=job_1,
            collected_at=datetime(2023, 1, 2, 2, 3, 30),
        )
        run_2 = await create_run(
            session=session, project=project, repo=repo, user=user, run_name="run-2"
        )
        job_2 = await create_job(session=session, run=run_2)
        # recent metrics
        metrics_2 = await create_job_prometheus_metrics(
            session=session,
            job=job_2,
            collected_at=datetime(2023, 1, 2, 3, 5, 0),
        )

        await delete_prometheus_metrics()

        res = await session.execute(
            select(JobPrometheusMetrics).join(JobModel).where(JobModel.project_id == project.id)
        )
        all_metrics = res.scalars().all()
        assert len(all_metrics) == 1
        assert all_metrics[0] == metrics_2
