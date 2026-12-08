"""`hermetic db`: create, upgrade and fill the history database."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import text
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.contract.load import LoadExemplar, LoadProfile, LoadRun
from hermetic.contract.record import Exchange
from hermetic.history import FileRunStore
from hermetic.history.file_load_store import FileLoadStore
from hermetic.history.importer import import_runs
from hermetic.history.load_store import LoadStoreError
from hermetic.history.migrate import head_revision, upgrade
from hermetic.history.sql_load_store import SqlLoadStore
from hermetic.history.sql_store import SqlRunStore, make_engine
from hermetic.history.store import RunStoreError
from tests.factories import make_record, make_result

runner = CliRunner()


def database(tmp_path: Path) -> str:
    return f"sqlite:///{tmp_path / 'history.db'}"


def test_upgrade_creates_the_tables_and_says_so_then_reports_up_to_date(tmp_path: Path) -> None:
    url = database(tmp_path)
    first = runner.invoke(app, ["db", "upgrade", "--database-url", url])
    assert first.exit_code == 0, first.output
    assert f"revision {head_revision()} (was empty)" in first.output
    second = runner.invoke(app, ["db", "upgrade", "--database-url", url])
    assert second.exit_code == 0 and "up to date" in second.output


def test_the_database_url_may_come_from_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HERMETIC_DATABASE_URL", database(tmp_path))
    assert runner.invoke(app, ["db", "upgrade"]).exit_code == 0
    assert runner.invoke(app, ["db", "status"]).exit_code == 0


def test_status_exits_non_zero_until_the_database_is_upgraded(tmp_path: Path) -> None:
    url = database(tmp_path)
    behind = runner.invoke(app, ["db", "status", "--database-url", url])
    assert behind.exit_code == 1
    assert "none" in behind.output and "hermetic db upgrade" in behind.output
    upgrade(url)
    current = runner.invoke(app, ["db", "status", "--database-url", url])
    assert current.exit_code == 0 and head_revision() in current.output


def test_a_newer_releases_database_passes_upgrade_and_status(tmp_path: Path) -> None:
    url = database(tmp_path)
    upgrade(url)
    with make_engine(url).begin() as connection:
        connection.execute(text("UPDATE alembic_version SET version_num = '9999'"))
    for command, said in (("upgrade", "left as it is"), ("status", "newer Hermetic")):
        result = runner.invoke(app, ["db", command, "--database-url", url])
        assert result.exit_code == 0 and said in result.output


@pytest.mark.parametrize("command", ["upgrade", "status"])
def test_an_unreachable_database_is_an_error_not_a_traceback(tmp_path: Path, command: str) -> None:
    url = f"sqlite:///{tmp_path / 'missing-dir' / 'x.db'}"
    result = runner.invoke(app, ["db", command, "--database-url", url])
    assert result.exit_code == 1
    assert "error:" in result.output and "Traceback" not in result.output


def write_history(root: Path) -> FileRunStore:
    store = FileRunStore(root)
    store.save(make_record("a1", service="alpha", results=[make_result("passed")]))
    store.save(make_record("a2", service="alpha", started_at="2026-01-02T00:00:00+00:00"))
    store.save(make_record("b1", service="beta", results=[make_result("failed")]))
    return store


def test_import_copies_every_run_and_can_be_repeated(tmp_path: Path) -> None:
    files = write_history(tmp_path / "runs")
    url = database(tmp_path)
    upgrade(url)
    for _ in range(2):
        result = runner.invoke(app, ["db", "import", str(tmp_path / "runs"), "--database-url", url])
        assert result.exit_code == 0, result.output
        assert "imported 3 runs from 2 services" in result.output
    sql = SqlRunStore(url)
    assert sql.list() == files.list()
    assert sql.get("beta", "b1") == files.get("beta", "b1")


def test_import_into_a_database_nobody_initialised_says_so(tmp_path: Path) -> None:
    write_history(tmp_path / "runs")
    result = runner.invoke(
        app, ["db", "import", str(tmp_path / "runs"), "--database-url", database(tmp_path)]
    )
    assert result.exit_code == 1 and "hermetic db upgrade" in result.output


def test_importing_an_empty_history_copies_nothing(tmp_path: Path) -> None:
    url = database(tmp_path)
    upgrade(url)
    result = import_runs(FileRunStore(tmp_path / "none"), SqlRunStore(url))
    assert (result.runs, result.services) == (0, frozenset())


def test_a_run_that_is_listed_but_unreadable_does_not_stop_the_import(tmp_path: Path) -> None:
    files = write_history(tmp_path / "runs")
    (tmp_path / "runs" / "alpha" / "a2.json").write_text("{not json")  # indexed, then corrupted
    url = database(tmp_path)
    upgrade(url)
    with pytest.raises(RunStoreError):
        files.get("alpha", "a2")
    result = import_runs(files, SqlRunStore(url))
    assert (result.runs, len(result.services), result.skipped) == (2, 2, 1)
    assert {s.run_id for s in SqlRunStore(url).list()} == {"a1", "b1"}


def test_the_import_says_how_many_runs_it_could_not_read(tmp_path: Path) -> None:
    write_history(tmp_path / "runs")
    (tmp_path / "runs" / "alpha" / "a2.json").write_text("{not json")
    url = database(tmp_path)
    upgrade(url)
    result = runner.invoke(app, ["db", "import", str(tmp_path / "runs"), "--database-url", url])
    assert result.exit_code == 0 and "imported 2 runs" in result.output
    assert "skipped 1 runs" in result.output


def make_load(load_id: str, service: str) -> LoadRun:
    return LoadRun(
        load_id=load_id,
        service=service,
        kind="stress",
        target="http://localhost:8080",
        started_at="2026-12-01T00:00:00+00:00",
        budget_s=60,
        profile=LoadProfile(shape="ramp"),
    )


def test_import_copies_load_runs_and_can_be_repeated(tmp_path: Path) -> None:
    write_history(tmp_path / "runs")
    files = FileLoadStore(tmp_path / "runs")
    files.save_load(make_load("l1", "alpha"))
    files.save_load(make_load("l2", "gamma"))  # a service with load runs and no test run
    url = database(tmp_path)
    upgrade(url)
    for _ in range(2):
        result = runner.invoke(app, ["db", "import", str(tmp_path / "runs"), "--database-url", url])
        assert result.exit_code == 0, result.output
        assert "imported 3 runs and 2 load runs from 3 services" in result.output
    sql = SqlLoadStore(url)
    assert sql.list_loads(limit=10) == files.list_loads(limit=10)
    assert sql.get_load("gamma", "l2") == files.get_load("gamma", "l2")


def test_an_unreadable_load_run_does_not_stop_the_import(tmp_path: Path) -> None:
    files = FileLoadStore(tmp_path / "runs")
    files.save_load(make_load("l1", "alpha"))
    files.save_load(make_load("l2", "alpha"))
    (tmp_path / "runs" / "alpha" / "loads" / "l2.json").write_text("{not json")
    url = database(tmp_path)
    upgrade(url)
    result = runner.invoke(app, ["db", "import", str(tmp_path / "runs"), "--database-url", url])
    assert result.exit_code == 0, result.output
    assert "imported 0 runs and 1 load runs" in result.output
    assert "skipped 1 load runs" in result.output
    assert [s.load_id for s in SqlLoadStore(url).list_loads(limit=10)] == ["l1"]


def test_import_keeps_of_a_load_run_only_what_keep_bodies_allows(tmp_path: Path) -> None:
    sent = Exchange(
        method="GET",
        url="http://localhost:8080/pets",
        status_code=503,
        request_headers={},
        request_body=None,
        response_headers={},
        response_body="Ada Lovelace",
        duration_ms=1.0,
    )
    exemplar = LoadExemplar(reason="first 503", exchange=sent, curl="curl http://localhost:8080")
    run = make_load("l1", "alpha").model_copy(update={"exemplars": [exemplar]})
    FileLoadStore(tmp_path / "runs").save_load(run)
    url = database(tmp_path)
    upgrade(url)
    args = ["db", "import", str(tmp_path / "runs"), "--database-url", url, "--keep-bodies", "none"]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "Ada" not in SqlLoadStore(url).get_load("alpha", "l1").model_dump_json()


@pytest.mark.parametrize(("load_id", "service"), [("other", "alpha"), ("l2", "beta")])
def test_a_load_record_that_does_not_match_its_file_is_skipped(
    tmp_path: Path, load_id: str, service: str
) -> None:
    FileLoadStore(tmp_path / "runs").save_load(make_load("l1", "alpha"))
    odd = tmp_path / "runs" / "alpha" / "loads" / "l2.json"
    odd.write_text(make_load(load_id, service).model_dump_json())
    url = database(tmp_path)
    upgrade(url)
    result = runner.invoke(app, ["db", "import", str(tmp_path / "runs"), "--database-url", url])
    assert result.exit_code == 0, result.output
    assert "skipped 1 load runs" in result.output
    assert [s.load_id for s in SqlLoadStore(url).list_loads(limit=10)] == ["l1"]


def test_a_failed_import_says_that_running_it_again_is_safe(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_history(tmp_path / "runs")
    FileLoadStore(tmp_path / "runs").save_load(make_load("l1", "alpha"))
    url = database(tmp_path)
    upgrade(url)

    def fail(self: SqlLoadStore, run: LoadRun) -> None:
        raise LoadStoreError("the database went away")

    monkeypatch.setattr(SqlLoadStore, "save_load", fail)
    result = runner.invoke(app, ["db", "import", str(tmp_path / "runs"), "--database-url", url])
    assert result.exit_code == 1
    assert "the database went away" in result.output
    assert "running it again is safe" in result.output


def test_a_purge_leaves_the_run_that_a_mismatched_file_names(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    store.save_load(make_load("l1", "alpha").model_copy(update={"started_at": "2030-01-01"}))
    (tmp_path / "alpha" / "loads" / "l2.json").write_text(
        make_load("l1", "alpha").model_dump_json()
    )
    assert store.purge_before(datetime(2029, 1, 1, tzinfo=UTC)) == 0
    assert store.get_load("alpha", "l1").started_at == "2030-01-01"
