from datetime import datetime
from typing import Annotated, List, Optional
from uuid import UUID

from pydantic import Field

from dstack._internal.core.models.common import CoreModel
from dstack._internal.core.models.users import ProjectRole


class ListProjectsRequest(CoreModel):
    include_not_joined: Annotated[
        bool, Field(description="Include public projects where user is not a member.")
    ] = True
    username: Annotated[
        Optional[str],
        Field(
            description="Include only projects owned by or joined by this user, with this user's membership."
        ),
    ] = None
    return_total_count: Annotated[
        bool, Field(description="Return `total_count` with the total number of projects.")
    ] = False
    name_pattern: Annotated[
        Optional[str],
        Field(
            description="Include only projects with the name containing `name_pattern`.",
            pattern="^[a-zA-Z0-9-_]*$",
        ),
    ] = None
    prev_created_at: Annotated[
        Optional[datetime],
        Field(
            description="Paginate projects by specifying `created_at` of the last (first) project in previous batch for descending (ascending)."
        ),
    ] = None
    prev_id: Annotated[
        Optional[UUID],
        Field(
            description=(
                "Paginate projects by specifying `id` of the last (first) project in previous batch for descending (ascending)."
                " Must be used together with `prev_created_at`."
            )
        ),
    ] = None
    limit: Annotated[
        int, Field(ge=0, le=2000, description="Limit number of projects returned.")
    ] = 2000
    ascending: Annotated[
        bool,
        Field(
            description="Return projects sorted by `created_at` in ascending order. Defaults to descending."
        ),
    ] = False


class CreateProjectRequest(CoreModel):
    project_name: str
    is_public: bool = False
    templates_repo: Optional[str] = None


class UpdateProjectRequest(CoreModel):
    is_public: Optional[bool] = None
    templates_repo: Optional[str] = None
    reset_templates_repo: bool = False
    allow_marketplace_fleet_imports: Optional[bool] = None
    owner: Annotated[
        Optional[str],
        Field(
            description=(
                "The username of the new project owner. Must be a project admin."
                " Only global admins can change the owner."
            )
        ),
    ] = None


class DeleteProjectsRequest(CoreModel):
    projects_names: List[str]


class MemberSetting(CoreModel):
    username: Annotated[
        str,
        Field(description="The username or email of the user"),
    ]
    project_role: ProjectRole


class SetProjectMembersRequest(CoreModel):
    members: List[MemberSetting]


class AddProjectMemberRequest(CoreModel):
    members: List[MemberSetting]


class RemoveProjectMemberRequest(CoreModel):
    usernames: List[str]
