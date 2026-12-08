"""The load store contract, run against both stores, and what is particular to the SQL one."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from hermetic.contract.load import (
    MAX_SHAPE,
    LoadBucket,
    LoadFinding,
    LoadProfile,
    LoadRun,
    ResourceSample,
    summarize_load,
)
from hermetic.history.file_load_store import FileLoadStore
from hermetic.history.load_store import LoadNotFoundError, LoadStore, LoadStoreError
from hermetic.history.migrate import MigrationError, upgrade
from hermetic.history.sql_load_store import SqlLoadStore, fill_load_trends
from hermetic.history.sql_models import LoadRunRow, ServiceRow
from hermetic.history.sql_store import SqlRunStore, make_engine
from tests.factories import make_record


def _run(
    load_id: str = "r1",
    *,
    service: str = "pets",
    started_at: str = "2026-12-06T10:00:00+00:00",
    **overrides: object,
) -> LoadRun:
    return LoadRun(
        load_id=load_id,
        service=service,
        kind="stress",
        target="http://localhost:8080",
        started_at=started_at,
        budget_s=300,
        profile=LoadProfile(shape="ramp"),
        **overrides,  # type: ignore[arg-type]
    )


def _location(tmp_path: Path) -> str:
    location = f"sqlite:///{tmp_path / 'history.db'}"
    upgrade(location)
    return location


Make = Callable[[Path], LoadStore]


def _file(tmp_path: Path) -> LoadStore:
    return FileLoadStore(tmp_path / "runs")


def _sql(tmp_path: Path) -> LoadStore:
    return SqlLoadStore(_location(tmp_path))


@pytest.fixture(params=[_file, _sql], ids=["file", "sql"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> LoadStore:
    make: Make = request.param
    return make(tmp_path)


def test_a_saved_load_run_reads_back_the_same(store: LoadStore) -> None:
    run = _run(
        series=[LoadBucket(second=0, completed=40, errors={"503": 2})],
        findings=[LoadFinding(kind="breakpoint", title="breaks at 120 rps")],
    )
    store.save_load(run)
    assert store.get_load("pets", "r1") == run


def test_saving_again_replaces_the_run(store: LoadStore) -> None:
    store.save_load(_run())
    store.save_load(_run(partial=True))
    assert store.get_load("pets", "r1").partial is True
    assert len(store.list_loads("pets", limit=10)) == 1


def test_a_load_run_that_does_not_exist_is_not_found(store: LoadStore) -> None:
    store.save_load(_run())
    for service, load_id in [("pets", "nope"), ("cart", "r1"), ("../x", "r1"), ("pets", "..")]:
        with pytest.raises(LoadNotFoundError):
            store.get_load(service, load_id)


def test_an_invalid_service_or_id_is_refused_on_save(store: LoadStore) -> None:
    with pytest.raises(LoadStoreError, match="service"):
        store.save_load(_run().model_copy(update={"service": "../x"}))
    with pytest.raises(LoadStoreError, match="load id"):
        store.save_load(_run("../x"))


def test_a_list_is_newest_first_across_services_and_cut_at_the_limit(store: LoadStore) -> None:
    store.save_load(_run("a", started_at="2026-12-06T10:00:00+00:00"))
    store.save_load(_run("b", service="cart", started_at="2026-12-06T11:00:00+00:00"))
    store.save_load(_run("c", started_at="2026-12-06T12:00:00+00:00"))
    assert [s.load_id for s in store.list_loads(limit=10)] == ["c", "b", "a"]
    assert [s.load_id for s in store.list_loads("pets", limit=10)] == ["c", "a"]
    assert [s.load_id for s in store.list_loads(limit=2)] == ["c", "b"]
    assert store.list_loads("nothing", limit=10) == []


def test_a_summary_carries_what_a_row_shows(store: LoadStore) -> None:
    store.save_load(
        _run(
            parent_run_id="functional-1",
            partial=True,
            stopped_because="budget",
            elapsed_s=42.5,
            series=[LoadBucket(second=0, completed=90)],
            findings=[LoadFinding(kind="breakpoint", title="breaks at 120 rps")],
        )
    )
    (summary,) = store.list_loads(limit=10)
    assert (summary.service, summary.load_id, summary.kind) == ("pets", "r1", "stress")
    assert summary.parent_run_id == "functional-1"
    assert (summary.partial, summary.stopped_because) == (True, "budget")
    assert (summary.elapsed_s, summary.budget_s, summary.peak_rps) == (42.5, 300, 90)
    assert (summary.findings, summary.first_finding) == (1, "breaks at 120 rps")


# --- what is particular to the SQL store ---


def test_a_nul_character_is_kept_as_a_replacement_character(tmp_path: Path) -> None:
    store = SqlLoadStore(_location(tmp_path))
    store.save_load(_run(findings=[LoadFinding(kind="k", title="bad\x00title")]))
    assert store.get_load("pets", "r1").findings[0].title == "bad�title"
    assert store.list_loads(limit=1)[0].first_finding == "bad�title"


def test_a_load_run_shares_the_service_with_its_runs(tmp_path: Path) -> None:
    location = _location(tmp_path)
    SqlRunStore(location).save(make_record(service="pets"))
    SqlLoadStore(location).save_load(_run())
    with Session(make_engine(location)) as session:
        assert session.scalar(select(func.count()).select_from(ServiceRow)) == 1
        assert session.scalar(select(func.count()).select_from(LoadRunRow)) == 1


def test_a_corrupt_record_is_a_store_error_that_hides_it(tmp_path: Path) -> None:
    location = _location(tmp_path)
    store = SqlLoadStore(location)
    store.save_load(_run())
    with make_engine(location).begin() as connection:
        connection.execute(text("UPDATE load_runs SET record = '{\"secret\": 1}'"))
    with pytest.raises(LoadStoreError, match="corrupt") as raised:
        store.get_load("pets", "r1")
    assert "secret" not in str(raised.value)


def test_a_database_that_was_not_upgraded_says_how_to_fix_it(tmp_path: Path) -> None:
    store = SqlLoadStore(f"sqlite:///{tmp_path / 'empty.db'}")
    for call in (
        lambda: store.save_load(_run()),
        lambda: store.get_load("pets", "r1"),
        lambda: store.list_loads(limit=1),
    ):
        with pytest.raises(LoadStoreError, match="hermetic db upgrade"):
            call()


def test_a_summary_holds_what_a_chart_over_many_runs_needs(store: LoadStore) -> None:
    run = _run(
        series=[
            LoadBucket(second=0, completed=100, p99_ms=10),
            LoadBucket(second=1, completed=100, p99_ms=30, errors={"503": 4}),
            LoadBucket(second=2, completed=0),
            LoadBucket(second=3, completed=200, p99_ms=900),
        ],
        samples=[
            ResourceSample(second=9, name="memory_bytes", value=300, source="docker:a"),
            ResourceSample(second=1, name="memory_bytes", value=100, source="docker:a"),
            ResourceSample(second=2, name="memory_bytes", value=7000, source="docker:b"),
            ResourceSample(second=1, name="cpu_percent", value=5, source="docker:a"),
        ],
    )
    store.save_load(run)
    [summary] = store.list_loads("pets", limit=10)
    assert summary == summarize_load(run)
    assert (summary.shape, summary.start_rps, summary.max_rps) == ("ramp", 0, 0)
    assert (summary.p99_typical_ms, summary.p99_worst_ms) == (30, 900)
    assert summary.error_rate == 0.01
    assert (summary.memory_start_bytes, summary.memory_end_bytes) == (100, 300)


def test_a_summary_of_a_run_that_measured_nothing_has_no_figures() -> None:
    summary = summarize_load(_run())
    assert summary.p99_typical_ms is None and summary.p99_worst_ms is None
    assert summary.error_rate is None and summary.memory_end_bytes is None


def test_an_index_entry_without_the_trend_fields_is_read_again(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    store.save_load(_run(series=[LoadBucket(second=0, completed=1, p99_ms=5)]))
    store.list_loads("pets", limit=10)  # builds the index
    index = tmp_path / "pets" / "loads" / "index.json"
    old = [{k: v for k, v in e.items() if k != "shape"} for e in json.loads(index.read_text())]
    old[0]["p99_worst_ms"] = None
    index.write_text(json.dumps(old))
    [summary] = store.list_loads("pets", limit=10)
    assert summary.shape == "ramp" and summary.p99_worst_ms == 5
    assert json.loads(index.read_text())[0]["shape"] == "ramp"


def test_an_upgrade_fills_the_trend_of_runs_saved_without_it(tmp_path: Path) -> None:
    location = _location(tmp_path)
    store = SqlLoadStore(location)
    store.save_load(_run("old", series=[LoadBucket(second=0, completed=1, p99_ms=5)]))
    store.save_load(_run("broken"))
    with make_engine(location).begin() as connection:
        connection.execute(text("UPDATE load_runs SET trend = NULL"))
        connection.execute(text("UPDATE load_runs SET record = '{}' WHERE load_id = 'broken'"))
    assert {s.shape for s in store.list_loads(limit=10)} == {None}
    upgrade(location)
    found = {s.load_id: s.p99_worst_ms for s in store.list_loads(limit=10)}
    assert found == {"old": 5, "broken": None}
    assert fill_load_trends(location) == 0  # the unreadable one stays as it is


def test_an_upgrade_that_cannot_fill_trends_is_a_migration_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(location: str) -> int:
        raise LoadStoreError("cannot fill load run trends")

    monkeypatch.setattr("hermetic.history.migrate.fill_load_trends", broken)
    with pytest.raises(MigrationError, match="cannot fill load run trends"):
        _location(tmp_path)


def test_a_list_row_cuts_a_long_profile_shape(store: LoadStore) -> None:
    run = _run().model_copy(update={"profile": LoadProfile(shape="x" * 100_000)})
    store.save_load(run)
    [summary] = store.list_loads("pets", limit=10)
    assert summary.shape == "x" * MAX_SHAPE
    assert store.get_load("pets", "r1") == run  # the record keeps what it was given
