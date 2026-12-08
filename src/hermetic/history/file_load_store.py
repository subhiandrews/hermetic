"""Flat-file LoadStore: `<root>/<service>/loads/<load_id>.json`, beside the service's runs.

Each service's `loads` folder also holds an `index.json` of summaries, as a service's runs do, so
a listing orders by `started_at` and reads no full record. The index is reconciled with the run
files on every listing: a missing or corrupt index is rebuilt, entries are added or dropped to
match the files, and one written by an older version is read again from its file. A save that
cannot update the index deletes it, so no old summary outlives a re-save. One lock covers the
index's read-modify-write within a process: one server per history directory is assumed.
"""

from __future__ import annotations

import contextlib
import heapq
import json
import threading
from datetime import datetime
from pathlib import Path

from pydantic import TypeAdapter, ValidationError

from hermetic.contract.load import LoadRun, LoadSummary, summarize_load
from hermetic.history.file_store import INDEX_NAME, write_atomic
from hermetic.history.load_store import LoadNotFoundError, LoadStoreError
from hermetic.history.store import is_valid_run_id, older_than
from hermetic.service import is_valid_service

LOADS_DIR = "loads"
Names = list[str]  # aliases: `list` is shadowed by methods inside the class
Summaries = list[LoadSummary]
_INDEX = TypeAdapter(Summaries)


class FileLoadStore:
    purge_needs_save_lock = False  # its own lock keeps a purge and a save apart

    def __init__(self, root: Path) -> None:
        self._root = root
        # An index is read, changed and written back whole, and a purge must not delete a file
        # that a save is writing. Re-entered by a purge, which reads the index while holding it.
        self._index_lock = threading.RLock()

    def save_load(self, run: LoadRun) -> None:
        if not is_valid_service(run.service):
            raise LoadStoreError(f"invalid service id: {run.service!r}")
        if not is_valid_run_id(run.load_id):
            raise LoadStoreError(f"invalid load id: {run.load_id!r}")
        with self._index_lock:
            directory = self._root / run.service / LOADS_DIR
            try:
                directory.mkdir(parents=True, exist_ok=True)
                write_atomic(directory / f"{run.load_id}.json", run.model_dump_json(indent=2))
            except OSError as exc:
                raise LoadStoreError(f"cannot write load run {run.load_id}: {exc}") from exc
            # The file is the record; the index only speeds a listing up. Where it cannot be read
            # or written it is deleted, so the next listing rebuilds it and nothing stale stays
            # listed.
            try:
                current = _INDEX.validate_json((directory / INDEX_NAME).read_text(encoding="utf-8"))
                kept = [s for s in current if s.load_id != run.load_id]
                self._write_index(directory, [*kept, summarize_load(run)])
            except (OSError, UnicodeDecodeError, ValidationError):
                with contextlib.suppress(OSError):
                    (directory / INDEX_NAME).unlink(missing_ok=True)

    def get_load(self, service: str, load_id: str) -> LoadRun:
        # No load run can have an invalid id or service, so it is simply not found.
        if not is_valid_service(service) or not is_valid_run_id(load_id):
            raise LoadNotFoundError(f"no load run {load_id!r} for service {service!r}")
        path = self._root / service / LOADS_DIR / f"{load_id}.json"
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise LoadNotFoundError(f"no load run {load_id}") from exc
        except (OSError, UnicodeDecodeError) as exc:
            raise LoadStoreError(f"cannot read load run {load_id}: {exc}") from exc
        try:
            run = LoadRun.model_validate_json(text)
        except ValidationError:  # its text quotes the stored data, so it is not passed on
            raise LoadStoreError(f"load run {load_id} is corrupt") from None
        # A listing and a purge name files by what is in them, so a record that names another
        # service or id could get a different run's file deleted.
        if (run.service, run.load_id) != (service, load_id):
            raise LoadStoreError(f"load run {load_id} does not match its file")
        return run

    def list_loads(self, service: str | None = None, *, limit: int) -> Summaries:
        services = self._service_names() if service is None else [service]
        found: Summaries = []
        for name in services:
            if is_valid_service(name):
                found.extend(self._index(name))
        return heapq.nlargest(limit, found, key=lambda s: (s.started_at, s.load_id))

    def stored_ids(self) -> list[tuple[str, str]]:
        """(service, load id) of every record file, readable or not. A listing leaves out one it
        cannot read, so a caller that must account for each file starts here."""
        return [
            (name, path.stem)
            for name in self._service_names()
            for path in sorted((self._root / name / LOADS_DIR).glob("*.json"))
            if path.name != INDEX_NAME
        ]

    def purge_before(self, cutoff: datetime) -> int:
        removed = 0
        for name in self._service_names():
            with self._index_lock:
                removed += self._purge_service(name, cutoff)
        return removed

    def _purge_service(self, service: str, cutoff: datetime) -> int:
        # An id comes from a record's own text and becomes a path: one that is not an id is
        # never used as one.
        old = [
            s
            for s in self._index(service)
            if is_valid_run_id(s.load_id) and older_than(s.started_at, cutoff)
        ]
        for summary in old:
            try:
                (self._root / service / LOADS_DIR / f"{summary.load_id}.json").unlink(
                    missing_ok=True
                )
            except OSError as exc:
                raise LoadStoreError(f"cannot remove old load runs: {exc}") from exc
        if old:
            self._index(service)  # drops the entries whose files are gone
        return len(old)

    def _index(self, service: str) -> Summaries:
        """The service's summaries, reconciled with its run files: an entry whose file is gone
        is dropped, a file without an entry is read and added, and the result is written back."""
        with self._index_lock:
            directory = self._root / service / LOADS_DIR
            try:
                listed = _INDEX.validate_json((directory / INDEX_NAME).read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValidationError):
                listed = []
            files = {p.stem for p in directory.glob("*.json") if p.name != INDEX_NAME}
            # An entry without a shape was written before the trend fields: read its file again.
            kept = [s for s in listed if s.load_id in files and s.shape is not None]
            known = {s.load_id for s in kept}
            added: Summaries = []
            for load_id in sorted(files - known):
                try:
                    added.append(summarize_load(self.get_load(service, load_id)))
                except (LoadStoreError, LoadNotFoundError):  # corrupt, stray or vanished: skipped
                    continue
            summaries = [*kept, *added]
            if added or len(kept) != len(listed):
                with contextlib.suppress(OSError):
                    self._write_index(directory, summaries)
            return summaries

    @staticmethod
    def _write_index(directory: Path, summaries: Summaries) -> None:
        write_atomic(directory / INDEX_NAME, json.dumps(_INDEX.dump_python(summaries), indent=2))

    def _service_names(self) -> Names:
        try:
            entries = list(self._root.iterdir())
        except OSError:  # no history yet
            return []
        return sorted(p.name for p in entries if p.is_dir() and is_valid_service(p.name))
