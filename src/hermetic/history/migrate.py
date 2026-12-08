"""Create or upgrade the run-history database: the one entry point behind `hermetic db`."""

from __future__ import annotations

from pathlib import Path

from alembic import command
from alembic.config import Config
from alembic.runtime.migration import MigrationContext
from alembic.script import ScriptDirectory
from alembic.util import CommandError
from sqlalchemy.exc import SQLAlchemyError

from hermetic.history.load_store import LoadStoreError
from hermetic.history.sql_load_store import fill_load_trends
from hermetic.history.sql_store import make_engine

_SCRIPTS = Path(__file__).parent / "migrations"


class MigrationError(Exception):
    """The database could not be reached or upgraded. Its text never quotes the URL or the data."""


def _config(location: str) -> Config:
    config = Config()
    config.set_main_option("script_location", str(_SCRIPTS))
    config.attributes["url"] = location
    return config


def head_revision() -> str:
    """The revision this version of Hermetic expects the database to be at."""
    head = ScriptDirectory.from_config(_config("")).get_current_head()
    assert head is not None  # the package ships at least the initial migration
    return head


def current_revision(location: str) -> str | None:
    """The revision the database is at, or None for a database no migration has touched."""
    try:
        with make_engine(location).connect() as connection:
            return MigrationContext.configure(connection).get_current_revision()
    except SQLAlchemyError as exc:
        raise MigrationError(f"cannot read the database ({type(exc).__name__})") from None


def is_newer(revision: str | None) -> bool:
    """Whether a database at `revision` was upgraded by a later release than this one. Revisions
    are numbered in order, and a release only adds, so this version works against such a database.
    Anything that is not one of those numbers is not ours to guess about."""
    return revision is not None and revision.isdecimal() and int(revision) > int(head_revision())


def upgrade(location: str) -> str:
    """Create the tables, or bring them up to date, fill columns a migration added that can be
    read from stored records, and return the revision they are now at. Running it again changes
    nothing, and so does running it on a newer release's database."""
    current = current_revision(location)
    if current is not None and is_newer(current):
        return current
    try:
        command.upgrade(_config(location), "head")
    except (SQLAlchemyError, CommandError) as exc:  # CommandError: a revision this version lacks
        raise MigrationError(f"cannot upgrade the database ({type(exc).__name__})") from None
    try:
        fill_load_trends(location)
    except LoadStoreError as exc:
        raise MigrationError(str(exc)) from None
    return head_revision()
