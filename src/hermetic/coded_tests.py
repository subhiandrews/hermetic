"""Test modules that code writes from the spec, beside the ones an agent writes.

They are a pure function of the spec, so they are not in the manifest: each generation writes
them again, and drops those the spec no longer calls for. Each kind starts its files with its own
marker line, and only a file that does is ever overwritten or deleted here.
"""

from __future__ import annotations

import os
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from hermetic.contract.record import SuiteChange


class CodedTestError(Exception):
    """A test file cannot be written without overwriting something that is not ours."""


@dataclass(frozen=True)
class Kind:
    """One family of code-written modules."""

    marker: str  # the first line of every file
    prefix: str  # what every file name starts with
    what: str  # for the error that refuses to overwrite
    added: str
    modified: str
    dropped: str


@dataclass(frozen=True)
class Plan:
    """What `apply` will write and delete: decided, and checked for conflicts, up front."""

    kind: Kind
    writes: dict[str, tuple[str, str | None]]  # file name -> (new text, text now if ours)
    drops: list[str]


def plan(kind: Kind, wanted: dict[str, str], suite_dir: Path) -> Plan:
    """Decide what the modules of `kind` in `suite_dir` need to match `wanted`, touching nothing.

    A name that holds a file which is not ours is refused here, so a run can stop before it pays
    for anything.
    """
    writes: dict[str, tuple[str, str | None]] = {}
    for name, source in wanted.items():
        path = suite_dir / name
        current = _ours(kind, path)
        if current is None and (path.exists() or path.is_symlink()):
            raise CodedTestError(f"{name} exists and is not a generated {kind.what}")
        if current != source:
            writes[name] = (source, current)
    drops = [
        path.name
        for path in sorted(suite_dir.glob(kind.prefix + "*.py"))
        if path.name not in wanted and _ours(kind, path) is not None
    ]
    return Plan(kind, writes, drops)


def pending(decided: Plan) -> list[SuiteChange]:
    """What `apply` would change, touching nothing."""
    kind = decided.kind
    changes: list[SuiteChange] = []
    for name, (_, current) in decided.writes.items():
        change: Literal["added", "modified"] = "added" if current is None else "modified"
        reason = kind.added if current is None else kind.modified
        changes.append(SuiteChange(kind=change, test_id=name, reason=reason))
    changes.extend(
        SuiteChange(kind="dropped", test_id=name, reason=kind.dropped) for name in decided.drops
    )
    return changes


def apply(decided: Plan, suite_dir: Path) -> list[SuiteChange]:
    """Write and delete what `plan` decided, and say what changed."""
    suite_dir.mkdir(parents=True, exist_ok=True)
    for name, (source, _) in decided.writes.items():
        _write(suite_dir / name, source)
    for name in decided.drops:
        (suite_dir / name).unlink(missing_ok=True)
    return pending(decided)


def _ours(kind: Kind, path: Path) -> str | None:
    """The text of a module of `kind`, or None for anything else (a link, another file)."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None
    return text if text.startswith(kind.marker + "\n") else None


def _write(path: Path, text: str) -> None:
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".gen-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp, 0o644)  # these files are committed and shared
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
