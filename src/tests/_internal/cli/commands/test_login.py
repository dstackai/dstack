from pathlib import Path
from types import SimpleNamespace
from typing import Optional
from unittest.mock import patch

from pytest import CaptureFixture

from dstack._internal.core.services.configs import ConfigManager
from tests._internal.cli.common import run_dstack_cli

_URL = "http://127.0.0.1:31313"


class TestLogin:
    def test_login_no_projects(self, capsys: CaptureFixture, tmp_path: Path):
        exit_code = _run_login(tmp_path, project_names=[])

        assert exit_code == 0
        assert "No projects configured." in _get_output(capsys)

    def test_login_configures_projects(self, capsys: CaptureFixture, tmp_path: Path):
        exit_code = _run_login(tmp_path, project_names=["project1", "project2"])

        assert exit_code == 0
        config_manager = _get_config_manager(tmp_path)
        assert [(p.name, p.url, p.token) for p in config_manager.list_project_configs()] == [
            ("project1", _URL, "user-token"),
            ("project2", _URL, "user-token"),
        ]
        assert _get_default_project_name(tmp_path) == "project1"
        output = _get_output(capsys)
        assert "Added project1, project2 projects" in output
        assert "Set project1 project as default" in output

    def test_login_configures_projects_yes_sets_first_project_default(
        self, capsys: CaptureFixture, tmp_path: Path
    ):
        _configure_existing_projects(tmp_path, default="project2")

        exit_code = _run_login(tmp_path, project_names=["project1", "project2"], args=["--yes"])

        assert exit_code == 0
        assert _get_default_project_name(tmp_path) == "project1"
        assert "Set project1 project as default" in _get_output(capsys)

    def test_login_configures_projects_no_does_not_change_default(
        self, capsys: CaptureFixture, tmp_path: Path
    ):
        _configure_existing_projects(tmp_path, default="project2")

        exit_code = _run_login(tmp_path, project_names=["project1", "project2"], args=["--no"])

        assert exit_code == 0
        assert _get_default_project_name(tmp_path) == "project2"
        assert "as default" not in _get_output(capsys)

    def test_login_single_project_auto_default(self, capsys: CaptureFixture, tmp_path: Path):
        exit_code = _run_login(tmp_path, project_names=["project1"])

        assert exit_code == 0
        assert _get_default_project_name(tmp_path) == "project1"
        output = _get_output(capsys)
        assert "Added project1 project" in output
        assert "Set project1 project as default" in output

    def test_login_interactive_prompts_for_default_project(
        self, capsys: CaptureFixture, tmp_path: Path
    ):
        with patch(
            "dstack._internal.cli.commands.login.select_default_project",
            side_effect=lambda project_configs, default_project: project_configs[1],
        ) as select_default_project_mock:
            exit_code = _run_login(
                tmp_path, project_names=["project1", "project2"], interactive=True
            )

        assert exit_code == 0
        select_default_project_mock.assert_called_once()
        assert _get_default_project_name(tmp_path) == "project2"


def _run_login(
    tmp_path: Path,
    project_names: list[str],
    args: Optional[list[str]] = None,
    interactive: bool = False,
) -> int:
    with (
        patch("dstack._internal.cli.commands.login.webbrowser") as webbrowser_mock,
        patch("dstack._internal.cli.commands.login.APIClient") as api_client_mock,
        patch("dstack._internal.cli.commands.login._LoginServer") as login_server_mock,
        patch("dstack._internal.cli.commands.login._normalize_url_or_error", return_value=_URL),
        patch("dstack._internal.cli.commands.login.is_project_menu_supported", interactive),
    ):
        webbrowser_mock.open.return_value = True
        api_client = api_client_mock.return_value
        api_client.base_url = _URL
        api_client.auth.list_providers.return_value = [
            SimpleNamespace(name="github", enabled=True)
        ]
        api_client.auth.authorize.return_value = SimpleNamespace(
            authorization_url="http://auth_url"
        )
        api_client.projects.list.return_value = [
            SimpleNamespace(project_name=name) for name in project_names
        ]
        login_server_mock.return_value.get_logged_in_user.return_value = SimpleNamespace(
            username="me", creds=SimpleNamespace(token="user-token")
        )
        return run_dstack_cli(
            ["login", "--url", _URL, "--provider", "github", *(args or [])],
            home_dir=tmp_path,
        )


def _configure_existing_projects(tmp_path: Path, default: str):
    config_manager = _get_config_manager(tmp_path)
    for name in ["project1", "project2"]:
        config_manager.configure_project(
            name=name, url=_URL, token="old-token", default=name == default
        )
    config_manager.save()


def _get_config_manager(tmp_path: Path) -> ConfigManager:
    return ConfigManager(tmp_path / ".dstack")


def _get_default_project_name(tmp_path: Path) -> Optional[str]:
    project_config = _get_config_manager(tmp_path).get_project_config()
    return project_config.name if project_config is not None else None


def _get_output(capsys: CaptureFixture) -> str:
    return " ".join(capsys.readouterr().out.split())
