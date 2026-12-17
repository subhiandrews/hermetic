"""Load runs: what one non-functional run (stress, soak, ...) produced.

A load run is its own record, not a part of `RunRecord`: it holds time series and findings, not
test results. It may name the functional run it came with (`parent_run_id`). Within a version the
record changes additively with defaults, like `RunRecord`.
"""

from __future__ import annotations

import math
import statistics
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from hermetic.contract.record import Exchange, LogExcerpt
from hermetic.contract.service import SERVICE_PATTERN

# `kind` is a plain string, not a Literal, so a new kind is an additive change that an older reader
# still parses. Known kinds: stress, soak, concurrency, recovery, volume.
# `stopped_because` is a plain string too. Known values: completed (the profile ran to its end),
# budget (the time box ran out), breakpoint_found (a break was confirmed, or a second level broke),
# drift_confirmed (a soak saw a conclusive slope), outage (the service stopped answering),
# interrupted (the user stopped it), generator_limit (the load could not be sent as fast as asked,
# so the rates above what was sent were not tested), recovered (a restart run saw the service back
# within its limits), unhealthy (it was over them before anything was killed, so nothing was).
# A volume run ends as completed, budget (the time ran out before a list's end) or interrupted; one
# that completed is still `partial` when, before a list's end, a later page was refused or was not
# JSON, or any page was too large or compressed. A concurrency run ends as completed, budget (a
# write was not tried in time) or interrupted.

# Caps on the lists of one record. A producer cuts to them and counts what it left out in
# `series_omitted`, `samples_omitted` and `findings_omitted`; a record past a cap is refused.
MAX_SERIES = 3600  # one-second buckets; a run is timeboxed, so this is an hour at most
MAX_SAMPLES = 7200
MAX_FINDINGS = 50
MAX_EXEMPLARS = 20
MAX_LOG_EXCERPTS = 10
DEFAULT_LOAD_LIMIT = 100  # a page of load runs, unless the caller asks for another size
MAX_LOAD_LIMIT = 500


# Widths of the `load_runs` columns the stores keep these in: a longer value would be refused by
# PostgreSQL, so the model refuses it first, and the file and SQL stores accept the same records.
MAX_KIND = 32
MAX_STOPPED_BECAUSE = 32
MAX_STARTED_AT = 40
MAX_PARENT_RUN_ID = 128
MAX_LOAD_ID = 128
MAX_SHAPE = 32  # of a profile's shape in a summary; the record's own field has no limit
NAME_PATTERN = r"^[a-z][a-z0-9_]*$"  # a kind or a stop reason: a word, so not a place for free text
RUN_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_.-]*$"  # as `is_valid_run_id` reads an id
# Free text is bounded so one record has a size, not only a number of items.
MAX_TITLE = 300
MAX_TEXT = 2000
MAX_ITEMS = 50  # entries in one small list or map: operations, evidence, causes, error classes

Title = Annotated[str, StringConstraints(max_length=MAX_TITLE)]
Text = Annotated[str, StringConstraints(max_length=MAX_TEXT)]


class _Frozen(BaseModel):
    # NaN and infinity cannot be stored as JSON by every database, and mean nothing here.
    model_config = ConfigDict(frozen=True, allow_inf_nan=False)


class LoadSLO(_Frozen):
    """The limits a step must stay within; None: that limit is not checked."""

    p99_ms: float | None = None
    error_rate: float | None = None  # a fraction, 0.01 is 1%


class LoadProfile(_Frozen):
    """What was asked for, enough to run it again."""

    shape: str  # `ramp`, `step` or `soak`
    start_rps: float = 0
    max_rps: float = 0
    step_seconds: float = 0
    hold_seconds: float = 0
    max_concurrency: int = 0
    slo: LoadSLO = Field(default_factory=LoadSLO)
    operations: list[Title] = Field(
        default_factory=list, max_length=MAX_ITEMS
    )  # `GET /pets`, the mix that was sent
    writes: bool = False  # whether the mix could change data
    # The command line that reproduces it, secrets as variable names. It must be a shell line
    # (readable by shell word splitting): the server refuses one it cannot read to mask.
    command: Text | None = None


class LoadBucket(_Frozen):
    """One second of traffic."""

    second: int  # offset from the start of the run
    sent: int = 0
    completed: int = 0
    p50_ms: float | None = None
    p95_ms: float | None = None
    p99_ms: float | None = None
    # Errors by class: an HTTP status as text (`503`) or a no-response class (`timeout`).
    errors: dict[Title, int] = Field(default_factory=dict, max_length=MAX_ITEMS)
    in_flight: int = 0
    target_rps: float = 0  # what the profile asked for in this second


class ResourceSample(_Frozen):
    """One reading from a metrics source, such as a container's memory."""

    second: int
    name: Title  # `memory_bytes`, `cpu_percent`, `connections`
    value: float
    source: Title | None = None  # as the run named it: KIND:WHERE


class LoadFinding(_Frozen):
    """A diagnosis: what happened, the evidence, and how to see it again."""

    kind: (
        Title  # `breakpoint`, `latency_knee`, `error_spike`, `no_recovery`, `drift`, `outage`, ...
    )
    title: Title  # one line
    detail: Text = ""  # a few lines: what moved first, by how much
    at_second: int | None = None  # where in the run it began
    evidence: list[Title] = Field(
        default_factory=list, max_length=MAX_ITEMS
    )  # short facts the rule used
    probable_causes: list[Title] = Field(
        default_factory=list, max_length=MAX_ITEMS
    )  # ideas, not conclusions
    # The command that goes from the starting rate to the failing one: a shell line, as
    # `LoadProfile.command`.
    repro: Text | None = None
    exemplar: int | None = None  # index into `LoadRun.exemplars`, when one shows it
    confidence: Title | None = None  # how sure it is, when it is not confirmed


class LoadExemplar(_Frozen):
    """One request kept in full because it shows a failure or the slowest case. Masked."""

    reason: Title  # `first 503`, `slowest`, `first timeout`
    exchange: Exchange
    trace_id: str | None = None
    curl: Text | None = None
    at_second: int | None = None

    @field_validator("exchange")
    @classmethod
    def _finite(cls, exchange: Exchange) -> Exchange:
        # Exchange allows NaN; a load run does not (it would be stored as null and unreadable).
        if not math.isfinite(exchange.duration_ms):
            raise ValueError("duration_ms must be a finite number")
        return exchange


class LoadRun(_Frozen):
    """One non-functional run."""

    schema_version: int = 1
    load_id: str = Field(max_length=MAX_LOAD_ID)
    service: str = Field(pattern=SERVICE_PATTERN)
    kind: str = Field(max_length=MAX_KIND, pattern=NAME_PATTERN)
    parent_run_id: str | None = Field(
        default=None, max_length=MAX_PARENT_RUN_ID, pattern=RUN_ID_PATTERN
    )
    target: Text
    started_at: str = Field(max_length=MAX_STARTED_AT)  # ISO 8601, UTC
    finished_at: str | None = Field(default=None, max_length=MAX_STARTED_AT)
    tool_version: str = Field(default="", max_length=64)
    budget_s: float  # the time box the run was given
    elapsed_s: float = 0  # what it used
    partial: bool = False  # cut short, so the record is incomplete
    stopped_because: str = Field(
        default="completed", max_length=MAX_STOPPED_BECAUSE, pattern=NAME_PATTERN
    )
    profile: LoadProfile
    series: list[LoadBucket] = Field(default_factory=list, max_length=MAX_SERIES)
    samples: list[ResourceSample] = Field(default_factory=list, max_length=MAX_SAMPLES)
    findings: list[LoadFinding] = Field(default_factory=list, max_length=MAX_FINDINGS)
    exemplars: list[LoadExemplar] = Field(default_factory=list, max_length=MAX_EXEMPLARS)
    log_excerpts: list[LogExcerpt] = Field(default_factory=list, max_length=MAX_LOG_EXCERPTS)
    # What a reader should know before trusting the figures: operations not loaded, a token that
    # could not be replaced.
    notes: list[Text] = Field(default_factory=list, max_length=MAX_ITEMS)
    # How much of each capped list was left out, so a reader knows the record is cut.
    series_omitted: int = 0
    samples_omitted: int = 0
    findings_omitted: int = 0


class LoadSummary(_Frozen):
    """What a list shows of a load run."""

    load_id: str
    service: str
    kind: str
    parent_run_id: str | None
    started_at: str
    elapsed_s: float
    budget_s: float
    partial: bool
    stopped_because: str
    findings: int
    peak_rps: float  # the most requests completed in a second without an error, 0 if none
    first_finding: str | None  # the title of the first finding, for a list row
    # What a chart over many runs needs, so it reads no whole record. All None from an older server
    # or for a run saved before them and not yet filled in (`hermetic db upgrade` fills them).
    shape: str | None = None  # `LoadProfile.shape`, with the rates below: what was asked
    start_rps: float | None = None
    max_rps: float | None = None
    p99_typical_ms: float | None = None  # the median of the per-second p99s
    p99_worst_ms: float | None = None
    error_rate: float | None = None  # errors as a fraction of answered requests, 0.01 is 1%
    memory_start_bytes: float | None = None  # the first and last memory sample of one source
    memory_end_bytes: float | None = None


def summarize_load(run: LoadRun) -> LoadSummary:
    clean = [b.completed for b in run.series if not b.errors]
    p99s = [b.p99_ms for b in run.series if b.p99_ms is not None]
    completed = sum(b.completed for b in run.series)
    errors = sum(sum(b.errors.values()) for b in run.series)
    memory = sorted((s for s in run.samples if s.name == "memory_bytes"), key=lambda s: s.second)
    # With several sources, the one sampled first: two services' memory is not one line.
    memory = [s for s in memory if s.source == memory[0].source]
    return LoadSummary(
        load_id=run.load_id,
        service=run.service,
        kind=run.kind,
        parent_run_id=run.parent_run_id,
        started_at=run.started_at,
        elapsed_s=run.elapsed_s,
        budget_s=run.budget_s,
        partial=run.partial,
        stopped_because=run.stopped_because,
        findings=len(run.findings),
        peak_rps=float(max(clean, default=0)),
        first_finding=run.findings[0].title if run.findings else None,
        shape=run.profile.shape[:MAX_SHAPE],  # a list row stays small whatever a client sent
        start_rps=run.profile.start_rps,
        max_rps=run.profile.max_rps,
        p99_typical_ms=statistics.median(p99s) if p99s else None,
        p99_worst_ms=max(p99s, default=None),
        error_rate=errors / completed if completed else None,
        memory_start_bytes=memory[0].value if memory else None,
        memory_end_bytes=memory[-1].value if memory else None,
    )
