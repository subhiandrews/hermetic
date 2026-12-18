"""Input checks: bad request bodies that code writes from the spec."""

from __future__ import annotations

import ast
import contextlib
import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qsl, urlsplit

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.coded_tests import CodedTestError, apply
from hermetic.execute import execute_suite
from hermetic.generate import GenerateError, generate_suite, pending_changes
from hermetic.ingest import ServiceModel, ingest
from hermetic.input_checks import MAX_CASES, cases, file_name, plan, render
from hermetic.provision.compose import ProvisionError
from tests.fakes import FakeAuthor

runner = CliRunner()
USER: dict[str, Any] = {
    "type": "object",
    "required": ["name", "age"],
    "properties": {
        "name": {"type": "string", "minLength": 2, "maxLength": 40},
        "age": {"type": "integer", "minimum": 0, "maximum": 150},
        "role": {"type": "string", "enum": ["admin", "member"]},
        "id": {"type": "integer", "readOnly": True},
    },
    "additionalProperties": False,
}


def body_op(op_id: str, schema: Any, *, statuses: tuple[str, ...] = ("200", "400")) -> Any:
    return {
        "operationId": op_id,
        "requestBody": {"required": True, "content": {"application/json": {"schema": schema}}},
        "responses": {status: {"description": "d"} for status in statuses},
    }


def model_of(tmp_path: Path, paths: dict[str, Any]) -> ServiceModel:
    spec = {"openapi": "3.0.3", "info": {"title": "T", "version": "1"}, "paths": paths}
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return ingest(path)


def source_of(tmp_path: Path, method: str, op: Any, path: str = "/users") -> str | None:
    model = model_of(tmp_path, {path: {method: op}})
    return render(model.operations[0], model)


# --- which bad bodies ------------------------------------------------------------------------


def test_each_case_breaks_one_thing_the_schema_says() -> None:
    found = {case[0]: case[1:] for case in cases(USER, required_body=True)}
    assert list(found)[:4] == ["no_body", "empty_object", "missing_name", "missing_age"]
    assert found["wrong_type_name"] == ("set", ("name",), 12345)
    assert found["wrong_type_age"] == ("set", ("age",), "not-a-number")
    assert found["null_role"] == ("set", ("role",), None)
    assert found["outside_enum_role"] == ("set", ("role",), "hermetic-not-in-enum")
    assert found["too_short_name"] == ("set", ("name",), "x")
    assert found["too_long_name"] == ("set", ("name",), "x" * 41)
    assert found["below_minimum_age"] == ("set", ("age",), -1)
    assert found["above_maximum_age"] == ("set", ("age",), 151)
    assert found["unknown_field"] == ("set", ("hermeticUnknownField",), "x")
    assert not any(name.endswith("_id") for name in found)  # readOnly: not the client's to send


def test_a_nullable_or_untyped_field_gets_no_null_or_type_case() -> None:
    schema = {
        "properties": {
            "a": {"type": "string", "nullable": True},
            "b": {"type": ["integer", "null"]},
            "c": {"type": ["integer", "string"]},
            "d": {},
        }
    }
    names = [case[0] for case in cases(schema, required_body=False)]
    assert names == ["wrong_type_a", "wrong_type_b"]


def test_required_fields_and_properties_are_read_through_all_of() -> None:
    part = {"type": "object", "required": ["a"], "properties": {"a": {"type": "boolean"}}}
    names = [case[0] for case in cases({"allOf": [part, True]}, required_body=False)]
    assert names == ["empty_object", "missing_a", "wrong_type_a", "null_a"]


def test_fields_inside_a_required_object_are_broken_too() -> None:
    inner = {"type": "object", "required": ["title"], "properties": {"title": {"type": "string"}}}
    schema = {"required": ["article"], "properties": {"article": inner, "meta": inner}}
    found = {case[0]: case[1:] for case in cases(schema, required_body=False)}
    assert found["missing_article_title"] == ("drop", ("article", "title"), None)
    assert found["wrong_type_article_title"] == ("set", ("article", "title"), 12345)
    assert "missing_meta_title" not in found  # an optional object is not entered


def test_a_nested_body_is_sent_with_only_the_one_thing_wrong(service: str, tmp_path: Path) -> None:
    inner = {"type": "object", "required": ["title"], "properties": {"title": {"type": "string"}}}
    schema = {"required": ["article"], "properties": {"article": inner}}
    model = model_of(tmp_path, {"/users": {"post": body_op("make", schema)}})
    suite = tmp_path / "suite"
    apply(plan(model, suite), suite)
    _Service.mode = "lax"
    execute_suite(suite, service)
    sent = sent_bodies()
    assert {"article": {}} in sent and {"article": {"title": 12345}} in sent
    assert len({b["article"]["title"] for b in sent if "title" in (b.get("article") or {})}) > 2


@pytest.mark.parametrize(
    ("schema", "path"),
    [
        ({"type": "string"}, "/users/hermetic-no-such-record"),
        ({"type": "string", "maxLength": 255}, "/users/hermetic-no-such-record"),
        ({"type": "integer"}, "/users/2147483647"),
        ({"type": "string", "format": "uuid"}, "/users/00000000-0000-0000-0000-000000000000"),
    ],
)
def test_a_text_id_is_one_no_record_has_where_the_schema_allows(
    tmp_path: Path, schema: Any, path: str
) -> None:
    op = body_op("change", USER)
    op["parameters"] = [{"name": "id", "in": "path", "required": True, "schema": schema}]
    spec = {"openapi": "3.1.0", "info": {"title": "T", "version": "1"}}
    spec["paths"] = {"/users/{id}": {"put": op}}
    (tmp_path / "s.json").write_text(json.dumps(spec))
    model = ingest(tmp_path / "s.json")
    source = render(model.operations[0], model)
    assert source is not None and f"IDS = {{'id': {path.rsplit('/', 1)[1]!r}}}" in source


def test_the_number_of_cases_is_capped_and_the_rest_counted(tmp_path: Path) -> None:
    schema = {"properties": {f"f{n}": {"type": "string"} for n in range(40)}}
    every = cases(schema, required_body=True)
    source = source_of(tmp_path, "post", body_op("make", schema))
    assert source is not None and f"LEFT_OUT = {len(every) + 1 - MAX_CASES} " in source


# --- which operations ------------------------------------------------------------------------


@pytest.mark.parametrize("method", ["put", "patch", "delete"])
def test_a_write_with_no_id_in_the_path_is_listed_as_skipped(tmp_path: Path, method: str) -> None:
    source = source_of(tmp_path, method, body_op("change", USER), "/user")
    assert source is not None and "pytest.mark.skip" in source and "client" not in source


def test_a_write_with_an_id_goes_to_an_id_no_record_has(tmp_path: Path) -> None:
    op = body_op("change", USER)
    ident = {"name": "id", "in": "path", "required": True, "schema": {"type": "integer"}}
    op["parameters"] = [ident]
    source = source_of(tmp_path, "put", op, "/users/{id}")
    assert source is not None and "IDS = {'id': '2147483647'}" in source


@pytest.mark.parametrize(
    "op",
    [
        {"operationId": "none", "responses": {"200": {"description": "d"}}},
        body_op("nothing", {"type": "object"}) | {"requestBody": {"content": {}}},
    ],
)
def test_an_operation_with_nothing_to_get_wrong_gets_nothing(tmp_path: Path, op: Any) -> None:
    assert source_of(tmp_path, "post", op) is None


def param(name: str, where: str, schema: Any, required: bool = True) -> dict[str, Any]:
    return {"name": name, "in": where, "required": required, "schema": schema}


def read_op(*parameters: dict[str, Any], statuses: tuple[str, ...] = ("200", "400")) -> Any:
    return {
        "operationId": "find",
        "parameters": list(parameters),
        "responses": {status: {"description": "d"} for status in statuses},
    }


def constant(source: str, name: str) -> Any:
    line = next(line for line in source.splitlines() if line.startswith(f"{name} = "))
    return ast.literal_eval(line.split(" = ", 1)[1].split("  #")[0])


def test_a_body_that_is_not_an_object_is_still_sent_broken_json(tmp_path: Path) -> None:
    schema = {"type": "array", "items": {"type": "string"}}
    source = source_of(tmp_path, "post", body_op("array", schema))
    assert source is not None
    assert [case[0] for case in constant(source, "CASES")] == ["broken_json", "no_body"]
    assert constant(source, "BODY") == ["string"]


def test_each_bad_parameter_breaks_one_thing_the_schema_says(tmp_path: Path) -> None:
    op = read_op(
        param("limit", "query", {"type": "integer", "minimum": 1, "maximum": 100}),
        param("sort", "query", {"type": "string", "enum": ["asc"]}, required=False),
        param("X-Flag", "header", {"type": "boolean"}),
        param("note", "query", {}, required=False),
        param("c", "cookie", {"type": "integer"}),
    )
    source = source_of(tmp_path, "get", op)
    assert source is not None
    found = {case[0]: case[1:] for case in constant(source, "CASES")}
    assert found == {
        "missing_query_limit": ("param_drop", ("query", "limit"), None),
        "wrong_type_query_limit": ("param_set", ("query", "limit"), "not-a-number"),
        "below_minimum_query_limit": ("param_set", ("query", "limit"), "0"),
        "above_maximum_query_limit": ("param_set", ("query", "limit"), "101"),
        "outside_enum_query_sort": ("param_set", ("query", "sort"), "hermetic-not-in-enum"),
        "missing_header_X-Flag": ("param_drop", ("header", "X-Flag"), None),
        "wrong_type_header_X-Flag": ("param_set", ("header", "X-Flag"), "not-a-boolean"),
    }
    assert constant(source, "PARAMS") == {"limit": 1}
    assert constant(source, "HEADERS") == {"X-Flag": "true", "Cookie": "c=0"}


def test_a_read_is_sent_the_specs_examples_and_a_write_is_not(tmp_path: Path) -> None:
    ident = param("id", "path", {"type": "integer", "example": 7})
    limit = param("limit", "query", {"type": "integer", "example": 5})
    read = source_of(tmp_path, "get", read_op(ident, limit), "/users/{id}")
    assert read is not None
    assert constant(read, "IDS") == {"id": "7"} and constant(read, "PARAMS") == {"limit": 5}
    write = source_of(tmp_path, "delete", read_op(ident, limit), "/users/{id}")
    assert write is not None
    assert constant(write, "IDS") == {"id": "2147483647"}
    assert constant(write, "PARAMS") == {"limit": 0}


@pytest.mark.parametrize("method", ["get", "delete"])
def test_an_empty_value_is_never_put_in_a_path(tmp_path: Path, method: str) -> None:
    ident = param("id", "path", {"type": "string", "minLength": 1, "maxLength": 40})
    source = source_of(tmp_path, method, read_op(ident), "/users/{id}")
    if method == "delete":
        assert source is None  # a write's path gets only the wrong type, and text has none
        return
    assert source is not None
    assert [case[0] for case in constant(source, "CASES")] == ["too_long_path_id"]


def test_a_write_with_parameters_only_follows_the_same_guard(tmp_path: Path) -> None:
    flag = param("force", "query", {"type": "boolean"}, required=False)
    source = source_of(tmp_path, "delete", read_op(flag), "/cache")
    assert source is not None and "pytest.mark.skip" in source


@pytest.mark.parametrize(("method", "op"), [("get", read_op()), ("head", read_op())])
def test_an_operation_with_no_parameters_or_body_gets_nothing(
    tmp_path: Path, method: str, op: Any
) -> None:
    assert source_of(tmp_path, method, op) is None


def test_a_module_too_large_to_keep_is_listed_as_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.input_checks.MAX_SOURCE_CHARS", 100)
    source = source_of(tmp_path, "post", body_op("big", USER))
    assert source is not None and "not written" in source and "client" not in source


def test_a_bound_too_large_to_sample_is_listed_as_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(schema: Any) -> Any:
        raise ProvisionError("too large")

    monkeypatch.setattr("hermetic.input_checks.sample", refuse)
    source = source_of(tmp_path, "post", body_op("make", USER))
    assert source is not None and "not written" in source


def test_fields_that_may_be_new_each_time_are(tmp_path: Path) -> None:
    schema = {
        "type": "object",
        "required": [
            "name",
            "email",
            "secret",
            "long",
            "mail",
            "tight",
            "huge",
            "code",
            "short",
            "when",
            "kind",
            "n",
        ],
        "properties": {
            "name": {"type": "string"},
            "email": {"type": "string", "format": "email"},
            "secret": {"type": "string", "format": "password"},
            "long": {"type": "string", "minLength": 16, "maxLength": 16},
            "mail": {"type": "string", "format": "email", "minLength": 28},
            "tight": {"type": "string", "minLength": 16, "maxLength": 15},
            "huge": {"type": "string", "minLength": 1_000_000_000},
            "code": {"type": "string", "pattern": "^[0-9]+$"},
            "short": {"type": "string", "maxLength": 3},
            "when": {"type": "string", "format": "date"},
            "kind": {"type": "string", "enum": ["a"]},
            "n": {"type": "integer"},
            "optional": {"type": "string"},
        },
    }
    source = source_of(tmp_path, "post", body_op("make", schema))
    assert source is not None
    assert (
        "UNIQUE = [(('name',), 'h{}'), (('email',), 'h{}@example.com'), (('secret',), 'h{}'), "
        "(('long',), 'h000{}'), (('mail',), 'h000{}@example.com')]"
    ) in source


def test_case_names_stay_apart(tmp_path: Path) -> None:
    schema = {"properties": {"a-b": {"type": "string"}, "a.b": {"type": "string"}}}
    source = source_of(tmp_path, "post", body_op("make", schema))
    assert source is not None
    line = next(line for line in source.splitlines() if line.startswith("NAMES = "))
    names = json.loads(line.removeprefix("NAMES = ").replace("'", '"'))
    assert len(names) == len(set(names))


# --- the files -------------------------------------------------------------------------------


def test_files_are_written_listed_and_dropped(tmp_path: Path) -> None:
    model = model_of(tmp_path, {"/users": {"post": body_op("make", USER)}})
    suite = tmp_path / "suite"
    name = file_name(model.operations[0])
    assert [c.test_id for c in apply(plan(model, suite), suite)] == [name]
    assert plan(model, suite).writes == {}
    assert [c.kind for c in apply(plan(model, suite, enabled=False), suite)] == ["dropped"]
    assert not (suite / name).exists()
    (suite / name).write_text("mine\n")
    with pytest.raises(CodedTestError, match="not a generated input check"):
        plan(model, suite)


def test_generation_writes_them_only_when_asked_and_check_lists_them(tmp_path: Path) -> None:
    model = model_of(tmp_path, {"/users": {"post": body_op("make", USER)}})
    suite = tmp_path / "suite"
    generate_suite(model, FakeAuthor(), suite)
    assert not list(suite.glob("test_input_check_*"))
    stale = pending_changes(model, FakeAuthor().prompt_version, suite, inputs=True)
    assert [c.test_id for c in stale] == [file_name(model.operations[0])]
    generate_suite(model, FakeAuthor(), suite, inputs=True)
    assert list(suite.glob("test_input_check_*"))


def test_a_file_that_is_not_ours_stops_generation(tmp_path: Path) -> None:
    model = model_of(tmp_path, {"/users": {"post": body_op("make", USER)}})
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / file_name(model.operations[0])).write_text("mine\n")
    with pytest.raises(GenerateError):
        generate_suite(model, FakeAuthor(), suite, inputs=True)
    with pytest.raises(GenerateError):
        pending_changes(model, "1", suite, inputs=True)


@pytest.mark.parametrize(("flags", "written"), [([], 1), (["--no-input-checks"], 0)])
def test_the_command_writes_them_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, flags: list[str], written: int
) -> None:
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: FakeAuthor())
    model_of(tmp_path, {"/users": {"post": body_op("make", USER)}})
    suite = tmp_path / "suite"
    args = ["generate", str(tmp_path / "spec.json"), "--suite", str(suite), *flags]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert len(list(suite.glob("test_input_check_*"))) == written


# --- against a service -----------------------------------------------------------------------


class _Service(BaseHTTPRequestHandler):
    # How it treats a body: "strict" refuses a bad one, "lax" accepts all, "broken" answers 500
    # to a bad one, "closed" refuses all.
    mode: ClassVar[str] = "strict"
    seen: ClassVar[list[str]] = []

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        _Service.seen.append(raw.decode())
        try:
            body = json.loads(raw)
            good = (
                set(body) <= {"name", "age", "role"}
                and isinstance(body["name"], str)
                and 2 <= len(body["name"]) <= 40
                and type(body["age"]) is int
                and 0 <= body["age"] <= 150
                and body.get("role", "admin") in ("admin", "member")
            )
        except (ValueError, KeyError, TypeError):
            good = False
        statuses = {"strict": 200 if good else 400, "lax": 200, "closed": 403}
        status = statuses.get(_Service.mode, 200 if good else 500)
        said = b"it broke" if status == 500 else b""
        self.send_response(status)
        self.send_header("Content-Length", str(len(said)))
        self.end_headers()
        self.wfile.write(said)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def service() -> Iterator[str]:
    _Service.seen = []
    _Service.mode = "strict"
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def sent_bodies() -> list[Any]:
    """The JSON objects the service was sent; the broken one is not JSON."""
    found = []
    for raw in _Service.seen:
        if raw.startswith("{") and raw.endswith("}"):
            found.append(json.loads(raw))
    return found


def run(tmp_path: Path, target: str, statuses: tuple[str, ...] = ("200", "400")) -> list[Any]:
    model = model_of(tmp_path, {"/users": {"post": body_op("make", USER, statuses=statuses)}})
    suite = tmp_path / "suite"
    apply(plan(model, suite), suite)
    return execute_suite(suite, target)


def test_a_service_that_refuses_bad_bodies_passes_with_no_warning(
    service: str, tmp_path: Path
) -> None:
    results = run(tmp_path, service)
    assert len(results) > 10
    assert {r.status for r in results} == {"passed"}
    assert all(r.warnings == [] for r in results)
    assert len(_Service.seen) == len(results)  # the valid body is sent once, not per case
    bodies = sent_bodies()
    names = {body["name"] for body in bodies if isinstance(body.get("name"), str)}
    assert len(names) > 3  # a new name in every request


def test_a_password_made_for_a_check_is_masked_whatever_its_field_is_called(
    service: str, tmp_path: Path
) -> None:
    pin = {"type": "string", "format": "password"}  # a password the redactor cannot name
    schema = {"required": ["name", "pin"], "properties": {"name": {"type": "string"}, "pin": pin}}
    model = model_of(tmp_path, {"/users": {"post": body_op("make", schema)}})
    suite = tmp_path / "suite"
    apply(plan(model, suite), suite)
    _Service.mode = "lax"
    results = execute_suite(suite, service)
    made = {b["pin"] for b in sent_bodies() if isinstance(b.get("pin"), str)}
    assert len(made) > 2 and all(value.startswith("h") for value in made)  # a new one each time
    kept = json.dumps([r.model_dump() for r in results])
    assert not [value for value in made if value in kept]
    recorded = [e.request_body for r in results for e in r.exchanges if e.request_body]
    assert any('"pin"' in body for body in recorded)


def test_accepting_bad_input_fails_where_the_spec_declares_a_refusal(
    service: str, tmp_path: Path
) -> None:
    _Service.mode = "lax"
    valid, *bad = run(tmp_path, service)
    assert valid.status == "passed"
    assert {r.status for r in bad} == {"failed"}
    assert "was accepted with 200; the spec declares a refusal" in (bad[0].message or "")


def test_accepting_bad_input_only_warns_where_the_spec_declares_none(
    service: str, tmp_path: Path
) -> None:
    _Service.mode = "lax"
    results = run(tmp_path, service, statuses=("200",))
    assert {r.status for r in results} == {"passed"}
    assert "declares no 400, 422 or 4XX" in results[1].warnings[0]


def test_a_server_error_fails_even_where_nothing_is_declared(service: str, tmp_path: Path) -> None:
    _Service.mode = "broken"
    valid, *bad = run(tmp_path, service, statuses=("200",))
    assert valid.status == "passed"
    assert {r.status for r in bad} == {"failed"}
    assert "the service answered 500" in (bad[0].message or "")
    assert bad[0].exchanges[-1].status_code == 500  # the curl is of the bad request
    assert bad[0].exchanges[-1].response_body == "it broke"  # kept though the check reads none


def test_a_refusal_proves_nothing_when_the_valid_body_is_refused_too(
    service: str, tmp_path: Path
) -> None:
    _Service.mode = "closed"
    results = run(tmp_path, service)
    assert {r.status for r in results} == {"passed"}
    assert "the valid request got 403" in results[0].warnings[0]
    assert "answered 403, which does not show it was checked" in results[1].warnings[0]


def test_the_checks_run_after_every_other_test(service: str, tmp_path: Path) -> None:
    model = model_of(tmp_path, {"/users": {"post": body_op("make", USER)}})
    suite = tmp_path / "suite"
    apply(plan(model, suite), suite)
    (suite / "test_zz_other.py").write_text(
        "def test_other(hermetic_client):\n    assert hermetic_client.post('/users').status_code\n"
    )
    results = execute_suite(suite, service)
    assert results[0].test_id.startswith("test_zz_other")


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "string", "enum": ["billing"]},
        {"type": "string", "maxLength": 8},
        {"type": "integer", "maximum": 10},
        {"type": "string", "format": "date"},
        True,
    ],
)
@pytest.mark.parametrize("method", ["put", "post"])
def test_a_write_whose_id_may_be_a_real_records_is_skipped(
    tmp_path: Path, schema: Any, method: str
) -> None:
    op = body_op("change", USER)
    op["parameters"] = [{"name": "id", "in": "path", "required": True, "schema": schema}]
    spec = {"openapi": "3.1.0", "info": {"title": "T", "version": "1"}}
    spec["paths"] = {"/users/{id}": {method: op}}
    (tmp_path / "s.json").write_text(json.dumps(spec))
    model = ingest(tmp_path / "s.json")
    source = render(model.operations[0], model)
    assert source is not None and "pytest.mark.skip" in source and "client" not in source


def test_a_parameter_that_carries_the_credential_is_not_sampled_over(tmp_path: Path) -> None:
    op = body_op("make", USER)
    key = {"name": "X-Key", "in": "header", "required": True, "schema": {"type": "string"}}
    op["parameters"] = [key]
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "T", "version": "1"},
        "paths": {"/users": {"post": op}},
        "components": {
            "securitySchemes": {"k": {"type": "apiKey", "in": "header", "name": "X-Key"}}
        },
    }
    (tmp_path / "s.json").write_text(json.dumps(spec))
    model = ingest(tmp_path / "s.json")
    source = render(model.operations[0], model)
    assert source is not None and "HEADERS = {}" in source


def test_required_names_kept_in_another_all_of_part_reach_the_valid_body(
    service: str, tmp_path: Path
) -> None:
    inner = {"type": "object", "required": ["title"], "properties": {"title": {"type": "string"}}}
    schema = {"allOf": [{"required": ["article"]}, {"properties": {"article": inner}}]}
    model = model_of(tmp_path, {"/users": {"post": body_op("make", schema)}})
    suite = tmp_path / "suite"
    apply(plan(model, suite), suite)
    _Service.mode = "lax"
    assert not [r for r in execute_suite(suite, service) if "KeyError" in (r.message or "")]
    sent = sent_bodies()
    assert "title" in sent[0]["article"]  # the valid body has what both parts ask for


def test_a_bound_too_large_to_step_past_makes_no_case() -> None:
    schema = {"properties": {"n": {"type": "number", "maximum": 1e300, "minimum": 1}}}
    names = [case[0] for case in cases(schema, required_body=False)]
    assert "below_minimum_n" in names and "above_maximum_n" not in names


def test_a_service_that_does_not_answer_is_asked_once(tmp_path: Path) -> None:
    model = model_of(tmp_path, {"/users": {"post": body_op("make", USER)}})
    suite = tmp_path / "suite"
    apply(plan(model, suite), suite)
    valid, *bad = execute_suite(suite, "http://127.0.0.1:1")
    assert valid.status == "failed"
    assert {r.status for r in bad} == {"skipped"} and not any(r.exchanges for r in bad)


def test_run_refuses_no_input_checks_without_generate(tmp_path: Path) -> None:
    args = ["run", str(tmp_path), "--target", "http://localhost:1", "--no-input-checks"]
    result = runner.invoke(app, args)
    assert result.exit_code == 2 and "needs --generate" in result.output


def test_a_run_sends_only_the_capped_cases_and_says_how_many_were_not(
    service: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.input_checks.MAX_CASES", 2)
    every = cases(USER, required_body=True)
    valid, *bad = run(tmp_path, service)
    assert len(bad) == 2
    assert valid.warnings == [
        f"{len(every) + 1 - 2} further bad requests were left out: over the cap"
    ]


@pytest.mark.parametrize(
    "bounds",
    [
        {"minimum": 3_000_000_000},
        {"minimum": 2**31 - 1},  # the stand-in is then the smallest legal id
        {"minimum": 2**31 - 2, "exclusiveMinimum": True},
        {"minimum": 10**400},  # too large to sample at all
    ],
)
def test_an_integer_id_whose_lowest_value_reaches_the_stand_in_is_not_written_to(
    tmp_path: Path, bounds: dict[str, Any]
) -> None:
    op = body_op("change", USER)
    schema = {"type": "integer", **bounds}
    op["parameters"] = [{"name": "id", "in": "path", "required": True, "schema": schema}]
    source = source_of(tmp_path, "put", op, "/users/{id}")
    assert source is not None and "pytest.mark.skip" in source and "client" not in source


@pytest.mark.parametrize("broken", [False, True])
def test_an_id_that_cannot_be_judged_is_not_written_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, broken: bool
) -> None:
    def refuse(schema: Any) -> Any:
        raise ProvisionError("too large")

    if broken:
        monkeypatch.setattr("hermetic.input_checks.path_value", refuse)
    op = body_op("change", USER)
    schema = {"type": "integer" if broken else "number"}
    op["parameters"] = [{"name": "id", "in": "path", "required": True, "schema": schema}]
    source = source_of(tmp_path, "put", op, "/users/{id}")
    assert source is not None and "pytest.mark.skip" in source


class _Reader(BaseHTTPRequestHandler):
    """Refuses a bad limit and a bad id; 404 for an id that is not a number."""

    seen: ClassVar[list[str]] = []

    def do_GET(self) -> None:
        _Reader.seen.append(self.path)
        url = urlsplit(self.path)
        limit = dict(parse_qsl(url.query)).get("limit", "")
        if not url.path.rsplit("/", 1)[1].isdigit():
            status = 404
        else:
            status = 200 if limit.isdigit() and 1 <= int(limit) <= 100 else 400
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def reader() -> Iterator[str]:
    _Reader.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Reader)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_bad_parameters_are_sent_one_at_a_time(reader: str, tmp_path: Path) -> None:
    op = read_op(
        param("id", "path", {"type": "integer", "example": 7}),
        param("limit", "query", {"type": "integer", "minimum": 1, "maximum": 100}),
    )
    model = model_of(tmp_path, {"/users/{id}": {"get": op}})
    suite = tmp_path / "suite"
    apply(plan(model, suite), suite)
    results = execute_suite(suite, reader)
    assert {r.status for r in results} == {"passed"}
    assert all(r.warnings == [] for r in results)  # a 404 for a bad path is a refusal
    assert "/users/7?limit=1" in _Reader.seen
    assert "/users/not-a-number?limit=1" in _Reader.seen
    assert "/users/7?limit=101" in _Reader.seen and "/users/7" in _Reader.seen


def test_a_required_body_that_is_not_json_gets_nothing(tmp_path: Path) -> None:
    op = read_op(param("limit", "query", {"type": "integer"}))
    form = {"multipart/form-data": {"schema": {"type": "object"}}}
    op["requestBody"] = {"required": True, "content": form}
    assert source_of(tmp_path, "post", op) is None


def test_a_parameter_with_no_type_and_a_boolean_body_schema_are_plain(tmp_path: Path) -> None:
    spec = {"openapi": "3.1.0", "info": {"title": "T", "version": "1"}}
    op = body_op("make", True)
    anything = {"description": "anything"}
    op["parameters"] = [param("q", "query", anything), param("X-H", "header", anything)]
    spec["paths"] = {"/users": {"post": op}}
    (tmp_path / "s.json").write_text(json.dumps(spec))
    model = ingest(tmp_path / "s.json")
    source = render(model.operations[0], model)
    assert source is not None
    assert constant(source, "PARAMS") == {"q": "string"}
    assert constant(source, "HEADERS") == {"X-H": "string"}
    names = [case[0] for case in constant(source, "CASES")]
    assert names == ["broken_json", "missing_query_q", "no_body", "missing_header_X-H"]


@pytest.mark.parametrize(
    ("schema", "sent"),
    [
        ({"type": "integer"}, "1"),
        ({"type": "integer", "maximum": 0}, "0"),
        ({"type": "integer", "default": 0}, "0"),
        ({"type": "integer", "minimum": 5}, "5"),
        ({"type": "integer", "enum": [0]}, "0"),
        ({"type": "string"}, "string"),
    ],
)
def test_a_read_asks_for_a_record_likely_to_exist(
    tmp_path: Path, schema: dict[str, Any], sent: str
) -> None:
    source = source_of(tmp_path, "get", read_op(param("id", "path", schema)), "/users/{id}")
    if schema["type"] == "string":
        assert source is None  # a plain string path has nothing to get wrong
        return
    assert source is not None and constant(source, "IDS") == {"id": sent}


@pytest.mark.parametrize("method", ["put", "patch", "delete", "post"])
def test_a_write_never_puts_a_possible_record_in_its_path(tmp_path: Path, method: str) -> None:
    ident = param("id", "path", {"type": "integer", "minimum": 2})
    source = source_of(tmp_path, method, read_op(ident), "/users/{id}")
    assert source is not None
    assert [case[0] for case in constant(source, "CASES")] == ["wrong_type_path_id"]


def test_a_post_that_only_performs_an_action_is_skipped(tmp_path: Path) -> None:
    scope = param("scope", "query", {"type": "string"})
    source = source_of(tmp_path, "post", read_op(scope), "/cache/purge")
    assert source is not None and "only performs an action" in source and "client" not in source


def test_a_get_whose_name_suggests_an_effect_is_skipped(tmp_path: Path) -> None:
    op = read_op(param("limit", "query", {"type": "integer"})) | {"operationId": "logoutUser"}
    source = source_of(tmp_path, "get", op, "/user/logout")
    assert source is not None and "suggests it does something" in source


def test_a_credential_parameter_is_never_got_wrong(tmp_path: Path) -> None:
    op = read_op(
        param("X-Key", "header", {"type": "integer"}),
        param("Authorization", "header", {"type": "integer"}),
        param("limit", "query", {"type": "integer"}),
    )
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "T", "version": "1"},
        "paths": {"/users": {"get": op}},
        "components": {
            "securitySchemes": {"k": {"type": "apiKey", "in": "header", "name": "X-Key"}}
        },
    }
    (tmp_path / "s.json").write_text(json.dumps(spec))
    model = ingest(tmp_path / "s.json")
    source = render(model.operations[0], model)
    assert source is not None
    assert {case[2][1] for case in constant(source, "CASES")} == {"limit"}


class _Streams(BaseHTTPRequestHandler):
    """Answers that go on, or go silent, for 10 seconds after their headers."""

    def do_GET(self) -> None:
        self.send_response(200)
        kind = "text/event-stream" if self.path.startswith("/events") else "application/json"
        self.send_header("Content-Type", kind)
        self.end_headers()
        with contextlib.suppress(OSError):
            if self.path.startswith("/silent"):
                time.sleep(10)
                return
            for _ in range(200):
                self.wfile.write(b"data: x\n\n")
                self.wfile.flush()
                time.sleep(0.05)

    def log_message(self, *args: object) -> None:
        pass


@pytest.mark.parametrize("path", ["/events", "/endless", "/silent"])
def test_an_answer_that_does_not_end_does_not_hold_the_run(tmp_path: Path, path: str) -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Streams)
    server.daemon_threads, server.block_on_close = True, False
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        op = read_op(param("limit", "query", {"type": "integer"}), statuses=("200",))
        model = model_of(tmp_path, {path: {"get": op}})
        suite = tmp_path / "suite"
        apply(plan(model, suite), suite)
        started = time.monotonic()
        results = execute_suite(suite, f"http://127.0.0.1:{server.server_address[1]}")
        assert time.monotonic() - started < 9  # one answer read to its end takes 10 s
        assert {r.status for r in results} == {"passed"}
    finally:
        server.shutdown()
        server.server_close()


def test_a_value_the_run_adds_back_is_not_called_left_out(service: str, tmp_path: Path) -> None:
    op = body_op("make", USER)
    op["parameters"] = [param("Accept", "header", {"type": "string"})]
    model = model_of(tmp_path, {"/users": {"post": op}})
    suite = tmp_path / "suite"
    apply(plan(model, suite), suite)
    results = execute_suite(suite, service)
    (dropped,) = [r for r in results if "missing_header_Accept" in r.test_id]
    assert dropped.status == "passed"
    assert "the run sends Accept itself" in dropped.warnings[0]


def test_lists_objects_and_content_go_out_as_openapi_says(tmp_path: Path) -> None:
    obj = {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"}}}
    items = {"type": "array", "items": {"type": "integer"}}
    carried = {"application/json": {"schema": items}}
    text = {"application/json": {"schema": {"type": "string"}}}
    op = read_op(
        param("filter", "query", obj),
        {"name": "ids", "in": "query", "required": True, "content": carried},
        {"name": "q", "in": "query", "required": True, "content": text},
        param("many", "query", items),
        param("rows", "query", {"type": "array", "items": obj}),
        param("X-Filter", "header", obj),
        param("X-Many", "header", items),
        param("c", "cookie", items),
        param("id", "path", obj),
        param("tag", "path", {"description": "anything"}),
        param("limit", "query", {"type": "integer"}),
    )
    source = source_of(tmp_path, "get", op, "/users/{id}/{tag}")
    assert source is not None
    assert constant(source, "PARAMS") == {
        "a": "0",  # the object's own key
        "ids": "[0]",
        "q": '"string"',
        "many": ["0"],
        "rows": ["a,0"],
        "limit": 0,
    }
    assert constant(source, "HEADERS") == {"X-Filter": "a,0", "X-Many": "0", "Cookie": "c=0"}
    assert constant(source, "IDS") == {"id": "a,0", "tag": "string"}


def test_the_words_and_names_the_dashboard_reads_are_written(tmp_path: Path) -> None:
    # frontend/src/lib/inputChecks.ts bundles alike failures by these: change them together.
    model = model_of(tmp_path, {"/users": {"post": body_op("make", USER)}})
    assert file_name(model.operations[0]).startswith("test_input_check_")
    source = render(model.operations[0], model)
    assert source is not None
    assert "def test_input_bad_request(" in source
    assert "{name}: the service answered {status}'" in source
    assert "the bad request was accepted with {status}'" in source
