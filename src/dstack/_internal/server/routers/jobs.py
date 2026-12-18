from typing import Annotated

from fastapi import APIRouter, Depends
from sqlalchemy.ext.asyncio import AsyncSession

from dstack._internal.core.errors import ResourceNotExistsError
from dstack._internal.server.db import get_session
from dstack._internal.server.models import ProjectModel, UserModel
from dstack._internal.server.schemas.jobs import GetJobRequest, GetJobResponse
from dstack._internal.server.security.permissions import ProjectMember
from dstack._internal.server.services import runs
from dstack._internal.server.utils.routers import (
    CustomJSONResponse,
    get_base_api_additional_responses,
)

project_router = APIRouter(
    prefix="/api/project/{project_name}/jobs",
    tags=["runs"],
    responses=get_base_api_additional_responses(),
)


@project_router.post("/get", response_model=GetJobResponse, summary="Get job")
async def get_job(
    body: GetJobRequest,
    session: Annotated[AsyncSession, Depends(get_session)],
    user_project: Annotated[tuple[UserModel, ProjectModel], Depends(ProjectMember())],
):
    """
    Returns a job given the ID of one of its submissions.
    The returned job only includes that submission.
    Can return jobs of deleted runs.
    """
    _, project = user_project
    job = await runs.get_job_by_submission_id(
        session=session, project=project, job_submission_id=body.id
    )
    if job is None:
        raise ResourceNotExistsError("Job not found")
    return CustomJSONResponse(job)
