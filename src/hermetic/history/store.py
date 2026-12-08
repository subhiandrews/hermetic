"""The run-history interface the CLI and the web API depend on."""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from hermetic.contract.coverage import RunCoverage
from hermetic.contract.record import (
    Cause,
    FailedCurls,
    ResultsPage,
    RunCanary,
    RunRecord,
    RunSummary,
    ServiceSummary,
    TestResult,
    TestStatus,
)

# A run id becomes a file name and a URL segment, so it must not be able to name a path. "index"
# is reserved for the file store's index, in any case.
_RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")
_RESERVED_RUN_ID = "index"
LEGACY_ACTOR = "legacy shared token"  # how the audit trail names a run sent with that token


def is_valid_run_id(run_id: str) -> bool:
    return _RUN_ID.fullmatch(run_id) is not None and run_id.lower() != _RESERVED_RUN_ID


class RunStoreError(Exception):
    """The store could not complete the operation (corrupt data, I/O failure).

    `record` is set by run_suite when saving failed after the suite had run, so the caller
    can still derive the exit code from the results.
    """

    record: RunRecord | None = None


class RunConflictError(RunStoreError):
    """A run with this id exists and was recorded by someone else, so it is not replaced."""


class RunNotFoundError(RunStoreError):
    """No run with that id exists."""


class ResultNotFoundError(RunNotFoundError):
    """The run exists, but has no result with that test id."""


Summaries = list[RunSummary]  # aliases: `list` is shadowed by the method inside the protocol
Services = list[ServiceSummary]


class RunStore(Protocol):
    """Run history, grouped by service. A run id is unique within its service."""

    def save(self, record: RunRecord) -> None:
        """Persist a run under `record.service`, replacing any earlier record with that id (an
        attributed save refuses to replace another person's run: see `AttributingRunStore`)."""
        ...

    def get(self, service: str, run_id: str) -> RunRecord:
        """Return the run, or raise RunNotFoundError."""
        ...

    def list(self, service: str | None = None) -> Summaries:
        """Return the summaries of one service's runs, or of every service's when `service`
        is None, newest first."""
        ...

    def services(self) -> Services:
        """Return each service that has runs, with its latest run, sorted by service id."""
        ...

    def results(
        self,
        service: str,
        run_id: str,
        *,
        statuses: Sequence[TestStatus] | None = None,
        cause: Cause | None = None,
        limit: int,
        offset: int = 0,
    ) -> ResultsPage:
        """Return a page of the run's results without their payloads (exchanges, logs, curl,
        warnings), in the order the run recorded them, of any of `statuses` and of `cause`
        when those are given (None, or no statuses: any), with the count of each status in the
        whole run. Raise RunNotFoundError for a run that does not exist. `limit` and `offset` are
        the caller's to validate; a store only slices."""
        ...

    def result(self, service: str, run_id: str, test_id: str) -> TestResult:
        """Return one result in full, or raise ResultNotFoundError (a RunNotFoundError, so a
        missing run is the same error)."""
        ...

    def curls(self, service: str, run_id: str, cause: Cause | None = None) -> FailedCurls:
        """Return the curl commands of the run's failed and errored tests that have one, of
        `cause` when given, capped (see FailedCurls). Raise RunNotFoundError."""
        ...

    def coverage(self, service: str, run_id: str) -> RunCoverage:
        """Return what the run covered (a field is None when it recorded none of that kind),
        or raise RunNotFoundError. A store need not load the run's results for this; the file
        store reads the run whole, as it does for `results`."""
        ...

    def canary(self, service: str, run_id: str) -> RunCanary:
        """Return the run's canary report (None inside when it recorded none), or raise
        RunNotFoundError. A store need not load the run's results for this."""
        ...


def older_than(started_at: str, cutoff: datetime) -> bool:
    """Whether a record that says it began at `started_at` (ISO 8601; UTC when it names no zone)
    began before `cutoff`. One whose time cannot be read is not old: nothing is deleted on a
    guess."""
    try:
        when = datetime.fromisoformat(started_at)
        return (when if when.tzinfo else when.replace(tzinfo=UTC)) < cutoff
    except (ValueError, OverflowError):
        return False


class PurgingStore(Protocol):
    """A store whose old records can be removed. Apart from `RunStore` and `LoadStore`, so that
    an implementer of those need not offer it. The server makes saves wait for a purge unless the
    store has `purge_needs_save_lock` set to False."""

    def purge_before(self, cutoff: datetime) -> int:
        """Remove the records that began before `cutoff` (`older_than`); the number removed."""
        ...


@dataclass(frozen=True)
class Attribution:
    """Who sent a run to the server, for the run's row and its `run.recorded` audit event.

    `user_id` and `token_id` are both None for a run sent with the legacy shared token."""

    user_id: int | None
    token_id: int | None
    source_ip: str | None
    now: datetime


class AttributingRunStore(RunStore, Protocol):
    """A store that records who sent a run, with the audit event, in one transaction. Only the
    database store does: accounts need it, and a server with accounts always has it."""

    def save_attributed(self, record: RunRecord, attribution: Attribution) -> None:
        """`save`, and also keep who recorded the run and write its `run.recorded` event."""
        ...
