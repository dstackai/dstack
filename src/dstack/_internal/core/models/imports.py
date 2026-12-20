import uuid
from enum import Enum
from typing import Optional

from dstack._internal.core.models.common import CoreModel


class ImportExportedFleet(CoreModel):
    id: uuid.UUID
    name: str


class ImportExportedGateway(CoreModel):
    id: uuid.UUID
    name: str


class ImportExportedModelStatus(str, Enum):
    PROVISIONING = "provisioning"
    ACTIVE = "active"


class ImportExportedModel(CoreModel):
    name: str
    base_url: Optional[str] = None
    """`base_url` is the importer project's model endpoint on the gateway that serves the model.
    `None` while no service of the exporter project serves the model to importer projects.
    """
    status: Optional[ImportExportedModelStatus] = None
    """`provisioning` until a replica of the service that serves the model is ready for requests,
    then `active`. `None` while `base_url` is `None`.
    """
    gateway_region: Optional[str] = None
    """The region of the gateway that serves the model. `None` while `base_url` is `None`."""


class ImportExport(CoreModel):
    id: uuid.UUID
    name: str
    project_name: str
    exported_fleets: list[ImportExportedFleet]
    exported_gateways: list[ImportExportedGateway] = []
    exported_models: list[ImportExportedModel] = []


class Import(CoreModel):
    id: uuid.UUID
    export: ImportExport


class ListImportsResponse(CoreModel):
    imports: list[Import]
    warnings: list[str] = []
