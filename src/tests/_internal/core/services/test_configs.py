import io
import sys
from pathlib import Path

import pytest

from dstack._internal.core.services import configs
from dstack._internal.core.services.configs import ConfigManager, update_default_project


class TestUpdateDefaultProject:
    @pytest.fixture
    def dstack_dir(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.setattr(configs, "get_dstack_dir", lambda: tmp_path)
        monkeypatch.setattr(sys, "stdin", io.StringIO(""))
        return tmp_path

    def test_keeps_existing_project_without_prompt_if_stdin_is_not_a_tty(self, dstack_dir: Path):
        _configure_project(dstack_dir, url="http://other:3000", token="other-token")

        update_default_project(
            "main", url="http://localhost:3000", token="token", yes=False, no=False
        )

        project = ConfigManager(dstack_dir).get_project_config("main")
        assert project is not None
        assert project.url == "http://other:3000"

    def test_configures_project_if_none_exists_and_stdin_is_not_a_tty(self, dstack_dir: Path):
        update_default_project(
            "main", url="http://localhost:3000", token="token", yes=False, no=False
        )

        project = ConfigManager(dstack_dir).get_project_config()
        assert project is not None
        assert project.url == "http://localhost:3000"


def _configure_project(dstack_dir: Path, url: str, token: str) -> None:
    manager = ConfigManager(dstack_dir)
    manager.configure_project(name="main", url=url, token=token, default=True)
    manager.save()
