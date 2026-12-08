"""Which bodies and log lines a stored record keeps (`--keep-bodies`)."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from typer.testing import CliRunner

from hermetic import cli
from hermetic.contract.load import LoadExemplar, LoadProfile, LoadRun
from hermetic.contract.record import Exchange, LogExcerpt, Outage, RunRecord, TestResult
from hermetic.history import FileRunStore
from hermetic.history.file_load_store import FileLoadStore
from hermetic.history.importer import import_runs
from hermetic.keep import KEEP_CHOICES, parse_keep, trim_load, trim_run
from hermetic.report.curl import build_curl
from hermetic.web import create_app
from tests.factories import make_record

PERSON = "Ada Lovelace, 12 St James Square"
TOKEN = "ingest-token-9c1-ingest-token-9c1"
LOGS = [LogExcerpt(source="docker:api", text=PERSON)]


def _exchange(status: int = 201, *, body: str | None = PERSON) -> Exchange:
    return Exchange(
        method="POST",
        url="http://localhost:8080/pets",
        request_headers={"content-type": "application/json"},
        request_body=body,
        status_code=status,
        response_headers={},
        response_body=body,
        duration_ms=1.0,
    )


def _result(test_id: str, status: str, exchange: Exchange | None = None) -> TestResult:
    sent = exchange or _exchange()
    failed = status in ("failed", "error")
    return TestResult(
        test_id=test_id,
        operation_id=None,
        status=status,  # type: ignore[arg-type]
        duration_ms=1.0,
        message=None,
        exchanges=[sent],
        curl=build_curl(sent) if failed else None,
        logs=LOGS if failed else [],
    )


def _run_record() -> RunRecord:
    outage = Outage(
        test_id="t::passed",
        operation_id=None,
        request=_exchange(),
        curl=build_curl(_exchange()),
        unanswered=1,
        failed=0,
        failed_tests=[],
        started_at=None,
        answered_again_at=None,
        logs=LOGS,
    )
    return make_record(
        results=[_result("t::passed", "passed"), _result("t::failed", "failed")],
        outages=[outage],
    )


def _load_run() -> LoadRun:
    def kept(reason: str, status: int) -> LoadExemplar:
        sent = _exchange(status)
        return LoadExemplar(reason=reason, exchange=sent, curl=build_curl(sent))

    return LoadRun(
        load_id="r1",
        service="pets",
        kind="stress",
        target="http://localhost:8080",
        started_at="2026-12-06T10:00:00+00:00",
        budget_s=60,
        profile=LoadProfile(shape="ramp"),
        exemplars=[kept("first 503", 503), kept("slowest", 200)],
        log_excerpts=LOGS,
    )


def test_by_default_only_what_explains_a_failure_is_kept() -> None:
    record = trim_run(_run_record(), "failures")
    passed, failed = record.results
    assert PERSON not in passed.model_dump_json()
    assert passed.exchanges[0].request_body_dropped and passed.exchanges[0].response_body_dropped
    assert failed == _run_record().results[1]
    assert record.outages == _run_record().outages


def test_none_keeps_no_body_or_log_line_even_in_a_curl() -> None:
    record = trim_run(_run_record(), "none")
    assert "Ada" not in record.model_dump_json()
    curl = record.results[1].curl
    assert curl is not None and curl.endswith("# the request body was not kept")
    assert record.outages[0].curl == curl


def test_all_keeps_the_record_as_it_is() -> None:
    assert trim_run(_run_record(), "all") == _run_record()
    assert trim_load(_load_run(), "all") == _load_run()


def test_a_request_with_no_body_is_left_as_it_was() -> None:
    sent = _exchange(body=None)
    record = make_record(results=[_result("t::failed", "failed", sent)])
    (result,) = trim_run(record, "none").results
    assert result.exchanges == [sent] and result.curl == build_curl(sent)


def test_a_curl_with_no_request_to_rebuild_it_from_is_dropped() -> None:
    result = TestResult(
        test_id="t",
        operation_id=None,
        status="failed",
        duration_ms=1,
        message=None,
        exchanges=[],
        curl="curl -d x http://x",
    )
    assert trim_run(make_record(results=[result]), "none").results[0].curl is None


def test_the_slowest_request_of_a_load_run_loses_its_body_when_it_succeeded() -> None:
    trimmed = trim_load(_load_run(), "failures")
    failed, slowest = trimmed.exemplars
    assert failed.exchange.response_body == PERSON
    assert slowest.exchange.response_body is None and "Ada" not in str(slowest.curl)
    assert trimmed.log_excerpts == LOGS


def test_none_keeps_nothing_of_a_load_run() -> None:
    assert "Ada" not in trim_load(_load_run(), "none").model_dump_json()


def test_the_choice_is_one_of_three_and_empty_is_the_default() -> None:
    assert [parse_keep(c) for c in KEEP_CHOICES] == list(KEEP_CHOICES)
    assert parse_keep("") == "failures"
    with pytest.raises(ValueError, match="one of failures, all, none: some"):
        parse_keep("some")


def test_an_import_stores_what_the_choice_allows(tmp_path: Path) -> None:
    source, destination = FileRunStore(tmp_path / "from"), FileRunStore(tmp_path / "to")
    source.save(_run_record())
    import_runs(source, destination)
    (summary,) = destination.list()
    stored = destination.get(summary.service, summary.run_id)
    assert stored.results[0].exchanges[0].response_body is None


@pytest.mark.parametrize(("keep", "kept"), [("failures", False), ("all", True)])
def test_the_server_keeps_what_it_was_told_whatever_was_sent(
    tmp_path: Path, keep: str, kept: bool
) -> None:
    store, loads = FileRunStore(tmp_path), FileLoadStore(tmp_path)
    app = create_app(store, ingest_token=TOKEN, loads=loads, keep=parse_keep(keep))
    client = TestClient(app, base_url="http://localhost")
    headers = {"Authorization": f"Bearer {TOKEN}", "Content-Type": "application/json"}
    record, load = _run_record(), _load_run()
    for service, path, body in ((record.service, "runs", record), ("pets", "loads", load)):
        answer = client.post(
            f"/api/services/{service}/{path}", content=body.model_dump_json(), headers=headers
        )
        assert answer.status_code == 201, answer.text
    passed = store.get(record.service, record.run_id).results[0]
    assert (passed.exchanges[0].response_body == PERSON) is kept
    assert (loads.get_load("pets", "r1").exemplars[1].exchange.response_body == PERSON) is kept


@pytest.mark.parametrize(
    "arguments",
    [
        ["run", "--target", "http://localhost", "--keep-bodies", "some"],
        ["load", "--target", "http://localhost", "--keep-bodies", "some"],
        ["serve", "--keep-bodies", "some"],
        ["db", "import", ".", "--database-url", "sqlite://", "--keep-bodies", "some"],
    ],
)
def test_a_choice_that_does_not_exist_is_refused_before_anything(arguments: list[str]) -> None:
    result = CliRunner().invoke(cli.app, arguments)
    assert result.exit_code == 2 and "one of failures, all, none" in result.output
