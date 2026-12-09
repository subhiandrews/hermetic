"""The service canary: which read is sent, how its answers are read, and what a run records."""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from typer.testing import CliRunner

from hermetic.cli import _broke, app
from hermetic.contract.record import (
    MAX_CANARY_BREAKS,
    MAX_CANARY_TEXT,
    CanaryBreak,
    CanaryProbeReport,
    CanaryReport,
)
from hermetic.execute import execute_suite
from hermetic.execute.auth import Auth, AuthError
from hermetic.execute.canary import (
    _SAFE_PATH,
    CONFIRM_DELAY,
    MAX_PROBES,
    SLOW_AFTER,
    SLOW_EVERY,
    Answer,
    CanaryOperation,
    CanaryProbe,
    CanaryWatch,
    ProbeBudget,
    _candidate,
    _words,
    choose_canary,
    choose_tolerant,
    has_default_credential,
    looks_like_it_has_an_effect,
    no_answer_kind,
    unavailable,
)
from hermetic.execute.plugin import HermeticPlugin
from hermetic.history import FileRunStore
from hermetic.ingest import ServiceModel, ingest
from hermetic.ingest.models import Operation, Parameter, Response
from hermetic.report.html_sink import render_html
from hermetic.report.markdown import render_markdown
from hermetic.runner import first_break, run_suite
from tests.factories import make_record, make_result

runner = CliRunner()
OK = {"200": {"description": "ok"}}


def spec(tmp_path: Path, paths: dict[str, Any], **extra: Any) -> ServiceModel:
    count = 0
    for item in paths.values():  # operation ids must be unique
        for operation in item.values():
            count += 1
            operation["operationId"] = f"op{count}"
    document = {"openapi": "3.0.3", "info": {"title": "svc", "version": "1"}, "paths": paths}
    document.update(extra)
    file = tmp_path / "spec.json"
    file.write_text(json.dumps(document))
    return ingest(file)


def get(*parameters: dict[str, Any], responses: dict[str, Any] | None = None, **extra: Any) -> Any:
    return {
        "get": {"operationId": "op", "parameters": list(parameters), "responses": responses or OK}
        | extra
    }


def param(name: str, where: str, schema: dict[str, Any] | None = None, **extra: Any) -> Any:
    return {
        "name": name,
        "in": where,
        "required": True,
        "schema": schema or {"type": "string"},
    } | extra


def chosen(model: ServiceModel, *, credential: bool = False) -> CanaryOperation:
    found = choose_canary(model, has_credential=credential)
    assert isinstance(found, CanaryOperation), found
    return found


# --- choosing the canary ---


def test_the_first_safe_read_in_spec_order_is_chosen(tmp_path: Path) -> None:
    model = spec(
        tmp_path,
        {
            "/a": {"post": {"operationId": "p", "responses": OK}},
            "/b": get(),
            "/c": get(),
        },
    )
    operation = chosen(model)
    assert operation.name == "GET /b" and operation.path == "/b"
    assert operation.accepts(200) and not operation.accepts(201) and not operation.accepts(500)
    assert not operation.accepts(None)


def test_no_safe_read_makes_the_canary_unavailable_with_a_reason(tmp_path: Path) -> None:
    model = spec(
        tmp_path,
        {
            "/a": {"post": {"operationId": "p", "responses": OK}},
            "/b": {"head": {"operationId": "h", "responses": OK}},
            "/c": {"put": {"operationId": "u", "responses": OK}},
        },
    )
    reason = choose_canary(model, has_credential=True)
    assert isinstance(reason, str) and "no GET operation" in reason


def test_a_get_with_a_body_a_deprecated_one_and_one_without_a_2xx_are_skipped(
    tmp_path: Path,
) -> None:
    body = {"required": False, "content": {"application/json": {"schema": {"type": "object"}}}}
    model = spec(
        tmp_path,
        {
            "/body": get(requestBody=body),
            "/old": get(deprecated=True),
            "/err": get(responses={"404": {"description": "no"}, "default": {"description": "x"}}),
            "/ok": get(),
        },
    )
    assert chosen(model).name == "GET /ok"


def test_a_documented_2xx_range_is_accepted_and_the_others_are_not(tmp_path: Path) -> None:
    model = spec(tmp_path, {"/r": get(responses={"2XX": {"description": "any"}})})
    operation = chosen(model)
    assert operation.accepts(204) and operation.accepts(299) and not operation.accepts(300)


def test_a_declared_code_is_matched_exactly(tmp_path: Path) -> None:
    model = spec(tmp_path, {"/r": get(responses={"204": {"description": "none"}})})
    operation = chosen(model)
    assert operation.accepts(204) and not operation.accepts(200)


def test_a_required_parameter_with_a_stated_value_is_filled_in(tmp_path: Path) -> None:
    model = spec(
        tmp_path,
        {
            "/pets/{petId}/tags": get(
                param("petId", "path", {"type": "integer", "example": 7}),
                param("kind", "query", {"type": "string", "enum": ["dog", "cat"]}),
                param("limit", "query", {"type": "integer", "default": 5}),
                param("flag", "query", {"type": "boolean", "default": False}),
                param("ratio", "query", {"type": "number", "example": 0.5}),
                param("X-Region", "header", {"type": "string", "example": "eu"}),
                {"name": "unused", "in": "query", "schema": {"type": "string"}},
            )
        },
    )
    operation = chosen(model)
    assert operation.path == "/pets/7/tags" and operation.name == "GET /pets/{petId}/tags"
    assert operation.query == {"kind": "dog", "limit": "5", "flag": "false", "ratio": "0.5"}
    assert operation.headers == {"X-Region": "eu"}


def test_a_value_is_quoted_into_the_path(tmp_path: Path) -> None:
    model = spec(
        tmp_path,
        {"/u/{name}": get(param("name", "path", {"type": "string", "example": "a b/c"}))},
    )
    assert chosen(model).path == "/u/a%20b%2Fc"


@pytest.mark.parametrize(
    "bad",
    [
        param("id", "query"),  # a type is not a value
        param("id", "query", {"type": "string", "example": ""}),
        param("id", "query", {"type": "string", "example": "x\ny"}),
        param("id", "query", {"type": "string", "example": "x" * 300}),
        param("id", "query", {"type": "array", "example": [1]}),
        param("id", "query", {"type": "object", "default": {}}),
        param("c", "cookie", {"type": "string", "example": "x"}),
        param("Authorization", "header", {"type": "string", "example": "x"}),
        param("bad name", "header", {"type": "string", "example": "x"}),
    ],
)
def test_a_parameter_without_a_usable_stated_value_rules_the_operation_out(
    tmp_path: Path, bad: dict[str, Any]
) -> None:
    model = spec(tmp_path, {"/x": get(bad), "/fallback": get()})
    assert chosen(model).name == "GET /fallback"


def bare(*parameters: Parameter, path: str = "/x/{id}") -> Operation:
    """An operation the ingest stage would not let through, to read the rules on their own."""
    return Operation(
        operation_id="op", method="GET", path=path, summary=None, description=None, tags=[],
        deprecated=False, parameters=list(parameters),
        request_body=None, responses=[Response(status="200", description="", content={})],
        security=[], fragment_hash="h",
    )  # fmt: skip


def stated(schema: dict[str, Any] | bool, where: Literal["path", "query"] = "path") -> Parameter:
    return Parameter(name="id", location=where, required=True, json_schema=schema)


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "number", "example": float("inf")},
        {"type": "number", "example": float("nan")},
        {"type": "string", "examples": []},
        {"type": "string", "enum": []},
        {"type": "string", "example": ".."},
        True,
    ],
)
def test_a_value_the_spec_gives_that_cannot_be_sent_rules_the_operation_out(
    schema: dict[str, Any] | bool,
) -> None:
    assert _candidate(bare(stated(schema))) is None


def test_a_path_parameter_with_no_declaration_rules_the_operation_out() -> None:
    assert _candidate(bare()) is None
    assert _candidate(bare(path="/x")) is not None


def test_a_value_is_read_from_every_place_the_spec_states_one() -> None:
    for schema in (
        {"example": "a"},
        {"examples": ["a"]},
        {"const": "a"},
        {"enum": ["a"]},
        {"default": "a"},
    ):
        found = _candidate(bare(stated(schema), path="/x/{id}"))
        assert found is not None and found.path == "/x/a"


def test_an_odd_path_is_not_sent(tmp_path: Path) -> None:
    model = spec(tmp_path, {"/a?b=c": get(), "/fallback": get()})
    assert chosen(model).name == "GET /fallback"


def test_an_operation_that_needs_no_credential_comes_first(tmp_path: Path) -> None:
    secured = get(security=[{"key": []}])
    schemes = {"securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "K"}}}
    model = spec(tmp_path, {"/secret": secured, "/open": get()}, components=schemes)
    assert chosen(model, credential=True).name == "GET /open"
    assert not chosen(model, credential=True).needs_credential


def test_a_protected_read_is_used_only_when_the_run_has_a_credential(tmp_path: Path) -> None:
    schemes = {"securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "K"}}}
    model = spec(tmp_path, {"/secret": get(security=[{"key": []}])}, components=schemes)
    operation = chosen(model, credential=True)
    assert operation.name == "GET /secret" and operation.needs_credential
    reason = choose_canary(model, has_credential=False)
    assert isinstance(reason, str) and "needs a credential" in reason


def test_a_template_in_the_spec_is_printable_in_the_name(tmp_path: Path) -> None:
    model = spec(tmp_path, {"/ok": get()})
    assert chosen(model).template == "/ok"
    assert unavailable("a\x1b[31mb").reason == "a\\x1b[31mb"


def test_the_default_credential_is_what_hermetic_client_would_send() -> None:
    assert not has_default_credential(None)
    assert not has_default_credential(Auth({}, {}, frozenset(), ()))
    assert has_default_credential(Auth({"Authorization": "Bearer x"}, {}, frozenset(), ()))
    assert has_default_credential(Auth({}, {"k": "v"}, frozenset(), ()))


def strict(record: Any) -> CanaryProbeReport:
    """The strict canary of a record."""
    assert record.canary is not None
    found: CanaryProbeReport = record.canary.canaries[0]
    assert found.kind == "strict"
    return found


def both_unavailable(reason: str) -> CanaryReport:
    return CanaryReport(canaries=[unavailable(reason), unavailable(reason, None, "tolerant")])


# --- the state machine ---

OPERATION = CanaryOperation(
    method="GET",
    template="/ping",
    path="/ping",
    query={},
    headers={},
    statuses=frozenset({200}),
    any_2xx=False,
    needs_credential=False,
)


class Script:
    """A probe that answers what it was told, in order, then keeps repeating the last."""

    def __init__(self, *answers: int | str | None) -> None:
        self.answers = list(answers)
        self.calls = 0

    def __call__(self) -> Answer:
        value = self.answers[min(self.calls, len(self.answers) - 1)]
        self.calls += 1
        if isinstance(value, str):
            return Answer(None, value)  # type: ignore[arg-type]
        return Answer(value)


def no_wait(_seconds: float) -> None:
    """The delay before a confirming probe, skipped."""


def watch(script: Script) -> CanaryWatch:
    watcher = CanaryWatch(OPERATION, script, clock=lambda: "T", sleep=no_wait)
    watcher.start()
    return watcher


def test_the_first_break_names_the_test_that_had_just_run() -> None:
    watcher = watch(Script(200, 200, 200, 500, 500))
    for test in ("t1", "t2", "t3"):
        watcher.after_test(test)
    report = watcher.report()
    assert report.state == "watched" and report.operation == "GET /ping"
    assert report.probes == 5  # the one before the first test, one after each, one to confirm
    (found,) = report.breaks
    assert (found.test_id, found.before, found.after) == ("t3", 200, 500)
    assert found.detail == "answered 500" and found.at == "T" and found.recovered_after is None
    assert report.tests_after_break == 0


def test_later_tests_are_counted_and_not_blamed() -> None:
    watcher = watch(Script(200, 200, 500))
    for test in ("t1", "t2", "t3", "t4", "t5"):
        watcher.after_test(test)
    report = watcher.report()
    assert [b.test_id for b in report.breaks] == ["t2"]
    assert report.tests_after_break == 3 and report.breaks[0].tests_after == 3


def test_a_second_break_answers_for_the_status_the_recovery_gave() -> None:
    watcher = CanaryWatch(TOLERANT, Script(404, 404, 503, 503, 201, 500, 500), sleep=no_wait)
    watcher.start()
    for test in ("t1", "t2", "t3", "t4"):
        watcher.after_test(test)
    first, second = watcher.report().breaks
    assert (first.before, first.recovered_after) == (404, "t3")
    assert (second.test_id, second.before, second.after) == ("t4", 201, 500)


def test_a_recovery_is_recorded_and_a_second_break_is_a_new_finding() -> None:
    watcher = watch(Script(200, 200, 503, 503, 200, 200, 404, 404, 404, 200))
    for test in ("t1", "t2", "t3", "t4", "t5", "t6", "t7"):
        watcher.after_test(test)
    first, second = watcher.report().breaks
    assert (first.test_id, first.after, first.recovered_after) == ("t2", 503, "t3")
    assert (second.test_id, second.before, second.after) == ("t5", 200, 404)
    assert second.detail == "answered 404, not a documented 2xx"
    assert second.recovered_after == "t7" and first.tests_after == 1 and second.tests_after == 2


def test_a_service_that_flaps_is_a_bounded_number_of_findings() -> None:
    watcher = watch(Script(*([200] + [500, 500, 200] * (MAX_CANARY_BREAKS + 5))))
    for index in range(2 * (MAX_CANARY_BREAKS + 5)):
        watcher.after_test(f"t{index}")
    report = watcher.report()
    assert len(report.breaks) == MAX_CANARY_BREAKS and report.breaks_omitted == 5
    assert all(b.recovered_after for b in report.breaks)


def test_a_break_past_the_cap_is_counted_with_the_tests_after_it() -> None:
    watcher = watch(Script(*([200] + [500, 500, 200] * MAX_CANARY_BREAKS + [500])))
    for index in range(2 * MAX_CANARY_BREAKS + 3):
        watcher.after_test(f"t{index}")
    report = watcher.report()
    assert report.breaks_omitted == 1 and report.tests_after_break == MAX_CANARY_BREAKS + 2


def test_a_service_that_was_not_healthy_before_the_first_test_is_unavailable() -> None:
    for first in (500, 404, None, "timeout"):
        watcher = watch(Script(first, 500))
        watcher.after_test("t1")
        report = watcher.report()
        assert report.state == "unavailable" and report.breaks == []
        assert report.reason is not None
        assert report.reason.startswith("the service did not pass its own canary before")
        assert report.probes == 1


def test_no_answer_is_a_break_with_the_reason() -> None:
    watcher = watch(Script(200, "timeout", "dropped", 200))
    for test in ("t1", "t2", "t3"):
        watcher.after_test(test)
    (found,) = watcher.report().breaks
    assert (found.test_id, found.after, found.detail) == ("t1", None, "no answer: timeout")
    assert found.recovered_after == "t2"  # blamed for the first answer, not the confirming one


def test_a_status_the_spec_does_not_document_is_a_break() -> None:
    watcher = watch(Script(200, 201))
    watcher.after_test("t1")
    assert watcher.report().breaks[0].detail == "answered 201, not a documented 2xx"


def test_a_weird_status_is_recorded_as_it_came() -> None:
    watcher = watch(Script(200, 999))
    watcher.after_test("t1")
    assert watcher.report().breaks[0].after == 999


def test_after_unanswered_probes_the_canary_is_sent_only_now_and_then() -> None:
    script = Script(200, None)
    watcher = watch(script)
    tests = SLOW_AFTER + 2 * SLOW_EVERY
    for index in range(tests):
        watcher.after_test(f"t{index}")
    # the first SLOW_AFTER tests are probed; of the rest, every SLOW_EVERYth test
    assert script.calls == 1 + SLOW_AFTER + 2
    report = watcher.report()
    assert report.tests_after_break == tests - 1  # every test after the culprit is counted


def test_the_canary_answering_again_ends_the_backoff() -> None:
    script = Script(*([200] + [None] * SLOW_AFTER + [200] + [None]))
    watcher = watch(script)
    for index in range(SLOW_AFTER + SLOW_EVERY + 2):
        watcher.after_test(f"t{index}")
    report = watcher.report()
    # the confirming request is one of the unanswered ones, so the spacing begins a test sooner
    assert report.breaks[0].recovered_after == f"t{SLOW_AFTER + SLOW_EVERY - 2}"
    assert report.breaks[1].test_id == f"t{SLOW_AFTER + SLOW_EVERY - 1}"


def test_the_canary_stops_after_its_request_budget() -> None:
    watcher = watch(Script(200))
    for index in range(MAX_PROBES + 5):
        watcher.after_test(f"t{index}")
    report = watcher.report()
    assert report.probes == MAX_PROBES and report.breaks == []
    assert report.note is not None and str(MAX_PROBES) in report.note


def test_text_in_the_report_is_masked_and_a_test_id_is_kept_exactly() -> None:
    watcher = watch(Script(200, "timeout"))
    odd = "t\x1b[2Jx" + "y" * 1000
    watcher.after_test(odd)
    report = watcher.report(lambda text: text.replace("no answer", "[REDACTED]"))
    (found,) = report.breaks
    assert found.test_id == odd  # the id a result has, whatever it holds
    assert found.detail == "[REDACTED]: timeout"


def test_the_safe_path_rule_and_how_fast_it_decides() -> None:
    accepted = ["/", "/a", "/a/b", "/a/", "/a%20b/c.d_e~f-g"]
    rejected = ["", "a", "//", "/a//b", "//a", "/a b", "/a?b", "/a:b", "/a@b", "/a+b"]
    assert all(_SAFE_PATH.fullmatch(path) for path in accepted)
    assert not any(_SAFE_PATH.fullmatch(path) for path in rejected)
    started = time.perf_counter()
    for tail in ":@+":
        assert _SAFE_PATH.fullmatch("/" + "a" * 50_000 + tail) is None
        assert _SAFE_PATH.fullmatch("/" + "a/" * 25_000 + tail) is None
    assert time.perf_counter() - started < 2  # a nested quantifier takes longer than the universe


def test_an_id_longer_than_the_text_limit_still_gets_its_warning(
    service: Service, tmp_path: Path
) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    long = "x" * 400
    (suite / "test_api.py").write_text(
        "import pytest\n"
        f"@pytest.mark.parametrize('v', [1, 2], ids=[{long!r}, 'second'])\n"
        "def test_case(hermetic_client, v):\n"
        "    assert hermetic_client.post('/user', json={}).status_code == 201\n"
    )
    result, store = run(tmp_path, service, suite, "--no-fail-on-break")
    assert result.exit_code == 0, result.output
    record = store.get("svc", store.list()[0].run_id)
    (found,) = strict(record).breaks
    (culprit,) = [r for r in record.results if r.test_id == found.test_id]
    assert len(found.test_id) > MAX_CANARY_TEXT and culprit.warnings


def test_a_control_character_in_an_id_is_matched_to_its_result() -> None:
    plugin = HermeticPlugin("http://127.0.0.1:9", timeout=1.0, canary=[OPERATION])
    odd = "t.py::test_x[a\x1bb]"
    plugin.results.append(make_result("passed", test_id=odd))
    plugin._warn_culprits(
        CanaryProbeReport(
            kind="strict",
            operation="GET /ping",
            state="watched",
            breaks=[CanaryBreak(test_id=odd, before=200, after=500, detail="answered 500")],
        )
    )
    assert "service canary (strict)" in plugin.results[0].warnings[0]


def test_a_fault_making_the_report_is_logged_and_the_run_keeps_its_results(
    service: Service,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def explode(self: CanaryWatch, mask: Any = None) -> None:
        raise RuntimeError("bug with tok-secret-1")

    monkeypatch.setattr(CanaryWatch, "report", explode)
    reports: list[CanaryProbeReport] = []
    with caplog.at_level(logging.WARNING):
        results = execute_suite(
            write_suite(tmp_path, HEALTHY),
            service.url,
            canary=[operation(path="/ping"), TOLERANT],
            canary_reports=reports,
        )
    assert [r.status for r in results] == ["passed"]
    assert [(r.kind, r.state) for r in reports] == [
        ("strict", "unavailable"),
        ("tolerant", "unavailable"),
    ]
    assert "error of its own" in str(reports[0].reason)
    assert "service canary failed at report: RuntimeError" in caplog.text
    assert "secret" not in caplog.text


def test_an_unavailable_report_is_masked_too() -> None:
    watcher = watch(Script(500))
    report = watcher.report(lambda text: text.replace("GET", "G-E-T"))
    assert report.operation == "G-E-T /ping" and report.reason is not None
    assert "G-E-T" in report.reason


# --- the request ---


class Service:
    """A service on a local port that records what its requests carried."""

    def __init__(self) -> None:
        self.requests: list[tuple[str, str, dict[str, str]]] = []
        self.broken = False
        self.status = 200
        self.delay = 0.0
        self.selective = False  # once broken, only a read of a missing id answers 500
        self.flaky = False  # an empty POST makes the next read answer 500 once, then it recovers
        self.fail_next = 0
        service = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                service.requests.append((self.command, self.path, dict(self.headers.items())))
                if self.command == "POST" and body.strip() == b"{}":
                    service.broken = not service.flaky
                    service.fail_next = 1 if service.flaky else 0
                time.sleep(service.delay)
                status = 500 if service.broken and self.command == "GET" else service.status
                if service.fail_next and self.command == "GET":
                    service.fail_next -= 1
                    status = 500
                if service.selective and self.command == "GET":
                    missing = "hermetic-canary-missing" in self.path
                    status = 500 if service.broken and missing else 404 if missing else 200
                if self.path.startswith("/redirect"):
                    self.send_response(302)
                    self.send_header("Location", "http://elsewhere.invalid/x")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                payload = b'{"ok": true}'
                self.send_response(status if self.command == "GET" else 201)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _answer

            def log_message(self, format: str, *args: object) -> None:
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join()


@pytest.fixture(autouse=True)
def no_confirmation_delay(monkeypatch: pytest.MonkeyPatch) -> None:
    """Runs through the plugin do not wait for the confirming probe."""
    monkeypatch.setattr("hermetic.execute.canary.CONFIRM_DELAY", 0.0)


@pytest.fixture
def service() -> Iterator[Service]:
    running = Service()
    try:
        yield running
    finally:
        running.stop()


def operation(**changes: Any) -> CanaryOperation:
    fields = {**OPERATION.__dict__, **changes}
    return CanaryOperation(**fields)


def probe(
    target: str,
    auth: Auth | None = None,
    *,
    timeout: float = 5.0,
    no_proxy: bool = False,
    **op: Any,
) -> CanaryProbe:
    return CanaryProbe(
        operation(**op),
        target,
        auth or Auth({}, {}, frozenset(), ()),
        no_proxy=lambda: no_proxy,
        timeout=timeout,
    )


def test_the_probe_sends_one_get_with_the_credential_and_the_stated_values(
    service: Service,
) -> None:
    auth = Auth({"Authorization": "Bearer s3cret-token"}, {"api_key": "k-123456"}, frozenset(), ())
    answer = probe(
        service.url, auth, path="/pets/7", query={"kind": "dog"}, headers={"X-Region": "eu"}
    )()
    assert answer == Answer(200)
    ((method, path, headers),) = service.requests
    assert method == "GET" and path.startswith("/pets/7?")
    assert "kind=dog" in path and "api_key=k-123456" in path
    assert headers["Authorization"] == "Bearer s3cret-token" and headers["X-Region"] == "eu"
    assert headers["Accept-Encoding"] == "identity" and "traceparent" not in headers
    assert "Cookie" not in headers


def test_the_probe_honours_the_base_path_of_the_target(service: Service) -> None:
    assert probe(service.url + "/api/v3", path="/ping")() == Answer(200)
    assert service.requests[0][1] == "/api/v3/ping"


def test_a_redirect_is_an_answer_and_is_not_followed(service: Service) -> None:
    assert probe(service.url, path="/redirect")() == Answer(302)
    assert len(service.requests) == 1


def test_a_proxy_is_ignored_when_the_run_has_a_credential(
    service: Service, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    assert probe(service.url, no_proxy=True)() == Answer(200)


def test_the_probe_reports_why_there_was_no_answer(service: Service) -> None:
    service.stop()
    assert probe(service.url)() == Answer(None, "unreachable")


def test_a_slow_service_times_out_instead_of_holding_every_test(service: Service) -> None:
    service.delay = 1.0
    assert probe(service.url, timeout=0.2)() == Answer(None, "timeout")


def test_a_failed_login_is_no_answer_and_says_so() -> None:
    class Broken(Auth):
        def ensure(self) -> None:
            raise AuthError("login refused for hunter2")

    answer = probe("http://127.0.0.1:9", Broken({}, {}, frozenset(), ()))()
    assert answer == Answer(None, "login")


def test_a_fault_of_the_probe_is_logged_once_and_never_raised(
    service: Service, caplog: pytest.LogCaptureFixture
) -> None:
    class Faulty(Auth):
        def request_headers(self) -> dict[str, str]:
            raise RuntimeError("bug with hunter2")

    broken = probe(service.url, Faulty({}, {}, frozenset(), ()))
    with caplog.at_level(logging.WARNING):
        assert broken() == Answer(None, "other") and broken() == Answer(None, "other")
    assert [r.getMessage() for r in caplog.records] == [
        "service canary request failed: RuntimeError"
    ]
    assert service.requests == []


def test_a_request_to_another_origin_is_refused_before_it_is_sent(service: Service) -> None:
    other = probe(service.url, path="http://127.0.0.1:9/x")
    assert other() == Answer(None, "other") and service.requests == []


def test_the_kinds_of_no_answer() -> None:
    assert no_answer_kind(httpx.ReadTimeout("t")) == "timeout"
    assert no_answer_kind(httpx.ConnectError("c")) == "unreachable"
    assert no_answer_kind(httpx.RemoteProtocolError("r")) == "dropped"
    assert no_answer_kind(httpx.ReadError("r")) == "dropped"
    assert no_answer_kind(httpx.UnsupportedProtocol("u")) == "other"


# --- in a run ---

PETSTORE_LIKE = {
    "/user/{name}": get(param("name", "path", {"type": "string", "example": "x"})),
    "/user": {"post": {"operationId": "createUser", "responses": OK}},
}


def write_suite(tmp_path: Path, *tests: tuple[str, str]) -> Path:
    suite = tmp_path / "suite"
    suite.mkdir()
    body = "".join(f"def {name}(hermetic_client):\n    {code}\n\n" for name, code in tests)
    (suite / "test_api.py").write_text(body)
    return suite


EMPTY_BODY = (
    "test_create_user_empty_body",
    "assert hermetic_client.post('/user', json={}).status_code == 201",
)
READ = ("test_read", "assert hermetic_client.get('/user/x').status_code in (200, 500)")
HEALTHY = ("test_healthy", "assert True")


def run(tmp_path: Path, service: Service, suite: Path, *extra: str) -> tuple[Any, FileRunStore]:
    model_file = tmp_path / "openapi.json"
    model_file.write_text(
        json.dumps(
            {
                "openapi": "3.0.3",
                "info": {"title": "svc", "version": "1"},
                "paths": PETSTORE_LIKE,
            }
        )
    )
    history = tmp_path / "history"
    result = runner.invoke(
        app,
        [
            "run", str(suite), "--target", service.url, "--service", "svc",
            "--spec", str(model_file), "--no-auth", "--history-dir", str(history),
            "--no-service-checks", *extra,
        ],
    )  # fmt: skip
    return result, FileRunStore(history)


def test_a_run_names_the_test_after_which_the_service_stopped_answering(
    service: Service, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, HEALTHY, EMPTY_BODY, READ, ("test_zz", "assert True"))
    result, store = run(tmp_path, service, suite, "--no-fail-on-break")
    assert result.exit_code == 0, result.output  # no status, cause or exit code is changed
    (summary,) = store.list()
    record = store.get("svc", summary.run_id)
    canary = strict(record)
    assert canary.state == "watched"
    assert canary.operation == "GET /user/{name}"
    (found,) = canary.breaks
    assert found.test_id.endswith("test_create_user_empty_body")
    assert (found.before, found.after) == (200, 500)
    assert canary.tests_after_break == 2 and canary.probes == 6
    assert [r.status for r in record.results] == ["passed"] * 4
    culprit = next(r for r in record.results if r.test_id == found.test_id)
    assert len(culprit.warnings) == 1 and "service canary" in culprit.warnings[0]
    assert all(not r.warnings for r in record.results if r is not culprit)
    assert "Service health between tests" in result.output
    assert f"Stopped answering after {found.test_id}" in result.output.replace("\\", "")


def test_canary_requests_are_not_the_tests_exchanges_or_coverage(
    service: Service, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, HEALTHY, ("test_healthy_too", "assert True"))
    result, store = run(tmp_path, service, suite, "--no-fail-on-break")
    assert result.exit_code == 0, result.output
    record = store.get("svc", store.list()[0].run_id)
    assert all(r.exchanges == [] for r in record.results)
    assert record.spec_coverage is not None and record.spec_coverage.operations.covered == 0
    assert strict(record).probes == 3
    assert [r[0] for r in service.requests] == ["GET"] * 3


def test_no_canary_leaves_the_record_without_one_and_sends_nothing(
    service: Service, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, HEALTHY)
    result, store = run(tmp_path, service, suite, "--no-canary")
    assert result.exit_code == 0, result.output
    assert store.get("svc", store.list()[0].run_id).canary is None
    assert service.requests == []
    assert "Service health" not in result.output


def test_a_run_without_a_spec_says_the_canary_could_not_be_chosen(
    service: Service, tmp_path: Path
) -> None:
    record = run_suite(
        write_suite(tmp_path, HEALTHY), service.url, FileRunStore(tmp_path / "h"), [], service="s"
    )
    assert [c.state for c in record.canary.canaries] == ["unavailable", "unavailable"]  # type: ignore[union-attr]
    assert strict(record).reason is not None and "--spec" in str(strict(record).reason)
    assert service.requests == []


def test_a_spec_with_no_safe_read_says_so_and_sends_nothing(
    service: Service, tmp_path: Path
) -> None:
    model = spec(tmp_path, {"/user": PETSTORE_LIKE["/user"]})
    record = run_suite(
        write_suite(tmp_path, HEALTHY), service.url, FileRunStore(tmp_path / "h"), [],
        service="s", model=model,
    )  # fmt: skip
    assert strict(record).state == "unavailable" and strict(record).operation is None
    assert service.requests == []


def test_a_service_unhealthy_from_the_start_is_not_a_finding(
    service: Service, tmp_path: Path
) -> None:
    service.status = 503
    result, store = run(tmp_path, service, write_suite(tmp_path, HEALTHY, HEALTHY))
    record = store.get("svc", store.list()[0].run_id)
    assert strict(record).state == "unavailable"
    assert strict(record).breaks == [] and strict(record).probes == 1
    assert "did not pass its own canary" in result.output
    assert all(not r.warnings for r in record.results)


def test_a_failing_test_keeps_its_status_and_the_exit_code(
    service: Service, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, EMPTY_BODY, ("test_bad", "assert False"))
    result, store = run(tmp_path, service, suite)
    assert result.exit_code == 1
    record = store.get("svc", store.list()[0].run_id)
    assert [r.status for r in record.results] == ["passed", "failed"]
    assert len(strict(record).breaks) == 1


def test_the_credential_of_the_run_is_sent_by_the_canary_and_masked_in_the_record(
    service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CANARY_KEY", "canary-key-98765")
    model_file = tmp_path / "openapi.json"
    model_file.write_text(
        json.dumps(
            {
                "openapi": "3.0.3",
                "info": {"title": "svc", "version": "1"},
                "paths": {"/ping": get(security=[{"k": []}])},
                "components": {
                    "securitySchemes": {"k": {"type": "apiKey", "in": "header", "name": "X-Key"}}
                },
            }
        )
    )
    result = runner.invoke(
        app,
        [
            "run", str(write_suite(tmp_path, HEALTHY)), "--target", service.url,
            "--service", "svc", "--spec", str(model_file), "--auth", "header:X-Key=CANARY_KEY",
            "--history-dir", str(tmp_path / "h"),
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert {r[2]["X-Key"] for r in service.requests} == {"canary-key-98765"}
    record = FileRunStore(tmp_path / "h").get("svc", FileRunStore(tmp_path / "h").list()[0].run_id)
    assert strict(record).state == "watched"
    assert "canary-key-98765" not in record.model_dump_json()


def execute(
    tmp_path: Path, service: Service, suite: Path, **options: Any
) -> list[CanaryProbeReport]:
    reports: list[CanaryProbeReport] = []
    execute_suite(
        suite, service.url, canary=[operation(path="/user/x")], canary_reports=reports, **options
    )
    return reports


def test_the_plugin_reports_nothing_without_a_canary(service: Service, tmp_path: Path) -> None:
    reports: list[CanaryProbeReport] = []
    execute_suite(write_suite(tmp_path, HEALTHY), service.url, canary_reports=reports)
    assert reports == [] and service.requests == []


def test_a_run_that_collects_no_test_has_no_canary_request(
    service: Service, tmp_path: Path
) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text("raise RuntimeError('collection fails')\n")
    (report,) = execute(tmp_path, service, suite)
    assert report.state == "unavailable" and service.requests == []
    assert report.reason == "no test ran, so the canary was not sent"


def test_a_fault_of_the_canary_never_costs_the_run_its_results(
    service: Service,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def explode(self: CanaryWatch, test_id: str) -> None:
        raise RuntimeError("bug with tok-secret-1")

    monkeypatch.setattr(CanaryWatch, "after_test", explode)
    suite = write_suite(tmp_path, HEALTHY, ("test_healthy_too", "assert True"))
    reports: list[CanaryProbeReport] = []
    with caplog.at_level(logging.WARNING):
        results = execute_suite(
            suite, service.url, canary=[operation(path="/ping")], canary_reports=reports
        )
    assert [r.status for r in results] == ["passed", "passed"]
    (report,) = reports
    assert report.state == "watched" and report.note is not None
    assert "error of its own (at check)" in report.note
    assert [r.getMessage() for r in caplog.records] == [
        "service canary failed at check: RuntimeError"
    ]


def test_a_canary_that_cannot_start_is_unavailable_and_the_run_goes_on(
    service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(self: CanaryWatch) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr(CanaryWatch, "start", explode)
    reports: list[CanaryProbeReport] = []
    results = execute_suite(
        write_suite(tmp_path, HEALTHY),
        service.url,
        canary=[operation(path="/ping")],
        canary_reports=reports,
    )
    assert [r.status for r in results] == ["passed"]
    assert reports[0].state == "unavailable"
    assert reports[0].reason == "the canary stopped after an error of its own (at start)"


def test_a_probe_construction_fault_is_guarded_too(
    service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def explode(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("bug")

    monkeypatch.setattr("hermetic.execute.plugin.CanaryProbe.__init__", explode)
    reports: list[CanaryProbeReport] = []
    execute_suite(
        write_suite(tmp_path, HEALTHY), service.url,
        canary=[operation(path="/ping")], canary_reports=reports,
    )  # fmt: skip
    assert reports[0].state == "unavailable"


def test_the_canary_names_a_test_its_result_does_not_have_by_its_node_id() -> None:
    plugin = HermeticPlugin("http://127.0.0.1:9", timeout=1.0, canary=[OPERATION])
    assert plugin._canary_id("t.py::test_x") == "t.py::test_x"


def test_a_parametrized_test_is_named_as_its_result_names_it(
    service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CASE_SECRET", "secret-case-value-1")
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(
        "import os, pytest\n"
        "@pytest.mark.parametrize('v', [os.environ['CASE_SECRET']])\n"
        "def test_case(hermetic_client, v):\n"
        "    r = hermetic_client.post('/user', json={}, headers={'X-Api-Key': v})\n"
        "    assert r.status_code == 201\n"
    )
    model = tmp_path / "openapi.json"
    model.write_text(
        json.dumps(
            {"openapi": "3.0.3", "info": {"title": "s", "version": "1"}, "paths": PETSTORE_LIKE}
        )
    )
    result = runner.invoke(
        app,
        [
            "run", str(suite), "--target", service.url, "--service", "svc", "--spec", str(model),
            "--no-auth", "--no-fail-on-break", "--history-dir", str(tmp_path / "h"),
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    record = FileRunStore(tmp_path / "h").get("svc", FileRunStore(tmp_path / "h").list()[0].run_id)
    (found,) = strict(record).breaks
    assert found.test_id == record.results[0].test_id
    assert "secret-case-value-1" not in found.test_id


# --- reports ---


def reported(canary: CanaryProbeReport) -> tuple[str, str]:
    record = make_record(canary=CanaryReport(canaries=[canary]))
    return render_markdown(record), render_html(record)


BREAK = {
    "test_id": "t.py::test_<b>x</b>",
    "before": 200,
    "after": None,
    "detail": "no answer: timeout",
    "at": "2026-01-01T00:00:00+00:00",
    "tests_after": 2,
    "recovered_after": "t.py::test_<i>y</i>",
}


def test_the_reports_name_the_culprit_and_say_what_followed() -> None:
    canary = CanaryProbeReport.model_validate(
        {
            "kind": "strict",
            "operation": "GET /a_b",
            "state": "watched",
            "probes": 7,
            "breaks": [BREAK, {**BREAK, "before": None, "after": 500, "recovered_after": None}],
            "breaks_omitted": 3,
            "tests_after_break": 4,
            "note": "n<o>te",
        }
    )
    markdown, html = reported(canary)
    assert "## Service health between tests" in markdown
    assert "<h2>Service health between tests</h2>" in html
    for text in (markdown, html):
        assert "Stopped answering after" in text
        assert "it had answered 200, then no answer: timeout" in text
        assert "it had answered nothing healthy, then no answer: timeout" in text
        assert "2 tests ran after it while it still failed" in text
        assert "may be consequences" in text and "3 more breaks" in text
    assert "<b>" not in markdown and "<b>" not in html and "<i>" not in html
    assert "test\\_&lt;b&gt;x&lt;/b&gt;" not in html
    assert "&lt;b&gt;x&lt;/b&gt;" in html and "\\<b\\>" in markdown
    assert "Answered again after" in markdown and "n&lt;o&gt;te" in html


def test_a_healthy_canary_is_one_line_and_an_unavailable_one_says_why() -> None:
    healthy = CanaryProbeReport(kind="strict", operation="GET /ping", state="watched", probes=3)
    markdown, html = reported(healthy)
    assert "Canary GET /ping: 3 requests, answered after every test" in markdown
    assert "Stopped answering" not in markdown and "Stopped answering" not in html
    off = CanaryProbeReport(kind="strict", state="unavailable", reason="no <script> here")
    markdown, html = reported(off)
    assert "not run: no" in markdown and "&lt;script&gt;" in html and "<script>" not in html
    assert (
        "not run: no reason" in reported(CanaryProbeReport(kind="strict", state="unavailable"))[0]
    )


def test_a_record_without_a_canary_has_no_section() -> None:
    markdown, html = render_markdown(make_record()), render_html(make_record())
    assert "Service health" not in markdown and "Service health" not in html


def test_an_older_record_without_the_field_reads_as_none() -> None:
    data = make_record().model_dump(mode="json")
    data.pop("canary")
    from hermetic.history import RunRecord

    assert RunRecord.model_validate(data).canary is None


def test_a_fault_choosing_the_canary_is_logged_and_recorded_not_raised(
    service: Service,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def explode(model: ServiceModel, *, has_credential: bool) -> str:
        raise RuntimeError("bug")

    monkeypatch.setattr("hermetic.runner.choose_canary", explode)
    model = spec(tmp_path, {"/ping": get()})
    with caplog.at_level(logging.WARNING):
        record = run_suite(
            write_suite(tmp_path, HEALTHY),
            service.url,
            FileRunStore(tmp_path / "h"),
            [],
            service="s",
            model=model,
        )
    assert record.results[0].status == "passed"
    assert strict(record) == unavailable("choosing the canary operation failed")
    assert record.canary is not None and record.canary.canaries[1].state == "unavailable"
    assert "the strict service canary could not be chosen" in caplog.text and service.requests == []


def test_a_break_whose_test_has_no_result_is_reported_without_a_warning() -> None:
    plugin = HermeticPlugin("http://127.0.0.1:9", timeout=1.0, canary=[OPERATION])
    plugin._warn_culprits(
        CanaryProbeReport(
            kind="strict",
            operation="GET /ping",
            state="watched",
            breaks=[CanaryBreak(test_id="gone", before=200, after=500, detail="answered 500")],
        )
    )
    assert plugin.results == []


# --- the tolerant canary ---


def users() -> dict[str, Any]:
    return {
        "/health": get(),
        "/user/login": get(),
        "/user/{username}": get(param("username", "path")),
        "/user": {"post": {"operationId": "createUser", "responses": OK}},
        "/store/order/{orderId}": get(param("orderId", "path", {"type": "integer"})),
    }


def tolerant(model: ServiceModel, *, credential: bool = False) -> CanaryOperation:
    found = choose_tolerant(model, has_credential=credential)
    assert isinstance(found, CanaryOperation), found
    return found


def test_the_tolerant_canary_asks_for_an_id_that_cannot_exist(tmp_path: Path) -> None:
    model = spec(tmp_path, {"/pets/{id}": get(param("id", "path"))})
    operation = tolerant(model)
    assert operation.kind == "tolerant" and operation.path == "/pets/hermetic-canary-missing"
    assert operation.accepts(404) and operation.accepts(400) and operation.accepts(200)
    assert not operation.accepts(500) and not operation.accepts(None)
    ints = spec(tmp_path, {"/n/{id}": get(param("id", "path", {"type": "integer"}))})
    assert tolerant(ints).path == "/n/2147483646"


def test_the_tolerant_canary_is_in_the_family_the_spec_lets_tests_write_to_most(
    tmp_path: Path,
) -> None:
    assert tolerant(spec(tmp_path, users())).template == "/user/{username}"
    writes = {**users(), "/store/order": {"post": {"operationId": "o", "responses": OK}}}
    writes["/store/order/{orderId}"]["delete"] = {
        "parameters": [param("orderId", "path", {"type": "integer"})],
        "responses": OK,
    }
    assert tolerant(spec(tmp_path, writes)).template == "/store/order/{orderId}"  # 2 vs 1


def test_a_tie_in_writes_goes_to_the_first_in_spec_order(tmp_path: Path) -> None:
    model = spec(
        tmp_path, {"/a/{id}": get(param("id", "path")), "/b/{id}": get(param("id", "path"))}
    )
    assert tolerant(model).template == "/a/{id}"


@pytest.mark.parametrize(
    "paths",
    [
        {"/x": get()},  # nothing to make up
        {"/x/{id}": get(param("id", "path", {"type": "boolean"}))},
        {"/x/{id}": get(param("id", "path", {"type": "string", "example": ".."}))},
        {"/x/{id}/{other}": get(param("id", "path"), param("other", "path"))},  # two unknowns
        {"/x/{id}": get(param("id", "path"), param("q", "query"))},  # a second unknown
        {"/x/{id}": get(param("id", "path"), param("c", "cookie", {"example": "a"}))},
        {"/x/{id}": get(param("id", "path"), deprecated=True)},
    ],
)
def test_an_operation_that_needs_more_than_one_made_up_id_is_not_tolerant(
    tmp_path: Path, paths: dict[str, Any]
) -> None:
    reason = choose_tolerant(spec(tmp_path, paths), has_credential=True)
    assert isinstance(reason, str) and "no GET operation with one required path" in reason


def test_a_tolerant_canary_can_carry_other_stated_values(tmp_path: Path) -> None:
    model = spec(
        tmp_path,
        {
            "/x/{id}": get(
                param("id", "path"), param("v", "query", {"type": "string", "example": "1"})
            )
        },
    )
    assert tolerant(model).query == {"v": "1"}


def test_a_protected_tolerant_read_needs_a_credential_and_comes_after_an_open_one(
    tmp_path: Path,
) -> None:
    schemes = {"securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "K"}}}
    secured = {"/a/{id}": get(param("id", "path"), security=[{"key": []}])}
    model = spec(tmp_path, secured, components=schemes)
    assert tolerant(model, credential=True).needs_credential
    reason = choose_tolerant(model, has_credential=False)
    assert isinstance(reason, str) and "needs a credential" in reason
    both = {**secured, "/b/{id}": get(param("id", "path"))}
    assert tolerant(spec(tmp_path, both, components=schemes), credential=True).template == "/b/{id}"


TOLERANT = operation(kind="tolerant", path="/user/hermetic-canary-missing", template="/user/{u}")


def test_a_404_is_healthy_for_the_tolerant_canary_and_a_500_is_the_break() -> None:
    watcher = CanaryWatch(
        TOLERANT, Script(404, 404, 400, 500, 500, 404), sleep=no_wait, clock=lambda: "T"
    )
    watcher.start()
    for test in ("t1", "t2", "t3", "t4"):
        watcher.after_test(test)
    report = watcher.report()
    assert report.kind == "tolerant" and report.state == "watched"
    (found,) = report.breaks
    assert (found.test_id, found.before, found.after) == ("t3", 400, 500)
    assert found.recovered_after == "t4"


def test_the_tolerant_canary_must_be_healthy_before_the_first_test() -> None:
    watcher = CanaryWatch(TOLERANT, Script(503))
    watcher.start()
    watcher.after_test("t1")
    report = watcher.report()
    assert report.state == "unavailable" and report.kind == "tolerant"
    assert report.reason is not None and "answered 503" in report.reason


def test_the_probe_budget_is_shared_by_every_canary() -> None:
    budget = ProbeBudget()
    first = CanaryWatch(OPERATION, Script(200), budget=budget)
    second = CanaryWatch(TOLERANT, Script(404), budget=budget)
    first.start()
    second.start()
    for index in range(MAX_PROBES):
        first.after_test(f"t{index}")
        second.after_test(f"t{index}")
    assert budget.used == MAX_PROBES
    assert first.report().probes + second.report().probes == MAX_PROBES
    assert second.report().note is not None


def test_the_petstore_pattern_is_caught_by_the_tolerant_canary_not_the_strict_one(
    service: Service, tmp_path: Path
) -> None:
    service.selective = True
    spec(tmp_path, users())
    model_file = tmp_path / "spec.json"
    suite = write_suite(tmp_path, HEALTHY, EMPTY_BODY, ("test_after", "assert True"))
    result = runner.invoke(
        app,
        [
            "run", str(suite), "--target", service.url, "--service", "svc", "--no-service-checks",
            "--spec", str(model_file), "--no-auth", "--no-fail-on-break",
            "--history-dir", str(tmp_path / "h"),
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    store = FileRunStore(tmp_path / "h")
    record = store.get("svc", store.list()[0].run_id)
    assert record.canary is not None
    first, second = record.canary.canaries
    assert (first.kind, first.operation, first.breaks) == ("strict", "GET /health", [])
    assert (second.kind, second.operation) == ("tolerant", "GET /user/{username}")
    (found,) = second.breaks
    assert found.test_id.endswith("test_create_user_empty_body")
    assert (found.before, found.after) == (404, 500)
    assert "Canary for a missing id" in result.output
    culprit = next(r for r in record.results if r.test_id == found.test_id)
    assert culprit.warnings and "(tolerant)" in culprit.warnings[0]
    assert [r.status for r in record.results] == ["passed"] * 3


def test_a_run_with_no_test_reports_every_canary_as_not_sent(
    service: Service, tmp_path: Path
) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text("raise RuntimeError('collection fails')\n")
    reports: list[CanaryProbeReport] = []
    execute_suite(suite, service.url, canary=[OPERATION, TOLERANT], canary_reports=reports)
    assert [(r.kind, r.state) for r in reports] == [("strict", "unavailable")] * 1 + [
        ("tolerant", "unavailable")
    ]


# --- a GET whose name suggests an effect ---


@pytest.mark.parametrize(
    "path",
    ["/user/logout", "/user/login", "/cache/reset", "/session/revoke", "/oauth/token",
     "/auth/signIn", "/admin/shutdown", "/jobs/stop", "/x/refresh-token", "/a_b/purge"],
)  # fmt: skip
def test_a_get_named_like_an_effect_is_never_the_canary(tmp_path: Path, path: str) -> None:
    model = spec(tmp_path, {path: get(), "/ok": get()})
    assert chosen(model).name == "GET /ok"


def test_the_operation_id_counts_as_well_as_the_path() -> None:
    plain = bare(path="/a")
    assert not looks_like_it_has_an_effect(plain)
    assert looks_like_it_has_an_effect(plain.model_copy(update={"operation_id": "logoutUser"}))
    assert looks_like_it_has_an_effect(plain.model_copy(update={"operation_id": "signIn"}))
    assert _candidate(plain.model_copy(update={"operation_id": "clear_cache"})) is None


def test_the_tolerant_canary_skips_them_too(tmp_path: Path) -> None:
    paths = {
        "/session/{id}/logout": get(param("id", "path")),
        "/pets/{id}": get(param("id", "path")),
    }
    assert tolerant(spec(tmp_path, paths)).template == "/pets/{id}"


def test_with_only_such_reads_the_canaries_are_unavailable_and_say_why(tmp_path: Path) -> None:
    model = spec(
        tmp_path,
        {"/user/logout": get(), "/session/{id}/revoke": get(param("id", "path"))},
    )
    for found in (
        choose_canary(model, has_credential=True),
        choose_tolerant(model, has_credential=True),
    ):
        assert isinstance(found, str) and "name suggests an effect" in found


def test_the_reason_does_not_mention_names_when_none_was_skipped(tmp_path: Path) -> None:
    model = spec(tmp_path, {"/a": {"post": {"responses": OK}}})
    for found in (
        choose_canary(model, has_credential=True),
        choose_tolerant(model, has_credential=True),
    ):
        assert isinstance(found, str) and "effect" not in found


def test_whole_words_only_so_an_innocent_name_is_not_excluded(tmp_path: Path) -> None:
    assert {"get", "user", "by", "name"} <= _words("getUserByName")
    assert {"users", "user", "id"} <= _words("/users/{userId}")
    assert "token" not in _words("/users/{userId}")
    assert {"pet", "id"} <= _words("/pet/{petId}")
    assert "login" in _words("/user/login")
    paths = {
        "/users/{userId}": get(param("userId", "path", {"type": "integer"})),
        "/pet/{petId}": get(param("petId", "path", {"type": "integer"})),
    }
    model = spec(tmp_path, paths)
    assert [looks_like_it_has_an_effect(op) for op in model.operations] == [False, False]
    assert tolerant(model).template == "/users/{userId}"


# --- the confirming probe: a flap is not a break ---


def test_a_failure_that_answers_healthily_again_is_transient_and_blames_no_test() -> None:
    watcher = watch(Script(200, 500, 200, 200))
    for test in ("t1", "t2"):
        watcher.after_test(test)
    report = watcher.report()
    assert report.breaks == [] and report.transient == 1 and report.tests_after_break == 0
    assert report.probes == 4  # the first, one per test, and the confirming one


def test_every_kind_of_failure_is_confirmed_before_it_is_blamed() -> None:
    for first in (500, 503, None, "timeout", "dropped", 404, 201):
        watcher = watch(Script(200, first, 200))
        watcher.after_test("t1")
        report = watcher.report()
        assert (report.breaks, report.transient) == ([], 1), first


def test_a_failure_that_is_still_there_on_the_confirming_probe_is_a_break() -> None:
    watcher = watch(Script(200, 503, 500))
    watcher.after_test("t1")
    report = watcher.report()
    (found,) = report.breaks
    # named for the test the first failing probe followed, and with what that probe answered
    assert (found.test_id, found.before, found.after) == ("t1", 200, 503)
    assert found.detail == "answered 503"
    assert report.transient == 0 and report.probes == 3


def test_a_failure_that_changes_its_kind_on_the_confirming_probe_is_still_a_break() -> None:
    watcher = watch(Script(200, 500, "timeout"))
    watcher.after_test("t1")
    assert [(b.after, b.detail) for b in watcher.report().breaks] == [(500, "answered 500")]


def test_the_confirming_probe_waits_first_and_only_on_the_change_to_failing() -> None:
    waits: list[float] = []
    script = Script(200, 200, 500, 500, 500, 500, 200, 200)
    watcher = CanaryWatch(OPERATION, script, sleep=waits.append)
    watcher.start()
    for test in ("t1", "t2", "t3", "t4", "t5"):
        watcher.after_test(test)
    # t2 failed and was confirmed; t3 and t4 failed while broken (not confirmed); t5 is healthy
    assert len(waits) == 1
    report = watcher.report()
    assert report.probes == 7 and [b.test_id for b in report.breaks] == ["t2"]
    assert report.breaks[0].recovered_after == "t5" and report.breaks[0].tests_after == 3


def test_a_failure_after_a_recovery_is_confirmed_again() -> None:
    waits: list[float] = []
    watcher = CanaryWatch(OPERATION, Script(200, 500, 500, 200, 500, 200, 200), sleep=waits.append)
    watcher.start()
    for test in ("t1", "t2", "t3", "t4"):
        watcher.after_test(test)
    report = watcher.report()
    assert [b.test_id for b in report.breaks] == ["t1"]
    assert report.breaks[0].recovered_after == "t2"
    assert report.transient == 1 and len(waits) == 2  # the second failure was a hiccup


def test_the_confirming_probe_counts_against_the_budget_and_the_backoff() -> None:
    budget = ProbeBudget()
    watcher = CanaryWatch(OPERATION, Script(200, None), budget=budget, sleep=no_wait)
    watcher.start()
    watcher.after_test("t1")
    assert budget.used == 3  # the confirming probe is a request like the others
    watcher.after_test("t2")  # two unanswered in a row, and this is the third
    assert budget.used == 4
    for index in range(SLOW_EVERY - 1):  # now spaced out: only every SLOW_EVERYth is sent
        watcher.after_test(f"later{index}")
    assert budget.used == 4
    watcher.after_test("the tenth")
    assert budget.used == 5


def test_a_confirmation_that_answers_resets_the_unanswered_count() -> None:
    script = Script(200, None, 200, None, 200)
    watcher = watch(script)
    for test in ("t1", "t2"):
        watcher.after_test(test)
    assert script.calls == 5 and watcher.report().transient == 2  # never spaced out


def test_without_a_request_left_a_failure_cannot_be_confirmed_and_is_no_finding() -> None:
    budget = ProbeBudget()
    watcher = CanaryWatch(OPERATION, Script(200, 500), budget=budget, sleep=no_wait)
    watcher.start()
    budget.used = MAX_PROBES - 1
    watcher.after_test("t1")
    report = watcher.report()
    assert report.breaks == [] and report.transient == 0
    assert report.note is not None and str(MAX_PROBES) in report.note
    watcher.after_test("t2")  # stopped
    assert budget.used == MAX_PROBES


def test_the_default_wait_is_short_and_is_a_real_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    assert 0 < CONFIRM_DELAY <= 1
    slept: list[float] = []
    monkeypatch.setattr("hermetic.execute.canary.time.sleep", slept.append)
    watcher = CanaryWatch(OPERATION, Script(200, 500, 200))
    watcher.start()
    watcher.after_test("t1")
    assert slept == [0.0]  # the autouse fixture set the delay to 0


def test_an_older_report_has_no_transient_count_and_no_decision() -> None:
    assert CanaryProbeReport(kind="strict", state="watched").transient == 0
    assert CanaryReport().fails_run is False


# --- --fail-on-break ---


def say(result: Any) -> str:
    return str(result.stderr)


def test_with_the_flag_a_break_fails_the_run_and_one_line_names_the_culprit(
    service: Service, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, HEALTHY, EMPTY_BODY, READ, ("test_zz", "assert True"))
    result, store = run(tmp_path, service, suite, "--fail-on-break")
    assert result.exit_code == 1
    record = store.get("svc", store.list()[0].run_id)
    assert record.canary is not None and record.canary.fails_run
    (found,) = strict(record).breaks
    lines = [line for line in say(result).splitlines() if "--fail-on-break" in line]
    assert lines == [
        f"service stopped answering after {found.test_id} (GET /user/{{name}}): "
        "failing the run because of --fail-on-break"
    ]
    # nothing about the tests changed, the culprit included
    assert [r.status for r in record.results] == ["passed"] * 4
    assert all(r.cause is None for r in record.results)
    assert "This run fails because of --fail-on-break" in result.output


def test_the_default_is_on_and_a_break_fails_the_run(service: Service, tmp_path: Path) -> None:
    suite = write_suite(tmp_path, EMPTY_BODY, HEALTHY)
    result, store = run(tmp_path, service, suite)
    assert result.exit_code == 1
    assert "failing the run because of --fail-on-break" in say(result)
    record = store.get("svc", store.list()[0].run_id)
    assert record.canary is not None and record.canary.fails_run
    assert [r.status for r in record.results] == ["passed", "passed"]


def test_the_default_with_no_canary_is_inactive_not_an_error(
    service: Service, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, EMPTY_BODY, HEALTHY)
    result, store = run(tmp_path, service, suite, "--no-canary")
    assert result.exit_code == 0 and say(result) == ""
    assert store.get("svc", store.list()[0].run_id).canary is None


def test_the_default_without_a_spec_is_inactive_not_an_error(
    service: Service, tmp_path: Path
) -> None:
    result = runner.invoke(
        app,
        [
            "run", str(write_suite(tmp_path, HEALTHY)), "--target", service.url, "--no-auth",
            "--service", "svc",
            "--history-dir", str(tmp_path / "h"),
        ],
    )  # fmt: skip
    assert result.exit_code == 0 and say(result) == ""


def test_the_flag_can_be_turned_off_explicitly(service: Service, tmp_path: Path) -> None:
    suite = write_suite(tmp_path, EMPTY_BODY, HEALTHY)
    result, store = run(tmp_path, service, suite, "--no-fail-on-break")
    assert result.exit_code == 0 and "fail-on-break" not in say(result)
    record = store.get("svc", store.list()[0].run_id)
    assert strict(record).breaks and record.canary is not None and not record.canary.fails_run
    assert "fails because of --fail-on-break" not in result.output


def test_with_the_flag_and_no_break_the_run_passes(service: Service, tmp_path: Path) -> None:
    suite = write_suite(tmp_path, HEALTHY, HEALTHY)
    result, store = run(tmp_path, service, suite, "--fail-on-break")
    assert result.exit_code == 0 and say(result) == ""
    record = store.get("svc", store.list()[0].run_id)
    assert record.canary is not None and not record.canary.fails_run
    assert "fails because of" not in result.output


def test_a_canary_that_was_unavailable_never_fails_the_run(
    service: Service, tmp_path: Path
) -> None:
    service.status = 503
    result, store = run(tmp_path, service, write_suite(tmp_path, HEALTHY), "--fail-on-break")
    assert result.exit_code == 0 and "--fail-on-break" not in say(result)
    record = store.get("svc", store.list()[0].run_id)
    assert strict(record).state == "unavailable"
    assert record.canary is not None and not record.canary.fails_run


def test_a_failing_test_and_a_break_both_exit_1_and_the_line_is_still_said(
    service: Service, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, EMPTY_BODY, ("test_bad", "assert False"))
    result, store = run(tmp_path, service, suite, "--fail-on-break")
    assert result.exit_code == 1
    assert "failing the run because of --fail-on-break" in say(result)
    record = store.get("svc", store.list()[0].run_id)
    assert [r.status for r in record.results] == ["passed", "failed"]


def test_a_transient_failure_does_not_fail_the_run(service: Service, tmp_path: Path) -> None:
    service.flaky = True
    suite = write_suite(tmp_path, HEALTHY, EMPTY_BODY, ("test_last", "assert True"))
    result, store = run(tmp_path, service, suite, "--fail-on-break")
    assert result.exit_code == 0, result.output
    record = store.get("svc", store.list()[0].run_id)
    canary = strict(record)
    assert canary.breaks == [] and canary.transient == 1 and canary.probes == 5
    assert all(not r.warnings for r in record.results)
    assert "answered again on the next request" in result.output


def test_the_petstore_pattern_fails_the_run_naming_the_tolerant_canary(
    service: Service, tmp_path: Path
) -> None:
    service.selective = True
    spec(tmp_path, users())
    suite = write_suite(tmp_path, HEALTHY, EMPTY_BODY, ("test_after", "assert True"))
    result = runner.invoke(
        app,
        [
            "run", str(suite), "--target", service.url, "--service", "svc", "--no-service-checks",
            "--spec", str(tmp_path / "spec.json"), "--no-auth", "--fail-on-break",
            "--history-dir", str(tmp_path / "h"),
        ],
    )  # fmt: skip
    assert result.exit_code == 1
    assert "test_create_user_empty_body (GET /user/{username}): failing the run" in say(result)
    store = FileRunStore(tmp_path / "h")
    record = store.get("svc", store.list()[0].run_id)
    assert [r.status for r in record.results] == ["passed"] * 3


def test_the_flag_without_the_canary_is_a_usage_error(service: Service, tmp_path: Path) -> None:
    suite = write_suite(tmp_path, HEALTHY)
    result, store = run(tmp_path, service, suite, "--fail-on-break", "--no-canary")
    assert result.exit_code == 2
    assert say(result).strip() == "error: --fail-on-break needs the canary: drop --no-canary"
    assert service.requests == [] and store.list() == []


def test_the_flag_without_a_spec_is_a_usage_error(service: Service, tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        [
            "run", str(write_suite(tmp_path, HEALTHY)), "--target", service.url, "--no-auth",
            "--fail-on-break", "--history-dir", str(tmp_path / "h"),
        ],
    )  # fmt: skip
    assert result.exit_code == 2
    expected = "error: --fail-on-break needs --spec: the canary is chosen from it"
    assert say(result).strip() == expected
    assert service.requests == []


class BrokenSink:
    def publish(self, record: Any) -> None:
        raise RuntimeError("sink down")


def test_a_sink_that_fails_after_the_run_still_exits_1_for_a_break(
    service: Service, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.cli.load_sinks", lambda *_a, **_k: [BrokenSink()])
    suite = write_suite(tmp_path, EMPTY_BODY, HEALTHY)
    result, _ = run(tmp_path, service, suite, "--fail-on-break")
    assert result.exit_code == 1
    assert "sink down" in say(result)
    assert "failing the run because of --fail-on-break" in say(result)
    (tmp_path / "ok").mkdir()
    ok = write_suite(tmp_path / "ok", HEALTHY)
    result, _ = run(tmp_path / "ok", service, ok, "--fail-on-break")
    assert result.exit_code == 2  # no break: a sink failure alone is as it was
    assert "--fail-on-break" not in say(result).replace("sink down", "")


def test_the_line_is_masked_with_the_run_credentials_and_escaped(
    capsys: pytest.CaptureFixture[str],
) -> None:
    secret = "s3cret-token-123456"
    found = CanaryBreak(
        test_id=f"t.py::test_\x1b[2J_{secret}", before=200, after=500, detail="answered 500"
    )
    probe = CanaryProbeReport(
        kind="strict", operation=f"GET /x/{secret}", state="watched", breaks=[found]
    )
    record = make_record(canary=CanaryReport(canaries=[probe], fails_run=True))
    auth = Auth({"Authorization": f"Bearer {secret}"}, {}, frozenset({secret}), ())
    assert _broke(record, auth, "http://user:pw-9876@host:1") is True
    line = capsys.readouterr().err
    assert secret not in line and "\x1b" not in line
    assert "\\x1b" in line and line.count("\n") == 1
    assert line.endswith("because of --fail-on-break\n")


def test_a_token_learned_during_the_run_is_masked_in_the_line(
    capsys: pytest.CaptureFixture[str],
) -> None:
    class Learned(Auth):
        def all_secrets(self) -> frozenset[str]:
            return frozenset({"fetched-token-777"})

    found = CanaryBreak(test_id="t.py::test_fetched-token-777", before=1, after=500, detail="d")
    probe = CanaryProbeReport(kind="strict", operation="GET /x", state="watched", breaks=[found])
    record = make_record(canary=CanaryReport(canaries=[probe], fails_run=True))
    assert _broke(record, Learned({}, {}, frozenset(), ()), "http://h") is True
    assert "fetched-token-777" not in capsys.readouterr().err


def test_without_a_decision_there_is_no_line(capsys: pytest.CaptureFixture[str]) -> None:
    assert _broke(make_record(), None, "http://h") is False
    found = CanaryBreak(test_id="t", before=1, after=2, detail="d")
    probe = CanaryProbeReport(kind="strict", state="watched", breaks=[found])
    assert _broke(make_record(canary=CanaryReport(canaries=[probe])), None, "http://h") is False
    marked = CanaryReport(canaries=[unavailable("x")], fails_run=True)  # cannot happen: no culprit
    assert _broke(make_record(canary=marked), None, "http://h") is False
    assert capsys.readouterr().err == ""


def broken_probe(
    kind: Literal["strict", "tolerant"], test: str, at: str | None
) -> CanaryProbeReport:
    found = CanaryBreak(test_id=test, before=200, after=500, detail="d", at=at)
    return CanaryProbeReport(kind=kind, operation=f"GET /{kind}", state="watched", breaks=[found])


def test_the_first_break_is_the_earliest_one_and_an_unavailable_canary_has_none() -> None:
    assert first_break(CanaryReport()) is None
    assert first_break(CanaryReport(canaries=[unavailable("x")])) is None
    early, late = "2026-01-01T00:00:00", "2026-01-02T00:00:00"
    both = CanaryReport(
        canaries=[broken_probe("strict", "late", late), broken_probe("tolerant", "early", early)]
    )
    found = first_break(both)
    assert found is not None and (found[0].kind, found[1].test_id) == ("tolerant", "early")
    untimed = CanaryReport(
        canaries=[broken_probe("strict", "a", None), broken_probe("tolerant", "b", None)]
    )
    found = first_break(untimed)
    assert found is not None and found[1].test_id == "a"
    mixed = CanaryReport(
        canaries=[broken_probe("strict", "a", None), broken_probe("tolerant", "b", early)]
    )
    found = first_break(mixed)
    assert found is not None and found[1].test_id == "b"


def test_the_reports_say_the_run_fails_because_of_the_flag() -> None:
    probe = CanaryProbeReport(
        kind="strict", operation="GET /p", state="watched", probes=2, transient=2
    )
    record = make_record(canary=CanaryReport(canaries=[probe], fails_run=True))
    markdown, html = render_markdown(record), render_html(record)
    for text in (markdown, html):
        assert "This run fails because of --fail-on-break" in text
        assert "2 failures answered again on the next request" in text
        assert "answered after every test" not in text  # two requests failed: not every test
    off = make_record(canary=CanaryReport(canaries=[probe]))
    assert "fails because of" not in render_markdown(off) + render_html(off)
