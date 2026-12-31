import argparse
import sys
import time
from collections.abc import Sequence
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
from dstack._internal.core.errors import (
    CLIError,
    MethodNotAllowedError,
    ResourceNotExistsError,
    URLNotFoundError,
)
from dstack._internal.core.models.common import EntityReference
from dstack._internal.core.models.fleets import Fleet
from dstack._internal.core.models.instances import InstanceStatus

_DRAIN_NOT_SUPPORTED_MESSAGE = "This dstack server does not support draining instances."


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

        drain_parser = subparsers.add_parser(
            "drain",
            help="Drain instances of an SSH fleet",
            description=(
                "Interrupt the jobs on instances of an SSH fleet,"
                " and don't run new ones there until the instances are resumed"
            ),
            formatter_class=self._parser.formatter_class,
        )
        drain_parser.add_argument(
            "-y", "--yes", help="Don't ask for confirmation", action="store_true"
        )
        drain_parser.set_defaults(subfunc=self._drain)

        resume_parser = subparsers.add_parser(
            "resume",
            help="Resume drained instances of an SSH fleet",
            formatter_class=self._parser.formatter_class,
        )
        resume_parser.set_defaults(subfunc=self._resume)

        for parser, action in [(drain_parser, "drain"), (resume_parser, "resume")]:
            set_completer(
                parser.add_argument(
                    "name",
                    type=EntityReference.parse,
                    help="The name of the fleet",
                ),
                FleetNameCompleter(),
            )
            parser.add_argument(
                "-i",
                "--instance",
                action="append",
                metavar="INSTANCE_NUM",
                dest="instances",
                help=f"The instances to {action}. By default, all instances of the fleet",
                type=int,
            )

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
        name = self._get_own_fleet(args, action="delete").name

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

    def _drain(self, args: argparse.Namespace):
        fleet = self._get_own_fleet(args, action="drain")
        instance_nums = args.instances or [i.instance_num for i in fleet.instances]
        busy_nums = [
            i.instance_num
            for i in fleet.instances
            if i.instance_num in instance_nums and i.status == InstanceStatus.BUSY
        ]
        if busy_nums and not args.yes:
            question = (
                "is busy. Its jobs" if len(busy_nums) == 1 else "are busy. Their jobs"
            ) + " will be interrupted. Continue?"
            if not confirm_ask(f"{_format_instances(busy_nums)} {question}"):
                console.print("\nExiting...")
                return

        with console.status("Draining fleet instances..."):
            try:
                self.api.client.fleets.drain_instances(
                    project_name=self.api.project, name=fleet.name, instance_nums=instance_nums
                )
            except (URLNotFoundError, MethodNotAllowedError):
                raise CLIError(_DRAIN_NOT_SUPPORTED_MESSAGE)

        for nums, status in [
            (busy_nums, "draining"),
            ([n for n in instance_nums if n not in busy_nums], "drained"),
        ]:
            if nums:
                console.print(
                    f"{_format_instances(nums)} {'is' if len(nums) == 1 else 'are'} {status}"
                )

    def _resume(self, args: argparse.Namespace):
        fleet = self._get_own_fleet(args, action="resume")
        instance_nums = args.instances or [i.instance_num for i in fleet.instances]
        with console.status("Resuming fleet instances..."):
            try:
                self.api.client.fleets.resume_instances(
                    project_name=self.api.project, name=fleet.name, instance_nums=instance_nums
                )
            except (URLNotFoundError, MethodNotAllowedError):
                raise CLIError(_DRAIN_NOT_SUPPORTED_MESSAGE)
        if instance_nums:
            console.print(f"{_format_instances(instance_nums)} resumed")

    def _get_own_fleet(self, args: argparse.Namespace, action: str) -> Fleet:
        if args.name.project is not None:
            console.print(
                "The [code]<project>/<fleet>[/] format is not supported for fleet names."
                f" Can only {action} fleets or instances owned by the current project"
            )
            sys.exit(1)
        try:
            return self.api.client.fleets.get(project_name=self.api.project, name=args.name.name)
        except ResourceNotExistsError:
            console.print(f"Fleet [code]{args.name.name}[/] does not exist")
            sys.exit(1)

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


def _format_instances(instance_nums: Sequence[int]) -> str:
    """Formats as `Instance 0` or `Instances 0, 1`."""
    nums = ", ".join(f"[code]{n}[/]" for n in instance_nums)
    return f"{'Instance' if len(instance_nums) == 1 else 'Instances'} {nums}"
