from typing import Optional

from dstack._internal.core.compatibility.common import (
    get_backend_options_excludes,
    get_profile_excludes,
)
from dstack._internal.core.models.common import IncludeExcludeStrDictType
from dstack._internal.core.models.fleets import ApplyFleetPlanInput, FleetSpec


def get_get_plan_excludes(fleet_spec: FleetSpec) -> IncludeExcludeStrDictType:
    get_plan_excludes: IncludeExcludeStrDictType = {}
    spec_excludes = get_fleet_spec_excludes(fleet_spec)
    if spec_excludes:
        get_plan_excludes["spec"] = spec_excludes
    return get_plan_excludes


def get_apply_plan_excludes(plan_input: ApplyFleetPlanInput) -> IncludeExcludeStrDictType:
    apply_plan_excludes: IncludeExcludeStrDictType = {}
    spec_excludes = get_fleet_spec_excludes(plan_input.spec)
    if spec_excludes:
        apply_plan_excludes["spec"] = spec_excludes
    current_resource = plan_input.current_resource
    if current_resource is not None:
        current_resource_excludes: IncludeExcludeStrDictType = {}
        current_resource_spec_excludes = get_fleet_spec_excludes(current_resource.spec)
        if current_resource_spec_excludes:
            current_resource_excludes["spec"] = current_resource_spec_excludes
        # `Resources.description` is deprecated and never set since 0.21. Not sending it lets 0.22
        # drop the field without breaking 0.21 clients.
        # The server does not use `drain` and `users` here, and older servers do not know them.
        current_resource_excludes["instances"] = {
            "__all__": {
                "instance_type": {"resources": {"description": True}},
                "drain": True,
                "users": True,
            }
        }
        apply_plan_excludes["current_resource"] = current_resource_excludes
    return {"plan": apply_plan_excludes}


def get_fleet_spec_excludes(fleet_spec: FleetSpec) -> Optional[IncludeExcludeStrDictType]:
    """
    Returns `fleet_spec` exclude mapping to exclude certain fields from the request.
    Use this method to exclude new fields when they are not set to keep
    clients backward-compatibility with older servers.
    """
    spec_excludes: IncludeExcludeStrDictType = {}
    profile_excludes = get_profile_excludes(fleet_spec.profile)
    configuration_excludes: IncludeExcludeStrDictType = {}
    backend_options_excludes = get_backend_options_excludes(
        fleet_spec.configuration.backend_options or []
    )
    if backend_options_excludes:
        configuration_excludes["backend_options"] = backend_options_excludes

    spec_excludes["autocreated"] = True
    if configuration_excludes:
        spec_excludes["configuration"] = configuration_excludes
    if profile_excludes:
        spec_excludes["profile"] = profile_excludes
    if spec_excludes:
        return spec_excludes
    return None
