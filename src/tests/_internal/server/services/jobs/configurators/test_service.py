from typing import Optional
from unittest.mock import Mock

import gpuhunt
import pytest

from dstack._internal import settings
from dstack._internal.core.models.configurations import (
    DEFAULT_REPLICA_GROUP_NAME,
    OPENAI_MODEL_PROBE_TIMEOUT,
    ProbeConfig,
    PythonVersion,
    ReplicaGroup,
    ServiceConfiguration,
)
from dstack._internal.core.models.profiles import SpotPolicy
from dstack._internal.core.models.resources import Range
from dstack._internal.core.models.routers import ReplicaGroupRouterConfig, RouterType
from dstack._internal.core.models.services import OpenAIChatModel
from dstack._internal.server.services.docker import ImageConfig
from dstack._internal.server.services.jobs.configurators.base import get_default_image
from dstack._internal.server.services.jobs.configurators.service import ServiceJobConfigurator
from dstack._internal.server.testing.common import get_run_spec


@pytest.mark.asyncio
@pytest.mark.usefixtures("image_config_mock")
class TestProbes:
    async def test_default_probe_when_model_set(self):
        """When model is set but probes omitted, a default model probe should be generated."""
        configuration = ServiceConfiguration(
            port=80,
            image="debian",
            model=OpenAIChatModel(
                name="meta-llama/Meta-Llama-3.1-8B-Instruct",
                format="openai",
            ),
        )
        run_spec = get_run_spec(run_name="run", repo_id="id", configuration=configuration)
        configurator = ServiceJobConfigurator(run_spec)

        job_specs = await configurator.get_job_specs(replica_num=0)

        assert len(job_specs) == 1
        probes = job_specs[0].probes
        assert len(probes) == 1
        probe = probes[0]
        assert probe.type == "http"
        assert probe.method == "post"
        assert probe.url == "/v1/chat/completions"
        assert probe.timeout == OPENAI_MODEL_PROBE_TIMEOUT
        assert len(probe.headers) == 1
        assert probe.headers[0].name == "Content-Type"
        assert probe.headers[0].value == "application/json"
        assert "meta-llama/Meta-Llama-3.1-8B-Instruct" in (probe.body or "")
        assert "max_tokens" in (probe.body or "")

    async def test_explicit_probes_not_overridden(self):
        """When probes are explicitly set, they should be used as-is."""
        configuration = ServiceConfiguration(
            port=80,
            image="debian",
            model=OpenAIChatModel(
                name="meta-llama/Meta-Llama-3.1-8B-Instruct",
                format="openai",
            ),
            probes=[ProbeConfig(type="http", url="/health")],
        )
        run_spec = get_run_spec(run_name="run", repo_id="id", configuration=configuration)
        configurator = ServiceJobConfigurator(run_spec)

        job_specs = await configurator.get_job_specs(replica_num=0)

        assert len(job_specs) == 1
        probes = job_specs[0].probes
        assert len(probes) == 1
        assert probes[0].url == "/health"

    async def test_explicit_empty_probes(self):
        """When probes is explicitly set to empty list, no probes should be generated."""
        configuration = ServiceConfiguration(
            port=80,
            image="debian",
            model=OpenAIChatModel(
                name="meta-llama/Meta-Llama-3.1-8B-Instruct",
                format="openai",
            ),
            probes=[],
        )
        run_spec = get_run_spec(run_name="run", repo_id="id", configuration=configuration)
        configurator = ServiceJobConfigurator(run_spec)

        job_specs = await configurator.get_job_specs(replica_num=0)

        assert len(job_specs) == 1
        assert len(job_specs[0].probes) == 0

    @staticmethod
    def _router_worker_configuration() -> ServiceConfiguration:
        return ServiceConfiguration(
            port=8000,
            image="debian",
            model=OpenAIChatModel(
                name="meta-llama/Meta-Llama-3.1-8B-Instruct",
                format="openai",
            ),
            groups=[
                ReplicaGroup(
                    name="router",
                    replicas=Range[int](min=1, max=1),
                    router=ReplicaGroupRouterConfig(type=RouterType.SMG),
                ),
                ReplicaGroup(
                    name="worker",
                    replicas=Range[int](min=1, max=1),
                ),
            ],
        )

    async def test_router_group_gets_model_probe(self):
        """The router is probed with chat completions like a replica serving the model
        itself: worker registration doesn't wait for the router to be ready."""
        run_spec = get_run_spec(
            run_name="run", repo_id="id", configuration=self._router_worker_configuration()
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="router")

        job_specs = await configurator.get_job_specs(replica_num=0)

        probes = job_specs[0].probes
        assert len(probes) == 1
        assert probes[0].method == "post"
        assert probes[0].url == "/v1/chat/completions"
        assert "meta-llama/Meta-Llama-3.1-8B-Instruct" in (probes[0].body or "")

    async def test_worker_group_gets_no_derived_probe(self):
        """Workers behind a router may speak gRPC, so no probe can be derived from `model`."""
        run_spec = get_run_spec(
            run_name="run", repo_id="id", configuration=self._router_worker_configuration()
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="worker")

        job_specs = await configurator.get_job_specs(replica_num=0)

        assert job_specs[0].probes == []

    async def test_service_wide_explicit_probes_win_in_router_service(self):
        """`probes` is service-wide, so an explicit list still applies to every group,
        router and worker alike, taking precedence over the derived probes."""
        configuration = self._router_worker_configuration()
        configuration.probes = [ProbeConfig(type="http", url="/custom")]
        run_spec = get_run_spec(run_name="run", repo_id="id", configuration=configuration)

        for group_name in ("router", "worker"):
            configurator = ServiceJobConfigurator(run_spec, replica_group_name=group_name)
            job_specs = await configurator.get_job_specs(replica_num=0)
            assert [p.url for p in job_specs[0].probes] == ["/custom"]

    async def test_no_probe_when_no_model(self):
        """When neither model nor probes are set, no probes should be generated."""
        configuration = ServiceConfiguration(
            port=80,
            image="debian",
        )
        run_spec = get_run_spec(run_name="run", repo_id="id", configuration=configuration)
        configurator = ServiceJobConfigurator(run_spec)

        job_specs = await configurator.get_job_specs(replica_num=0)

        assert len(job_specs) == 1
        assert len(job_specs[0].probes) == 0


def _make_run_spec(groups: list[ReplicaGroup], **service_kwargs):
    configuration = ServiceConfiguration(
        port=80,
        groups=groups,
        **service_kwargs,
    )
    return get_run_spec(run_name="run", repo_id="id", configuration=configuration)


@pytest.mark.asyncio
@pytest.mark.usefixtures("image_config_mock")
class TestPerGroupOverrides:
    """Verifies that ServiceJobConfigurator picks up per-replica-group
    image-source fields (image, docker, python, nvcc, privileged, etc)."""

    async def test_image_name_uses_group_image(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    image="custom:1.0",
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._image_name() == "custom:1.0"

    async def test_image_name_uses_dind_when_group_docker_true(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    docker=True,
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._image_name() == settings.DSTACK_DIND_IMAGE

    async def test_image_name_uses_nvcc_default_when_group_nvcc_true(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    nvcc=True,
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._image_name() == get_default_image(nvcc=True)

    async def test_image_name_falls_back_to_service_image(self):
        run_spec = _make_run_spec(
            image="svc:1.0",
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._image_name() == "svc:1.0"

    async def test_privileged_true_when_group_docker(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    docker=True,
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._privileged() is True

    async def test_privileged_returns_group_privileged(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    image="x",
                    privileged=True,
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._privileged() is True

    async def test_privileged_defers_to_super_when_group_unset(self):
        run_spec = _make_run_spec(
            image="svc:1.0",
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        # Service-level privileged defaults to False
        assert configurator._privileged() is False

    async def test_dstack_image_commands_injects_start_dockerd_for_docker(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    docker=True,
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._dstack_image_commands() == ["start-dockerd"]

    async def test_dstack_image_commands_empty_for_group_image(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    image="alpine",
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._dstack_image_commands() == []

    async def test_shell_bash_when_group_docker(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    docker=True,
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._shell() == "/bin/bash"

    async def test_shell_sh_when_group_image(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    image="alpine",
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._shell() == "/bin/sh"

    async def test_python_uses_group_python(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    python=PythonVersion.PY312,
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._python() == "3.12"

    async def test_user_looks_up_group_image(self, monkeypatch: pytest.MonkeyPatch):
        """When a group sets its own `image`, _user() queries that image's config."""
        image_config = ImageConfig.model_validate({"User": "nginx", "Entrypoint": None, "Cmd": []})
        monkeypatch.setattr(
            "dstack._internal.server.services.jobs.configurators.base"
            "._get_image_config_and_cpu_architectures",
            Mock(return_value=(image_config, {gpuhunt.CPUArchitecture.X86})),
        )
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    image="nginxinc/nginx-unprivileged",
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        user = await configurator._user()
        assert user is not None

    async def test_user_does_not_lookup_for_group_docker(self, monkeypatch: pytest.MonkeyPatch):
        """`docker: true` should not trigger an image-config registry call."""
        mock_get_image_config = Mock()
        monkeypatch.setattr(
            "dstack._internal.server.services.jobs.configurators.base"
            "._get_image_config_and_cpu_architectures",
            mock_get_image_config,
        )
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    docker=True,
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        await configurator._user()
        mock_get_image_config.assert_not_called()

    async def test_spot_policy_uses_group_value(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    commands=["x"],
                    spot_policy=SpotPolicy.SPOT,
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._spot_policy() == SpotPolicy.SPOT

    async def test_spot_policy_defaults_to_ondemand_when_group_unset(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._spot_policy() == SpotPolicy.ONDEMAND

    async def test_different_groups_different_spot_policies(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="spot",
                    replicas=Range(min=1, max=1),
                    commands=["x"],
                    spot_policy=SpotPolicy.SPOT,
                ),
                ReplicaGroup(
                    name="od",
                    replicas=Range(min=1, max=1),
                    commands=["y"],
                    spot_policy=SpotPolicy.ONDEMAND,
                ),
            ],
        )
        assert (
            ServiceJobConfigurator(run_spec, replica_group_name="spot")._spot_policy()
            == SpotPolicy.SPOT
        )
        assert (
            ServiceJobConfigurator(run_spec, replica_group_name="od")._spot_policy()
            == SpotPolicy.ONDEMAND
        )

    async def test_reservation_uses_group_value(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    commands=["x"],
                    reservation="my-reservation",
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._reservation() == "my-reservation"

    async def test_reservation_defaults_to_none_when_group_unset(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    commands=["x"],
                )
            ],
        )
        configurator = ServiceJobConfigurator(run_spec, replica_group_name="a")
        assert configurator._reservation() is None

    async def test_different_groups_different_reservations(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    commands=["x"],
                    reservation="res-a",
                ),
                ReplicaGroup(
                    name="b",
                    replicas=Range(min=1, max=1),
                    commands=["y"],
                    reservation="res-b",
                ),
            ],
        )
        assert ServiceJobConfigurator(run_spec, replica_group_name="a")._reservation() == "res-a"
        assert ServiceJobConfigurator(run_spec, replica_group_name="b")._reservation() == "res-b"


@pytest.mark.asyncio
@pytest.mark.usefixtures("image_config_mock")
class TestStopCommands:
    async def test_uses_per_group_stop_commands_and_shell(self):
        run_spec = _make_run_spec(
            groups=[
                ReplicaGroup(
                    name="a",
                    replicas=Range(min=1, max=1),
                    image="alpine",
                    commands=["x"],
                    stop_commands=["stop a"],
                ),
                ReplicaGroup(
                    name="b",
                    replicas=Range(min=1, max=1),
                    python=PythonVersion.PY312,
                    commands=["x"],
                    stop_commands=["stop b"],
                ),
                ReplicaGroup(name="c", replicas=Range(min=1, max=1), commands=["x"]),
            ],
        )

        stop_commands = {}
        for group in ["a", "b", "c"]:
            configurator = ServiceJobConfigurator(run_spec, replica_group_name=group)
            job_specs = await configurator.get_job_specs(replica_num=0)
            stop_commands[group] = job_specs[0].stop_commands

        assert stop_commands == {
            "a": ["/bin/sh", "-i", "-c", "stop a"],
            "b": ["/bin/bash", "-i", "-c", "stop b"],
            "c": None,
        }

    async def test_uses_service_stop_commands_without_groups(self):
        configuration = ServiceConfiguration(
            port=80, image="debian", commands=["x"], stop_commands=["stop"]
        )
        run_spec = get_run_spec(run_name="run", repo_id="id", configuration=configuration)
        configurator = ServiceJobConfigurator(
            run_spec, replica_group_name=DEFAULT_REPLICA_GROUP_NAME
        )

        job_specs = await configurator.get_job_specs(replica_num=0)

        assert job_specs[0].stop_commands == ["/bin/sh", "-i", "-c", "stop"]


@pytest.mark.asyncio
@pytest.mark.usefixtures("image_config_mock")
class TestReadinessGateEnv:
    @pytest.mark.parametrize(
        ("router_type", "worker_marked", "replica_group_name", "expected"),
        [
            pytest.param("dynamo", True, "worker", "8000", id="dynamo-worker"),
            pytest.param("dynamo", True, "router", None, id="dynamo-router"),
            pytest.param("dynamo", True, "etcd", None, id="dynamo-non-worker"),
            pytest.param("dynamo", False, "worker", None, id="dynamo-unmarked-worker"),
            pytest.param("smg", True, "worker", None, id="smg-worker"),
        ],
    )
    async def test_sets_dynamo_system_port_for_dynamo_workers(
        self,
        router_type: str,
        worker_marked: bool,
        replica_group_name: str,
        expected: Optional[str],
    ):
        worker_group: dict = {"name": "worker", "commands": ["worker"], "count": 1}
        if worker_marked:
            worker_group["worker"] = True
        configuration = ServiceConfiguration.model_validate(
            {
                "type": "service",
                "port": 8000,
                "image": "debian",
                "replicas": [
                    {
                        "name": "router",
                        "commands": ["router"],
                        "count": 1,
                        "router": {"type": router_type},
                    },
                    {"name": "etcd", "commands": ["etcd"], "count": 1},
                    worker_group,
                ],
            }
        )
        run_spec = get_run_spec(run_name="run", repo_id="id", configuration=configuration)
        configurator = ServiceJobConfigurator(run_spec, replica_group_name=replica_group_name)

        job_specs = await configurator.get_job_specs(replica_num=0)

        assert job_specs[0].env.get("DYN_SYSTEM_PORT") == expected
