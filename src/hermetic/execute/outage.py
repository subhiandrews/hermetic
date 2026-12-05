"""Find where the target stopped answering during a run, and what it was asked at that moment.

A test that crashes the service makes the tests after it fail for a reason none of them shows:
each only sees a refused connection. An outage ties them together. It starts at the first
request the target left without an answer (the connection was dropped, or nothing accepted it)
and ends at the next request that was answered. A request that only timed out starts none: a
slow answer is not a missing service.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta

from hermetic.contract.record import Exchange, Outage, TestResult
from hermetic.logs import LogSource
from hermetic.logs.attach import GRACE, LogBudget, run_traces
from hermetic.redact import MaskWith
from hermetic.report.curl import build_curl

MAX_OUTAGES = 5  # recorded for one run: a service that flaps all run long is one finding
MAX_OUTAGE_TESTS = 20  # failed tests named for one outage; the rest are counted
_GONE = ("dropped", "unreachable")


class _Open:
    """An outage being followed: its first request, and what has gone unanswered since."""

    def __init__(self, result: TestResult, request: Exchange) -> None:
        self.result = result
        self.request = request
        self.unanswered = 0
        self.failed: dict[str, None] = {}  # ids, in the order the tests ran

    def miss(self, result: TestResult) -> None:
        self.unanswered += 1
        if result.status in ("failed", "error"):
            self.failed.setdefault(result.test_id)

    def close(self, answered_again_at: str | None) -> Outage:
        return Outage(
            test_id=self.result.test_id,
            operation_id=self.result.operation_id,
            request=self.request,
            curl=build_curl(self.request),
            unanswered=self.unanswered,
            failed=len(self.failed),
            failed_tests=list(self.failed)[:MAX_OUTAGE_TESTS],
            started_at=self.request.sent_at or self.result.started_at,
            answered_again_at=answered_again_at,
            trace_id=self.result.trace_id,
        )


def find_outages(results: list[TestResult]) -> list[Outage]:
    """The run's outages, in order. `results` are in the order the tests ran."""
    outages: list[Outage] = []
    current: _Open | None = None
    for result in results:
        for exchange in result.exchanges:
            if exchange.no_response in _GONE:
                if current is None:
                    if len(outages) == MAX_OUTAGES:
                        return outages
                    current = _Open(result, exchange)
                current.miss(result)
            elif exchange.status_code is not None and current is not None:
                outages.append(current.close(exchange.sent_at or result.started_at))
                current = None
    if current is not None:
        outages.append(current.close(None))
    return outages


def attach_outage_logs(
    outages: list[Outage],
    results: list[TestResult],
    sources: Mapping[str, LogSource],
    secrets: MaskWith,
    budget: LogBudget,
) -> list[Outage]:
    """Each outage with what the sources printed around it: from the start of the test that
    was running when the target went quiet (what led up to it) to the request that was next
    answered (so its restart is there), or to a moment after the run's last test when none
    was. `budget` is the run's: a source that fails here is not asked again, here or for the
    failing tests, and what is kept here counts towards the run's total."""
    if not sources:
        return outages
    starts = {r.test_id: r.started_at for r in results if r.started_at is not None}
    traces = run_traces(results)
    ends = [r.finished_at for r in results if r.finished_at is not None]
    with_logs: list[Outage] = []
    for outage in outages:
        since = starts.get(outage.test_id) or outage.started_at
        last = max(ends) if ends else None
        until = outage.answered_again_at or last
        if since is None or until is None:  # a record with no times: nothing to ask for
            with_logs.append(outage)
            continue
        # Up to the request that was answered, and no further: what follows belongs to the
        # tests after it. With no such request, a moment past the last test.
        tail = GRACE if outage.answered_again_at is None else timedelta(0)
        window = (datetime.fromisoformat(since), datetime.fromisoformat(until) + tail)
        logs = [
            budget.take(label, source, *window, secrets, traces)
            for label, source in sources.items()
        ]
        with_logs.append(outage.model_copy(update={"logs": logs}))
    return with_logs
