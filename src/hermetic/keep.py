"""Which request and response bodies and log lines a record keeps.

Bodies and logs can hold personal data, which masking (it looks for credentials) leaves as it is,
so by default only what explains a failure is kept. Applied to a finished record, after everything
that reads the bodies (causes, coverage, masking) has run.
"""

from __future__ import annotations

from typing import Literal, get_args

from hermetic.contract.load import MAX_TEXT, LoadExemplar, LoadRun
from hermetic.contract.record import Exchange, Outage, RunRecord, TestResult
from hermetic.history.results import FAILING
from hermetic.load.series import error_class
from hermetic.report.curl import build_curl

KeepBodies = Literal["failures", "all", "none"]
KEEP_CHOICES: tuple[str, ...] = get_args(KeepBodies)
DEFAULT_KEEP: KeepBodies = "failures"


def parse_keep(value: str) -> KeepBodies:
    """The choice `value` names; empty, as an unset variable in a compose file is, the default."""
    if not value:
        return DEFAULT_KEEP
    for choice in get_args(KeepBodies):
        if value == choice:
            return choice  # type: ignore[no-any-return]
    raise ValueError(f"--keep-bodies is one of {', '.join(KEEP_CHOICES)}: {value}")


def _without_bodies(exchange: Exchange) -> Exchange:
    sent, received = exchange.request_body is not None, exchange.response_body is not None
    if not sent and not received:
        return exchange
    return exchange.model_copy(
        update={
            "request_body": None,
            "response_body": None,
            "request_body_dropped": sent or exchange.request_body_dropped,
            "response_body_dropped": received or exchange.response_body_dropped,
        }
    )


def _curl_again(curl: str | None, exchange: Exchange | None) -> str | None:
    """The curl of a trimmed request, built again from it. What was sent is never kept: it may
    carry a body whatever the exchange beside it says, and a server cannot tell. None when there
    was no curl, or there is no request to build one from."""
    if curl is None or exchange is None:
        return None
    return build_curl(_without_bodies(exchange))


def _result(result: TestResult, keep: KeepBodies) -> TestResult:
    if keep == "failures" and result.status in FAILING:
        return result
    last = result.exchanges[-1] if result.exchanges else None
    return result.model_copy(
        update={
            "exchanges": [_without_bodies(e) for e in result.exchanges],
            "logs": [],
            "curl": _curl_again(result.curl, last),
        }
    )


def _outage(outage: Outage) -> Outage:
    return outage.model_copy(
        update={
            "request": _without_bodies(outage.request),
            "curl": _curl_again(outage.curl, outage.request),
            "logs": [],
        }
    )


def trim_run(record: RunRecord, keep: KeepBodies) -> RunRecord:
    """The record with what `keep` allows. `failures`: bodies and logs of failed and errored
    tests, and of an outage, which is a failure whatever its test's status."""
    if keep == "all":
        return record
    update: dict[str, object] = {"results": [_result(r, keep) for r in record.results]}
    if keep == "none":
        update["outages"] = [_outage(o) for o in record.outages]
    return record.model_copy(update=update)


def _exemplar(exemplar: LoadExemplar, keep: KeepBodies) -> LoadExemplar:
    exchange = exemplar.exchange
    # The slowest request is kept for its time, and is often a success.
    if keep == "failures" and error_class(exchange.status_code, exchange.no_response):
        return exemplar
    curl = _curl_again(exemplar.curl, exchange)
    return exemplar.model_copy(
        update={
            "exchange": _without_bodies(exchange),
            # `model_copy` checks nothing, so the record's limit is kept here.
            "curl": curl if curl is None or len(curl) <= MAX_TEXT else None,
        }
    )


def trim_load(run: LoadRun, keep: KeepBodies) -> LoadRun:
    """The load run with what `keep` allows. `failures`: the bodies of failed requests, and the
    log lines, which are those of a breach."""
    if keep == "all":
        return run
    update: dict[str, object] = {"exemplars": [_exemplar(e, keep) for e in run.exemplars]}
    if keep == "none":
        update["log_excerpts"] = []
    return run.model_copy(update=update)
