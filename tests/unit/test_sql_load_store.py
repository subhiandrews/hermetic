"""The load store contract, run against both stores, and what is particular to the SQL one."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from hermetic.contract.load import LoadBucket, LoadFinding, LoadProfile, LoadRun
from hermetic.history.file_load_store import FileLoadStore
from hermetic.history.load_store import LoadNotFoundError, LoadStore, LoadStoreError
from hermetic.history.migrate import upgrade
from hermetic.history.sql_load_store import SqlLoadStore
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
