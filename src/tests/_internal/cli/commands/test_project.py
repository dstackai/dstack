from pathlib import Path
from unittest.mock import patch

import yaml

from tests._internal.cli.common import run_dstack_cli


class TestProjectAdd:
    def test_adds_project(self, tmp_path: Path):
        cli_config_path = tmp_path / ".dstack" / "config.yml"
        with patch("dstack.api.server.APIClient"):
            exit_code = run_dstack_cli(
                [
                    "project",
                    "add",
                    "--name",
                    "project",
                    "--url",
                    "http://127.0.0.1:31313",
                    "--token",
                    "token",
                    "-y",
                ],
                home_dir=tmp_path,
            )
        assert exit_code == 0
        assert yaml.safe_load(cli_config_path.read_text()) == {
            "projects": [
                {
                    "default": True,
                    "name": "project",
                    "token": "token",
                    "url": "http://127.0.0.1:31313",
                }
            ],
        }
