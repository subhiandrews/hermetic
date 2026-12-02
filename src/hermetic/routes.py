"""Which operation of the spec a recorded request was, and which statuses it declares.

Shared by everything that reads a run against the spec: the response field check
(`security/response.py`) and the causes of failures (`execute/causes.py`).
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation, Response

_PARAMETER = re.compile(r"\{[^{}/]+\}")


class Routes:
    """The spec's operations by method and path, below the path of `base_url` (the target)."""

    def __init__(self, model: ServiceModel, base_url: str) -> None:
        self._base = urlsplit(base_url).path.rstrip("/")
        # Most literal first, so `/users/me` is not taken for `/users/{id}`.
        self._routes = sorted(
            ((op.method.upper(), *_route(op.path), op) for op in model.operations),
            key=lambda route: -route[2],
        )

    def operation_for(self, method: str, path: str) -> Operation | None:
        if self._base:
            if not path.startswith(self._base + "/"):
                return None
            path = path[len(self._base) :]
        for wanted, pattern, _, operation in self._routes:
            if wanted == method.upper() and pattern.fullmatch(path):
                return operation
        return None


def declared_response(operation: Operation, status: int) -> Response | None:
    """The response the spec declares for `status`: the code, then its range, then `default`."""
    by_status = {response.status.upper(): response for response in operation.responses}
    for key in (str(status), f"{status // 100}XX", "DEFAULT"):
        if key in by_status:
            return by_status[key]
    return None


def _route(path: str) -> tuple[re.Pattern[str], int]:
    """A pattern for a spec path, and how much literal text it holds a request to.

    Each `{parameter}` stands for part of one segment.
    """
    segments = []
    literal = 0
    for segment in path.split("/"):
        if _PARAMETER.search(segment):
            # One wildcard for the whole segment: adjacent wildcards would backtrack badly.
            head = segment[: segment.index("{")]
            tail = segment[segment.rindex("}") + 1 :]
            segments.append(f"{re.escape(head)}[^/]+{re.escape(tail)}")
            literal += len(head) + len(tail)
        else:
            segments.append(re.escape(segment))
            literal += len(segment)
    return re.compile("/".join(segments)), literal + len(segments)
