"""Put what the service printed while a failing test ran on that test's result.

Tests run one at a time, so the lines of a test are those between its start and its end. That is
as exact as the clocks agree and as the service flushes its output: a line the service wrote
late, or one from a background job, can land in a neighbouring test's window.
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from hermetic.contract.record import LogExcerpt, TestResult
from hermetic.logs.sources import MAX_ERROR_CHARS, LogSource
from hermetic.redact import MaskWith, mask_prose
from hermetic.text import printable
from hermetic.trace import mark_lines

MAX_LOG_LINES = 200
MAX_LOG_CHARS = 32 * 1024
# A run where everything fails must not read, or keep, without end. The count bounds the reads
# (each is a command, one after another); the total bounds what the record and every report
# carry, and is what stops first when the service prints a lot.
MAX_TESTS_WITH_LOGS = 200
MAX_RUN_LOG_BYTES = 2 * 1024 * 1024
GRACE = timedelta(seconds=1)  # for a line printed just after the response was sent


@dataclass
class LogBudget:
    """What one run has spent reading logs, shared by everything in the run that reads them.

    A source that could not be read is not asked again: one that hangs would otherwise hold
    the end of the run for its whole timeout at every read. What is kept is counted: the
    outages are read first, a few at most, and the failing tests then stop at the run's total
    with what the outages took already in it.
    """

    unreadable: set[str] = field(default_factory=set)
    kept: int = 0  # bytes of log text kept so far, as UTF-8

    def take(
        self,
        label: str,
        source: LogSource,
        since: datetime,
        until: datetime,
        secrets: MaskWith,
        traces: Mapping[str, str] | None = None,
    ) -> LogExcerpt:
        """Read one window from one source, unless that source has already failed."""
        if label in self.unreadable:
            again = "this source failed earlier in the run and was not asked again"
            return LogExcerpt(source=label, text="", error=again)
        excerpt = read_excerpt(label, source, since, until, secrets, traces)
        if excerpt.error is not None:
            self.unreadable.add(label)
        self.kept += len(excerpt.text.encode("utf-8"))
        return excerpt


def attach_logs(
    results: list[TestResult],
    sources: Mapping[str, LogSource],
    secrets: MaskWith,
    budget: LogBudget | None = None,
) -> list[TestResult]:
    """Return `results` with each source's lines on every failed or errored test.

    `budget` is the run's, when something else read logs before this (the outages).

    Meant to be called once the tests are over, so output the service flushed late has arrived
    and `secrets` holds every credential the run saw. A source that cannot be read never fails
    the run: the excerpt says why, and that source is left alone for the tests after it. A
    result with no times (a collection error, a response check) is left alone.
    """
    attached: list[TestResult] = []
    read = 0
    budget = budget if budget is not None else LogBudget()
    traces = run_traces(results)
    starts = sorted(
        datetime.fromisoformat(r.started_at) for r in results if r.started_at is not None
    )
    for result in results:
        if (
            not sources
            or result.status not in ("failed", "error")
            or result.started_at is None
            or result.finished_at is None
        ):
            attached.append(result)
            continue
        if read == MAX_TESTS_WITH_LOGS or budget.kept >= MAX_RUN_LOG_BYTES:
            # A report puts "Not read:" before an excerpt's error, so neither reason repeats it.
            reason = (
                f"logs are kept for the first {MAX_TESTS_WITH_LOGS} failing tests"
                if read == MAX_TESTS_WITH_LOGS
                else f"the {MAX_RUN_LOG_BYTES // (1024 * 1024)} MiB of logs a run keeps are used up"
            )
            excerpts = [LogExcerpt(source=label, text="", error=reason) for label in sources]
        else:
            read += 1
            since = datetime.fromisoformat(result.started_at)
            until = datetime.fromisoformat(result.finished_at) + GRACE
            # The moment after the test is kept only until the next test starts: in a suite
            # whose tests take milliseconds, a whole second holds the lines of dozens of them.
            following = bisect_right(starts, since)
            if following < len(starts):
                until = min(until, starts[following])
            excerpts = [
                budget.take(label, source, since, until, secrets, traces)
                for label, source in sources.items()
            ]
        attached.append(result.model_copy(update={"logs": excerpts}))
    return attached


def _shown(line: str) -> str:
    """One line with its control characters escaped, except the tab.

    A stack trace indents its frames with tabs. A tab cannot start a control sequence (it only
    advances the cursor), so it is kept as it is and not shown as `\\t`.
    """
    return "\t".join(printable(part) for part in line.split("\t"))


def run_traces(results: list[TestResult]) -> dict[str, str]:
    """Each trace id the run sent, to the test that sent it."""
    return {r.trace_id: r.test_id for r in results if r.trace_id is not None}


def read_excerpt(
    label: str,
    source: LogSource,
    since: datetime,
    until: datetime,
    secrets: MaskWith,
    traces: Mapping[str, str] | None = None,
) -> LogExcerpt:
    """One window of one source, made safe to show; `traces` (trace id -> test id) marks the
    lines that carry one."""
    try:
        window = source.read(since, until)
        lines = [
            line.text
            for line in window.lines
            # A source may hand back more than it was asked for; one with no time is kept.
            if line.at is None or since <= line.at <= until
        ]
    except Exception as exc:  # a third-party source can fail in any way
        # Masked before the cut, as below: an error can quote what the service printed.
        said = printable(mask_prose(str(exc), secrets))[:MAX_ERROR_CHARS]
        return LogExcerpt(source=label, text="", error=said or type(exc).__name__)
    truncated = window.truncated or len(lines) > MAX_LOG_LINES
    # The end is kept: what went wrong is usually the last thing printed. Masked before the
    # cut by size, because a credential that straddles the cut would no longer match.
    masked = mask_prose("\n".join(lines[-MAX_LOG_LINES:]), secrets)
    text = "\n".join(_shown(line) for line in masked.split("\n"))
    if len(text) > MAX_LOG_CHARS:
        truncated = True
        text = text[-MAX_LOG_CHARS:]
        text = text.partition("\n")[2] or text  # not from the middle of a line, unless it is one
    # On the text as it is shown, so a mark's index is a line of it.
    marks = mark_lines(text, traces or {})
    return LogExcerpt(source=label, text=text, truncated=truncated, marks=marks)
