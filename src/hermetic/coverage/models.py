"""The recorded shape of a run's spec coverage.

Kept apart from `spec.py` (which reads `hermetic.history`) so the run record can hold it
without an import cycle.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

MAX_UNCOVERED = 50  # uncovered items listed per axis; `uncovered_omitted` counts the rest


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


class RunCoverage(_Frozen):
    """Everything the dashboard shows about what a run covered, one field per kind.

    A field is None when the run has none of that kind (it was recorded before the feature, or
    no spec was given).
    """

    spec: SpecCoverage | None = None
