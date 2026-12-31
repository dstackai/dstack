import uuid
from typing import Optional

from dstack._internal.core.models.common import CoreModel
from dstack._internal.core.models.exports import ExportedFleetPolicy


class ImportExportedFleet(CoreModel):
    id: uuid.UUID
    name: str
    policy: Optional[ExportedFleetPolicy] = None
    """`None` if the fleet is exported without a policy."""


class ImportExportedGateway(CoreModel):
    id: uuid.UUID
    name: str


class ImportExportedModel(CoreModel):
    name: str
    base_url: Optional[str] = None
    """`base_url` is the importer project's model endpoint on the gateway that serves the model.
    `None` while no service of the exporter project serves the model to importer projects.
    """
    ready: bool = False
    """Whether a replica of the service that serves the model is ready for requests."""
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
