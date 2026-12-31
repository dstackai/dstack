import argparse
import uuid
from collections.abc import Iterator
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from dstack._internal.cli.commands import export as export_command
from dstack._internal.cli.commands.export import _price
from dstack._internal.core.errors import ClientError, MethodNotAllowedError, URLNotFoundError
from dstack._internal.core.models.exports import (
    Export,
    ExportedFleet,
    ExportedFleetPolicy,
    ExportedModel,
    ExportedModelPolicy,
    ExportedModelPolicyListItem,
    ExportedModelPrices,
    ExportedModelQuotas,
    ListExportsResponse,
)
from tests._internal.cli.common import plain_console, run_dstack_cli

_EXPORT = Export(
    id=uuid.uuid4(),
    name="importer-models",
    imports=[],
    exported_fleets=[],
    exported_models=[ExportedModel(name="Qwen/Qwen3.8-Flash-Next")],
)
_POLICY_SET_ARGS = ["export", "policy", "set", "importer-models"]
_MODEL_ARGS = ["--model", "Qwen/Qwen3.8-Flash-Next"]


@pytest.fixture(autouse=True)
def mock_ssh_client_info():
    # Keeps every CLI invocation in this module off the real ssh binary.
    with patch("dstack._internal.cli.main.get_ssh_client_info"):
        yield


@pytest.fixture
def exports_client() -> Iterator[MagicMock]:
    """The exports API client of a server that has `_EXPORT` and no policy for its model."""
    with patch("dstack.api.Client.from_config") as from_config:
        api = from_config.return_value
        api.project = "exporter-proj"
        exports_client = api.client.exports
        exports_client.list_exports.return_value = ListExportsResponse(exports=[_EXPORT])
        exports_client.list_policies.return_value = []
        # The server returns the policy that it has stored.
        exports_client.set_policy.side_effect = lambda **kwargs: kwargs["policy"]
        yield exports_client


class TestExportPolicySet:
    def test_sets_policy_and_prints_it(self, exports_client: MagicMock, tmp_path: Path):
        output = StringIO()
        with patch.object(export_command, "console", plain_console(output)):
            exit_code = run_dstack_cli(
                [
                    *_POLICY_SET_ARGS,
                    *_MODEL_ARGS,
                    *["--price-input", "0.15"],
                    *["--price-cached-input", "0.03"],
                    *["--price-output", "0.45"],
                    *["--requests-per-minute", "600"],
                    *["--tokens-per-minute", "1000000"],
                    *["--tokens-per-day", "50000000"],
                ],
                home_dir=tmp_path,
            )

        assert exit_code == 0
        exports_client.set_policy.assert_called_once_with(
            project_name="exporter-proj",
            export_name="importer-models",
            model_name="Qwen/Qwen3.8-Flash-Next",
            policy=ExportedModelPolicy(
                prices=ExportedModelPrices(input=1500, cached_input=300, output=4500),
                quotas=ExportedModelQuotas(
                    requests_per_minute=600, tokens_per_minute=1_000_000, tokens_per_day=50_000_000
                ),
            ),
        )
        assert [line.rstrip() for line in output.getvalue().splitlines()] == [
            " EXPORT           MODEL                    PRICES            QUOTAS",
            " importer-models  Qwen/Qwen3.8-Flash-Next  0.15, 0.03, 0.45  600 req/min, 1M tokens/min, 50M tokens/day",
            "",
        ]

    def test_prints_policy_without_prices_and_with_quotas_that_are_not_round(
        self, exports_client: MagicMock, tmp_path: Path
    ):
        output = StringIO()
        with patch.object(export_command, "console", plain_console(output)):
            exit_code = run_dstack_cli(
                [
                    *_POLICY_SET_ARGS,
                    *_MODEL_ARGS,
                    *["--requests-per-minute", "1500"],
                    *["--tokens-per-hour", "16000000"],
                    *["--tokens-per-day", "1234567"],
                ],
                home_dir=tmp_path,
            )

        assert exit_code == 0
        assert [line.rstrip() for line in output.getvalue().splitlines()] == [
            " EXPORT           MODEL                    PRICES  QUOTAS",
            " importer-models  Qwen/Qwen3.8-Flash-Next  -       1.5K req/min, 16M tokens/hour, 1.234567M tokens/day",
            "",
        ]

    def test_changes_quota_and_keeps_prices(self, exports_client: MagicMock, tmp_path: Path):
        prices = ExportedModelPrices(input=1500, cached_input=300, output=4500)
        exports_client.list_policies.return_value = [
            ExportedModelPolicyListItem(
                export_id=uuid.uuid4(),
                model_name="Qwen/Qwen3.8-Flash-Next",
                policy=ExportedModelPolicy(
                    prices=ExportedModelPrices(input=1, cached_input=1, output=1)
                ),
            ),
            ExportedModelPolicyListItem(
                export_id=_EXPORT.id,
                model_name="Qwen/Qwen3.8-Flash-Next",
                policy=ExportedModelPolicy(
                    prices=prices,
                    quotas=ExportedModelQuotas(requests_per_minute=600, tokens_per_day=1_000_000),
                ),
            ),
        ]

        exit_code = run_dstack_cli(
            [*_POLICY_SET_ARGS, *_MODEL_ARGS, "--tokens-per-day", "50000000"], home_dir=tmp_path
        )

        assert exit_code == 0
        assert exports_client.set_policy.call_args.kwargs["policy"] == ExportedModelPolicy(
            prices=prices,
            quotas=ExportedModelQuotas(requests_per_minute=600, tokens_per_day=50_000_000),
        )

    def test_changes_one_price_if_model_has_prices(
        self, exports_client: MagicMock, tmp_path: Path
    ):
        exports_client.list_policies.return_value = [
            ExportedModelPolicyListItem(
                export_id=_EXPORT.id,
                model_name="Qwen/Qwen3.8-Flash-Next",
                policy=ExportedModelPolicy(
                    prices=ExportedModelPrices(input=1500, cached_input=300, output=4500)
                ),
            )
        ]

        exit_code = run_dstack_cli(
            [*_POLICY_SET_ARGS, *_MODEL_ARGS, "--price-output", "0.6"], home_dir=tmp_path
        )

        assert exit_code == 0
        assert exports_client.set_policy.call_args.kwargs["policy"] == ExportedModelPolicy(
            prices=ExportedModelPrices(input=1500, cached_input=300, output=6000)
        )

    def test_requires_all_prices_if_model_has_no_prices(
        self, exports_client: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture
    ):
        exit_code = run_dstack_cli(
            [*_POLICY_SET_ARGS, *_MODEL_ARGS, "--price-input", "0.15", "--price-output", "0.45"],
            home_dir=tmp_path,
        )

        assert exit_code == 1
        assert " ".join(capsys.readouterr().err.split()) == (
            "Model 'Qwen/Qwen3.8-Flash-Next' has no prices in export 'importer-models' yet."
            " Specify --price-input, --price-cached-input and --price-output together:"
            " tokens without a price would be free."
        )
        exports_client.set_policy.assert_not_called()

    @pytest.mark.parametrize("error", [URLNotFoundError, MethodNotAllowedError])
    def test_reports_server_without_export_policies(
        self,
        exports_client: MagicMock,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
        error: type[ClientError],
    ):
        # A server with the UI responds with 405 to a POST on a path that it does not have.
        exports_client.list_policies.side_effect = error("no such route")

        exit_code = run_dstack_cli(
            [*_POLICY_SET_ARGS, *_MODEL_ARGS, "--tokens-per-day", "50000000"], home_dir=tmp_path
        )

        assert exit_code == 1
        assert " ".join(capsys.readouterr().err.split()) == (
            "This dstack server does not support export policies."
            " Export policies are available in dstack Sky and dstack Factory."
        )
        exports_client.set_policy.assert_not_called()


class TestExportPolicySetFleet:
    def test_sets_policy_and_prints_it(self, exports_client: MagicMock, tmp_path: Path):
        policy = ExportedFleetPolicy(marketplace=True, spot=True)
        exports_client.set_fleet_policy.return_value = policy
        output = StringIO()
        with patch.object(export_command, "console", plain_console(output)):
            exit_code = run_dstack_cli(
                [*_POLICY_SET_ARGS, "--fleet", "my-fleet", "--marketplace", "--spot"],
                home_dir=tmp_path,
            )

        assert exit_code == 0
        exports_client.set_fleet_policy.assert_called_once_with(
            project_name="exporter-proj",
            export_name="importer-models",
            fleet_name="my-fleet",
            policy=policy,
        )
        assert [line.rstrip() for line in output.getvalue().splitlines()] == [
            " EXPORT           FLEET     MARKETPLACE  SPOT",
            " importer-models  my-fleet  ✓            ✓",
            "",
        ]

    def test_keeps_spot(self, exports_client: MagicMock, tmp_path: Path):
        policy = ExportedFleetPolicy(marketplace=True, spot=True)
        fleet = ExportedFleet(id=uuid.uuid4(), name="my-fleet", policy=policy)
        exports_client.list_exports.return_value = ListExportsResponse(
            exports=[_EXPORT.model_copy(update={"exported_fleets": [fleet]})]
        )
        exports_client.set_fleet_policy.return_value = policy

        exit_code = run_dstack_cli(
            [*_POLICY_SET_ARGS, "--fleet", "my-fleet", "--marketplace"], home_dir=tmp_path
        )

        assert exit_code == 0
        assert exports_client.set_fleet_policy.call_args.kwargs["policy"] == policy

    @pytest.mark.parametrize(
        ("args", "error"),
        [
            pytest.param(
                ["--fleet", "my-fleet"], "--fleet requires --marketplace", id="no-marketplace"
            ),
            pytest.param(
                ["--fleet", "my-fleet", "--marketplace", "--price-input", "0.15"],
                "Prices and quotas can only be set with --model",
                id="price",
            ),
            pytest.param(
                [*_MODEL_ARGS, "--spot", "--tokens-per-day", "50000000"],
                "--marketplace and --spot can only be set with --fleet",
                id="spot-model",
            ),
        ],
    )
    def test_rejects_options_of_other_policy(
        self,
        exports_client: MagicMock,
        tmp_path: Path,
        capsys: pytest.CaptureFixture,
        args: list[str],
        error: str,
    ):
        exit_code = run_dstack_cli([*_POLICY_SET_ARGS, *args], home_dir=tmp_path)

        assert exit_code == 1
        assert capsys.readouterr().err.strip() == error
        exports_client.set_fleet_policy.assert_not_called()
        exports_client.set_policy.assert_not_called()

    def test_reports_server_without_export_policies(
        self, exports_client: MagicMock, tmp_path: Path, capsys: pytest.CaptureFixture
    ):
        exports_client.set_fleet_policy.side_effect = MethodNotAllowedError("no such route")

        exit_code = run_dstack_cli(
            [*_POLICY_SET_ARGS, "--fleet", "my-fleet", "--marketplace"], home_dir=tmp_path
        )

        assert exit_code == 1
        assert "does not support export policies for fleets" in capsys.readouterr().err


class TestPrice:
    @pytest.mark.parametrize(
        ("value", "price"),
        [
            ("0.15", 1500),
            ("0.03", 300),
            ("0.0001", 1),
            ("1.50", 15_000),
            ("0", 0),
            ("10000", 100_000_000),
        ],
    )
    def test_converts_usd_per_million_tokens_exactly(self, value: str, price: int):
        assert _price(value) == price

    @pytest.mark.parametrize(
        ("value", "error"),
        [
            ("0.00001", "more than 4 decimal places"),
            # Not rounded to 0.15
            ("0.1500000000000000000000000000000001", "more than 4 decimal places"),
            ("10000.0001", "from 0 to 10000 USD per million tokens"),
            ("-0.15", "from 0 to 10000 USD per million tokens"),
            ("nan", "from 0 to 10000 USD per million tokens"),
            ("free", "not a number"),
        ],
    )
    def test_rejects_price(self, value: str, error: str):
        with pytest.raises(argparse.ArgumentTypeError, match=error):
            _price(value)
