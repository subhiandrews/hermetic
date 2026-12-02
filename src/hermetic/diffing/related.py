"""The operations a test of one operation is likely to need, chosen from the spec's paths alone.

A test is written for one operation, but it often has to call others first: a visit is added to
a pet that must exist, of an owner that must exist. Its author sees only its own operation, so
it guesses those requests, and a guess the service refuses (a name the schema's pattern does not
allow) leaves the test skipped or failing for a reason that is not the operation's. And a switch
for the whole service (`/readyz/disable`) is undone by another operation (`/readyz/enable`) the
author cannot see.

Two rules, read from paths only (no names, no word lists), so they hold for any service:

- **Creators.** For each collection on the operation's path, the `POST` on exactly that
  collection. A collection is a prefix whose last segment is literal and that the path follows
  with a parameter (`/owners` in `/owners/{ownerId}`), or the whole path when it ends in a
  literal segment (`/owners/{ownerId}/pets` for `GET /owners/{ownerId}/pets`).
- **Siblings.** Operations on a path with the same parent that differs only in its last segment,
  when both last segments are literal (`/readyz/enable` beside `/readyz/disable`). Paths at the
  root are not siblings of each other: every top-level path would be one, which says nothing.

Parameter names do not matter when paths are compared (`/owners/{id}/pets` is
`/owners/{ownerId}/pets`), but the text around a parameter does (`/{id}.json` is not `/{id}`).
The result is in a fixed order and capped, and its hash goes into the manifest, so a change to
a related operation rewrites exactly the tests that were shown it.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

from hermetic.ingest.models import Operation

MAX_RELATED = 8  # a test needs a few; a spec with many siblings must not flood the prompt


_PARAMETER = re.compile(r"\{[^{}/]*\}")


def _segments(path: str) -> tuple[str, ...]:
    """The path's segments with each parameter's name left out (`{id}.json` is `{}.json`), so
    names do not matter and the literal text around a parameter still does."""
    return tuple(_PARAMETER.sub("{}", part) for part in path.strip("/").split("/") if part)


def _literal(segment: str) -> bool:
    """A segment with no parameter in it."""
    return "{" not in segment


def _collections(segments: tuple[str, ...]) -> list[tuple[str, ...]]:
    """The collections on a path, outermost first (see the module docstring)."""
    found = [
        segments[:end]
        for end in range(1, len(segments))
        if _literal(segments[end - 1]) and not _literal(segments[end])
    ]
    if segments and _literal(segments[-1]):
        found.append(segments)
    return found


class RelatedIndex:
    """The related operations of every operation of a spec, worked out once for a run."""

    def __init__(self, operations: Sequence[Operation]) -> None:
        self._by_id = {op.operation_id: op for op in operations}
        posts: dict[tuple[str, ...], Operation] = {}
        children: dict[tuple[str, ...], list[Operation]] = {}  # parent -> ops on a child path
        for op in operations:
            segments = _segments(op.path)
            if op.method == "POST":
                posts.setdefault(segments, op)  # two POSTs on one path: the spec's first
            if len(segments) > 1 and _literal(segments[-1]):
                children.setdefault(segments[:-1], []).append(op)
        self._posts = posts
        self._children = children

    def for_operation(self, operation_id: str) -> tuple[Operation, ...]:
        """Creators outermost first, then siblings by path and method, without repeats."""
        operation = self._by_id.get(operation_id)
        if operation is None:
            return ()
        segments = _segments(operation.path)
        chosen: dict[str, Operation] = {}
        for collection in _collections(segments):
            creator = self._posts.get(collection)
            if creator is not None and creator.operation_id != operation_id:
                chosen.setdefault(creator.operation_id, creator)
        if len(segments) > 1 and _literal(segments[-1]):
            siblings = sorted(
                (
                    op
                    for op in self._children.get(segments[:-1], [])
                    if _segments(op.path) != segments
                ),
                key=lambda op: (op.path, op.method),
            )
            for sibling in siblings:
                chosen.setdefault(sibling.operation_id, sibling)
        return tuple(chosen.values())[:MAX_RELATED]

    def hash_for(self, operation_id: str) -> str:
        """A short hash of the related operations, by id and fragment, in the order shown."""
        digest = hashlib.sha256()
        for op in self.for_operation(operation_id):
            digest.update(f"{op.operation_id}\0{op.fragment_hash}\0".encode())
        return digest.hexdigest()[:16]
