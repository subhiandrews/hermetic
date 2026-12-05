"""The dashboard extra: the server and database libraries `hermetic-agent[dashboard]` installs.

The CLI runs without them. Code that needs them imports them inside `needs_dashboard_extra()`,
so a missing library ends as one clear line instead of a traceback."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from hermetic.history.store import RunStoreError

DASHBOARD_HINT = 'this needs the dashboard extra: pip install "hermetic-agent[dashboard]"'
DASHBOARD_MODULES = frozenset(
    {"alembic", "argon2", "fastapi", "psycopg", "sqlalchemy", "starlette", "uvicorn"}
)


class DashboardExtraError(RunStoreError):
    """A library the dashboard extra provides is not installed."""


@contextmanager
def needs_dashboard_extra() -> Iterator[None]:
    """Turn a missing dashboard library into DashboardExtraError; any other import failure is
    a bug and propagates."""
    try:
        yield
    except ModuleNotFoundError as exc:
        if (exc.name or "").partition(".")[0] not in DASHBOARD_MODULES:
            raise
        raise DashboardExtraError(DASHBOARD_HINT) from None
