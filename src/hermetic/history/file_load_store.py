"""Flat-file LoadStore: `<root>/<service>/loads/<load_id>.json`, beside the service's runs."""

from __future__ import annotations

from pathlib import Path

from pydantic import ValidationError

from hermetic.contract.load import LoadRun, LoadSummary, summarize_load
from hermetic.history.file_store import _write_atomic
from hermetic.history.load_store import LoadNotFoundError, LoadStoreError
from hermetic.history.store import is_valid_run_id
from hermetic.service import is_valid_service

LOADS_DIR = "loads"
Names = list[str]  # aliases: `list` is shadowed by methods inside the class
Summaries = list[LoadSummary]


class FileLoadStore:
    def __init__(self, root: Path) -> None:
        self._root = root

    def save_load(self, run: LoadRun) -> None:
        if not is_valid_service(run.service):
            raise LoadStoreError(f"invalid service id: {run.service!r}")
        if not is_valid_run_id(run.load_id):
            raise LoadStoreError(f"invalid load id: {run.load_id!r}")
        directory = self._root / run.service / LOADS_DIR
        try:
            directory.mkdir(parents=True, exist_ok=True)
            _write_atomic(directory / f"{run.load_id}.json", run.model_dump_json(indent=2))
        except OSError as exc:
            raise LoadStoreError(f"cannot write load run {run.load_id}: {exc}") from exc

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
            return LoadRun.model_validate_json(text)
        except ValidationError as exc:
            raise LoadStoreError(f"load run {load_id} is corrupt: {exc}") from exc

    def list_loads(self, service: str | None = None, *, limit: int) -> Summaries:
        """Newest first. Only the `limit` most recently written files are parsed (a file that
        cannot be read does not count), so the cost follows the page, not the history. A run
        saved again as it goes on is written last, which is what "recent" means here."""
        services = self._service_names() if service is None else [service]
        files = [
            (self._mtime(path), name, path.stem)
            for name in services
            if is_valid_service(name)
            for path in (self._root / name / LOADS_DIR).glob("*.json")
        ]
        found: Summaries = []
        for _, name, load_id in sorted(files, reverse=True):
            if len(found) >= limit:
                break
            try:
                found.append(summarize_load(self.get_load(name, load_id)))
            except (LoadStoreError, LoadNotFoundError):  # corrupt, stray or vanished: skipped
                continue
        found.sort(key=lambda s: (s.started_at, s.load_id), reverse=True)
        return found

    @staticmethod
    def _mtime(path: Path) -> int:
        try:
            return path.stat().st_mtime_ns
        except OSError:  # vanished since the directory was listed
            return 0

    def _service_names(self) -> Names:
        try:
            entries = list(self._root.iterdir())
        except OSError:  # no history yet
            return []
        return sorted(p.name for p in entries if p.is_dir() and is_valid_service(p.name))
