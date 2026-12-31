import datetime
import uuid
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dstack._internal.cli.commands import fleet as fleet_command
from dstack._internal.core.errors import URLNotFoundError
from dstack._internal.core.models.instances import Instance, InstanceStatus
from tests._internal.cli.common import plain_console, run_dstack_cli


@pytest.fixture
def fleets_client() -> Iterator[MagicMock]:
    """The fleets API client of a server with `my-fleet`: instance 0 is idle, 1 and 2 are busy."""
    with (
        patch("dstack.api.Client.from_config") as from_config,
        patch("dstack._internal.cli.main.get_ssh_client_info"),
    ):
        api = from_config.return_value
        api.project = "main"
        fleet = api.client.fleets.get.return_value
        fleet.name = "my-fleet"
        fleet.instances = [
            Instance(
                id=uuid.uuid4(),
                project_name="main",
                name=f"my-fleet-{num}",
                instance_num=num,
                status=status,
                created=datetime.datetime(2026, 12, 29, tzinfo=datetime.timezone.utc),
            )
            for num, status in enumerate(
                [InstanceStatus.IDLE, InstanceStatus.BUSY, InstanceStatus.BUSY]
            )
        ]
        yield api.client.fleets


class TestFleetDrain:
    @pytest.mark.parametrize(
        ("args", "question", "instance_nums", "output"),
        [
            pytest.param(["-i", "0"], None, [0], ["Instance 0 is drained"], id="idle"),
            pytest.param(
                ["-i", "1"],
                "Instance 1 is busy. Its jobs will be interrupted. Continue?",
                [1],
                ["Instance 1 is draining"],
                id="busy",
            ),
            pytest.param(
                [],
                "Instances 1, 2 are busy. Their jobs will be interrupted. Continue?",
                [0, 1, 2],
                ["Instances 1, 2 are draining", "Instance 0 is drained"],
                id="whole-fleet",
            ),
            pytest.param(["-i", "1", "-y"], None, [1], ["Instance 1 is draining"], id="yes"),
        ],
    )
    def test_drains(
        self,
        fleets_client: MagicMock,
        tmp_path: Path,
        args: list[str],
        question: str | None,
        instance_nums: list[int],
        output: list[str],
    ):
        stream = StringIO()
        with (
            patch.object(fleet_command, "console", plain_console(stream)),
            patch.object(fleet_command, "confirm_ask", return_value=True) as confirm_ask,
        ):
            exit_code = run_dstack_cli(["fleet", "drain", "my-fleet", *args], home_dir=tmp_path)
        assert exit_code == 0
        questions = [
            c.args[0].replace("[code]", "").replace("[/]", "") for c in confirm_ask.mock_calls
        ]
        assert questions == ([question] if question else [])
        fleets_client.drain_instances.assert_called_once_with(
            project_name="main", name="my-fleet", instance_nums=instance_nums
        )
        assert stream.getvalue().splitlines() == output

    def test_does_not_drain_if_not_confirmed(self, fleets_client: MagicMock, tmp_path: Path):
        with patch.object(fleet_command, "confirm_ask", return_value=False):
            run_dstack_cli(["fleet", "drain", "my-fleet"], home_dir=tmp_path)
        fleets_client.drain_instances.assert_not_called()

    @pytest.mark.parametrize("action", ["drain", "resume"])
    def test_older_server(
        self,
        fleets_client: MagicMock,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
        action: str,
    ):
        fleets_client.drain_instances.side_effect = URLNotFoundError("no such route")
        fleets_client.resume_instances.side_effect = URLNotFoundError("no such route")
        exit_code = run_dstack_cli(["fleet", action, "my-fleet", "-i", "0"], home_dir=tmp_path)
        assert exit_code == 1
        assert "This dstack server does not support draining instances." in capsys.readouterr().err
