import json
from typing import cast

import pytest
from pydantic import ValidationError

from dstack._internal.core.compatibility.runs import get_run_spec_excludes
from dstack._internal.core.models.common import IncludeExcludeStrDictType, validate_extra_ignore
from dstack._internal.core.models.configurations import (
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.profiles import (
    CreationPolicy,
    Profile,
    SpotPolicy,
)
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import (
    JobSpec,
    JobStatus,
    JobTerminationReason,
    Requirements,
    RunSpec,
    RunStatus,
    RunTerminationReason,
    get_job_blocks,
    get_job_instance_type,
)
from dstack._internal.server.testing.common import (
    get_instance_offer_with_availability,
    get_job_provisioning_data,
    get_job_runtime_data,
)


def test_run_to_job_termination_reason_works_with_all_enum_variants():
    for run_termination_reason in RunTerminationReason:
        job_termination_reason = run_termination_reason.to_job_termination_reason()
        assert isinstance(job_termination_reason, JobTerminationReason)


def test_run_termination_reason_to_status_works_with_all_enum_variants():
    for run_termination_reason in RunTerminationReason:
        run_status = run_termination_reason.to_status()
        assert isinstance(run_status, RunStatus)


def test_unset_task_nodes_are_excluded_for_compatibility():
    configuration = TaskConfiguration(commands=["true"])

    configuration_excludes = get_run_spec_excludes(RunSpec(configuration=configuration)).get(
        "configuration"
    )

    assert isinstance(configuration_excludes, dict)
    assert cast(IncludeExcludeStrDictType, configuration_excludes)["nodes"] is True


def test_unset_service_groups_are_excluded_for_compatibility():
    configuration = ServiceConfiguration(commands=["true"], port=8000)

    configuration_excludes = get_run_spec_excludes(RunSpec(configuration=configuration)).get(
        "configuration"
    )

    assert isinstance(configuration_excludes, dict)
    assert cast(IncludeExcludeStrDictType, configuration_excludes)["groups"] is True


def test_set_service_groups_are_not_excluded():
    configuration = ServiceConfiguration.model_validate(
        {"port": 8000, "groups": [{"replicas": 1, "commands": ["true"]}]}
    )
    run_spec = RunSpec(configuration=configuration)

    body = run_spec.model_dump(exclude=get_run_spec_excludes(run_spec))

    assert body["configuration"]["groups"][0]["commands"] == ["true"]


def test_job_termination_reason_to_status_works_with_all_enum_variants():
    for job_termination_reason in JobTerminationReason:
        job_status = job_termination_reason.to_status()
        assert isinstance(job_status, JobStatus)


def test_get_error_returns_expected_messages():
    # already handled and shown in status_message
    no_error_reasons = [
        JobTerminationReason.FAILED_TO_START_DUE_TO_NO_CAPACITY,
        JobTerminationReason.INTERRUPTED_BY_NO_CAPACITY,
        JobTerminationReason.WAITING_RUNNER_LIMIT_EXCEEDED,
        JobTerminationReason.TERMINATED_BY_USER,
        JobTerminationReason.DONE_BY_RUNNER,
        JobTerminationReason.ABORTED_BY_USER,
        JobTerminationReason.TERMINATED_BY_SERVER,
        JobTerminationReason.CONTAINER_EXITED_WITH_ERROR,
    ]

    for reason in JobTerminationReason:
        if reason.to_error() is None:
            # Fail no-error reason is not in the list
            assert reason in no_error_reasons


def test_run_get_error_returns_none_for_specific_reasons():
    no_error_reasons = [
        RunTerminationReason.ALL_JOBS_DONE,
        RunTerminationReason.JOB_FAILED,
        RunTerminationReason.STOPPED_BY_USER,
        RunTerminationReason.ABORTED_BY_USER,
    ]

    for reason in RunTerminationReason:
        if reason.to_error() is None:
            # Fail no-error reason is not in the list
            assert reason in no_error_reasons


class TestRunSpec:
    @pytest.mark.parametrize(
        "spec",
        [
            pytest.param(
                {"configuration": {"type": "dev-environment", "new_prop": 1}}, id="configuration"
            ),
            pytest.param(
                {
                    "configuration": {"type": "dev-environment"},
                    "profile": {"name": "default", "new_prop": 1},
                },
                id="profile",
            ),
            pytest.param(
                {
                    "configuration": {
                        "type": "dev-environment",
                        "resources": {"gpu": {"name": ["A100"], "new_prop": 1}},
                    }
                },
                id="nested-in-configuration",
            ),
            pytest.param(
                {"configuration": {"type": "dev-environment"}, "new_prop": 1}, id="top-level"
            ),
        ],
    )
    def test_extra_ignored_on_read_path(self, spec: dict):
        validate_extra_ignore(RunSpec, spec)
        with pytest.raises(ValidationError, match="new_prop"):
            RunSpec.model_validate(spec)

    def test_configuration_profile_params_override_profile(self):
        spec = RunSpec.model_validate(
            {
                "configuration": {"type": "dev-environment", "spot_policy": "spot"},
                "profile": {"name": "default", "spot_policy": "on-demand", "max_price": 1.5},
            }
        )
        assert spec.merged_profile.spot_policy == SpotPolicy.SPOT
        assert spec.merged_profile.max_price == 1.5
        assert spec.merged_profile.creation_policy == CreationPolicy.REUSE_OR_CREATE

    def test_merging_does_not_mutate_the_passed_profile(self):
        profile = Profile(name="default", spot_policy=SpotPolicy.ONDEMAND)
        spec = RunSpec.model_validate(
            {
                "configuration": {"type": "dev-environment", "spot_policy": "spot"},
                "profile": profile,
            }
        )
        assert spec.merged_profile.spot_policy == SpotPolicy.SPOT
        assert profile.spot_policy == SpotPolicy.ONDEMAND


class TestJobSpec:
    def test_volume_detach_duration_keeps_stop_duration_json_name(self):
        """
        The DB, the runner, the API and the clients that send job specs back only know the field
        as `stop_duration`.
        """
        job_spec = JobSpec(
            job_num=0,
            job_name="test-run-0-0",
            commands=["sleep infinity"],
            env={},
            image_name="ubuntu",
            requirements=Requirements(resources=ResourcesSpec()),
            volume_detach_duration=120,
        )

        data = json.loads(job_spec.model_dump_json())

        assert data["stop_duration"] == 120
        assert "volume_detach_duration" not in data
        assert JobSpec.model_validate(data).volume_detach_duration == 120
        assert validate_extra_ignore(JobSpec, data).volume_detach_duration == 120


class TestGetJobBlocks:
    def test_returns_one_block_without_runtime_data(self):
        assert get_job_blocks(None) == (1, 1)

    def test_returns_runtime_data_blocks(self):
        offer = get_instance_offer_with_availability(blocks=1, total_blocks=1)
        jrd = get_job_runtime_data(offer=offer, blocks=2, total_blocks=4)
        assert get_job_blocks(jrd) == (2, 4)

    def test_returns_offer_blocks_if_assigned_by_older_server(self):
        offer = get_instance_offer_with_availability(blocks=2, total_blocks=4)
        jrd = get_job_runtime_data(offer=offer)
        assert get_job_blocks(jrd) == (2, 4)

    def test_returns_one_block_without_blocks_and_offer(self):
        assert get_job_blocks(get_job_runtime_data()) == (1, 1)


class TestGetJobInstanceType:
    def test_returns_provisioning_data_instance_type_if_offer_differs(self):
        # E.g., a Kubernetes pod scheduled on another node than the offer's
        jpd = get_job_provisioning_data(gpu_count=1, gpu_name="H100")
        offer = get_instance_offer_with_availability(gpu_count=1, gpu_name="A100")
        jrd = get_job_runtime_data(offer=offer, blocks=1, total_blocks=1)
        assert get_job_instance_type(jpd, jrd) == jpd.instance_type

    def test_returns_provisioning_data_instance_type_on_shared_instance(self):
        jpd = get_job_provisioning_data(cpu_count=4, gpu_count=2, gpu_name="H100")
        offer = get_instance_offer_with_availability(
            cpu_count=4, gpu_count=2, gpu_name="A100", blocks=1, total_blocks=4
        )
        jrd = get_job_runtime_data(offer=offer, blocks=1, total_blocks=4)
        assert get_job_instance_type(jpd, jrd) == jpd.instance_type

    def test_returns_offer_instance_type_on_shared_instance_if_assigned_by_older_server(self):
        # Older servers copied the whole instance type to the job's provisioning data
        jpd = get_job_provisioning_data(cpu_count=8, gpu_count=4)
        offer = get_instance_offer_with_availability(
            cpu_count=4, gpu_count=2, blocks=2, total_blocks=4
        )
        jrd = get_job_runtime_data(offer=offer)
        assert get_job_instance_type(jpd, jrd) == offer.instance

    def test_returns_provisioning_data_instance_type_without_runtime_data(self):
        jpd = get_job_provisioning_data()
        assert get_job_instance_type(jpd, None) == jpd.instance_type
