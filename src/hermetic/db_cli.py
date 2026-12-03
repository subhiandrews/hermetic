"""`hermetic db`: create, upgrade and fill the run-history database."""

from __future__ import annotations

from pathlib import Path
from types import ModuleType
from typing import Annotated

import typer

from hermetic.history import FileRunStore, RunStoreError
from hermetic.history.extras import DashboardExtraError, needs_dashboard_extra
from hermetic.history.importer import import_runs

DATABASE_URL_ENV = "HERMETIC_DATABASE_URL"

db_app = typer.Typer(
    help="Create, upgrade and fill the run-history database.",
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_show_locals=False,  # a URL carries a password
)

DatabaseUrl = Annotated[
    str,
    typer.Option(
        "--database-url",
        envvar=DATABASE_URL_ENV,
        help="The database, for example postgresql://user:password@host/dbname. Prefer the "
        f"{DATABASE_URL_ENV} environment variable: a command line is visible to other users.",
    ),
]


def _migrate() -> ModuleType:
    """The migration module, which needs the dashboard extra (Alembic and SQLAlchemy)."""
    try:
        with needs_dashboard_extra():
            from hermetic.history import migrate
    except DashboardExtraError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    return migrate


@db_app.command("upgrade")
def upgrade_command(database_url: DatabaseUrl) -> None:
    """Create the tables, or bring them up to date. Safe to run again, and before every start."""
    migrate = _migrate()
    try:
        before = migrate.current_revision(database_url)
        revision = migrate.upgrade(database_url)
    except (migrate.MigrationError, RunStoreError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    if before == revision:
        typer.echo(f"database is up to date (revision {revision})")
    else:
        typer.echo(f"database is at revision {revision} (was {before or 'empty'})")


@db_app.command("status")
def status_command(database_url: DatabaseUrl) -> None:
    """Say which revision the database is at; exit 1 when it needs `hermetic db upgrade`."""
    migrate = _migrate()
    try:
        current = migrate.current_revision(database_url)
    except (migrate.MigrationError, RunStoreError) as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    head = migrate.head_revision()
    typer.echo(f"database revision: {current or 'none'}; this version expects: {head}")
    if current != head:
        typer.echo("run `hermetic db upgrade`", err=True)
        raise typer.Exit(code=1)


@db_app.command("import")
def import_command(
    source: Annotated[
        Path, typer.Argument(help="A history directory of JSON runs, for example .hermetic/runs.")
    ],
    database_url: DatabaseUrl,
) -> None:
    """Copy the runs in a history directory into the database. Safe to run again."""
    try:
        with needs_dashboard_extra():
            from hermetic.history.sql_store import SqlRunStore

            destination = SqlRunStore(database_url)
        result = import_runs(FileRunStore(source), destination)
    except RunStoreError as exc:
        typer.echo(f"error: {exc}", err=True)
        raise typer.Exit(code=1) from None
    typer.echo(f"imported {result.runs} runs from {result.services} services")
    if result.skipped:
        typer.echo(f"skipped {result.skipped} runs that could not be read", err=True)
