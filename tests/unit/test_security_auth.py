"""Authentication probes: tests that code writes from the spec for every protected operation."""

from __future__ import annotations

import ast
import base64
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.coded_tests import _ours
from hermetic.execute import execute_suite
from hermetic.generate import GenerateError, generate_suite
from hermetic.generate.validate import validate_source
from hermetic.ingest import ServiceModel, ingest
from hermetic.ingest.models import SecurityScheme
from hermetic.provision.compose import ProvisionError
from hermetic.provision.stubs import sample
from hermetic.security import SecurityTestError, apply, sync
from hermetic.security.auth import (
    BIG_ID,
    JUNK,
    KIND,
    MARKER,
    MAX_SOURCE_CHARS,
    _parts,
    build_probe,
    file_name,
    for_request,
    junk_credential,
    path_value,
    plan,
    render,
    without_examples,
)
from tests.fakes import FakeAuthor

runner = CliRunner()
BEARER = {"bearer": {"type": "http", "scheme": "bearer"}}
OK = {"200": {"description": "ok"}}


def operation(op_id: str, **extra: Any) -> dict[str, Any]:
    return {"operationId": op_id, "responses": OK, **extra}


def secured(op_id: str, **extra: Any) -> dict[str, Any]:
    return operation(op_id, security=[{"bearer": []}], **extra)


def model_of(
    tmp_path: Path, paths: dict[str, Any], schemes: dict[str, Any] | None = None
) -> ServiceModel:
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "T", "version": "1"},
        "paths": paths,
        "components": {"securitySchemes": schemes if schemes is not None else BEARER},
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return ingest(path)


def param(name: str, where: str, schema: dict[str, Any], required: bool = True) -> dict[str, Any]:
    return {"name": name, "in": where, "required": required, "schema": schema}


def probe_of(tmp_path: Path, op: dict[str, Any], path: str = "/things") -> Any:
    model = model_of(tmp_path, {path: {"post": op}})
    return build_probe(model.operations[0])


# --- the request a probe sends: valid but for its credential -------------------------------


def test_path_query_header_and_cookie_parameters_are_filled_in_from_their_schemas(
    tmp_path: Path,
) -> None:
    op = secured(
        "getThing",
        parameters=[
            param("id", "path", {"type": "integer"}),
            param("slug", "path", {"type": "string"}),
            param("limit", "query", {"type": "integer"}),
            param("debug", "query", {"type": "boolean"}),
            param("X-Tenant", "header", {"type": "boolean"}),
            param("sid", "cookie", {"type": "string"}),
            param("also", "cookie", {"type": "string"}),
            param("skip", "query", {"type": "string"}, required=False),
        ],
    )
    model = model_of(tmp_path, {"/things/{id}/{slug}": {"post": op}})
    forgot = model.operations[0].model_copy(update={"path": "/things/{id}/{slug}/{other}"})
    probe = build_probe(forgot)
    assert probe is not None
    assert probe.method == "POST"
    assert probe.path == "/things/2147483647/string/2147483647"  # an undeclared one too
    assert probe.params == {"limit": 0, "debug": True}  # only the required ones
    assert probe.headers == {"X-Tenant": "true", "Cookie": "sid=string; also=string"}
    assert probe.body is None


def test_a_path_value_cannot_add_a_segment_or_a_query(tmp_path: Path) -> None:
    schema = {"type": "string", "enum": ["a/b?c=d e"]}
    probe = probe_of(
        tmp_path, secured("getThing", parameters=[param("id", "path", schema)]), "/t/{id}"
    )
    assert probe is not None and probe.path == "/t/a%2Fb%3Fc%3Dd%20e"


def test_a_required_json_body_is_built_from_required_properties_only(tmp_path: Path) -> None:
    schema = {
        "type": "object",
        "required": ["name", "id", "tags"],
        "properties": {
            "name": {"type": "string"},
            "id": {"type": "string", "readOnly": True},  # a request must not send it
            "extra": {"type": "string"},  # optional: left out
            "tags": {"type": "array", "items": {"type": "object", "properties": {}}},
        },
        "example": {"name": "n", "extra": "e", "id": "i"},  # not used for a whole object
    }
    body = {"required": True, "content": {"application/json": {"schema": schema}}}
    probe = probe_of(tmp_path, secured("addThing", requestBody=body))
    assert probe is not None
    assert probe.body == {"name": "string", "tags": [{}]}


def test_a_json_media_type_with_a_suffix_or_parameters_counts(tmp_path: Path) -> None:
    for media in ("application/vnd.api+json", "application/json; charset=utf-8"):
        body = {"required": True, "content": {media: {"schema": {"type": "boolean"}}}}
        probe = probe_of(tmp_path, secured("addThing", requestBody=body))
        assert probe is not None and probe.body is True


def test_an_optional_body_is_left_out(tmp_path: Path) -> None:
    body = {"required": False, "content": {"application/json": {"schema": {"type": "string"}}}}
    probe = probe_of(tmp_path, secured("addThing", requestBody=body))
    assert probe is not None and probe.body is None


def test_a_required_body_that_is_not_json_gets_no_probe(tmp_path: Path) -> None:
    content = {"multipart/form-data": {"schema": {"type": "object"}}}
    body = {"required": True, "content": content}
    assert probe_of(tmp_path, secured("upload", requestBody=body)) is None


def test_the_view_of_a_schema_follows_items_and_combinators_and_keeps_scalars() -> None:
    schema = {
        "allOf": [{"type": "object", "required": ["a"], "properties": {"a": {"example": 5}}}],
        "oneOf": [{"type": "array", "items": {"type": "object", "properties": {"b": {}}}}],
        "anyOf": "not a list",
        "type": "string",
        "required": "not a list",
        "properties": {"c": {"type": "string"}},
    }
    assert for_request({"properties": {"a": {}}, "required": ["a", 3]}) == {
        "properties": {"a": {}},
        "required": ["a", 3],
    }
    view = for_request(schema)
    assert view["allOf"][0]["properties"] == {"a": {"example": 5}}
    assert view["oneOf"][0]["items"]["properties"] == {}
    assert view["properties"] == {}  # `required` is no list, so nothing is required
    assert for_request(True) is True
    deep: Any = {"type": "object"}
    for _ in range(12):
        deep = {"type": "object", "required": ["n"], "properties": {"n": deep}}
    assert isinstance(for_request(deep), dict)  # too deep to follow: kept as it is


# --- a junk credential, placed the way the scheme says -------------------------------------


@pytest.mark.parametrize(
    ("scheme", "headers", "params"),
    [
        (SecurityScheme(type="oauth2"), {"Authorization": f"Bearer {JUNK}"}, {}),
        (SecurityScheme(type="openIdConnect"), {"Authorization": f"Bearer {JUNK}"}, {}),
        (SecurityScheme(type="http", scheme="bearer"), {"Authorization": f"Bearer {JUNK}"}, {}),
        (SecurityScheme(type="http", scheme="Digest"), {"Authorization": f"Digest {JUNK}"}, {}),
        (SecurityScheme(type="apiKey", name="X-Key", location="header"), {"X-Key": JUNK}, {}),
        (SecurityScheme(type="apiKey", name="key", location="query"), {}, {"key": JUNK}),
        (
            SecurityScheme(type="apiKey", name="sid", location="cookie"),
            {"Cookie": f"sid={JUNK}"},
            {},
        ),
    ],
)
def test_a_junk_credential_goes_where_the_scheme_puts_one(
    scheme: SecurityScheme, headers: dict[str, str], params: dict[str, str]
) -> None:
    assert junk_credential(scheme) == (headers, params)


def test_a_basic_credential_is_base64_of_junk_and_junk() -> None:
    placed = junk_credential(SecurityScheme(type="http", scheme="basic"))
    encoded = base64.b64encode(f"{JUNK}:{JUNK}".encode()).decode()
    assert placed == ({"Authorization": f"Basic {encoded}"}, {})


@pytest.mark.parametrize(
    "scheme",
    [
        SecurityScheme(type="mutualTLS"),
        SecurityScheme(type="http"),  # no scheme named
        SecurityScheme(type="http", scheme="bad scheme\nX: y"),  # never into a header as it is
        SecurityScheme(type="apiKey", location="header"),  # no key name
        SecurityScheme(type="apiKey", name="k", location="elsewhere"),
        SecurityScheme(type="somethingNew"),
    ],
)
def test_a_scheme_that_cannot_place_a_credential_gets_no_junk_test(scheme: SecurityScheme) -> None:
    assert junk_credential(scheme) is None


# --- the module of probes ---------------------------------------------------------------


def test_a_protected_operation_gets_a_probe_with_no_credential_and_one_per_scheme(
    tmp_path: Path,
) -> None:
    schemes = {
        "bearer": {"type": "http", "scheme": "bearer"},
        "key": {"type": "apiKey", "name": "X-Key", "in": "header"},
        "odd": {"type": "http", "scheme": "bad scheme"},  # a credential it cannot place
    }
    security: list[dict[str, list[str]]] = [{"bearer": []}, {"key": [], "odd": []}, {"nope": []}]
    model = model_of(
        tmp_path, {"/things": {"get": operation("getThing", security=security)}}, schemes
    )
    source = render(model.operations[0], model)
    assert source is not None and source.startswith(MARKER + "\n")
    validate_source(source, "getThing")  # what it writes passes the generator's own rules
    tree = ast.parse(source)
    tests = sorted(
        node.name
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name.startswith("test_")
    )
    assert tests == [
        "test_security_auth_junk_credential_1_is_refused",
        "test_security_auth_junk_credential_2_is_refused",
        "test_security_auth_no_credential_is_refused",
    ]  # bearer and key get one each; an unplaceable and an unknown scheme get none
    junk = next(
        ast.literal_eval(node.value)
        for node in tree.body
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "JUNK"
    )
    assert len(junk) == 2


def test_an_open_operation_and_one_with_an_empty_alternative_get_nothing(tmp_path: Path) -> None:
    paths = {
        "/open": {"get": operation("open")},
        "/either": {"get": operation("either", security=[{"bearer": []}, {}])},
    }
    model = model_of(tmp_path, paths)
    assert [render(op, model) for op in model.operations] == [None, None]


def test_an_operation_whose_probe_cannot_be_built_or_is_too_large_gets_nothing(
    tmp_path: Path,
) -> None:
    form: dict[str, Any] = {"multipart/form-data": {"schema": {}}}
    upload = secured("upload", requestBody={"required": True, "content": form})
    huge = {"type": "string", "enum": ["x" * MAX_SOURCE_CHARS]}  # an enum value must be kept
    content = {"application/json": {"schema": huge}}
    big = secured("big", requestBody={"required": True, "content": content})
    model = model_of(tmp_path, {"/a": {"post": upload}, "/b": {"post": big}})
    assert [render(op, model) for op in model.operations] == [None, None]


def test_spec_text_reaches_the_file_only_as_literals(tmp_path: Path) -> None:
    hostile = 'x"\nimport os\n#'
    op = secured(hostile, parameters=[param("q", "query", {"enum": [hostile]})])
    model = model_of(tmp_path, {"/t": {"get": op}})
    source = render(model.operations[0], model)
    assert source is not None
    validate_source(source, hostile)  # nothing in it is code the spec chose


# --- keeping the files in line with the spec ------------------------------------------------


def test_files_are_added_rewritten_and_dropped_as_the_spec_changes(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    first = model_of(tmp_path, {"/a": {"get": secured("a")}, "/b": {"get": secured("b")}})
    added = sync(first, suite)
    assert {c.kind for c in added} == {"added"} and len(added) == 2
    assert sorted(c.test_id for c in added) == sorted(file_name(o) for o in first.operations)
    assert sync(first, suite) == []  # nothing changed, nothing written

    needs_query = param("q", "query", {"type": "string"})
    changed = model_of(tmp_path, {"/a": {"get": secured("a", parameters=[needs_query])}})
    assert [(c.kind, c.test_id) for c in sync(changed, suite)] == [
        ("modified", file_name(first.operations[0])),
        ("dropped", file_name(first.operations[1])),
    ]
    assert not (suite / file_name(first.operations[1])).exists()

    open_now = model_of(tmp_path, {"/a": {"get": operation("a")}})
    assert [c.kind for c in sync(open_now, suite)] == ["dropped"]
    assert list(suite.glob("test_*.py")) == []


def test_only_files_that_carry_the_marker_are_overwritten_or_deleted(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    model = model_of(tmp_path, {"/a": {"get": secured("a")}})
    name = file_name(model.operations[0])
    suite.mkdir()
    (suite / name).write_text("def test_mine(): ...\n")  # not ours, though it has our name
    with pytest.raises(SecurityTestError, match="is not a generated security test"):
        sync(model, suite)
    assert (suite / name).read_text() == "def test_mine(): ...\n"

    (suite / name).unlink()
    stranger = suite / "test_security_auth_gone_00000000.py"
    stranger.write_text("def test_a_functional_test_with_this_name(): ...\n")  # no marker
    assert [c.kind for c in sync(model, suite)] == ["added"]
    assert stranger.exists()  # not ours: left alone, not dropped


def test_a_link_is_never_followed_or_replaced(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    model = model_of(tmp_path, {"/a": {"get": secured("a")}})
    suite.mkdir()
    target = tmp_path / "elsewhere.py"
    target.write_text(MARKER + "\nsecret = 1\n")
    link = suite / file_name(model.operations[0])
    link.symlink_to(target)
    with pytest.raises(SecurityTestError):
        sync(model, suite)
    assert target.read_text() == MARKER + "\nsecret = 1\n"
    assert _ours(KIND, link) is None


def test_a_file_that_cannot_be_read_is_not_ours(tmp_path: Path) -> None:
    path = tmp_path / "test_security_auth_x_00000000.py"
    path.write_bytes(b"\xff\xfe not text")
    assert _ours(KIND, path) is None
    assert _ours(KIND, tmp_path) is None  # a directory
    assert _ours(KIND, tmp_path / "missing.py") is None


def test_a_failed_write_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    suite = tmp_path / "suite"
    model = model_of(tmp_path, {"/a": {"get": secured("a")}})

    def boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("hermetic.coded_tests.os.replace", boom)
    with pytest.raises(OSError, match="disk full"):
        sync(model, suite)
    assert list(suite.iterdir()) == []


# --- through generate_suite and the commands -------------------------------------------------


def test_generate_suite_adds_the_probes_only_when_asked(tmp_path: Path) -> None:
    model = model_of(tmp_path, {"/a": {"get": secured("a")}, "/b": {"get": operation("b")}})
    off = generate_suite(model, FakeAuthor(), tmp_path / "off")
    assert [c.test_id for c in off if "security" in c.test_id] == []
    on = generate_suite(model, FakeAuthor(), tmp_path / "on", security=True)
    assert [c.test_id for c in on if "security" in c.test_id] == [file_name(model.operations[0])]


def test_generate_writes_the_probes_by_default_and_no_security_leaves_them_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: FakeAuthor())
    model_of(tmp_path, {"/a": {"get": secured("a")}})
    spec = tmp_path / "spec.json"
    default = runner.invoke(app, ["generate", str(spec), "--suite", str(tmp_path / "s1")])
    assert default.exit_code == 0, default.output
    assert "test_security_auth_a_" in default.output
    assert len(list((tmp_path / "s1").glob("test_security_auth_*.py"))) == 1
    off = runner.invoke(
        app, ["generate", str(spec), "--suite", str(tmp_path / "s2"), "--no-security"]
    )
    assert off.exit_code == 0, off.output
    assert list((tmp_path / "s2").glob("test_security_auth_*.py")) == []


# --- the probes against a service ------------------------------------------------------------


class _Service(BaseHTTPRequestHandler):
    refuse = True
    seen: ClassVar[list[tuple[str, dict[str, str]]]] = []

    def _answer(self) -> None:
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        _Service.seen.append((self.path, dict(self.headers)))
        self.send_response(401 if _Service.refuse else 200)
        self.send_header("Content-Length", "0")
        self.end_headers()

    do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = _answer

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def service() -> Iterator[str]:
    _Service.seen = []
    _Service.refuse = True
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def test_the_probes_pass_a_service_that_refuses_and_fail_one_that_does_not(
    service: str, tmp_path: Path
) -> None:
    op = secured("getThing", parameters=[param("id", "path", {"type": "integer"})])
    model = model_of(tmp_path, {"/things/{id}": {"get": op}})
    suite = tmp_path / "suite"
    sync(model, suite)
    refused = execute_suite(suite, service)
    assert [r.status for r in refused] == ["passed", "passed"]
    sent = [headers for path, headers in _Service.seen if path == "/things/2147483647"]
    assert len(sent) == 2
    assert sum("Authorization" in h for h in sent) == 1  # only the junk one carries a credential
    assert any(h.get("Authorization") == f"Bearer {JUNK}" for h in sent)

    _Service.refuse = False
    accepted = execute_suite(suite, service)
    assert [r.status for r in accepted] == ["failed", "failed"]


# --- what the review found ---------------------------------------------------------------


def test_a_conflict_stops_generation_before_any_paid_call_and_leaves_nothing_written(
    tmp_path: Path,
) -> None:
    model = model_of(tmp_path, {"/a": {"get": secured("a")}})
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / file_name(model.operations[0])).write_text("def test_mine(): ...\n")
    author = FakeAuthor()
    with pytest.raises(GenerateError, match="is not a generated security test"):
        generate_suite(model, author, suite, security=True)
    assert author.requests == []  # nothing was authored, so nothing was paid for
    assert not (suite / ".hermetic").exists()


def test_the_command_reports_a_conflict_as_an_error_and_exits_2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    author = FakeAuthor()
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: author)
    model = model_of(tmp_path, {"/a": {"get": secured("a")}})
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / file_name(model.operations[0])).write_text("def test_mine(): ...\n")
    result = runner.invoke(app, ["generate", str(tmp_path / "spec.json"), "--suite", str(suite)])
    assert result.exit_code == 2
    assert "is not a generated security test" in result.output
    assert author.requests == []


def test_planning_touches_nothing(tmp_path: Path) -> None:
    model = model_of(tmp_path, {"/a": {"get": secured("a")}})
    suite = tmp_path / "suite"
    decided = plan(model, suite)
    assert list(decided.writes) == [file_name(model.operations[0])] and decided.drops == []
    assert not suite.exists()


def test_an_operation_whose_bound_is_too_large_to_sample_is_skipped_not_fatal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    needs = [param("n", "query", {"type": "number"})]
    paths = {
        "/a": {"get": secured("a", parameters=needs)},
        "/b": {"get": secured("b", parameters=needs)},
    }
    model = model_of(tmp_path, paths)

    def refuse(schema: object, depth: int = 0) -> None:
        raise ProvisionError("a bound in the spec is too large to sample")

    monkeypatch.setattr("hermetic.security.auth.sample", refuse)
    assert [render(op, model) for op in model.operations] == [None, None]
    assert plan(model, tmp_path / "suite").writes == {}


def test_apath_value_is_never_the_specs_example(tmp_path: Path) -> None:
    assert without_examples(True) is True  # a boolean schema (3.1) has no example to drop
    schema = {"type": "integer", "example": 42, "default": 7}
    op = secured("getThing", parameters=[param("id", "path", schema)])
    model = model_of(tmp_path, {"/things/{id}": {"get": op}})
    probe = build_probe(model.operations[0])
    assert (
        probe is not None and probe.path == f"/things/{BIG_ID}"
    )  # an example id may name real data
    uuid_schema = {
        "type": "string",
        "format": "uuid",
        "example": "5e0f3bc6-0000-4000-8000-000000000001",
    }
    op = secured("getOther", parameters=[param("id", "path", uuid_schema)])
    probe = probe_of(tmp_path, op, "/o/{id}")
    assert probe is not None and probe.path == "/o/00000000-0000-0000-0000-000000000000"


def test_a_junk_cookie_is_added_to_the_cookies_the_operation_needs(
    service: str, tmp_path: Path
) -> None:
    schemes = {"session": {"type": "apiKey", "name": "sid", "in": "cookie"}}
    op = operation(
        "getThing",
        security=[{"session": []}],
        parameters=[param("tenant", "cookie", {"type": "string"})],
    )
    model = model_of(tmp_path, {"/things": {"get": op}}, schemes)
    suite = tmp_path / "suite"
    sync(model, suite)
    assert [r.status for r in execute_suite(suite, service)] == ["passed", "passed"]
    cookies = [h.get("Cookie") for path, h in _Service.seen if path == "/things"]
    assert cookies == ["tenant=string", f"tenant=string; sid={JUNK}"]


# --- the second review ------------------------------------------------------------------


def test_no_example_or_default_reaches_the_target_at_any_depth() -> None:
    schema = {
        "type": "object",
        "example": {"id": 42},
        "required": ["example", "nested", "list", "either", "both"],
        "properties": {
            "example": {"type": "string", "default": "real"},  # a property called `example`
            "nested": {"allOf": [{"type": "integer", "example": 42, "default": 7}]},
            "list": {
                "type": "array",
                "minItems": 1,
                "items": {"type": "string", "examples": ["a"]},
            },
            "either": {"oneOf": [{"type": "integer", "example": 9}], "anyOf": "not a list"},
            "both": {"anyOf": [{"type": "boolean", "default": False}]},
        },
    }
    clean = without_examples(schema)
    assert "example" not in clean
    assert "example" in clean["properties"]  # the property is kept; its default is not
    assert "default" not in clean["properties"]["example"]
    assert clean["properties"]["nested"]["allOf"] == [{"type": "integer"}]
    assert clean["properties"]["list"]["items"] == {"type": "string"}
    assert sample(clean) == {
        "example": "string",
        "nested": 0,
        "list": ["string"],
        "either": 0,
        "both": True,
    }
    deep: Any = {"type": "string", "example": "real"}
    for _ in range(12):
        deep = {"type": "object", "properties": {"n": deep}}
    assert isinstance(without_examples(deep), dict)  # too deep to follow: kept as it is


def test_probes_send_no_spec_example_in_a_path_query_header_cookie_or_body(
    tmp_path: Path,
) -> None:
    real = {"type": "integer", "example": 42}
    op = secured(
        "getThing",
        parameters=[
            param("id", "path", {"allOf": [real]}),
            param("q", "query", real),
            param("X-Id", "header", real),
            param("sid", "cookie", real),
        ],
        requestBody={
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "required": ["owner"],
                        "properties": {"owner": {"type": "string", "example": "alice"}},
                    }
                }
            },
        },
    )
    probe = probe_of(tmp_path, op, "/things/{id}")
    assert probe is not None
    assert (probe.path, probe.params, probe.headers) == (
        f"/things/{BIG_ID}",
        {"q": 0},
        {"X-Id": "0", "Cookie": "sid=0"},
    )
    assert probe.body == {"owner": "string"}


def test_a_parameter_that_carries_the_credential_is_left_out_of_the_request(
    tmp_path: Path,
) -> None:
    schemes = {"key": {"type": "apiKey", "name": "X-API-Key", "in": "header"}}
    op = operation(
        "getThing",
        security=[{"key": []}],
        parameters=[
            param("x-api-key", "header", {"type": "string"}),  # the scheme's key, in another case
            param("Authorization", "header", {"type": "string"}),
            param("X-Tenant", "header", {"type": "string"}),
        ],
    )
    model = model_of(tmp_path, {"/things": {"get": op}}, schemes)
    source = render(model.operations[0], model)
    assert source is not None and "HEADERS = {'X-Tenant': 'string'}" in source


def test_a_file_that_vanishes_between_the_plan_and_the_write_is_not_an_error(
    tmp_path: Path,
) -> None:
    suite = tmp_path / "suite"
    both = model_of(tmp_path, {"/a": {"get": secured("a")}, "/b": {"get": secured("b")}})
    sync(both, suite)
    one = model_of(tmp_path, {"/a": {"get": secured("a")}})
    decided = plan(one, suite)
    assert decided.drops == [file_name(both.operations[1])]
    (suite / decided.drops[0]).unlink()  # someone else removed it first
    assert [c.kind for c in apply(decided, suite)] == ["dropped"]


# --- the third review ---------------------------------------------------------------------


@pytest.mark.parametrize(
    ("schema", "expected"),
    [
        ({"type": "integer"}, BIG_ID),
        ({"type": "integer", "minimum": 1}, BIG_ID),  # `gt=0` must not give the first record
        ({"type": "integer", "minimum": 1, "maximum": 100}, 100),
        ({"type": "integer", "exclusiveMaximum": 10}, 9),  # 3.1
        ({"type": "integer", "maximum": 5, "exclusiveMaximum": True}, 4),  # 3.0
        ({"type": "integer", "minimum": 3_000_000_000}, 3_000_000_000),  # above 32 bits: kept
        ({"type": "integer", "enum": [7]}, 7),  # an enum is what is valid
        ({"const": 3}, 3),
        ({"allOf": [{"type": "integer", "enum": [7]}]}, 7),
        ({"allOf": [{"type": "integer"}, {"maximum": 50}]}, 50),  # bounds through allOf
        ({"allOf": [{"type": "integer", "minimum": 1}]}, BIG_ID),
        ({"type": "boolean"}, True),
        ({"type": "string"}, "string"),
        ({"type": "string", "format": "uuid"}, "00000000-0000-0000-0000-000000000000"),
        ({}, None),
    ],
)
def test_a_path_id_is_one_no_real_record_has_inside_the_schemas_bounds(
    schema: dict[str, Any], expected: Any
) -> None:
    assert path_value(schema) == expected


def test_the_parts_of_a_schema_that_is_not_one_are_none() -> None:
    assert _parts(True) == [] and _parts({"allOf": [True, {"type": "integer"}]})[1:] == [
        {"type": "integer"}
    ]


def test_a_value_with_no_type_is_sent_as_a_plain_string(tmp_path: Path) -> None:
    op = secured(
        "getThing",
        parameters=[
            param("id", "path", {}),
            param("q", "query", {}),
            param("X-H", "header", {}),
            param("sid", "cookie", {}),
        ],
    )
    model = model_of(tmp_path, {"/things/{id}": {"get": op}})
    probe = build_probe(model.operations[0])
    assert probe is not None
    assert probe.path == "/things/string"
    assert probe.params == {"q": "string"}
    assert probe.headers == {"X-H": "string", "Cookie": "sid=string"}


def test_turning_security_off_removes_the_probes_an_earlier_run_wrote(tmp_path: Path) -> None:
    model = model_of(tmp_path, {"/a": {"get": secured("a")}, "/b": {"get": secured("b")}})
    suite = tmp_path / "suite"
    on = generate_suite(model, FakeAuthor(), suite, security=True)
    assert len([c for c in on if "security" in c.test_id]) == 2
    stranger = suite / "test_security_auth_mine_00000000.py"
    stranger.write_text("def test_mine(): ...\n")  # not ours: no marker
    off = generate_suite(model, FakeAuthor(), suite, security=False)
    assert sorted(c.test_id for c in off if c.kind == "dropped") == sorted(
        file_name(o) for o in model.operations
    )
    assert [p.name for p in suite.glob("test_security_auth_*.py")] == [stranger.name]
    assert generate_suite(model, FakeAuthor(), suite, security=False) == []  # nothing left


def test_the_command_with_no_security_drops_the_probes_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: FakeAuthor())
    model_of(tmp_path, {"/a": {"get": secured("a")}})
    spec, suite = tmp_path / "spec.json", tmp_path / "suite"
    assert runner.invoke(app, ["generate", str(spec), "--suite", str(suite)]).exit_code == 0
    assert len(list(suite.glob("test_security_auth_*.py"))) == 1
    off = runner.invoke(app, ["generate", str(spec), "--suite", str(suite), "--no-security"])
    assert off.exit_code == 0, off.output
    assert "dropped: test_security_auth_a_" in off.output
    assert list(suite.glob("test_security_auth_*.py")) == []


def test_a_list_or_object_goes_out_as_openapi_says_never_in_pythons_spelling(
    tmp_path: Path,
) -> None:
    obj = {"type": "object", "required": ["a"], "properties": {"a": {"type": "integer"}}}
    items = {"type": "array", "items": {"type": "integer"}}
    op = secured(
        "find",
        parameters=[
            param("filter", "query", obj),
            param("many", "query", items),
            param("X-Obj", "header", obj),
            param("c", "cookie", items),
            param("id", "path", items),
        ],
    )
    probe = probe_of(tmp_path, op, "/things/{id}")
    assert probe.params == {"a": "0", "many": ["0"]}
    assert probe.headers == {"X-Obj": "a,0", "Cookie": "c=0"}
    assert probe.path == "/things/0"


def test_a_content_parameter_goes_out_as_json_text(tmp_path: Path) -> None:
    carried = {"application/json": {"schema": {"type": "array", "items": {"type": "integer"}}}}
    untyped: dict[str, Any] = {"application/json": {"schema": {}}}
    op = secured(
        "find",
        parameters=[
            {"name": "ids", "in": "query", "required": True, "content": carried},
            {"name": "X-Any", "in": "header", "required": True, "content": untyped},
        ],
    )
    probe = probe_of(tmp_path, op)
    assert probe.params == {"ids": "[0]"} and probe.headers == {"X-Any": '"string"'}
