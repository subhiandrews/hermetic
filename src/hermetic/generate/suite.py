"""Write or update a generated suite from a ServiceModel, touching only what changed."""

from __future__ import annotations

import json
import os
import tempfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, replace
from pathlib import Path

from hermetic import coded_tests, idempotency_checks, input_checks
from hermetic.coded_tests import CodedTestError
from hermetic.contract.record import SuiteChange
from hermetic.diffing import SuitePlan, plan_changes
from hermetic.diffing.docs import DocsIndex
from hermetic.diffing.manifest import (
    MAX_MANIFEST_BYTES,
    Manifest,
    ManifestEntry,
    file_name_for,
    load_manifest,
    manifest_text,
    save_manifest,
)
from hermetic.diffing.related import RelatedIndex
from hermetic.generate.access import AccessFile
from hermetic.generate.author import (
    AuthoredTest,
    AuthorRequest,
    IdentityAccess,
    MockSurface,
    Rejection,
    SuiteAuthor,
    UnreadableReply,
)
from hermetic.generate.validate import MAX_SOURCE_BYTES, SourceRejected, validate_source
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation
from hermetic.security import apply as security_apply
from hermetic.security import pending as security_pending
from hermetic.security import plan as security_plan

MANIFEST_NAME = Path(".hermetic") / "manifest.json"
MAX_CONCURRENT_AUTHORS = 4
# Said by `generate_suite` and by `pending_changes`, which must give the same answer.
ADDED_REASON = "a new operation in the spec"
DROPPED_REASON = "the operation was removed from the spec"


class GenerateError(Exception):
    """The suite could not be generated. Nothing on disk was changed."""


@dataclass(frozen=True)
class OperationFailure:
    """An operation whose test could not be authored or was rejected, and why."""

    operation_id: str
    message: str


def fragment_text(operation: Operation) -> str:
    """The operation as indented JSON, without its hash, to show before/after in a run."""
    payload = operation.model_dump(mode="json", exclude={"fragment_hash"})
    return json.dumps(payload, sort_keys=True, indent=2, ensure_ascii=False)


def _refuse_unknown_operations(model: ServiceModel, access: AccessFile | None) -> None:
    """Stop when the access file names an operation the spec does not have."""
    unknown = (
        sorted(set(access.operations) - {op.operation_id for op in model.operations})
        if access
        else []
    )
    if unknown:  # a typo here would silently record nothing for the operation it meant
        names = ", ".join(ascii(name) for name in unknown[:10])
        raise GenerateError(f"the access file names operations the spec does not have: {names}")


def _refuse_oversize_manifest(
    manifest: Manifest,
    plan: SuitePlan,
    prompt_version: str,
    docs: DocsIndex,
    related: RelatedIndex,
) -> None:
    """Stop when the manifest this plan would write is over its size limit.

    The manifest stores every fragment and cannot be read back above the limit. Measure the one
    a run would write, with the longest note `_reason` allows, so a spec that cannot fit fails
    here, before the paid authoring step, and not after the files are written.
    """
    worst = {op.operation_id: _reason(ADDED_REASON, _WORST_NOTE) for op in plan.added}
    worst.update({m.operation.operation_id: _reason(m.reason, _WORST_NOTE) for m in plan.modified})
    probe = Manifest(entries=_next_entries(manifest, plan, prompt_version, worst, docs, related))
    needed = len(manifest_text(probe).encode("utf-8"))
    if needed > MAX_MANIFEST_BYTES:
        raise GenerateError(
            f"the manifest would need up to {needed} bytes, over its {MAX_MANIFEST_BYTES} byte "
            "limit; split the spec"
        )


def pending_changes(
    model: ServiceModel,
    prompt_version: str,
    suite_dir: Path,
    *,
    access: AccessFile | None = None,
    security: bool = False,
    inputs: bool = False,
    idempotency: bool = False,
) -> list[SuiteChange]:
    """What `generate_suite` would add, rewrite or drop now, without asking an author or writing.

    The same plan, read from the same manifest, so an empty answer means the committed suite is
    the one the spec and the documents call for. It costs no model call. A test's reason is the
    plan's own: the note an author adds to it exists only once the test is written. It refuses
    what `generate_suite` refuses before its first paid call: an `access` file that names an
    operation the spec lacks, and a manifest over its size limit.
    """
    _refuse_unknown_operations(model, access)
    try:
        probes = security_plan(model, suite_dir, enabled=security)
        checks = input_checks.plan(model, suite_dir, enabled=inputs)
        repeats = idempotency_checks.plan(model, suite_dir, enabled=idempotency)
    except CodedTestError as exc:
        raise GenerateError(str(exc)) from exc
    manifest = load_manifest(suite_dir / MANIFEST_NAME)
    docs = DocsIndex(model.operations, model.docs)
    related = RelatedIndex(model.operations)
    plan = plan_changes(
        model,
        manifest,
        prompt_version,
        existing_files=_existing_files(suite_dir),
        docs=docs,
        related=related,
    )
    _refuse_oversize_manifest(manifest, plan, prompt_version, docs, related)
    changes = [
        SuiteChange(
            kind="added",
            test_id=file_name_for(operation.operation_id),
            reason=ADDED_REASON,
        )
        for operation in plan.added
    ]
    changes.extend(
        SuiteChange(
            kind="modified",
            test_id=modification.previous.test_file,
            reason=modification.reason,
            before=modification.previous.fragment,
            after=fragment_text(modification.operation),
        )
        for modification in plan.modified
    )
    changes.extend(
        SuiteChange(
            kind="dropped",
            test_id=entry.test_file,
            reason=DROPPED_REASON,
            before=entry.fragment,
        )
        for entry in plan.dropped
    )
    return [
        *changes,
        *security_pending(probes),
        *coded_tests.pending(checks),
        *coded_tests.pending(repeats),
    ]


def generate_suite(
    model: ServiceModel,
    author: SuiteAuthor,
    suite_dir: Path,
    *,
    force: bool = False,
    mocks: Sequence[MockSurface] = (),
    identities: Sequence[str] = (),
    access: AccessFile | None = None,
    failures: list[OperationFailure] | None = None,
    security: bool = False,
    inputs: bool = False,
    idempotency: bool = False,
) -> list[SuiteChange]:
    """Bring the suite in `suite_dir` in line with the spec and return what changed.

    `mocks` is what the author may tell a test it can switch. `identities` are the other
    identities a test may act as, and `access` says which of them may call each operation. None
    of these is part of an operation's fragment hash, so a change to one rewrites nothing by
    itself: use `force`.

    With `security`, the authentication probes of `hermetic.security` are brought in line with
    the spec as well, after the functional tests, and their changes are returned with theirs.

    With `inputs`, so are the input checks of `hermetic.input_checks`, and with `idempotency` the
    idempotency checks of `hermetic.idempotency_checks`.

    Every new test is authored and validated before any file is written, so an authoring or
    validation failure leaves the suite and the manifest as they were, and the first one in
    spec order is raised. Pass a list as `failures` to keep what was finished instead: every
    call is made, an operation whose test failed is appended to the list and left out (it has no
    manifest entry, or keeps its old one, so the next run tries it again), and the others are
    written. Dropped operations are removed either way. A failure while writing
    (a full disk, say) can leave some files ahead of the manifest; the next run notices and
    rewrites them. The manifest lives in `<suite_dir>/.hermetic/manifest.json`.
    """
    _refuse_unknown_operations(model, access)
    # Decided now, so a conflict stops the run before any paid call. With security off this only
    # lists the probes an earlier run wrote, to drop them: none is left to run.
    try:
        probes = security_plan(model, suite_dir, enabled=security)
        checks = input_checks.plan(model, suite_dir, enabled=inputs)
        repeats = idempotency_checks.plan(model, suite_dir, enabled=idempotency)
    except CodedTestError as exc:
        raise GenerateError(str(exc)) from exc
    manifest_path = suite_dir / MANIFEST_NAME
    manifest = load_manifest(manifest_path)
    docs = DocsIndex(model.operations, model.docs)
    related = RelatedIndex(model.operations)
    plan = plan_changes(
        model,
        manifest,
        author.prompt_version,
        force=force,
        existing_files=_existing_files(suite_dir),
        docs=docs,
        related=related,
    )

    work: list[tuple[Operation, str, str | None]] = []  # operation, reason, previous source
    work.extend((operation, ADDED_REASON, None) for operation in plan.added)
    for modification in plan.modified:
        previous = _read_previous(suite_dir, modification.previous)
        work.append((modification.operation, modification.reason, previous))

    _refuse_oversize_manifest(manifest, plan, author.prompt_version, docs, related)

    def author_one(item: tuple[Operation, str, str | None]) -> tuple[AuthoredTest, str]:
        operation, reason, previous = item
        entry = access.operations.get(operation.operation_id) if access else None
        offer = (
            IdentityAccess(
                names=tuple(identities), allowed=tuple(entry.allow) if entry is not None else None
            )
            if identities
            else None
        )
        request = AuthorRequest(
            operation=operation,
            service_title=model.title,
            servers=model.servers,
            docs=model.docs,
            reason=reason,
            previous_source=previous,
            mocks=tuple(mocks),
            security=operation.required_security(),
            identities=offer,
            related=related.for_operation(operation.operation_id),
        )
        try:
            rejection: Rejection | None = None
            try:
                result = author.write_test(request)
                try:
                    validate_source(result.source, operation.operation_id, identities)
                except SourceRejected as refused:
                    rejection = Rejection(result.source, str(refused))
            except UnreadableReply as unreadable:
                rejection = Rejection(unreadable.reply, str(unreadable))
            if rejection is not None:
                # One more paid call, and only one, after an answer that could not be used:
                # the reason is usually a small slip (a missing marker, a second code block)
                # that the author can correct once it is told.
                result = author.write_test(replace(request, rejection=rejection))
                validate_source(result.source, operation.operation_id, identities)
        except SourceRejected as exc:
            raise GenerateError(
                f"test for {operation.operation_id!r} rejected: {exc} (the second try as well)"
            ) from exc
        except Exception as exc:  # the author may be a remote agent and can fail any way
            raise GenerateError(
                f"could not write a test for {operation.operation_id!r}: {exc}"
            ) from exc
        return result, reason

    # The model round trips are independent, so overlap them. Results are taken in spec order.
    # Without `failures`, the first failure in that order is raised, after queued calls are
    # cancelled so no more paid requests start; with it, every call is made and each failure is
    # collected. Nothing is written until every test is in hand. Calls already running are not
    # interrupted: leaving the block waits for them (each is bounded by the author's timeout),
    # so a failure is reported once they finish, not at the moment it happens.
    authored: dict[str, tuple[AuthoredTest, str]] = {}
    failed: list[OperationFailure] = []
    with ThreadPoolExecutor(max_workers=MAX_CONCURRENT_AUTHORS) as pool:
        futures = [pool.submit(author_one, item) for item in work]
        try:
            for (operation, _, _), future in zip(work, futures, strict=True):
                try:
                    authored[operation.operation_id] = future.result()
                except GenerateError as exc:
                    if failures is None:
                        raise
                    # The caller asked to keep what was finished: every call is already paid
                    # for, so wait for the rest and report this one at the end.
                    failed.append(OperationFailure(operation.operation_id, str(exc)))
        except BaseException:
            pool.shutdown(wait=False, cancel_futures=True)
            raise

    if failures is not None:
        failures.extend(failed)
    if failed:  # an operation that failed is written as nothing, so the next run retries it
        plan = SuitePlan(
            added=[op for op in plan.added if op.operation_id in authored],
            modified=[m for m in plan.modified if m.operation.operation_id in authored],
            dropped=plan.dropped,
            unchanged=plan.unchanged,
        )

    changes: list[SuiteChange] = []
    for operation in plan.added:
        result, reason = authored[operation.operation_id]
        changes.append(
            SuiteChange(
                kind="added",
                test_id=file_name_for(operation.operation_id),
                reason=_reason(reason, result.note),
            )
        )
    for modification in plan.modified:
        result, reason = authored[modification.operation.operation_id]
        changes.append(
            SuiteChange(
                kind="modified",
                test_id=modification.previous.test_file,
                reason=_reason(reason, result.note),
                before=modification.previous.fragment,
                after=fragment_text(modification.operation),
            )
        )
    for entry in plan.dropped:
        changes.append(
            SuiteChange(
                kind="dropped",
                test_id=entry.test_file,
                reason=DROPPED_REASON,
                before=entry.fragment,
            )
        )

    suite_dir.mkdir(parents=True, exist_ok=True)
    for operation in [*plan.added, *(m.operation for m in plan.modified)]:
        source = authored[operation.operation_id][0].source
        _write_text(suite_dir / file_name_for(operation.operation_id), source)
    for entry in plan.dropped:
        (suite_dir / entry.test_file).unlink(missing_ok=True)
    reasons = {key: _reason(reason, result.note) for key, (result, reason) in authored.items()}
    entries = _next_entries(manifest, plan, author.prompt_version, reasons, docs, related)
    save_manifest(manifest_path, Manifest(entries=entries))
    changes.extend(security_apply(probes, suite_dir))  # code writes them: free to redo
    changes.extend(coded_tests.apply(checks, suite_dir))
    changes.extend(coded_tests.apply(repeats, suite_dir))
    return changes


# The agent's note goes into the manifest and the run record, so its length is bounded: the
# manifest's size can then be checked, in the worst case, before any model call is paid for.
MAX_NOTE_CHARS = 300
_WORST_NOTE = "\U0001f600" * MAX_NOTE_CHARS  # four bytes a character in UTF-8


def _reason(reason: str, note: str) -> str:
    note = "".join(c for c in note if c.isprintable() or c.isspace())
    note = " ".join(note.split())[:MAX_NOTE_CHARS]
    return f"{reason}: {note}" if note else reason


def _next_entries(
    manifest: Manifest,
    plan: SuitePlan,
    prompt_version: str,
    reasons: dict[str, str],
    docs: DocsIndex,
    related: RelatedIndex,
) -> dict[str, ManifestEntry]:
    """The manifest's entries once `plan` is applied; `reasons` maps operation id to its reason.

    A rewritten test records the hash of the documents that bear on it, which is the hash of no
    documents when the run was given none, so documents added later make it stale, and the hash
    of the related operations it was shown. A kept test from before either field existed has no
    record: it gets the current one, so they are compared from the next run on without rewriting
    anything now.
    """
    entries = dict(manifest.entries)
    for operation in [*plan.added, *(m.operation for m in plan.modified)]:
        entries[operation.operation_id] = ManifestEntry(
            operation_id=operation.operation_id,
            test_file=file_name_for(operation.operation_id),
            fragment_hash=operation.fragment_hash,
            fragment=fragment_text(operation),
            prompt_version=prompt_version,
            reason=reasons[operation.operation_id],
            docs_hash=docs.hash_for(operation.operation_id),  # no documents: the empty hash
            related_hash=related.hash_for(operation.operation_id),
        )
    for operation_id in plan.unchanged:
        kept = entries[operation_id]
        if docs.present and kept.docs_hash is None:
            kept = kept.model_copy(update={"docs_hash": docs.hash_for(operation_id)})
        if kept.related_hash is None:
            kept = kept.model_copy(update={"related_hash": related.hash_for(operation_id)})
        entries[operation_id] = kept
    for entry in plan.dropped:
        del entries[entry.operation_id]
    return entries


def _existing_files(suite_dir: Path) -> frozenset[str]:
    """Names of the regular files in `suite_dir`; a symlink does not count as a test file."""
    if not suite_dir.is_dir():
        return frozenset()
    return frozenset(
        path.name for path in suite_dir.iterdir() if path.is_file() and not path.is_symlink()
    )


def _read_previous(suite_dir: Path, entry: ManifestEntry) -> str | None:
    path = suite_dir / entry.test_file
    if path.is_symlink():
        return None  # the file is committed and untrusted: never send what a link points at
    try:
        if path.stat().st_size > MAX_SOURCE_BYTES:
            return None  # a test the validator would refuse is not sent to the model either
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None  # the file was deleted or edited into something unreadable: start afresh


def _write_text(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".gen-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o644)  # mkstemp makes it 0600; these files are committed and shared
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
