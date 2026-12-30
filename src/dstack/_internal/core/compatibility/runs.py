from typing import Optional

from dstack._internal.core.compatibility.common import (
    get_backend_options_excludes,
    get_profile_excludes,
)
from dstack._internal.core.models.common import (
    IncludeExcludeSetType,
    IncludeExcludeStrDictType,
)
from dstack._internal.core.models.configurations import (
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.runs import (
    DEFAULT_REPLICA_GROUP_NAME,
    ApplyRunPlanInput,
    JobSpec,
    JobSubmission,
    RunSpec,
)
from dstack._internal.server.schemas.runs import GetRunPlanRequest, ListRunsRequest


def get_list_runs_excludes(list_runs_request: ListRunsRequest) -> IncludeExcludeSetType:
    excludes: IncludeExcludeSetType = set()
    return excludes


def get_apply_plan_excludes(plan: ApplyRunPlanInput) -> Optional[IncludeExcludeStrDictType]:
    """
    Returns `plan` exclude mapping to exclude certain fields from the request.
    Use this method to exclude new fields when they are not set to keep
    clients backward-compatibility with older servers.
    """
    apply_plan_excludes: IncludeExcludeStrDictType = {}
    run_spec_excludes = get_run_spec_excludes(plan.run_spec)
    if run_spec_excludes is not None:
        apply_plan_excludes["run_spec"] = run_spec_excludes
    current_resource = plan.current_resource
    if current_resource is not None:
        current_resource_excludes: IncludeExcludeStrDictType = {}
        apply_plan_excludes["current_resource"] = current_resource_excludes
        if current_resource.termination_reason_message is None:
            current_resource_excludes["termination_reason_message"] = True
        current_resource_excludes["run_spec"] = get_run_spec_excludes(current_resource.run_spec)
        current_resource_excludes["jobs"] = {
            "__all__": {
                "job_spec": get_job_spec_excludes([job.job_spec for job in current_resource.jobs]),
                "job_submissions": {
                    "__all__": get_job_submission_excludes(
                        [
                            submission
                            for job in current_resource.jobs
                            for submission in job.job_submissions
                        ]
                    ),
                },
                # Contains only informational computed fields, safe to exclude unconditionally
                "job_connection_info": True,
            }
        }
        if current_resource.latest_job_submission is not None:
            current_resource_excludes["latest_job_submission"] = get_job_submission_excludes(
                [current_resource.latest_job_submission]
            )
    return {"plan": apply_plan_excludes}


def get_get_plan_excludes(request: GetRunPlanRequest) -> Optional[IncludeExcludeStrDictType]:
    """
    Excludes new fields when they are not set to keep
    clients backward-compatibility with older servers.
    """
    get_plan_excludes: IncludeExcludeStrDictType = (
        {} if request.reverse_offers else {"reverse_offers": True}
    )
    run_spec_excludes = get_run_spec_excludes(request.run_spec)
    if run_spec_excludes is not None:
        get_plan_excludes["run_spec"] = run_spec_excludes
    return get_plan_excludes


def get_run_spec_excludes(run_spec: RunSpec) -> IncludeExcludeStrDictType:
    """
    Returns `run_spec` exclude mapping to exclude certain fields from the request.
    Use this method to exclude new fields when they are not set to keep
    clients backward-compatibility with older servers.
    """
    spec_excludes: IncludeExcludeStrDictType = {}
    configuration_excludes: IncludeExcludeStrDictType = {}
    profile_excludes = get_profile_excludes(run_spec.profile)
    configuration_excludes.update(get_profile_excludes(run_spec.configuration))
    if (
        isinstance(run_spec.configuration, (TaskConfiguration, ServiceConfiguration))
        and not run_spec.configuration.stop_commands
    ):
        # Servers before 0.22.15 reject `stop_commands` as an extra field.
        configuration_excludes["stop_commands"] = True

    if isinstance(run_spec.configuration, TaskConfiguration):
        if run_spec.configuration.groups is None:
            configuration_excludes["groups"] = True
        else:
            node_group_excludes: IncludeExcludeStrDictType = {}
            if all(not g.stop_commands for g in run_spec.configuration.groups):
                node_group_excludes["stop_commands"] = True
            if all(g.stop_duration is None for g in run_spec.configuration.groups):
                # Servers before 0.22.15 reject group `stop_duration` as an extra field.
                node_group_excludes["stop_duration"] = True
            if node_group_excludes:
                configuration_excludes["groups"] = {"__all__": node_group_excludes}
        if run_spec.configuration.nodes is None:
            # Omit nodes when unset so old servers never see null (pre-hetero nodes was int=1).
            configuration_excludes["nodes"] = True
    elif isinstance(run_spec.configuration, ServiceConfiguration):
        if run_spec.configuration.groups is None:
            # Servers before 0.21.3 have no service `groups` and reject it as an extra field.
            configuration_excludes["groups"] = True
        else:
            group_excludes: IncludeExcludeStrDictType = {}
            if all(g.worker is None for g in run_spec.configuration.groups):
                # Servers before 0.22.13 reject `worker` as an extra field.
                group_excludes["worker"] = True
            if all(not g.stop_commands for g in run_spec.configuration.groups):
                group_excludes["stop_commands"] = True
            if all(g.stop_duration is None for g in run_spec.configuration.groups):
                group_excludes["stop_duration"] = True
            if group_excludes:
                configuration_excludes["groups"] = {"__all__": group_excludes}

    if configuration_excludes:
        spec_excludes["configuration"] = configuration_excludes
    if profile_excludes:
        spec_excludes["profile"] = profile_excludes
    return spec_excludes


def get_job_spec_excludes(job_specs: list[JobSpec]) -> IncludeExcludeStrDictType:
    """
    Returns `job_spec` exclude mapping to exclude certain fields from the request.
    Use this method to exclude new fields when they are not set to keep
    clients backward-compatibility with older servers.
    """
    spec_excludes: IncludeExcludeStrDictType = {}
    if all(s.node_group_index == 0 for s in job_specs):
        spec_excludes["node_group_index"] = True
    if all(s.node_group_name == DEFAULT_REPLICA_GROUP_NAME for s in job_specs):
        spec_excludes["node_group_name"] = True
    if all(s.node_group_job_index == 0 for s in job_specs):
        spec_excludes["node_group_job_index"] = True
    if all(s.stop_commands is None for s in job_specs):
        spec_excludes["stop_commands"] = True
    backend_options_excludes = get_backend_options_excludes(
        [opt for s in job_specs for opt in s.requirements.backend_options or []]
    )
    if backend_options_excludes:
        spec_excludes["requirements"] = {"backend_options": backend_options_excludes}
    return spec_excludes


def get_job_submission_excludes(job_submissions: list[JobSubmission]) -> IncludeExcludeStrDictType:
    submission_excludes: IncludeExcludeStrDictType = {}
    # `Resources.description` is deprecated and never set since 0.21. Not sending it lets 0.22
    # drop the field without breaking 0.21 clients.
    job_provisioning_data_excludes: IncludeExcludeStrDictType = {
        "instance_type": {"resources": {"description": True}}
    }
    if all(
        s.job_provisioning_data is None or s.job_provisioning_data.max_price is None
        for s in job_submissions
    ):
        job_provisioning_data_excludes["max_price"] = True
    submission_excludes["job_provisioning_data"] = job_provisioning_data_excludes
    submission_excludes["provider_ref"] = True
    job_runtime_data_excludes: IncludeExcludeStrDictType = {}
    if all(
        s.job_runtime_data is None
        or (s.job_runtime_data.blocks is None and s.job_runtime_data.total_blocks is None)
        for s in job_submissions
    ):
        job_runtime_data_excludes["blocks"] = True
        job_runtime_data_excludes["total_blocks"] = True
    if all(
        s.job_runtime_data is None
        or s.job_runtime_data.offer is None
        or s.job_runtime_data.offer.availability_zone_prices is None
        for s in job_submissions
    ):
        job_runtime_data_excludes["offer"] = {"availability_zone_prices": True}
    if job_runtime_data_excludes:
        submission_excludes["job_runtime_data"] = job_runtime_data_excludes
    return submission_excludes
