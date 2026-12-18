import uuid

import pytest
from httpx2 import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.models.runs import JobStatus, JobTerminationReason
from dstack._internal.core.models.users import GlobalRole, ProjectRole
from dstack._internal.server.services.projects import add_project_member
from dstack._internal.server.testing.common import (
    create_job,
    create_project,
    create_repo,
    create_run,
    create_user,
    get_auth_headers,
)

pytestmark = pytest.mark.usefixtures("image_config_mock")


class TestGetJob:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_403_if_not_project_member(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        response = await client.post(
            f"/api/project/{project.name}/jobs/get",
            headers=get_auth_headers(user.token),
            json={"id": str(uuid.uuid4())},
        )
        assert response.status_code == 403

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_only_requested_submission(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session, project=project, repo=repo, user=user, run_name="test-run"
        )
        first_submission = await create_job(
            session=session,
            run=run,
            submission_num=0,
            status=JobStatus.FAILED,
            termination_reason=JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
        )
        await create_job(session=session, run=run, submission_num=1)
        response = await client.post(
            f"/api/project/{project.name}/jobs/get",
            headers=get_auth_headers(user.token),
            json={"id": str(first_submission.id)},
        )
        assert response.status_code == 200
        data = response.json()
        assert data["run_id"] == str(run.id)
        assert data["run_name"] == "test-run"
        assert data["job"]["job_spec"]["job_name"] == first_submission.job_name
        assert [s["id"] for s in data["job"]["job_submissions"]] == [str(first_submission.id)]
        submission = data["job"]["job_submissions"][0]
        assert submission["submission_num"] == 0
        assert submission["status"] == "failed"
        assert submission["termination_reason"] == "failed_to_start_due_to_no_capacity"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_jobs_of_deleted_runs(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user)
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        repo = await create_repo(session=session, project_id=project.id)
        run = await create_run(
            session=session, project=project, repo=repo, user=user, deleted=True
        )
        job = await create_job(session=session, run=run)
        response = await client.post(
            f"/api/project/{project.name}/jobs/get",
            headers=get_auth_headers(user.token),
            json={"id": str(job.id)},
        )
        assert response.status_code == 200
        assert response.json()["job"]["job_submissions"][0]["id"] == str(job.id)

    @pytest.mark.asyncio
    @pytest.mark.parametrize("test_db", ["sqlite", "postgres"], indirect=True)
    async def test_returns_400_if_job_in_another_project(
        self, test_db, session: AsyncSession, client: AsyncClient
    ):
        user = await create_user(session=session, global_role=GlobalRole.USER)
        project = await create_project(session=session, owner=user, name="project")
        await add_project_member(
            session=session, project=project, user=user, project_role=ProjectRole.USER
        )
        other_project = await create_project(session=session, owner=user, name="other-project")
        repo = await create_repo(session=session, project_id=other_project.id)
        run = await create_run(session=session, project=other_project, repo=repo, user=user)
        job = await create_job(session=session, run=run)
        response = await client.post(
            f"/api/project/{project.name}/jobs/get",
            headers=get_auth_headers(user.token),
            json={"id": str(job.id)},
        )
        assert response.status_code == 400
        assert response.json()["detail"][0]["code"] == "resource_not_exists"
