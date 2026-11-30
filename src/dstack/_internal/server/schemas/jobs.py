from typing import Annotated
from uuid import UUID

from pydantic import Field

from dstack._internal.core.models.common import CoreModel
from dstack._internal.core.models.runs import Job


class GetJobRequest(CoreModel):
    id: Annotated[UUID, Field(description="The ID of the job submission")]


class GetJobResponse(CoreModel):
    run_id: Annotated[UUID, Field(description="The ID of the run the job belongs to")]
    run_name: Annotated[str, Field(description="The name of the run the job belongs to")]
    job: Annotated[
        Job, Field(description="The job with only the requested submission in `job_submissions`")
    ]
