"""Reading one run's results in pieces: what every store answers, here done on a whole record.

The file store reads the run and uses these; the SQL store does the same in queries and shares
only the cap on curl commands.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence

from hermetic.contract.record import (
    MAX_CURL_CHARS,
    MAX_CURLS,
    Cause,
    FailedCurl,
    FailedCurls,
    ResultsPage,
    ResultSummary,
    StatusCounts,
    TestResult,
    TestStatus,
)
from hermetic.history.store import ResultNotFoundError

FAILING: tuple[TestStatus, ...] = ("failed", "error")  # what a view calls "failed"
_PAYLOAD = {"exchanges", "logs", "curl", "warnings"}


def summarize_result(result: TestResult, position: int) -> ResultSummary:
    """The result without its payload, as the run's `position`th."""
    return ResultSummary(position=position, **result.model_dump(exclude=_PAYLOAD))


def results_page(
    results: Sequence[TestResult],
    *,
    statuses: Sequence[TestStatus] | None,
    cause: Cause | None,
    limit: int,
    offset: int,
) -> ResultsPage:
    """A page of `results` that have one of `statuses` and `cause` (None, or no statuses: any)."""
    counts = StatusCounts(
        passed=sum(1 for r in results if r.status == "passed"),
        failed=sum(1 for r in results if r.status == "failed"),
        error=sum(1 for r in results if r.status == "error"),
        skipped=sum(1 for r in results if r.status == "skipped"),
    )
    matching = [
        (position, result)
        for position, result in enumerate(results)
        if (not statuses or result.status in statuses) and (cause is None or result.cause == cause)
    ]
    return ResultsPage(
        items=[summarize_result(r, position) for position, r in matching[offset : offset + limit]],
        total=len(matching),
        offset=offset,
        limit=limit,
        counts=counts,
    )


def failed_curls(results: Sequence[TestResult], cause: Cause | None) -> FailedCurls:
    """The curl commands of the failed and errored `results`, of `cause` if given."""
    return capped_curls(
        FailedCurl(test_id=result.test_id, cause=result.cause, curl=result.curl)
        for result in results
        if result.status in FAILING and result.curl and (cause is None or result.cause == cause)
    )


def capped_curls(found: Iterable[FailedCurl], total: int | None = None) -> FailedCurls:
    """`found` cut at MAX_CURLS commands and MAX_CURL_CHARS characters, keeping the first ones.

    `total` is how many matched when `found` is already limited; without it, `found` is all."""
    items: list[FailedCurl] = []
    size = 0
    count = 0
    for item in found:
        count += 1
        size += len(item.curl)
        # Once one is left out, every later one is too: the list stays a prefix of the run.
        if len(items) == count - 1 and len(items) < MAX_CURLS and size <= MAX_CURL_CHARS:
            items.append(item)
    matched = count if total is None else total
    return FailedCurls(items=items, total=matched, truncated=len(items) < matched)


def find_result(results: Sequence[TestResult], test_id: str) -> TestResult:
    """The result of `test_id` (the first, should a run hold two), or ResultNotFoundError."""
    for result in results:
        if result.test_id == test_id:
            return result
    raise ResultNotFoundError("no such result")
