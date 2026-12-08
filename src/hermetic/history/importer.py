"""Copy run history from one store to another: the JSON files into a database."""

from __future__ import annotations

import sys
from dataclasses import dataclass

from hermetic.history.load_store import LoadStore
from hermetic.history.store import RunStore, RunStoreError
from hermetic.keep import DEFAULT_KEEP, KeepBodies, trim_load, trim_run


@dataclass(frozen=True)
class ImportResult:
    runs: int
    services: frozenset[str]
    skipped: int = 0


def import_runs(
    source: RunStore, destination: RunStore, keep: KeepBodies = DEFAULT_KEEP
) -> ImportResult:
    """Save every run of `source` into `destination`. A run already there is replaced by the
    same run, so importing twice leaves the history as it was. A run `source` lists but cannot
    read (its file was corrupted or deleted after it was indexed) is skipped, so one bad run
    does not keep the rest of the history from being imported."""
    services: set[str] = set()
    runs = 0
    skipped = 0
    for summary in source.list():
        try:
            record = source.get(summary.service, summary.run_id)
        except RunStoreError:
            skipped += 1
            continue
        destination.save(trim_run(record, keep))
        services.add(summary.service)
        runs += 1
    return ImportResult(runs=runs, services=frozenset(services), skipped=skipped)


def import_loads(
    source: LoadStore, destination: LoadStore, keep: KeepBodies = DEFAULT_KEEP
) -> ImportResult:
    """The same for load runs, which are kept apart from test runs."""
    services: set[str] = set()
    runs = 0
    skipped = 0
    for summary in source.list_loads(limit=sys.maxsize):
        try:
            record = source.get_load(summary.service, summary.load_id)
        except RunStoreError:
            skipped += 1
            continue
        destination.save_load(trim_load(record, keep))
        services.add(summary.service)
        runs += 1
    return ImportResult(runs=runs, services=frozenset(services), skipped=skipped)
