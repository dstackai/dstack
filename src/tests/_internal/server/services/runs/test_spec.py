import re
from types import SimpleNamespace
from typing import Any, Optional, Union, cast

import gpuhunt
import pytest

from dstack._internal.core.errors import ServerClientError
from dstack._internal.core.models.configurations import (
    NodeGroup,
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.envs import Env
from dstack._internal.core.models.profiles import Profile, ProfileRetry
from dstack._internal.core.models.resources import ResourcesSpec
from dstack._internal.core.models.runs import RunSpec
from dstack._internal.server.models import UserModel
from dstack._internal.server.services.runs.spec import (
    _check_can_update_configuration,
    check_can_update_run_spec,
    run_spec_has_replica_ip_refs,
    set_run_spec_resources_defaults,
    validate_run_spec_and_set_defaults,
)
from dstack._internal.server.testing.common import get_run_spec


def _service_configuration(
    *,
    router_type=None,
    image=None,
    env=None,
    router_commands="echo router",
    worker=None,
):
    # Build a ServiceConfiguration instance for the in-place update tests.
    replicas: list[dict[str, Any]] = [{"name": "worker", "commands": ["echo worker"], "count": 1}]
    if worker is not None:
        replicas[0]["worker"] = worker
    if router_type is not None:
        replicas.append(
            {
                "name": "router",
                "router": {"type": router_type},
                "commands": [router_commands],
                "count": 1,
            }
        )
    data = {
        "type": "service",
        "port": 8000,
        "replicas": replicas,
    }
    if image is not None:
        data["image"] = image
    if env is not None:
        data["env"] = env
    return ServiceConfiguration.model_validate(data)


def _service_with_groups(groups: list[dict]) -> ServiceConfiguration:
    return ServiceConfiguration.model_validate(
        {
            "type": "service",
            "port": 8000,
            "image": "debian",
            "groups": groups,
        }
    )


def _run_spec(configuration: ServiceConfiguration, **kwargs):
    return get_run_spec(
        repo_id="test-repo", run_name="test-run", configuration=configuration, **kwargs
    )


def _task_run_spec(
    *,
    resources: Optional[dict] = None,
    image: Optional[str] = None,
    docker: Optional[bool] = None,
    groups: Optional[list[dict]] = None,
) -> RunSpec:
    conf: dict[str, Any] = {"type": "task", "commands": ["echo hello"]}
    if groups is not None:
        conf.pop("commands", None)
        conf["groups"] = groups
    if resources is not None:
        conf["resources"] = resources
    if image is not None:
        conf["image"] = image
    if docker is not None:
        conf["docker"] = docker
    return get_run_spec(
        repo_id="test-repo",
        run_name="test-run",
        configuration=TaskConfiguration.model_validate(conf),
    )


def _service_run_spec(
    *,
    replicas: list[dict],
    resources: Optional[dict] = None,
    image: Optional[str] = None,
    docker: Optional[bool] = None,
) -> RunSpec:
    conf: dict[str, Any] = {"type": "service", "port": 8000, "replicas": replicas}
    if resources is not None:
        conf["resources"] = resources
    if image is not None:
        conf["image"] = image
    if docker is not None:
        conf["docker"] = docker
    return get_run_spec(
        repo_id="test-repo",
        run_name="test-run",
        configuration=ServiceConfiguration.model_validate(conf),
    )


def _validate(run_spec: RunSpec) -> None:
    validate_run_spec_and_set_defaults(_user(), run_spec)


class TestValidateRunSpecRetryDuration:
    def test_model_accepts_negative_retry_duration_for_backward_compatibility(self):
        retry = ProfileRetry.model_validate({"duration": -1})

        assert retry.duration == -1

    def test_rejects_negative_retry_duration_for_new_run_specs(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            profile=Profile(name="default", retry=ProfileRetry.model_validate({"duration": -1})),
        )

        with pytest.raises(ServerClientError, match="retry.duration cannot be negative"):
            validate_run_spec_and_set_defaults(_user(), run_spec)


class TestValidateRunSpecGroupsIpRefs:
    def test_rejects_typo_groups_ref_in_node_group_commands(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=TaskConfiguration(
                image="debian",
                groups=[
                    NodeGroup(
                        name="head",
                        nodes=1,
                        commands=["echo ${{ groups[0].nodes[0].IP }}"],
                    ),
                ],
            ),
        )

        with pytest.raises(ServerClientError, match="Illegal reference name"):
            validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_accepts_valid_groups_ref(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=TaskConfiguration(
                image="debian",
                groups=[
                    NodeGroup(
                        name="head",
                        nodes=1,
                        commands=["echo ${{ groups[0].nodes[0].IP_ADDRESS }}"],
                    ),
                ],
            ),
        )

        validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_rejects_groups_ref_in_env(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=TaskConfiguration(
                image="debian",
                commands=["echo ok"],
                env=Env.model_validate(
                    {"PREFILL_URL": "http://${{ groups[1].nodes[0].IP_ADDRESS }}"}
                ),
            ),
        )

        with pytest.raises(ServerClientError, match="only supported in commands, not in `env`"):
            validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_rejects_out_of_range_group_index(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=TaskConfiguration(
                image="debian",
                groups=[
                    NodeGroup(
                        name="head",
                        nodes=1,
                        commands=["echo ${{ groups[1].nodes[0].IP_ADDRESS }}"],
                    ),
                ],
            ),
        )

        with pytest.raises(ServerClientError, match="out of range"):
            validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_rejects_out_of_range_node_index(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=TaskConfiguration(
                image="debian",
                groups=[
                    NodeGroup(
                        name="head",
                        nodes=1,
                        commands=["echo ${{ groups[0].nodes[1].IP_ADDRESS }}"],
                    ),
                ],
            ),
        )

        with pytest.raises(ServerClientError, match="out of range"):
            validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_rejects_replicas_member_in_task_commands(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=TaskConfiguration(
                image="debian",
                groups=[
                    NodeGroup(
                        name="head",
                        nodes=1,
                        commands=["echo ${{ groups[0].replicas[0].IP_ADDRESS }}"],
                    ),
                ],
            ),
        )

        with pytest.raises(ServerClientError, match="Illegal reference name"):
            validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_rejects_nodes_member_in_service_commands(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=ServiceConfiguration.model_validate(
                {
                    "type": "service",
                    "port": 8000,
                    "image": "debian",
                    "groups": [
                        {
                            "replicas": 1,
                            "commands": ["echo ${{ groups[0].nodes[0].IP_ADDRESS }}"],
                        }
                    ],
                }
            ),
        )

        with pytest.raises(ServerClientError, match="Illegal reference name"):
            validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_accepts_service_replicas_ref_on_fixed_and_min_slot(self):
        for replicas in (1, "1..4"):
            group = {
                "replicas": replicas,
                "commands": ["echo ${{ groups[0].replicas[0].IP_ADDRESS }}"],
            }
            if replicas == "1..4":
                group["scaling"] = {"metric": "rps", "target": 10}
            run_spec = get_run_spec(
                repo_id="test-repo",
                configuration=_service_with_groups([group]),
            )
            validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_accepts_service_replicas_indexes_for_fixed_count(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=_service_with_groups(
                [
                    {
                        "replicas": 2,
                        "commands": [
                            "echo ${{ groups[0].replicas[0].IP_ADDRESS }} "
                            "${{ groups[0].replicas[1].IP_ADDRESS }}"
                        ],
                    }
                ]
            ),
        )
        validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_rejects_service_replicas_index_above_min(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=_service_with_groups(
                [
                    {
                        "replicas": "1..4",
                        "scaling": {"metric": "rps", "target": 10},
                        "commands": ["echo ${{ groups[0].replicas[1].IP_ADDRESS }}"],
                    }
                ]
            ),
        )

        with pytest.raises(ServerClientError, match="out of range"):
            validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_rejects_service_replicas_ref_into_scale_to_zero_group(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=_service_with_groups(
                [
                    {
                        "replicas": "0..4",
                        "scaling": {"metric": "rps", "target": 10},
                        "commands": ["echo ${{ groups[0].replicas[0].IP_ADDRESS }}"],
                    }
                ]
            ),
        )

        with pytest.raises(ServerClientError, match="scales to zero"):
            validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_rejects_service_replicas_group_out_of_range(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=_service_with_groups(
                [
                    {
                        "replicas": 1,
                        "commands": ["echo ${{ groups[7].replicas[9].IP_ADDRESS }}"],
                    }
                ]
            ),
        )

        with pytest.raises(ServerClientError, match="out of range"):
            validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_accepts_service_ref_to_another_group_min_slot(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=_service_with_groups(
                [
                    {
                        "replicas": 1,
                        "commands": [
                            "smg --prefill http://${{ groups[1].replicas[0].IP_ADDRESS }}:8000"
                        ],
                    },
                    {
                        "replicas": 1,
                        "commands": ["echo prefill"],
                    },
                ]
            ),
        )
        validate_run_spec_and_set_defaults(_user(), run_spec)

    def test_rejects_service_groups_ref_in_env(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=ServiceConfiguration.model_validate(
                {
                    "type": "service",
                    "port": 8000,
                    "image": "debian",
                    "commands": ["echo ok"],
                    "env": {
                        "PREFILL_URL": "http://${{ groups[1].replicas[0].IP_ADDRESS }}",
                    },
                }
            ),
        )

        with pytest.raises(ServerClientError, match="only supported in commands, not in `env`"):
            validate_run_spec_and_set_defaults(_user(), run_spec)

    @pytest.mark.parametrize(
        "configuration",
        [
            pytest.param(
                TaskConfiguration(
                    image="debian",
                    commands=["echo ok"],
                    stop_commands=["curl http://${{ groups[0].nodes[0].IP_ADDRESS }}/stop"],
                ),
                id="task",
            ),
            pytest.param(
                _service_with_groups(
                    [
                        {"name": "a", "replicas": 1, "commands": ["echo ok"]},
                        {
                            "name": "b",
                            "replicas": 1,
                            "commands": ["echo ok"],
                            "stop_commands": [
                                "curl http://${{ groups[0].replicas[0].IP_ADDRESS }}/stop"
                            ],
                        },
                    ]
                ),
                id="service-group",
            ),
        ],
    )
    def test_rejects_groups_ref_in_stop_commands(
        self, configuration: Union[TaskConfiguration, ServiceConfiguration]
    ):
        run_spec = get_run_spec(repo_id="test-repo", configuration=configuration)

        with pytest.raises(ServerClientError, match="not supported in `stop_commands`"):
            validate_run_spec_and_set_defaults(_user(), run_spec)


class TestRunSpecHasReplicaIpRefs:
    def test_true_when_service_group_command_has_replica_ref(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=_service_with_groups(
                [
                    {"replicas": 1, "commands": ["echo router"]},
                    {
                        "replicas": 1,
                        "commands": ["echo ${{ groups[0].replicas[0].IP_ADDRESS }}"],
                    },
                ]
            ),
        )
        assert run_spec_has_replica_ip_refs(run_spec)

    def test_false_when_service_has_no_replica_refs(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=_service_with_groups(
                [{"replicas": 1, "commands": ["echo ok"]}],
            ),
        )
        assert not run_spec_has_replica_ip_refs(run_spec)

    def test_false_for_task_node_refs(self):
        run_spec = get_run_spec(
            repo_id="test-repo",
            configuration=TaskConfiguration(
                image="debian",
                groups=[
                    NodeGroup(
                        name="head",
                        nodes=1,
                        commands=["echo ${{ groups[0].nodes[0].IP_ADDRESS }}"],
                    ),
                ],
            ),
        )
        assert not run_spec_has_replica_ip_refs(run_spec)


class TestCheckCanUpdateRunSpecRouter:
    @pytest.mark.parametrize(
        ("current_router_type", "new_router_type"),
        [
            pytest.param("smg", "dynamo", id="smg-to-dynamo"),
            pytest.param("dynamo", "smg", id="dynamo-to-smg"),
        ],
    )
    def test_allows_changing_router_type(self, current_router_type: str, new_router_type: str):
        current = _run_spec(_service_configuration(router_type=current_router_type, worker=True))
        new = _run_spec(_service_configuration(router_type=new_router_type, worker=True))
        check_can_update_run_spec(current, new)

    @pytest.mark.parametrize(
        ("current_router_type", "new_router_type"),
        [
            pytest.param("smg", "dynamo", id="smg-to-dynamo"),
            pytest.param("dynamo", "smg", id="dynamo-to-smg"),
        ],
    )
    def test_rejects_changing_router_type_that_changes_workers(
        self, current_router_type: str, new_router_type: str
    ):
        # Without `worker`, all groups except the router group are workers of `smg`, and none
        # are workers of `dynamo`
        current = _run_spec(_service_configuration(router_type=current_router_type))
        new = _run_spec(_service_configuration(router_type=new_router_type))
        with pytest.raises(ServerClientError, match=r"whether replica groups \['worker'\]"):
            check_can_update_run_spec(current, new)

    @pytest.mark.parametrize("router_type", ["smg", "dynamo"])
    def test_allows_changing_router_group(self, router_type: str):
        current = _run_spec(_service_configuration(router_type=router_type, router_commands="a"))
        new = _run_spec(_service_configuration(router_type=router_type, router_commands="b"))
        check_can_update_run_spec(current, new)

    @pytest.mark.parametrize("router_type", [None, "smg", "dynamo"])
    def test_allows_changing_top_level_fields(self, router_type: Optional[str]):
        current = _run_spec(
            _service_configuration(router_type=router_type, image="img:1", env={"FOO": "1"})
        )
        new = _run_spec(
            _service_configuration(router_type=router_type, image="img:2", env={"FOO": "2"})
        )
        check_can_update_run_spec(current, new)

    @pytest.mark.parametrize(
        ("current_router_type", "new_router_type"),
        [
            pytest.param(None, "smg", id="add-router"),
            pytest.param("dynamo", None, id="remove-router"),
        ],
    )
    def test_rejects_adding_or_removing_router(
        self, current_router_type: Optional[str], new_router_type: Optional[str]
    ):
        current = _run_spec(_service_configuration(router_type=current_router_type))
        new = _run_spec(_service_configuration(router_type=new_router_type))
        with pytest.raises(ServerClientError, match="router replica groups"):
            check_can_update_run_spec(current, new)


class TestCheckCanUpdateRunSpecWorker:
    _ROUTER = {"name": "router", "replicas": 1, "commands": ["smg"], "router": {"type": "smg"}}
    _DYNAMO_ROUTER = {
        "name": "router",
        "replicas": 1,
        "commands": ["dynamo"],
        "router": {"type": "dynamo"},
    }
    _WORKER = {"name": "worker", "replicas": 1, "commands": ["worker"]}
    _AUX = {"name": "aux", "replicas": 1, "commands": ["aux"]}

    @pytest.mark.parametrize(
        ("current_groups", "new_groups"),
        [
            pytest.param(
                [_ROUTER, _WORKER, _AUX],
                [_ROUTER, {**_WORKER, "worker": True}, _AUX],
                id="unmark-other-group",
            ),
            pytest.param(
                [_ROUTER, {**_WORKER, "worker": True}, _AUX],
                [_ROUTER, _WORKER, _AUX],
                id="mark-other-group",
            ),
            pytest.param(
                [_ROUTER, _WORKER],
                [_ROUTER, _WORKER, {**_AUX, "worker": True}],
                id="add-group-that-unmarks-existing",
            ),
            pytest.param(
                [_DYNAMO_ROUTER, {**_WORKER, "worker": True}, _AUX],
                [_DYNAMO_ROUTER, _WORKER, _AUX],
                id="dynamo-unmark-group",
            ),
        ],
    )
    def test_rejects_changing_role_of_existing_group(
        self, current_groups: list[dict], new_groups: list[dict]
    ):
        current = _run_spec(_service_with_groups(current_groups))
        new = _run_spec(_service_with_groups(new_groups))
        with pytest.raises(ServerClientError, match=r"whether replica groups \[.*\] are workers"):
            check_can_update_run_spec(current, new)

    @pytest.mark.parametrize(
        ("current_groups", "new_groups"),
        [
            pytest.param(
                [_ROUTER, _WORKER],
                [_ROUTER, {**_WORKER, "worker": True}],
                id="mark-the-only-worker",
            ),
            pytest.param(
                [_ROUTER, {**_WORKER, "worker": True}],
                [_ROUTER, {**_WORKER, "worker": True}, _AUX],
                id="add-non-worker-group",
            ),
            pytest.param(
                [_ROUTER, _WORKER],
                [_ROUTER, _WORKER, _AUX],
                id="add-worker-group",
            ),
            pytest.param(
                [_ROUTER, {**_WORKER, "worker": True}, _AUX],
                [_ROUTER, {**_WORKER, "worker": True}],
                id="remove-non-worker-group",
            ),
        ],
    )
    def test_allows_keeping_roles_of_existing_groups(
        self, current_groups: list[dict], new_groups: list[dict]
    ):
        current = _run_spec(_service_with_groups(current_groups))
        new = _run_spec(_service_with_groups(new_groups))
        check_can_update_run_spec(current, new)

    @pytest.mark.parametrize(
        ("current_groups", "new_groups"),
        [
            pytest.param(
                [_DYNAMO_ROUTER, _WORKER, _AUX],
                [_DYNAMO_ROUTER, {**_WORKER, "worker": True}, _AUX],
                id="mark-first-group",
            ),
            pytest.param(
                [_DYNAMO_ROUTER, {**_WORKER, "worker": True}, _AUX],
                [_DYNAMO_ROUTER, {**_WORKER, "worker": True}, {**_AUX, "worker": True}],
                id="mark-another-group",
            ),
        ],
    )
    def test_allows_dynamo_groups_becoming_workers(
        self, current_groups: list[dict], new_groups: list[dict]
    ):
        # Dynamo workers must set `worker`, so marking a group doesn't change the role of others
        current = _run_spec(_service_with_groups(current_groups))
        new = _run_spec(_service_with_groups(new_groups))
        check_can_update_run_spec(current, new)


class TestValidateRunSpecReadinessGateEnv:
    @staticmethod
    def _run_spec(
        *, router_type: str, env: dict[str, str], worker: bool = True, port: int = 8000
    ) -> RunSpec:
        worker_group: dict[str, Any] = {"name": "worker", "commands": ["worker"], "count": 1}
        if worker:
            worker_group["worker"] = True
        return _run_spec(
            ServiceConfiguration.model_validate(
                {
                    "type": "service",
                    "port": port,
                    "image": "debian",
                    "env": env,
                    "replicas": [
                        {
                            "name": "router",
                            "commands": ["router"],
                            "count": 1,
                            "router": {"type": router_type},
                        },
                        worker_group,
                    ],
                }
            )
        )

    @pytest.mark.parametrize(
        ("router_type", "env", "worker", "port"),
        [
            pytest.param("dynamo", {}, True, 8000, id="dynamo-unset"),
            pytest.param(
                "dynamo", {"DYN_SYSTEM_PORT": "8000"}, True, 8000, id="dynamo-service-port"
            ),
            pytest.param("dynamo", {}, True, 32767, id="dynamo-max-port"),
            pytest.param(
                "dynamo", {"DYN_SYSTEM_PORT": "9000"}, False, 40000, id="dynamo-no-workers"
            ),
            pytest.param("smg", {"DYN_SYSTEM_PORT": "9000"}, True, 40000, id="smg"),
        ],
    )
    def test_accepts(self, router_type: str, env: dict[str, str], worker: bool, port: int):
        _validate(self._run_spec(router_type=router_type, env=env, worker=worker, port=port))

    def test_rejects_dynamo_system_port_other_than_service_port(self):
        run_spec = self._run_spec(router_type="dynamo", env={"DYN_SYSTEM_PORT": "9000"})
        with pytest.raises(
            ServerClientError,
            match="Replica group 'worker' is a worker, so `DYN_SYSTEM_PORT` must be unset or 8000",
        ):
            _validate(run_spec)

    def test_rejects_dynamo_worker_port_above_max_system_port(self):
        run_spec = self._run_spec(router_type="dynamo", env={}, port=32768)
        with pytest.raises(
            ServerClientError,
            match="Replica group 'worker' is a worker, so `port` must be 32767 or lower",
        ):
            _validate(run_spec)


class TestCheckCanUpdateConfigurationFieldAllowlist:
    """`_check_can_update_configuration` is also called directly with configs only."""

    def test_image_change_passes_configuration_gate(self):
        current = _service_configuration(router_type="smg", image="img:1")
        new = _service_configuration(router_type="smg", image="img:2")
        _check_can_update_configuration(current, new, ignore_files=True)


class TestCheckCanUpdateRunSpecResources:
    """Non-service configurations cannot be redeployed, so only compatible changes are allowed."""

    def test_allows_relaxing_cpu_arch(self):
        # Older servers always resolved `cpu.arch`, so re-applying an unchanged configuration
        # after a server upgrade must not be rejected
        current = _task_run_spec(resources={"cpu": "x86:2"}, image="ubuntu")
        new = _task_run_spec(resources={"cpu": 2}, image="ubuntu")

        check_can_update_run_spec(current, new)

    def test_allows_unchanged_resources(self):
        current = _task_run_spec(resources={"cpu": "x86:2"}, image="ubuntu")
        new = _task_run_spec(resources={"cpu": "x86:2"}, image="ubuntu")

        check_can_update_run_spec(current, new)

    def test_rejects_setting_cpu_arch(self):
        current = _task_run_spec(resources={"cpu": 2}, image="ubuntu")
        new = _task_run_spec(resources={"cpu": "x86:2"}, image="ubuntu")

        with pytest.raises(ServerClientError, match="resources"):
            check_can_update_run_spec(current, new)

    def test_rejects_changing_cpu_arch(self):
        current = _task_run_spec(resources={"cpu": "x86:2"}, image="ubuntu")
        new = _task_run_spec(resources={"cpu": "arm:2"}, image="ubuntu")

        with pytest.raises(ServerClientError, match="resources"):
            check_can_update_run_spec(current, new)

    def test_rejects_changing_cpu_count(self):
        current = _task_run_spec(resources={"cpu": "x86:2"}, image="ubuntu")
        new = _task_run_spec(resources={"cpu": 4}, image="ubuntu")

        with pytest.raises(ServerClientError, match="resources"):
            check_can_update_run_spec(current, new)

    def test_rejects_changing_other_resources(self):
        current = _task_run_spec(resources={"cpu": "x86:2", "memory": "8GB"}, image="ubuntu")
        new = _task_run_spec(resources={"cpu": 2, "memory": "16GB"}, image="ubuntu")

        with pytest.raises(ServerClientError, match="resources"):
            check_can_update_run_spec(current, new)


class TestSetRunSpecResourcesDefaultsGpuVendor:
    @pytest.mark.parametrize(
        ["gpu_spec", "expected_vendor"],
        [
            ("A100", gpuhunt.AcceleratorVendor.NVIDIA),
            ("a40,l40", gpuhunt.AcceleratorVendor.NVIDIA),  # different names, same vendor
            ("Mi300X", gpuhunt.AcceleratorVendor.AMD),
            ("Gaudi2", gpuhunt.AcceleratorVendor.INTEL),
            ("n300", gpuhunt.AcceleratorVendor.TENSTORRENT),
            ("v5litepod-8", gpuhunt.AcceleratorVendor.GOOGLE),
        ],
    )
    def test_sets_vendor_detected_by_gpu_names(
        self, gpu_spec: str, expected_vendor: gpuhunt.AcceleratorVendor
    ):
        run_spec = _task_run_spec(resources={"gpu": gpu_spec}, image="ubuntu")

        set_run_spec_resources_defaults(run_spec)

        assert _gpu_vendor(run_spec.configuration.resources) == expected_vendor

    @pytest.mark.parametrize(
        "gpu_spec",
        [
            "UNKNOWN1000",  # an unknown name
            "A100,UNKNOWN1000",  # known and unknown names
            "A100,MI300X",  # names of different vendors
        ],
    )
    def test_does_not_set_vendor_if_gpu_names_are_ambiguous(self, gpu_spec: str):
        run_spec = _task_run_spec(resources={"gpu": gpu_spec}, image="ubuntu")

        set_run_spec_resources_defaults(run_spec)

        assert _gpu_vendor(run_spec.configuration.resources) is None

    def test_does_not_override_vendor_set_by_the_user(self):
        run_spec = _task_run_spec(
            resources={"gpu": {"vendor": "amd", "name": ["A100"]}}, image="ubuntu"
        )

        set_run_spec_resources_defaults(run_spec)

        assert _gpu_vendor(run_spec.configuration.resources) == gpuhunt.AcceleratorVendor.AMD

    def test_sets_nvidia_if_the_default_image_is_used(self):
        run_spec = _task_run_spec(resources={"gpu": "1"})

        set_run_spec_resources_defaults(run_spec)

        assert _gpu_vendor(run_spec.configuration.resources) == gpuhunt.AcceleratorVendor.NVIDIA

    @pytest.mark.parametrize(
        ["image", "docker"],
        [
            ("ubuntu", None),
            (None, True),  # the DinD image can run containers with any accelerator
        ],
    )
    def test_does_not_set_vendor_if_the_default_image_is_not_used(
        self, image: Optional[str], docker: Optional[bool]
    ):
        run_spec = _task_run_spec(resources={"gpu": "1"}, image=image, docker=docker)

        set_run_spec_resources_defaults(run_spec)

        assert _gpu_vendor(run_spec.configuration.resources) is None

    def test_does_not_set_vendor_if_no_gpu_requested(self):
        run_spec = _task_run_spec(resources={"gpu": "0"})

        set_run_spec_resources_defaults(run_spec)

        assert _gpu_vendor(run_spec.configuration.resources) is None

    def test_sets_default_gpu_spec_if_gpu_is_null(self):
        run_spec = _task_run_spec(resources={"gpu": None})

        set_run_spec_resources_defaults(run_spec)

        gpu_spec = run_spec.configuration.resources.gpu
        assert gpu_spec is not None
        assert gpu_spec.name is None
        assert gpu_spec.count.min == 0
        assert gpu_spec.count.max is None
        assert gpu_spec.vendor == gpuhunt.AcceleratorVendor.NVIDIA


class TestSetRunSpecResourcesDefaultsReplicaGroups:
    def test_sets_defaults_for_every_replica_group(self):
        run_spec = _service_run_spec(
            replicas=[
                {"count": 1, "commands": ["echo"], "resources": {"gpu": "MI300X"}},
                {"count": 1, "commands": ["echo"], "resources": {"gpu": "GH200"}},
                {"count": 1, "commands": ["echo"]},
            ],
        )

        set_run_spec_resources_defaults(run_spec)

        assert isinstance(run_spec.configuration, ServiceConfiguration)
        groups = run_spec.configuration.groups
        assert groups is not None
        assert [_gpu_vendor(g.resources) for g in groups] == [
            gpuhunt.AcceleratorVendor.AMD,
            gpuhunt.AcceleratorVendor.NVIDIA,
            gpuhunt.AcceleratorVendor.NVIDIA,
        ]

    @pytest.mark.parametrize(
        ["service_image", "group_image", "expected_vendor"],
        [
            (None, None, gpuhunt.AcceleratorVendor.NVIDIA),
            (None, "ubuntu", None),  # the group image overrides the default image
            ("ubuntu", None, None),  # the group inherits the service-level image
        ],
    )
    def test_infers_vendor_from_the_image_used_by_the_group(
        self,
        service_image: Optional[str],
        group_image: Optional[str],
        expected_vendor: Optional[gpuhunt.AcceleratorVendor],
    ):
        group: dict = {"count": 1, "commands": ["echo"], "resources": {"gpu": "1"}}
        if group_image is not None:
            group["image"] = group_image
        run_spec = _service_run_spec(replicas=[group], image=service_image)

        set_run_spec_resources_defaults(run_spec)

        assert isinstance(run_spec.configuration, ServiceConfiguration)
        assert run_spec.configuration.groups is not None
        assert _gpu_vendor(run_spec.configuration.groups[0].resources) == expected_vendor

    def test_sets_defaults_for_top_level_resources(self):
        # The top-level resources are ignored when replica groups are set, but they are still
        # normalized so that resubmitting the same configuration produces no spec diff
        run_spec = _service_run_spec(
            replicas=[{"count": 1, "commands": ["echo"]}],
            resources={"gpu": "H100"},
        )

        set_run_spec_resources_defaults(run_spec)

        resources = run_spec.configuration.resources
        assert _gpu_vendor(resources) == gpuhunt.AcceleratorVendor.NVIDIA


class TestSetRunSpecResourcesDefaultsNodeGroups:
    def test_sets_defaults_for_every_node_group(self):
        run_spec = _task_run_spec(
            groups=[
                {"nodes": 1, "commands": ["echo"], "resources": {"gpu": "MI300X"}},
                {"nodes": 1, "commands": ["echo"], "resources": {"gpu": "GH200"}},
                {"nodes": 1, "commands": ["echo"]},
            ],
        )

        set_run_spec_resources_defaults(run_spec)

        assert isinstance(run_spec.configuration, TaskConfiguration)
        groups = run_spec.configuration.node_groups
        assert [_gpu_vendor(g.resources) for g in groups] == [
            gpuhunt.AcceleratorVendor.AMD,
            gpuhunt.AcceleratorVendor.NVIDIA,
            gpuhunt.AcceleratorVendor.NVIDIA,
        ]

    def test_sets_defaults_for_top_level_resources(self):
        # Top-level resources are unused when node groups are set, but still normalized
        # so resubmitting the same configuration produces no spec diff.
        run_spec = _task_run_spec(
            groups=[{"nodes": 1, "commands": ["echo"]}],
            resources={"gpu": "H100"},
        )

        set_run_spec_resources_defaults(run_spec)

        resources = run_spec.configuration.resources
        assert _gpu_vendor(resources) == gpuhunt.AcceleratorVendor.NVIDIA


class TestValidateRunSpecGpuVendorAndImage:
    UNSUPPORTED_GPU_SPECS = ["amd", "MI300X", "intel", "Gaudi2", "tenstorrent", "n300"]

    @pytest.mark.parametrize("gpu_spec", UNSUPPORTED_GPU_SPECS)
    def test_rejects_gpu_not_supported_by_the_default_image(self, gpu_spec: str):
        run_spec = _task_run_spec(resources={"gpu": gpu_spec})

        with pytest.raises(ServerClientError, match="`image` must be set"):
            _validate(run_spec)

    @pytest.mark.parametrize("gpu_spec", UNSUPPORTED_GPU_SPECS)
    @pytest.mark.parametrize(["image", "docker"], [("rocm", None), (None, True)])
    def test_allows_any_gpu_if_the_default_image_is_not_used(
        self, gpu_spec: str, image: Optional[str], docker: Optional[bool]
    ):
        _validate(_task_run_spec(resources={"gpu": gpu_spec}, image=image, docker=docker))

    @pytest.mark.parametrize(
        "gpu_spec",
        [
            "nvidia",
            "H100",
            # TPU workloads install all dependencies from PyPI, so they work with the default image
            "google",
            "v5litepod-8",
            "UNKNOWN1000",  # unknown names are not validated
        ],
    )
    def test_allows_gpu_supported_by_the_default_image(self, gpu_spec: str):
        _validate(_task_run_spec(resources={"gpu": gpu_spec}))

    def test_allows_any_vendor_if_no_gpu_requested(self):
        _validate(_task_run_spec(resources={"gpu": {"vendor": "amd", "count": 0}}))

    def test_reports_replica_groups_requiring_image(self):
        run_spec = _service_run_spec(
            replicas=[
                {"count": 1, "commands": ["echo"], "resources": {"gpu": "MI300X"}},
                {"count": 1, "commands": ["echo"], "resources": {"gpu": "H100"}},
                {"count": 1, "commands": ["echo"], "resources": {"gpu": "n300"}},
            ],
        )

        with pytest.raises(ServerClientError, match=re.escape("groups[0, 2]")):
            _validate(run_spec)

    def test_allows_replica_group_with_its_own_image(self):
        run_spec = _service_run_spec(
            replicas=[{"count": 1, "image": "rocm", "resources": {"gpu": "MI300X"}}],
        )

        _validate(run_spec)

    def test_reports_node_groups_requiring_image(self):
        run_spec = _task_run_spec(
            groups=[
                {"nodes": 1, "commands": ["echo"], "resources": {"gpu": "MI300X"}},
                {"nodes": 1, "commands": ["echo"], "resources": {"gpu": "H100"}},
                {"nodes": 1, "commands": ["echo"], "resources": {"gpu": "n300"}},
            ],
        )

        with pytest.raises(ServerClientError, match=re.escape("groups[0, 2]")):
            _validate(run_spec)

    def test_allows_node_group_with_task_level_image(self):
        run_spec = _task_run_spec(
            groups=[{"nodes": 1, "commands": ["echo"], "resources": {"gpu": "MI300X"}}],
            image="rocm",
        )

        _validate(run_spec)


class TestValidateRunSpecCpuArchAndImage:
    # NOTE: only an explicitly requested ARM arch is validated. The arch is not inferred from
    # the GPU name, as the actual arch is only known once an offer is selected -- the same
    # fleet may provide both ARM (e.g., GH200) and x86 (e.g., H200) instances.
    def test_rejects_arm_without_image(self):
        with pytest.raises(ServerClientError, match="`image` must be set when ARM CPU requested"):
            _validate(_task_run_spec(resources={"cpu": "arm:2"}))

    def test_allows_arm_gpu_without_image(self):
        # The run gets `arch: x86` requirements (the default image is x86-only) and is expected
        # to find no offers rather than to be rejected
        _validate(_task_run_spec(resources={"gpu": "GH200"}))

    def test_allows_arm_with_image(self):
        _validate(_task_run_spec(resources={"cpu": "arm:2"}, image="ubuntu"))

    def test_rejects_arm_with_dind(self):
        # `image` cannot be set with `docker: true`, and the DinD image is x86-only
        with pytest.raises(ServerClientError, match="`docker: true` is not supported on ARM CPU"):
            _validate(_task_run_spec(resources={"cpu": "arm:2"}, docker=True))

    @pytest.mark.parametrize("resources", [None, {"cpu": "x86:2"}, {"gpu": "H100"}])
    def test_allows_x86_without_image(self, resources: Optional[dict]):
        _validate(_task_run_spec(resources=resources))

    def test_reports_replica_groups_requiring_image(self):
        run_spec = _service_run_spec(
            replicas=[
                {"count": 1, "commands": ["echo"], "resources": {"cpu": "arm:2"}},
                {"count": 1, "commands": ["echo"]},
                {"count": 1, "commands": ["echo"], "resources": {"cpu": "arm:4"}},
            ],
        )

        with pytest.raises(ServerClientError, match=re.escape("groups[0, 2]")):
            _validate(run_spec)

    def test_allows_replica_group_with_its_own_image(self):
        run_spec = _service_run_spec(
            replicas=[{"count": 1, "image": "ubuntu", "resources": {"cpu": "arm:2"}}],
        )

        _validate(run_spec)

    def test_reports_node_groups_requiring_image(self):
        run_spec = _task_run_spec(
            groups=[
                {"nodes": 1, "commands": ["echo"], "resources": {"cpu": "arm:2"}},
                {"nodes": 1, "commands": ["echo"]},
                {"nodes": 1, "commands": ["echo"], "resources": {"cpu": "arm:4"}},
            ],
        )

        with pytest.raises(ServerClientError, match=re.escape("groups[0, 2]")):
            _validate(run_spec)

    def test_allows_node_group_with_task_level_image(self):
        run_spec = _task_run_spec(
            groups=[{"nodes": 1, "commands": ["echo"], "resources": {"cpu": "arm:2"}}],
            image="ubuntu",
        )

        _validate(run_spec)


class TestCheckCanUpdateRunSpecStopDuration:
    def test_allows_changing_stop_duration(self):
        # Read from the current run spec when a job is stopped, for any run type
        current = get_run_spec(
            repo_id="test-repo", configuration=TaskConfiguration(commands=["echo"])
        )
        new = get_run_spec(
            repo_id="test-repo",
            configuration=TaskConfiguration(commands=["echo"], stop_duration=60),
        )

        check_can_update_run_spec(current, new)

    def test_allows_changing_task_group_stop_duration(self):
        current = self._task_run_spec_with_groups(head={}, workers={"stop_duration": 30})
        new = self._task_run_spec_with_groups(head={"stop_duration": "off"}, workers={})

        check_can_update_run_spec(current, new)

    def test_rejects_changing_task_group_stop_duration_with_another_group_field(self):
        current = self._task_run_spec_with_groups(head={}, workers={})
        new = self._task_run_spec_with_groups(
            head={"stop_duration": 30}, workers={"commands": ["y"]}
        )

        with pytest.raises(ServerClientError, match="groups"):
            check_can_update_run_spec(current, new)

    def _task_run_spec_with_groups(self, head: dict, workers: dict) -> RunSpec:
        configuration = TaskConfiguration.model_validate(
            {
                "image": "debian",
                "groups": [
                    {"name": "head", "commands": ["x"], **head},
                    {"name": "workers", "nodes": 2, "commands": ["x"], **workers},
                ],
            }
        )
        return get_run_spec(repo_id="test-repo", configuration=configuration)

    def test_rejects_changing_volume_detach_duration(self):
        current = get_run_spec(
            repo_id="test-repo", configuration=TaskConfiguration(commands=["echo"])
        )
        new = get_run_spec(
            repo_id="test-repo",
            configuration=TaskConfiguration(commands=["echo"], volume_detach_duration=60),
        )

        with pytest.raises(ServerClientError, match="volume_detach_duration"):
            check_can_update_run_spec(current, new)


def _gpu_vendor(resources: ResourcesSpec) -> Optional[gpuhunt.AcceleratorVendor]:
    assert resources.gpu is not None
    return resources.gpu.vendor


def _user() -> UserModel:
    # Only the attribute that `validate_run_spec_and_set_defaults()` reads
    return cast(UserModel, SimpleNamespace(ssh_public_key="ssh-rsa test"))
