"""`hermetic db`: create, upgrade and fill the run-history database."""

from __future__ import annotations

from pathlib import Path
from typing import Annotated

import typer

from hermetic.history import FileRunStore, RunStoreError
from hermetic.history.extras import DashboardExtraError, needs_dashboard_extra
from hermetic.history.file_load_store import FileLoadStore
from hermetic.history.importer import import_loads, import_runs
from hermetic.keep import DEFAULT_KEEP, KeepBodies, parse_keep

DATABASE_URL_ENV = "HERMETIC_DATABASE_URL"

db_app = typer.Typer(
    help="Create, upgrade and fill the run-history database.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,  # a URL carries a password
)

KeepBodiesOption = Annotated[
    str,
    typer.Option(
        "--keep-bodies",
        envvar="HERMETIC_KEEP_BODIES",
        help="Which request and response bodies and log lines are stored: `failures` (of what "
        "failed), `all` or `none`. They can hold personal data, which masking leaves.",
    ),
]


def keep_choice(value: str) -> KeepBodies:
    try:
        return parse_keep(value)
    except ValueError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=2) from None


DatabaseUrl = Annotated[
    str,
    typer.Option(
        "--database-url",
        envvar=DATABASE_URL_ENV,
        help="The database, for example postgresql://user:password@host/dbname. Prefer the "
        f"{DATABASE_URL_ENV} environment variable: a command line is visible to other users.",
    ),
]


def _require_dashboard_extra() -> None:
    """Stop with a clear error unless the migration libraries (the dashboard extra) are installed.

    Callers then import `hermetic.history.migrate` themselves, so mypy keeps its real types.
    """
    try:
        with needs_dashboard_extra():
            from hermetic.history import migrate  # noqa: F401
    except DashboardExtraError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None


@db_app.command("upgrade")
def upgrade_command(database_url: DatabaseUrl) -> None:
    """Create the tables, or bring them up to date. Safe to run again, and before every start."""
    _require_dashboard_extra()
    from hermetic.history import migrate

    try:
        before = migrate.current_revision(database_url)
        revision = migrate.upgrade(database_url)
    except (migrate.MigrationError, RunStoreError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if migrate.is_newer(revision):
        typer.echo(f"database is from a newer Hermetic (revision {revision}): left as it is")
    elif before == revision:
        typer.echo(f"database is up to date (revision {revision})")
    else:
        typer.echo(f"database is at revision {revision} (was {before or 'empty'})")


@db_app.command("status")
def status_command(database_url: DatabaseUrl) -> None:
    """Say which revision the database is at; exit 1 when it needs `hermetic db upgrade`."""
    _require_dashboard_extra()
    from hermetic.history import migrate

    try:
        current = migrate.current_revision(database_url)
    except (migrate.MigrationError, RunStoreError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    head = migrate.head_revision()
    typer.echo(f"database revision: {current or 'none'}; this version expects: {head}")
    if migrate.is_newer(current):
        typer.echo("the database is from a newer Hermetic, which this version works with")
    elif current != head:
        typer.echo("run `hermetic db upgrade`", err=True)
        raise typer.Exit(code=1)


@db_app.command("import")
def import_command(
    source: Annotated[
        Path, typer.Argument(help="A history directory of JSON runs, for example .hermetic/runs.")
    ],
    database_url: DatabaseUrl,
    keep_bodies: KeepBodiesOption = DEFAULT_KEEP,
) -> None:
    """Copy the test and load runs in a history directory into the database. Safe to run
    again."""
    keep = keep_choice(keep_bodies)
    result = None
    try:
        with needs_dashboard_extra():
            from hermetic.history.sql_load_store import SqlLoadStore
            from hermetic.history.sql_store import SqlRunStore

            destination = SqlRunStore(database_url)
            load_destination = SqlLoadStore(database_url)
        result = import_runs(FileRunStore(source), destination, keep)
        loads = import_loads(FileLoadStore(source), load_destination, keep)
    except RunStoreError as exc:
        typer.echo(f"error: {exc}", err=True)
        if result is not None:  # the load runs failed: say what is already in the database
            typer.echo(
                f"{result.runs} test runs were imported before this; running it again is safe",
                err=True,
            )
        raise typer.Exit(code=1) from None
    what = f"{result.runs} runs"
    if loads.runs:
        what += f" and {loads.runs} load runs"
    typer.echo(f"imported {what} from {len(result.services | loads.services)} services")
    if result.skipped:
        typer.echo(f"skipped {result.skipped} runs that could not be read", err=True)
    if loads.skipped:
        typer.echo(
            f"skipped {loads.skipped} load runs that could not be read or do not match their file",
            err=True,
        )
