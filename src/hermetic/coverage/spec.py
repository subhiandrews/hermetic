"""What a run covered of the spec, worked out from the exchanges it recorded.

A pure function of the spec model, the run's results and the target: nothing is run and nothing
is guessed from the text of a test. Only requests that reached the target and were answered
count, and an item counts as covered only when a recorded request shows it.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from typing import Any
from urllib.parse import parse_qs, urlsplit

from hermetic.contract.coverage import MAX_UNCOVERED, Axis, SpecCoverage
from hermetic.contract.record import Exchange, TestResult
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation
from hermetic.routes import Routes, declared_response

# OpenAPI: a header parameter named so is ignored; the transport and the credential set them.
_IGNORED_HEADERS = frozenset({"accept", "content-type", "authorization"})
_LOCATIONS = ("path", "query", "header", "cookie")

OperationKey = tuple[str, str]  # method, path: what tells two operations of a spec apart


def _key(operation: Operation) -> OperationKey:
    return operation.method.upper(), operation.path


def _name(key: OperationKey) -> str:
    return f"{key[0]} {key[1]}"


@dataclass
class _Seen:
    """What the answered requests to one operation showed."""

    statuses: set[int] = field(default_factory=set)
    query: set[str] = field(default_factory=set)
    headers: set[str] = field(default_factory=set)
    cookies: set[str] = field(default_factory=set)
    body_fields: set[str] = field(default_factory=set)
    body_unseen: bool = False  # a request whose body the record does not hold in full
    anonymous: bool = False


def spec_coverage(
    model: ServiceModel, results: Iterable[TestResult], base_url: str
) -> SpecCoverage:
    """What the exchanges of `results`, sent to `base_url`, exercised of `model`'s operations."""
    seen = _observe(Routes(model, base_url), results, base_url)
    operations = [(_key(op), op) for op in model.operations]
    return SpecCoverage(
        operations=_axis((_name(key), key in seen, False) for key, _ in operations),
        responses=_axis(_responses(operations, seen)),
        parameters=_axis(item for _, items in _parameters(operations, seen) for item in items),
        parameters_by_location={
            location: _axis(items) for location, items in _parameters(operations, seen) if items
        },
        body_fields=_axis(_body_fields(operations, seen)),
        security=_axis(_security(operations, seen)),
        **_undocumented(operations, seen),
    )


def _observe(
    routes: Routes, results: Iterable[TestResult], base_url: str
) -> dict[OperationKey, _Seen]:
    target = urlsplit(base_url)
    seen: dict[OperationKey, _Seen] = {}
    for result in results:
        for exchange in result.exchanges:
            url = urlsplit(exchange.url)
            if (url.scheme, _host(url.netloc)) != (target.scheme, _host(target.netloc)):
                continue  # a mock or another service, not the target
            status = exchange.status_code
            if status is None:
                continue  # nothing answered: it shows nothing about the operation
            operation = routes.operation_for(exchange.method, url.path)
            if operation is not None:
                _record(seen.setdefault(_key(operation), _Seen()), exchange, status, url.query)
    return seen


def _host(netloc: str) -> str:
    return netloc.rpartition("@")[2].lower()  # without any user information


def _record(seen: _Seen, exchange: Exchange, status: int, query: str) -> None:
    seen.statuses.add(status)
    seen.query |= set(parse_qs(query, keep_blank_values=True))
    seen.headers |= {name.lower() for name in exchange.request_headers}
    seen.cookies |= _cookie_names(exchange.request_headers)
    seen.anonymous = seen.anonymous or exchange.anonymous
    if not exchange.request_body_complete:
        seen.body_unseen = True
    elif exchange.request_body:
        seen.body_fields |= _json_fields(exchange.request_body)


def _cookie_names(headers: dict[str, str]) -> set[str]:
    names: set[str] = set()
    for name, value in headers.items():
        if name.lower() == "cookie":
            jar: SimpleCookie = SimpleCookie()
            # a name the standard library refuses is skipped; the pairs before it still count
            with contextlib.suppress(CookieError):
                jar.load(value)
            names |= set(jar)
    return names


def _json_fields(body: str) -> set[str]:
    try:
        parsed = json.loads(body)
    except (ValueError, RecursionError):  # not JSON, or nested too deep to read
        return set()
    return set(parsed) if isinstance(parsed, dict) else set()


def _axis(items: Iterable[tuple[str, bool, bool]]) -> Axis:
    """An axis from `(label, covered, unknown)` items; neither flag set means uncovered."""
    covered = unknown = total = 0
    uncovered: list[str] = []
    omitted = 0
    for label, is_covered, is_unknown in items:
        total += 1
        if is_covered:
            covered += 1
        elif is_unknown:
            unknown += 1
        elif len(uncovered) < MAX_UNCOVERED:
            uncovered.append(label)
        else:
            omitted += 1
    return Axis(
        covered=covered,
        total=total,
        unknown=unknown,
        uncovered=uncovered,
        uncovered_omitted=omitted,
    )


def _responses(
    operations: list[tuple[OperationKey, Operation]], seen: dict[OperationKey, _Seen]
) -> Iterable[tuple[str, bool, bool]]:
    for key, operation in operations:
        observed = seen[key].statuses if key in seen else set()
        answered = {
            declared.status.upper()
            for status in observed
            if (declared := declared_response(operation, status)) is not None
        }
        for response in operation.responses:
            yield f"{_name(key)} -> {response.status}", response.status.upper() in answered, False


def _undocumented(
    operations: list[tuple[OperationKey, Operation]], seen: dict[OperationKey, _Seen]
) -> dict[str, Any]:
    found = [
        f"{_name(key)} -> {status}"
        for key, operation in operations
        if key in seen
        for status in sorted(seen[key].statuses)
        if declared_response(operation, status) is None
    ]
    return {
        "undocumented": found[:MAX_UNCOVERED],
        "undocumented_omitted": max(0, len(found) - MAX_UNCOVERED),
    }


def _parameters(
    operations: list[tuple[OperationKey, Operation]], seen: dict[OperationKey, _Seen]
) -> list[tuple[str, list[tuple[str, bool, bool]]]]:
    """Items per location, in the order of `_LOCATIONS`."""
    by_location: dict[str, list[tuple[str, bool, bool]]] = {name: [] for name in _LOCATIONS}
    for key, operation in operations:
        observed = seen.get(key)
        for parameter in operation.parameters:
            if parameter.location == "header" and parameter.name.lower() in _IGNORED_HEADERS:
                continue
            by_location[parameter.location].append(
                (
                    f"{_name(key)} {parameter.location} {parameter.name}",
                    observed is not None and _sent(observed, parameter.location, parameter.name),
                    False,
                )
            )
    return list(by_location.items())


def _sent(seen: _Seen, location: str, name: str) -> bool:
    if location == "query":
        return name in seen.query
    if location == "header":
        return name.lower() in seen.headers
    if location == "cookie":
        return name in seen.cookies
    return True  # a path parameter: the request matched the operation's path


def _body_fields(
    operations: list[tuple[OperationKey, Operation]], seen: dict[OperationKey, _Seen]
) -> Iterable[tuple[str, bool, bool]]:
    for key, operation in operations:
        observed = seen.get(key)
        for name in _fields(operation):
            sent = observed is not None and name in observed.body_fields
            # A body the record only describes may have carried the field: not covered, not known.
            yield f"{_name(key)}: {name}", sent, observed is not None and observed.body_unseen


def _fields(operation: Operation) -> list[str]:
    """The top-level fields of the operation's JSON request body, as its schema declares them."""
    if operation.request_body is None:
        return []
    for media_type, schema in operation.request_body.content.items():
        if "json" in media_type.lower() and isinstance(schema, dict):
            return list(dict.fromkeys(_properties(schema)))
    return []


def _properties(schema: dict[str, Any]) -> Iterable[str]:
    properties = schema.get("properties")
    if isinstance(properties, dict):
        yield from properties
    members = schema.get("allOf")
    if isinstance(members, list):
        for member in members:
            if isinstance(member, dict):
                yield from _properties(member)


def _security(
    operations: list[tuple[OperationKey, Operation]], seen: dict[OperationKey, _Seen]
) -> Iterable[tuple[str, bool, bool]]:
    required: dict[str, bool] = {}
    for key, operation in operations:
        probed = key in seen and seen[key].anonymous
        for alternative in operation.required_security():
            for scheme in alternative:
                required[scheme] = required.get(scheme, False) or probed
    for scheme, probed in sorted(required.items()):
        yield scheme, probed, False
