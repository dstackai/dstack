from typing import List

from dstack._internal.core.compatibility.exports import (
    get_create_export_excludes,
    get_update_export_excludes,
)
from dstack._internal.core.models.common import validate_extra_ignore
from dstack._internal.core.models.exports import (
    Export,
    ExportedFleetPolicy,
    ExportedModelPolicy,
    ExportedModelPolicyListItem,
    ListExportedModelPoliciesResponse,
    ListExportsResponse,
)
from dstack._internal.server.schemas.exports import (
    CreateExportRequest,
    DeleteExportRequest,
    SetExportedFleetPolicyRequest,
    SetExportedModelPolicyRequest,
    UpdateExportRequest,
)
from dstack._internal.utils.logging import get_logger
from dstack.api.server._group import APIClientGroup

logger = get_logger(__name__)


class ExportsAPIClient(APIClientGroup):
    def list_exports(self, project_name: str) -> ListExportsResponse:
        resp = self._request(f"/api/project/{project_name}/exports/list")
        if isinstance(resp.json(), list):
            return ListExportsResponse(
                exports=validate_extra_ignore(list[Export], resp.json()),
            )
        return validate_extra_ignore(ListExportsResponse, resp.json())

    def list(self, project_name: str) -> List[Export]:
        logger.warning("The list() method is deprecated in favor of list_exports().")
        resp = self._request(f"/api/project/{project_name}/exports/list")
        if isinstance(resp.json(), list):
            return validate_extra_ignore(List[Export], resp.json())
        return validate_extra_ignore(ListExportsResponse, resp.json()).exports

    def create(
        self,
        project_name: str,
        name: str,
        *,
        is_global: bool = False,
        importer_projects: List[str] = [],
        exported_fleets: List[str] = [],
        exported_gateways: List[str] = [],
        exported_models: List[str] = [],
    ) -> Export:
        body = CreateExportRequest(
            name=name,
            is_global=is_global,
            importer_projects=importer_projects,
            exported_fleets=exported_fleets,
            exported_gateways=exported_gateways,
            exported_models=exported_models,
        )
        resp = self._request(
            f"/api/project/{project_name}/exports/create",
            body=body.model_dump_json(exclude=get_create_export_excludes(body)),
        )
        return validate_extra_ignore(Export, resp.json())

    def update(
        self,
        project_name: str,
        name: str,
        *,
        set_global: bool = False,
        unset_global: bool = False,
        add_importer_projects: List[str] = [],
        remove_importer_projects: List[str] = [],
        add_exported_fleets: List[str] = [],
        remove_exported_fleets: List[str] = [],
        add_exported_gateways: List[str] = [],
        remove_exported_gateways: List[str] = [],
        add_exported_models: List[str] = [],
        remove_exported_models: List[str] = [],
    ) -> Export:
        body = UpdateExportRequest(
            name=name,
            set_global=set_global,
            unset_global=unset_global,
            add_importer_projects=add_importer_projects,
            remove_importer_projects=remove_importer_projects,
            add_exported_fleets=add_exported_fleets,
            remove_exported_fleets=remove_exported_fleets,
            add_exported_gateways=add_exported_gateways,
            remove_exported_gateways=remove_exported_gateways,
            add_exported_models=add_exported_models,
            remove_exported_models=remove_exported_models,
        )
        resp = self._request(
            f"/api/project/{project_name}/exports/update",
            body=body.model_dump_json(exclude=get_update_export_excludes(body)),
        )
        return validate_extra_ignore(Export, resp.json())

    def delete(self, project_name: str, name: str) -> None:
        body = DeleteExportRequest(name=name)
        self._request(f"/api/project/{project_name}/exports/delete", body=body.model_dump_json())

    def list_policies(self, project_name: str) -> List[ExportedModelPolicyListItem]:
        """
        Returns the policies of the models in the project's exports.
        Only dstack Sky and dstack Factory serve export policies.
        """
        resp = self._request(f"/api/project/{project_name}/exports/policies/list")
        return validate_extra_ignore(ListExportedModelPoliciesResponse, resp.json()).policies

    def set_policy(
        self,
        project_name: str,
        export_name: str,
        model_name: str,
        policy: ExportedModelPolicy,
    ) -> ExportedModelPolicy:
        """
        Replaces the policy of the model in the export and returns the stored policy.
        Only dstack Sky and dstack Factory serve export policies.
        """
        body = SetExportedModelPolicyRequest(
            export_name=export_name, model_name=model_name, policy=policy
        )
        resp = self._request(
            f"/api/project/{project_name}/exports/policies/set", body=body.model_dump_json()
        )
        return validate_extra_ignore(ExportedModelPolicy, resp.json())

    def set_fleet_policy(
        self,
        project_name: str,
        export_name: str,
        fleet_name: str,
        policy: ExportedFleetPolicy,
    ) -> ExportedFleetPolicy:
        """
        Sets the policy of the fleet in the export and returns the stored policy.
        Only dstack Sky and dstack Factory serve export policies.
        """
        body = SetExportedFleetPolicyRequest(
            export_name=export_name, fleet_name=fleet_name, policy=policy
        )
        resp = self._request(
            f"/api/project/{project_name}/exports/fleet_policies/set", body=body.model_dump_json()
        )
        return validate_extra_ignore(ExportedFleetPolicy, resp.json())
