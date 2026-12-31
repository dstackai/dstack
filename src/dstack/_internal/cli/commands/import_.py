import argparse

from rich.table import Table

from dstack._internal.cli.commands import APIBaseCommand
from dstack._internal.cli.services.completion import ImportNameCompleter, set_completer
from dstack._internal.cli.utils.common import add_row_from_dict, confirm_ask, console, warn
from dstack._internal.cli.utils.fleet import format_exported_fleet
from dstack._internal.core.models.imports import Import


class ImportCommand(APIBaseCommand):
    NAME = "import"
    DESCRIPTION = "Manage imports"

    def _register(self):
        super()._register()
        self._parser.set_defaults(subfunc=self._list)
        subparsers = self._parser.add_subparsers(dest="action")

        list_parser = subparsers.add_parser(
            "list", help="List imports", formatter_class=self._parser.formatter_class
        )
        list_parser.set_defaults(subfunc=self._list)

        for parser in [self._parser, list_parser]:
            parser.add_argument(
                "-v", "--verbose", action="store_true", help="Show more information"
            )

        delete_parser = subparsers.add_parser(
            "delete", help="Delete an import", formatter_class=self._parser.formatter_class
        )
        set_completer(
            delete_parser.add_argument(
                "name",
                help="The import to delete, in `export-project/export-name` format",
            ),
            ImportNameCompleter(),
        )
        delete_parser.add_argument(
            "-y", "--yes", help="Don't ask for confirmation", action="store_true"
        )
        delete_parser.set_defaults(subfunc=self._delete)

    def _command(self, args: argparse.Namespace):
        super()._command(args)
        args.subfunc(args)

    def _list(self, args: argparse.Namespace):
        response = self.api.client.imports.list_imports(self.api.project)
        for warning in response.warnings:
            warn(warning)
        print_imports_table(response.imports, verbose=args.verbose)

    def _delete(self, args: argparse.Namespace):
        parts = args.name.split("/")
        if len(parts) != 2 or not parts[0] or not parts[1]:
            self._parser.error(
                f"Invalid format: {args.name!r}. Expected <export-project>/<export-name>"
            )
        export_project_name, export_name = parts

        if not args.yes and not confirm_ask(f"Delete the import [code]{args.name}[/]?"):
            console.print("\nExiting...")
            return

        with console.status("Deleting import..."):
            self.api.client.imports.delete(
                project_name=self.api.project,
                export_project_name=export_project_name,
                export_name=export_name,
            )

        console.print(f"Import [code]{args.name}[/] deleted")


def print_imports_table(imports: list[Import], verbose: bool = False):
    table = Table(box=None)
    table.add_column("NAME", no_wrap=True)
    table.add_column("FLEETS")
    table.add_column("GATEWAYS")
    if verbose:
        table.add_column("MODEL")
        table.add_column("URL")
    else:
        table.add_column("MODELS")

    for imp in imports:
        name = f"{imp.export.project_name}/{imp.export.name}"
        fleets = (
            ", ".join([format_exported_fleet(f) for f in imp.export.exported_fleets])
            if imp.export.exported_fleets
            else "-"
        )
        gateways = (
            ", ".join([g.name for g in imp.export.exported_gateways])
            if imp.export.exported_gateways
            else "-"
        )
        exported_models = imp.export.exported_models
        models = ", ".join([m.name for m in exported_models]) if exported_models else "-"

        row = {
            "NAME": name,
            "FLEETS": fleets,
            "GATEWAYS": gateways,
            "MODELS": models,
            "MODEL": exported_models[0].name if exported_models else "-",
            "URL": exported_models[0].base_url if exported_models else None,
        }
        add_row_from_dict(table, row)
        if verbose:
            # Each model has its own row with its URL
            for model in exported_models[1:]:
                add_row_from_dict(table, {"MODEL": model.name, "URL": model.base_url})

    console.print(table)
    console.print()
