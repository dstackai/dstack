from datetime import datetime
from typing import List, Optional, Union

from pydantic import UUID4

from dstack._internal.core.backends.models import BackendInfo
from dstack._internal.core.models.common import CoreModel
from dstack._internal.core.models.users import ProjectRole, User


class MemberPermissions(CoreModel):
    can_manage_ssh_fleets: bool
    can_manage_secrets: bool = False
    """Default is for client-side compatibility with older servers.
    Always explicitly set on the server."""


class Member(CoreModel):
    user: User
    project_role: ProjectRole
    permissions: MemberPermissions


class Project(CoreModel):
    project_id: UUID4
    project_name: str
    owner: User
    created_at: Optional[datetime] = None
    backends: List[BackendInfo]
    members: List[Member]
    is_public: bool = False
    templates_repo: Optional[str] = None
    allow_marketplace_fleet_imports: bool = False
    """
    `True` if any project can export fleets with a `marketplace` policy to this project,
    also if the exporter is not an admin of this project.
    """


class ProjectsInfoList(CoreModel):
    total_count: Optional[int] = None
    projects: List[Project]


# For backward compatibility with 0.20 clients, endpoints return `List[Project]` if `total_count` is None.
# TODO: Replace with ProjectsInfoList in 0.21.
ProjectsInfoListOrProjectsList = Union[List[Project], ProjectsInfoList]


class ProjectHookConfig(CoreModel):
    """
    This class can be inherited to extend the project creation configuration passed to the hooks.
    """

    pass
