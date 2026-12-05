"""W3C trace context (`traceparent`) for the requests a test sends.

Every test gets one trace id, and each of its requests a new span id under it, so a service that
takes part in tracing files the whole test as one trace, and one that logs the id ties its lines
to the test. A service without tracing ignores the header.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Callable, Mapping

import httpx

from hermetic.contract.record import LineMark

HEADER = "traceparent"
# A trace id as a service logs it: 32 hex digits, not part of a longer hex run (a digest).
TRACE_ID = re.compile(r"(?<![0-9a-fA-F])[0-9a-fA-F]{32}(?![0-9a-fA-F])")


def _nonzero_hex(size: int) -> str:
    """`size` random bytes as hex; never all zero, which the standard reads as no id."""
    while True:
        value = secrets.token_hex(size)
        if value.strip("0"):
            return value


def new_trace_id() -> str:
    return _nonzero_hex(16)


def traceparent(trace_id: str) -> str:
    """The header for one request: version 00, a new span id, and sampled (01), so a service that
    follows its caller's choice keeps the trace and it can be looked up."""
    return f"00-{trace_id}-{_nonzero_hex(8)}-01"


def send_trace(trace_id: str) -> Callable[[httpx.Request], None]:
    """A request hook that adds the test's `traceparent`, unless the test set its own."""

    def add(request: httpx.Request) -> None:
        if HEADER not in request.headers:
            request.headers[HEADER] = traceparent(trace_id)

    return add


def mark_lines(text: str, tests: Mapping[str, str]) -> list[LineMark]:
    """The lines of `text` that carry a trace id of `tests` (trace id -> test id), in order.

    Only marks: which lines an excerpt holds is decided by time, because most lines of a request
    (the frames of a stack trace, the error a server logs once the request is over) carry no id.
    """
    marks: list[LineMark] = []
    if not tests:
        return marks
    for index, line in enumerate(text.split("\n")):
        for found in TRACE_ID.findall(line):
            test = tests.get(found.lower())
            if test is not None:
                marks.append(LineMark(line=index, test_id=test))
                break  # a line is marked once, for the first id of the run it carries
    return marks
