from datetime import datetime
from typing import Annotated, List, Optional
from uuid import UUID

from pydantic import Field

from dstack._internal.core.errors import ServerClientError
from dstack._internal.core.models.common import CoreModel
from dstack._internal.core.models.volumes import AnyVolumeConfiguration
from dstack._internal.utils.common import EntityID, EntityName, EntityNameOrID


class ListVolumesRequest(CoreModel):
    project_name: Optional[str] = None
    only_active: bool = False
    prev_created_at: Optional[datetime] = None
    prev_id: Optional[UUID] = None
    limit: int = Field(100, ge=0, le=100)
    ascending: bool = False


class GetVolumeRequest(CoreModel):
    name: Optional[str] = None
    id: Optional[UUID] = None

    def get_name_or_id(self) -> EntityNameOrID:
        if self.id is not None:
            return EntityID(id=self.id)
        elif self.name is not None:
            return EntityName(name=self.name)
        else:
            raise ServerClientError("name or id must be specified")


class CreateVolumeRequest(CoreModel):
    configuration: Annotated[AnyVolumeConfiguration, Field(discriminator="backend")]


class DeleteVolumesRequest(CoreModel):
    names: List[str]
