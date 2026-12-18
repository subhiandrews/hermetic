"""Idempotency checks: a PUT, a DELETE or a keyed POST sent twice, written by code from the spec."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest
from typer.testing import CliRunner

from hermetic import idempotency_checks
from hermetic.cli import app
from hermetic.coded_tests import apply
from hermetic.execute import execute_suite
from hermetic.idempotency_checks import file_name, key_header, plan, render
from hermetic.ingest import ServiceModel, ingest
from hermetic.input_checks import SKIPPED, SKIPPED_ACTION, SKIPPED_BUILD, SKIPPED_ID
from hermetic.provision.compose import ProvisionError
from tests.fakes import FakeAuthor

runner = CliRunner()
THING: dict[str, Any] = {
    "type": "object",
    "required": ["name"],
    "properties": {"name": {"type": "string"}, "note": {"type": "string"}},
}
ID = {"name": "id", "in": "path", "required": True, "schema": {"type": "string"}}
KEY = {"name": "Idempotency-Key", "in": "header", "required": False, "schema": {"type": "string"}}


def op(op_id: str, *, body: Any = None, params: list[Any] | None = None, **more: Any) -> Any:
    found: dict[str, Any] = {
        "operationId": op_id,
        "responses": {"200": {"description": "d"}, **{k: {"description": "d"} for k in more}},
    }
    if body is not None:
        found["requestBody"] = {"required": True, "content": {"application/json": {"schema": body}}}
    if params:
        found["parameters"] = params
    return found


def model_of(tmp_path: Path, paths: dict[str, Any]) -> ServiceModel:
    spec = {"openapi": "3.0.3", "info": {"title": "T", "version": "1"}, "paths": paths}
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return ingest(path)


def source_of(
    tmp_path: Path, method: str, operation: Any, path: str = "/things/{id}"
) -> str | None:
    model = model_of(tmp_path, {path: {method: operation}})
    return render(model.operations[0], model)


# --- which operations --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("method", "operation", "path", "kept"),
    [
        ("put", op("a", body=THING, params=[ID]), "/things/{id}", True),
        ("delete", op("a", params=[ID]), "/things/{id}", True),
        ("post", op("a", body=THING, params=[KEY]), "/things", True),
        ("post", op("a", body=THING), "/things", False),  # no key: a POST is not idempotent
        ("get", op("a", params=[ID]), "/things/{id}", False),
        ("patch", op("a", body=THING, params=[ID]), "/things/{id}", False),
    ],
)
def test_a_put_a_delete_and_a_keyed_post_are_repeated_and_nothing_else(
    tmp_path: Path, method: str, operation: Any, path: str, kept: bool
) -> None:
    source = source_of(tmp_path, method, operation, path)
    assert (source is not None) is kept
    if source is not None:
        assert f"METHOD = {method.upper()!r}" in source


@pytest.mark.parametrize("name", ["Idempotency-Key", "X-Idempotency-Key", "idempotency_key"])
def test_the_key_header_is_found_by_its_usual_names(tmp_path: Path, name: str) -> None:
    key = {**KEY, "name": name}
    model = model_of(tmp_path, {"/things": {"post": op("a", body=THING, params=[key])}})
    assert key_header(model.operations[0]) == name
    source = render(model.operations[0], model)
    assert source is not None and f"KEY = {name!r}" in source


def test_what_a_write_may_not_be_sent_is_skipped_with_the_reason(tmp_path: Path) -> None:
    assert SKIPPED in str(source_of(tmp_path, "put", op("a", body=THING), "/me"))
    keyed = op("a", params=[KEY])
    assert SKIPPED_ACTION in str(source_of(tmp_path, "post", keyed, "/things"))
    pinned = {**ID, "schema": {"type": "string", "enum": ["real-one"]}}
    assert SKIPPED_ID in str(source_of(tmp_path, "delete", op("a", params=[pinned])))


def test_a_body_that_is_not_json_cannot_be_built_and_is_left_out(tmp_path: Path) -> None:
    form = op("a", params=[ID])
    form["requestBody"] = {
        "required": True,
        "content": {"multipart/form-data": {"schema": THING}},
    }
    assert source_of(tmp_path, "put", form) is None


def test_a_request_that_cannot_be_built_or_is_too_large_is_a_skip_that_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    operation = op("a", body=THING, params=[ID])
    assert "def test_repeated_request" in str(source_of(tmp_path, "put", operation))

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise ProvisionError("too large")

    monkeypatch.setattr(idempotency_checks, "valid_request", refuse)
    assert SKIPPED_BUILD in str(source_of(tmp_path, "put", operation))
    monkeypatch.undo()
    monkeypatch.setattr(idempotency_checks, "MAX_SOURCE_CHARS", 10)
    assert SKIPPED_BUILD in str(source_of(tmp_path, "put", operation))


def test_a_body_without_fields_is_sampled_and_the_statuses_the_spec_declares_are_kept(
    tmp_path: Path,
) -> None:
    operation = op("a", body={"type": "object"}, params=[ID], **{"409": 1})
    source = str(source_of(tmp_path, "put", operation))
    assert "HAS_BODY = True" in source and "DECLARED = [200, 409]" in source


def test_the_modules_are_planned_by_name_and_left_out_when_off(tmp_path: Path) -> None:
    model = model_of(tmp_path, {"/things/{id}": {"put": op("a", body=THING, params=[ID])}})
    suite = tmp_path / "suite"
    decided = plan(model, suite)
    assert list(decided.writes) == [file_name(model.operations[0])]
    assert file_name(model.operations[0]).startswith("test_idempotency_")
    apply(decided, suite)
    assert plan(model, suite, enabled=False).drops == [file_name(model.operations[0])]


@pytest.mark.parametrize(("flags", "written"), [([], 1), (["--no-idempotency-checks"], 0)])
def test_the_command_writes_them_by_default_and_drops_them_when_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], written: int
) -> None:
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: FakeAuthor())
    model_of(tmp_path, {"/things/{id}": {"put": op("a", body=THING, params=[ID])}})
    suite = tmp_path / "suite"
    args = ["generate", str(tmp_path / "spec.json"), "--suite", str(suite)]
    assert runner.invoke(app, args).exit_code == 0
    result = runner.invoke(app, [*args, *flags])  # off removes what the default wrote
    assert result.exit_code == 0, result.output
    assert len(list(suite.glob("test_idempotency_*"))) == written


def test_the_check_command_lists_what_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: FakeAuthor())
    model_of(tmp_path, {"/things/{id}": {"put": op("a", body=THING, params=[ID])}})
    suite = tmp_path / "suite"
    args = ["generate", str(tmp_path / "spec.json"), "--suite", str(suite), "--check"]
    result = runner.invoke(app, args)
    assert result.exit_code == 1 and "test_idempotency" in result.output


def test_run_refuses_no_idempotency_checks_without_generate(tmp_path: Path) -> None:
    args = ["run", str(tmp_path), "--target", "http://localhost:1", "--no-idempotency-checks"]
    result = runner.invoke(app, args)
    assert result.exit_code == 2 and "needs --generate" in result.output


# --- sent to a service -------------------------------------------------------------------------


class _Service(BaseHTTPRequestHandler):
    # method -> the statuses to answer in turn; the last one repeats
    answers: ClassVar[dict[str, list[int]]] = {}
    seen: ClassVar[list[tuple[str, str, str | None, str]]] = []

    def _go(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        _Service.seen.append((self.command, self.path, self.headers.get("Idempotency-Key"), raw))
        queue = _Service.answers.get(self.command, [200])
        status = queue.pop(0) if len(queue) > 1 else queue[0]
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_PUT = do_DELETE = do_POST = _go

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def service() -> Iterator[str]:
    _Service.answers, _Service.seen = {}, []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def run(tmp_path: Path, target: str, method: str, **more: Any) -> Any:
    operation = (
        op("a", body=THING, params=[KEY], **more)
        if method == "post"
        else op("a", body=THING if method == "put" else None, params=[ID], **more)
    )
    path = "/things" if method == "post" else "/things/{id}"
    model = model_of(tmp_path, {path: {method: operation}})
    suite = tmp_path / "suite"
    apply(plan(model, suite), suite)
    (result,) = execute_suite(suite, target)
    return result


@pytest.mark.parametrize(
    ("method", "answers", "status", "said"),
    [
        ("put", [200, 200], "passed", None),
        ("put", [201, 200], "passed", None),
        ("put", [200, 429], "passed", None),  # a rate limit says nothing of the repeat
        ("put", [200, 409], "failed", "accepted with 200, then refused with 409"),
        ("put", [200, 500], "failed", "answered 500 when it was repeated"),
        ("put", [500], "failed", "answered 500 to the request"),
        ("put", [400, 400], "passed", "shows little"),
        ("put", [400, 200], "passed", "got 400, then 200"),
        ("delete", [204, 404], "passed", None),
        ("delete", [204, 410], "passed", None),
        ("delete", [204, 204], "passed", None),
        ("delete", [204, 400], "failed", "accepted with 204, then refused with 400"),
        ("delete", [404, 404], "passed", "shows little"),
        ("post", [201, 201], "passed", None),
        ("post", [201, 200], "passed", "got 201, then 200"),
        ("post", [201, 500], "failed", "answered 500 when it was repeated"),
    ],
)
def test_the_second_answer_is_judged_against_the_first(
    service: str, tmp_path: Path, method: str, answers: list[int], status: str, said: str | None
) -> None:
    _Service.answers = {method.upper(): list(answers)}
    result = run(tmp_path, service, method)
    assert result.status == status, result.message
    if status == "failed":
        assert said is not None and said in (result.message or "")
    elif said is None:
        assert result.warnings == []
    else:
        assert any(said in w for w in result.warnings)


def test_a_conflict_the_spec_declares_is_a_warning_not_a_failure(
    service: str, tmp_path: Path
) -> None:
    _Service.answers = {"PUT": [200, 409]}
    result = run(tmp_path, service, "put", **{"409": 1})
    assert result.status == "passed"
    assert any("the spec declares 409" in w for w in result.warnings)


def test_the_same_request_is_sent_twice_with_one_body_and_one_key(
    service: str, tmp_path: Path
) -> None:
    _Service.answers = {"POST": [201, 201]}
    run(tmp_path, service, "post")
    (first, second) = _Service.seen
    assert first == second  # method, path, key and body
    assert first[2] and json.loads(first[3])["name"]


def test_a_password_made_for_the_repeat_is_masked_whatever_its_field_is_called(
    service: str, tmp_path: Path
) -> None:
    pin = {"type": "string", "format": "password"}  # a password the redactor cannot name
    body = {"type": "object", "required": ["pin"], "properties": {"pin": pin}}
    model = model_of(tmp_path, {"/things": {"post": op("a", body=body, params=[KEY])}})
    suite = tmp_path / "suite"
    apply(plan(model, suite), suite)
    (result,) = execute_suite(suite, service)
    (made,) = {json.loads(raw)["pin"] for *_, raw in _Service.seen}  # one body, sent twice
    assert made.startswith("h") and made not in json.dumps(result.model_dump())
    assert len(result.exchanges) == 2


def test_a_put_repeats_the_id_and_the_body(service: str, tmp_path: Path) -> None:
    run(tmp_path, service, "put")
    (first, second) = _Service.seen
    assert first == second and first[1] == "/things/hermetic-no-such-record"
