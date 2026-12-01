"""A change to a design document rewrites the tests of the operations it names."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from hermetic.diffing import load_manifest, plan_changes
from hermetic.diffing.docs import DocsIndex, _path_pattern
from hermetic.diffing.manifest import Manifest, ManifestEntry, file_name_for, save_manifest
from hermetic.generate import OperationFailure, generate_suite
from hermetic.generate.suite import MANIFEST_NAME
from hermetic.ingest import ServiceModel, ingest
from hermetic.ingest.models import DocFile
from tests.fakes import FakeAuthor

SPEC = Path(__file__).parent.parent / "fixtures" / "petstore" / "openapi.json"


def model_with(tmp_path: Path, docs: dict[str, str] | None = None) -> ServiceModel:
    folder = tmp_path / "docs"
    if docs is not None:
        folder.mkdir(exist_ok=True)
        for old in folder.iterdir():
            old.unlink()
        for name, text in docs.items():
            (folder / name).write_text(text)
    return ingest(SPEC, folder if docs is not None else None)


def doc(path: str, text: str) -> DocFile:
    return DocFile(path=path, kind="markdown", sha256=path + text, text=text)


def ids(model: ServiceModel) -> list[str]:
    return [op.operation_id for op in model.operations]


# --- which documents bear on which operation ----------------------------------------------


def test_a_document_bears_on_the_operations_it_names_by_id_or_path(tmp_path: Path) -> None:
    ops = model_with(tmp_path).operations
    none = DocsIndex(ops, [])
    index = DocsIndex(
        ops,
        [
            doc("by_id.md", "Call `getPetById` with care."),
            doc("by_path.md", "GET /pet/123 returns a pet; /pet/{petId} is the template."),
        ],
    )
    # getPetById is named by both documents, and the path one also reaches the other operations
    # on /pet/{petId}; an operation neither names has the hash of having no documents.
    assert index.hash_for("getPetById") != index.hash_for("deletePet")
    assert index.hash_for("deletePet") != none.hash_for("deletePet")
    assert index.hash_for("findPetsByTags") == none.hash_for("findPetsByTags")
    assert index.hash_for("getPetById") == index.hash_for("getPetById")  # stable


def test_an_id_must_be_a_whole_word(tmp_path: Path) -> None:
    ops = model_with(tmp_path).operations
    none = DocsIndex(ops, [])
    named = DocsIndex(ops, [doc("x.md", "getPetById and other words")])
    assert named.hash_for("getPetById") != none.hash_for("getPetById")
    assert named.hash_for("addPet") == none.hash_for("addPet")  # not named, and not general
    inside = DocsIndex(ops, [doc("x.md", "getPetByIdentity, or xgetPetById, or getPetById_2")])
    assert inside.hash_for("getPetById") != none.hash_for("getPetById")  # general: names nobody


def test_a_document_that_names_no_operation_bears_on_all_of_them(tmp_path: Path) -> None:
    ops = model_with(tmp_path).operations
    none = DocsIndex(ops, [])
    general = DocsIndex(ops, [doc("arch.md", "Everything runs on a single node.")])
    assert none.present is False and general.present is True
    assert all(general.hash_for(op.operation_id) != none.hash_for(op.operation_id) for op in ops)


def test_the_root_path_names_nothing_and_a_path_parameter_stands_for_one_segment(
    tmp_path: Path,
) -> None:
    ops = model_with(tmp_path).operations
    index = DocsIndex(ops, [doc("a.md", "See / and the home page, plus /pet/9/uploadImage.")])
    bare = DocsIndex(ops, [])
    assert index.hash_for("uploadFile") != bare.hash_for("uploadFile")  # /pet/{petId}/uploadImage
    # /pet/9/uploadImage names that path, not /pet/{petId} or /pet that it begins with
    assert index.hash_for("getPetById") == bare.hash_for("getPetById")
    assert index.hash_for("addPet") == bare.hash_for("addPet")
    trailing = DocsIndex(ops, [doc("b.md", "Read it with GET /pet/123/ (trailing slash).")])
    assert trailing.hash_for("getPetById") != bare.hash_for("getPetById")


def test_an_operation_with_no_id_and_the_root_path_matches_nothing_by_accident(
    tmp_path: Path,
) -> None:
    odd = model_with(tmp_path).operations[0].model_copy(update={"operation_id": "", "path": "/"})
    index = DocsIndex([odd], [doc("a.md", "anything at all")])
    # it is named by nothing, so the one document is general and bears on it
    assert index.hash_for("") != DocsIndex([odd], []).hash_for("")


# --- the plan --------------------------------------------------------------------------------


def entry_for(op_id: str, docs_hash: str | None, fragment_hash: str, version: str = "1") -> Any:
    return ManifestEntry(
        operation_id=op_id,
        test_file=file_name_for(op_id),
        fragment_hash=fragment_hash,
        fragment="{}",
        prompt_version=version,
        reason="r",
        docs_hash=docs_hash,
    )


def written_with(model: ServiceModel) -> Manifest:
    index = DocsIndex(model.operations, model.docs)
    return Manifest(
        entries={
            op.operation_id: entry_for(
                op.operation_id,
                index.hash_for(op.operation_id) if index.present else None,
                op.fragment_hash,
            )
            for op in model.operations
        }
    )


def test_only_the_operations_a_changed_document_names_are_rewritten(tmp_path: Path) -> None:
    before = model_with(tmp_path, {"pets.md": "Use getPetById to read a pet.", "a.md": "addPet"})
    manifest = written_with(before)
    after = model_with(tmp_path, {"pets.md": "Use getPetById, now cached.", "a.md": "addPet"})
    plan = plan_changes(after, manifest, "1")
    assert [m.operation.operation_id for m in plan.modified] == ["getPetById"]
    assert plan.modified[0].reason == "the design docs it relies on changed"
    assert len(plan.unchanged) == len(after.operations) - 1


def test_a_changed_general_document_rewrites_every_operation(tmp_path: Path) -> None:
    manifest = written_with(model_with(tmp_path, {"arch.md": "A single node."}))
    after = model_with(tmp_path, {"arch.md": "Three nodes now."})
    plan = plan_changes(after, manifest, "1")
    assert sorted(m.operation.operation_id for m in plan.modified) == sorted(ids(after))


def test_a_document_that_appears_or_goes_changes_what_it_bears_on(tmp_path: Path) -> None:
    manifest = written_with(model_with(tmp_path, {"a.md": "addPet"}))
    added = model_with(tmp_path, {"a.md": "addPet", "b.md": "deletePet is soft now."})
    assert [m.operation.operation_id for m in plan_changes(added, manifest, "1").modified] == [
        "deletePet"
    ]
    gone = model_with(tmp_path, {"a.md": "addPet"})
    assert [
        m.operation.operation_id for m in plan_changes(gone, written_with(added), "1").modified
    ] == ["deletePet"]


def test_nothing_is_compared_without_documents_or_without_a_record(tmp_path: Path) -> None:
    with_docs = model_with(tmp_path, {"arch.md": "A single node."})
    manifest = written_with(with_docs)
    without = model_with(tmp_path)  # this run was given no documents
    assert plan_changes(without, manifest, "1").modified == []
    legacy = Manifest(
        entries={
            op.operation_id: entry_for(op.operation_id, None, op.fragment_hash)
            for op in with_docs.operations
        }
    )  # written before the field existed
    assert plan_changes(with_docs, legacy, "1").modified == []


def test_the_other_reasons_still_come_first(tmp_path: Path) -> None:
    model = model_with(tmp_path, {"arch.md": "A single node."})
    newer = plan_changes(model, written_with(model), "2")  # a new prompt version
    assert {m.reason.split(" (")[0] for m in newer.modified} == {"the generation prompt changed"}


# --- through generate_suite ----------------------------------------------------------------------


def test_a_changed_document_rewrites_only_what_it_names_and_the_hash_is_kept(
    tmp_path: Path,
) -> None:
    suite = tmp_path / "suite"
    first = model_with(tmp_path, {"pets.md": "Use getPetById to read a pet.", "a.md": "addPet"})
    generate_suite(first, FakeAuthor(), suite)
    entries = load_manifest(suite / MANIFEST_NAME).entries
    assert all(e.docs_hash is not None for e in entries.values())

    author = FakeAuthor()
    second = model_with(tmp_path, {"pets.md": "Use getPetById, cached now.", "a.md": "addPet"})
    changes = generate_suite(second, author, suite)
    assert [r.operation.operation_id for r in author.requests] == ["getPetById"]
    assert [c.reason.split(":")[0] for c in changes] == ["the design docs it relies on changed"]
    assert generate_suite(second, FakeAuthor(), suite) == []  # nothing is stale now


def test_a_run_without_documents_rewrites_nothing_and_keeps_the_record(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    generate_suite(model_with(tmp_path, {"arch.md": "A single node."}), FakeAuthor(), suite)
    kept = load_manifest(suite / MANIFEST_NAME).entries
    author = FakeAuthor()
    assert generate_suite(model_with(tmp_path), author, suite) == []
    assert author.requests == []
    assert load_manifest(suite / MANIFEST_NAME).entries == kept


def test_a_manifest_from_before_the_field_is_filled_in_and_not_rewritten(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    model = model_with(tmp_path, {"arch.md": "A single node."})
    generate_suite(model, FakeAuthor(), suite)
    path = suite / MANIFEST_NAME
    old = json.loads(path.read_text())
    for entry in old["entries"].values():
        del entry["docs_hash"]  # as an older Hermetic wrote it
    path.write_text(json.dumps(old))
    author = FakeAuthor()
    assert generate_suite(model, author, suite) == [] and author.requests == []
    assert all(e.docs_hash for e in load_manifest(path).entries.values())
    changed = model_with(tmp_path, {"arch.md": "Three nodes."})
    assert len(generate_suite(changed, FakeAuthor(), suite)) == len(model.operations)


def test_an_operation_whose_docs_rewrite_failed_is_tried_again_next_run(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    generate_suite(model_with(tmp_path, {"a.md": "getPetById"}), FakeAuthor(), suite)
    changed = model_with(tmp_path, {"a.md": "getPetById changed"})
    broken = FakeAuthor()
    broken.fail_on = "getPetById"
    failures: list[OperationFailure] = []
    generate_suite(changed, broken, suite, failures=failures)
    assert [f.operation_id for f in failures] == ["getPetById"]
    retry = FakeAuthor()
    generate_suite(changed, retry, suite)
    assert [r.operation.operation_id for r in retry.requests] == ["getPetById"]


def test_a_manifest_with_the_new_field_still_loads_and_saves(tmp_path: Path) -> None:
    path = tmp_path / ".hermetic" / "manifest.json"
    save_manifest(path, Manifest(entries={"a": entry_for("a", "abc123", "h")}))
    assert load_manifest(path).entries["a"].docs_hash == "abc123"


# --- the review ---------------------------------------------------------------------------


def test_a_path_inside_a_url_is_a_mention(tmp_path: Path) -> None:
    ops = model_with(tmp_path).operations
    bare = DocsIndex(ops, [])
    url = DocsIndex(ops, [doc("a.md", "Fetch https://pets.example.com/api/pet/9 for one pet.")])
    assert url.hash_for("getPetById") != bare.hash_for("getPetById")
    assert url.hash_for("findPetsByTags") == bare.hash_for("findPetsByTags")  # not named


def test_a_longer_segment_is_not_a_mention_but_the_end_of_a_sentence_is(tmp_path: Path) -> None:
    ops = model_with(tmp_path).operations
    bare = DocsIndex(ops, [])
    for text in ("See /pet-store for the shop.", "Download /pet.json today.", "The /pet.v2 route."):
        longer = DocsIndex(ops, [doc("a.md", text)])
        assert longer.hash_for("addPet") != bare.hash_for("addPet")  # general: names no operation
        assert longer.hash_for("findPetsByTags") != bare.hash_for("findPetsByTags")
    for text in ("Create one with POST /pet.", "POST /pet, then read it.", "(see /pet)", "/pet:"):
        names = DocsIndex(ops, [doc("a.md", text)])
        assert names.hash_for("addPet") != bare.hash_for("addPet")
        assert names.hash_for("findPetsByTags") == bare.hash_for("findPetsByTags")  # not general


def test_a_path_with_adjacent_parameters_cannot_make_a_search_backtrack(tmp_path: Path) -> None:
    pattern = _path_pattern("/files/{a}{b}{c}{d}/{name}.{ext}")
    assert pattern is not None
    assert pattern.pattern.count("{1,200}") == 2  # one bounded wildcard per parameterised segment
    run = "x" * 50_000 + "/y"  # the shape that made adjacent quantifiers backtrack
    assert pattern.search("/files/" + run) is None
    assert pattern.search("see /files/ab-cd/report.pdf here") is not None
    ops = model_with(tmp_path).operations
    odd = ops[0].model_copy(update={"path": "/{a}{b}{c}{d}{e}{f}"})
    DocsIndex([odd], [doc("big.md", "x" * 200_000 + "/y")])  # finishes: nothing nests


def test_each_operations_patterns_are_built_once_whatever_the_number_of_documents(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ops = model_with(tmp_path).operations
    built: list[str] = []
    real = _path_pattern

    def counting(path: str) -> Any:
        built.append(path)
        return real(path)

    monkeypatch.setattr("hermetic.diffing.docs._path_pattern", counting)
    DocsIndex(ops, [doc(f"{n}.md", f"document {n}") for n in range(5)])
    assert len(built) == len(ops)


def test_a_test_written_without_documents_goes_stale_when_one_is_added(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    plain = model_with(tmp_path)
    generate_suite(plain, FakeAuthor(), suite)
    empty = DocsIndex(plain.operations, []).hash_for("getPetById")
    assert {e.docs_hash for e in load_manifest(suite / MANIFEST_NAME).entries.values()} == {empty}

    named = model_with(tmp_path, {"one.md": "getPetById now caches."})
    author = FakeAuthor()
    generate_suite(named, author, suite)
    assert [r.operation.operation_id for r in author.requests] == ["getPetById"]

    general = model_with(
        tmp_path, {"arch.md": "A single node.", "one.md": "getPetById now caches."}
    )
    author = FakeAuthor()
    generate_suite(general, author, suite)
    assert len(author.requests) == len(general.operations)  # a general document: all of them
    assert generate_suite(general, FakeAuthor(), suite) == []


def test_a_document_that_names_one_operation_does_not_rewrite_the_others(tmp_path: Path) -> None:
    """The rule is a heuristic and this is its limit: the agent reads every document for every
    operation, but a document that names an operation is taken to be about that one."""
    suite = tmp_path / "suite"
    before = model_with(tmp_path, {"mixed.md": "addPet is limited. Anyone may call deletePet."})
    generate_suite(before, FakeAuthor(), suite)
    after = model_with(tmp_path, {"mixed.md": "addPet is limited. Only admins may call deletePet."})
    author = FakeAuthor()
    generate_suite(after, author, suite)
    assert sorted(r.operation.operation_id for r in author.requests) == ["addPet", "deletePet"]
    # an operation the document does not name (findPetsByTags) is not rewritten, though the
    # agent was given the document when it wrote that test
