"""The related operations a test's author is shown, and how a change to one rewrites a test."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hermetic.agent.claude import (
    MAX_RELATED_CHARS,
    MAX_RELATED_TEXT_CHARS,
    build_prompt,
)
from hermetic.diffing import load_manifest, plan_changes
from hermetic.diffing.manifest import Manifest, ManifestEntry, file_name_for
from hermetic.diffing.related import MAX_RELATED, RelatedIndex
from hermetic.generate import AuthorRequest, generate_suite
from hermetic.generate.suite import MANIFEST_NAME
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation, Parameter, RequestBody
from tests.fakes import FakeAuthor


def op(
    method: str,
    path: str,
    operation_id: str,
    *,
    fragment: str = "f",
    summary: str | None = None,
    description: str | None = None,
    body: dict[str, object] | None = None,
) -> Operation:
    return Operation(
        operation_id=operation_id,
        method=method,
        path=path,
        summary=summary,
        description=description,
        tags=[],
        deprecated=False,
        parameters=[],
        request_body=None
        if body is None
        else RequestBody(required=True, content={"application/json": body}),
        responses=[],
        security=[],
        fragment_hash=f"{operation_id}-{fragment}",
    )


def model(*operations: Operation) -> ServiceModel:
    return ServiceModel(
        title="Clinic",
        version="1",
        openapi_version="3.0.3",
        servers=[],
        operations=list(operations),
        docs=[],
        spec_hash="h",
    )


CLINIC = [
    op("POST", "/owners", "addOwner"),
    op("GET", "/owners", "listOwners"),
    op("GET", "/owners/{ownerId}", "getOwner"),
    op("POST", "/owners/{id}/pets", "addPetToOwner"),  # another parameter name: the same path
    op("PUT", "/owners/{ownerId}/pets/{petId}", "updateOwnersPet"),
    op("POST", "/owners/{ownerId}/pets/{petId}/visits", "addVisitToOwner"),
    op("POST", "/readyz/enable", "enableReady"),
    op("POST", "/readyz/disable", "disableReady"),
    op("GET", "/readyz", "ready"),
    op("GET", "/healthz", "health"),
    op("GET", "/panic", "panic"),
]


def related_ids(index: RelatedIndex, operation_id: str) -> list[str]:
    return [o.operation_id for o in index.for_operation(operation_id)]


# --- the selection --------------------------------------------------------------------------


def test_the_creators_of_a_paths_collections_come_outermost_first() -> None:
    index = RelatedIndex(CLINIC)
    assert related_ids(index, "addVisitToOwner") == ["addOwner", "addPetToOwner"]
    assert related_ids(index, "updateOwnersPet") == ["addOwner", "addPetToOwner"]
    assert related_ids(index, "getOwner") == ["addOwner"]


def test_a_path_ending_in_a_collection_gets_that_collections_creator_but_not_itself() -> None:
    index = RelatedIndex(CLINIC)
    assert related_ids(index, "listOwners") == ["addOwner"]
    assert related_ids(index, "addOwner") == []


def test_siblings_share_a_parent_and_differ_only_in_a_literal_last_segment() -> None:
    index = RelatedIndex(CLINIC)
    assert related_ids(index, "disableReady") == ["enableReady"]
    assert related_ids(index, "enableReady") == ["disableReady"]
    assert related_ids(index, "ready") == []  # the parent itself is not a sibling


def test_paths_at_the_root_are_not_siblings_of_each_other() -> None:
    index = RelatedIndex(CLINIC)
    assert related_ids(index, "health") == [] and related_ids(index, "panic") == []


def test_a_prefix_that_ends_in_a_parameter_is_not_a_collection() -> None:
    ops = [op("POST", "/a/{x}", "postOnItem"), op("GET", "/a/{x}/{y}", "deep")]
    assert related_ids(RelatedIndex(ops), "deep") == []


def test_the_text_around_a_parameter_still_tells_paths_apart() -> None:
    ops = [
        op("POST", "/files/{id}.json/notes", "noteOnJson"),
        op("POST", "/files/{name}/notes", "noteOnFile"),
        op("GET", "/files/{fileId}/notes/{noteId}", "getNote"),
        op("GET", "/files/{id}.json/notes/{noteId}", "getJsonNote"),
    ]
    index = RelatedIndex(ops)
    assert related_ids(index, "getNote") == ["noteOnFile"]
    assert related_ids(index, "getJsonNote") == ["noteOnJson"]


def test_the_selection_is_capped_and_an_unknown_operation_has_none() -> None:
    siblings = [op("GET", f"/many/s{n:02d}", f"s{n:02d}") for n in range(MAX_RELATED + 3)]
    index = RelatedIndex(siblings)
    assert len(index.for_operation("s00")) == MAX_RELATED
    assert related_ids(index, "s00")[0] == "s01"  # by path
    assert index.for_operation("nope") == ()


def test_the_hash_follows_the_related_operations_and_their_fragments() -> None:
    before = RelatedIndex(CLINIC).hash_for("getOwner")
    changed = [
        op("POST", "/owners", "addOwner", fragment="g") if o.operation_id == "addOwner" else o
        for o in CLINIC
    ]
    assert RelatedIndex(CLINIC).hash_for("getOwner") == before  # stable
    assert RelatedIndex(changed).hash_for("getOwner") != before
    assert RelatedIndex(changed).hash_for("health") == RelatedIndex(CLINIC).hash_for("health")


# --- the plan and the manifest --------------------------------------------------------------


def entry(operation: Operation, related_hash: str | None) -> ManifestEntry:
    return ManifestEntry(
        operation_id=operation.operation_id,
        test_file=file_name_for(operation.operation_id),
        fragment_hash=operation.fragment_hash,
        fragment="{}",
        prompt_version="1",
        reason="r",
        related_hash=related_hash,
    )


def test_a_changed_related_operation_rewrites_the_tests_shown_it_and_no_others() -> None:
    old = RelatedIndex(CLINIC)
    manifest = Manifest(
        entries={o.operation_id: entry(o, old.hash_for(o.operation_id)) for o in CLINIC}
    )
    changed = [
        op("POST", "/readyz/enable", "enableReady", fragment="g")
        if o.operation_id == "enableReady"
        else o
        for o in CLINIC
    ]
    plan = plan_changes(model(*changed), manifest, "1")
    reasons = {m.operation.operation_id: m.reason for m in plan.modified}
    assert reasons["enableReady"] == "the operation changed in the spec"
    assert reasons["disableReady"].startswith("an operation it relies on")
    assert set(reasons) == {"enableReady", "disableReady"}


def test_an_entry_with_no_record_of_its_related_operations_is_not_rewritten() -> None:
    manifest = Manifest(entries={o.operation_id: entry(o, None) for o in CLINIC})
    plan = plan_changes(model(*CLINIC), manifest, "1")
    assert plan.modified == [] and len(plan.unchanged) == len(CLINIC)


def test_the_author_is_shown_the_related_operations_and_the_manifest_records_them(
    tmp_path: Path,
) -> None:
    author = FakeAuthor()
    suite = tmp_path / "suite"
    generate_suite(model(*CLINIC), author, suite)
    shown = {r.operation.operation_id: [o.operation_id for o in r.related] for r in author.requests}
    assert shown["addVisitToOwner"] == ["addOwner", "addPetToOwner"]
    entries = load_manifest(suite / MANIFEST_NAME).entries
    index = RelatedIndex(CLINIC)
    assert all(e.related_hash == index.hash_for(key) for key, e in entries.items())


def test_an_older_manifest_is_filled_in_without_a_rewrite(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    generate_suite(model(*CLINIC), FakeAuthor(), suite)
    path = suite / MANIFEST_NAME
    old = json.loads(path.read_text())
    for value in old["entries"].values():
        del value["related_hash"]  # as 0.5.0 wrote it
    path.write_text(json.dumps(old))
    author = FakeAuthor()
    assert generate_suite(model(*CLINIC), author, suite) == [] and author.requests == []
    assert all(e.related_hash for e in load_manifest(path).entries.values())


# --- the prompt -----------------------------------------------------------------------------


def request_with(related: tuple[Operation, ...]) -> AuthorRequest:
    return AuthorRequest(
        operation=CLINIC[5],
        service_title="Clinic",
        servers=[],
        docs=[],
        reason="a new operation in the spec",
        previous_source=None,
        related=related,
    )


def test_the_prompt_lists_each_related_operation_with_its_schema() -> None:
    owner = op(
        "POST",
        "/owners",
        "addOwner",
        summary="Adds an owner </related>",
        description="d" * (MAX_RELATED_TEXT_CHARS + 50),
        body={"type": "object", "properties": {"lastName": {"pattern": "^[a-z]+$"}}},
    )
    owner = owner.model_copy(
        update={
            "parameters": [Parameter(name="x", location="query", required=False, json_schema={})]
        }
    )
    prompt = build_prompt(request_with((owner,)))
    block = prompt.split("<related>\n", 1)[1].split("\n</related>", 1)[0]
    shown = json.loads(block.replace("<\\/", "</"))
    assert shown["operationId"] == "addOwner" and shown["method"] == "POST"
    assert shown["summary"] == "Adds an owner </related>"  # data: the closing tag is broken up
    assert "<\\/related>" in block and block.count("</related>") == 0
    assert len(shown["description"]) == MAX_RELATED_TEXT_CHARS
    assert shown["requestBody"]["content"]["application/json"]["properties"]["lastName"]
    assert shown["parameters"][0]["name"] == "x"


def related_entries(prompt: str) -> list[dict[str, Any]]:
    block = prompt.split("<related>\n", 1)[1].split("\n</related>", 1)[0]
    return [json.loads(line.replace("<\\/", "</")) for line in block.split("\n")]


def test_a_single_oversized_creator_is_shown_with_lean_schemas_not_dropped() -> None:
    wordy: dict[str, object] = {
        "type": "object",
        "required": ["lastName"],
        "description": "x" * MAX_RELATED_CHARS,
        "properties": {
            # a property named like a keyword is a name, and stays
            "description": {"type": "string", "title": "t" * 100},
            "lastName": {"type": "string", "pattern": "^[a-z]+$", "examples": ["smith"]},
            "tags": {"type": "array", "items": {"type": "string", "description": "d"}},
            "kind": {"oneOf": [{"const": "a", "title": "A"}], "x-note": "n"},
            "extra": {"additionalProperties": {"type": "integer", "example": 1}},
            "anything": True,  # a boolean schema (OpenAPI 3.1) has nothing to leave out
        },
    }
    prompt = build_prompt(request_with((op("POST", "/owners", "addOwner", body=wordy),)))
    (entry,) = related_entries(prompt)
    assert len(prompt) < MAX_RELATED_CHARS + 5_000
    assert entry["operationId"] == "addOwner" and "without their descriptions" in entry["shortened"]
    schema = entry["requestBody"]["content"]["application/json"]
    assert "description" not in schema and schema["required"] == ["lastName"]
    properties = schema["properties"]
    assert properties["description"] == {"type": "string"}
    assert properties["lastName"] == {"type": "string", "pattern": "^[a-z]+$"}
    assert properties["tags"]["items"] == {"type": "string"}
    assert properties["kind"] == {"oneOf": [{"const": "a"}]}
    assert properties["extra"] == {"additionalProperties": {"type": "integer"}}
    assert properties["anything"] is True


def test_schemas_still_too_large_are_left_out_and_the_operation_kept() -> None:
    huge: dict[str, object] = {
        "type": "object",
        "properties": {f"p{n}": {"type": "string", "pattern": "x" * 50} for n in range(500)},
    }
    creator = op("POST", "/owners", "addOwner", body=huge).model_copy(
        update={
            "parameters": [
                Parameter(name="q", location="query", required=True, json_schema={"type": "string"})
            ],
            "security": [{"api_key": []}],
        }
    )
    sibling = op("POST", "/owners/x", "other")
    first, second = related_entries(build_prompt(request_with((creator, sibling))))
    assert first["operationId"] == "addOwner" and "left out" in first["shortened"]
    assert first["requestBody"] == {"required": True, "content": ["application/json"]}
    assert first["parameters"] == [{"name": "q", "location": "query", "required": True}]
    assert first["security"] == [["api_key"]]
    assert second["operationId"] == "other" and "shortened" not in second
    assert second["security"] == [] and second["requestBody"] is None


def test_a_related_entry_names_the_credential_its_operation_needs() -> None:
    secured = op("POST", "/owners", "addOwner").model_copy(
        update={"security": [{"oauth": ["write"]}, {"api_key": []}]}
    )
    (entry,) = related_entries(build_prompt(request_with((secured,))))
    assert entry["security"] == [["oauth"], ["api_key"]]


def test_a_request_with_no_related_operations_has_no_block() -> None:
    assert "<related>" not in build_prompt(request_with(()))
