"""Health, telemetry and TLS checks: what code can see of them from outside, beside the tests.

Health: every GET the spec lists whose last segment is a conventional probe name (`healthz`,
`livez`, `readyz`, `health`), and every path the run names, is asked before the first test and
after the last, with no credential. One that does not answer with success fails. Telemetry: a
`/metrics` the spec lists should answer in the Prometheus or OpenMetrics text format, and with
logs the trace ids the run sends should show up in them; both are warnings, never failures.

TLS (`tls_checks.py`) is checked once, before the first test, on an https target.

Only listed or named paths and the target itself are requested, so a run sends nothing it was
not told about.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit, urlunsplit

import httpx

from hermetic.contract.record import SERVICE_CHECK_PREFIX, Exchange, NoResponse, TestResult
from hermetic.execute.auth import NO_PROXY
from hermetic.execute.canary import no_answer_kind
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation
from hermetic.logs import LogSource
from hermetic.net import origin_of
from hermetic.redact import Secrets, redact_body, redact_url, url_secrets
from hermetic.report.curl import build_curl
from hermetic.tls_checks import CERTIFICATE_ID, check_tls
from hermetic.trace import TRACE_ID

_logger = logging.getLogger(__name__)

PREFIX = SERVICE_CHECK_PREFIX
HEALTH_NAMES = ("healthz", "livez", "readyz", "health")
MAX_HEALTH = 10  # paths asked in one run
TIMEOUT_S = 10.0
RETRY_S = 0.5
MAX_METRICS_BYTES = 1024 * 1024
MAX_SHOWN_BYTES = 4096
_SAMPLE = re.compile(r"^[a-zA-Z_:][a-zA-Z0-9_:]*(\{.*\})?[ \t]+\S+([ \t]+\S+)?$")


def is_named_path(path: str) -> bool:
    """Whether `path` can be asked of the target: from its root, and naming no other host."""
    return path.startswith("/") and not path.startswith("//") and "\\" not in path


def _plain_gets(model: ServiceModel | None) -> list[Operation]:
    """The GETs that can be sent as they are: no path variable and nothing required."""
    return [
        op
        for op in (model.operations if model else [])
        if op.method == "GET"
        and "{" not in op.path
        and not any(p.required for p in op.parameters)
        and op.request_body is None
    ]


def _last(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1].lower()


def health_paths(model: ServiceModel | None, named: Sequence[str]) -> dict[str, str | None]:
    """Path to operation id (None for a named path the spec does not list)."""
    listed = {op.path: op.operation_id for op in _plain_gets(model)}
    found: dict[str, str | None] = {path: listed.get(path) for path in named}
    found.update({p: name for p, name in listed.items() if _last(p) in HEALTH_NAMES})
    return found


def metrics_path(model: ServiceModel | None) -> tuple[str, str | None] | None:
    for op in _plain_gets(model):
        if _last(op.path) == "metrics":
            return op.path, op.operation_id
    return None


def readable_metrics(content_type: str, text: str) -> bool:
    """Whether this is metrics: said to be OpenMetrics, or Prometheus text by its samples."""
    if "openmetrics" in content_type:
        return True
    lines = [line for line in text.splitlines() if line and not line.startswith("#")]
    return bool(lines) and all(_SAMPLE.match(line) for line in lines)


@dataclass(frozen=True)
class _Answer:
    exchange: Exchange
    content: bytes
    cut: bool = False  # the body was longer than what was read

    @property
    def status(self) -> int | None:
        return self.exchange.status_code

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300

    @property
    def said(self) -> str:
        if self.status is not None:
            return f"answered {self.status}"
        return f"got no answer ({self.exchange.no_response})"


class ServiceChecks:
    def __init__(
        self,
        model: ServiceModel | None,
        target: str,
        *,
        health: Sequence[str] = (),
        timeout: float = TIMEOUT_S,
        secrets: Callable[[], set[str] | frozenset[str]] = frozenset,
    ) -> None:
        # The probes carry no credential, so any in the target's own address is taken out of it.
        parts = urlsplit(target)
        self._target = urlunsplit(parts._replace(netloc=parts.netloc.rsplit("@", 1)[-1]))
        self._known = url_secrets(target)
        self._secrets = secrets  # the run's, asked when something is masked
        self._timeout = min(timeout, TIMEOUT_S)
        found = health_paths(model, health)
        self._health = dict(list(found.items())[:MAX_HEALTH])
        self._not_asked = len(found) - len(self._health)
        for path in self._health:  # a secret in a named path's query is a secret too
            self._known.update(url_secrets(self._target.rstrip("/") + path))
        self._metrics = metrics_path(model)
        self._before: dict[str, _Answer] = {}
        self._tls: list[TestResult] = []
        self.rejected = False  # the certificate was refused: nothing else is sent

    def _shown(self, path: str) -> str:
        """`path` as results name it: a secret in its query is masked."""
        base = self._target.rstrip("/")
        return redact_url(base + path).removeprefix(redact_url(base))

    def _mounts(self) -> dict[str, httpx.BaseTransport | None] | None:
        """A run that holds a secret does not go through an environment proxy, as its tests
        and canaries do not."""
        return NO_PROXY if self._known.everything() or self._secrets() else None

    def _ask_once(self, path: str, limit: int) -> _Answer:
        sent_at = datetime.now(UTC).isoformat()
        began = time.perf_counter()
        status: int | None = None
        headers: dict[str, str] = {}
        missed: NoResponse | None = None
        content = b""
        cut = False
        url = self._target.rstrip("/") + path
        try:
            same = origin_of(url) == origin_of(self._target)
        except ValueError:  # a port that is no number
            same = False
        try:
            if not same:
                raise httpx.UnsupportedProtocol("not the target")
            with (
                httpx.Client(
                    timeout=self._timeout, follow_redirects=False, mounts=self._mounts()
                ) as client,
                client.stream("GET", url, headers={"Accept-Encoding": "identity"}) as response,
            ):
                status = response.status_code
                headers = {"content-type": response.headers.get("content-type", "")}
                for chunk in response.iter_bytes():
                    content += chunk
                    if len(content) > limit or time.perf_counter() - began > self._timeout:
                        cut = True
                        break
        except (httpx.HTTPError, httpx.InvalidURL) as error:
            if status is None:
                kind = no_answer_kind(error)
                missed = "other" if kind == "login" else kind  # no login is made here
            cut = True
        content = content[:limit]
        exchange = Exchange(
            method="GET",
            url=redact_url(url),
            request_headers={},
            request_body=None,
            anonymous=True,
            status_code=status,
            response_headers=headers,
            response_body=redact_body(content[:MAX_SHOWN_BYTES], self._masking()),
            duration_ms=(time.perf_counter() - began) * 1000,
            no_response=missed,
            sent_at=sent_at,
        )
        return _Answer(exchange, content, cut)

    def _masking(self) -> Secrets:
        known = Secrets(credentials=set(self._secrets()))
        known.update(self._known)
        return known

    def _ask(self, path: str, limit: int = MAX_SHOWN_BYTES) -> _Answer:
        """Asked again after a moment when it is not success: one bad answer is not a fault."""
        answer = self._ask_once(path, limit)
        if answer.ok:
            return answer
        time.sleep(RETRY_S)
        return self._ask_once(path, limit)

    def before(self) -> None:
        self._tls = check_tls(
            self._target,
            timeout=self._timeout,
            mounts=self._mounts(),
            secrets=self._masking().everything(),
        )
        self.rejected = any(r.test_id == CERTIFICATE_ID and r.status == "failed" for r in self._tls)
        if self.rejected:
            return  # every probe would be refused the same way, and say nothing more
        self._before = {path: self._ask(path) for path in self._health}

    def after(
        self,
        results: Sequence[TestResult],
        started: datetime,
        logs: Mapping[str, LogSource],
    ) -> list[TestResult]:
        if self.rejected:
            return list(self._tls)
        found = [self._health_result(path, name) for path, name in self._health.items()]
        if self._not_asked and found:
            note = f"{self._not_asked} more health probes were not asked: {MAX_HEALTH} at most"
            found[0] = found[0].model_copy(update={"warnings": [*found[0].warnings, note]})
        if self._metrics is not None:
            found.append(self._metrics_result(*self._metrics))
        if logs:
            traced = self._trace_result(results, started, logs)
            if traced is not None:
                found.append(traced)
        return [*found, *self._tls]

    def _health_result(self, path: str, operation_id: str | None) -> TestResult:
        first, last = self._before[path], self._ask(path)
        shown = self._shown(path)
        test_id = f"{PREFIX}health GET {shown}"
        refused = (401, 403)
        if first.status in refused and last.status in refused:
            warning = f"{first.said} without a credential, so its health was not judged"
            return _result(test_id, operation_id, last, warnings=[warning])
        if not first.ok:
            message = f"GET {shown} {first.said} before the tests, and {last.said} after them"
            return _result(test_id, operation_id, last if not last.ok else first, message)
        if not last.ok:
            message = f"GET {shown} {first.said} before the tests and {last.said} after them"
            return _result(test_id, operation_id, last, message)
        return _result(test_id, operation_id, last)

    def _metrics_result(self, path: str, operation_id: str | None) -> TestResult:
        answer = self._ask(path, MAX_METRICS_BYTES)
        text = answer.content.decode("utf-8", errors="replace")
        unjudged = False
        if answer.cut:  # the last line may be half a sample
            unjudged = "\n" not in text
            text = text.rsplit("\n", 1)[0]
        shown = self._shown(path)
        warnings = []
        if not answer.ok:
            warnings.append(f"GET {shown} {answer.said}")
        elif not unjudged and not readable_metrics(
            answer.exchange.response_headers.get("content-type", ""), text
        ):
            warnings.append(f"GET {shown} did not answer in the Prometheus or OpenMetrics format")
        return _result(f"{PREFIX}metrics GET {shown}", operation_id, answer, warnings=warnings)

    def _trace_result(
        self,
        results: Sequence[TestResult],
        started: datetime,
        logs: Mapping[str, LogSource],
    ) -> TestResult | None:
        ids = {r.trace_id for r in results if r.trace_id}
        if not ids:
            return None
        test_id = f"{PREFIX}trace ids in logs"
        found = cut = False
        warnings: list[str] = []
        for label, source in logs.items():
            try:
                read = source.read(started, datetime.now(UTC))
                found = found or any(
                    seen in ids for line in read.lines for seen in TRACE_ID.findall(line.text)
                )
                cut = cut or read.truncated
            except Exception as exc:  # a third-party source can fail in any way
                _logger.warning("log source failed at the trace check: %s", type(exc).__name__)
                warnings.append(f"{label} could not be read")
        if not found:
            warnings.append(
                f"none of the {len(ids)} trace ids sent was seen in the logs"
                + (" (only the end of them was read)" if cut else "")
            )
        return _result(test_id, None, None, warnings=warnings)


def _result(
    test_id: str,
    operation_id: str | None,
    answer: _Answer | None,
    message: str | None = None,
    *,
    warnings: Sequence[str] = (),
) -> TestResult:
    """A passed result, or with `message` a failed one that carries the request to try again."""
    failed = message is not None and answer is not None
    exchanges = [answer.exchange] if failed and answer is not None else []
    return TestResult(
        test_id=test_id,
        operation_id=operation_id,
        status="failed" if failed else "passed",
        duration_ms=answer.exchange.duration_ms if answer else 0.0,
        message=message,
        exchanges=exchanges,
        curl=build_curl(exchanges[0]) if exchanges else None,
        warnings=list(warnings),
    )
