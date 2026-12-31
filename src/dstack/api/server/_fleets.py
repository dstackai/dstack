import copy
from typing import List, Optional, Union
from uuid import UUID

from dstack._internal.core.compatibility.fleets import (
    get_apply_plan_excludes,
    get_get_plan_excludes,
)
from dstack._internal.core.models.common import validate_extra_ignore
from dstack._internal.core.models.fleets import ApplyFleetPlanInput, Fleet, FleetPlan, FleetSpec
from dstack._internal.server.schemas.fleets import (
    ApplyFleetPlanRequest,
    DeleteFleetInstancesRequest,
    DeleteFleetsRequest,
    DrainFleetInstancesRequest,
    GetFleetPlanRequest,
    GetFleetRequest,
    ListProjectFleetsRequest,
    ResumeFleetInstancesRequest,
)
from dstack.api.server._group import APIClientGroup


class FleetsAPIClient(APIClientGroup):
    def list(self, project_name: str, *, include_imported: bool = False) -> List[Fleet]:
        body = ListProjectFleetsRequest(include_imported=include_imported)
        resp = self._request(
            f"/api/project/{project_name}/fleets/list", body=body.model_dump_json()
        )
        return validate_extra_ignore(List[Fleet], resp.json())

    def get(
        self, project_name: str, name: Optional[str] = None, fleet_id: Optional[UUID] = None
    ) -> Fleet:
        if name is None and fleet_id is None:
            raise ValueError("Either name or fleet_id must be provided")
        if name is not None and fleet_id is not None:
            raise ValueError("Cannot specify both name and fleet_id")
        body = GetFleetRequest(name=name, id=fleet_id)
        resp = self._request(
            f"/api/project/{project_name}/fleets/get",
            body=body.model_dump_json(),
        )
        return validate_extra_ignore(Fleet, resp.json())

    def get_plan(
        self,
        project_name: str,
        spec: FleetSpec,
    ) -> FleetPlan:
        body = GetFleetPlanRequest(spec=spec)
        body = copy.deepcopy(body)
        body_json = body.model_dump_json(exclude=get_get_plan_excludes(spec))
        resp = self._request(f"/api/project/{project_name}/fleets/get_plan", body=body_json)
        return validate_extra_ignore(FleetPlan, resp.json())

    def apply_plan(
        self,
        project_name: str,
        plan: Union[FleetPlan, ApplyFleetPlanInput],
        force: bool = False,
    ) -> Fleet:
        plan_input = validate_extra_ignore(ApplyFleetPlanInput, plan)
        body = ApplyFleetPlanRequest(plan=plan_input, force=force)
        body = copy.deepcopy(body)
        body_json = body.model_dump_json(exclude=get_apply_plan_excludes(plan_input))
        resp = self._request(f"/api/project/{project_name}/fleets/apply", body=body_json)
        return validate_extra_ignore(Fleet, resp.json())

    def delete(self, project_name: str, names: List[str]) -> None:
        body = DeleteFleetsRequest(names=names)
        self._request(f"/api/project/{project_name}/fleets/delete", body=body.model_dump_json())

    def delete_instances(self, project_name: str, name: str, instance_nums: List[int]) -> None:
        body = DeleteFleetInstancesRequest(name=name, instance_nums=instance_nums)
        self._request(
            f"/api/project/{project_name}/fleets/delete_instances", body=body.model_dump_json()
        )

    def drain_instances(self, project_name: str, name: str, instance_nums: List[int]) -> None:
        body = DrainFleetInstancesRequest(name=name, instance_nums=instance_nums)
        self._request(
            f"/api/project/{project_name}/fleets/drain_instances", body=body.model_dump_json()
        )

    def resume_instances(self, project_name: str, name: str, instance_nums: List[int]) -> None:
        body = ResumeFleetInstancesRequest(name=name, instance_nums=instance_nums)
        self._request(
            f"/api/project/{project_name}/fleets/resume_instances", body=body.model_dump_json()
        )
