"""Removing old run and load records: each store, the job, the server and `serve`."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import false
from typer.testing import CliRunner

from hermetic import cli
from hermetic.contract.load import LoadProfile, LoadRun
from hermetic.history import FileRunStore, RunStore, sql_store
from hermetic.history.file_load_store import FileLoadStore
from hermetic.history.load_store import LoadStore, LoadStoreError
from hermetic.history.migrate import upgrade
from hermetic.history.sql_load_store import SqlLoadStore
from hermetic.history.sql_store import SqlRunStore
from hermetic.history.store import PurgingStore, RunStoreError, older_than
from hermetic.web import create_app
from hermetic.web import retention as job
from tests.factories import make_record

NOW = datetime(2026, 12, 7, tzinfo=UTC)
CUTOFF = NOW - timedelta(days=90)
OLD, NEW = "2026-01-01T00:00:00+00:00", "2026-12-01T00:00:00+00:00"


def _load(load_id: str, started_at: str) -> LoadRun:
    return LoadRun(
        load_id=load_id,
        service="pets",
        kind="stress",
        target="http://localhost:8080",
        started_at=started_at,
        budget_s=60,
        profile=LoadProfile(shape="ramp"),
    )


def _database(tmp_path: Path) -> str:
    location = f"sqlite:///{tmp_path / 'h.db'}"
    upgrade(location)
    return location


RUN_STORES: dict[str, Callable[[Path], RunStore]] = {
    "file": FileRunStore,
    "sql": lambda path: SqlRunStore(_database(path)),
}
LOAD_STORES: dict[str, Callable[[Path], LoadStore]] = {
    "file": FileLoadStore,
    "sql": lambda path: SqlLoadStore(_database(path)),
}


def _purge(store: object, cutoff: datetime = CUTOFF) -> int:
    purging: PurgingStore = store  # type: ignore[assignment]
    return purging.purge_before(cutoff)


@pytest.mark.parametrize("kind", RUN_STORES)
def test_a_run_store_removes_only_the_runs_that_began_before(tmp_path: Path, kind: str) -> None:
    store = RUN_STORES[kind](tmp_path)
    for run_id, started_at in (("old", OLD), ("new", NEW), ("unreadable", "yesterday")):
        store.save(make_record(run_id, started_at=started_at))
    assert _purge(store) == 1
    assert sorted(s.run_id for s in store.list()) == ["new", "unreadable"]
    assert _purge(store) == 0


@pytest.mark.parametrize("kind", RUN_STORES)
def test_a_service_with_no_run_left_is_no_longer_listed(tmp_path: Path, kind: str) -> None:
    store = RUN_STORES[kind](tmp_path)
    store.save(make_record("old", started_at=OLD))
    assert _purge(store) == 1 and store.services() == []


@pytest.mark.parametrize("kind", LOAD_STORES)
def test_a_load_store_removes_only_the_runs_that_began_before(tmp_path: Path, kind: str) -> None:
    store = LOAD_STORES[kind](tmp_path)
    store.save_load(_load("old", OLD))
    store.save_load(_load("new", NEW))
    assert _purge(store) == 1
    assert [s.load_id for s in store.list_loads(limit=10)] == ["new"]
    assert _purge(store) == 0


def test_a_service_emptied_while_it_is_being_listed_is_left_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    store = SqlRunStore(_database(tmp_path))
    store.save(make_record())
    every = sql_store._summaries
    monkeypatch.setattr(sql_store, "_summaries", lambda: every().where(false()))
    assert store.services() == []  # counted, then gone before its runs were read


def test_a_time_without_a_zone_is_utc_and_one_that_cannot_be_read_is_kept() -> None:
    assert older_than("2026-01-01T00:00:00", CUTOFF)
    assert not older_than("", CUTOFF) and not older_than("2027-01-01T00:00:00+00:00", CUTOFF)


@pytest.mark.parametrize(
    ("store_type", "save", "error"),
    [
        (FileRunStore, lambda s: s.save(make_record("old", started_at=OLD)), RunStoreError),
        (FileLoadStore, lambda s: s.save_load(_load("old", OLD)), LoadStoreError),
    ],
)
def test_a_file_that_cannot_be_removed_is_an_error_of_the_store(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    store_type: Callable[[Path], object],
    save: Callable[[Any], None],
    error: type[Exception],
) -> None:
    store = store_type(tmp_path)
    save(store)

    def refuse(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError("no")

    monkeypatch.setattr(Path, "unlink", refuse)
    with pytest.raises(error, match="cannot remove old"):
        _purge(store)


def test_one_history_that_fails_does_not_stop_the_others(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken:
        def purge_before(self, cutoff: datetime) -> int:
            raise RuntimeError("secret detail")

    runs = FileRunStore(tmp_path)
    runs.save(make_record("old", started_at=OLD))
    nothing = FileLoadStore(tmp_path / "empty")
    targets = [
        job.Purged("load run", Broken()),
        job.Purged("quiet", nothing),
        job.Purged("run", runs),
    ]
    with caplog.at_level(logging.INFO, "hermetic.web"):
        asyncio.run(job.purge_records_once(targets, 90, clock=lambda: NOW))
    assert runs.list() == []
    assert "load run retention could not run (RuntimeError)" in caplog.text
    assert "run retention removed 1 records older than 90 days" in caplog.text
    assert "secret detail" not in caplog.text and "quiet" not in caplog.text


def test_the_job_runs_again_after_each_wait(tmp_path: Path) -> None:
    store = FileRunStore(tmp_path)
    store.save(make_record("old", started_at=OLD))
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 2:
            raise asyncio.CancelledError
        store.save(make_record("old-again", started_at=OLD))

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(job.run_record_retention([job.Purged("run", store)], 90, sleep=sleep))
    assert waits == [job.DAY, job.DAY] and store.list() == []


@pytest.mark.parametrize(("days", "left"), [(90, ["new"]), (None, ["new", "old"])])
def test_the_server_removes_old_records_when_it_has_a_retention(
    tmp_path: Path, days: int | None, left: list[str]
) -> None:
    store, loads = FileRunStore(tmp_path), FileLoadStore(tmp_path)
    recent = datetime.now(UTC).isoformat()
    for name, started_at in (("old", OLD), ("new", recent)):
        store.save(make_record(name, started_at=started_at))
        loads.save_load(_load(name, started_at))
    app = create_app(store, loads=loads, record_retention_days=days)
    with TestClient(app, base_url="http://localhost") as client:
        for _ in range(500):  # the pass runs beside the requests
            if len(client.get("/api/loads").json()) == len(left):
                break
            time.sleep(0.01)
        else:
            pytest.fail("the retention pass did not finish")
    assert sorted(s.run_id for s in store.list()) == left
    assert sorted(s.load_id for s in loads.list_loads(limit=10)) == left


def test_an_id_in_the_index_that_is_not_a_run_id_removes_no_file(tmp_path: Path) -> None:
    store = FileRunStore(tmp_path / "runs")
    store.save(make_record("old", started_at=OLD))
    outside = tmp_path / "outside.json"
    outside.write_text("keep me")
    index = next((tmp_path / "runs").glob("*/index.json"))
    (entry,) = json.loads(index.read_text())
    index.write_text(json.dumps([entry, {**entry, "run_id": "../../outside"}]))
    assert _purge(FileRunStore(tmp_path / "runs")) == 1
    assert outside.read_text() == "keep me"


@pytest.mark.parametrize("days", [0, -1])
def test_the_server_refuses_a_retention_under_a_day(tmp_path: Path, days: int) -> None:
    with pytest.raises(ValueError, match="at least 1"):
        create_app(FileRunStore(tmp_path), record_retention_days=days)


@pytest.mark.parametrize(
    ("kind", "waits"),  # for runs, then for load runs; a file load history locks for itself
    [("file", [True, False]), ("sql", [True, True]), ("postgresql", [False, False])],
)
def test_saves_wait_for_a_purge_unless_the_database_never_reuses_a_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str, waits: list[bool]
) -> None:
    made: list[job.Purged] = []
    routed: list[object] = []

    def keep(name: str, store: PurgingStore, lock: object) -> job.Purged:
        made.append(job.Purged(name, store, lock))  # type: ignore[arg-type]
        return made[-1]

    monkeypatch.setattr("hermetic.web.app.Purged", keep)
    monkeypatch.setattr(
        "hermetic.web.load_routes.add_load_routes", lambda *args: routed.append(args[-1])
    )
    if kind == "postgresql":  # nothing connects until it is used
        url = "postgresql://u:p@localhost/h"
        store, loads = SqlRunStore(url), SqlLoadStore(url)
    else:
        store, loads = RUN_STORES[kind](tmp_path), LOAD_STORES[kind](tmp_path)  # type: ignore[assignment]
    create_app(store, loads=loads, record_retention_days=1)
    assert [m.lock is not None for m in made] == waits
    if waits[1]:  # the load purge takes the very lock the load routes save under
        assert made[1].lock is routed[0]


@pytest.mark.parametrize("kind", ["file", "sql"])
def test_more_than_a_batch_of_old_records_all_go(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str
) -> None:
    monkeypatch.setattr("hermetic.history.sql_store.PURGE_BATCH", 2)
    monkeypatch.setattr("hermetic.history.sql_load_store.PURGE_BATCH", 2)
    runs, loads = RUN_STORES[kind](tmp_path), LOAD_STORES[kind](tmp_path)
    for number in range(5):
        runs.save(make_record(f"old-{number}", started_at=OLD))
        loads.save_load(_load(f"old-{number}", OLD))
    assert (_purge(runs), _purge(loads)) == (5, 5)
    assert runs.list() == [] and loads.list_loads(limit=10) == []


def test_an_id_inside_a_load_record_that_is_not_an_id_removes_no_file(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path / "runs")
    store.save_load(_load("real", NEW))
    outside = tmp_path / "outside.json"
    outside.write_text("keep me")
    planted = _load("real", OLD).model_dump(mode="json") | {"load_id": "../../../outside"}
    (tmp_path / "runs" / "pets" / "loads" / "planted.json").write_text(json.dumps(planted))
    assert _purge(FileLoadStore(tmp_path / "runs")) == 0
    assert outside.read_text() == "keep me"


def test_a_history_that_cannot_remove_records_cannot_be_given_a_retention() -> None:
    with pytest.raises(ValueError, match="the run history cannot remove old records"):
        create_app(object(), record_retention_days=1)  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("database", "options", "days"),
    [
        (True, [], 90),
        (True, ["--record-retention-days", "0"], None),
        (True, ["--record-retention-days", "7"], 7),
        (False, [], None),
        (False, ["--record-retention-days", "7"], 7),
    ],
)
def test_serve_removes_old_records_by_default_only_from_a_database(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    database: bool,
    options: list[str],
    days: int | None,
) -> None:
    monkeypatch.delenv("HERMETIC_RECORD_RETENTION_DAYS", raising=False)
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: None)
    given: list[int | None] = []
    monkeypatch.setattr("hermetic.web.create_app", lambda *args: given.append(args[-1]))
    history = _database(tmp_path) if database else str(tmp_path)
    result = CliRunner().invoke(cli.app, ["serve", "--history-dir", history, *options])
    assert result.exit_code == 0, result.output
    assert given == [days]
    assert (f"older than {days} days are removed" in result.output) is (days is not None)
