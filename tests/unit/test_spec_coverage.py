"""What a run covered of the spec, read from its recorded exchanges."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hermetic.contract.coverage import MAX_UNCOVERED, Axis, axis_problem, percent
from hermetic.coverage.spec import _axis, _properties, spec_coverage
from hermetic.history import Exchange, TestResult
from hermetic.ingest import ServiceModel, ingest
from tests.factories import make_result

BASE = "http://svc/api"


def _spec(
    tmp_path: Path, paths: dict[str, Any], schemes: dict[str, Any] | None = None
) -> ServiceModel:
    document: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {"title": "svc", "version": "1"},
        "paths": paths,
    }
    if schemes:
        document["components"] = {"securitySchemes": schemes}
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(document))
    return ingest(path)


def _codes(*codes: str) -> dict[str, Any]:
    return {code: {"description": "d"} for code in codes}


def _ex(
    method: str,
    url: str,
    status: int | None = 200,
    *,
    headers: dict[str, str] | None = None,
    body: str | None = None,
    complete: bool = True,
    anonymous: bool = False,
) -> Exchange:
    return Exchange(
        method=method,
        url=url,
        request_headers=headers or {},
        request_body=body,
        request_body_complete=complete,
        anonymous=anonymous,
        status_code=status,
        response_headers={},
        response_body=None,
        duration_ms=1.0,
    )


def _run(*exchanges: Exchange) -> list[TestResult]:
    return [make_result("passed", exchanges=list(exchanges))]


def _model(tmp_path: Path) -> ServiceModel:
    pet = {
        "type": "object",
        "properties": {"name": {"type": "string"}, "tag": {"type": "string"}},
    }
    return _spec(
        tmp_path,
        {
            "/pets": {
                "get": {
                    "operationId": "listPets",
                    "parameters": [
                        {"name": "limit", "in": "query", "schema": {"type": "integer"}},
                        {"name": "offset", "in": "query", "schema": {"type": "integer"}},
                        {"name": "X-Trace", "in": "header", "schema": {"type": "string"}},
                        {"name": "Accept", "in": "header", "schema": {"type": "string"}},
                        {"name": "sid", "in": "cookie", "schema": {"type": "string"}},
                        {"name": "lang", "in": "cookie", "schema": {"type": "string"}},
                    ],
                    "security": [{"key": []}],
                    "responses": _codes("200", "4XX", "default"),
                },
                "post": {
                    "operationId": "addPet",
                    "requestBody": {"content": {"application/json": {"schema": pet}}},
                    "responses": _codes("201", "400"),
                },
            },
            "/pets/{petId}": {
                "get": {
                    "operationId": "getPet",
                    "parameters": [{"name": "petId", "in": "path", "required": True, "schema": {}}],
                    "security": [{"key": []}, {"basic": [], "key": []}],
                    "responses": _codes("200", "404"),
                },
                "put": {
                    "operationId": "putPet",
                    "parameters": [{"name": "petId", "in": "path", "required": True, "schema": {}}],
                    "requestBody": {
                        "content": {
                            "application/json": {
                                "schema": {
                                    "allOf": [
                                        pet,
                                        {"properties": {"age": {}}},
                                        {"type": "object"},
                                    ]
                                }
                            }
                        }
                    },
                    "responses": _codes("200"),
                },
            },
            "/upload": {
                "post": {
                    "operationId": "upload",
                    "requestBody": {"content": {"text/plain": {"schema": {"type": "string"}}}},
                    "responses": _codes("200"),
                }
            },
        },
        {
            "key": {"type": "apiKey", "in": "header", "name": "K"},
            "basic": {"type": "http", "scheme": "basic"},
        },
    )


def test_nothing_run_covers_nothing(tmp_path: Path) -> None:
    coverage = spec_coverage(_model(tmp_path), [], BASE)
    assert coverage.operations.covered == 0
    assert coverage.operations.total == 5
    assert coverage.operations.uncovered[0] == "GET /pets"
    assert coverage.responses.total == 3 + 2 + 2 + 1 + 1
    assert coverage.parameters.total == 5 + 2  # the ignored Accept header is not counted
    assert coverage.parameters.covered == 0
    assert coverage.security == Axis(covered=0, total=2, uncovered=["basic", "key"])
    assert coverage.undocumented == []
    assert percent(coverage.operations) == 0.0


def test_an_operation_is_covered_by_an_answered_request_to_the_target(tmp_path: Path) -> None:
    results = _run(
        _ex("get", f"{BASE}/pets/7"),
        _ex("GET", f"{BASE}/pets", None),  # no answer: shows nothing
        _ex("GET", "http://mock/api/pets"),  # another host: a mock, not the target
        _ex("GET", f"{BASE}/unknown"),  # not in the spec
        _ex("GET", "http://other:80@svc/api/pets/9"),  # user information is not the host
        _ex("GET", "/not-absolute"),
    )
    coverage = spec_coverage(_model(tmp_path), results, "http://u:p@SVC/api")
    assert coverage.operations.covered == 1
    assert "GET /pets" in coverage.operations.uncovered
    assert "GET /pets/{petId}" not in coverage.operations.uncovered


def test_documented_responses_match_by_code_range_and_default(tmp_path: Path) -> None:
    results = _run(
        _ex("GET", f"{BASE}/pets", 200),
        _ex("GET", f"{BASE}/pets", 429),  # 4XX
        _ex("GET", f"{BASE}/pets", 503),  # default
        _ex("GET", f"{BASE}/pets/1", 404),
        _ex("GET", f"{BASE}/pets/1", 418),  # not declared
        _ex("GET", f"{BASE}/pets/1", 418),  # and not listed twice
    )
    coverage = spec_coverage(_model(tmp_path), results, BASE)
    assert coverage.responses.covered == 4
    assert "GET /pets/{petId} -> 200" in coverage.responses.uncovered
    assert "GET /pets -> 4XX" not in coverage.responses.uncovered
    assert coverage.undocumented == ["GET /pets/{petId} -> 418"]


def test_undocumented_statuses_are_capped(tmp_path: Path) -> None:
    results = _run(*[_ex("GET", f"{BASE}/pets/1", 400 + n) for n in range(60) if n not in (4,)])
    coverage = spec_coverage(_model(tmp_path), results, BASE)
    assert len(coverage.undocumented) == MAX_UNCOVERED
    assert coverage.undocumented_omitted == 59 - MAX_UNCOVERED


def test_parameters_are_covered_where_a_request_sent_them(tmp_path: Path) -> None:
    results = _run(
        _ex(
            "GET",
            f"{BASE}/pets?limit=&other=1",
            headers={"x-trace": "1", "Cookie": "sid=abc; theme=dark", "Accept": "*/*"},
        ),
        _ex("GET", f"{BASE}/pets/3", headers={"Cookie": "{bad"}),
    )
    coverage = spec_coverage(_model(tmp_path), results, BASE)
    by = coverage.parameters_by_location
    assert set(by) == {"path", "query", "header", "cookie"}
    assert (by["query"].covered, by["query"].total) == (1, 2)
    assert by["query"].uncovered == ["GET /pets query offset"]
    assert (by["header"].covered, by["header"].total) == (1, 1)
    assert (by["cookie"].covered, by["cookie"].total) == (1, 2)
    assert by["cookie"].uncovered == ["GET /pets cookie lang"]
    assert (by["path"].covered, by["path"].total) == (
        1,
        2,
    )  # the operation PUT /pets/{petId} was not sent
    assert coverage.parameters.covered == 4
    assert coverage.parameters.total == 7


def test_a_location_the_spec_does_not_use_is_not_reported(tmp_path: Path) -> None:
    model = _spec(tmp_path, {"/a": {"get": {"responses": _codes("200")}}})
    coverage = spec_coverage(model, [], BASE)
    assert coverage.parameters == Axis(covered=0, total=0)
    assert coverage.parameters_by_location == {}
    assert percent(coverage.parameters) is None


def test_body_fields_are_covered_by_the_keys_of_complete_json_bodies(tmp_path: Path) -> None:
    results = _run(
        _ex("POST", f"{BASE}/pets", 201, body='{"name": "rex", "extra": 1}'),
        _ex("POST", f"{BASE}/pets", 201, body="not json"),
        _ex("POST", f"{BASE}/pets", 201, body="[1]"),
        _ex("POST", f"{BASE}/pets", 201),  # no body at all
        _ex("PUT", f"{BASE}/pets/1", body='{"age": 3}'),
        _ex("POST", f"{BASE}/pets", 201, body="[" * 100_000),  # too deep to parse: no fields
    )
    coverage = spec_coverage(_model(tmp_path), results, BASE)
    assert coverage.body_fields.total == 2 + 3  # a text/plain body has no fields to count
    assert coverage.body_fields.covered == 2
    assert coverage.body_fields.unknown == 0
    assert coverage.body_fields.uncovered == [
        "POST /pets: tag",
        "PUT /pets/{petId}: name",
        "PUT /pets/{petId}: tag",
    ]


def test_a_body_the_record_only_describes_leaves_its_fields_unknown_not_covered(
    tmp_path: Path,
) -> None:
    results = _run(
        _ex("POST", f"{BASE}/pets", 201, body='{"name": "rex"}'),
        _ex("POST", f"{BASE}/pets", 201, body="<binary 12 bytes>", complete=False),
        _ex("PUT", f"{BASE}/pets/1", body="<binary>", complete=False),
    )
    coverage = spec_coverage(_model(tmp_path), results, BASE)
    assert coverage.body_fields.covered == 1  # name, seen whole
    assert coverage.body_fields.unknown == 1 + 3  # POST tag, and all three of PUT
    assert coverage.body_fields.uncovered == []
    assert coverage.body_fields.total == 5


def test_a_body_not_shown_on_an_unanswered_request_leaves_nothing_unknown(
    tmp_path: Path,
) -> None:
    results = _run(_ex("POST", f"{BASE}/pets", None, body="<binary>", complete=False))
    coverage = spec_coverage(_model(tmp_path), results, BASE)
    assert coverage.body_fields.unknown == 0
    assert coverage.body_fields.covered == 0


def test_a_scheme_is_probed_when_an_anonymous_request_reached_an_operation_needing_it(
    tmp_path: Path,
) -> None:
    results = _run(
        _ex("GET", f"{BASE}/pets/1", 401, anonymous=True),
        _ex("GET", f"{BASE}/pets", 200),  # with the run's credential: not a probe
    )
    coverage = spec_coverage(_model(tmp_path), results, BASE)
    assert coverage.security == Axis(covered=2, total=2)  # key and basic are both named by getPet


def test_a_scheme_reached_only_with_a_credential_is_not_probed(tmp_path: Path) -> None:
    results = _run(_ex("GET", f"{BASE}/pets", 200), _ex("GET", f"{BASE}/pets", 401, anonymous=True))
    coverage = spec_coverage(_model(tmp_path), results, BASE)
    assert coverage.security.covered == 1
    assert coverage.security.uncovered == ["basic"]


def test_an_axis_lists_a_capped_number_of_uncovered_items(tmp_path: Path) -> None:
    paths = {f"/p{n}": {"get": {"responses": _codes("200")}} for n in range(MAX_UNCOVERED + 7)}
    coverage = spec_coverage(_spec(tmp_path, paths), [], BASE)
    assert len(coverage.operations.uncovered) == MAX_UNCOVERED
    assert coverage.operations.uncovered_omitted == 7
    assert coverage.operations.total == MAX_UNCOVERED + 7


def test_percent_rounds_to_one_decimal() -> None:
    assert percent(Axis(covered=1, total=3)) == 33.3
    assert percent(Axis(covered=3, total=3)) == 100.0


def test_properties_ignore_what_is_not_a_schema_object() -> None:
    assert list(_properties({"allOf": [True, {"properties": {"a": {}}}], "properties": []})) == [
        "a"
    ]


def test_a_cookie_the_standard_library_refuses_is_skipped(tmp_path: Path) -> None:
    results = _run(_ex("GET", f"{BASE}/pets", headers={"Cookie": "sid=1; a(b=1"}))
    coverage = spec_coverage(_model(tmp_path), results, BASE)
    assert coverage.operations.covered == 1
    assert coverage.parameters_by_location["cookie"].uncovered == ["GET /pets cookie lang"]


def test_percent_is_clamped_for_a_stored_axis_that_is_out_of_range() -> None:
    assert percent(Axis(covered=5, total=2)) == 100.0
    assert percent(Axis(covered=-5, total=2)) == 0.0
    assert percent(Axis(covered=1, total=-2)) is None  # as the dashboard shows it: no figure
    assert percent(Axis(covered=10**400, total=1)) == 100.0  # too large for a float to divide
    assert percent(Axis(covered=-(10**400), total=1)) == 0.0
    assert percent(Axis(covered=0, total=0)) is None


def test_the_axes_the_cli_makes_always_hold_together() -> None:
    flags = [(False, False), (True, False), (False, True)]  # uncovered, covered, unknown
    for size in (0, 1, 2, 3, MAX_UNCOVERED + 3):
        for pattern in range(3 ** min(size, 6)):
            items = [(f"i{n}", *flags[(pattern // 3 ** (n % 6)) % 3]) for n in range(size)]
            axis = _axis(items)
            assert axis_problem(axis) is None
            assert axis.covered + axis.unknown + len(axis.uncovered) + axis.uncovered_omitted == (
                axis.total
            )
