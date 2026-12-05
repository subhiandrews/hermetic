"""Code coverage sources: where a report of what code the service ran is read from.

A source answers two questions: it is told when the run begins (so it can reset what it counts),
and asked once the tests are over how much of the service's code ran. How the numbers are bounded,
escaped and recorded is decided here, in `bounded`, so a source added by a third party cannot
skip it.
"""

from __future__ import annotations

from collections.abc import Callable
from importlib.metadata import entry_points
from typing import Protocol

from hermetic.contract.coverage import (
    MAX_ERROR_CHARS,
    MAX_FILE_NAME_CHARS,
    MAX_FILES,
    MAX_TOOL_CHARS,
    CodeCoverage,
    FileCoverage,
)
from hermetic.redact import MaskWith, mask_prose
from hermetic.text import printable

ENTRY_POINT_GROUP = "hermetic.coverage"
MAX_WHERE_CHARS = 200


class CoverageSourceError(Exception):
    """A coverage source is unknown, failed to load, could not be created, or could not be read."""


class CoverageSource(Protocol):
    def begin(self) -> None:
        """Called once, before the first test: reset what the service counts, if it can."""
        ...

    def collect(self) -> CodeCoverage:
        """Called once, after the last test: how much of the service's code ran since `begin`."""
        ...


# Given the text after `KIND=`. It should check that the place makes sense, so a wrong name
# stops the run before any test.
CoverageSourceFactory = Callable[[str], CoverageSource]


def said(text: str) -> str:
    """A plugin's error for the terminal and the record: it is told to raise with what its tool
    said, so control characters are escaped and the text is kept short."""
    return printable(text)[:MAX_ERROR_CHARS]


def load_coverage_source(value: str | None) -> tuple[str, CoverageSource] | None:
    """Build the source `--coverage KIND=WHERE` names, with its label `KIND:WHERE`; None when the
    option was not given. A run has one source.

    Built-ins win; other kinds resolve through the `hermetic.coverage` entry-point group, where an
    entry must name a CoverageSourceFactory.
    """
    if value is None:
        return None
    from hermetic.coverage.reports import (  # deferred: that module imports this one
        BUILTIN_COVERAGE_SOURCES,
    )

    kind, separator, where = value.partition("=")
    if not separator or not kind or not where:
        raise CoverageSourceError("--coverage expects KIND=WHERE, for example lcov=coverage.lcov")
    third_party = {ep.name: ep for ep in entry_points(group=ENTRY_POINT_GROUP)}
    if kind in BUILTIN_COVERAGE_SOURCES:
        factory: CoverageSourceFactory = BUILTIN_COVERAGE_SOURCES[kind]
    elif kind in third_party:
        try:
            factory = third_party[kind].load()
        except Exception as exc:  # a plugin can fail in any way at import time
            raise CoverageSourceError(
                f"coverage source {kind!r} failed to load: {said(str(exc))}"
            ) from exc
    else:
        known = ", ".join(sorted({*BUILTIN_COVERAGE_SOURCES, *third_party}))
        raise CoverageSourceError(f"unknown coverage source {kind!r} (available: {known})")
    # The record and every report show it, so it is kept short and on one line.
    if len(where) > MAX_WHERE_CHARS or not where.isprintable():
        raise CoverageSourceError(
            f"--coverage {kind}=...: what follows `=` must be printable and at most "
            f"{MAX_WHERE_CHARS} characters"
        )
    try:
        return f"{kind}:{where}", factory(where)
    except Exception as exc:  # a third-party factory can fail in any way
        raise CoverageSourceError(
            f"coverage source {kind!r} could not be created: {said(str(exc))}"
        ) from exc


def failed(label: str, reason: str) -> CodeCoverage:
    """The record of a source that could not be read: the run still has it, saying why."""
    return CodeCoverage(source=label, error=said(reason) or "no reason given")


def bounded(label: str, got: object, secrets: MaskWith) -> CodeCoverage:
    """What a source returned, made fit to record: the run's own label for the source, the run's
    credentials masked and text escaped and cut (the same rule as for an exception's text), files
    ordered by lines left unexecuted and capped. A result that carries an `error` records no
    counts, branches or files, whatever the source put there.

    Raises ValueError for anything that is not a CodeCoverage or whose counts are impossible; the
    caller records that as a failure of the source.
    """
    if not isinstance(got, CodeCoverage):
        raise ValueError(f"collect() returned {type(got).__name__}, not a CodeCoverage")
    # Rebuilt, so a model built without validation is checked all the same.
    got = CodeCoverage.model_validate(got.model_dump())

    def clean(text: str, limit: int) -> str:
        return printable(mask_prose(text, secrets))[:limit]

    tool = clean(got.tool, MAX_TOOL_CHARS) if got.tool is not None else None
    if got.error is not None:
        reason = said(mask_prose(got.error, secrets)) or "no reason given"
        return CodeCoverage(source=label, tool=tool, error=reason)
    files = sorted(got.files, key=lambda f: (f.lines_covered - f.lines_total, f.path))
    kept = [
        FileCoverage(
            path=clean(f.path, MAX_FILE_NAME_CHARS),
            lines_covered=f.lines_covered,
            lines_total=f.lines_total,
        )
        for f in files[:MAX_FILES]
    ]
    return got.model_copy(
        update={
            "source": label,
            "tool": tool,
            "files": kept,
            "files_omitted": got.files_omitted + max(0, len(files) - MAX_FILES),
        }
    )
