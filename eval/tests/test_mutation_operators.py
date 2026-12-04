"""The response operators and the choice of mutants."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from eval.mutation.operators import (
    ALL_500,
    OPERATORS,
    Mutant,
    MutationError,
    Observed,
    plan_mutants,
)
from eval.tests.upstream import SPEC
from hermetic.ingest import ingest
from hermetic.ingest.models import Operation, ServiceModel

ITEM = json.dumps({"id": 1, "name": "widget", "tags": ["a"]}).encode()


@pytest.fixture(scope="module")
def model(tmp_path_factory: pytest.TempPathFactory) -> ServiceModel:
    path: Path = tmp_path_factory.mktemp("spec") / "openapi.yml"
    path.write_text(SPEC, encoding="utf-8")
    return ingest(path)


def op(model: ServiceModel, operation_id: str) -> Operation:
    return next(o for o in model.operations if o.operation_id == operation_id)


def ok(body: bytes = ITEM, status: int = 200, content_type: str = "application/json") -> Observed:
    return Observed(status, content_type, body)


def test_flip_status_documented_and_undocumented(model: ServiceModel) -> None:
    flip = OPERATORS["flip_status"]
    statuses = [p["status"] for p in flip.candidates(op(model, "getItem"))]
    assert statuses == [
        404,
        418,
    ]  # a documented one that is not the usual 200, then an undocumented
    assert not flip.applicable(None, ok(), {"status": 200})
    assert flip.applicable(None, ok(), {"status": 404})
    changed = flip.apply(None, ok(), {"status": 404})
    assert (changed.status, changed.body) == (404, ITEM)


def test_drop_field_removes_a_required_field(model: ServiceModel) -> None:
    drop = OPERATORS["drop_field"]
    assert drop.candidates(op(model, "getItem")) == [{"field": "id"}, {"field": "name"}]
    assert drop.candidates(op(model, "listItems")) == [{"field": "id"}, {"field": "name"}]
    changed = drop.apply(None, ok(), {"field": "name"})
    assert json.loads(changed.body) == {"id": 1, "tags": ["a"]}
    listed = ok(json.dumps([{"id": 1, "name": "a"}, {"id": 2, "name": "b"}]).encode())
    assert json.loads(drop.apply(None, listed, {"field": "id"}).body) == [
        {"name": "a"},
        {"id": 2, "name": "b"},
    ]


@pytest.mark.parametrize(
    "seen",
    [
        ok(status=404),  # not a success
        ok(b"not json"),
        ok(b"[]"),  # no first element
        ok(json.dumps({"id": 1}).encode()),  # the field is absent
        ok(content_type="text/plain"),
    ],
)
def test_drop_field_not_applicable(seen: Observed) -> None:
    assert not OPERATORS["drop_field"].applicable(None, seen, {"field": "name"})


def test_retype_field_changes_the_json_type() -> None:
    retype = OPERATORS["retype_field"]
    body = json.dumps({"s": "x", "n": 3, "b": True, "l": [1], "o": {}, "z": None}).encode()
    for field, expected in [
        ("s", 12345),
        ("n", "3"),
        ("b", "true"),
        ("l", {}),
        ("o", []),
        ("z", 0),
    ]:
        changed = json.loads(retype.apply(None, ok(body), {"field": field}).body)
        assert changed[field] == expected
    assert retype.applicable(None, ok(body), {"field": "s"})
    assert not retype.applicable(None, ok(body), {"field": "missing"})


def test_remove_auth_check_needs_a_protected_operation_and_a_refusal(model: ServiceModel) -> None:
    remove = OPERATORS["remove_auth_check"]
    secure, items = op(model, "getSecure"), op(model, "listItems")
    assert remove.candidates(secure) == [{"status": 200}]
    assert remove.candidates(items) == []  # not protected
    refusal = ok(b'{"detail":"no"}', status=401)
    assert remove.applicable(secure, refusal, {"status": 200})
    assert remove.applicable(secure, ok(b"", status=403), {"status": 200})
    assert not remove.applicable(secure, ok(), {"status": 200})  # the service did not refuse
    assert not remove.applicable(items, refusal, {"status": 200})
    changed = remove.apply(secure, refusal, {"status": 200})
    assert changed.status == 200
    assert json.loads(changed.body) == {"ok": True}  # a body that fits the documented schema


def test_server_error_only_on_a_success() -> None:
    error = OPERATORS["server_error"]
    assert error.applicable(None, ok(status=201), {})
    assert not error.applicable(None, ok(status=404), {})
    assert error.apply(None, ok(), {}).status == 500


def test_empty_body_only_on_a_success_with_a_body() -> None:
    empty = OPERATORS["empty_body"]
    assert empty.applicable(None, ok(), {})
    assert not empty.applicable(None, ok(b""), {})
    assert not empty.applicable(None, ok(status=500), {})
    changed = empty.apply(None, ok(), {})
    assert (changed.status, changed.body, changed.content_type) == (200, b"", None)


def test_wrong_content_type_only_on_json_success() -> None:
    wrong = OPERATORS["wrong_content_type"]
    assert wrong.applicable(None, ok(content_type="application/json; charset=utf-8"), {})
    assert wrong.applicable(None, ok(content_type="application/problem+json"), {})
    assert not wrong.applicable(None, ok(content_type="text/plain"), {})
    assert not wrong.applicable(None, ok(status=404), {})
    assert wrong.apply(None, ok(), {}).content_type == "text/plain"


def test_all_500_changes_everything() -> None:
    every = OPERATORS[ALL_500]
    assert every.applicable(None, ok(status=404), {})
    assert every.apply(None, ok(status=404), {}).status == 500


def test_plan_is_seeded_capped_and_sorted(model: ServiceModel) -> None:
    first = plan_mutants(model, seed=1, per_operation=2, max_mutants=100)
    assert first == plan_mutants(model, seed=1, per_operation=2, max_mutants=100)
    assert [m.id for m in first] == sorted(m.id for m in first)
    assert len({m.id for m in first}) == len(first)
    for operation in model.operations:
        assert sum(m.operation_id == operation.operation_id for m in first) <= 2
    assert all(m.operator != ALL_500 for m in first)
    assert len(plan_mutants(model, seed=1, per_operation=2, max_mutants=3)) == 3
    others = {
        tuple(m.id for m in plan_mutants(model, seed=s, per_operation=1, max_mutants=100))
        for s in range(8)
    }
    assert len(others) > 1  # the seed changes the choice


def test_plan_takes_operators_in_turn(model: ServiceModel) -> None:
    planned = plan_mutants(model, seed=0, per_operation=4, max_mutants=100)
    operators = {m.operator for m in planned if m.operation_id == "getItem"}
    assert len(operators) == 4  # not four drop_field fields


def test_plan_refuses_a_cap_below_one(model: ServiceModel) -> None:
    with pytest.raises(MutationError):
        plan_mutants(model, seed=0, per_operation=0, max_mutants=5)


@pytest.mark.parametrize(
    "raw",
    [
        "x",
        {"operator": "flip_status"},
        {"id": "a", "operator": "nope", "operation_id": "x"},
        {"id": "a", "operator": "flip_status", "operation_id": None},  # only all_500 is global
        {"id": "a", "operator": ALL_500, "operation_id": "x"},
        {"id": "a", "operator": "flip_status", "operation_id": 3},
        {"id": "a", "operator": "flip_status", "operation_id": "x", "params": []},
    ],
)
def test_mutant_from_json_rejects_malformed(raw: object) -> None:
    with pytest.raises(MutationError):
        Mutant.from_json(raw)


def test_mutant_round_trips() -> None:
    mutant = Mutant("getItem:flip_status:ab", "getItem", "flip_status", {"status": 404})
    assert Mutant.from_json(mutant.to_json()) == mutant


@pytest.mark.parametrize(
    ("operator", "params"),
    [
        ("flip_status", {}),
        ("flip_status", {"status": "404"}),
        ("flip_status", {"status": True}),
        ("flip_status", {"status": 99}),
        ("remove_auth_check", {"status": 404}),
        ("drop_field", {}),
        ("retype_field", {"field": 3}),
    ],
)
def test_mutant_params_are_checked_against_the_operator(
    operator: str, params: dict[str, object]
) -> None:
    raw = {"id": "x", "operation_id": "getItem", "operator": operator, "params": params}
    with pytest.raises(MutationError):
        Mutant.from_json(raw)
