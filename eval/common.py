"""What the eval scripts share: reading a run history without touching it, and writing text
that came from a run into files and tables without letting it change their shape."""

from __future__ import annotations

import contextlib
import shutil
import sys
import tempfile
from collections.abc import Iterator, Sequence
from pathlib import Path

from hermetic.history import RunRecord
from hermetic.history.file_store import FileRunStore
from hermetic.history.store import RunStoreError
from hermetic.text import printable

UNLABELLED = "unlabelled"  # the cause column of a result whose record carries none


class EvalError(Exception):
    """A usage or input problem the scripts report in one line and exit 2 on."""


def warn(message: str) -> None:
    print(f"warning: {printable(message)}", file=sys.stderr)


@contextlib.contextmanager
def open_history(history_dir: Path) -> Iterator[FileRunStore]:
    """A `FileRunStore` over a copy of `history_dir`.

    The store rebuilds a missing index and moves flat run files when it reads, which writes into
    the directory. A history under evaluation is somebody's record, so the scripts read a
    throwaway copy of its files and leave the original as it was.
    """
    if not history_dir.is_dir():
        raise EvalError(f"history directory not found: {printable(str(history_dir))}")
    with tempfile.TemporaryDirectory(prefix="hermetic-eval-") as scratch:
        copy = Path(scratch) / "runs"
        shutil.copytree(history_dir, copy, ignore=shutil.ignore_patterns("*.tmp", ".*"))
        yield FileRunStore(copy)


def select_records(
    store: FileRunStore, services: Sequence[str] = (), run_id: str | None = None
) -> list[RunRecord]:
    """The latest run of each service (of `services`, or of every one), or that of `run_id`.

    Sorted by service. A service without such a run, or whose run cannot be read, is said on
    stderr and left out.
    """
    known = [summary.service for summary in store.services()]
    wanted = sorted(set(services)) if services else sorted(known)
    for name in wanted:
        if name not in known:
            warn(f"no runs for service {name!r}")
    records: list[RunRecord] = []
    for name in (n for n in wanted if n in known):
        summaries = store.list(name)  # newest first
        chosen = next((s for s in summaries if run_id is None or s.run_id == run_id), None)
        if chosen is None:
            warn(f"service {name!r} has no run {run_id!r}")
            continue
        try:
            records.append(store.get(name, chosen.run_id))
        except RunStoreError as exc:
            warn(f"service {name!r}: {exc}")
    return records


def short_id(test_id: str) -> str:
    """The test's own name: a node id without its file path."""
    return test_id.rsplit("::", 1)[-1]


def md_cell(value: object) -> str:
    """Text for a Markdown table cell: control characters escaped, and the characters that
    would end the cell, open a tag or start emphasis written out."""
    text = printable(str(value))
    for char in ("\\", "|", "`", "<", ">", "*", "[", "]"):
        text = text.replace(char, "\\" + char)
    return text


def csv_text(value: object, limit: int | None = None) -> str:
    """Text for a CSV cell: control characters escaped, cut at `limit`, and a leading
    `=`, `+`, `-` or `@` quoted so a spreadsheet does not read the cell as a formula."""
    text = printable(str(value))
    if limit is not None and len(text) > limit:
        text = text[: limit - 1] + "…"
    return "'" + text if text[:1] in ("=", "+", "-", "@") else text
