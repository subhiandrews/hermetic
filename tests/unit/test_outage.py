"""When the target stops answering: the request it began with, how far it reached, the logs."""

from __future__ import annotations

import json
import socket
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.execute import execute_suite
from hermetic.execute.outage import (
    MAX_OUTAGE_TESTS,
    MAX_OUTAGES,
    attach_outage_logs,
    find_outages,
)
from hermetic.execute.plugin import _Recording
from hermetic.history.models import Exchange, Outage, RunRecord, TestResult
from hermetic.logs import BUILTIN_LOG_SOURCES, LogLine, LogRead, LogSource, attach_logs
from hermetic.logs.attach import LogBudget
from hermetic.net import origin_of
from hermetic.report.html_sink import render_html
from hermetic.report.markdown import outages_heading, render_markdown
from hermetic.web.app import STATIC_DIR
from tests.factories import make_record

runner = CliRunner()
START = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def moment(seconds: float) -> str:
    return (START + timedelta(seconds=seconds)).isoformat()


def exchange(path: str, outcome: int | str, *, at: float | None = None) -> Exchange:
    """A request that got a status, or none for the reason named."""
    answered = isinstance(outcome, int)
    return Exchange.model_validate(
        {
            "method": "GET",
            "url": f"http://svc{path}",
            "request_headers": {"accept": "*/*"},
            "request_body": None,
            "status_code": outcome if answered else None,
            "response_headers": {},
            "response_body": None,
            "duration_ms": 1.0,
            "no_response": None if answered else outcome,
            "sent_at": None if at is None else moment(at),
        }
    )


def result(
    name: str, status: str, exchanges: list[Exchange], *, at: float | None = None
) -> TestResult:
    return TestResult.model_validate(
        {
            "test_id": f"test_api.py::{name}",
            "operation_id": f"op_{name}",
            "status": status,
            "duration_ms": 1.0,
            "message": None,
            "exchanges": exchanges,
            "curl": None,
            "started_at": None if at is None else moment(at),
            "finished_at": None if at is None else moment(at + 0.5),
        }
    )


def crash_and_recovery() -> list[TestResult]:
    return [
        result("before", "passed", [exchange("/ok", 200, at=0.1)], at=0),
        # the test that crashes the service is written to accept the drop, so it passes
        result("crash", "passed", [exchange("/panic", "dropped", at=1.1)], at=1),
        result("next", "failed", [exchange("/a", "dropped", at=2.1)], at=2),
        result("down", "failed", [exchange("/b", "unreachable", at=3.1)], at=3),
        result("down_too", "error", [exchange("/c", "unreachable", at=4.1)], at=4),
        result("back", "passed", [exchange("/d", 200, at=5.1), exchange("/e", 200)], at=5),
    ]


# --- finding them ---


def test_an_outage_names_the_request_it_began_with_and_how_far_it_reached() -> None:
    (outage,) = find_outages(crash_and_recovery())
    assert (outage.test_id, outage.operation_id) == ("test_api.py::crash", "op_crash")
    assert (outage.request.url, outage.request.no_response) == ("http://svc/panic", "dropped")
    assert outage.curl == "curl -sS -i -X GET -H 'accept: */*' http://svc/panic"
    assert (outage.unanswered, outage.failed) == (4, 3)
    # the crashing test passed, so it is not among those that failed
    assert outage.failed_tests == [
        "test_api.py::next",
        "test_api.py::down",
        "test_api.py::down_too",
    ]
    assert (outage.started_at, outage.answered_again_at) == (moment(1.1), moment(5.1))


def test_a_run_with_every_request_answered_has_no_outage() -> None:
    results = [result("a", "failed", [exchange("/x", 500)], at=0), result("b", "passed", [], at=1)]
    assert find_outages(results) == []


@pytest.mark.parametrize("kind", ["timeout", "other"])
def test_a_slow_or_odd_request_starts_no_outage(kind: str) -> None:
    # a slow answer is not a missing service
    assert find_outages([result("slow", "failed", [exchange("/slow", kind)], at=0)]) == []


def test_an_older_record_says_nothing_of_why_so_it_has_no_outage() -> None:
    old = exchange("/x", 200).model_copy(update={"status_code": None})
    assert find_outages([result("old", "failed", [old], at=0)]) == []


def test_a_timeout_inside_an_outage_neither_ends_nor_counts() -> None:
    results = [
        result("crash", "failed", [exchange("/panic", "dropped", at=1)], at=1),
        result("slow", "failed", [exchange("/slow", "timeout", at=2)], at=2),
        result("down", "failed", [exchange("/b", "unreachable", at=3)], at=3),
    ]
    (outage,) = find_outages(results)
    assert (outage.unanswered, outage.failed, outage.answered_again_at) == (2, 2, None)


def test_a_target_that_never_answers_again_is_said_so() -> None:
    results = crash_and_recovery()[:4]
    (outage,) = find_outages(results)
    assert (outage.unanswered, outage.answered_again_at) == (3, None)


def test_a_target_down_from_the_first_request_is_an_outage_of_the_whole_run() -> None:
    results = [result(f"t{n}", "failed", [exchange("/x", "unreachable")], at=n) for n in range(3)]
    (outage,) = find_outages(results)
    assert (outage.test_id, outage.unanswered, outage.failed) == ("test_api.py::t0", 3, 3)
    # no request time (an exchange without one): the test's start stands in
    assert outage.started_at == moment(0)


def test_each_time_the_target_goes_quiet_is_its_own_outage() -> None:
    results = [
        result("a", "failed", [exchange("/1", "dropped", at=1), exchange("/2", 200, at=1.2)], at=1),
        result("b", "passed", [exchange("/3", 200, at=2)], at=2),
        result("c", "failed", [exchange("/4", "dropped", at=3)], at=3),
        result("d", "passed", [exchange("/5", 200)], at=4),
    ]
    first, second = find_outages(results)
    assert (first.test_id, first.unanswered, first.answered_again_at) == (
        "test_api.py::a",
        1,
        moment(1.2),
    )
    # the request that was answered carries no time of its own: its test's start stands in
    assert (second.test_id, second.answered_again_at) == ("test_api.py::c", moment(4))


def test_a_test_with_several_unanswered_requests_fails_once() -> None:
    twice = [exchange("/1", "dropped"), exchange("/2", "unreachable")]
    (outage,) = find_outages([result("a", "failed", twice, at=0)])
    assert (outage.unanswered, outage.failed, outage.failed_tests) == (2, 1, ["test_api.py::a"])


def test_a_service_that_flaps_all_run_long_is_a_bounded_number_of_outages() -> None:
    flap = [exchange("/x", "dropped"), exchange("/y", 200)]
    results = [result(f"t{n}", "failed", flap, at=n) for n in range(MAX_OUTAGES + 3)]
    assert len(find_outages(results)) == MAX_OUTAGES


def test_the_tests_named_for_an_outage_are_bounded_and_all_are_counted() -> None:
    many = MAX_OUTAGE_TESTS + 4
    results = [
        result(f"t{n}", "failed", [exchange("/x", "unreachable")], at=n) for n in range(many)
    ]
    (outage,) = find_outages(results)
    assert (outage.failed, len(outage.failed_tests)) == (many, MAX_OUTAGE_TESTS)


# --- the logs around one ---


class Printed:
    """A source that says the same thing whenever it is asked, and remembers the asking."""

    asked: list[tuple[datetime, datetime]] = []  # noqa: RUF012

    def __init__(self, where: str = "api") -> None:
        self.where = where

    def read(self, since: datetime, until: datetime) -> LogRead:
        Printed.asked.append((since, until))
        return LogRead([LogLine(None, "panic: boom, token HUNTER2SECRET")])


def test_logs_are_read_from_the_crashing_tests_start_to_the_request_answered() -> None:
    Printed.asked = []
    results = crash_and_recovery()
    (outage,) = attach_outage_logs(
        find_outages(results), results, {"docker:api": Printed()}, {"HUNTER2SECRET"}, LogBudget()
    )
    # from the start of the test (what led up to it) to the answer (its restart), and no
    # further: what follows belongs to the tests after it
    assert Printed.asked == [(START + timedelta(seconds=1), START + timedelta(seconds=5.1))]
    (excerpt,) = outage.logs
    assert (excerpt.source, excerpt.text) == ("docker:api", "panic: boom, token [REDACTED]")


def test_with_no_answer_again_logs_are_read_to_a_moment_after_the_last_test() -> None:
    Printed.asked = []
    results = crash_and_recovery()[:4]
    attach_outage_logs(
        find_outages(results), results, {"docker:api": Printed()}, set(), LogBudget()
    )
    assert Printed.asked == [(START + timedelta(seconds=1), START + timedelta(seconds=4.5))]


def test_without_sources_or_times_an_outage_has_no_logs() -> None:
    Printed.asked = []
    results = crash_and_recovery()
    found = find_outages(results)
    assert attach_outage_logs(found, results, {}, set(), LogBudget()) == found
    untimed = [result("a", "failed", [exchange("/x", "unreachable")])]
    (outage,) = attach_outage_logs(
        find_outages(untimed), untimed, {"docker:api": Printed()}, set(), LogBudget()
    )
    assert outage.logs == [] and Printed.asked == []


class Hangs:
    """A source that cannot be read, and counts how often it was asked."""

    def __init__(self) -> None:
        self.asked = 0

    def read(self, since: datetime, until: datetime) -> LogRead:
        self.asked += 1
        raise RuntimeError("docker did not finish within 10 seconds")


def test_the_outages_and_the_failing_tests_read_logs_within_one_budget() -> None:
    # a source that fails for the outage is not asked again for the failing tests, and what
    # the outage keeps counts towards the run's total
    Printed.asked = []
    results = crash_and_recovery()
    broken = Hangs()
    sources: dict[str, LogSource] = {"docker:api": broken, "docker:db": Printed()}
    budget = LogBudget()
    (outage,) = attach_outage_logs(find_outages(results), results, sources, set(), budget)
    assert outage.logs[0].error == "docker did not finish within 10 seconds"
    assert budget.unreadable == {"docker:api"}
    assert budget.kept == len("panic: boom, token HUNTER2SECRET")
    attached = attach_logs(results, sources, set(), budget)
    assert broken.asked == 1
    failing = [r for r in attached if r.status in ("failed", "error")]
    assert {r.logs[0].error for r in failing} == {
        "this source failed earlier in the run and was not asked again"
    }
    assert all(r.logs[1].text for r in failing)  # the other source is still read


# --- noting why a request got no response ---


def closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def write_suite(tmp_path: Path, source: str) -> Path:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(source)
    return suite


CRASHING_SUITE = """
import httpx
import pytest

def test_ok(hermetic_client):
    assert hermetic_client.get("/ok").status_code == 200

def test_crash(hermetic_client):
    with pytest.raises(httpx.HTTPError):
        hermetic_client.get("/drop")

def test_after(hermetic_client):
    assert hermetic_client.get("/drop").status_code == 200

def test_back(hermetic_client):
    assert hermetic_client.get("/ok").status_code == 200
"""


def test_a_dropped_connection_is_recorded_as_one(server: str, tmp_path: Path) -> None:
    before = datetime.now(UTC)
    results = execute_suite(write_suite(tmp_path, CRASHING_SUITE), server)
    by_name = {r.test_id.rpartition("::")[2]: r for r in results}
    (dropped,) = by_name["test_crash"].exchanges
    assert (dropped.status_code, dropped.no_response) == (None, "dropped")
    assert dropped.duration_ms > 0
    (answered,) = by_name["test_ok"].exchanges
    assert (answered.status_code, answered.no_response) == (200, None)
    assert before <= datetime.fromisoformat(answered.sent_at or "") <= datetime.now(UTC)


def test_a_target_nobody_listens_on_is_unreachable(tmp_path: Path) -> None:
    suite = write_suite(tmp_path, "def test_a(hermetic_client):\n    hermetic_client.get('/x')\n")
    (failed,) = execute_suite(suite, f"http://127.0.0.1:{closed_port()}")
    assert failed.exchanges[0].no_response == "unreachable"


def test_a_request_that_runs_out_of_time_is_a_timeout(server: str, tmp_path: Path) -> None:
    suite = write_suite(
        tmp_path, "def test_a(hermetic_client):\n    hermetic_client.get('/slow')\n"
    )
    (failed,) = execute_suite(suite, server, timeout=0.2)
    assert failed.exchanges[0].no_response == "timeout"


def test_another_transport_error_is_other_and_one_never_recorded_is_ignored(server: str) -> None:
    recording = _Recording({origin_of(server)})
    request = httpx.Request("GET", f"{server}/x")
    recording.on_no_response(request, httpx.UnsupportedProtocol("?"))  # before any recording
    assert recording.exchanges == []
    recording.on_request(request)
    recording.on_no_response(request, httpx.UnsupportedProtocol("?"))
    assert recording.exchanges[0].no_response == "other"


def test_a_connection_cut_while_the_body_was_read_is_still_an_answer(server: str) -> None:
    # the status had arrived: the target answered, so this must not start an outage
    recording = _Recording({origin_of(server)})
    request = httpx.Request("GET", f"{server}/x")
    recording.on_request(request)
    recording.on_response(httpx.Response(200, request=request))
    answered = recording.exchanges[0]
    recording.on_no_response(request, httpx.RemoteProtocolError("peer closed connection"))
    assert recording.exchanges[0] == answered
    assert (answered.status_code, answered.no_response) == (200, None)


# --- in a run, its record and its reports ---


@pytest.fixture
def printed(monkeypatch: pytest.MonkeyPatch) -> None:
    Printed.asked = []
    monkeypatch.setitem(BUILTIN_LOG_SOURCES, "docker", Printed)


def test_execute_suite_fills_the_list_it_is_given(server: str, tmp_path: Path) -> None:
    outages: list[Outage] = []
    execute_suite(write_suite(tmp_path, CRASHING_SUITE), server, outages=outages)
    (outage,) = outages
    assert outage.test_id.endswith("::test_crash") and outage.request.url == f"{server}/drop"
    assert (outage.unanswered, outage.failed) == (2, 1)
    assert outage.failed_tests[0].endswith("::test_after")
    assert outage.answered_again_at is not None and outage.logs == []


def test_a_run_records_and_reports_the_outage_before_the_failures(
    server: str, tmp_path: Path, printed: None
) -> None:
    reports = tmp_path / "reports"
    run = runner.invoke(
        app,
        [
            "run", str(write_suite(tmp_path, CRASHING_SUITE)), "--target", server,
            "--service", "svc", "--history-dir", str(tmp_path / "h"),
            "--report-dir", str(reports), "--report", "markdown", "--report", "html",
            "--report", "json", "--logs", "docker=api",
        ],
    )  # fmt: skip
    assert run.exit_code == 1, run.output
    record = json.loads(next(reports.glob("*.json")).read_text())
    (outage,) = record["outages"]
    assert outage["request"]["no_response"] == "dropped"
    assert outage["logs"][0]["text"] == "panic: boom, token HUNTER2SECRET"
    text = next(reports.glob("*.md")).read_text()
    assert text.index("## The service stopped answering") < text.index("## Failures")
    assert f"GET {server}/drop got no answer" in text
    assert "<h2>The service stopped answering</h2>" in next(reports.glob("*.html")).read_text()


def record_with(outage: dict[str, Any]) -> RunRecord:
    return make_record("r1", outages=[outage])


def an_outage(**changes: object) -> dict[str, Any]:
    (found,) = find_outages(crash_and_recovery())
    logs = [
        {"source": "docker:api", "text": "<b>panic</b>: boom"},
        {"source": "docker:db", "text": "", "error": "docker logs failed"},
    ]
    return found.model_dump(mode="json") | {"logs": logs} | changes


def test_markdown_tells_an_outage_as_a_trace() -> None:
    text = render_markdown(record_with(an_outage()))
    assert "### During test\\_api.py::crash\nOperation: op\\_crash" in text
    assert (
        "GET http://svc/panic got no answer: the connection was dropped before an answer. "
        "The 3 request\\(s\\) after it got no answer either. "
        "3 test\\(s\\) failed on a request left unanswered. "
        f"The service answered again at {moment(5.1)}."
    ) in text.replace("\\+", "+")
    assert "The request:\n\n```\ncurl -sS -i -X GET -H 'accept: */*' http://svc/panic\n```" in text
    assert "- test\\_api.py::next\n- test\\_api.py::down\n- test\\_api.py::down\\_too\n" in text
    assert f"Service logs (docker:api, {moment(1.1)} to {moment(5.1)}):" in text
    assert "```\n<b>panic</b>: boom\n```" in text
    assert "Not read: docker logs failed" in text
    assert "## Failures" not in text  # the record here holds no failing result


def test_reports_say_when_the_service_never_came_back_and_how_many_more_failed() -> None:
    quiet = an_outage(
        answered_again_at=None,
        unanswered=1,
        failed=7,
        operation_id=None,
        request=exchange("/x", "unreachable").model_dump(mode="json"),
    )
    text = render_markdown(record_with(quiet))
    assert "got no answer: nothing accepted the connection. 7 test" in text
    assert "The service did not answer again before the run ended." in text
    assert "after it got no answer either" not in text and "Operation:" not in text
    assert "- and 4 more" in text
    assert "to the end of the run):" in text
    page = render_html(record_with(quiet))
    assert "<li>and 4 more</li>" in page and "<p>Operation:" not in page
    alone = an_outage(failed=0, failed_tests=[], logs=[])
    assert "Tests that failed" not in render_markdown(record_with(alone))
    assert "Tests that failed" not in render_html(record_with(alone))


def test_one_dropped_request_answered_after_is_not_told_as_the_service_stopping() -> None:
    blip = an_outage(unanswered=1, failed=1, failed_tests=["test_api.py::crash"], logs=[])
    sentence = (
        "GET http://svc/panic got no answer: the connection was dropped before an answer. "
        f"The test failed on it. The next request was answered, at {moment(5.1)}, "
        "so the service did not stay down."
    )
    text = render_markdown(record_with(blip))
    assert "## A request got no answer" in text and "stopped answering" not in text
    assert sentence in text.replace("\\", "")
    assert "after it got no answer either" not in text and "Tests that failed" not in text
    page = render_html(record_with(blip))
    assert "<h2>A request got no answer</h2>" in page and "stopped answering" not in page
    assert sentence in page and "Tests that failed" not in page
    passed = render_markdown(record_with(an_outage(unanswered=1, failed=0, failed_tests=[])))
    assert "The test failed on it." not in passed and "did not stay down" in passed


def test_one_longer_outage_among_short_ones_keeps_the_stopped_heading() -> None:
    blip = an_outage(unanswered=1, failed=0, failed_tests=[], logs=[])
    record = make_record("r1", outages=[blip, an_outage()])
    assert "## The service stopped answering" in render_markdown(record)
    assert "<h2>The service stopped answering</h2>" in render_html(record)
    # One request that never got an answer before the run ended is a stop, not a blip.
    gone = make_record("r1", outages=[an_outage(unanswered=1, answered_again_at=None)])
    assert "## The service stopped answering" in render_markdown(gone)


def test_the_page_tells_one_dropped_request_by_the_same_rule() -> None:
    script = (STATIC_DIR / "app.js").read_text()
    assert "return outage.unanswered === 1 && Boolean(outage.answered_again_at);" in script
    assert '"A request got no answer" : "The service stopped answering"' in script
    assert "so the service did not stay down." in script
    assert "outage.failed_tests.length > 0 && !single" in script
    assert 'el("h2", {}, outagesHeading(outages))' in script


def test_html_tells_an_outage_escaped() -> None:
    page = render_html(record_with(an_outage()))
    assert "<h3>During test_api.py::crash</h3><p>Operation: op_crash</p>" in page
    assert "<p>The request:</p><pre>curl -sS -i -X GET" in page
    assert "<li>test_api.py::next</li>" in page
    assert "<pre>&lt;b&gt;panic&lt;/b&gt;: boom</pre>" in page and "<b>" not in page


def test_no_outages_is_not_read_as_a_single_dropped_request() -> None:
    assert outages_heading([]) == "The service stopped answering"


def test_a_record_from_before_outages_existed_still_reads_and_reports() -> None:
    old = make_record("r1").model_dump(mode="json", exclude={"outages"})
    record = RunRecord.model_validate(old)
    assert record.outages == []
    assert "stopped answering" not in render_markdown(record)
    assert "stopped answering" not in render_html(record)


def test_the_page_shows_outages_before_the_tabs_and_tolerates_a_record_without_them() -> None:
    script = (STATIC_DIR / "app.js").read_text()
    assert "const outages = run.outages ?? [];" in script
    assert script.index("outages.map(outageView)") < script.index("    tablist,\n    panel,")
    assert "The service stopped answering" in script
    assert "A request got no answer" in script
