import argparse
from pathlib import Path
from textwrap import dedent
from typing import List, Optional, Tuple
from unittest.mock import MagicMock, Mock

import pytest
from gpuhunt import KNOWN_TENSTORRENT_ACCELERATORS
from rich.prompt import Confirm

import dstack._internal.cli.services.configurators.run as run_configurator_module
from dstack._internal.cli.services.configurators import get_run_configurator_class
from dstack._internal.cli.services.configurators.run import (
    ServiceConfigurator,
    TaskConfigurator,
    print_finished_message,
    render_run_spec_diff,
)
from dstack._internal.core.errors import CLIError, ConfigurationError
from dstack._internal.core.models.backends.base import BackendType
from dstack._internal.core.models.common import RegistryAuth
from dstack._internal.core.models.configurations import (
    BaseRunConfiguration,
    DevEnvironmentConfiguration,
    PortMapping,
    ServiceConfiguration,
    TaskConfiguration,
)
from dstack._internal.core.models.envs import Env
from dstack._internal.core.models.profiles import Profile
from dstack._internal.core.models.runs import RunStatus
from dstack._internal.server.testing.common import get_run_spec
from tests._internal.utils.test_ssh import PRIVATE_KEY, PUBLIC_KEY, PUBLIC_KEY_NO_COMMENT

_TENSTORRENT_ACCELERATOR_NAMES = tuple(
    sorted({gpu.name for gpu in KNOWN_TENSTORRENT_ACCELERATORS})
)


class TestApplyArgs:
    def apply_args(
        self, conf: BaseRunConfiguration, args: List[str]
    ) -> Tuple[BaseRunConfiguration, argparse.Namespace]:
        parser = argparse.ArgumentParser()
        configurator_class = get_run_configurator_class(conf.type)
        configurator = configurator_class(Mock())
        configurator.register_args(parser)
        conf = conf.model_copy(deep=True)  # to avoid modifying the original configuration
        parsed_args = parser.parse_args(args)
        configurator.apply_args(conf, parsed_args)
        return conf, parsed_args

    def test_env(self):
        conf = TaskConfiguration(commands=["whoami"])
        modified, args = self.apply_args(conf, ["-e", "A=1", "--env", "B=2"])
        conf.env = Env.model_validate({"A": "1", "B": "2"})
        assert modified.model_dump() == conf.model_dump()

    def test_ports(self):
        conf = TaskConfiguration(commands=["whoami"])
        modified, args = self.apply_args(conf, ["-p", "80", "--port", "8080"])
        conf.ports = [
            PortMapping(local_port=80, container_port=80),
            PortMapping(local_port=8080, container_port=8080),
        ]
        assert modified.model_dump() == conf.model_dump()

    def test_container_ports_conflict(self):
        conf = TaskConfiguration(commands=["whoami"])
        with pytest.raises(ConfigurationError):
            self.apply_args(conf, ["-p", "8000:80", "--port", "8001:80"])

    def test_env_override(self):
        conf = TaskConfiguration(commands=["whoami"], env=Env.model_validate({"A": "0"}))
        modified, args = self.apply_args(conf, ["-e", "A=1", "--env", "B=2"])
        conf.env = Env.model_validate({"A": "1", "B": "2"})
        assert modified.model_dump() == conf.model_dump()

    def test_ports_override(self):
        conf = TaskConfiguration.model_validate({"commands": ["whoami"], "ports": ["80"]})
        modified, args = self.apply_args(conf, ["-p", "8000:80", "--port", "8001:8000"])
        conf.ports = [
            PortMapping(local_port=8000, container_port=80),
            PortMapping(local_port=8001, container_port=8000),
        ]
        assert modified.model_dump() == conf.model_dump()

    def test_local_ports_conflict(self):
        conf = TaskConfiguration.model_validate({"commands": ["whoami"], "ports": ["3000"]})
        with pytest.raises(ConfigurationError):
            self.apply_args(conf, ["-p", "3000:4000"])

    def test_any_port(self):
        conf = TaskConfiguration.model_validate({"commands": ["whoami"], "ports": ["8000"]})
        modified, args = self.apply_args(conf, ["-p", "*:8000"])
        conf.ports = [PortMapping(local_port=None, container_port=8000)]
        assert modified.model_dump() == conf.model_dump()

    def test_interpolates_env(self):
        conf = TaskConfiguration(
            image="my_image",
            registry_auth=RegistryAuth(
                username="${{ env.REGISTRY_USERNAME }}",
                password="${{ env.REGISTRY_PASSWORD }}",
            ),
            env=Env.model_validate(
                {
                    "REGISTRY_USERNAME": "test_user",
                    "REGISTRY_PASSWORD": "test_password",
                }
            ),
        )
        modified, args = self.apply_args(conf, [])
        assert modified.registry_auth == RegistryAuth(
            username="test_user",
            password="test_password",
        )

    def test_interpolates_service_group_commands(self):
        conf = ServiceConfiguration.model_validate(
            {
                "type": "service",
                "port": 8000,
                "image": "debian",
                "groups": [
                    {
                        "replicas": 1,
                        "commands": [
                            "echo ${{ run.args }} ${{ groups[0].replicas[0].IP_ADDRESS }}"
                        ],
                    }
                ],
            }
        )
        modified, _ = self.apply_args(conf, ["hello"])
        assert isinstance(modified, ServiceConfiguration)
        assert modified.groups is not None
        assert modified.groups[0].commands == [
            "echo hello ${{ groups[0].replicas[0].IP_ADDRESS }}"
        ]

    def test_rejects_unknown_var_in_service_group_commands(self):
        conf = ServiceConfiguration.model_validate(
            {
                "type": "service",
                "port": 8000,
                "image": "debian",
                "groups": [
                    {
                        "replicas": 1,
                        "commands": ["echo ${{ env.MISSING }}"],
                    }
                ],
            }
        )
        with pytest.raises(ConfigurationError, match="missing vars"):
            self.apply_args(conf, [])

    def test_homogeneous_service_interpolates_commands_once(self):
        conf = ServiceConfiguration.model_validate(
            {
                "type": "service",
                "port": 8000,
                "image": "debian",
                "commands": ["echo $${{ env.FOO }}"],
            }
        )
        modified, _ = self.apply_args(conf, [])
        assert isinstance(modified, ServiceConfiguration)
        assert modified.commands == ["echo ${{ env.FOO }}"]


class TestApplyConfiguration:
    def test_composes_get_plan_and_apply_plan(self, monkeypatch):
        run_plan, repo = Mock(), Mock()
        get_plan = Mock(return_value=(run_plan, repo))
        apply_plan = Mock()
        monkeypatch.setattr(ServiceConfigurator, "get_plan", get_plan)
        monkeypatch.setattr(ServiceConfigurator, "apply_plan", apply_plan)
        conf, command_args = Mock(), Mock()
        configurator_args = argparse.Namespace(ssh_identity_file=None)

        ServiceConfigurator(api_client=Mock()).apply_configuration(
            conf, "svc.dstack.yml", command_args, configurator_args
        )

        get_plan.assert_called_once_with(
            conf=conf,
            configuration_path="svc.dstack.yml",
            configurator_args=configurator_args,
            ssh_key_pub=None,
        )
        apply_plan.assert_called_once_with(
            run_plan=run_plan,
            repo=repo,
            command_args=command_args,
            configurator_args=configurator_args,
            ssh_identity_file=None,
        )


class TestPrintFinishedMessage:
    def test_shows_job_failure(self):
        run = self._make_run(run_termination_reason_message=None)

        output = self._print(run)

        assert "Failed (Container exited with error)" in output
        assert "Exit code 1" in output
        assert "dstack logs -d test-run" in output

    def test_prefers_run_failure_over_latest_job(self):
        run = self._make_run(
            run_termination_reason_message="Error pulling configuration for image 'ubuntu'"
        )

        output = self._print(run)

        assert "Failed (Server error)" in output
        assert "Error pulling configuration for image 'ubuntu'" in output
        assert "Exit code 1" not in output
        assert "dstack logs" not in output

    def _make_run(self, run_termination_reason_message: Optional[str]) -> MagicMock:
        run = MagicMock(status=RunStatus.FAILED)
        run.name = "test-run"
        run._run.status_message = "failed"
        run._run.error = "server error" if run_termination_reason_message else None
        run._run.termination_reason_message = run_termination_reason_message
        run._run.latest_job_submission = MagicMock(
            status_message="failed",
            error="container exited with error",
            termination_reason="container_exited_with_error",
            termination_reason_message="Exit code 1",
        )
        return run

    def _print(self, run: MagicMock) -> str:
        with run_configurator_module.console.capture() as capture:
            print_finished_message(run)
        return capture.get()


class TestApplyPlan:
    def test_interrupt_at_stop_prompt_aborts_run(self, monkeypatch: pytest.MonkeyPatch):
        run = MagicMock(status=RunStatus.RUNNING)
        run.attach.side_effect = KeyboardInterrupt
        api = MagicMock()
        api.runs.apply_plan.return_value = run
        for name in [
            "print_run_plan",
            "_print_service_urls",
            "_print_dev_environment_connection_info",
        ]:
            monkeypatch.setattr(run_configurator_module, name, Mock())
        monkeypatch.setattr(run_configurator_module, "_get_apply_status", Mock(return_value=""))
        monkeypatch.setattr(run_configurator_module, "get_runs_table", Mock(return_value=""))
        monkeypatch.setattr(
            run_configurator_module, "_is_ready_to_attach", Mock(return_value=True)
        )
        # Submit the run, then press Ctrl+C at "Stop the run before detaching?"
        monkeypatch.setattr(Confirm, "ask", Mock(side_effect=[True, KeyboardInterrupt]))

        with pytest.raises(KeyboardInterrupt):
            TaskConfigurator(api_client=api).apply_plan(
                run_plan=MagicMock(current_resource=None),
                repo=Mock(),
                command_args=argparse.Namespace(yes=False, detach=False, verbose=False),
                configurator_args=argparse.Namespace(max_offers=None),
                ssh_identity_file=None,
            )

        run.stop.assert_called_once_with(abort=True)


class TestRenderRunSpecDiff:
    def test_diff(self):
        old = get_run_spec(
            run_name="test",
            repo_id="test-1",
            configuration_path="1.dstack.yml",
            profile=Profile(
                backends=[BackendType.AWS],
                regions=["us-west-1"],
                name="test",
                default=True,
            ),
            configuration=DevEnvironmentConfiguration(
                name="test",
                ide="vscode",
                inactivity_duration=60,
            ),
        )
        new = get_run_spec(
            run_name="test",
            repo_id="test-2",
            configuration_path="2.dstack.yml",
            profile=Profile(
                backends=[BackendType.AWS],
                regions=["us-west-2"],
                name="test",
                default=True,
            ),
            configuration=DevEnvironmentConfiguration(
                name="test",
                ide="cursor",
                inactivity_duration=None,
            ),
        )
        assert (
            render_run_spec_diff(old, new)
            == dedent(
                """
                - Repo ID
                - Configuration path
                - Configuration properties:
                  - ide
                  - inactivity_duration
                - Profile properties:
                  - regions
                """
            ).lstrip()
        )

    def test_field_type_change(self):
        old = get_run_spec(
            run_name="test",
            repo_id="test",
            profile=Profile(name="test"),
            configuration=DevEnvironmentConfiguration(
                name="test",
                ide="vscode",
            ),
        )
        new = get_run_spec(
            run_name="test",
            repo_id="test",
            profile=None,
            configuration=TaskConfiguration(
                name="test",
                commands=["sleep infinity"],
            ),
        )
        assert (
            render_run_spec_diff(old, new)
            == dedent(
                """
                - Configuration type
                - Profile
                """
            ).lstrip()
        )

    def test_no_diff(self):
        old = get_run_spec(run_name="test", repo_id="test")
        new = get_run_spec(run_name="test", repo_id="test")
        assert render_run_spec_diff(old, new) is None


class TestGetSSHKey:
    def get_ssh_key(
        self, ssh_identity_file: Optional[Path]
    ) -> tuple[Optional[str], Optional[Path]]:
        configurator_args = argparse.Namespace(ssh_identity_file=ssh_identity_file)
        return ServiceConfigurator(api_client=Mock()).get_ssh_key(configurator_args)

    def test_returns_none_if_not_specified(self):
        assert self.get_ssh_key(None) == (None, None)

    def test_uses_public_key_file(self, tmp_path: Path):
        private_key_path = tmp_path / "id_ed25519"
        private_key_path.write_text(PRIVATE_KEY)
        (tmp_path / "id_ed25519.pub").write_text(PUBLIC_KEY)

        assert self.get_ssh_key(private_key_path) == (PUBLIC_KEY, private_key_path)

    def test_generates_public_key(self, tmp_path: Path):
        private_key_path = tmp_path / "id_ed25519"
        private_key_path.write_text(PRIVATE_KEY)

        assert self.get_ssh_key(private_key_path) == (PUBLIC_KEY_NO_COMMENT, private_key_path)

    def test_raises_if_public_key_given(self, tmp_path: Path):
        public_key_path = tmp_path / "id_ed25519.pub"
        public_key_path.write_text(PUBLIC_KEY)

        with pytest.raises(CLIError, match="Expected a private key"):
            self.get_ssh_key(public_key_path)

    def test_raises_if_key_does_not_exist(self, tmp_path: Path):
        with pytest.raises(CLIError, match="Unable to read the SSH key"):
            self.get_ssh_key(tmp_path / "id_ed25519")

    def test_raises_if_key_type_is_not_supported(self, tmp_path: Path):
        key_path = tmp_path / "id_ed25519"
        key_path.write_text("garbage")

        with pytest.raises(CLIError, match="Unsupported or invalid SSH key"):
            self.get_ssh_key(key_path)
