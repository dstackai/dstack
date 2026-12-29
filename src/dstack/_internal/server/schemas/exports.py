from dstack._internal.core.models.common import CoreModel
from dstack._internal.core.models.exports import ExportedFleetPolicy, ExportedModelPolicy


class CreateExportRequest(CoreModel):
    name: str
    is_global: bool = False
    importer_projects: list[str] = []
    exported_fleets: list[str] = []
    exported_gateways: list[str] = []
    exported_models: list[str] = []


class UpdateExportRequest(CoreModel):
    name: str
    set_global: bool = False
    unset_global: bool = False
    add_importer_projects: list[str] = []
    remove_importer_projects: list[str] = []
    add_exported_fleets: list[str] = []
    remove_exported_fleets: list[str] = []
    add_exported_gateways: list[str] = []
    remove_exported_gateways: list[str] = []
    add_exported_models: list[str] = []
    remove_exported_models: list[str] = []


class DeleteExportRequest(CoreModel):
    name: str


class SetExportedFleetPolicyRequest(CoreModel):
    export_name: str
    fleet_name: str
    policy: ExportedFleetPolicy


class SetExportedModelPolicyRequest(CoreModel):
    export_name: str
    model_name: str
    policy: ExportedModelPolicy
