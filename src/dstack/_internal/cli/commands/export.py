import argparse
from decimal import Decimal, InvalidOperation
from typing import Optional

from rich.table import Table

from dstack._internal.cli.commands import APIBaseCommand
from dstack._internal.cli.services.completion import ExportNameCompleter, set_completer
from dstack._internal.cli.utils.common import add_row_from_dict, confirm_ask, console, warn
from dstack._internal.cli.utils.fleet import format_exported_fleet
from dstack._internal.core.errors import CLIError, MethodNotAllowedError, URLNotFoundError
from dstack._internal.core.models.exports import (
    MAX_EXPORTED_MODEL_PRICE,
    Export,
    ExportedFleetPolicy,
    ExportedModelPolicy,
    ExportedModelPrices,
    ExportedModelQuotas,
)

_POLICIES_NOT_SUPPORTED_ERROR = (
    "This dstack server does not support export policies."
    " Export policies are available in dstack Sky and dstack Factory."
)
_FLEET_POLICIES_NOT_SUPPORTED_ERROR = (
    "This dstack server does not support export policies for fleets."
)

# The CLI takes and shows prices in USD per million tokens.
# The API has them as integers in 1/10,000 USD per million tokens.
_PRICE_SCALE = 10_000


class ExportCommand(APIBaseCommand):
    NAME = "export"
    DESCRIPTION = "Manage exports"

    def _register(self):
        super()._register()
        self._parser.set_defaults(subfunc=self._list)
        subparsers = self._parser.add_subparsers(dest="action")

        list_parser = subparsers.add_parser(
            "list", help="List exports", formatter_class=self._parser.formatter_class
        )
        list_parser.set_defaults(subfunc=self._list)

        create_parser = subparsers.add_parser(
            "create", help="Create an export", formatter_class=self._parser.formatter_class
        )
        create_parser.add_argument(
            "name",
            help="The name of the export",
        )
        create_parser.add_argument(
            "--importer",
            action="append",
            dest="importers",
            help="Importer project name (can be specified multiple times)",
            default=[],
        )
        create_parser.add_argument(
            "--fleet",
            action="append",
            dest="fleets",
            help="Fleet name to export (can be specified multiple times)",
            default=[],
        )
        create_parser.add_argument(
            "--gateway",
            action="append",
            dest="gateways",
            help="Gateway name to export (can be specified multiple times)",
            default=[],
        )
        create_parser.add_argument(
            "--model",
            action="append",
            dest="models",
            help="Model name to export (can be specified multiple times)",
            default=[],
        )
        create_parser.add_argument(
            "--global",
            dest="is_global",
            action="store_true",
            help="Make this export global (automatically imported into all projects)",
            default=False,
        )
        create_parser.set_defaults(subfunc=self._create)

        update_parser = subparsers.add_parser(
            "update", help="Update an export", formatter_class=self._parser.formatter_class
        )
        set_completer(
            update_parser.add_argument(
                "name",
                help="The name of the export",
            ),
            ExportNameCompleter(),
        )
        update_parser.add_argument(
            "--add-importer",
            action="append",
            dest="add_importers",
            help="Importer project name to add (can be specified multiple times)",
            default=[],
        )
        update_parser.add_argument(
            "--remove-importer",
            action="append",
            dest="remove_importers",
            help="Importer project name to remove (can be specified multiple times)",
            default=[],
        )
        update_parser.add_argument(
            "--add-fleet",
            action="append",
            dest="add_fleets",
            help="Fleet name to add (can be specified multiple times)",
            default=[],
        )
        update_parser.add_argument(
            "--remove-fleet",
            action="append",
            dest="remove_fleets",
            help="Fleet name to remove (can be specified multiple times)",
            default=[],
        )
        update_parser.add_argument(
            "--add-gateway",
            action="append",
            dest="add_gateways",
            help="Gateway name to add (can be specified multiple times)",
            default=[],
        )
        update_parser.add_argument(
            "--remove-gateway",
            action="append",
            dest="remove_gateways",
            help="Gateway name to remove (can be specified multiple times)",
            default=[],
        )
        update_parser.add_argument(
            "--add-model",
            action="append",
            dest="add_models",
            help="Model name to add (can be specified multiple times)",
            default=[],
        )
        update_parser.add_argument(
            "--remove-model",
            action="append",
            dest="remove_models",
            help="Model name to remove (can be specified multiple times)",
            default=[],
        )
        global_group = update_parser.add_mutually_exclusive_group()
        global_group.add_argument(
            "--set-global",
            dest="set_global",
            action="store_true",
            help="Make this export global (automatically imported into all projects)",
            default=False,
        )
        global_group.add_argument(
            "--unset-global",
            dest="unset_global",
            action="store_true",
            help="Remove the global flag from this export",
            default=False,
        )
        update_parser.set_defaults(subfunc=self._update)

        delete_parser = subparsers.add_parser(
            "delete", help="Delete an export", formatter_class=self._parser.formatter_class
        )
        set_completer(
            delete_parser.add_argument(
                "name",
                help="The name of the export",
            ),
            ExportNameCompleter(),
        )
        delete_parser.add_argument(
            "-y", "--yes", help="Don't ask for confirmation", action="store_true"
        )
        delete_parser.set_defaults(subfunc=self._delete)

        policy_parser = subparsers.add_parser(
            "policy", help="Manage export policies", formatter_class=self._parser.formatter_class
        )
        policy_subparsers = policy_parser.add_subparsers(
            dest="policy_action", metavar="ACTION", required=True
        )

        policy_set_parser = policy_subparsers.add_parser(
            "set",
            help="Set the policy of an exported model or fleet",
            formatter_class=self._parser.formatter_class,
        )
        set_completer(
            policy_set_parser.add_argument(
                "name",
                help="The name of the export",
            ),
            ExportNameCompleter(),
        )
        policy_target_group = policy_set_parser.add_mutually_exclusive_group(required=True)
        policy_target_group.add_argument(
            "--model",
            help="The name of the exported model",
        )
        policy_target_group.add_argument(
            "--fleet",
            help="The name of the exported SSH fleet",
        )
        policy_model_group = policy_set_parser.add_argument_group("Model Options")
        policy_model_group.add_argument(
            "--price-input",
            type=_price,
            metavar="PRICE",
            help="The price of input tokens that are not cached, in USD per million tokens",
        )
        policy_model_group.add_argument(
            "--price-cached-input",
            type=_price,
            metavar="PRICE",
            help="The price of cached input tokens, in USD per million tokens",
        )
        policy_model_group.add_argument(
            "--price-output",
            type=_price,
            metavar="PRICE",
            help="The price of output tokens, in USD per million tokens",
        )
        policy_model_group.add_argument(
            "--requests-per-minute",
            type=_quota,
            metavar="N",
            help="The quota of requests per minute, per importer project",
        )
        policy_model_group.add_argument(
            "--tokens-per-minute",
            type=_quota,
            metavar="N",
            help=(
                "The quota of input and output tokens per minute, per importer project."
                " Cached input tokens are not counted"
            ),
        )
        policy_model_group.add_argument(
            "--tokens-per-hour",
            type=_quota,
            metavar="N",
            help=(
                "The quota of input and output tokens per clock hour, per importer project."
                " Cached input tokens are not counted"
            ),
        )
        policy_model_group.add_argument(
            "--tokens-per-day",
            type=_quota,
            metavar="N",
            help=(
                "The quota of input and output tokens per UTC day, per importer project."
                " Cached input tokens are not counted"
            ),
        )
        policy_fleet_group = policy_set_parser.add_argument_group("Fleet Options")
        policy_fleet_group.add_argument(
            "--marketplace",
            action="store_true",
            help=(
                "Let the marketplace use the fleet's idle instances. The tokens are metered, and you"
                " are paid for the used compute per agreement with the importer project's owner"
            ),
        )
        policy_fleet_group.add_argument(
            "--spot",
            action="store_true",
            help=(
                "Let your project's runs interrupt importers' jobs, and show the instances"
                " to importers as spot. Requires --marketplace"
            ),
        )
        policy_set_parser.set_defaults(subfunc=self._set_policy)

    def _command(self, args: argparse.Namespace):
        super()._command(args)
        args.subfunc(args)

    def _list(self, args: argparse.Namespace):
        response = self.api.client.exports.list_exports(self.api.project)
        for warning in response.warnings:
            warn(warning)
        print_exports_table(response.exports)

    def _create(self, args: argparse.Namespace):
        with console.status("Creating export..."):
            export = self.api.client.exports.create(
                project_name=self.api.project,
                name=args.name,
                is_global=args.is_global,
                importer_projects=args.importers,
                exported_fleets=args.fleets,
                exported_gateways=args.gateways,
                exported_models=args.models,
            )
        print_exports_table([export])

    def _update(self, args: argparse.Namespace):
        with console.status("Updating export..."):
            export = self.api.client.exports.update(
                project_name=self.api.project,
                name=args.name,
                set_global=args.set_global,
                unset_global=args.unset_global,
                add_importer_projects=args.add_importers,
                remove_importer_projects=args.remove_importers,
                add_exported_fleets=args.add_fleets,
                remove_exported_fleets=args.remove_fleets,
                add_exported_gateways=args.add_gateways,
                remove_exported_gateways=args.remove_gateways,
                add_exported_models=args.add_models,
                remove_exported_models=args.remove_models,
            )
        print_exports_table([export])

    def _delete(self, args: argparse.Namespace):
        if not args.yes and not confirm_ask(f"Delete the export [code]{args.name}[/]?"):
            console.print("\nExiting...")
            return

        with console.status("Deleting export..."):
            self.api.client.exports.delete(project_name=self.api.project, name=args.name)

        console.print(f"Export [code]{args.name}[/] deleted")

    def _set_policy(self, args: argparse.Namespace):
        has_prices_or_quotas = any(
            value is not None
            for value in (
                args.price_input,
                args.price_cached_input,
                args.price_output,
                args.requests_per_minute,
                args.tokens_per_minute,
                args.tokens_per_hour,
                args.tokens_per_day,
            )
        )
        if args.fleet is not None:
            if not args.marketplace:
                raise CLIError("--fleet requires --marketplace")
            if has_prices_or_quotas:
                raise CLIError("Prices and quotas can only be set with --model")
            self._set_fleet_policy(args)
        else:
            if args.marketplace or args.spot:
                raise CLIError("--marketplace and --spot can only be set with --fleet")
            if not has_prices_or_quotas:
                raise CLIError("No prices or quotas specified")
            self._set_model_policy(args)

    def _set_fleet_policy(self, args: argparse.Namespace):
        with console.status("Setting export policy..."):
            exports = self.api.client.exports.list_exports(self.api.project).exports
            policy = next(
                (
                    fleet.policy
                    for export in exports
                    for fleet in export.exported_fleets
                    if export.name == args.name and fleet.name == args.fleet
                ),
                None,
            )
            # The API sets the whole policy, so what is not given is taken from the current one.
            spot = args.spot or (policy is not None and policy.spot)
            try:
                policy = self.api.client.exports.set_fleet_policy(
                    project_name=self.api.project,
                    export_name=args.name,
                    fleet_name=args.fleet,
                    policy=ExportedFleetPolicy(marketplace=args.marketplace, spot=spot),
                )
            except (URLNotFoundError, MethodNotAllowedError):
                raise CLIError(_FLEET_POLICIES_NOT_SUPPORTED_ERROR)
        print_export_fleet_policy_table(args.name, args.fleet, policy)

    def _set_model_policy(self, args: argparse.Namespace):
        with console.status("Setting export policy..."):
            try:
                policies = self.api.client.exports.list_policies(self.api.project)
            except (URLNotFoundError, MethodNotAllowedError):
                raise CLIError(_POLICIES_NOT_SUPPORTED_ERROR)
            exports = self.api.client.exports.list_exports(self.api.project).exports
            export = next((export for export in exports if export.name == args.name), None)
            if export is None:
                raise CLIError(f"Export {args.name!r} not found in project {self.api.project!r}")
            if all(model.name != args.model for model in export.exported_models):
                raise CLIError(f"Model {args.model!r} is not exported by export {args.name!r}")
            policy = next(
                (
                    item.policy
                    for item in policies
                    if item.export_id == export.id and item.model_name == args.model
                ),
                None,
            )
            # The API sets the whole policy, so what is not given is taken from the current one.
            policy = self.api.client.exports.set_policy(
                project_name=self.api.project,
                export_name=args.name,
                model_name=args.model,
                policy=_update_policy(policy or ExportedModelPolicy(), args),
            )
        print_export_policy_table(args.name, args.model, policy)


def _price(value: str) -> int:
    """Converts a price in USD per million tokens to the integer that the API takes."""
    try:
        price = Decimal(value)
    except InvalidOperation:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number")
    max_price = Decimal(MAX_EXPORTED_MODEL_PRICE) / _PRICE_SCALE
    if not price.is_finite() or not 0 <= price <= max_price:
        raise argparse.ArgumentTypeError(
            f"{value!r} is out of range: a price is from 0 to {max_price} USD per million tokens"
        )
    # A price with more decimal places than the API has is refused, not rounded.
    exact_price = price.quantize(Decimal(1) / _PRICE_SCALE)
    if price != exact_price:
        raise argparse.ArgumentTypeError(f"{value!r} has more than 4 decimal places")
    return int(exact_price * _PRICE_SCALE)


def _quota(value: str) -> int:
    try:
        quota = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not a whole number")
    if quota < 1:
        raise argparse.ArgumentTypeError(f"{value!r} is out of range: a quota is at least 1")
    return quota


def _update_policy(policy: ExportedModelPolicy, args: argparse.Namespace) -> ExportedModelPolicy:
    """Returns `policy` with the prices and quotas given in `args` changed."""
    prices = policy.prices
    new_prices = (args.price_input, args.price_cached_input, args.price_output)
    if prices is not None:
        prices = prices.model_copy()
        if args.price_input is not None:
            prices.input = args.price_input
        if args.price_cached_input is not None:
            prices.cached_input = args.price_cached_input
        if args.price_output is not None:
            prices.output = args.price_output
    elif any(price is not None for price in new_prices):
        if any(price is None for price in new_prices):
            raise CLIError(
                f"Model {args.model!r} has no prices in export {args.name!r} yet."
                " Specify --price-input, --price-cached-input and --price-output together:"
                " tokens without a price would be free."
            )
        prices = ExportedModelPrices(
            input=args.price_input,
            cached_input=args.price_cached_input,
            output=args.price_output,
        )
    quotas = policy.quotas.model_copy()
    if args.requests_per_minute is not None:
        quotas.requests_per_minute = args.requests_per_minute
    if args.tokens_per_minute is not None:
        quotas.tokens_per_minute = args.tokens_per_minute
    if args.tokens_per_hour is not None:
        quotas.tokens_per_hour = args.tokens_per_hour
    if args.tokens_per_day is not None:
        quotas.tokens_per_day = args.tokens_per_day
    return ExportedModelPolicy(prices=prices, quotas=quotas)


def print_export_policy_table(export_name: str, model_name: str, policy: ExportedModelPolicy):
    table = Table(box=None)
    table.add_column("EXPORT", no_wrap=True)
    table.add_column("MODEL")
    table.add_column("PRICES")
    table.add_column("QUOTAS")
    row = {
        "EXPORT": export_name,
        "MODEL": model_name,
        "PRICES": _format_prices(policy.prices),
        "QUOTAS": _format_quotas(policy.quotas),
    }
    add_row_from_dict(table, row)

    console.print(table)
    console.print()


def print_export_fleet_policy_table(
    export_name: str, fleet_name: str, policy: ExportedFleetPolicy
):
    table = Table(box=None)
    table.add_column("EXPORT", no_wrap=True)
    table.add_column("FLEET")
    table.add_column("MARKETPLACE")
    if policy.spot:
        table.add_column("SPOT")
    row = {
        "EXPORT": export_name,
        "FLEET": fleet_name,
        "MARKETPLACE": "✓" if policy.marketplace else "",
        "SPOT": "✓" if policy.spot else "",
    }
    add_row_from_dict(table, row)

    console.print(table)
    console.print()


def _format_prices(prices: Optional[ExportedModelPrices]) -> str:
    if prices is None:
        return "-"
    return ", ".join(
        f"{Decimal(price) / _PRICE_SCALE:f}"
        for price in (prices.input, prices.cached_input, prices.output)
    )


def _format_quotas(quotas: ExportedModelQuotas) -> str:
    formatted = []
    if quotas.requests_per_minute is not None:
        formatted.append(f"{_format_count(quotas.requests_per_minute)} req/min")
    if quotas.tokens_per_minute is not None:
        formatted.append(f"{_format_count(quotas.tokens_per_minute)} tokens/min")
    if quotas.tokens_per_hour is not None:
        formatted.append(f"{_format_count(quotas.tokens_per_hour)} tokens/hour")
    if quotas.tokens_per_day is not None:
        formatted.append(f"{_format_count(quotas.tokens_per_day)} tokens/day")
    return ", ".join(formatted) or "-"


def _format_count(count: int) -> str:
    """Shortens a count without rounding it: 600, 2.5K, 50M."""
    for divisor, suffix in ((1_000_000, "M"), (1_000, "K")):
        if count >= divisor:
            return f"{Decimal(count) / divisor:f}{suffix}"
    return str(count)


def print_exports_table(exports: list[Export]):
    table = Table(box=None)
    table.add_column("NAME", no_wrap=True)
    table.add_column("FLEETS")
    table.add_column("GATEWAYS")
    table.add_column("MODELS")
    table.add_column("IMPORTERS")

    for export in exports:
        fleets = (
            ", ".join([format_exported_fleet(f) for f in export.exported_fleets])
            if export.exported_fleets
            else "-"
        )
        gateways = (
            ", ".join([g.name for g in export.exported_gateways])
            if export.exported_gateways
            else "-"
        )
        models = (
            ", ".join([m.name for m in export.exported_models]) if export.exported_models else "-"
        )
        if export.is_global:
            importers = "*"
        else:
            importers = (
                ", ".join([i.project_name for i in export.imports]) if export.imports else "-"
            )

        row = {
            "NAME": export.name,
            "FLEETS": fleets,
            "GATEWAYS": gateways,
            "MODELS": models,
            "IMPORTERS": importers,
        }
        add_row_from_dict(table, row)

    console.print(table)
    console.print()
