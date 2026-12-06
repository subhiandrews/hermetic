"""RunStore contract tests. A database-backed store should pass the same suite."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from pathlib import Path
from typing import cast

import httpx
import pytest
from fastapi.testclient import TestClient

from hermetic.contract.record import (
    MAX_CURL_CHARS,
    MAX_CURLS,
    RECENT_RUNS,
    CanaryReport,
    TestStatus,
)
from hermetic.history import (
    FileRunStore,
    HttpRunStore,
    ResultNotFoundError,
    ResultsPage,
    RunNotFoundError,
    RunRecord,
    RunStore,
    RunStoreError,
    SuiteChange,
    summarize,
)
from hermetic.history.file_store import _ServiceDir
from hermetic.history.migrate import upgrade
from hermetic.history.sql_store import SqlRunStore
from hermetic.web import create_app
from tests.factories import make_record, make_result

StoreFactory = Callable[[Path], RunStore]


def http_store(root: Path) -> RunStore:
    """HttpRunStore against the real web app, over a file store, in process."""
    app = create_app(FileRunStore(root / "runs"), ingest_token="contract-token")
    # Starlette's TestClient is built on its own copy of httpx's client, with the same API.
    client = cast(httpx.Client, TestClient(app, base_url="http://localhost"))
    return HttpRunStore("http://localhost", token="contract-token", client=client)


def sql_store(root: Path) -> RunStore:
    """SqlRunStore on a SQLite file, created by the same migrations a user runs."""
    url = f"sqlite:///{root / 'history.db'}"
    upgrade(url)
    return SqlRunStore(url)


@pytest.fixture(params=["file", "http", "sql"])
def store(request: pytest.FixtureRequest, tmp_path: Path) -> RunStore:
    factories: dict[str, StoreFactory] = {
        "file": lambda root: FileRunStore(root / "runs"),
        "http": http_store,
        "sql": sql_store,
    }
    return factories[request.param](tmp_path)


def test_save_then_get_round_trips(store: RunStore) -> None:
    record = make_record(results=[make_result("passed")])
    store.save(record)
    assert store.get("default", record.run_id) == record


def test_get_unknown_run_raises(store: RunStore) -> None:
    with pytest.raises(RunNotFoundError):
        store.get("default", "nope")


@pytest.mark.parametrize("run_id", ["../secret", "a/b", "index", "", ".hidden"])
def test_get_of_an_id_no_run_can_have_is_not_found(store: RunStore, run_id: str) -> None:
    with pytest.raises(RunNotFoundError):
        store.get("default", run_id)


def test_list_is_empty_for_a_new_store(store: RunStore) -> None:
    assert store.list() == []


def test_list_is_newest_first_with_counts(store: RunStore) -> None:
    older = make_record("old", started_at="2026-01-01T00:00:00+00:00")
    newer = make_record(
        "new",
        started_at="2026-01-02T00:00:00+00:00",
        results=[make_result("passed"), make_result("failed"), make_result("error")],
        changes=[
            SuiteChange(kind="added", test_id="a", reason="r"),
            SuiteChange(kind="modified", test_id="m", reason="r"),
            SuiteChange(kind="dropped", test_id="d", reason="r"),
        ],
    )
    store.save(older)
    store.save(newer)
    summaries = store.list()
    assert [s.run_id for s in summaries] == ["new", "old"]
    assert summaries[0] == summarize(newer)
    assert (summaries[0].passed, summaries[0].failed, summaries[0].errors) == (1, 1, 1)
    assert (summaries[0].added, summaries[0].modified, summaries[0].dropped) == (1, 1, 1)


def test_spec_coverage_and_its_headline_survive_every_store(store: RunStore) -> None:
    covered = {
        "operations": {"covered": 1, "total": 4, "uncovered": ["GET /a"]},
        "responses": {"covered": 3, "total": 4},
        "parameters": {"covered": 0, "total": 0},
        "body_fields": {"covered": 0, "total": 0},
        "security": {"covered": 0, "total": 0},
    }
    with_coverage = make_record("with", spec_coverage=covered)
    store.save(with_coverage)
    store.save(make_record("without"))
    assert store.get("default", "with") == with_coverage
    assert store.get("default", "with").spec_coverage is not None
    assert store.get("default", "without").spec_coverage is None
    by_id = {summary.run_id: summary for summary in store.list()}
    assert (by_id["with"].operations_percent, by_id["with"].responses_percent) == (25.0, 75.0)
    assert (by_id["without"].operations_percent, by_id["without"].responses_percent) == (None, None)


def test_a_run_stored_with_an_out_of_range_axis_still_reads_with_a_clamped_share(
    store: RunStore,
) -> None:
    covered = {
        "operations": {"covered": 5, "total": 2},
        "responses": {"covered": -1, "total": 4},
        "parameters": {"covered": 0, "total": 0},
        "body_fields": {"covered": 0, "total": 0},
        "security": {"covered": 0, "total": 0},
    }
    record = make_record("odd", spec_coverage=covered)
    if isinstance(store, HttpRunStore):  # the server refuses it on the way in
        with pytest.raises(RunStoreError, match="HTTP 422"):
            store.save(record)
        return
    store.save(record)
    assert store.get("default", "odd") == record
    (summary,) = store.list()
    assert (summary.operations_percent, summary.responses_percent) == (100.0, 0.0)
    assert store.coverage("default", "odd").spec == record.spec_coverage


def test_coverage_of_a_run_is_its_spec_coverage_in_every_store(store: RunStore) -> None:
    covered = {
        "operations": {"covered": 1, "total": 4, "uncovered": ["GET /a"], "uncovered_omitted": 2},
        "responses": {"covered": 3, "total": 4, "unknown": 1},
        "parameters": {"covered": 0, "total": 0},
        "parameters_by_location": {"query": {"covered": 1, "total": 2, "uncovered": ["GET /a: q"]}},
        "body_fields": {"covered": 0, "total": 0},
        "security": {"covered": 0, "total": 0},
        "undocumented": ["GET /a -> 418"],
    }
    with_coverage = make_record("with", spec_coverage=covered, results=[make_result("passed")])
    store.save(with_coverage)
    store.save(make_record("without"))
    assert store.coverage("default", "with").spec == with_coverage.spec_coverage
    assert store.coverage("default", "with").spec is not None
    assert store.coverage("default", "without").spec is None


CODE = {
    "source": "lcov:cov.info",
    "tool": "lcov",
    "lines_covered": 6,
    "lines_total": 8,
    "branches_covered": 1,
    "branches_total": 2,
    "files": [{"path": "a.py", "lines_covered": 1, "lines_total": 3}],
    "files_omitted": 4,
}


def test_code_coverage_and_its_headline_survive_every_store(store: RunStore) -> None:
    with_code = make_record("with", code_coverage=CODE, results=[make_result("passed")])
    store.save(with_code)
    store.save(make_record("without"))
    store.save(make_record("broken", code_coverage={"source": "lcov:x", "error": "no report"}))
    assert store.get("default", "with") == with_code
    assert store.get("default", "without").code_coverage is None
    assert store.coverage("default", "with").code == with_code.code_coverage
    assert store.coverage("default", "with").code is not None
    assert store.coverage("default", "without").code is None
    broken = store.coverage("default", "broken").code
    assert broken is not None and broken.error == "no report" and broken.lines_total == 0
    by_id = {summary.run_id: summary for summary in store.list()}
    assert by_id["with"].lines_percent == 75.0
    assert by_id["without"].lines_percent is None
    assert by_id["broken"].lines_percent is None  # a source that failed has no headline


CANARY = {
    "canaries": [
        {
            "kind": "strict",
            "operation": "GET /ping",
            "state": "watched",
            "probes": 4,
            "breaks": [
                {
                    "test_id": "t::bad",
                    "before": 200,
                    "after": None,
                    "detail": "no answer: timeout",
                    "at": "2026-01-01T00:00:00+00:00",
                    "tests_after": 2,
                    "recovered_after": "t::later",
                }
            ],
            "breaks_omitted": 1,
            "tests_after_break": 2,
            "note": "a note",
        },
        {"kind": "tolerant", "state": "unavailable", "reason": "no read of a missing id"},
    ]
}


def test_the_canary_survives_every_store(store: RunStore) -> None:
    with_canary = make_record("with", canary=CANARY, results=[make_result("passed")])
    store.save(with_canary)
    store.save(make_record("without"))
    store.save(make_record("off", canary={"canaries": []}))
    assert store.get("default", "with") == with_canary
    got = store.get("default", "with").canary
    assert got is not None and got.canaries[0].breaks[0].test_id == "t::bad"
    assert got.canaries[1].kind == "tolerant" and got.canaries[1].operation is None
    assert store.get("default", "without").canary is None
    assert store.get("default", "off").canary == CanaryReport()


@pytest.mark.parametrize(
    "service,run_id", [("default", "nope"), ("beta", "r1"), ("../x", "r1"), ("default", "../x")]
)
def test_coverage_of_a_missing_run_is_not_found(store: RunStore, service: str, run_id: str) -> None:
    store.save(make_record("r1"))
    with pytest.raises(RunNotFoundError):
        store.coverage(service, run_id)


@pytest.mark.parametrize(
    "service,run_id", [("default", "nope"), ("beta", "r1"), ("../x", "r1"), ("default", "../x")]
)
def test_canary_of_a_missing_run_is_not_found(store: RunStore, service: str, run_id: str) -> None:
    store.save(make_record("r1"))
    with pytest.raises(RunNotFoundError):
        store.canary(service, run_id)


def test_the_canary_of_a_run_is_served_alone(store: RunStore) -> None:
    store.save(make_record("with", canary=CANARY, results=[make_result("passed")]))
    store.save(make_record("without"))
    got = store.canary("default", "with").canary
    assert got is not None and got.canaries[0].breaks[0].test_id == "t::bad"
    assert store.canary("default", "without").canary is None


def test_saving_the_same_run_id_replaces_it(store: RunStore) -> None:
    store.save(make_record("r1", results=[make_result("failed")]))
    store.save(make_record("r1", results=[make_result("passed")]))
    assert [s.passed for s in store.list()] == [1]
    assert store.get("default", "r1").results[0].status == "passed"


@pytest.mark.parametrize("run_id", ["../x", "a/b", "", ".hidden", "index", "a b"])
def test_run_ids_that_could_name_a_path_are_rejected(store: RunStore, run_id: str) -> None:
    with pytest.raises(RunStoreError):
        store.save(make_record(run_id))
    with pytest.raises(RunStoreError):
        store.get("default", run_id)


def test_runs_are_kept_per_service_and_the_same_id_can_repeat(store: RunStore) -> None:
    alpha = make_record("r1", service="alpha", target="http://alpha")
    beta = make_record("r1", service="beta", target="http://beta")
    store.save(alpha)
    store.save(beta)
    assert store.get("alpha", "r1") == alpha and store.get("beta", "r1") == beta
    assert [s.target for s in store.list("alpha")] == ["http://alpha"]
    assert store.list("gamma") == []


def test_list_without_a_service_covers_every_service_newest_first(store: RunStore) -> None:
    store.save(make_record("a1", service="alpha", started_at="2026-01-01T00:00:00+00:00"))
    store.save(make_record("b1", service="beta", started_at="2026-01-03T00:00:00+00:00"))
    store.save(make_record("a2", service="alpha", started_at="2026-01-02T00:00:00+00:00"))
    assert [(s.service, s.run_id) for s in store.list()] == [
        ("beta", "b1"),
        ("alpha", "a2"),
        ("alpha", "a1"),
    ]


def test_services_lists_each_with_its_run_count_and_latest_run(store: RunStore) -> None:
    assert store.services() == []
    store.save(make_record("a1", service="alpha", started_at="2026-01-01T00:00:00+00:00"))
    store.save(make_record("a2", service="alpha", started_at="2026-01-02T00:00:00+00:00"))
    store.save(make_record("b1", service="beta"))
    found = store.services()
    assert [(s.service, s.runs, s.latest.run_id) for s in found] == [
        ("alpha", 2, "a2"),
        ("beta", 1, "b1"),
    ]


def test_a_service_carries_its_newest_runs_and_no_more_than_the_limit(store: RunStore) -> None:
    total = RECENT_RUNS + 2
    for n in range(total):
        store.save(make_record(f"r{n:02d}", started_at=f"2026-01-01T00:{n:02d}:00+00:00"))
    (found,) = store.services()
    assert found.runs == total
    assert len(found.recent) == RECENT_RUNS
    assert found.recent[0] == found.latest and found.latest.run_id == f"r{total - 1:02d}"
    assert found.recent[-1].run_id == f"r{total - RECENT_RUNS:02d}"  # the oldest still shown


@pytest.mark.parametrize("service", ["../x", "Alpha", "", "a/b"])
def test_a_run_cannot_be_looked_up_under_an_invalid_service(store: RunStore, service: str) -> None:
    store.save(make_record("r1"))
    with pytest.raises(RunNotFoundError):
        store.get(service, "r1")
    assert store.list(service) == []


def test_a_run_of_the_wrong_service_is_not_found(store: RunStore) -> None:
    store.save(make_record("r1", service="alpha"))
    with pytest.raises(RunNotFoundError):
        store.get("beta", "r1")


def test_a_record_cannot_name_an_invalid_service() -> None:
    with pytest.raises(ValueError, match="service"):
        make_record("r1", service="../escape")


def test_a_record_from_before_services_existed_reads_as_the_default_service() -> None:
    legacy = make_record("r1").model_dump(mode="json", exclude={"service", "schema_version"})
    record = RunRecord.model_validate(legacy)
    assert (record.service, record.schema_version) == ("default", 1)


# --- history written before services existed (flat <root>/<run_id>.json) ---


def write_flat(root: Path, run_id: str) -> None:
    root.mkdir(parents=True, exist_ok=True)
    legacy = make_record(run_id).model_dump(mode="json", exclude={"service", "schema_version"})
    (root / f"{run_id}.json").write_text(json.dumps(legacy))


def test_flat_history_moves_under_the_default_service_on_first_use(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    write_flat(root, "old1")
    write_flat(root, "old2")
    (root / "index.json").write_text("[]")  # the old index no longer describes the layout
    store = FileRunStore(root)
    assert sorted(s.run_id for s in store.list("default")) == ["old1", "old2"]
    assert store.get("default", "old1").service == "default"
    assert sorted(p.name for p in root.iterdir()) == ["default"]
    assert [s.service for s in store.services()] == ["default"]


def test_a_run_the_default_service_already_has_stays_put_and_is_not_overwritten(
    tmp_path: Path,
) -> None:
    root = tmp_path / "runs"
    FileRunStore(root).save(make_record("same", target="http://kept"))
    write_flat(root, "same")
    assert FileRunStore(root).get("default", "same").target == "http://kept"
    assert (root / "same.json").exists()


def test_a_run_left_under_both_names_by_an_interrupted_move_keeps_only_the_new_one(
    tmp_path: Path,
) -> None:
    # The link into default/ happened, the removal of the root name did not.
    root = tmp_path / "runs"
    write_flat(root, "r1")
    (root / "default").mkdir()
    os.link(root / "r1.json", root / "default" / "r1.json")
    assert [s.run_id for s in FileRunStore(root).list("default")] == ["r1"]
    assert not (root / "r1.json").exists() and (root / "default" / "r1.json").exists()


def test_only_run_records_and_the_old_index_are_touched(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    others = {
        "package.json": '{"name": "not-a-run"}',
        "config.json": "[]",
        ".hidden.json": "{}",
        "bad.json": "{",
        "index.json": '{"not": "an index"}',
    }
    for name, text in others.items():
        (root / name).write_text(text)
    (root / "binary.json").write_bytes(b"\xff\xfe")
    assert FileRunStore(root).list() == []
    assert not (root / "default").exists()  # nothing to move, so nothing was created
    for name, text in others.items():
        assert (root / name).read_text() == text


def test_a_run_record_with_a_name_that_is_not_a_run_id_is_left_alone(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    root.mkdir()
    record = make_record("r1").model_dump_json()
    (root / ".r1.json").write_text(record)
    assert FileRunStore(root).list() == [] and (root / ".r1.json").exists()


def test_migration_happens_once_per_store_and_a_failure_is_logged_not_raised(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    root = tmp_path / "runs"
    write_flat(root, "old1")
    (root / "default").write_text("a file where the service directory should be")
    store = FileRunStore(root)
    with caplog.at_level(logging.WARNING, logger="hermetic.history"):
        assert store.list() == []  # the store still answers, without the runs it cannot move
        store.list()
    assert caplog.text.count("could not be moved under 'default'") == 1  # once, not per call
    (root / "default").unlink()
    later = FileRunStore(root)  # the next process tries again
    assert [s.run_id for s in later.list()] == ["old1"]
    write_flat(root, "late")
    assert [s.run_id for s in later.list()] == ["old1"]  # a finished migration is not repeated


def test_migration_falls_back_to_a_rename_where_hard_links_are_not_allowed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    write_flat(root, "old1")

    def no_links(src: object, dst: object) -> None:
        raise PermissionError("hard links are not supported here")

    monkeypatch.setattr("hermetic.history.file_store.os.link", no_links)
    assert [s.run_id for s in FileRunStore(root).list()] == ["old1"]
    assert not (root / "old1.json").exists()


def test_the_rename_fallback_does_not_overwrite_a_run_the_default_service_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    FileRunStore(root).save(make_record("same", target="http://kept"))
    write_flat(root, "same")

    def no_links(src: object, dst: object) -> None:
        raise PermissionError("hard links are not supported here")

    monkeypatch.setattr("hermetic.history.file_store.os.link", no_links)
    assert FileRunStore(root).get("default", "same").target == "http://kept"
    assert (root / "same.json").exists()


@pytest.mark.parametrize("step", ["link", "replace"])
def test_a_file_another_process_already_moved_is_skipped_quietly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    root = tmp_path / "runs"
    write_flat(root, "old1")

    def vanished(src: object, dst: object) -> None:
        raise FileNotFoundError

    def no_links(src: object, dst: object) -> None:
        raise PermissionError("hard links are not supported here")

    if step == "link":
        monkeypatch.setattr("hermetic.history.file_store.os.link", vanished)
    else:
        monkeypatch.setattr("hermetic.history.file_store.os.link", no_links)
        monkeypatch.setattr("hermetic.history.file_store.os.replace", vanished)
    assert FileRunStore(root).list() == []  # no error: the other process has the run


def test_the_history_directory_may_not_exist_yet(tmp_path: Path) -> None:
    store = FileRunStore(tmp_path / "nope")
    assert store.list() == [] and store.services() == []


def test_a_service_directory_without_runs_is_not_listed(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    (root / "empty").mkdir(parents=True)
    (root / "Not A Service").mkdir()
    store = FileRunStore(root)
    store.save(make_record("r1", service="alpha"))
    assert [s.service for s in store.services()] == ["alpha"]


# --- FileRunStore specifics: layout, index rebuild, corrupt files, I/O failure ---


def test_file_layout_is_one_json_per_run_plus_index(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    FileRunStore(root).save(make_record("r1"))
    assert [p.name for p in root.iterdir()] == ["default"]
    assert sorted(p.name for p in (root / "default").iterdir()) == ["index.json", "r1.json"]
    assert json.loads((root / "default" / "index.json").read_text())[0]["run_id"] == "r1"


def test_an_index_from_before_spec_coverage_still_reads(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    store = FileRunStore(root)
    store.save(make_record("r1"))
    index = root / "default" / "index.json"
    entries = json.loads(index.read_text())
    for entry in entries:
        del entry["operations_percent"], entry["responses_percent"]
    index.write_text(json.dumps(entries))
    (summary,) = FileRunStore(root).list()
    assert summary.operations_percent is None and summary.responses_percent is None


def test_an_index_from_before_code_coverage_still_reads(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    store = FileRunStore(root)
    store.save(make_record("r1"))
    index = root / "default" / "index.json"
    entries = json.loads(index.read_text())
    for entry in entries:
        del entry["lines_percent"]
    index.write_text(json.dumps(entries))
    (summary,) = FileRunStore(root).list()
    assert summary.lines_percent is None


@pytest.mark.parametrize("damage", [None, "not json", '[{"run_id": 1}]'])
def test_missing_or_corrupt_index_is_rebuilt_from_run_files(
    tmp_path: Path, damage: str | None
) -> None:
    root = tmp_path / "runs"
    store = FileRunStore(root)
    store.save(make_record("r1"))
    if damage is None:
        (root / "default" / "index.json").unlink()
    else:
        (root / "default" / "index.json").write_text(damage)
    assert [s.run_id for s in store.list()] == ["r1"]


def test_rebuild_skips_corrupt_and_oddly_named_files(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    store = FileRunStore(root)
    store.save(make_record("good"))
    (root / "default" / "index.json").unlink()
    (root / "default" / "bad.json").write_text("{")
    (root / "default" / ".odd.json").write_text("{}")
    assert [s.run_id for s in store.list()] == ["good"]


def test_get_corrupt_run_raises_store_error(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    (root / "default").mkdir(parents=True)
    (root / "default" / "bad.json").write_text('{"run_id": "bad"}')
    with pytest.raises(RunStoreError, match="corrupt"):
        FileRunStore(root).get("default", "bad")


def test_get_undecodable_run_raises_store_error(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    (root / "default").mkdir(parents=True)
    (root / "default" / "bin.json").write_bytes(b"\xff\xfe")
    with pytest.raises(RunStoreError, match="cannot read"):
        FileRunStore(root).get("default", "bin")


def test_save_wraps_io_errors(tmp_path: Path) -> None:
    blocker = tmp_path / "runs"
    blocker.write_text("a file where the directory should be")
    with pytest.raises(RunStoreError, match="cannot write"):
        FileRunStore(blocker).save(make_record("r1"))


def test_failed_write_leaves_no_temp_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "runs"
    store = FileRunStore(root)

    def boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr("hermetic.history.file_store.os.replace", boom)
    with pytest.raises(RunStoreError):
        store.save(make_record("r1"))
    assert list((root / "default").iterdir()) == []


def test_a_failed_index_write_does_not_hide_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileRunStore(tmp_path / "runs")
    store.save(make_record("r1"))

    def boom(self: _ServiceDir, summaries: object) -> None:
        raise OSError("index write failed")

    with monkeypatch.context() as patch:
        patch.setattr(_ServiceDir, "_write_index", boom)
        with pytest.raises(RunStoreError):
            store.save(make_record("r2"))
    assert sorted(s.run_id for s in store.list()) == ["r1", "r2"]


def test_an_interrupt_between_the_two_writes_does_not_hide_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileRunStore(tmp_path / "runs")
    store.save(make_record("r1"))

    def interrupted(self: _ServiceDir, summaries: object) -> None:
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(_ServiceDir, "_write_index", interrupted)
        with pytest.raises(KeyboardInterrupt):
            store.save(make_record("r2"))
    assert sorted(s.run_id for s in store.list()) == ["r1", "r2"]


def test_a_rebuilt_index_is_written_back(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    store = FileRunStore(root)
    store.save(make_record("r1"))
    (root / "default" / "index.json").unlink()
    assert [s.run_id for s in store.list()] == ["r1"]
    assert json.loads((root / "default" / "index.json").read_text())[0]["run_id"] == "r1"


def test_a_rebuild_that_cannot_be_saved_still_lists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    store = FileRunStore(root)
    store.save(make_record("r1"))
    (root / "default" / "index.json").write_text("not json")

    def refuse(self: _ServiceDir, summaries: object) -> None:
        raise OSError("read-only")

    monkeypatch.setattr(_ServiceDir, "_write_index", refuse)  # independent of the user's rights
    assert [s.run_id for s in store.list()] == ["r1"]


def test_a_valid_index_that_lacks_a_run_is_repaired(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    store = FileRunStore(root)
    store.save(make_record("r1"))
    stale = (root / "default" / "index.json").read_text()
    store.save(make_record("r2"))
    (root / "default" / "index.json").write_text(stale)  # the last writer of a race, without r2
    (root / "default" / "broken.json").write_text("{")  # a corrupt run file is skipped
    assert sorted(s.run_id for s in store.list()) == ["r1", "r2"]
    assert "r2" in (root / "default" / "index.json").read_text()


def test_a_save_after_a_lost_update_keeps_every_run(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    store = FileRunStore(root)
    store.save(make_record("r1"))
    stale = (root / "default" / "index.json").read_text()
    store.save(make_record("r2"))
    (root / "default" / "index.json").write_text(stale)
    store.save(make_record("r3"))
    assert sorted(s.run_id for s in store.list()) == ["r1", "r2", "r3"]


@pytest.mark.parametrize("run_id", ["Index", "INDEX"])
def test_the_reserved_index_name_is_rejected_in_any_case(tmp_path: Path, run_id: str) -> None:
    with pytest.raises(RunStoreError):
        FileRunStore(tmp_path / "runs").save(make_record(run_id))


def test_an_unreadable_run_file_does_not_rewrite_the_index_on_every_read(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    store = FileRunStore(root)
    store.save(make_record("r1"))
    (root / "default" / "broken.json").write_text("{")
    before = (root / "default" / "index.json").stat().st_mtime_ns
    assert [s.run_id for s in store.list()] == ["r1"]
    assert [s.run_id for s in store.list()] == ["r1"]
    assert (root / "default" / "index.json").stat().st_mtime_ns == before


def test_an_unreadable_run_file_is_parsed_once_until_it_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "runs"
    store = FileRunStore(root)
    store.save(make_record("r1"))
    (root / "default" / "broken.json").write_text("{")
    reads: list[str] = []
    original = _ServiceDir.get

    def counting_get(self: _ServiceDir, run_id: str) -> RunRecord:
        reads.append(run_id)
        return original(self, run_id)

    monkeypatch.setattr(_ServiceDir, "get", counting_get)
    store.list()
    store.list()
    assert reads == ["broken"]  # not parsed again on the second read
    broken = root / "default" / "broken.json"
    stamp = broken.stat().st_mtime_ns
    broken.write_text(make_record("broken").model_dump_json())
    os.utime(broken, ns=(stamp + 10**9, stamp + 10**9))  # coarse clocks can repeat a timestamp
    assert sorted(s.run_id for s in store.list()) == ["broken", "r1"]
    assert reads == ["broken", "broken"]  # a changed file is tried again


def test_a_run_file_that_vanishes_mid_scan_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileRunStore(tmp_path / "runs")
    store.save(make_record("r1"))
    # the directory listing names a file that is gone by the time it is read
    monkeypatch.setattr(_ServiceDir, "_run_ids", lambda self: ["r1", "ghost"])
    assert [s.run_id for s in store.list()] == ["r1"]


def results_record(**overrides: object) -> RunRecord:
    """Ten results in a fixed order: ids with `::` and `/`, every status, causes and curls."""
    results = [
        make_result("passed", test_id="tests/test_a.py::test_ok"),
        make_result(
            "failed",
            test_id="tests/test_a.py::test_boom[a/b c%]",
            message="boom",
            curl="curl -X GET http://svc/boom",
            cause="service",
            cause_detail="GET /boom answered 500",
            cause_operation="boom",
            cause_status=500,
            cause_signature="KeyError",
            trace_id="a" * 32,
            started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:00:01+00:00",
            warnings=["slow"],
            exchanges=[
                {
                    "method": "GET",
                    "url": "http://svc/boom",
                    "request_headers": {},
                    "request_body": None,
                    "status_code": 500,
                    "response_headers": {},
                    "response_body": "x" * 50,
                    "duration_ms": 2.0,
                }
            ],
            logs=[{"source": "docker:api", "text": "trace"}],
        ),
        make_result("skipped", test_id="tests/test_b.py::test_skip", message="not yet"),
        make_result(
            "error",
            test_id="tests/test_b.py::test_setup",
            curl="curl http://svc/setup",
            cause="test",
        ),
        make_result("failed", test_id="tests/test_c.py::test_no_curl", cause="service"),
        make_result("passed", test_id="tests/test_c.py::test_ok2"),
        make_result(
            "failed",
            test_id="tests/test_c.py::test_expect",
            curl="curl http://svc/expect",
            cause="expectation",
        ),
        make_result("passed", test_id="tests/test_d.py::test_ok3"),
        make_result("failed", test_id="tests/test_d.py::test_unlabelled", curl="curl http://u"),
        make_result("skipped", test_id="tests/test_d.py::test_skip2"),
    ]
    return make_record("r1", results=results, **overrides)


def names(page: ResultsPage) -> list[str]:
    return [item.test_id.rsplit("::", 1)[-1] for item in page.items]


def test_results_page_is_in_run_order_without_payloads(store: RunStore) -> None:
    record = results_record()
    store.save(record)
    page = store.results("default", "r1", limit=100)
    assert [item.position for item in page.items] == list(range(10))
    assert [item.test_id for item in page.items] == [r.test_id for r in record.results]
    assert (page.total, page.offset, page.limit) == (10, 0, 100)
    assert (page.counts.passed, page.counts.failed, page.counts.error, page.counts.skipped) == (
        3,
        4,
        1,
        2,
    )
    boom = page.items[1]
    assert boom.message == "boom" and boom.cause == "service" and boom.cause_status == 500
    assert boom.cause_signature == "KeyError" and boom.trace_id == "a" * 32
    assert boom.cause_operation == "boom" and boom.cause_detail == "GET /boom answered 500"
    assert boom.started_at == "2026-01-01T00:00:00+00:00"
    assert not {"exchanges", "logs", "curl", "warnings"} & set(boom.model_dump())


def test_results_filter_by_status_and_cause_and_count_the_whole_run(store: RunStore) -> None:
    store.save(results_record())
    failing = store.results("default", "r1", statuses=["failed", "error"], limit=100)
    assert names(failing) == [
        "test_boom[a/b c%]",
        "test_setup",
        "test_no_curl",
        "test_expect",
        "test_unlabelled",
    ]
    assert failing.total == 5 and failing.counts.passed == 3  # counts ignore the filter
    skipped = store.results("default", "r1", statuses=["skipped"], limit=100)
    assert names(skipped) == ["test_skip", "test_skip2"]
    service = store.results("default", "r1", cause="service", limit=100)
    assert names(service) == ["test_boom[a/b c%]", "test_no_curl"] and service.total == 2
    both = store.results("default", "r1", statuses=["error"], cause="service", limit=100)
    assert both.items == [] and both.total == 0 and both.counts.error == 1
    assert store.results("default", "r1", statuses=[], limit=100).total == 10  # empty: any


def test_results_are_paged(store: RunStore) -> None:
    store.save(results_record())
    failing: list[TestStatus] = ["failed", "error"]
    pages = [
        store.results("default", "r1", statuses=failing, limit=2, offset=offset)
        for offset in (0, 2, 4, 40)
    ]
    assert [len(p.items) for p in pages] == [2, 2, 1, 0]
    assert all(p.total == 5 for p in pages)
    assert [i.position for p in pages for i in p.items] == [1, 3, 4, 6, 8]
    assert (pages[1].offset, pages[1].limit) == (2, 2)


def test_results_of_a_run_without_results(store: RunStore) -> None:
    store.save(make_record("empty"))
    page = store.results("default", "empty", limit=10)
    assert page.items == [] and page.total == 0 and page.counts.passed == 0


@pytest.mark.parametrize(
    "service,run_id", [("default", "nope"), ("beta", "r1"), ("../x", "r1"), ("default", "../x")]
)
def test_results_of_a_missing_run_are_not_found(store: RunStore, service: str, run_id: str) -> None:
    store.save(results_record())
    with pytest.raises(RunNotFoundError):
        store.results(service, run_id, limit=10)
    with pytest.raises(RunNotFoundError):
        store.result(service, run_id, "tests/test_a.py::test_ok")
    with pytest.raises(RunNotFoundError):
        store.curls(service, run_id)


def test_one_result_comes_back_in_full(store: RunStore) -> None:
    record = results_record()
    store.save(record)
    for expected in record.results:
        assert store.result("default", "r1", expected.test_id) == expected
    boom = store.result("default", "r1", "tests/test_a.py::test_boom[a/b c%]")
    assert boom.exchanges[0].response_body == "x" * 50 and boom.logs[0].text == "trace"
    assert boom.curl == "curl -X GET http://svc/boom" and boom.warnings == ["slow"]


@pytest.mark.parametrize("test_id", ["", "nope", "tests/test_a.py::TEST_OK", "tests/test_a.py"])
def test_a_result_the_run_does_not_have_is_not_found(store: RunStore, test_id: str) -> None:
    store.save(results_record())
    with pytest.raises(ResultNotFoundError):
        store.result("default", "r1", test_id)


def test_curls_are_those_of_failed_and_errored_tests_that_have_one(store: RunStore) -> None:
    store.save(results_record())
    found = store.curls("default", "r1")
    assert [(c.test_id.rsplit("::", 1)[-1], c.cause, c.curl) for c in found.items] == [
        ("test_boom[a/b c%]", "service", "curl -X GET http://svc/boom"),
        ("test_setup", "test", "curl http://svc/setup"),
        ("test_expect", "expectation", "curl http://svc/expect"),
        ("test_unlabelled", None, "curl http://u"),
    ]
    assert found.total == 4 and found.truncated is False
    by_cause = store.curls("default", "r1", "service")
    assert [c.curl for c in by_cause.items] == ["curl -X GET http://svc/boom"]
    assert by_cause.total == 1
    assert store.curls("default", "r1", "schema").items == []


def test_curls_of_a_passing_run_are_empty(store: RunStore) -> None:
    store.save(make_record("ok", results=[make_result("passed", curl="curl http://x")]))
    found = store.curls("default", "ok")
    assert (found.items, found.total, found.truncated) == ([], 0, False)


def test_curls_are_capped_in_number_and_say_so(store: RunStore) -> None:
    count = MAX_CURLS + 5
    results = [
        make_result("failed", test_id=f"t::{n:04d}", curl=f"curl http://x/{n}")
        for n in range(count)
    ]
    store.save(make_record("many", results=results))
    found = store.curls("default", "many")
    assert len(found.items) == MAX_CURLS and found.total == count and found.truncated is True
    assert found.items[0].test_id == "t::0000"
    assert found.items[-1].test_id == f"t::{MAX_CURLS - 1:04d}"


def test_curls_are_capped_in_size_and_stay_a_prefix(store: RunStore) -> None:
    big = "c" * (MAX_CURL_CHARS // 2 + 1)
    results = [
        make_result("failed", test_id="t::a", curl="curl a"),
        make_result("failed", test_id="t::b", curl=big),
        make_result("failed", test_id="t::c", curl=big),
        make_result("failed", test_id="t::d", curl="curl d"),  # small, but after one left out
    ]
    store.save(make_record("big", results=results))
    found = store.curls("default", "big")
    assert [c.test_id for c in found.items] == ["t::a", "t::b"]
    assert found.total == 4 and found.truncated is True
