"""Builders for a small synthetic run history and spec. Nothing is imported from `tests/`, so
the eval tests do not depend on how the main suite is laid out."""

from __future__ import annotations

from typing import Any

from hermetic.history import RunRecord

SPEC = """\
openapi: 3.0.3
info: {title: Pets, version: "1.0"}
paths:
  /pets:
    get:
      operationId: listPets
      responses:
        "200": {description: ok}
        "404": {description: none}
    post:
      operationId: addPet
      requestBody:
        content:
          application/json:
            schema: {type: object, properties: {name: {type: string}}}
      responses:
        "201": {description: created}
  /pets/{id}:
    delete:
      operationId: deletePet
      parameters:
        - {name: id, in: path, required: true, schema: {type: integer}}
      responses:
        "204": {description: gone}
        "404": {description: none}
"""
TARGET = "http://svc"


def exchange(method: str, path: str, status: int | None, body: str | None = None) -> dict[str, Any]:
    return {
        "method": method,
        "url": f"{TARGET}{path}",
        "request_headers": {},
        "request_body": body,
        "status_code": status,
        "response_headers": {},
        "response_body": None,
        "duration_ms": 1.0,
    }


def result(name: str, status: str = "passed", **fields: Any) -> dict[str, Any]:
    return {
        "test_id": f"tests/test_pets.py::{name}",
        "operation_id": None,
        "status": status,
        "duration_ms": 1.0,
        "message": None,
        "exchanges": [],
        "curl": None,
        **fields,
    }


def record(
    service: str = "pets", run_id: str = "20260101T000000Z-aaaaaa", **fields: Any
) -> RunRecord:
    base: dict[str, Any] = {
        "service": service,
        "run_id": run_id,
        "started_at": "2026-01-01T00:00:00+00:00",
        "finished_at": "2026-01-01T00:00:01+00:00",
        "target": TARGET,
        "spec_hash": None,
        "doc_hashes": {},
        "prompt_version": None,
        "tool_version": "0.0.1",
        "results": [],
    }
    return RunRecord.model_validate({**base, **fields})


def standard_results() -> list[dict[str, Any]]:
    """Two passing tests (GET /pets 200, POST /pets 201), one failing that only the failure saw
    (DELETE /pets/1 404), one 500 on a divergence, and one skipped."""
    return [
        result("test_list", exchanges=[exchange("GET", "/pets", 200)]),
        result("test_add", exchanges=[exchange("POST", "/pets", 201, '{"name": "x"}')]),
        result(
            "test_delete_missing",
            "failed",
            operation_id="deletePet",
            message="assert 404 == 204",
            exchanges=[exchange("DELETE", "/pets/1", 404)],
            curl="curl -X DELETE http://svc/pets/1",
            cause="expectation",
            cause_detail="deletePet answered 404",
            cause_operation="deletePet",
            cause_status=404,
        ),
        result(
            "test_add_empty",
            "failed",
            operation_id="addPet",
            message="=cmd|' /C calc'!A0\nsecond line",
            exchanges=[exchange("POST", "/pets", 500, "{}")],
            cause="service",
            cause_operation="addPet",
            cause_status=500,
        ),
        result("test_skip", "skipped"),
    ]
