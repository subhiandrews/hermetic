"""Whose fault a test that did not pass most likely is, read from its requests against the spec.

A run of a hundred failures is read by the few reasons behind them, not one by one. This is a
heuristic, in code, over what was recorded: the requests a test made, the operation each one
matches in the spec, and the statuses that operation declares. First match wins:

1. `unprotected`: a failed test whose last request was sent by `hermetic_anonymous` (no
   credential, or only the junk one the test put on it) to an operation the spec protects, and
   that got a 2xx. A security finding: the operation served a request it should have refused.
   It is read from recorded facts only, never from the test's text: the exchange's `anonymous`
   mark, the operation's `security` in the spec, and the status. An operation is protected when
   every alternative of its requirement names a scheme a request carries over HTTP (`apiKey`,
   `http`, `oauth2`, `openIdConnect`) that the spec defines: an optional requirement
   (`security: [{}]`, or `{}` among the alternatives) is not protected, and neither is one an
   alternative of which the anonymous client cannot show it went without (`mutualTLS`, a scheme
   the spec does not define).
2. `service`: the last request got a 5xx, or no answer (the connection was dropped, or nothing
   accepted it); also any failed service check (`service_check::`: a health probe, whatever it
   was answered, or a TLS fault), since a check is no test.
   First of the rest, so a fault of the service is never hidden behind a refused setup the test
   went on past.
3. `test`: a request to another operation, made before the test's own operation was called,
   was refused (4xx): the test could not set up what it needed. A skipped test counts too,
   since such tests often skip when their setup fails.
4. `undocumented`: the last answer has a status the spec does not declare for its operation.
5. `schema`: a failed test whose last answer has a status the spec declares, but whose body
   certainly does not match the schema the spec declares for that status (a required field
   missing, a value of the wrong type), or is not JSON where the spec declares only JSON. Read
   from the recorded body, its content type and the spec by `execute/conforms.py`, which says
   nothing wherever the schema or the body is unclear, and never from a test's text. The
   service answered with a status it declared, but not in the shape it declared.
6. `expectation`: a failed test whose last answer has a status the spec declares and a body
   that fits it, or that cannot be told: the spec allows it and the test expected something
   else, so a person decides which is right.

Anything else (a skip that tells nothing, a test that made no request) has no cause. Groups of
`unprotected` are listed first, whatever their size (`FIRST_CAUSE`).

A `service` fault also carries the error the service logged while the test ran, when the run
read its logs (`logs/signature.py`): a hundred 500s are told apart by what the service hit.
"""

from __future__ import annotations

from collections.abc import Iterable
from urllib.parse import urlsplit

from hermetic.contract.record import (
    FIRST_CAUSE,
    RESPONSE_CHECK_PREFIX,
    SERVICE_CHECK_PREFIX,
    Cause,
    CauseGroup,
    Exchange,
    TestResult,
)
from hermetic.execute.conforms import body_violation
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation, SecurityScheme
from hermetic.logs.signature import error_signature
from hermetic.routes import Routes, declared_response

MAX_GROUP_TESTS = 3  # test ids named in a group; the rest are counted
MAX_GROUPS = 20
_UNLISTED = "an operation the spec does not list"
_ORDER: dict[Cause, int] = {
    "unprotected": 0,
    "service": 1,
    "test": 2,
    "undocumented": 3,
    "schema": 4,
    "expectation": 5,
}
# Scheme types whose credential travels in the request itself (a header, a query parameter or a
# cookie), so a request from the anonymous client is known to have gone without it.
_CARRIED = frozenset({"apikey", "http", "oauth2", "openidconnect"})


def label_causes(results: list[TestResult], model: ServiceModel, target: str) -> list[TestResult]:
    """`results` with a cause on each failed, errored or skipped test that has one."""
    routes = Routes(model, target)
    return [_labelled(result, routes, model.security_schemes) for result in results]


def group_causes(results: Iterable[TestResult]) -> tuple[list[CauseGroup], int]:
    """The labelled tests grouped by cause and answer, and how many smaller groups were left out
    past `MAX_GROUPS`. Groups of `FIRST_CAUSE` come first, so the cap drops them last; the rest
    follow largest first. Service faults are split by the error the service logged, when there
    is one."""
    groups: dict[tuple[Cause, str | None, int | None, str | None], list[TestResult]] = {}
    for result in results:
        # A group line speaks of answers, and a TLS check got none to speak of: it is only
        # listed by itself.
        no_request = result.test_id.startswith(SERVICE_CHECK_PREFIX) and not result.exchanges
        if result.cause is None or no_request:
            continue
        # A setup failure is one fault per setup operation; the others are one per status.
        operation = result.cause_operation if result.cause == "test" else None
        key = (result.cause, operation, result.cause_status, result.cause_signature)
        groups.setdefault(key, []).append(result)
    ordered = sorted(
        groups.items(),
        key=lambda item: (
            item[0][0] != FIRST_CAUSE,
            -len(item[1]),
            _ORDER[item[0][0]],
            str(item[0]),
        ),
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


def _labelled(result: TestResult, routes: Routes, schemes: dict[str, SecurityScheme]) -> TestResult:
    if result.status not in ("failed", "error", "skipped") or result.test_id.startswith(
        RESPONSE_CHECK_PREFIX
    ):
        return result
    if result.test_id.startswith(SERVICE_CHECK_PREFIX):
        # A check is no test: it failed because of what the service did. A skipped one was not
        # made, and a failed TLS one has no request to read a status from.
        if result.status != "failed":
            return result
        status = result.exchanges[-1].status_code if result.exchanges else None
        return result.model_copy(
            update={
                "cause": "service",
                "cause_detail": result.message,
                "cause_operation": result.operation_id,
                "cause_status": status,
            }
        )
    if not result.exchanges:
        return result
    found = _cause(result, routes, schemes)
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


def requires_carried_credential(operation: Operation, schemes: dict[str, SecurityScheme]) -> bool:
    """Whether a request with no credential of its own cannot meet `operation`'s requirement.

    Stricter than `execute.auth.protected_operations`, which counts any required security: this
    is what a recorded request can show was not met.

    True when the spec requires a credential (no empty alternative) and every alternative names
    at least one scheme it defines whose credential travels in the request (`_CARRIED`). An
    alternative made only of `mutualTLS`, or of a scheme the spec does not define, may be met
    some way a recorded request does not show, so it does not count as protected.
    """
    required = operation.required_security()
    return bool(required) and all(
        any(name in schemes and schemes[name].type.lower() in _CARRIED for name in alternative)
        for alternative in required
    )


def _cause(
    result: TestResult, routes: Routes, schemes: dict[str, SecurityScheme]
) -> tuple[Cause, str, str | None, int | None] | None:
    last = result.exchanges[-1]
    operation = _operation(routes, last)
    name = operation.operation_id if operation is not None else None
    shown = name or _UNLISTED
    status = last.status_code
    if (
        result.status == "failed"
        and last.anonymous
        and status is not None
        and status // 100 == 2
        and operation is not None
        and requires_carried_credential(operation, schemes)
    ):
        detail = (
            f"{shown} answered {status} to a request sent without the run's credential, "
            "though the spec requires one"
        )
        return "unprotected", detail, name, status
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
        content_type = next(
            (v for k, v in last.response_headers.items() if k.lower() == "content-type"), ""
        )
        broken = body_violation(operation, status, content_type, last.response_body)
        if broken is not None:
            detail = (
                f"{shown} answered {status} with a body the spec's {status} schema does not "
                f"allow: {broken}"
            )
            return "schema", detail, name, status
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
