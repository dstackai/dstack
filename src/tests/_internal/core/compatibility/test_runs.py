import uuid
from datetime import datetime, timezone
from typing import Optional, Union

import pytest

from dstack._internal.core.backends.vastai.profile_options import VastAIProfileOptions
from dstack._internal.core.compatibility.runs import (
    get_get_plan_excludes,
    get_job_spec_excludes,
    get_job_submission_excludes,
    get_run_spec_excludes,
)
from dstack._internal.core.models.configurations import (
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.profiles import Profile
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import JobSpec, JobStatus, JobSubmission, Requirements
from dstack._internal.server.schemas.runs import GetRunPlanRequest
from dstack._internal.server.testing.common import (
    get_instance_offer_with_availability,
    get_job_provisioning_data,
    get_job_runtime_data,
    get_run_spec,
)


class TestGetGetPlanExcludes:
    @pytest.mark.parametrize("reverse_offers", [None, False, True])
    def test_omits_disabled_reverse_offers(self, reverse_offers: Optional[bool]):
        kwargs = {} if reverse_offers is None else {"reverse_offers": reverse_offers}
        request = GetRunPlanRequest.model_validate(
            {"run_spec": get_run_spec(repo_id="test-repo"), **kwargs}
        )

        body = request.model_dump(exclude=get_get_plan_excludes(request))

        if reverse_offers:
            assert body["reverse_offers"] is True
        else:
            assert "reverse_offers" not in body


class TestGetRunSpecExcludes:
    @pytest.mark.parametrize("min_inet_down", [None, 8000])
    def test_omits_unset_vastai_min_inet_down(self, min_inet_down: Optional[int]):
        backend_options = [VastAIProfileOptions(min_score=100, min_inet_down=min_inet_down)]
        run_spec = get_run_spec(
            repo_id="test-repo",
            profile=Profile(name="default", backend_options=backend_options),
            configuration=TaskConfiguration(commands=["echo"], backend_options=backend_options),
        )

        body = run_spec.model_dump(exclude=get_run_spec_excludes(run_spec))

        for options in [
            body["profile"]["backend_options"][0],
            body["configuration"]["backend_options"][0],
        ]:
            assert options["min_score"] == 100
            if min_inet_down is None:
                assert "min_inet_down" not in options
            else:
                assert options["min_inet_down"] == min_inet_down

    @pytest.mark.parametrize("volume_detach_duration", [None, 600, "off"])
    def test_omits_unset_volume_detach_duration(
        self, volume_detach_duration: Optional[Union[int, str]]
    ):
        run_spec = get_run_spec(
            repo_id="test-repo",
            profile=Profile(name="default", volume_detach_duration=volume_detach_duration),
            configuration=TaskConfiguration(
                commands=["echo"], volume_detach_duration=volume_detach_duration
            ),
        )

        body = run_spec.model_dump(exclude=get_run_spec_excludes(run_spec))

        for params in [body["profile"], body["configuration"]]:
            if volume_detach_duration is None:
                assert "volume_detach_duration" not in params
            else:
                assert params["volume_detach_duration"] == volume_detach_duration

    @pytest.mark.parametrize("worker", [None, True])
    def test_omits_unset_replica_group_worker(self, worker: Optional[bool]):
        worker_fields = {} if worker is None else {"worker": worker}
        configuration = ServiceConfiguration.model_validate(
            {
                "port": 8000,
                "groups": [
                    {
                        "name": "router",
                        "replicas": 1,
                        "commands": ["smg"],
                        "router": {"type": "smg"},
                    },
                    {"name": "worker", "replicas": 1, "commands": ["worker"], **worker_fields},
                ],
            }
        )
        run_spec = get_run_spec(repo_id="test-repo", configuration=configuration)

        body = run_spec.model_dump(exclude=get_run_spec_excludes(run_spec))

        router_group, worker_group = body["configuration"]["groups"]
        if worker is None:
            assert "worker" not in router_group
            assert "worker" not in worker_group
        else:
            assert worker_group["worker"] is True
        # The rest of the groups is sent
        assert router_group["router"] is not None

    @pytest.mark.parametrize("stop_commands", [[], ["stop"]])
    def test_omits_unset_stop_commands(self, stop_commands: list[str]):
        configuration = TaskConfiguration(commands=["echo"], stop_commands=stop_commands)
        run_spec = get_run_spec(repo_id="test-repo", configuration=configuration)

        body = run_spec.model_dump(exclude=get_run_spec_excludes(run_spec))

        if stop_commands:
            assert body["configuration"]["stop_commands"] == stop_commands
        else:
            assert "stop_commands" not in body["configuration"]

    @pytest.mark.parametrize("stop_commands", [[], ["stop"]])
    @pytest.mark.parametrize("worker", [None, True])
    def test_omits_unset_replica_group_stop_commands(
        self, stop_commands: list[str], worker: Optional[bool]
    ):
        worker_fields = {} if worker is None else {"worker": worker}
        configuration = ServiceConfiguration.model_validate(
            {
                "port": 8000,
                "groups": [
                    {
                        "name": "router",
                        "replicas": 1,
                        "commands": ["smg"],
                        "router": {"type": "smg"},
                    },
                    {
                        "name": "worker",
                        "replicas": 1,
                        "commands": ["worker"],
                        "stop_commands": stop_commands,
                        **worker_fields,
                    },
                ],
            }
        )
        run_spec = get_run_spec(repo_id="test-repo", configuration=configuration)

        body = run_spec.model_dump(exclude=get_run_spec_excludes(run_spec))

        router_group, worker_group = body["configuration"]["groups"]
        if stop_commands:
            assert router_group["stop_commands"] == []
            assert worker_group["stop_commands"] == stop_commands
        else:
            assert "stop_commands" not in router_group
            assert "stop_commands" not in worker_group
        # Excluding one new field leaves the other alone
        assert ("worker" in worker_group) == (worker is not None)

    @pytest.mark.parametrize("stop_commands", [[], ["stop"]])
    def test_omits_unset_node_group_stop_commands(self, stop_commands: list[str]):
        configuration = TaskConfiguration.model_validate(
            {
                "image": "debian",
                "groups": [{"name": "head", "commands": ["x"], "stop_commands": stop_commands}],
            }
        )
        run_spec = get_run_spec(repo_id="test-repo", configuration=configuration)

        body = run_spec.model_dump(exclude=get_run_spec_excludes(run_spec))

        (group,) = body["configuration"]["groups"]
        if stop_commands:
            assert group["stop_commands"] == stop_commands
        else:
            assert "stop_commands" not in group

    @pytest.mark.parametrize("stop_duration", [None, "off"])
    def test_omits_unset_replica_group_stop_duration(self, stop_duration: Optional[str]):
        configuration = ServiceConfiguration.model_validate(
            {
                "port": 8000,
                "groups": [
                    {"name": "a", "replicas": 1, "commands": ["x"], "stop_commands": ["stop"]},
                    {
                        "name": "b",
                        "replicas": 1,
                        "commands": ["x"],
                        "stop_duration": stop_duration,
                    },
                ],
            }
        )
        run_spec = get_run_spec(repo_id="test-repo", configuration=configuration)

        body = run_spec.model_dump(exclude=get_run_spec_excludes(run_spec))

        group_a, group_b = body["configuration"]["groups"]
        if stop_duration is None:
            assert "stop_duration" not in group_a
            assert "stop_duration" not in group_b
        else:
            assert group_a["stop_duration"] is None
            assert group_b["stop_duration"] == stop_duration
        # Excluding one new field leaves the other alone
        assert group_a["stop_commands"] == ["stop"]

    @pytest.mark.parametrize("stop_duration", [None, "off"])
    def test_omits_unset_node_group_stop_duration(self, stop_duration: Optional[str]):
        configuration = TaskConfiguration.model_validate(
            {
                "image": "debian",
                "groups": [
                    {
                        "name": "head",
                        "commands": ["x"],
                        "stop_commands": ["stop"],
                        "stop_duration": stop_duration,
                    }
                ],
            }
        )
        run_spec = get_run_spec(repo_id="test-repo", configuration=configuration)

        body = run_spec.model_dump(exclude=get_run_spec_excludes(run_spec))

        (group,) = body["configuration"]["groups"]
        if stop_duration is None:
            assert "stop_duration" not in group
        else:
            assert group["stop_duration"] == stop_duration
        assert group["stop_commands"] == ["stop"]


class TestGetJobSpecExcludes:
    @pytest.mark.parametrize("min_inet_down", [None, 8000])
    def test_omits_unset_vastai_min_inet_down(self, min_inet_down: Optional[int]):
        job_spec = JobSpec(
            job_num=0,
            job_name="test-run-0-0",
            commands=["echo"],
            env={},
            image_name="dstackai/base",
            requirements=Requirements(
                resources=ResourcesSpec(),
                backend_options=[VastAIProfileOptions(min_inet_down=min_inet_down)],
            ),
        )

        body = job_spec.model_dump(exclude=get_job_spec_excludes([job_spec]))

        options = body["requirements"]["backend_options"][0]
        if min_inet_down is None:
            assert "min_inet_down" not in options
        else:
            assert options["min_inet_down"] == min_inet_down

    @pytest.mark.parametrize("stop_commands", [None, ["/bin/sh", "-i", "-c", "stop"]])
    def test_omits_unset_stop_commands(self, stop_commands: Optional[list[str]]):
        job_spec = JobSpec(
            job_num=0,
            job_name="test-run-0-0",
            commands=["echo"],
            stop_commands=stop_commands,
            env={},
            image_name="dstackai/base",
            requirements=Requirements(resources=ResourcesSpec()),
        )

        body = job_spec.model_dump(exclude=get_job_spec_excludes([job_spec]))

        if stop_commands is None:
            assert "stop_commands" not in body
        else:
            assert body["stop_commands"] == stop_commands


class TestGetJobSubmissionExcludes:
    @pytest.mark.parametrize("blocks", [None, 2])
    def test_omits_unset_job_blocks(self, blocks: Optional[int]):
        total_blocks = None if blocks is None else 4
        submission = JobSubmission(
            id=uuid.uuid4(),
            submission_num=0,
            submitted_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            last_processed_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            status=JobStatus.RUNNING,
            job_runtime_data=get_job_runtime_data(blocks=blocks, total_blocks=total_blocks),
        )

        body = submission.model_dump(exclude=get_job_submission_excludes([submission]))

        runtime_data = body["job_runtime_data"]
        if blocks is None:
            assert "blocks" not in runtime_data
            assert "total_blocks" not in runtime_data
        else:
            assert runtime_data["blocks"] == 2
            assert runtime_data["total_blocks"] == 4

    def test_omits_unset_offer_zone_prices(self):
        offer = get_instance_offer_with_availability()
        submission = JobSubmission(
            id=uuid.uuid4(),
            submission_num=0,
            submitted_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            last_processed_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            status=JobStatus.RUNNING,
            job_runtime_data=get_job_runtime_data(offer=offer),
        )

        body = submission.model_dump(exclude=get_job_submission_excludes([submission]))

        assert "availability_zone_prices" not in body["job_runtime_data"]["offer"]
        assert body["job_runtime_data"]["offer"]["price"] == offer.price

    @pytest.mark.parametrize("max_price", [None, 0.5])
    def test_omits_unset_max_price(self, max_price: Optional[float]):
        job_provisioning_data = get_job_provisioning_data()
        job_provisioning_data.max_price = max_price
        submission = JobSubmission(
            id=uuid.uuid4(),
            submission_num=0,
            submitted_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            last_processed_at=datetime(2023, 1, 2, 3, 4, tzinfo=timezone.utc),
            status=JobStatus.RUNNING,
            job_provisioning_data=job_provisioning_data,
        )

        body = submission.model_dump(exclude=get_job_submission_excludes([submission]))

        if max_price is None:
            assert "max_price" not in body["job_provisioning_data"]
        else:
            assert body["job_provisioning_data"]["max_price"] == 0.5
