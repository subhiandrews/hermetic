"""The recorded shape of a run's spec coverage.

Part of the run contract (`hermetic.contract`): the run record holds it, so it imports nothing
from Hermetic.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_UNCOVERED = 50  # items listed per axis, and undocumented statuses; `*_omitted` counts the rest
MAX_FILES = 50  # per-file rows of a code coverage; `files_omitted` counts the rest
MAX_FILE_NAME_CHARS = 200
MAX_TOOL_CHARS = 100
MAX_ERROR_CHARS = 300


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True)


class Axis(_Frozen):
    """How much of one kind of thing the spec declares the run exercised.

    `covered` + `unknown` + the uncovered items (listed and omitted) make up `total`. `unknown`
    counts what the run may have exercised but its record cannot show (a request body that was
    only described, not kept); such items are never counted as covered.
    """

    covered: int
    total: int
    unknown: int = 0
    uncovered: list[str] = Field(default_factory=list)  # the first MAX_UNCOVERED, in spec order
    uncovered_omitted: int = 0


class SpecCoverage(_Frozen):
    """What a run exercised of the spec, read from the requests and answers it recorded.

    Only requests to the target count. An item is covered by evidence in the record, never by a
    guess from the test's text.
    """

    operations: Axis  # operations that were sent a request and answered
    responses: Axis  # documented (operation, status) pairs seen: `GET /pets -> 200`
    parameters: Axis  # declared parameters (operation, location, name) sent at least once
    # The same, by location (path, query, header, cookie); only those the spec declares.
    parameters_by_location: dict[str, Axis] = Field(default_factory=dict)
    body_fields: Axis  # top-level fields of JSON request bodies, as `operation: field`
    # Security schemes some operation requires, for which a request was sent to a protected
    # operation with no credential on purpose.
    security: Axis
    # Statuses answered that the spec does not declare for the operation, like `GET /pets -> 418`.
    undocumented: list[str] = Field(default_factory=list)
    undocumented_omitted: int = 0


def percent(axis: Axis) -> float | None:
    """The covered share of an axis, 0 to 100; None when the spec declares none of it.

    A stored axis that breaks the counts (see `axis_problem`) is read, not refused, so the share
    is clamped rather than shown above 100 or below 0.
    """
    if axis.total <= 0:
        return None
    # Decided before dividing, so a stored count too large for a float still reads.
    if axis.covered >= axis.total:
        return 100.0
    if axis.covered <= 0:
        return 0.0
    return round(100 * axis.covered / axis.total, 1)


def axis_problem(axis: Axis) -> str | None:
    """What is wrong with an axis's counts, or None when they hold together.

    Checked when a record is received (the ingest route), never when one is read: the models
    stay lenient so a run stored before the check is still shown. The rules are the ones the CLI
    always meets (it makes `covered` + `unknown` + the listed and omitted uncovered items equal
    `total`), relaxed to "at most" so a count left out is not an error: no count is negative,
    and what is counted does not exceed `total`.
    """
    counts = (axis.covered, axis.total, axis.unknown, axis.uncovered_omitted)
    if any(count < 0 for count in counts):
        return "a count is negative"
    if axis.covered > axis.total:
        return "covered exceeds total"
    if len(axis.uncovered) > MAX_UNCOVERED:
        return "more uncovered items are listed than an axis lists"
    if axis.covered + axis.unknown + len(axis.uncovered) + axis.uncovered_omitted > axis.total:
        return "covered, unknown and uncovered items exceed total"
    return None


def spec_coverage_problems(coverage: SpecCoverage) -> list[tuple[list[str], str]]:
    """Every axis of `coverage` whose counts break `axis_problem`, and what is wrong with the
    undocumented statuses (a negative count, too many listed), as `(location, message)`.

    The location is relative to the run record and names only declared fields: a location key
    is client input, so the `parameters_by_location` entries share one `*`.
    """
    axes: list[tuple[list[str], Axis]] = [
        (["spec_coverage", name], getattr(coverage, name))
        for name in ("operations", "responses", "parameters", "body_fields", "security")
    ]
    axes.extend(
        (["spec_coverage", "parameters_by_location", "*"], axis)
        for axis in coverage.parameters_by_location.values()
    )
    problems = ((loc, axis_problem(axis)) for loc, axis in axes)
    found = [(loc, msg) for loc, msg in problems if msg is not None]
    if coverage.undocumented_omitted < 0:
        found.append((["spec_coverage", "undocumented_omitted"], "a count is negative"))
    if len(coverage.undocumented) > MAX_UNCOVERED:
        message = "more undocumented statuses are listed than a record lists"
        found.append((["spec_coverage", "undocumented"], message))
    return found


class FileCoverage(_Frozen):
    """The lines of one source file a run executed, as the service's own report counts them."""

    path: str
    lines_covered: int = Field(ge=0)
    lines_total: int = Field(ge=0)

    @model_validator(mode="after")
    def _covered_within_total(self) -> FileCoverage:
        if self.lines_covered > self.lines_total:
            raise ValueError("lines_covered exceeds lines_total")
        return self


class CodeCoverage(_Frozen):
    """How much of the service's own code ran while the suite did, read from a report the
    service wrote (see `coverage/sources.py`).

    It shows that code ran, not that anything checked what it did. When the source failed,
    `error` says why and the counts are zero, with no branches or files (`bounded` makes it so):
    the run is still recorded.
    """

    source: str  # `KIND:WHERE`, as the run was told to read it
    tool: str | None = None  # what wrote the report, as it names itself (coverage.py, JaCoCo, ...)
    lines_covered: int = Field(default=0, ge=0)
    lines_total: int = Field(default=0, ge=0)
    branches_covered: int | None = Field(default=None, ge=0)  # None when the report has none
    branches_total: int | None = Field(default=None, ge=0)
    # The files with the most lines left unexecuted first, at most MAX_FILES.
    files: list[FileCoverage] = Field(default_factory=list)
    files_omitted: int = Field(default=0, ge=0)
    error: str | None = None

    @model_validator(mode="after")
    def _counts_are_consistent(self) -> CodeCoverage:
        if self.lines_covered > self.lines_total:
            raise ValueError("lines_covered exceeds lines_total")
        if (self.branches_covered is None) != (self.branches_total is None):
            raise ValueError("branches_covered and branches_total go together")
        if (
            self.branches_covered is not None
            and self.branches_total is not None
            and self.branches_covered > self.branches_total
        ):
            raise ValueError("branches_covered exceeds branches_total")
        return self


def lines_percent(coverage: CodeCoverage) -> float | None:
    """The share of lines executed, 0 to 100; None when the source failed or counted no line."""
    if coverage.error is not None or coverage.lines_total == 0:
        return None
    return round(100 * coverage.lines_covered / coverage.lines_total, 1)


class RunCoverage(_Frozen):
    """Everything the dashboard shows about what a run covered, one field per kind.

    A field is None when the run has none of that kind (it was recorded before the feature, or
    no spec was given).
    """

    spec: SpecCoverage | None = None
    code: CodeCoverage | None = None
