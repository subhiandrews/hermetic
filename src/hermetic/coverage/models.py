"""The recorded shape of a run's spec coverage.

Kept apart from `spec.py` (which reads `hermetic.history`) so the run record can hold it
without an import cycle.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field, model_validator

MAX_UNCOVERED = 50  # uncovered items listed per axis; `uncovered_omitted` counts the rest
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
    """The covered share of an axis, 0 to 100; None when the spec declares none of it."""
    return None if axis.total == 0 else round(100 * axis.covered / axis.total, 1)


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
