"""Decide which operations need a new test, a rewritten test, or no test."""

from __future__ import annotations

from dataclasses import dataclass

from hermetic.diffing.docs import DocsIndex
from hermetic.diffing.manifest import Manifest, ManifestEntry
from hermetic.diffing.related import RelatedIndex
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation


@dataclass(frozen=True)
class Modification:
    operation: Operation
    previous: ManifestEntry
    reason: str


@dataclass(frozen=True)
class SuitePlan:
    added: list[Operation]
    modified: list[Modification]
    dropped: list[ManifestEntry]
    unchanged: list[str]  # operation ids whose test is kept as it is


def plan_changes(
    model: ServiceModel,
    manifest: Manifest,
    prompt_version: str,
    *,
    force: bool = False,
    existing_files: frozenset[str] | None = None,
    docs: DocsIndex | None = None,
    related: RelatedIndex | None = None,
) -> SuitePlan:
    """Classify every operation against the manifest, in spec order.

    A test is rewritten when the operation's fragment hash changed (which includes any shared
    schema it uses), when the prompt version changed, when its test file is not among
    `existing_files` (None skips that check), when the design documents that bear on it changed
    (see `DocsIndex`; nothing is compared when this run was given no documents, or the entry has
    no record of them yet), when a related operation its author was shown changed (see
    `RelatedIndex`; not compared for an entry with no record of them yet), or when `force` is set.
    """
    docs = docs if docs is not None else DocsIndex(model.operations, model.docs)
    related = related if related is not None else RelatedIndex(model.operations)
    added: list[Operation] = []
    modified: list[Modification] = []
    unchanged: list[str] = []
    current: set[str] = set()
    for operation in model.operations:
        current.add(operation.operation_id)
        entry = manifest.entries.get(operation.operation_id)
        if entry is None:
            added.append(operation)
        elif entry.fragment_hash != operation.fragment_hash:
            modified.append(Modification(operation, entry, "the operation changed in the spec"))
        elif entry.prompt_version != prompt_version:
            reason = f"the generation prompt changed ({entry.prompt_version!r} -> {prompt_version})"
            modified.append(Modification(operation, entry, reason))
        elif (
            docs.present
            and entry.docs_hash is not None
            and entry.docs_hash != docs.hash_for(operation.operation_id)
        ):
            modified.append(Modification(operation, entry, "the design docs it relies on changed"))
        elif entry.related_hash is not None and entry.related_hash != related.hash_for(
            operation.operation_id
        ):
            reason = "an operation it relies on (a parent's creator or a sibling) changed"
            modified.append(Modification(operation, entry, reason))
        elif existing_files is not None and entry.test_file not in existing_files:
            modified.append(Modification(operation, entry, "its test file was missing"))
        elif force:
            modified.append(Modification(operation, entry, "regeneration was requested"))
        else:
            unchanged.append(operation.operation_id)
    dropped = [
        entry
        for operation_id, entry in sorted(manifest.entries.items())
        if operation_id not in current
    ]
    return SuitePlan(added, modified, dropped, unchanged)
