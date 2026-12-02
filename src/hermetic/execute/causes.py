"""Whose fault a test that did not pass most likely is, read from its requests against the spec.

A run of a hundred failures is read by the few reasons behind them, not one by one. This is a
heuristic, in code, over what was recorded: the requests a test made, the operation each one
matches in the spec, and the statuses that operation declares. First match wins:

1. `service`: the last request got a 5xx, or no answer (the connection was dropped, or nothing
   accepted it). First, so a fault of the service is never hidden behind a refused setup the
   test went on past.
2. `test`: a request to another operation, made before the test's own operation was called,
   was refused (4xx): the test could not set up what it needed. A skipped test counts too,
   since such tests often skip when their setup fails.
3. `undocumented`: the last answer has a status the spec does not declare for its operation.
4. `expectation`: a failed test whose last answer has a status the spec declares, so the spec
   allows it and the test expected something else: a person decides which is right.

Anything else (a skip that tells nothing, a test that made no request) has no cause.

A `service` fault also carries the error the service logged while the test ran, when the run
read its logs (`logs/signature.py`): a hundred 500s are told apart by what the service hit.
"""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlsplit

from hermetic.history.models import (
    RESPONSE_CHECK_PREFIX,
    Cause,
    CauseGroup,
    Exchange,
    TestResult,
)
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation
from hermetic.logs.signature import error_signature
from hermetic.routes import Routes, declared_response

MAX_GROUP_TESTS = 3  # test ids named in a group; the rest are counted
MAX_GROUPS = 20
_UNLISTED = "an operation the spec does not list"
_ORDER: dict[Cause, int] = {"service": 0, "test": 1, "undocumented": 2, "expectation": 3}


def label_causes(results: list[TestResult], model: ServiceModel, target: str) -> list[TestResult]:
    """`results` with a cause on each failed, errored or skipped test that has one."""
    routes = Routes(model, target)
    return [_labelled(result, routes) for result in results]


def group_causes(results: Iterable[TestResult]) -> tuple[list[CauseGroup], int]:
    """The labelled tests grouped by cause and answer, the largest group first, and how many
    smaller groups were left out past `MAX_GROUPS`. Service faults are split by the error the
    service logged, when there is one."""
    groups: dict[tuple[Cause, str | None, int | None, str | None], list[TestResult]] = {}
    for result in results:
        if result.cause is None:
            continue
        # A setup failure is one fault per setup operation; the others are one per status.
        operation = result.cause_operation if result.cause == "test" else None
        key = (result.cause, operation, result.cause_status, result.cause_signature)
        groups.setdefault(key, []).append(result)
    ordered = sorted(
        groups.items(), key=lambda item: (-len(item[1]), _ORDER[item[0][0]], str(item[0]))
    )
    kept = [
        CauseGroup(
            cause=cause,
            status=status,
            operation=operation,
            operations=len({r.cause_operation for r in members}),
            tests=len(members),
            test_ids=[r.test_id for r in members[:MAX_GROUP_TESTS]],
            signature=signature,
        )
        for (cause, operation, status, signature), members in ordered[:MAX_GROUPS]
    ]
    return kept, len(ordered) - len(kept)


def _labelled(result: TestResult, routes: Routes) -> TestResult:
    if (
        result.status not in ("failed", "error", "skipped")
        or not result.exchanges
        or result.test_id.startswith(RESPONSE_CHECK_PREFIX)
    ):
        return result
    found = _cause(result, routes)
    if found is None:
        return result
    cause, detail, operation, status = found
    signature = error_signature(result.logs, result.test_id) if cause == "service" else None
    return result.model_copy(
        update={
            "cause": cause,
            "cause_detail": detail,
            "cause_operation": operation,
            "cause_status": status,
            "cause_signature": signature,
        }
    )


def _operation(routes: Routes, exchange: Exchange) -> Operation | None:
    return routes.operation_for(exchange.method, urlsplit(exchange.url).path)


def _cause(result: TestResult, routes: Routes) -> tuple[Cause, str, str | None, int | None] | None:
    last = result.exchanges[-1]
    operation = _operation(routes, last)
    name = operation.operation_id if operation is not None else None
    shown = name or _UNLISTED
    status = last.status_code
    if status is not None and status >= 500:
        return "service", f"{shown} answered {status}", name, status
    if status is None and last.no_response in ("dropped", "unreachable"):
        return "service", f"{shown} got no answer ({last.no_response})", name, None
    setup = _refused_setup(result, routes)
    if setup is not None:
        return setup
    if operation is None or status is None:
        return None
    if declared_response(operation, status) is None:
        detail = f"{shown} answered {status}, a status the spec does not declare for it"
        return "undocumented", detail, name, status
    if result.status == "failed":
        detail = f"{shown} answered {status}, which the spec declares: check what the test expected"
        return "expectation", detail, name, status
    return None


def _refused_setup(
    result: TestResult, routes: Routes
) -> tuple[Cause, str, str | None, int | None] | None:
    """The first request to another operation, before the test called its own, refused with 4xx."""
    if result.operation_id is not None:
        for exchange in result.exchanges:
            operation = _operation(routes, exchange)
            if operation is not None and operation.operation_id == result.operation_id:
                break  # what follows is the test itself, or checking on what it did
            status = exchange.status_code
            # A request without credentials is refused on purpose, and one the spec does not
            # list cannot be named.
            if exchange.anonymous or operation is None or status is None or status // 100 != 4:
                continue
            setup = operation.operation_id
            return "test", f"setup request to {setup} was refused with {status}", setup, status
    return None
