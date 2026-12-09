"""The response field check: what comes back, held against what the spec declares."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.history import Exchange, FileRunStore, RunRecord, TestResult
from hermetic.ingest import ServiceModel, ingest
from hermetic.report.auth_notice import auth_notice
from hermetic.report.html_sink import render_html
from hermetic.report.markdown import render_markdown
from hermetic.security.response import (
    HIDDEN_NAME,
    MAX_DEPTH,
    MAX_FIELDS,
    MAX_NODES,
    PREFIX,
    ResponseCheck,
)

runner = CliRunner()
SECRET = "hunter2-value"

STRING = {"type": "string"}


def obj(properties: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"type": "object", "properties": properties, **more}


def answering(schema: Any, status: str = "200", media: str = "application/json") -> dict[str, Any]:
    return {status: {"description": "d", "content": {media: {"schema": schema}}}}


def spec_of(tmp_path: Path, paths: dict[str, Any], **more: Any) -> tuple[Path, ServiceModel]:
    document = {
        "openapi": "3.0.3",
        "info": {"title": "svc", "version": "1"},
        "paths": paths,
        **more,
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(document))
    return path, ingest(path)


def get(operation_id: str, responses: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"get": {"operationId": operation_id, "responses": responses, **more}}


def observed(
    responses: ResponseCheck,
    body: bytes | None,
    status: int = 200,
    content_type: str = "application/json",
) -> None:
    operation = responses.wants("GET", "/a", status)
    assert operation is not None
    responses.observe(operation, status, content_type, body)


def check(tmp_path: Path, schema: Any, *bodies: Any) -> TestResult:
    """The result for one operation declaring `schema`, after it answered with `bodies`."""
    _, model = spec_of(tmp_path, {"/a": get("a", answering(schema))})
    responses = ResponseCheck(model, "http://svc")
    for body in bodies:
        observed(responses, json.dumps(body).encode())
    (result,) = responses.results()
    return result


def failures(result: TestResult) -> list[str]:
    return (result.message or "").splitlines()[1:]


def unlisted(result: TestResult) -> list[str]:
    return [w.removeprefix("field the spec does not list: ") for w in result.warnings]


# --- the three kinds of finding -------------------------------------------------------------


def test_a_response_that_keeps_to_its_schema_passes(tmp_path: Path) -> None:
    result = check(tmp_path, obj({"id": STRING}), {"id": "1"})
    assert (result.status, result.message, result.warnings) == ("passed", None, [])
    assert (result.test_id, result.operation_id) == (PREFIX + "a", "a")
    assert (result.exchanges, result.curl) == ([], None)


def test_a_write_only_field_that_comes_back_fails_without_showing_its_value(
    tmp_path: Path,
) -> None:
    schema = obj({"id": STRING, "password": {"type": "string", "writeOnly": True}})
    result = check(tmp_path, schema, {"id": "1", "password": SECRET})
    assert result.status == "failed"
    assert (result.message or "").startswith("GET /a\n")
    assert failures(result) == ["writeOnly field returned: password (status 200)"]
    assert SECRET not in result.model_dump_json()


def test_a_write_only_field_that_is_null_leaks_nothing(tmp_path: Path) -> None:
    schema = obj({"password": {"type": "string", "writeOnly": True, "nullable": True}})
    assert check(tmp_path, schema, {"password": None}).status == "passed"


def test_a_field_a_closed_schema_does_not_allow_fails(tmp_path: Path) -> None:
    schema = obj({"id": STRING}, additionalProperties=False)
    result = check(tmp_path, schema, {"id": "1", "internal": SECRET})
    assert result.status == "failed"
    assert failures(result) == [
        "field not allowed by additionalProperties: false: internal (status 200)"
    ]
    assert SECRET not in result.model_dump_json()


def test_another_unlisted_field_is_a_warning_and_passes(tmp_path: Path) -> None:
    result = check(tmp_path, obj({"id": STRING}), {"id": "1", "extra": SECRET})
    assert (result.status, unlisted(result)) == ("passed", ["extra (status 200)"])
    assert SECRET not in result.model_dump_json()


def test_findings_in_nested_objects_and_arrays_are_named_by_their_place(tmp_path: Path) -> None:
    user = obj({"pw": {"type": "string", "writeOnly": True}, "name": STRING})
    schema = obj({"items": {"type": "array", "items": obj({"owner": user})}})
    body = {"items": [{"owner": {"pw": "a", "x": 1}}, {"owner": {"pw": "b", "x": 2}}]}
    result = check(tmp_path, schema, body)
    assert failures(result) == ["writeOnly field returned: items[].owner.pw (status 200)"]
    assert unlisted(result) == ["items[].owner.x (status 200)"]


def test_a_top_level_array_is_walked(tmp_path: Path) -> None:
    schema = {"type": "array", "items": obj({"id": STRING})}
    assert unlisted(check(tmp_path, schema, [{"id": "1", "y": 2}])) == ["[].y (status 200)"]


# --- where the schema leaves room, the check is lenient -------------------------------------


@pytest.mark.parametrize(
    "schema",
    [
        {"type": "object"},  # no properties at all
        obj({"id": STRING}, additionalProperties=True),
        obj({"id": STRING}, additionalProperties=STRING),
        {"type": "string"},
        {"type": "array"},  # no items
    ],
)
def test_a_free_form_or_shapeless_schema_flags_nothing(tmp_path: Path, schema: Any) -> None:
    for body in ({"id": "1", "other": "2"}, [{"other": 1}], "text", 7):
        result = check(tmp_path, schema, body)
        assert (result.status, result.warnings) == ("passed", []), body


def test_pattern_properties_make_an_object_free_form(tmp_path: Path) -> None:
    schema = obj({"id": STRING}, patternProperties={"^x": STRING})  # valid from OpenAPI 3.1
    paths = {"/a": get("a", answering(schema))}
    _, model = spec_of(tmp_path, paths, openapi="3.1.0")
    responses = ResponseCheck(model, "http://svc")
    observed(responses, json.dumps({"xa": 1, "other": 2}).encode())
    (result,) = responses.results()
    assert (result.status, result.warnings) == ("passed", [])


def test_a_boolean_schema_says_nothing_about_fields(tmp_path: Path) -> None:
    schema = obj({"any": True})  # valid from OpenAPI 3.1
    paths = {"/a": get("a", answering(schema))}
    _, model = spec_of(tmp_path, paths, openapi="3.1.0")
    responses = ResponseCheck(model, "http://svc")
    observed(responses, json.dumps({"any": {"deep": 1}}).encode())
    (result,) = responses.results()
    assert (result.status, result.warnings) == ("passed", [])


def test_a_map_is_walked_and_its_keys_are_never_named(tmp_path: Path) -> None:
    value = obj({"pw": {"type": "string", "writeOnly": True}})
    schema = obj({"byUser": {"type": "object", "additionalProperties": value}})
    result = check(tmp_path, schema, {"byUser": {"alice": {"pw": "x", "more": 1}}})
    assert failures(result) == ["writeOnly field returned: byUser.*.pw (status 200)"]
    assert unlisted(result) == ["byUser.*.more (status 200)"]
    assert "alice" not in result.model_dump_json()


def test_a_map_at_the_top_is_walked(tmp_path: Path) -> None:
    schema = {"type": "object", "additionalProperties": obj({"id": STRING})}
    assert unlisted(check(tmp_path, schema, {"k": {"z": 1}})) == ["*.z (status 200)"]


@pytest.mark.parametrize(
    "name", ["alice@example.com", "has space", "a" * 65, "4111111111111111", "line\nbreak", ""]
)
def test_a_name_that_could_be_data_is_not_shown(tmp_path: Path, name: str) -> None:
    result = check(tmp_path, obj({"id": STRING}), {name: 1})
    assert unlisted(result) == [f"{HIDDEN_NAME} (status 200)"]


def test_all_of_declares_the_union_of_its_parts(tmp_path: Path) -> None:
    schema = {"allOf": [obj({"a": STRING}), obj({"b": STRING})]}
    assert unlisted(check(tmp_path, schema, {"a": "1", "b": "2", "c": "3"})) == ["c (status 200)"]


def test_a_part_of_all_of_being_closed_does_not_refuse_its_siblings(tmp_path: Path) -> None:
    schema = {"allOf": [obj({"a": STRING}, additionalProperties=False), obj({"b": STRING})]}
    assert check(tmp_path, schema, {"a": "1", "b": "2"}).status == "passed"
    assert check(tmp_path, schema, {"c": "3"}).status == "failed"


@pytest.mark.parametrize("key", ["oneOf", "anyOf"])
def test_alternatives_refuse_a_field_only_when_every_one_would(tmp_path: Path, key: str) -> None:
    closed = obj({"a": STRING}, additionalProperties=False)
    also_closed = obj({"b": STRING}, additionalProperties=False)
    assert check(tmp_path, {key: [closed, also_closed]}, {"b": "1"}).status == "passed"
    assert check(tmp_path, {key: [closed, also_closed]}, {"c": "1"}).status == "failed"
    open_one = check(tmp_path, {key: [closed, obj({"b": STRING})]}, {"c": "1"})
    assert (open_one.status, unlisted(open_one)) == ("passed", ["c (status 200)"])


def test_a_field_is_write_only_only_when_every_alternative_listing_it_says_so(
    tmp_path: Path,
) -> None:
    secret = obj({"v": {"type": "string", "writeOnly": True}})
    plain = obj({"v": STRING})
    assert check(tmp_path, {"oneOf": [secret, plain]}, {"v": "1"}).status == "passed"
    assert check(tmp_path, {"oneOf": [secret, secret]}, {"v": "1"}).status == "failed"


def test_write_only_on_a_part_of_the_property_counts(tmp_path: Path) -> None:
    schema = obj({"v": {"allOf": [STRING, {"writeOnly": True}]}})
    assert check(tmp_path, schema, {"v": "1"}).status == "failed"


def test_a_recursive_reference_is_not_followed(tmp_path: Path) -> None:
    node = {
        "type": "object",
        "additionalProperties": False,
        "properties": {"child": {"$ref": "#/components/schemas/Node"}},
    }
    paths = {"/a": get("a", answering({"$ref": "#/components/schemas/Node"}))}
    _, model = spec_of(tmp_path, paths, components={"schemas": {"Node": node}})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, json.dumps({"child": {"child": {"anything": 1}}}).encode())
    (result,) = responses.results()
    assert (result.status, result.warnings) == ("passed", [])


def test_a_schema_composed_past_the_depth_limit_flags_nothing(tmp_path: Path) -> None:
    schema: dict[str, Any] = obj({"a": STRING}, additionalProperties=False)
    for _ in range(12):
        schema = {"allOf": [schema]}
    result = check(tmp_path, schema, {"zzz": 1})
    assert (result.status, result.warnings) == ("passed", [])


@pytest.mark.parametrize("key", ["oneOf", "anyOf"])
def test_a_field_of_the_last_of_many_alternatives_is_allowed(tmp_path: Path, key: str) -> None:
    schema = {key: [obj({f"p{i}": STRING}, additionalProperties=False) for i in range(80)]}
    assert check(tmp_path, schema, {"p79": "1"}).status == "passed"
    assert check(tmp_path, schema, {"p80": "1"}).status == "failed"


def test_composed_schemas_nested_many_deep_do_not_multiply_the_work(tmp_path: Path) -> None:
    levels = 25  # at two alternatives a level, copying per combination would never finish
    schema: dict[str, Any] = obj({"c": STRING})
    body: Any = {"late": 1}
    for _ in range(levels):
        either = [{"required": ["c"]}, {"required": ["c"]}]
        schema = {**obj({"c": schema}), "anyOf": either}
        body = {"c": body}
    result = check(tmp_path, schema, body)
    assert unlisted(result) == [".".join(["c"] * levels) + ".late (status 200)"]


def test_alternatives_that_only_constrain_do_not_silence_the_warnings(tmp_path: Path) -> None:
    schema = {**obj({"a": STRING}), "anyOf": [{"required": ["a"]}, {"required": ["a"]}]}
    assert unlisted(check(tmp_path, schema, {"a": "1", "b": 2})) == ["b (status 200)"]


@pytest.mark.parametrize("nothing", [{"type": "null"}, {"type": "string"}, {"type": ["null"]}])
def test_an_alternative_that_cannot_be_an_object_does_not_open_a_closed_one(
    tmp_path: Path, nothing: dict[str, Any]
) -> None:
    closed = obj({"a": STRING}, additionalProperties=False)
    paths = {"/a": get("a", answering(obj({"v": {"anyOf": [closed, nothing]}})))}
    _, model = spec_of(tmp_path, paths, openapi="3.1.0")
    responses = ResponseCheck(model, "http://svc")
    observed(responses, json.dumps({"v": {"a": "1", "leak": 2}}).encode())
    (result,) = responses.results()
    assert failures(result) == [
        "field not allowed by additionalProperties: false: v.leak (status 200)"
    ]


def test_an_alternative_that_takes_any_object_stops_the_flags(tmp_path: Path) -> None:
    schema = {"oneOf": [obj({"a": STRING}, additionalProperties=False), {"type": "object"}]}
    result = check(tmp_path, schema, {"z": 1})
    assert (result.status, result.warnings) == ("passed", [])


def test_write_only_in_one_alternative_of_a_property_is_not_enough(tmp_path: Path) -> None:
    secret = {"type": "string", "writeOnly": True}
    either = obj({"v": {"oneOf": [secret, {"type": "integer"}]}})
    assert check(tmp_path, either, {"v": 3}).status == "passed"
    both = obj({"v": {"oneOf": [secret, {"type": "integer", "writeOnly": True}]}})
    assert check(tmp_path, both, {"v": 3}).status == "failed"
    nullable = obj({"v": {"anyOf": [secret, {"type": "integer", "writeOnly": True}]}})
    assert check(tmp_path, nullable, {"v": 3}).status == "failed"


@pytest.mark.parametrize("key", ["oneOf", "anyOf"])
@pytest.mark.parametrize(
    "other",
    [
        obj({"name": STRING}),  # open, and silent about the field
        {"type": "object"},
        {"required": ["name"]},
        obj({"name": STRING}, additionalProperties=False, patternProperties={}),
    ],
)
def test_an_alternative_that_allows_a_field_without_listing_it_keeps_it_readable(
    tmp_path: Path, key: str, other: dict[str, Any]
) -> None:
    secret = obj({"pw": {"type": "string", "writeOnly": True}})
    schema = {key: [secret, other]}
    paths = {"/a": get("a", answering(schema))}
    _, model = spec_of(tmp_path, paths, openapi="3.1.0")
    responses = ResponseCheck(model, "http://svc")
    observed(responses, json.dumps({"pw": "x"}).encode())
    (result,) = responses.results()
    assert (result.status, result.warnings) == ("passed", [])


@pytest.mark.parametrize(
    "other",
    [
        obj({"name": STRING}, additionalProperties=False),  # would refuse the field
        {"type": "null"},
        {"type": "string"},
    ],
)
def test_an_alternative_that_would_not_take_the_field_has_no_say_in_write_only(
    tmp_path: Path, other: dict[str, Any]
) -> None:
    secret = obj({"pw": {"type": "string", "writeOnly": True}})
    paths = {"/a": get("a", answering({"anyOf": [secret, other]}))}
    _, model = spec_of(tmp_path, paths, openapi="3.1.0")
    responses = ResponseCheck(model, "http://svc")
    observed(responses, json.dumps({"pw": "x"}).encode())
    assert responses.results()[0].status == "failed"


@pytest.mark.parametrize(
    "silent",
    [obj({"name": STRING}), {"$ref": "#/components/schemas/Node"}],
    ids=["open", "recursive"],
)
def test_a_map_beside_an_alternative_that_takes_the_field_is_not_judged_by_it(
    tmp_path: Path, silent: dict[str, Any]
) -> None:
    strict = obj({"a": STRING}, additionalProperties=False)
    mapped = obj({"v": {"type": "object", "additionalProperties": strict}})
    node = {"type": "object", "properties": {"next": {"$ref": "#/components/schemas/Node"}}}
    paths = {"/a": get("a", answering(obj({"top": {"anyOf": [mapped, silent]}})))}
    _, model = spec_of(tmp_path, paths, components={"schemas": {"Node": node}})
    if "$ref" in silent:  # ingest inlines the first level; the reference left is the recursion
        model = model.model_copy(deep=True)
        top = model.operations[0].responses[0].content["application/json"]
        assert isinstance(top, dict)
        top["properties"]["top"]["anyOf"][1] = {"$ref": "#/components/schemas/Node"}
    responses = ResponseCheck(model, "http://svc")
    observed(responses, json.dumps({"top": {"v": {"k": {"other": 1}}}}).encode())
    (result,) = responses.results()
    assert (result.status, result.warnings) == ("passed", [])


def test_an_alternative_nothing_matches_has_no_say_in_write_only(tmp_path: Path) -> None:
    secret = obj({"pw": {"type": "string", "writeOnly": True}})
    paths = {"/a": get("a", answering({"anyOf": [secret, False]}))}
    _, model = spec_of(tmp_path, paths, openapi="3.1.0")
    responses = ResponseCheck(model, "http://svc")
    observed(responses, b'{"pw": "x"}')
    assert responses.results()[0].status == "failed"


def test_an_array_alternative_with_no_items_keeps_the_items_unjudged(tmp_path: Path) -> None:
    strict = {"type": "array", "items": obj({"a": STRING}, additionalProperties=False)}
    assert check(tmp_path, {"anyOf": [strict, {"type": "array"}]}, [{"z": 1}]).status == "passed"
    assert check(tmp_path, {"anyOf": [strict, {"type": "object"}]}, [{"z": 1}]).status == "failed"


def test_a_closed_object_with_no_properties_allows_no_field(tmp_path: Path) -> None:
    schema = {"type": "object", "additionalProperties": False}
    assert check(tmp_path, schema, {"x": 1}).status == "failed"


def test_a_field_an_unfollowable_alternative_may_declare_is_not_write_only(
    tmp_path: Path,
) -> None:
    secret = obj({"v": {"type": "string", "writeOnly": True}})
    node = {"type": "object", "properties": {"n": {"$ref": "#/components/schemas/Node"}}}
    either = {"oneOf": [secret, {"$ref": "#/components/schemas/Node"}]}
    paths = {"/a": get("a", answering({"$ref": "#/components/schemas/Node"}))}
    node["properties"] = {"n": either}
    _, model = spec_of(tmp_path, paths, components={"schemas": {"Node": node}})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, json.dumps({"n": {"v": "1"}}).encode())
    (result,) = responses.results()
    assert result.status == "passed"


@pytest.mark.parametrize("media", ["*/*", "application/*"])
def test_a_response_declared_under_a_wildcard_is_checked(tmp_path: Path, media: str) -> None:
    declared = answering(obj({"a": STRING}), media=media)
    _, model = spec_of(tmp_path, {"/a": get("a", declared)})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, b'{"b": 1}')
    assert unlisted(responses.results()[0]) == ["b (status 200)"]


def test_several_json_media_types_are_alternatives(tmp_path: Path) -> None:
    content = {
        "application/json": {"schema": obj({"a": STRING})},
        "application/hal+json": {"schema": obj({"b": STRING})},
    }
    declared = {"200": {"description": "d", "content": content}}
    _, model = spec_of(tmp_path, {"/a": get("a", declared)})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, b'{"a": 1, "b": 2, "c": 3}')
    assert unlisted(responses.results()[0]) == ["c (status 200)"]


# --- limits ---------------------------------------------------------------------------------


def test_a_very_large_body_is_walked_only_so_far(tmp_path: Path) -> None:
    schema = {"type": "array", "items": obj({"id": STRING})}
    many = [{"id": "1"} for _ in range(MAX_NODES + 5)] + [{"late": 1}]
    assert check(tmp_path, schema, many).warnings == []


def test_the_fields_after_the_walk_budget_is_spent_are_left_alone(tmp_path: Path) -> None:
    schema = obj({"many": {"type": "array", "items": STRING}})
    body = {"many": ["x"] * MAX_NODES, "late": 1}
    assert check(tmp_path, schema, body).warnings == []


def test_a_very_deep_body_is_walked_only_so_far(tmp_path: Path) -> None:
    schema: dict[str, Any] = obj({"id": STRING})
    body: Any = {"late": 1}
    for _ in range(MAX_DEPTH + 2):
        schema = {"type": "array", "items": schema}
        body = [body]
    assert check(tmp_path, schema, body).warnings == []


def test_only_so_many_fields_are_named_and_repeats_count_once(tmp_path: Path) -> None:
    body = {f"f{i}": 1 for i in range(MAX_FIELDS + 5)}
    result = check(tmp_path, obj({"id": STRING}), body, body)
    assert len(result.warnings) == MAX_FIELDS


# --- which response belongs to which operation ----------------------------------------------


def routes(tmp_path: Path, base: str = "http://svc") -> ResponseCheck:
    reply = answering(obj({"id": STRING}))

    def path_parameters(*names: str) -> list[dict[str, Any]]:
        return [{"name": n, "in": "path", "required": True, "schema": STRING} for n in names]

    paths = {
        "/users/{id}": get("one", reply, parameters=path_parameters("id")),
        "/users/me": get("me", reply),
        "/files/{name}.{ext}": get("file", reply, parameters=path_parameters("name", "ext")),
    }
    return ResponseCheck(spec_of(tmp_path, paths)[1], base)


@pytest.mark.parametrize(
    ("method", "path", "expected"),
    [
        ("GET", "/users/me", "me"),
        ("get", "/users/7", "one"),
        ("GET", "/files/a.txt", "file"),
        ("GET", "/users/7/pets", None),
        ("GET", "/users/", None),
        ("GET", "/users", None),
        ("POST", "/users/me", None),
    ],
)
def test_a_request_is_matched_by_method_and_path(
    tmp_path: Path, method: str, path: str, expected: str | None
) -> None:
    found = routes(tmp_path).operation_for(method, path)
    assert (found.operation_id if found else None) == expected


def test_a_target_with_a_base_path_matches_below_it(tmp_path: Path) -> None:
    based = routes(tmp_path, "http://svc/api/v1/")
    found = based.operation_for("GET", "/api/v1/users/me")
    assert found is not None and found.operation_id == "me"
    assert based.operation_for("GET", "/users/me") is None
    assert based.operation_for("GET", "/api/v10/users/me") is None


def test_a_route_is_ranked_by_the_text_its_pattern_holds_a_path_to(tmp_path: Path) -> None:
    def parameters(*names: str) -> list[dict[str, Any]]:
        return [{"name": n, "in": "path", "required": True, "schema": STRING} for n in names]

    reply = answering(obj({"id": STRING}))
    paths = {
        # Its inner "." is not enforced, so it must not outrank the longer-named route.
        "/f/{name}.....{ext}": get("loose", reply, parameters=parameters("name", "ext")),
        "/f/{id}.v": get("tight", reply, parameters=parameters("id")),
    }
    found = ResponseCheck(spec_of(tmp_path, paths)[1], "http://svc").operation_for("GET", "/f/a.v")
    assert found is not None and found.operation_id == "tight"


def test_the_declared_response_is_the_code_then_its_range_then_default(tmp_path: Path) -> None:
    def closed(name: str) -> dict[str, Any]:
        return obj({name: STRING}, additionalProperties=False)

    declared = {
        **answering(closed("exact"), "200"),
        **answering(closed("range"), "2XX"),
        **answering(closed("other"), "default"),
    }
    _, model = spec_of(tmp_path, {"/a": get("a", declared)})
    responses = ResponseCheck(model, "http://svc")
    for status, name in ((200, "exact"), (201, "range"), (500, "other")):
        observed(responses, json.dumps({name: "1"}).encode(), status)
    (result,) = responses.results()
    assert result.status == "passed"


@pytest.mark.parametrize(
    "declared",
    [
        {"204": {"description": "none"}},
        {"200": {"description": "d", "content": {}}},
        answering(obj({"a": STRING}), media="text/plain"),
    ],
)
def test_a_response_with_no_json_schema_is_not_wanted(
    tmp_path: Path, declared: dict[str, Any]
) -> None:
    _, model = spec_of(tmp_path, {"/a": get("a", declared)})
    responses = ResponseCheck(model, "http://svc")
    assert responses.wants("GET", "/a", 200) is None
    assert responses.wants("GET", "/missing", 200) is None


def test_a_head_request_is_not_wanted(tmp_path: Path) -> None:
    paths = {"/a": {"head": {"operationId": "h", "responses": answering(obj({"a": STRING}))}}}
    assert ResponseCheck(spec_of(tmp_path, paths)[1], "http://svc").wants("HEAD", "/a", 200) is None


@pytest.mark.parametrize(
    ("content_type", "body"),
    [("application/json", None), ("text/html", b"{}"), ("application/json", b"not json")],
)
def test_an_operation_whose_bodies_cannot_be_checked_is_reported_as_skipped(
    tmp_path: Path, content_type: str, body: bytes | None
) -> None:
    _, model = spec_of(tmp_path, {"/a": get("a", answering(obj({"a": STRING})))})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, body, content_type=content_type)
    (result,) = responses.results()
    assert result.status == "skipped"
    assert "no response with a body could be checked" in (result.message or "")


@pytest.mark.parametrize("end", ["read", "closed unread", "never closed", "read empty"])
def test_a_chunked_body_is_checked_once_the_test_has_read_it(tmp_path: Path, end: str) -> None:
    import httpx

    from hermetic.execute.plugin import _Recording
    from hermetic.net import origin_of

    _, model = spec_of(tmp_path, {"/a": get("a", answering(obj({"a": STRING})))})
    responses = ResponseCheck(model, "http://svc")
    recording = _Recording({origin_of("http://svc")}, responses=responses)
    request = httpx.Request("GET", "http://svc/a")
    recording.on_request(request)
    response = httpx.Response(
        200,
        headers={"content-type": "application/json"},
        content=iter([b""] if end == "read empty" else [b'{"a": "x", ', b'"b": 1}']),
        request=request,
    )
    recording.on_response(response)
    # Until the body is read the operation is only registered, so a stream the test never
    # closes still leaves it reported as skipped.
    (early,) = responses.results()
    assert early.status == "skipped"
    if end.startswith("read"):
        response.read()
    elif end == "closed unread":
        response.close()
    (result,) = responses.results()
    if end == "read":
        assert result.status == "passed" and unlisted(result) == ["b (status 200)"]
    elif end == "read empty":  # observed once, as an empty body, not also as an unread one
        assert result.status == "passed" and "no field seen" in (result.message or "")
    else:
        assert result.status == "skipped"


def test_a_json_suffix_media_type_is_json(tmp_path: Path) -> None:
    declared = answering(obj({"a": STRING}), media="application/problem+json; charset=utf-8")
    _, model = spec_of(tmp_path, {"/a": get("a", declared)})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, b'{"b": 1}', content_type="application/problem+json")
    assert unlisted(responses.results()[0]) == ["b (status 200)"]


@pytest.mark.parametrize(("content_type", "body"), [("", b""), ("application/json", b" \r\n")])
def test_an_empty_body_holds_no_field_and_passes_saying_so(
    tmp_path: Path, content_type: str, body: bytes
) -> None:
    _, model = spec_of(tmp_path, {"/a": get("a", answering({"type": "string"}))})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, body, content_type=content_type)
    (result,) = responses.results()
    assert result.status == "passed"
    assert result.message == "GET /a: every response checked had an empty body: no field seen."


def test_an_empty_body_beside_a_checked_one_adds_no_message(tmp_path: Path) -> None:
    _, model = spec_of(tmp_path, {"/a": get("a", answering(obj({"a": STRING})))})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, b"")
    observed(responses, b'{"a": "x"}')
    (result,) = responses.results()
    assert result.status == "passed" and result.message is None


@pytest.mark.parametrize(("read", "status"), [(b"", "skipped"), (b'{"a": "x"}', "passed")])
def test_empty_bodies_alone_do_not_pass_an_operation_with_unreadable_ones(
    tmp_path: Path, read: bytes, status: str
) -> None:
    _, model = spec_of(tmp_path, {"/a": get("a", answering(obj({"a": STRING})))})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, read)
    observed(responses, b"raw bytes", content_type="application/octet-stream")
    (result,) = responses.results()
    assert result.status == status


def test_an_empty_body_beside_a_stream_never_closed_stays_skipped(tmp_path: Path) -> None:
    _, model = spec_of(tmp_path, {"/a": get("a", answering(obj({"a": STRING})))})
    responses = ResponseCheck(model, "http://svc")
    operation = responses.wants("GET", "/a", 200)
    assert operation is not None
    responses.register(operation)  # a chunked reply whose stream is still open
    observed(responses, b"")
    assert responses.results()[0].status == "skipped"
    responses.observe(operation, 200, "application/json", b"", registered=True)  # it closes
    assert responses.results()[0].status == "passed"


def test_a_body_with_no_content_type_is_read_as_json_when_the_spec_declares_only_json(
    tmp_path: Path,
) -> None:
    schema = obj({"secret": {"type": "string", "writeOnly": True}})
    _, model = spec_of(tmp_path, {"/a": get("a", answering(schema))})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, b'{"secret": "s", "b": 1}', content_type="")
    observed(responses, b'{"b": 2}', content_type=" ")
    (result,) = responses.results()
    assert result.status == "failed"
    assert failures(result) == ["writeOnly field returned: secret (status 200)"]
    assert result.warnings == [
        "response with no Content-Type read as JSON, the only type the spec declares (status 200)",
        "field the spec does not list: b (status 200)",
    ]


@pytest.mark.parametrize(
    ("content", "body"),
    [
        # The spec allows something other than JSON, so the body is not guessed at.
        ({"application/json": {"schema": obj({"a": STRING})}, "text/plain": {}}, b"{}"),
        ({"*/*": {"schema": obj({"a": STRING})}}, b"{}"),
        # Guessed at, but it is not JSON.
        ({"application/json": {"schema": obj({"a": STRING})}}, b"plain"),
    ],
)
def test_a_body_with_no_content_type_is_otherwise_skipped(
    tmp_path: Path, content: dict[str, Any], body: bytes
) -> None:
    declared = {"200": {"description": "d", "content": content}}
    _, model = spec_of(tmp_path, {"/a": get("a", declared)})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, body, content_type="")
    (result,) = responses.results()
    assert result.status == "skipped" and result.warnings == []


# --- a body labelled JSON that does not parse -----------------------------------------------


def test_a_body_labelled_json_that_does_not_parse_is_skipped_with_a_warning(
    tmp_path: Path,
) -> None:
    _, model = spec_of(tmp_path, {"/a": get("a", answering(STRING))})
    responses = ResponseCheck(model, "http://svc")
    body = f"Logged in user session: {SECRET}".encode()
    observed(responses, body, content_type="application/json; charset=utf-8")
    observed(responses, body)  # the same status again: one warning
    (result,) = responses.results()
    assert result.status == "skipped"  # as before: nothing was checked, and nothing failed
    assert result.warnings == [
        "response labelled application/json did not parse as JSON (Expecting value at line 1 "
        "column 1), so its fields were not checked (status 200)"
    ]
    assert SECRET not in result.model_dump_json() and "Logged" not in result.model_dump_json()


def test_a_body_that_does_not_parse_beside_one_checked_leaves_the_result_passed(
    tmp_path: Path,
) -> None:
    _, model = spec_of(tmp_path, {"/a": get("a", answering(obj({"a": STRING})))})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, b'{"a": "x"}')
    observed(responses, b'{"a": "x"} trailing', content_type="application/problem+json")
    (result,) = responses.results()
    assert result.status == "passed" and result.message is None
    assert result.warnings == [
        "response labelled application/problem+json did not parse as JSON (Extra data at line "
        "1 column 12), so its fields were not checked (status 200)"
    ]


@pytest.mark.parametrize(
    ("body", "content_type", "says"),
    [
        (b"\xff\xfe\x00", "application/json", "(not UTF-8, UTF-16 or UTF-32 text)"),
        # Valid JSON past Python's own limits is not said to have failed to parse.
        (b"[" * 100_000, "application/json", "went past what Hermetic reads (nesting depth"),
        (b"1" * 5000, "application/json", "went past what Hermetic reads (nesting depth"),
        # A Content-Type that is not a plain media type is not repeated.
        (b"x", "application/<b>+json", "response labelled JSON did not parse"),
    ],
)
def test_the_warning_says_why_in_words_of_its_own(
    tmp_path: Path, body: bytes, content_type: str, says: str
) -> None:
    _, model = spec_of(tmp_path, {"/a": get("a", answering(STRING))})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, body, content_type=content_type)
    (warning,) = responses.results()[0].warnings
    assert says in warning and "<b>" not in warning
    assert ("did not parse" in warning) != ("went past" in warning)


def test_a_large_body_that_does_not_parse_makes_a_short_warning(tmp_path: Path) -> None:
    _, model = spec_of(tmp_path, {"/a": get("a", answering(STRING))})
    responses = ResponseCheck(model, "http://svc")
    observed(responses, b"{" + SECRET.encode() * 50_000)
    (warning,) = responses.results()[0].warnings
    assert len(warning) < 200 and SECRET not in warning


def test_bodies_that_do_not_parse_are_named_for_so_many_statuses(tmp_path: Path) -> None:
    _, model = spec_of(tmp_path, {"/a": get("a", answering(STRING, status="default"))})
    responses = ResponseCheck(model, "http://svc")
    for status in range(400, 400 + MAX_FIELDS + 5):
        observed(responses, b"nope", status=status)
    assert len(responses.results()[0].warnings) == MAX_FIELDS


@pytest.mark.parametrize("cut", ["read in part", "past the bound, chunked", "past the bound"])
def test_a_body_hermetic_did_not_read_whole_is_not_called_invalid(tmp_path: Path, cut: str) -> None:
    import httpx

    from hermetic.execute.plugin import _Recording
    from hermetic.net import origin_of
    from hermetic.redact import MAX_BODY_CHARS

    _, model = spec_of(tmp_path, {"/a": get("a", answering(obj({"a": STRING})))})
    responses = ResponseCheck(model, "http://svc")
    recording = _Recording({origin_of("http://svc")}, responses=responses)
    request = httpx.Request("GET", "http://svc/a")
    recording.on_request(request)
    big = b'{"a": "' + b"x" * MAX_BODY_CHARS + b'"}'  # valid JSON, longer than Hermetic reads
    content: Any = {
        "read in part": iter([b'{"a": ', b'"x"}']),
        "past the bound, chunked": iter([big[:100], big[100:]]),
        "past the bound": big,  # announced with a Content-Length
    }[cut]
    response = httpx.Response(
        200, headers={"content-type": "application/json"}, content=content, request=request
    )
    recording.on_response(response)
    if cut == "read in part":
        next(response.iter_raw())  # the test reads the first chunk and stops
        response.close()
    else:
        response.read()
    (result,) = responses.results()
    assert result.status == "skipped" and result.warnings == []


# --- through a run --------------------------------------------------------------------------


TOKEN = "tok_runcredential123"
LATE = "tok_learnedlater456"


class _Service(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        if self.path.endswith("/token"):  # a token the run learns only after the leak
            body = json.dumps({"access_token": LATE}).encode()
        elif self.path.endswith("/echo"):
            body = json.dumps({TOKEN: 1, LATE: 2}).encode()
        elif self.path.endswith("/login"):  # labelled JSON, as Swagger Petstore's loginUser is
            body = f"Logged in user session: {TOKEN}".encode()
        else:
            body = json.dumps({"id": "1", "password": SECRET, "nickname": "n"}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def leaky() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/api"
    finally:
        server.shutdown()
        server.server_close()


def run_once(tmp_path: Path, target: str, *extra: str, spec: bool = True) -> tuple[int, RunRecord]:
    schema = obj({"id": STRING, "password": {"type": "string", "writeOnly": True}})
    spec_path, _ = spec_of(tmp_path, {"/me": get("me", answering(schema))})
    suite = tmp_path / "suite"
    suite.mkdir(exist_ok=True)
    (suite / "test_me.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.operation('me')\n"
        "def test_me(hermetic_client):\n"
        "    assert hermetic_client.get('me').status_code == 200\n"
    )
    history = tmp_path / "history"
    command = [
        "run", str(suite), "--target", target, "--service", "svc", "--no-auth",
        "--history-dir", str(history), "--no-service-checks", *extra,
    ]  # fmt: skip
    if spec:
        command += ["--spec", str(spec_path)]
    result = runner.invoke(app, command)
    store = FileRunStore(history)
    return result.exit_code, store.get("svc", store.list("svc")[0].run_id)


def test_a_run_with_the_spec_adds_a_result_of_its_own_and_fails_on_a_leak(
    tmp_path: Path, leaky: str
) -> None:
    code, record = run_once(tmp_path, leaky)
    assert code == 1
    functional, security = record.results
    assert (functional.status, functional.warnings) == ("passed", [])
    assert security.test_id == PREFIX + "me"
    assert security.status == "failed"
    assert failures(security) == ["writeOnly field returned: password (status 200)"]
    assert unlisted(security) == ["nickname (status 200)"]
    assert SECRET not in security.model_dump_json()
    for report in (render_markdown(record), render_html(record)):
        assert "Warnings" in report and "nickname" in report


@pytest.mark.parametrize(("extra", "spec"), [(("--no-security",), True), ((), False)])
def test_a_run_without_the_spec_or_without_security_checks_nothing(
    tmp_path: Path, leaky: str, extra: tuple[str, ...], spec: bool
) -> None:
    code, record = run_once(tmp_path, leaky, *extra, spec=spec)
    assert code == 0
    assert [r.test_id.startswith(PREFIX) for r in record.results] == [False]
    assert "## Warnings" not in render_markdown(record)
    assert "<h2>Warnings</h2>" not in render_html(record)


def test_a_run_reports_a_body_labelled_json_that_does_not_parse_without_failing(
    tmp_path: Path, leaky: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    spec_path, _ = spec_of(tmp_path, {"/login": get("login", answering(STRING))})
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_login.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.operation('login')\n"
        "def test_login(hermetic_client):\n"
        "    assert hermetic_client.get('login').status_code == 200\n"
    )
    monkeypatch.setenv("CHECK_TOKEN", TOKEN)
    history = tmp_path / "history"
    result = runner.invoke(
        app,
        [
            "run", str(suite), "--target", leaky, "--service", "svc", "--spec", str(spec_path),
            "--auth", "bearer=CHECK_TOKEN", "--history-dir", str(history), "--no-service-checks",
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output  # a warning changes no count and no exit code
    store = FileRunStore(history)
    (summary,) = store.list("svc")
    assert (summary.passed, summary.failed, summary.errors, summary.skipped) == (1, 0, 0, 1)
    record = store.get("svc", summary.run_id)
    functional, check_result = record.results
    assert (functional.status, functional.warnings) == ("passed", [])
    assert check_result.status == "skipped"
    (warning,) = check_result.warnings
    assert warning.startswith("response labelled application/json did not parse as JSON")
    assert TOKEN not in check_result.model_dump_json()
    for report in (render_markdown(record), render_html(record)):
        assert "did not parse as JSON" in report


def test_a_result_written_before_warnings_still_loads() -> None:
    old: dict[str, Any] = {
        "test_id": "t",
        "operation_id": None,
        "status": "passed",
        "duration_ms": 1.0,
        "message": None,
        "exchanges": [],
        "curl": None,
    }
    assert TestResult.model_validate(old).warnings == []


def test_a_credential_the_run_knows_is_masked_when_it_comes_back_as_a_name(
    tmp_path: Path, leaky: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    paths = {
        "/echo": get("echo", answering(obj({"id": STRING}))),
        "/token": get("token", answering({"type": "object"})),
    }
    spec_path, _ = spec_of(tmp_path, paths)
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_echo.py").write_text(
        "import pytest\n\n"
        "@pytest.mark.operation('echo')\n"
        "def test_echo(hermetic_client):\n"
        "    hermetic_client.get('echo')\n\n"
        "def test_later(hermetic_client):\n"
        "    hermetic_client.get('token')\n"
    )
    monkeypatch.setenv("CHECK_TOKEN", TOKEN)
    history = tmp_path / "history"
    result = runner.invoke(
        app,
        [
            "run", str(suite), "--target", leaky, "--service", "svc", "--spec", str(spec_path),
            "--auth", "bearer=CHECK_TOKEN", "--history-dir", str(history),
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    store = FileRunStore(history)
    record = store.get("svc", store.list("svc")[0].run_id)
    (echo,) = [r for r in record.results if r.test_id == PREFIX + "echo"]
    assert len(echo.warnings) == 2
    assert TOKEN not in echo.model_dump_json() and LATE not in echo.model_dump_json()


def test_the_check_does_not_hide_the_auth_notice() -> None:
    refused = Exchange(
        method="GET",
        url="http://svc/a",
        request_headers={},
        request_body=None,
        status_code=401,
        response_headers={},
        response_body=None,
        duration_ms=1.0,
    )

    def failed(test_id: str, exchanges: list[Exchange]) -> TestResult:
        return TestResult(
            test_id=test_id,
            operation_id=None,
            status="failed",
            duration_ms=1.0,
            message=None,
            exchanges=exchanges,
            curl=None,
        )

    record = RunRecord(
        run_id="r",
        started_at="s",
        finished_at="f",
        target="t",
        spec_hash=None,
        doc_hashes={},
        prompt_version=None,
        tool_version="0",
        results=[
            failed("a", [refused]),
            failed("b", [refused]),
            failed(PREFIX + "x", []),
            failed(PREFIX + "y", []),
        ],
        unauthenticated=True,
    )
    notice = auth_notice(record)
    assert notice is not None and notice.startswith("2 of 2 failures were refused")
