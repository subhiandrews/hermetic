"""The conservative check behind the `schema` cause: certain violations only, no value shown."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hermetic.execute import conforms
from hermetic.execute.conforms import body_violation
from hermetic.ingest import ingest
from hermetic.ingest.models import Operation
from hermetic.redact import NESTED_BODY, REDACTED
from hermetic.security.response import MAX_DEPTH, MAX_NODES, json_media_types


def first(schema: Any, value: Any) -> str | None:
    return conforms._walk(value, schema, "", 0, conforms._Budget())


OBJECT = {"type": "object", "required": ["a"], "properties": {"a": {"type": "string"}}}


@pytest.mark.parametrize(
    ("schema", "value", "said"),
    [
        (OBJECT, {}, '"a" is missing'),
        (OBJECT, {"a": 1}, '"a" is not a string'),
        (OBJECT, [], "the body is not an object"),
        ({"type": "array"}, {}, "the body is not an array"),
        ({"type": "string"}, 1, "the body is not a string"),
        ({"type": "number"}, "1", "the body is not a number"),
        ({"type": "number"}, True, "the body is not a number"),
        ({"type": "integer"}, 1.5, "the body is not an integer"),
        ({"type": "integer"}, False, "the body is not an integer"),
        ({"type": "boolean"}, 0, "the body is not a boolean"),
        ({"type": "null"}, 0, "the body is not null"),
        ({"type": "string"}, None, "the body is not a string"),
        ({"type": ["string", "null"]}, 3, "the body is not a string or null"),
        (
            {"type": "string", "enum": ["x", "y"]},
            "z",
            "the body is not one of the values the spec lists",
        ),
        (
            {"type": "integer", "enum": [1, 2]},
            3,
            "the body is not one of the values the spec lists",
        ),
        ({"enum": ["1"]}, 1, "the body is not one of the values the spec lists"),
        ({"enum": [1]}, "1", "the body is not one of the values the spec lists"),
        ({"enum": [None, True, 2]}, 1, "the body is not one of the values the spec lists"),
        ({"type": "array", "items": {"type": "string"}}, ["a", 2], '"[]" is not a string'),
        (
            {"properties": {"list": {"type": "array", "items": OBJECT}}},
            {"list": [{"a": "x"}, {}]},
            '"list[].a" is missing',
        ),
        (
            {"properties": {"b": {"properties": {"c": {"type": "integer"}}}}},
            {"b": {"c": "no"}},
            '"b.c" is not an integer',
        ),
        # A name that does not look like an identifier is not shown.
        (
            {"required": ["bad name"], "properties": {"bad name": {}}},
            {},
            '"(a name not shown)" is missing',
        ),
        # `nullable` adds null to the type
        ({"type": "string", "nullable": True}, 1, "the body is not a string or null"),
    ],
)
def test_a_certain_violation_is_said_in_names_and_fixed_words(
    schema: Any, value: Any, said: str
) -> None:
    assert first(schema, value) == said


@pytest.mark.parametrize(
    ("schema", "value"),
    [
        (OBJECT, {"a": "x"}),
        (OBJECT, {"a": "x", "extra": 1}),  # an unlisted field is never a violation
        ({"type": "integer"}, 1.0),  # a number with no fraction is an integer
        ({"type": "number"}, 3),
        ({"type": "string", "nullable": True}, None),
        ({"type": ["string", "null"]}, None),
        ({"type": "string", "enum": ["x"]}, "x"),
        ({"enum": [1, 2.5]}, 2.5),
        ({"enum": [1]}, 1.0),
        ({"enum": [{"k": 1}, "x"]}, "x"),
        ({"enum": []}, "x"),
        ({"enum": ["x"]}, True),  # not a plain string or number: not judged
        ({"enum": ["x"]}, {"k": 1}),
        ({"enum": "x"}, "y"),
        # not clear: nothing is said
        ({"allOf": [{"type": "string"}], "type": "object"}, 1),
        ({"oneOf": [{"type": "string"}]}, 1),
        ({"anyOf": [{"type": "string"}]}, 1),
        ({"not": {"type": "string"}}, "x"),
        ({"properties": {"a": {"oneOf": [{"type": "string"}]}}}, {"a": 1}),
        (True, 1),
        (False, 1),
        ({"properties": {"a": False}}, {"a": 1}),
        ({"$ref": "#/components/schemas/Loop"}, 1),
        ({"type": "file"}, 1),
        ({"type": ["string", "weird"]}, 1),
        ({"type": []}, 1),
        ({"type": 3}, 1),
        ({"type": "object", "additionalProperties": {"type": "string"}}, {"k": 1}),
        ({"type": "object", "patternProperties": {"^x": {"type": "string"}}}, {"xk": 1}),
        # only the object's own keywords apply to an object, and `required` only to objects
        ({"required": ["a"]}, [1]),
        ({"required": "a", "properties": {"a": {}}}, {}),
        ({"required": [1], "properties": "no"}, {}),
        ({"required": ["a"], "properties": {"a": {"writeOnly": True}}}, {}),
        ({"type": "array", "items": [{"type": "string"}]}, [1]),
        ({"type": "array", "items": True}, [1]),
        ({"properties": {"a": {"type": "string"}}}, {}),
        # a masked value stands for whatever the field held
        ({"properties": {"token": {"type": "object"}}}, {"token": REDACTED}),
        ({"properties": {"n": {"type": "integer"}}}, {"n": REDACTED}),
        ({"enum": ["a"]}, f"x {REDACTED}"),
    ],
)
def test_where_nothing_is_certain_nothing_is_said(schema: Any, value: Any) -> None:
    assert first(schema, value) is None


def test_deep_values_and_long_arrays_are_bounded() -> None:
    deep: Any = {"type": "string"}
    value: Any = 1
    for _ in range(MAX_DEPTH + 5):
        deep = {"properties": {"k": deep}}
        value = {"k": value}
    assert first(deep, value) is None  # the violation lies past the depth cap
    shallow: Any = {"type": "string"}
    value = 1
    for _ in range(3):
        shallow = {"properties": {"k": shallow}}
        value = {"k": value}
    assert first(shallow, value) == '"k.k.k" is not a string'
    items = {"type": "array", "items": {"type": "string"}}
    long = ["ok"] * MAX_NODES + [1]
    assert first(items, long) is None  # the violation lies past the value cap
    assert first(items, ["ok", 1]) == '"[]" is not a string'


def operation(tmp_path: Path, responses: dict[str, Any]) -> Operation:
    document = {
        "openapi": "3.0.3",
        "info": {"title": "s", "version": "1"},
        "paths": {"/x": {"get": {"operationId": "getX", "responses": responses}}},
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(document))
    (found,) = ingest(path).operations
    return found


def declared(*media: str, schema: Any = OBJECT) -> dict[str, Any]:
    return {"404": {"description": "d", "content": {m: {"schema": schema} for m in media}}}


JSON = "application/json"


def test_a_body_that_breaks_the_declared_schema_is_a_violation(tmp_path: Path) -> None:
    op = operation(tmp_path, declared(JSON))
    assert body_violation(op, 404, "application/json; charset=utf-8", "{}") == '"a" is missing'
    assert body_violation(op, 404, "application/problem+json", "{}") == '"a" is missing'
    assert body_violation(op, 404, JSON, '{"a": "x"}') is None
    assert body_violation(op, 404, JSON, "[]") == "the body is not an object"


def test_a_body_without_a_content_type_is_read_as_json(tmp_path: Path) -> None:
    op = operation(tmp_path, declared(JSON))
    assert body_violation(op, 404, "", "{}") == '"a" is missing'


def test_json_under_another_media_type_is_not_judged(tmp_path: Path) -> None:
    op = operation(tmp_path, declared(JSON))
    assert body_violation(op, 404, "text/plain", "{}") is None


def test_a_body_that_is_not_json_where_only_json_is_declared(tmp_path: Path) -> None:
    op = operation(tmp_path, declared(JSON))
    said = "the body is not JSON, though the spec declares only JSON for it"
    assert body_violation(op, 404, "text/plain", "not found") == said
    assert body_violation(op, 404, JSON, "<html>") == said
    bom = chr(0xFEFF)
    for blank in ("", "   ", "\n\t", bom, bom + " "):  # nothing to judge, not "not JSON"
        assert body_violation(op, 404, JSON, blank) is None
    # A leading byte order mark is ignored, as RFC 8259 section 8.1 lets a parser do.
    assert body_violation(op, 404, JSON, bom + "<html>") == said
    assert body_violation(op, 404, JSON, bom + "{}") == body_violation(op, 404, JSON, "{}")
    both = operation(tmp_path, declared(JSON, "text/plain"))
    assert body_violation(both, 404, "text/plain", "not found") is None
    wild = operation(tmp_path, declared("*/*"))
    assert body_violation(wild, 404, "text/plain", "not found") is None


@pytest.mark.parametrize(
    "body",
    [
        None,  # not captured, or empty
        NESTED_BODY,
        "<12 bytes of binary data>",
        '{"a": 1, ... [truncated, 70000 characters]',
        '{"a": "' + "x" * 20 + "... [truncated, 70000 characters]",
    ],
)
def test_a_body_that_was_not_recorded_whole_is_not_judged(tmp_path: Path, body: str | None) -> None:
    op = operation(tmp_path, declared(JSON))
    assert body_violation(op, 404, JSON, body) is None


def test_without_a_json_schema_for_the_status_nothing_is_judged(tmp_path: Path) -> None:
    op = operation(
        tmp_path,
        {
            "200": {"description": "d"},
            "404": {"description": "d", "content": {"text/plain": {"schema": {"type": "string"}}}},
            "400": {"description": "d", "content": {JSON: {"schema": {}}}},
        },
    )
    for status in (200, 404, 400, 500):
        assert body_violation(op, status, JSON, "{}") is None
        assert body_violation(op, status, "text/html", "oops") is None


def test_several_json_schemas_for_a_status_are_not_judged(tmp_path: Path) -> None:
    op = operation(tmp_path, declared(JSON, "application/vnd.x+json"))
    assert body_violation(op, 404, JSON, "{}") is None


def test_a_body_nested_past_what_python_parses_is_not_called_invalid(tmp_path: Path) -> None:
    op = operation(tmp_path, declared(JSON))
    deep = "[" * 100_000 + "]" * 100_000
    assert body_violation(op, 404, JSON, deep) is None


@pytest.mark.parametrize("kind", [{}, [], [{}], [[]], [{}, "object"]])
def test_an_unhashable_or_unknown_type_is_not_understood_and_does_not_crash(kind: Any) -> None:
    assert conforms._types({"type": kind}) is None
    assert first({"type": kind, "required": ["a"]}, {}) is None


def test_a_node_with_a_type_it_does_not_understand_says_nothing_of_its_required() -> None:
    assert first({"type": "foo", "required": ["a"]}, {}) is None
    assert first({"required": ["a"]}, {}) == '"a" is missing'  # no type at all: as before


def test_items_past_prefix_items_are_not_judged() -> None:
    schema = {"type": "array", "prefixItems": [{"type": "integer"}], "items": {"type": "string"}}
    assert first(schema, [1, "a"]) is None
    assert first(schema, [1, 2]) is None
    plain = {"type": "array", "items": {"type": "string"}}
    assert first(plain, ["a", 1]) == '"[]" is not a string'


def test_a_required_property_that_may_be_write_only_through_a_keyword_is_not_missing() -> None:
    password = {"allOf": [{"writeOnly": True, "type": "string"}]}
    schema = {"required": ["password"], "properties": {"password": password}}
    assert first(schema, {}) is None
    assert first({"required": ["p"], "properties": {"p": {"type": "string"}}}, {}) == (
        '"p" is missing'
    )


@pytest.mark.parametrize(
    "keyword",
    [
        {"if": {}},
        {"then": {}},
        {"else": {}},
        {"contains": {"type": "string"}},
        {"unevaluatedItems": False},
        {"unevaluatedProperties": False},
        {"dependentRequired": {"a": ["b"]}},
        {"dependentSchemas": {"a": {}}},
        {"dependencies": {"a": ["b"]}},
        {"$ref": "#/components/schemas/Loop"},
        {"$dynamicRef": "#node"},
    ],
)
def test_a_node_with_a_keyword_that_is_not_followed_says_nothing(keyword: Any) -> None:
    schema = {"type": "object", "required": ["a"], **keyword}
    assert first(schema, {}) is None
    assert first({"properties": {"p": {"type": "string", **keyword}}}, {"p": 1}) is None


def test_two_media_types_that_may_be_json_are_not_judged_even_if_one_has_no_schema(
    tmp_path: Path,
) -> None:
    both = operation(
        tmp_path,
        {
            "404": {
                "description": "d",
                "content": {JSON: {"schema": OBJECT}, "application/problem+json": {}},
            }
        },
    )
    assert body_violation(both, 404, "application/problem+json", "{}") is None
    assert body_violation(both, 404, JSON, "{}") is None
    one = operation(tmp_path, declared(JSON))
    assert body_violation(one, 404, JSON, "{}") == '"a" is missing'
    assert json_media_types(one, 500) == []
    assert json_media_types(one, 404) == [JSON]


def test_no_raw_byte_order_mark_is_left_in_the_source() -> None:
    root = Path(__file__).parents[2]
    for folder in ("src", "tests"):
        for path in (root / folder).rglob("*.py"):
            assert chr(0xFEFF) not in path.read_text(encoding="utf-8"), path


def test_an_integer_past_pythons_limit_is_valid_json_and_not_called_invalid(
    tmp_path: Path,
) -> None:
    op = operation(tmp_path, declared(JSON))
    assert body_violation(op, 404, JSON, '{"a": ' + "9" * 5000 + "}") is None
    assert body_violation(op, 404, JSON, '{"a": ') == (
        "the body is not JSON, though the spec declares only JSON for it"
    )
