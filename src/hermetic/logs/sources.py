"""Log sources: where the service under test's output is read from.

A source answers one question: which lines did the service print between two instants. Which
test a line belongs to, how much is kept and what is masked are decided in `attach.py`, so a
source added by a third party cannot skip them.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from importlib.metadata import entry_points
from typing import Protocol

from hermetic.provision.validate import printable

ENTRY_POINT_GROUP = "hermetic.logs"
MAX_WHERE_CHARS = 200
MAX_ERROR_CHARS = 300  # of a source's error, wherever it is shown


class LogSourceError(Exception):
    """A log source is unknown, failed to load, could not be created, or could not be read."""


@dataclass(frozen=True)
class LogLine:
    at: datetime | None  # timezone-aware; None when the source has no time for the line
    text: str


@dataclass(frozen=True)
class LogRead:
    lines: list[LogLine]  # oldest first
    # The source left out earlier lines of the window to stay within its own limit. A source
    # that must cut keeps the end: what went wrong is usually the last thing printed.
    truncated: bool = False


class LogSource(Protocol):
    def read(self, since: datetime, until: datetime) -> LogRead:
        """What was printed from `since` to `until` (both timezone-aware)."""
        ...


# Given the text after `KIND=`. It should check that the place exists, so a wrong name stops
# the run before any test.
LogSourceFactory = Callable[[str], LogSource]


def _said(exc: Exception) -> str:
    """A plugin's error for the terminal: it is told to raise with what its tool said, so
    control characters are escaped and the text is kept short."""
    return printable(str(exc))[:MAX_ERROR_CHARS]


def load_log_sources(values: list[str]) -> dict[str, LogSource]:
    """Build the sources `--logs KIND=WHERE` names, keyed by `KIND:WHERE`.

    Built-ins win; other kinds resolve through the `hermetic.logs` entry-point group, where an
    entry must name a LogSourceFactory.
    """
    from hermetic.logs import BUILTIN_LOG_SOURCES  # deferred: the package imports this module

    third_party = {ep.name: ep for ep in entry_points(group=ENTRY_POINT_GROUP)}
    sources: dict[str, LogSource] = {}
    for value in values:
        kind, separator, where = value.partition("=")
        if not separator or not kind or not where:
            raise LogSourceError("--logs expects KIND=WHERE, for example docker=my-service")
        if kind in BUILTIN_LOG_SOURCES:
            factory: LogSourceFactory = BUILTIN_LOG_SOURCES[kind]
        elif kind in third_party:
            try:
                factory = third_party[kind].load()
            except Exception as exc:  # a plugin can fail in any way at import time
                raise LogSourceError(f"log source {kind!r} failed to load: {_said(exc)}") from exc
        else:
            known = ", ".join(sorted({*BUILTIN_LOG_SOURCES, *third_party}))
            raise LogSourceError(f"unknown log source {kind!r} (available: {known})")
        # The record and every report show it, so it is kept short and on one line.
        if len(where) > MAX_WHERE_CHARS or not where.isprintable():
            raise LogSourceError(
                f"--logs {kind}=...: what follows `=` must be printable and at most "
                f"{MAX_WHERE_CHARS} characters"
            )
        label = f"{kind}:{where}"
        if label in sources:
            raise LogSourceError(f"--logs {kind}={where} was given twice")
        try:
            sources[label] = factory(where)
        except Exception as exc:  # a third-party factory can fail in any way
            raise LogSourceError(f"log source {kind!r} could not be created: {_said(exc)}") from exc
    return sources
