"""The `schema` cause: a declared status whose body does not match the schema declared for it."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from hermetic.execute.causes import group_causes, label_causes
from hermetic.history import Exchange, FileRunStore, TestResult
from hermetic.ingest import ServiceModel, ingest
from hermetic.report.html_sink import render_html
from hermetic.report.markdown import CAUSE_SHORT, CAUSE_TITLES, cause_line, render_markdown
from hermetic.web.app import STATIC_DIR
from tests.factories import make_record

TARGET = "http://svc"
JSON = {"Content-Type": "application/json"}
MARKER = "zq9marker7x"


def _declared(schema: Any, media: str = "application/json") -> dict[str, Any]:
    return {"description": "d", "content": {media: {"schema": schema}}}


ERRORS = {
    "type": "object",
    "required": ["errors"],
    "properties": {"errors": {"type": "object"}},
}
ITEM = {
    "type": "object",
    "required": ["id"],
    "properties": {
        "id": {"type": "integer"},
        "name": {"type": "integer"},
        "status": {"type": "string", "enum": ["open", "closed"]},
        "a": {
            "type": "object",
            "properties": {
                "b": {
                    "type": "array",
                    "items": {"type": "object", "properties": {"c": {"type": "integer"}}},
                }
            },
        },
        "bad key": {"type": "string"},
    },
}


def spec(tmp_path: Path) -> ServiceModel:
    document = {
        "openapi": "3.0.3",
        "info": {"title": "svc", "version": "1"},
        "components": {
            "securitySchemes": {"key": {"type": "apiKey", "in": "header", "name": "X-Key"}}
        },
        "paths": {
            "/items": {
                "post": {
                    "operationId": "addItem",
                    "responses": {"201": _declared(ITEM), "400": _declared(ERRORS)},
                }
            },
            "/items/{id}": {
                "get": {
                    "operationId": "getItem",
                    "parameters": [
                        {
                            "name": "id",
                            "in": "path",
                            "required": True,
                            "schema": {"type": "integer"},
                        }
                    ],
                    "responses": {
                        "200": _declared(ITEM),
                        "404": _declared(ERRORS),
                        "500": _declared(ERRORS),
                    },
                }
            },
            "/secret": {
                "get": {
                    "operationId": "secret",
                    "security": [{"key": []}],
                    "responses": {"200": _declared(ITEM), "404": _declared(ERRORS)},
                }
            },
            "/page": {
                "get": {
                    "operationId": "page",
                    "responses": {
                        "404": _declared(ERRORS, "text/html"),
                        "200": {"description": "d"},
                    },
                }
            },
        },
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(document))
    return ingest(path)


def ex(
    method: str,
    path: str,
    status: int,
    body: str | None,
    headers: dict[str, str] | None = None,
    *,
    anonymous: bool = False,
) -> Exchange:
    return Exchange(
        method=method,
        url=TARGET + path,
        request_headers={},
        request_body=None,
        status_code=status,
        response_headers=JSON if headers is None else headers,
        response_body=body,
        duration_ms=1.0,
        anonymous=anonymous,
    )


def result(
    status: str, operation: str | None, *exchanges: Exchange, test_id: str = "t.py::t"
) -> TestResult:
    return TestResult.model_validate(
        {
            "test_id": test_id,
            "operation_id": operation,
            "status": status,
            "duration_ms": 1.0,
            "message": None,
            "exchanges": [e.model_dump() for e in exchanges],
            "curl": None,
        }
    )


def label(tmp_path: Path, one: TestResult) -> TestResult:
    (labelled,) = label_causes([one], spec(tmp_path), TARGET)
    return labelled


def test_a_declared_status_with_a_body_that_breaks_its_schema_is_schema(tmp_path: Path) -> None:
    labelled = label(tmp_path, result("failed", "getItem", ex("GET", "/items/1", 404, "{}")))
    assert (labelled.cause, labelled.cause_operation, labelled.cause_status) == (
        "schema",
        "getItem",
        404,
    )
    assert labelled.cause_detail == (
        "getItem answered 404 with a body the spec's 404 schema does not allow: "
        '"errors" is missing'
    )


def test_the_content_type_is_found_whatever_its_case(tmp_path: Path) -> None:
    headers = {"content-type": "application/json; charset=utf-8"}
    labelled = label(
        tmp_path, result("failed", "getItem", ex("GET", "/items/1", 404, "{}", headers))
    )
    assert labelled.cause == "schema"
    plain = {"Content-Type": "text/plain"}
    labelled = label(tmp_path, result("failed", "getItem", ex("GET", "/items/1", 404, "{}", plain)))
    assert labelled.cause == "expectation"  # JSON under another label is not judged


def test_a_body_that_is_not_json_where_only_json_is_declared_is_schema(tmp_path: Path) -> None:
    plain = {"Content-Type": "text/plain"}
    labelled = label(
        tmp_path, result("failed", "getItem", ex("GET", "/items/1", 404, "not found", plain))
    )
    assert labelled.cause == "schema"
    assert labelled.cause_detail == (
        "getItem answered 404 with a body the spec's 404 schema does not allow: "
        "the body is not JSON, though the spec declares only JSON for it"
    )
    # the spec declares HTML for this one, so text is not a break
    html = label(tmp_path, result("failed", "page", ex("GET", "/page", 404, "oops", plain)))
    assert html.cause == "expectation"


@pytest.mark.parametrize(
    "last",
    [
        ex("GET", "/items/1", 404, '{"errors": {}}'),  # conforms
        ex("GET", "/items/1", 404, None),  # not captured, or empty
        ex("GET", "/items/1", 404, '{"errors": ... [truncated, 70000 characters]'),  # cut short
        ex("GET", "/items/1", 200, '{"id": 1}'),
        ex("GET", "/page", 200, "<p>ok</p>", {"Content-Type": "text/html"}),  # no schema declared
    ],
)
def test_a_body_that_conforms_or_cannot_be_judged_stays_expectation(
    tmp_path: Path, last: Exchange
) -> None:
    operation = "page" if last.url.endswith("/page") else "getItem"
    assert label(tmp_path, result("failed", operation, last)).cause == "expectation"


def test_an_error_or_a_skip_is_not_labelled_schema(tmp_path: Path) -> None:
    for status in ("error", "skipped"):
        assert (
            label(tmp_path, result(status, "getItem", ex("GET", "/items/1", 404, "{}"))).cause
            is None
        )


def test_the_order_is_service_test_undocumented_schema_expectation(tmp_path: Path) -> None:
    bad = "{}"
    # service: a 5xx whose body also breaks its schema
    service = result("failed", "getItem", ex("GET", "/items/1", 500, bad))
    assert label(tmp_path, service).cause == "service"
    # test: a refused setup request before the test's own operation, then a broken body
    setup = result(
        "failed",
        "getItem",
        ex("POST", "/items", 400, "{}"),
        ex("GET", "/items/1", 404, bad),
    )
    assert label(tmp_path, setup).cause == "test"
    # undocumented: a status the spec does not declare, with a body
    assert label(tmp_path, result("failed", "getItem", ex("GET", "/items/1", 418, bad))).cause == (
        "undocumented"
    )
    # schema, then expectation
    assert label(tmp_path, result("failed", "getItem", ex("GET", "/items/1", 404, bad))).cause == (
        "schema"
    )
    ok = '{"errors": {}}'
    assert label(tmp_path, result("failed", "getItem", ex("GET", "/items/1", 404, ok))).cause == (
        "expectation"
    )
    # unprotected goes before all of them
    anon = result("failed", "secret", ex("GET", "/secret", 200, bad, anonymous=True))
    assert label(tmp_path, anon).cause == "unprotected"


def _labelled(operation: str, status: int, test_id: str) -> TestResult:
    return result("failed", None, test_id=test_id).model_copy(
        update={"cause": "schema", "cause_operation": operation, "cause_status": status}
    )


def test_schema_groups_by_status_and_reads_in_the_reports_and_the_page() -> None:
    results = [
        *(_labelled(f"op{n % 4}", 404, f"t.py::n{n}") for n in range(7)),
        _labelled("opx", 401, "t.py::u"),
    ]
    groups, omitted = group_causes(results)
    assert omitted == 0
    assert [(g.cause, g.status, g.operations, g.tests) for g in groups] == [
        ("schema", 404, 4, 7),
        ("schema", 401, 1, 1),
    ]
    assert cause_line(groups[0]) == (
        "Body does not match the declared schema: 404 from 4 operations (7 tests)"
    )
    record = make_record(results=results, cause_groups=groups)
    text = render_markdown(record)
    assert (
        "- Body does not match the declared schema: 404 from 4 operations \\(7 tests\\): "
        "t.py::n0, t.py::n1, t.py::n2 and 4 more"
    ) in text
    assert "(failed, body does not match the declared schema)" in text
    page = render_html(record)
    assert "Body does not match the declared schema: 404 from 4 operations (7 tests)" in page
    assert "failed, body does not match the declared schema</span>" in page
    script = STATIC_DIR.joinpath("app.js").read_text()
    assert f'schema: "{CAUSE_TITLES["schema"]}"' in script
    assert f'schema: "{CAUSE_SHORT["schema"]}"' in script


def test_a_record_with_a_schema_cause_is_kept_and_read_back(tmp_path: Path) -> None:
    labelled = label(tmp_path, result("failed", "getItem", ex("GET", "/items/1", 404, "{}")))
    record = make_record(results=[labelled], cause_groups=group_causes([labelled])[0])
    store = FileRunStore(tmp_path / "h")
    store.save(record)
    again = store.get(record.service, record.run_id)
    assert again == record
    assert json.loads(record.model_dump_json())["cause_groups"][0]["cause"] == "schema"


@pytest.mark.parametrize(
    ("operation", "status", "body", "headers"),
    [
        ("addItem", 201, json.dumps({"id": MARKER}), None),  # a value of the wrong type
        ("addItem", 201, json.dumps({"id": 1, "status": MARKER}), None),  # an enum miss
        ("addItem", 201, json.dumps({"id": 1, "name": MARKER}), None),
        ("addItem", 201, json.dumps({f"key {MARKER}": 1}), None),  # a key that is not an identifier
        ("addItem", 201, json.dumps({f"{MARKER}": 1}), None),  # a key that is one
        ("addItem", 201, json.dumps({"id": 1, "bad key": 5, f"x {MARKER}": MARKER}), None),
        ("addItem", 201, json.dumps({"id": 1, "a": {"b": [{"c": MARKER}]}}), None),  # nested
        ("addItem", 201, json.dumps(MARKER), None),  # the body is a string
        ("addItem", 201, json.dumps([MARKER]), None),
        ("addItem", 400, f"{MARKER} is not JSON", {"Content-Type": "text/plain"}),
    ],
)
def test_no_value_reaches_the_cause_the_group_the_report_or_the_page(
    tmp_path: Path, operation: str, status: int, body: str, headers: dict[str, str] | None
) -> None:
    labelled = label(
        tmp_path, result("failed", operation, ex("POST", "/items", status, body, headers))
    )
    assert labelled.cause == "schema"
    groups, _ = group_causes([labelled])
    # What the cause says: its fields, its group, and the summary and detail lines of the
    # reports. (The exchange itself is the recorded answer, which a report shows as recorded.)
    said = [
        labelled.cause_detail,
        labelled.cause_operation,
        labelled.cause_signature,
        str(labelled.cause_status),
        json.dumps([g.model_dump() for g in groups]),
    ]
    record = make_record(results=[labelled], cause_groups=groups)
    markdown = render_markdown(record)
    summary = re.search(r"## Why tests did not pass(.*?)\n## ", markdown, re.S)
    assert summary is not None
    said.append(summary.group(1))
    said += re.findall(r"Likely cause: .*", markdown)
    page = render_html(record)
    said += re.findall(r"<li>.*?</li>|<p>Likely cause: .*?</p>", page)
    assert said and all(MARKER not in str(part) for part in said)
    assert MARKER not in json.dumps(record.model_dump(mode="json", exclude={"results"}))
    assert MARKER not in (labelled.cause_detail or "")
