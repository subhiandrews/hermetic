"""The load-run history interface: a sibling of `RunStore`, so adding it breaks no implementer."""

from __future__ import annotations

from typing import Protocol

from hermetic.contract.load import LoadRun, LoadSummary
from hermetic.history.store import Attribution, RunNotFoundError, RunStoreError


class LoadStoreError(RunStoreError):
    """The load store could not complete the operation (corrupt data, I/O failure)."""


class LoadNotFoundError(RunNotFoundError):
    """No load run with that id exists for the service."""


class LoadConflictError(LoadStoreError):
    """A load run with that id was recorded by someone else, so a person may not replace it, or
    another save of that id landed while this one was being written."""


LoadSummaries = list[LoadSummary]  # alias: `list` is shadowed by the method inside the protocol


class LoadStore(Protocol):
    """Load runs, grouped by service. A load id is unique within its service and follows the
    same rules as a run id."""

    def save_load(self, run: LoadRun) -> None:
        """Persist a load run under `run.service`, replacing an earlier one with that id (a run
        that is written while it goes on is saved again and again)."""
        ...

    def get_load(self, service: str, load_id: str) -> LoadRun:
        """Return the load run, or raise LoadNotFoundError."""
        ...

    def list_loads(self, service: str | None = None, *, limit: int) -> LoadSummaries:
        """Return the summaries of one service's load runs, or of every service's when `service`
        is None, newest first, at most `limit`. `limit` is the caller's to validate."""
        ...


class AttributingLoadStore(LoadStore, Protocol):
    """A store that records who sent a load run, with the audit event, in one transaction. Only
    the database store does: accounts need it."""

    def save_load_attributed(self, run: LoadRun, attribution: Attribution) -> None:
        """`save_load`, keeping who sent it and writing its `load.recorded` event. A person
        replaces only their own (`LoadConflictError`); the shared token replaces any, though a save
        that collides with another of the same id raises it too."""
        ...
