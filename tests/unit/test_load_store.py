"""The file store of load runs, and the summary a list shows."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from hermetic.contract.load import (
    MAX_FINDINGS,
    LoadBucket,
    LoadFinding,
    LoadProfile,
    LoadRun,
    summarize_load,
)
from hermetic.history.file_load_store import FileLoadStore
from hermetic.history.load_store import LoadNotFoundError, LoadStore, LoadStoreError


def _run(
    load_id: str = "20261206T100000Z-abc123",
    *,
    service: str = "pets",
    started_at: str = "2026-12-06T10:00:00+00:00",
    series: list[LoadBucket] | None = None,
    findings: list[LoadFinding] | None = None,
    **overrides: object,
) -> LoadRun:
    fields: dict[str, object] = {"kind": "stress", "target": "http://localhost:8080", **overrides}
    return LoadRun(
        load_id=load_id,
        service=service,
        started_at=started_at,
        budget_s=300,
        profile=LoadProfile(shape="ramp"),
        series=series or [],
        findings=findings or [],
        **fields,  # type: ignore[arg-type]
    )


def test_a_saved_load_run_reads_back_the_same(tmp_path: Path) -> None:
    store: LoadStore = FileLoadStore(tmp_path)
    run = _run(findings=[LoadFinding(kind="breakpoint", title="breaks at 120 rps")])
    store.save_load(run)
    assert store.get_load("pets", run.load_id) == run


def test_saving_again_replaces_the_run(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    store.save_load(_run())
    store.save_load(_run().model_copy(update={"partial": True}))
    assert store.get_load("pets", "20261206T100000Z-abc123").partial is True
    assert len(store.list_loads("pets", limit=10)) == 1


def test_the_load_run_sits_beside_the_service_runs(tmp_path: Path) -> None:
    FileLoadStore(tmp_path).save_load(_run())
    assert (tmp_path / "pets" / "loads" / "20261206T100000Z-abc123.json").is_file()


def test_an_invalid_service_or_id_is_refused_on_save(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    with pytest.raises(LoadStoreError, match="service"):  # the model refuses it too: see below
        store.save_load(_run().model_copy(update={"service": "../x"}))
    with pytest.raises(LoadStoreError, match="load id"):
        store.save_load(_run("../x"))
    assert not list(tmp_path.iterdir())


def test_a_failed_write_is_a_store_error(tmp_path: Path) -> None:
    (tmp_path / "pets").write_text("a file where the directory should be")
    with pytest.raises(LoadStoreError, match="cannot write"):
        FileLoadStore(tmp_path).save_load(_run())


@pytest.mark.parametrize(
    ("service", "load_id"), [("pets", "missing"), ("../x", "a"), ("pets", "..")]
)
def test_a_load_run_that_cannot_exist_is_not_found(
    tmp_path: Path, service: str, load_id: str
) -> None:
    with pytest.raises(LoadNotFoundError):
        FileLoadStore(tmp_path).get_load(service, load_id)


def test_an_unreadable_or_corrupt_file_is_a_store_error(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    directory = tmp_path / "pets" / "loads"
    directory.mkdir(parents=True)
    (directory / "isdir.json").mkdir()
    (directory / "binary.json").write_bytes(b"\xff\xfe")
    (directory / "corrupt.json").write_text("{}")
    with pytest.raises(LoadStoreError, match="cannot read"):
        store.get_load("pets", "isdir")
    with pytest.raises(LoadStoreError, match="cannot read"):
        store.get_load("pets", "binary")
    with pytest.raises(LoadStoreError, match="corrupt"):
        store.get_load("pets", "corrupt")


def test_a_list_is_newest_first_across_services_and_cut_at_the_limit(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    store.save_load(_run("a", started_at="2026-12-06T10:00:00+00:00"))
    store.save_load(_run("b", service="cart", started_at="2026-12-06T11:00:00+00:00"))
    store.save_load(_run("c", started_at="2026-12-06T12:00:00+00:00"))
    assert [s.load_id for s in store.list_loads(limit=10)] == ["c", "b", "a"]
    assert [s.load_id for s in store.list_loads("pets", limit=10)] == ["c", "a"]
    assert [s.load_id for s in store.list_loads(limit=2)] == ["c", "b"]


def test_a_list_skips_a_corrupt_file_and_an_invalid_service(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    store.save_load(_run("a"))
    (tmp_path / "pets" / "loads" / "bad.json").write_text("not json")
    (tmp_path / "Not A Service").mkdir()
    assert [s.load_id for s in store.list_loads(limit=10)] == ["a"]
    assert store.list_loads("../x", limit=10) == []


def test_a_list_with_no_history_is_empty(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path / "nothing")
    assert store.list_loads(limit=10) == []
    assert store.list_loads("pets", limit=10) == []


def test_the_summary_names_the_first_finding_and_the_best_clean_second() -> None:
    run = _run(
        series=[
            LoadBucket(second=0, completed=40),
            LoadBucket(second=1, completed=90),
            LoadBucket(second=2, completed=300, errors={"503": 12}),
        ],
        findings=[LoadFinding(kind="breakpoint", title="breaks at 120 rps")],
    )
    summary = summarize_load(run)
    assert summary.peak_rps == 90
    assert summary.first_finding == "breaks at 120 rps"
    assert summary.findings == 1
    assert summary.stopped_because == "completed"


def test_a_summary_without_series_or_findings() -> None:
    summary = summarize_load(_run())
    assert (summary.peak_rps, summary.first_finding, summary.findings) == (0, None, 0)


def test_the_model_refuses_a_service_that_cannot_be_a_directory_name() -> None:
    with pytest.raises(ValidationError):
        _run(service="../x")


def test_the_model_refuses_a_list_past_its_cap() -> None:
    too_many = [LoadFinding(kind="k", title="t")] * (MAX_FINDINGS + 1)
    with pytest.raises(ValidationError):
        _run(findings=too_many)


def test_a_list_skips_a_stray_and_a_vanished_file(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    store.save_load(_run("a"))
    directory = tmp_path / "pets" / "loads"
    (directory / "index.json").write_text("{}")  # not a valid load id
    (directory / "my run.json").write_text("{}")
    (directory / "gone.json").symlink_to(directory / "nowhere")  # listed, then unreadable
    assert [s.load_id for s in store.list_loads(limit=10)] == ["a"]


def test_a_list_orders_by_start_time_whatever_the_order_of_writing(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    for n, minute in enumerate(("10", "12", "11")):  # written out of order
        store.save_load(_run(f"r{n}", started_at=f"2026-12-06T10:{minute}:00+00:00"))
    assert [s.load_id for s in store.list_loads(limit=10)] == ["r1", "r2", "r0"]
    assert [s.load_id for s in store.list_loads(limit=1)] == ["r1"]


def test_a_list_reads_the_index_and_no_run_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileLoadStore(tmp_path)
    for n in range(3):
        store.save_load(_run(f"r{n}", started_at=f"2026-12-06T10:0{n}:00+00:00"))
    store.list_loads(limit=10)  # builds the index
    read: list[str] = []
    original = FileLoadStore.get_load

    def spy(self: FileLoadStore, service: str, load_id: str) -> LoadRun:
        read.append(load_id)
        return original(self, service, load_id)

    monkeypatch.setattr(FileLoadStore, "get_load", spy)
    assert [s.load_id for s in store.list_loads(limit=10)] == ["r2", "r1", "r0"]
    assert read == []


def test_the_index_is_repaired_from_the_run_files(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    for n in range(3):
        store.save_load(_run(f"r{n}", started_at=f"2026-12-06T10:0{n}:00+00:00"))
    assert not (tmp_path / "pets" / "loads" / "index.json").exists()  # built by the first listing
    store.list_loads(limit=10)
    index = tmp_path / "pets" / "loads" / "index.json"
    assert index.is_file()
    (tmp_path / "pets" / "loads" / "r1.json").unlink()  # a run removed by hand
    assert [s.load_id for s in store.list_loads(limit=10)] == ["r2", "r0"]
    index.write_text("not json")  # corrupt
    assert [s.load_id for s in store.list_loads(limit=10)] == ["r2", "r0"]
    index.unlink()  # missing
    assert [s.load_id for s in store.list_loads(limit=10)] == ["r2", "r0"]
    (tmp_path / "pets" / "loads" / "r9.json").write_text(  # a run the index does not know
        _run("r9", started_at="2026-12-06T11:00:00+00:00").model_dump_json()
    )
    assert store.list_loads(limit=1)[0].load_id == "r9"


def test_a_saved_run_replaces_its_entry_in_the_index(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    store.save_load(_run("r0"))
    store.list_loads(limit=10)
    store.save_load(_run("r0", partial=True))
    (summary,) = store.list_loads(limit=10)
    assert summary.partial is True


def test_a_list_still_works_when_the_index_cannot_be_written(tmp_path: Path) -> None:
    store = FileLoadStore(tmp_path)
    store.save_load(_run("r0"))
    directory = tmp_path / "pets" / "loads"
    (directory / "index.json").mkdir()  # a folder where the index file should be
    assert [s.load_id for s in store.list_loads(limit=10)] == ["r0"]
    store.save_load(_run("r1"))  # saving does not fail over the index either
    assert (directory / "r1.json").is_file()


def test_a_re_save_whose_index_update_fails_leaves_no_old_summary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = FileLoadStore(tmp_path)
    store.save_load(_run("r0"))
    store.list_loads(limit=10)  # the index now holds r0, not partial

    def fail(directory: Path, summaries: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(FileLoadStore, "_write_index", staticmethod(fail))
    store.save_load(_run("r0", partial=True))
    monkeypatch.undo()
    (summary,) = store.list_loads(limit=10)
    assert summary.partial is True  # the index was dropped and rebuilt from the file


@pytest.mark.parametrize(
    ("field", "value"),
    [("kind", "Stress"), ("kind", "a b"), ("stopped_because", "x-y"), ("parent_run_id", "a/b")],
)
def test_the_model_refuses_a_name_that_is_not_one(field: str, value: str) -> None:
    body = _run().model_dump() | {field: value}
    with pytest.raises(ValidationError):
        LoadRun.model_validate(body)


@pytest.mark.parametrize(
    "field",
    ["kind", "started_at", "stopped_because", "parent_run_id", "target"],
)
def test_the_model_refuses_a_text_field_wider_than_its_column(field: str) -> None:
    # The database columns are as wide as these limits, so what the file store accepts the SQL
    # store accepts too, and a longer value is refused here, where the message is clear.
    kwargs: dict[str, object] = {field: "x" * 3000}
    with pytest.raises(ValidationError):
        _run(**kwargs)  # type: ignore[arg-type]


def test_the_model_refuses_free_text_and_small_lists_past_their_limits() -> None:
    with pytest.raises(ValidationError):
        LoadFinding(kind="k", title="t" * 301)
    with pytest.raises(ValidationError):
        LoadFinding(kind="k", title="t", detail="d" * 2001)
    with pytest.raises(ValidationError):
        LoadFinding(kind="k", title="t", evidence=["e"] * 51)
    with pytest.raises(ValidationError):
        LoadBucket(second=0, errors={str(n): 1 for n in range(51)})


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_the_model_refuses_a_number_a_database_cannot_keep(value: float) -> None:
    with pytest.raises(ValidationError):
        LoadBucket(second=0, p99_ms=value)


def test_a_non_finite_exemplar_duration_and_a_long_load_id_are_refused() -> None:
    body = _run().model_dump(mode="python")
    exchange: dict[str, object] = {
        "method": "GET",
        "url": "http://x",
        "request_headers": {},
        "request_body": None,
        "status_code": 200,
        "response_headers": {},
        "response_body": None,
        "duration_ms": float("nan"),
    }
    with pytest.raises(ValidationError):
        LoadRun.model_validate({**body, "exemplars": [{"reason": "r", "exchange": exchange}]})
    with pytest.raises(ValidationError):
        LoadRun.model_validate({**body, "load_id": "a" * 129})
