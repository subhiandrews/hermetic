"""W3C trace context: the header each request carries, the id each result keeps, and the log
lines that carry one."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from hermetic.execute import execute_suite
from hermetic.execute.outage import attach_outage_logs, find_outages
from hermetic.history.models import LineMark, LogExcerpt, Outage, RunRecord, TestResult
from hermetic.logs import LogLine, LogRead, attach_logs
from hermetic.logs.attach import LogBudget
from hermetic.report.html_sink import render_html
from hermetic.report.markdown import render_markdown
from hermetic.trace import mark_lines, new_trace_id, send_trace, traceparent
from hermetic.web.app import STATIC_DIR
from tests.factories import make_record

TRACEPARENT = re.compile(r"^00-([0-9a-f]{32})-([0-9a-f]{16})-01$")
OWN = "4bf92f3577b34da6a3ce929d0e0e4736"
OTHER = "0af7651916cd43dd8448eb211c80319c"


def test_a_trace_id_is_32_hex_digits_and_a_header_is_version_00_and_sampled() -> None:
    trace = new_trace_id()
    assert re.fullmatch(r"[0-9a-f]{32}", trace)
    found = TRACEPARENT.match(traceparent(trace))
    assert found is not None and found.group(1) == trace


def test_an_all_zero_id_is_never_used(monkeypatch: pytest.MonkeyPatch) -> None:
    # The standard reads an all-zero id as none: one is drawn again.
    drawn = iter(["0" * 32, OWN])
    monkeypatch.setattr("hermetic.trace.secrets.token_hex", lambda size: next(drawn))
    assert new_trace_id() == OWN


def test_a_traceparent_the_test_set_is_kept() -> None:
    request = httpx.Request("GET", "http://svc/a", headers={"traceparent": "mine"})
    send_trace(OWN)(request)
    assert request.headers["traceparent"] == "mine"
    fresh = httpx.Request("GET", "http://svc/a")
    send_trace(OWN)(fresh)
    assert TRACEPARENT.match(fresh.headers["traceparent"])


def test_lines_are_marked_by_the_trace_id_they_carry() -> None:
    text = "\n".join(
        [
            "started",
            f"GET /a trace_id={OWN.upper()}",  # case does not matter
            f'{{"trace": "{OTHER}"}}',
            "  at frame (no id)",
            f"digest {OWN}ff",  # part of a longer hex run: a digest, not an id
            "unknown 11111111111111111111111111111111",
        ]
    )
    marks = mark_lines(text, {OWN: "t::own", OTHER: "t::other"})
    assert marks == [LineMark(line=1, test_id="t::own"), LineMark(line=2, test_id="t::other")]
    assert mark_lines(text, {}) == []


def run(suite: Path, server: str, source: str) -> list[TestResult]:
    suite.mkdir()
    (suite / "test_api.py").write_text(source)
    return execute_suite(suite, server)


def test_every_request_of_a_test_carries_its_one_trace(server: str, tmp_path: Path) -> None:
    results = run(
        tmp_path / "suite",
        server,
        """
def test_many(hermetic_client, hermetic_anonymous):
    hermetic_client.get("/a")
    hermetic_anonymous.get("/b")
    hermetic_client.get("/c", headers={"traceparent": "00-" + "1" * 32 + "-" + "2" * 16 + "-00"})

def test_other(hermetic_client):
    hermetic_client.get("/a")

def test_none():
    pass

def test_own(hermetic_client):
    hermetic_client.get("/d", headers={"traceparent": "00-" + "3" * 32 + "-" + "4" * 16 + "-01"})
""",
    )
    many, other, none, own_only = results
    assert own_only.trace_id is None  # every request carried the test's own: none of ours
    sent = [TRACEPARENT.match(e.request_headers["traceparent"]) for e in many.exchanges]
    first, second, own = sent
    assert first is not None and second is not None
    assert first.group(1) == second.group(1) == many.trace_id  # one trace for the test
    assert first.group(2) != second.group(2)  # a span per request
    assert own is None  # the test's own header was sent as it was
    assert other.trace_id is not None and other.trace_id != many.trace_id
    assert none.trace_id is None  # no request, nothing to look up


def test_a_teardown_that_fails_keeps_the_tests_trace(server: str, tmp_path: Path) -> None:
    (broken,) = run(
        tmp_path / "suite",
        server,
        """
import pytest

@pytest.fixture
def broken_teardown():
    yield
    raise RuntimeError("teardown broke")

def test_a(hermetic_client, broken_teardown):
    hermetic_client.get("/a")
""",
    )
    assert broken.status == "error"
    sent = TRACEPARENT.match(broken.exchanges[0].request_headers["traceparent"])
    assert sent is not None and broken.trace_id == sent.group(1)


class Said:
    """A source that prints what it is given, at no time in particular."""

    def __init__(self, *lines: str) -> None:
        self.lines = lines

    def read(self, since: datetime, until: datetime) -> LogRead:
        return LogRead([LogLine(None, line) for line in self.lines])


def result(test_id: str, status: str, trace_id: str | None, **more: Any) -> TestResult:
    return TestResult.model_validate(
        {
            "test_id": test_id,
            "operation_id": None,
            "status": status,
            "duration_ms": 1.0,
            "message": None,
            "exchanges": [],
            "curl": None,
            "started_at": "2026-01-01T00:00:00+00:00",
            "finished_at": "2026-01-01T00:00:01+00:00",
            "trace_id": trace_id,
            **more,
        }
    )


def test_a_failing_tests_lines_are_marked_with_its_trace_and_others(tmp_path: Path) -> None:
    results = [
        result("t::earlier", "passed", OTHER),
        result("t::broken", "failed", OWN),
    ]
    source = Said("boot", f"late line of {OTHER}", f"error trace={OWN}", "  at frame")
    attached = attach_logs(results, {"docker:api": source}, set())
    (excerpt,) = attached[1].logs
    assert excerpt.text.split("\n")[2] == f"error trace={OWN}"  # no line moved or dropped
    assert excerpt.marks == [
        LineMark(line=1, test_id="t::earlier"),
        LineMark(line=2, test_id="t::broken"),
    ]


def test_an_outage_keeps_its_tests_trace_and_marks_its_lines() -> None:
    gone: dict[str, Any] = {
        "method": "GET",
        "url": "http://svc/panic",
        "request_headers": {},
        "request_body": None,
        "status_code": None,
        "response_headers": {},
        "response_body": None,
        "duration_ms": 1.0,
        "no_response": "dropped",
        "sent_at": "2026-01-01T00:00:00.5+00:00",
    }
    results = [result("t::crash", "passed", OWN, exchanges=[gone])]
    (outage,) = find_outages(results)
    assert outage.trace_id == OWN
    (with_logs,) = attach_outage_logs(
        [outage],
        results,
        {"docker:api": Said(f"panic in {OWN}", "goroutine 1")},
        set(),
        LogBudget(),
    )
    assert with_logs.logs[0].marks == [LineMark(line=0, test_id="t::crash")]


def marked_record() -> RunRecord:
    excerpt = LogExcerpt(
        source="docker:api",
        text="boot\nmine\ntheirs\nframe",
        marks=[LineMark(line=1, test_id="t::broken"), LineMark(line=2, test_id="t::<b>x</b>")],
    )
    broken = result("t::broken", "failed", OWN, logs=[excerpt])
    return make_record(results=[broken])


def test_markdown_shows_the_trace_id_and_a_gutter_for_marked_lines() -> None:
    text = render_markdown(marked_record())
    assert f"Trace id: {OWN}" in text
    assert "```\n  boot\n> mine\n~ theirs\n  frame\n```" in text
    assert "Lines marked `>` carry this test's trace id." in text
    assert "Lines marked `~` carry the trace id of another test: t::\\<b\\>x\\</b\\>." in text


def test_markdown_leaves_an_unmarked_excerpt_as_it_was_printed() -> None:
    excerpt = LogExcerpt(source="docker:api", text="boot\nframe")
    text = render_markdown(make_record(results=[result("t::b", "failed", None, logs=[excerpt])]))
    assert "```\nboot\nframe\n```" in text
    assert "Trace id" not in text and "Lines marked" not in text


def test_html_highlights_marked_lines_and_escapes_the_other_tests_name() -> None:
    page = render_html(marked_record())
    assert f"<p>Trace id: {OWN}</p>" in page
    assert "boot\n<mark>mine</mark>\n" in page
    assert "<mark class='other' title='t::&lt;b&gt;x&lt;/b&gt;'>theirs</mark>" in page
    assert "<p>Highlighted lines carry this test's trace id.</p>" in page
    assert "another test: t::&lt;b&gt;x&lt;/b&gt;.</p>" in page
    assert "<b>x" not in page


def test_reports_show_an_outages_trace_id() -> None:
    gone: dict[str, Any] = {
        "method": "GET",
        "url": "http://svc/panic",
        "request_headers": {},
        "request_body": None,
        "status_code": None,
        "response_headers": {},
        "response_body": None,
        "duration_ms": 1.0,
        "no_response": "dropped",
    }
    outage = Outage.model_validate(
        {
            "test_id": "t::crash",
            "operation_id": None,
            "request": gone,
            "curl": "curl http://svc/panic",
            "unanswered": 3,
            "failed": 0,
            "failed_tests": [],
            "started_at": None,
            "answered_again_at": None,
            "trace_id": OWN,
            "logs": [
                {"source": "docker:api", "text": "x", "marks": [{"line": 0, "test_id": "t::crash"}]}
            ],
        }
    )
    record = make_record(outages=[outage])
    assert f"Trace id: {OWN}" in render_markdown(record)
    assert "> x" in render_markdown(record)
    assert f"<p>Trace id: {OWN}</p>" in render_html(record)
    assert "<mark>x</mark>" in render_html(record)


def test_a_record_from_before_traces_still_reads() -> None:
    old = result("t::a", "failed", None).model_dump(mode="json", exclude={"trace_id"})
    old["logs"] = [{"source": "docker:api", "text": "x"}]
    read = TestResult.model_validate(old)
    assert read.trace_id is None
    assert read.logs[0].marks == []
    assert datetime.fromisoformat(str(read.started_at)).tzinfo == UTC


def test_the_page_shows_trace_ids_and_marks_lines_as_text() -> None:
    script = (STATIC_DIR / "app.js").read_text()
    assert "Trace id: ${result.trace_id}" in script
    assert "Trace id: ${outage.trace_id}" in script
    assert 'el("mark", {}, text)' in script
    assert "const marks = excerpt.marks ?? [];" in script  # a server older than the page
    assert "outage.logs.map((excerpt) => logsView(excerpt, outage.test_id))" in script
