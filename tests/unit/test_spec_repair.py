"""A generated spec's harmless slips are read past and said; every other problem is listed."""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from hermetic.ingest import IngestError, ingest
from hermetic.ingest.repair import repair


def swagger(**changes: Any) -> dict[str, Any]:
    """A small Swagger 2.0 document, as a Go service's annotations would publish it."""
    spec: dict[str, Any] = {
        "swagger": "2.0",
        "info": {"title": "Podinfo API", "version": "2.0"},
        "host": "",
        "basePath": "/",
        "paths": {
            "/version": {
                "get": {"responses": {"200": {"description": "OK", "schema": {"type": "object"}}}}
            },
            "/panic": {"get": {"summary": "crashes the process", "responses": {}}},
            "/artifact": {
                "get": {
                    "produces": ["application/gzip"],
                    "responses": {"200": {"description": "OK", "schema": {"type": "file"}}},
                }
            },
        },
    }
    return spec | changes


def write(tmp_path: Path, spec: dict[str, Any]) -> Path:
    path = tmp_path / "swagger.json"
    path.write_text(json.dumps(spec))
    return path


def test_a_spec_with_the_three_slips_is_read_and_each_reading_is_said(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger="hermetic.ingest"):
        model = ingest(write(tmp_path, swagger()))
    assert [op.operation_id for op in model.operations] == [
        "get_version",
        "get_panic",
        "get_artifact",
    ]
    assert model.servers == []  # the empty host named no server
    panic, artifact = model.operations[1], model.operations[2]
    assert [(r.status, r.description) for r in panic.responses] == [("default", "not documented")]
    # a download: binary, the way 3.0 writes what 2.0 calls `file`
    assert artifact.responses[0].content == {
        "application/gzip": {"type": "string", "format": "binary"}
    }
    assert caplog.messages == [
        "spec: the empty `host` is read as no host",
        "spec: 1 operation(s) list no response (GET /panic): each is read as having one "
        "undocumented response",
    ]


def test_a_spec_without_slips_is_left_alone_and_nothing_is_said() -> None:
    spec = swagger(host="api.example")
    spec["paths"]["/panic"]["get"]["responses"] = {"200": {"description": "OK"}}
    spec["paths"]["/artifact"]["get"]["responses"]["200"]["schema"] = {"type": "string"}
    before = json.dumps(spec)
    assert repair(spec) == [] and json.dumps(spec) == before


def test_an_openapi_3_operation_with_no_responses_is_read_the_same_way(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "svc", "version": "1"},
        "host": "",  # not a 3.x field, so not this module's to remove
        "paths": {"/a": {"get": {"operationId": "a", "responses": {}}}},
    }
    notes = repair(spec)
    assert notes == [
        "1 operation(s) list no response (GET /a): each is read as having one undocumented response"
    ]
    assert spec["host"] == ""
    del spec["host"]
    assert ingest(write(tmp_path, spec)).operations[0].responses[0].status == "default"


def test_many_undocumented_operations_are_counted_and_a_few_are_named() -> None:
    paths: dict[str, Any] = {
        f"/p{n}": {"get": {"responses": {}}, "post": {"responses": {}}} for n in range(4)
    }
    (note,) = repair({"openapi": "3.0.3", "paths": paths})
    assert note.startswith(
        "8 operation(s) list no response (GET /p0, POST /p0, GET /p1, POST /p1, GET /p2 and 3 more)"
    )


def test_a_shared_response_that_is_a_file_is_read_as_binary_too() -> None:
    spec = swagger(responses={"Download": {"description": "a file", "schema": {"type": "file"}}})
    repair(spec)
    assert spec["responses"]["Download"]["schema"] == {"type": "string", "format": "binary"}


@pytest.mark.parametrize(
    "spec",
    [
        {"swagger": "2.0", "paths": ["not", "a", "mapping"]},
        {"swagger": "2.0", "paths": {"/a": "not an item", "/b": {"get": "not an operation"}}},
        {"swagger": "2.0", "paths": {"/a": {"get": {"responses": ["not", "a", "mapping"]}}}},
        {"swagger": "2.0", "paths": {"/a": {"get": {"responses": {"200": "not a response"}}}}},
        {"swagger": "2.0", "responses": "not a mapping", "host": 5},
        {"openapi": "3.0.3"},
    ],
)
def test_a_document_of_any_shape_is_looked_at_before_it_is_trusted(spec: dict[str, Any]) -> None:
    before = json.dumps(spec)
    assert repair(spec) == [] and json.dumps(spec) == before  # left for the validator to refuse


def test_what_a_note_quotes_from_the_spec_is_made_safe_for_a_terminal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    spec = swagger()
    spec["paths"]["/pa\x1b[2Jnic"] = {"get": {"responses": {}}}
    with caplog.at_level(logging.WARNING, logger="hermetic.ingest"):
        ingest(write(tmp_path, spec))
    assert "GET /pa\\x1b[2Jnic" in caplog.messages[1] and "\x1b" not in caplog.messages[1]


# --- every problem at once ---


def test_every_problem_of_a_spec_is_listed_with_where_it_is(tmp_path: Path) -> None:
    spec = swagger(schemes=["ftp"])
    del spec["info"]["title"]
    spec["paths"]["/version"]["get"]["responses"]["200"]["description"] = 5
    with pytest.raises(IngestError) as raised:
        ingest(write(tmp_path, spec))
    lines = str(raised.value).splitlines()
    assert lines[0] == "invalid OpenAPI document, 3 problems:"
    assert "- $.info: 'title' is a required property" in lines
    assert "- $.schemes[0]: 'ftp' is not one of ['http', 'https', 'ws', 'wss']" in lines
    assert any(line.startswith("- $.paths['/version'].get.responses['200']: ") for line in lines)


def test_what_a_problem_quotes_from_the_spec_is_made_safe_for_a_terminal(tmp_path: Path) -> None:
    # the place of a problem is built from the spec's own keys
    spec = swagger()
    spec["paths"]["/a\x1b[2Jb"] = {"get": {"responses": {"200": {"description": 5}}}}
    with pytest.raises(IngestError) as raised:
        ingest(write(tmp_path, spec))
    assert "/a\\x1b[2Jb" in str(raised.value) and "\x1b" not in str(raised.value)


def test_one_problem_is_one_line(tmp_path: Path) -> None:
    spec = swagger()
    del spec["info"]["title"]
    with pytest.raises(IngestError) as raised:
        ingest(write(tmp_path, spec))
    assert str(raised.value) == "invalid OpenAPI document: $.info: 'title' is a required property"


def test_a_spec_with_very_many_problems_lists_the_first_of_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.ingest.openapi.MAX_SPEC_PROBLEMS", 2)
    spec = swagger(schemes=["ftp"], consumes="not a list")
    del spec["info"]["title"]
    with pytest.raises(IngestError) as raised:
        ingest(write(tmp_path, spec))
    lines = str(raised.value).splitlines()
    assert lines[0] == "invalid OpenAPI document, the first 2 problems:" and len(lines) == 3


def test_a_long_problem_is_cut(tmp_path: Path) -> None:
    spec = swagger(schemes=["x" * 5000])
    with pytest.raises(IngestError) as raised:
        ingest(write(tmp_path, spec))
    assert len(str(raised.value)) < 400
