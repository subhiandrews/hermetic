"""Health and telemetry checks beside the tests."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.contract.record import TestResult
from hermetic.execute.causes import label_causes
from hermetic.history import FileRunStore
from hermetic.ingest import ServiceModel, ingest
from hermetic.logs.sources import LogLine, LogRead
from hermetic.report.auth_notice import auth_notice
from hermetic.service_checks import (
    PREFIX,
    ServiceChecks,
    health_paths,
    is_named_path,
    metrics_path,
    readable_metrics,
)
from tests.factories import make_record, make_result

runner = CliRunner()
TRACE = "0123456789abcdef0123456789abcdef"
METRICS = '# HELP up x\n# TYPE up gauge\nup 1\nrequests_total{code="200"} 3 1700000000\n'


def model_of(tmp_path: Path, paths: dict[str, Any]) -> ServiceModel:
    spec = {"openapi": "3.0.3", "info": {"title": "T", "version": "1"}, "paths": paths}
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return ingest(path)


def get(op_id: str, **extra: Any) -> dict[str, Any]:
    return {"get": {"operationId": op_id, "responses": {"200": {"description": "d"}}, **extra}}


class _Service(BaseHTTPRequestHandler):
    # path -> the statuses to answer in turn; the last one repeats
    answers: ClassVar[dict[str, list[int]]] = {}
    metrics: ClassVar[str] = METRICS
    kind: ClassVar[str] = "text/plain"
    seen: ClassVar[list[tuple[str, dict[str, str]]]] = []

    def do_GET(self) -> None:
        _Service.seen.append((self.path, dict(self.headers)))
        queue = _Service.answers.get(self.path, [200])
        status = queue.pop(0) if len(queue) > 1 else queue[0]
        said = _Service.metrics.encode() if self.path == "/metrics" else b"ok"
        self.send_response(status)
        self.send_header("Content-Type", _Service.kind)
        self.send_header("Content-Length", str(len(said)))
        self.end_headers()
        self.wfile.write(said)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def service(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    monkeypatch.setattr("hermetic.service_checks.RETRY_S", 0.0)
    _Service.answers, _Service.seen = {}, []
    _Service.metrics, _Service.kind = METRICS, "text/plain"
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def run_checks(
    checks: ServiceChecks,
    results: list[TestResult] | None = None,
    logs: dict[str, Any] | None = None,
) -> list[TestResult]:
    checks.before()
    found = checks.after(results or [], datetime.now(UTC), logs or {})
    return [r for r in found if not r.test_id.startswith(f"{PREFIX}tls")]  # test_tls_checks.py


# --- which paths -------------------------------------------------------------------------------


def test_health_paths_are_the_listed_probes_and_the_named_ones(tmp_path: Path) -> None:
    required = {"name": "q", "in": "query", "required": True, "schema": {"type": "string"}}
    ident = {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}
    model = model_of(
        tmp_path,
        {
            "/healthz": get("a"),
            "/actuator/health/": get("b"),
            "/readyz": get("c", parameters=[required]),
            "/things/{id}/health": get("d", parameters=[ident]),
            "/healthcare": get("e"),
            "/status": get("f"),
            "/livez": {"post": {"operationId": "g", "responses": {"200": {"description": "d"}}}},
        },
    )
    assert health_paths(model, ["/status", "/other"]) == {
        "/status": "f",
        "/other": None,
        "/healthz": "a",
        "/actuator/health/": "b",
    }
    assert health_paths(None, []) == {}
    assert metrics_path(model) is None
    assert metrics_path(model_of(tmp_path, {"/metrics": get("m")})) == ("/metrics", "m")


@pytest.mark.parametrize(
    ("path", "ok"),
    [("/healthz", True), ("healthz", False), ("//evil.test/x", False), ("/a\\b", False)],
)
def test_a_named_path_is_of_the_target(path: str, ok: bool) -> None:
    assert is_named_path(path) is ok


# --- health ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("answers", "status", "said"),
    [
        ([200], "passed", None),
        ([503, 200], "passed", None),  # one bad answer is asked again
        ([503], "failed", "answered 503 before the tests, and answered 503 after them"),
        ([200, 503], "failed", "answered 200 before the tests and answered 503 after them"),
        ([503, 503, 200], "failed", "answered 503 before the tests, and answered 200 after"),
        ([200, 401], "failed", "and answered 401 after them"),  # it stopped letting probes in
    ],
)
def test_a_health_probe_fails_when_it_does_not_answer_with_success(
    service: str, answers: list[int], status: str, said: str | None
) -> None:
    _Service.answers = {"/healthz": list(answers)}
    (found,) = run_checks(ServiceChecks(None, service, health=["/healthz"]))
    assert found.test_id == f"{PREFIX}health GET /healthz"
    assert found.status == status
    if said is None:
        assert found.message is None and found.exchanges == [] and found.curl is None
    else:
        assert said in (found.message or "")
        assert found.curl is not None and "/healthz" in found.curl
    assert not any("Authorization" in headers for _, headers in _Service.seen)


def test_a_probe_that_wants_a_credential_is_not_judged(service: str) -> None:
    _Service.answers = {"/healthz": [401]}
    (found,) = run_checks(ServiceChecks(None, service, health=["/healthz"]))
    assert found.status == "passed" and "not judged" in found.warnings[0]


def test_a_service_that_is_not_there_fails_with_no_answer() -> None:
    (found,) = run_checks(ServiceChecks(None, "http://127.0.0.1:1", health=["/healthz"]))
    assert found.status == "failed" and "got no answer (unreachable)" in (found.message or "")


def test_another_origin_is_never_asked(service: str) -> None:
    (found,) = run_checks(ServiceChecks(None, service, health=["@evil.test/x"]))
    # "other", not "unreachable": nothing tried to connect to it
    assert found.status == "failed" and "got no answer (other)" in (found.message or "")
    assert _Service.seen == []


# --- telemetry ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "kind", "ok"),
    [
        (METRICS, "text/plain", True),
        ("anything", "application/openmetrics-text; version=1.0.0", True),
        ("<html>no</html>\n", "text/html", False),
        ("# only comments\n", "text/plain", False),
    ],
)
def test_the_metrics_format_is_read_from_its_samples(text: str, kind: str, ok: bool) -> None:
    assert readable_metrics(kind, text) is ok


@pytest.mark.parametrize(
    ("body", "status", "said"),
    [
        (METRICS, 200, None),
        ("<html></html>", 200, "did not answer in the Prometheus"),
        (METRICS, 500, "answered 500"),
    ],
)
def test_metrics_only_ever_warn(
    service: str, tmp_path: Path, body: str, status: int, said: str | None
) -> None:
    _Service.metrics, _Service.answers = body, {"/metrics": [status]}
    model = model_of(tmp_path, {"/metrics": get("m")})
    (found,) = run_checks(ServiceChecks(model, service))
    assert found.status == "passed" and found.operation_id == "m"
    assert (found.warnings == []) is (said is None)
    assert said is None or said in found.warnings[0]


def test_a_metrics_body_longer_than_is_read_drops_its_half_line(
    service: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.service_checks.MAX_METRICS_BYTES", 15)  # cuts mid-line
    _Service.metrics = "up 1\ndown 0\nsomething_long 1\n"
    (found,) = run_checks(ServiceChecks(model_of(tmp_path, {"/metrics": get("m")}), service))
    assert found.warnings == []
    monkeypatch.setattr("hermetic.service_checks.MAX_METRICS_BYTES", 2)  # not one whole line
    (found,) = run_checks(ServiceChecks(model_of(tmp_path, {"/metrics": get("m")}), service))
    assert found.warnings == []


class _Logs:
    def __init__(self, *lines: str, truncated: bool = False, broken: bool = False) -> None:
        self.lines, self.truncated, self.broken = lines, truncated, broken

    def read(self, since: datetime, until: datetime) -> LogRead:
        if self.broken:
            raise RuntimeError("secret detail")
        return LogRead([LogLine(None, text) for text in self.lines], self.truncated)


def traced(trace_id: str | None) -> list[TestResult]:
    return [make_result("passed").model_copy(update={"trace_id": trace_id})]


@pytest.mark.parametrize(
    ("logs", "said"),
    [
        ([_Logs(f"request trace={TRACE} done")], []),
        ([_Logs("nothing here")], ["none of the 1 trace ids sent was seen in the logs"]),
        ([_Logs(truncated=True)], ["(only the end of them was read)"]),
        ([_Logs(broken=True)], ["docker:0 could not be read", "none of the 1 trace ids"]),
        ([_Logs(broken=True), _Logs(TRACE)], ["docker:0 could not be read"]),
    ],
)
def test_trace_ids_should_show_up_in_the_logs(logs: list[_Logs], said: list[str]) -> None:
    sources = {f"docker:{n}": source for n, source in enumerate(logs)}
    checks = ServiceChecks(None, "http://127.0.0.1:1")
    (found,) = run_checks(checks, traced(TRACE), sources)
    assert found.status == "passed" and len(found.warnings) == len(said)
    assert all(part in warning for part, warning in zip(said, found.warnings, strict=True))
    assert "secret detail" not in found.model_dump_json()


def test_with_no_trace_id_sent_there_is_nothing_to_look_for() -> None:
    checks = ServiceChecks(None, "http://127.0.0.1:1")
    assert run_checks(checks, traced(None), {"docker:a": _Logs()}) == []


# --- in a run ----------------------------------------------------------------------------------


def suite_of(tmp_path: Path) -> Path:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_a.py").write_text("def test_a():\n    assert True\n")
    return suite


@pytest.mark.parametrize(("flags", "total"), [([], 3), (["--no-service-checks"], 1)])
def test_a_run_checks_listed_probes_by_default(
    service: str, tmp_path: Path, flags: list[str], total: int
) -> None:
    _Service.answers = {"/healthz": [503]}
    model_of(tmp_path, {"/healthz": get("a")})
    args = ["run", str(suite_of(tmp_path)), "--target", service, "--service", "svc"]
    args += ["--spec", str(tmp_path / "spec.json"), "--history-dir", str(tmp_path / "h")]
    result = runner.invoke(app, [*args, "--no-canary", *flags])
    store = FileRunStore(tmp_path / "h")
    record = store.get("svc", store.list()[0].run_id)
    assert len(record.results) == total
    assert result.exit_code == (1 if total == 3 else 0), result.output


@pytest.mark.parametrize(
    ("options", "said"),
    [
        (["--health", "/x", "--no-service-checks"], "would check nothing"),
        (["--health", "//evil.test"], "is a path of the target"),
    ],
)
def test_health_options_that_cannot_work_are_refused(
    tmp_path: Path, options: list[str], said: str
) -> None:
    args = ["run", str(tmp_path), "--target", "http://localhost:1", *options]
    result = runner.invoke(app, args)
    assert result.exit_code == 2 and said in result.output


class _CutsOff(BaseHTTPRequestHandler):
    """Says 200 and a length it does not send."""

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "100")
        self.end_headers()
        self.wfile.write(b"ok")
        self.close_connection = True

    def log_message(self, *args: object) -> None:
        pass


def test_an_answer_cut_off_after_its_status_is_judged_by_the_status() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _CutsOff)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        target = f"http://127.0.0.1:{server.server_address[1]}"
        (found,) = run_checks(ServiceChecks(None, target, health=["/healthz"]))
        assert found.status == "passed"
    finally:
        server.shutdown()
        server.server_close()


def test_a_credential_in_the_target_is_neither_sent_nor_kept(service: str) -> None:
    _Service.answers = {"/healthz?token=abc123secret": [500]}
    target = service.replace("http://", "http://user:hunter2pass@")
    checks = ServiceChecks(None, target, health=["/healthz?token=abc123secret"])
    (found,) = run_checks(checks)
    assert found.status == "failed"
    assert not any("Authorization" in headers for _, headers in _Service.seen)
    kept = found.model_dump_json()
    assert "hunter2pass" not in kept and "abc123secret" not in kept


def test_probes_past_the_most_that_are_asked_are_counted(
    service: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.service_checks.MAX_HEALTH", 1)
    found = run_checks(ServiceChecks(None, service, health=["/a", "/b", "/c"]))
    assert len(found) == 1 and "2 more health probes were not asked" in found[0].warnings[0]


def test_a_named_probe_reaches_the_run(service: str, tmp_path: Path) -> None:
    args = ["run", str(suite_of(tmp_path)), "--target", service, "--service", "svc"]
    result = runner.invoke(
        app, [*args, "--history-dir", str(tmp_path / "h"), "--health", "/status"]
    )
    assert result.exit_code == 0, result.output
    assert any(path == "/status" for path, _ in _Service.seen)


def test_a_failed_probe_is_not_counted_as_a_refused_test() -> None:
    refused = make_result("failed").model_copy(update={"test_id": f"{PREFIX}health GET /x"})
    assert auth_notice(make_record("r1", results=[refused, refused])) is None


def test_more_named_probes_than_are_asked_are_refused(tmp_path: Path) -> None:
    named = [word for n in range(11) for word in ("--health", f"/p{n}")]
    result = runner.invoke(app, ["run", str(tmp_path), "--target", "http://localhost:1", *named])
    assert result.exit_code == 2 and "at most 10 paths" in result.output


def test_a_failed_probe_is_the_services_fault_whatever_status_it_got(
    service: str, tmp_path: Path
) -> None:
    _Service.answers = {"/healthz": [404]}
    model = model_of(tmp_path, {"/healthz": get("a")})
    found = run_checks(ServiceChecks(model, service))
    (labelled,) = label_causes(found, model, service)
    assert (labelled.cause, labelled.cause_status) == ("service", 404)
    assert "answered 404 before the tests" in (labelled.cause_detail or "")


def test_a_secret_in_a_named_paths_query_is_masked_where_the_service_echoes_it(
    tmp_path: Path,
) -> None:
    class Echo(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            said = f"you asked {self.path}".encode()
            self.send_response(500)
            self.send_header("Content-Length", str(len(said)))
            self.end_headers()
            self.wfile.write(said)

        def log_message(self, *args: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Echo)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        target = f"http://127.0.0.1:{server.server_address[1]}"
        path = "/healthz?token=abc123secretvalue"
        (found,) = run_checks(ServiceChecks(None, target, health=[path]))
        assert found.status == "failed"
        assert "abc123secretvalue" not in found.model_dump_json()
    finally:
        server.shutdown()
        server.server_close()


def test_a_port_that_is_no_number_is_no_answer_not_a_crash() -> None:
    checks = ServiceChecks(None, "http://127.0.0.1", health=[":abc/x"])
    (found,) = run_checks(checks)
    assert found.status == "failed" and "got no answer (other)" in (found.message or "")
