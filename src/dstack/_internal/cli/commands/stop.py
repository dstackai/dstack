import argparse

from dstack._internal.cli.commands import APIBaseCommand
from dstack._internal.cli.services.completion import RunNameCompleter, set_completer
from dstack._internal.cli.utils.common import confirm_ask
from dstack._internal.core.errors import CLIError


class StopCommand(APIBaseCommand):
    NAME = "stop"
    DESCRIPTION = "Stop runs"

    def _register(self):
        super()._register()
        self._parser.add_argument("-x", "--abort", action="store_true")
        self._parser.add_argument("-y", "--yes", action="store_true")
        set_completer(
            self._parser.add_argument("run_names", metavar="run_name", nargs="+"),
            RunNameCompleter(),
        )

    def _command(self, args: argparse.Namespace):
        super()._command(args)
        run_names = list(dict.fromkeys(args.run_names))
        for run_name in run_names:
            if self.api.runs.get(run_name) is None:
                raise CLIError(f"Run {run_name} not found")
        if len(run_names) == 1:
            confirm_message = "Are you sure you want to stop the run?"
        else:
            confirm_message = f"Are you sure you want to stop {len(run_names)} runs?"
        if args.yes or confirm_ask(confirm_message):
            self.api.client.runs.stop(self.api.project, run_names, args.abort)
            print("Aborted" if args.abort else "Stopped")
