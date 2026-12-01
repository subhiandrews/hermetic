"""Which design documents bear on which operation, and a hash of them.

A document is not tied to one operation, so a change to one cannot say which tests it makes
stale. The rule used here: a document bears on an operation when its text names it (the
operationId as a whole word, or its path, with a path parameter standing for any one segment),
and a document that names no operation at all is general and bears on every one. The hash of an
operation's documents is kept with its manifest entry, so a document that changes, appears or
goes makes exactly those tests stale, and a rewrite that fails is tried again on the next run.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

from hermetic.ingest.models import DocFile, Operation

_SEGMENT = r"[^/\s`'\"]{1,200}"  # what a parameterised segment may be
_WORD = "A-Za-z0-9_"


def _id_pattern(operation_id: str) -> re.Pattern[str] | None:
    if not operation_id:
        return None
    return re.compile(rf"(?<![{_WORD}]){re.escape(operation_id)}(?![{_WORD}])")


def _path_pattern(path: str) -> re.Pattern[str] | None:
    """A pattern for the path, or None for `/`.

    A segment with a parameter in it (`{id}`, or `{name}.{ext}`) is one bounded wildcard, so no
    two quantifiers sit side by side and a long document cannot make a search backtrack. There is
    no lookbehind: a path inside a URL (`https://host/pet/9`) is a mention too.
    """
    if path.strip("/") == "":
        return None  # the root path is in every URL
    segments = [_SEGMENT if "{" in segment else re.escape(segment) for segment in path.split("/")]
    # Not followed by more of a path: `/pet/9/uploadImage` names that path and not `/pet/{id}`,
    # `-` continues a segment (`/pet-store`), and so does a `.` with more after it (`/pet.json`),
    # while a sentence ending in `/pet.` still names it.
    return re.compile("/".join(segments) + rf"(?![{_WORD}\-])(?!\.[{_WORD}])(?!/[{_WORD}])")


class DocsIndex:
    """Which documents bear on which operation, worked out once for a run."""

    def __init__(self, operations: Sequence[Operation], docs: Sequence[DocFile]) -> None:
        self._docs = sorted(docs, key=lambda doc: doc.path)
        # Each operation's patterns are built once, whatever the number of documents.
        patterns = [
            (op.operation_id, _id_pattern(op.operation_id), _path_pattern(op.path))
            for op in operations
        ]
        named: dict[str, set[str]] = {}  # document path -> the operation ids it names
        for doc in self._docs:
            named[doc.path] = {
                operation_id
                for operation_id, by_id, by_path in patterns
                if (by_id and by_id.search(doc.text)) or (by_path and by_path.search(doc.text))
            }
        self._named = named

    @property
    def present(self) -> bool:
        """Whether this run was given any documents; without any there is nothing to compare."""
        return bool(self._docs)

    def hash_for(self, operation_id: str) -> str:
        """A short hash of the documents that bear on `operation_id`, by path and content."""
        digest = hashlib.sha256()
        for doc in self._docs:
            named = self._named[doc.path]
            if not named or operation_id in named:  # a general document, or one that names it
                digest.update(f"{doc.path}\0{doc.sha256}\0".encode())
        return digest.hexdigest()[:16]
