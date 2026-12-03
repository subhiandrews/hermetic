"""Copy run history from one store to another: the JSON files into a database."""

from __future__ import annotations

from dataclasses import dataclass

from hermetic.history.store import RunStore


@dataclass(frozen=True)
class ImportResult:
    runs: int
    services: int


def import_runs(source: RunStore, destination: RunStore) -> ImportResult:
    """Save every run of `source` into `destination`. A run already there is replaced by the
    same run, so importing twice leaves the history as it was. A run `source` cannot read (a
    corrupt file) is not listed by it, so it is not copied."""
    services: set[str] = set()
    runs = 0
    for summary in source.list():
        destination.save(source.get(summary.service, summary.run_id))
        services.add(summary.service)
        runs += 1
    return ImportResult(runs=runs, services=len(services))
