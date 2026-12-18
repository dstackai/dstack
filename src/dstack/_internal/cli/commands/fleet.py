import argparse
import sys
import time
from uuid import UUID

from rich.live import Live

from dstack._internal.cli.commands import APIBaseCommand
from dstack._internal.cli.services.completion import FleetNameCompleter, set_completer
from dstack._internal.cli.utils.common import (
    LIVE_TABLE_PROVISION_INTERVAL_SECS,
    LIVE_TABLE_REFRESH_RATE_PER_SEC,
    confirm_ask,
    console,
    error_console,
)
from dstack._internal.cli.utils.fleet import get_fleets_table, print_fleets_table
from dstack._internal.core.errors import CLIError, ResourceNotExistsError
from dstack._internal.core.models.common import EntityReference


class FleetCommand(APIBaseCommand):
    NAME = "fleet"
    DESCRIPTION = "Manage fleets"

    def _register(self):
        super()._register()
        self._parser.set_defaults(subfunc=self._list)
        subparsers = self._parser.add_subparsers(dest="action")

        list_parser = subparsers.add_parser(
            "list", help="List fleets", formatter_class=self._parser.formatter_class
        )
        list_parser.set_defaults(subfunc=self._list)

        for parser in [self._parser, list_parser]:
            parser.add_argument(
                "-w",
                "--watch",
                help="Update listing in realtime",
                action="store_true",
            )
            parser.add_argument(
                "-v", "--verbose", action="store_true", help="Show more information"
            )

        delete_parser = subparsers.add_parser(
            "delete",
            help="Delete fleets and instances",
            formatter_class=self._parser.formatter_class,
        )
        set_completer(
            delete_parser.add_argument(
                "name",
                type=EntityReference.parse,
                help="The name of the fleet",
            ),
            FleetNameCompleter(),
        )
        delete_parser.add_argument(
            "-i",
            "--instance",
            action="append",
            metavar="INSTANCE_NUM",
            dest="instances",
            help="The instances to delete",
            type=int,
        )
        delete_parser.add_argument(
            "-y", "--yes", help="Don't ask for confirmation", action="store_true"
        )
        delete_parser.set_defaults(subfunc=self._delete)

        get_parser = subparsers.add_parser(
            "get", help="Get a fleet", formatter_class=self._parser.formatter_class
        )
        name_group = get_parser.add_mutually_exclusive_group(required=True)
        set_completer(
            name_group.add_argument(
                "name",
                nargs="?",
                metavar="NAME",
                type=EntityReference.parse,
                help="The name of the fleet",
            ),
            FleetNameCompleter(),
        )
        name_group.add_argument(
            "--id",
            type=str,
            help="The ID of the fleet (UUID)",
        )
        get_parser.add_argument(
            "--json",
            action="store_true",
            required=True,
            help="Output in JSON format",
        )
        get_parser.set_defaults(subfunc=self._get)

    def _command(self, args: argparse.Namespace):
        super()._command(args)
        args.subfunc(args)

    def _list(self, args: argparse.Namespace):
        fleets = self.api.client.fleets.list(self.api.project, include_imported=True)
        if not args.watch:
            print_fleets_table(fleets, current_project=self.api.project, verbose=args.verbose)
            return

        try:
            with Live(console=console, refresh_per_second=LIVE_TABLE_REFRESH_RATE_PER_SEC) as live:
                while True:
                    live.update(
                        get_fleets_table(
                            fleets, current_project=self.api.project, verbose=args.verbose
                        )
                    )
                    time.sleep(LIVE_TABLE_PROVISION_INTERVAL_SECS)
                    fleets = self.api.client.fleets.list(self.api.project, include_imported=True)
        except KeyboardInterrupt:
            pass

    def _delete(self, args: argparse.Namespace):
        if args.name.project is not None:
            console.print(
                "The [code]<project>/<fleet>[/] format is not supported for fleet names."
                " Can only delete fleets or instances owned by the current project"
            )
            sys.exit(1)
        name = args.name.name

        try:
            self.api.client.fleets.get(project_name=self.api.project, name=name)
        except ResourceNotExistsError:
            console.print(f"Fleet [code]{name}[/] does not exist")
            sys.exit(1)

        if not args.instances:
            if not args.yes and not confirm_ask(f"Delete the fleet [code]{name}[/]?"):
                console.print("\nExiting...")
                return

            with console.status("Deleting fleet..."):
                self.api.client.fleets.delete(project_name=self.api.project, names=[name])

            console.print(f"Fleet [code]{name}[/] deleted")
            return

        if not args.yes and not confirm_ask(
            f"Delete the fleet [code]{name}[/] instances [code]{args.instances}[/]?"
        ):
            console.print("\nExiting...")
            return

        with console.status("Deleting fleet instances..."):
            self.api.client.fleets.delete_instances(
                project_name=self.api.project, name=name, instance_nums=args.instances
            )

        console.print(f"Fleet [code]{name}[/] instances deleted")

    def _get(self, args: argparse.Namespace):
        # TODO: Implement non-json output format
        fleet_id = None
        if args.id is not None:
            try:
                fleet_id = UUID(args.id)
            except ValueError:
                raise CLIError(f"Invalid UUID format: {args.id}")

        try:
            if args.id is not None:
                fleet = self.api.client.fleets.get(
                    project_name=self.api.project, fleet_id=fleet_id
                )
            else:
                fleet = self.api.client.fleets.get(
                    project_name=args.name.project or self.api.project,
                    name=args.name.name,
                )
        except ResourceNotExistsError:
            error_console.print(f"Fleet [code]{args.name or args.id}[/] not found")
            sys.exit(1)

        print(fleet.model_dump_json(indent=2))
