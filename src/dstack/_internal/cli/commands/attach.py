import argparse
import sys
import time
from pathlib import Path
from typing import Optional

from dstack._internal.cli.commands import APIBaseCommand
from dstack._internal.cli.services.args import port_mapping
from dstack._internal.cli.services.completion import RunNameCompleter, set_completer
from dstack._internal.cli.services.configurators.run import (
    get_run_exit_code,
    print_finished_message,
)
from dstack._internal.cli.utils.common import console, get_start_time
from dstack._internal.cli.utils.rich import MultiItemStatus
from dstack._internal.cli.utils.run import get_runs_table
from dstack._internal.core.consts import DSTACK_RUNNER_HTTP_PORT
from dstack._internal.core.errors import CLIError
from dstack._internal.core.models.runs import RunStatus
from dstack._internal.core.services.ssh.ports import PortUsedError
from dstack._internal.utils.common import get_or_error
from dstack.api._public.runs import Run


class AttachCommand(APIBaseCommand):
    NAME = "attach"
    DESCRIPTION = "Attach to the run"

    def _register(self):
        super()._register()
        self._parser.add_argument(
            "--ssh-identity",
            metavar="SSH_PRIVATE_KEY",
            help="The private SSH key path for SSH tunneling",
            type=Path,
            dest="ssh_identity_file",
        )
        self._parser.add_argument(
            "--logs",
            action="store_true",
            help="Print run logs as they follow",
        )
        self._parser.add_argument(
            "--host",
            help="Local address to bind. Defaults to [code]localhost[/].",
            metavar="HOST",
        )
        self._parser.add_argument(
            "-p",
            "--port",
            type=port_mapping,
            action="append",
            help=(
                "Port or mapping to forward, e.g. [code]8888[/] or [code]18888:8888[/]."
                " Can be any container port, not only the configured ones."
            ),
            dest="ports",
            metavar="MAPPING",
        )
        self._parser.add_argument(
            "--replica",
            help="The replica number. Defaults to any running replica.",
            type=int,
        )
        self._parser.add_argument(
            "--job",
            help="The job number inside the replica. Defaults to 0.",
            type=int,
            default=0,
        )
        self._parser.add_argument(
            "--since",
            help=(
                "Show only logs newer than the specified date."
                " Can be a duration (e.g. 10s, 5m, 1d) or an RFC 3339 string (e.g. 2023-09-24T15:30:00Z)."
            ),
            type=str,
        )
        set_completer(self._parser.add_argument("run_name"), RunNameCompleter())

    def _command(self, args: argparse.Namespace):
        super()._command(args)
        run = self.api.runs.get(args.run_name)
        if run is None:
            raise CLIError(f"Run {args.run_name} not found")

        # Show live progress while waiting for the run to be ready
        if _is_provisioning(run):
            with MultiItemStatus(f"Attaching to [code]{run.name}[/]...", console=console) as live:
                while _is_provisioning(run):
                    live.update(get_runs_table([run]))
                    time.sleep(5)
                    run.refresh()
            console.print(get_runs_table([run], verbose=run.status == RunStatus.FAILED))
            console.print(
                f"\nProvisioning [code]{run.name}[/] completed [secondary]({run.status.value})[/]"
            )

        if run.status.is_finished() and run.status != RunStatus.DONE:
            raise CLIError(f"Run {args.run_name} is {run.status.value}")

        exit_code = 0
        try:
            try:
                attached = run.attach(
                    ssh_identity_file=args.ssh_identity_file,
                    bind_address=args.host,
                    ports_overrides=args.ports,
                    replica_num=args.replica,
                    job_num=args.job,
                )
            except PortUsedError as e:
                console.print(
                    f"[error]Failed to attach: port [code]{e.port}[/code] is already in use."
                    f" Use [code]-p[/code] in [code]dstack attach[/code] to override the local"
                    f" port mapping, e.g. [code]-p {e.port + 1}:{e.port}[/code].[/]"
                )
                sys.exit(1)
            if not attached:
                raise CLIError(f"Failed to attach to run {args.run_name}")
            _print_attached_message(
                run=run,
                bind_address=args.host,
                replica_num=args.replica,
                job_num=args.job,
            )
            if args.logs:
                start_time = get_start_time(args.since)
                logs = run.logs(
                    start_time=start_time,
                    replica_num=args.replica,
                    job_num=args.job,
                )
                for log in logs:
                    sys.stdout.buffer.write(log)
                    sys.stdout.buffer.flush()
                _print_finished_message_when_available(run)
                exit_code = get_run_exit_code(run)
            else:
                while True:
                    time.sleep(10)
        except KeyboardInterrupt:
            console.print("\nDetached")
        finally:
            run.detach()
        # TODO: Handle run resubmissions similar to dstack apply
        sys.exit(exit_code)


def _print_finished_message_when_available(run: Run) -> None:
    # After reading the logs, the run may not be marked as finished immediately.
    # Give the run some time to transition to a finished state before exiting.
    for _ in range(30):
        run.refresh()
        if run.status.is_finished():
            print_finished_message(run)
            break
        time.sleep(1)
    else:
        console.print(
            "[error]Lost run connection. Timed out waiting for run final status."
            " Check `dstack ps` to see if it's done or failed."
        )


_IGNORED_PORTS = [DSTACK_RUNNER_HTTP_PORT]


def _print_attached_message(
    run: Run,
    bind_address: Optional[str],
    replica_num: Optional[int],
    job_num: int,
):
    if bind_address is None:
        bind_address = "localhost"

    job = get_or_error(run._find_job(replica_num=replica_num, job_num=job_num))
    replica_num = job.job_spec.replica_num
    output = f"Attached to run [code]{run.name}[/] (replica={replica_num} job={job_num})\n"
    name = run.name
    if replica_num != 0 or job_num != 0:
        name = job.job_spec.job_name
    ports = get_or_error(run.ports)
    ports = {k: v for k, v in ports.items() if k not in _IGNORED_PORTS}
    if len(ports) > 0:
        output += "Forwarded ports (local -> remote):\n"
        for remote_port, local_port in ports.items():
            output += f"  - {bind_address}:{local_port} -> {remote_port}\n"
    output += f"To connect to the run via SSH, use `ssh {name}`.\n"
    output += "Press Ctrl+C to detach..."
    console.print(output)


def _is_provisioning(run: Run) -> bool:
    return run.status in (
        RunStatus.SUBMITTED,
        RunStatus.PENDING,
        RunStatus.PROVISIONING,
    )
