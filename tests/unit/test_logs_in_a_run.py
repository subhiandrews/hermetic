"""Service logs from the test's own times to the record, the reports and the page."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.execute import execute_suite
from hermetic.execute.plugin import HermeticPlugin
from hermetic.history import TestResult
from hermetic.logs import BUILTIN_LOG_SOURCES, LogLine, LogRead
from hermetic.redact import REDACTED
from hermetic.report.html_sink import render_html
from hermetic.report.markdown import render_markdown
from hermetic.web.app import STATIC_DIR
from tests.factories import make_record, make_result

runner = CliRunner()


def write_suite(tmp_path: Path, source: str) -> Path:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(source)
    return suite


def by_name(results: list[TestResult]) -> dict[str, TestResult]:
    return {r.test_id.rpartition("::")[2]: r for r in results}


def instant(text: str | None) -> datetime:
    assert text is not None
    return datetime.fromisoformat(text)


class Printed:
    """A source that says the same thing whenever it is asked, and remembers the asking."""

    asked: list[tuple[datetime, datetime]] = []  # noqa: RUF012

    def __init__(self, where: str = "api") -> None:
        self.where = where

    def read(self, since: datetime, until: datetime) -> LogRead:
        Printed.asked.append((since, until))
        return LogRead([LogLine(None, f"{self.where}: Traceback, token s3cret")])


@pytest.fixture
def printed(monkeypatch: pytest.MonkeyPatch) -> None:
    """`--logs docker=NAME` without a daemon."""
    Printed.asked = []
    monkeypatch.setitem(BUILTIN_LOG_SOURCES, "docker", Printed)


# --- when a test ran ---


def test_a_result_says_when_the_test_ran(server: str, tmp_path: Path) -> None:
    suite = write_suite(
        tmp_path,
        """
import time
import pytest

@pytest.fixture
def slow_broken_teardown():
    yield
    time.sleep(0.05)
    raise RuntimeError("teardown broke")

def test_ok(hermetic_client):
    assert hermetic_client.get("/ok").status_code == 200

def test_teardown(hermetic_client, slow_broken_teardown):
    assert hermetic_client.get("/ok").status_code == 200
""",
    )
    before = datetime.now(UTC) - timedelta(seconds=1)
    results = by_name(execute_suite(suite, server))
    after = datetime.now(UTC) + timedelta(seconds=1)

    ok = results["test_ok"]
    assert before <= instant(ok.started_at) <= instant(ok.finished_at) <= after
    assert instant(ok.started_at).utcoffset() == timedelta(0)
    # a teardown that settles the test again moves its end, so its output is in the window
    late = results["test_teardown"]
    assert late.status == "error"
    assert instant(late.finished_at) - instant(late.started_at) >= timedelta(seconds=0.05)
    assert instant(ok.finished_at) <= instant(late.started_at)


def test_a_teardown_that_passes_is_inside_the_test(server: str, tmp_path: Path) -> None:
    """What a fixture prints while it cleans up belongs to its test, and so does the time."""
    suite = write_suite(
        tmp_path,
        """
import time
import pytest

@pytest.fixture
def slow_teardown():
    yield
    time.sleep(0.05)

@pytest.fixture
def skip_in_setup():
    pytest.skip("not here")

def test_cleans_up(hermetic_client, slow_teardown):
    assert hermetic_client.get("/ok").status_code == 418

def test_skipped(slow_teardown, skip_in_setup):
    pass

def test_next(hermetic_client):
    assert hermetic_client.get("/ok").status_code == 200
""",
    )
    results = by_name(execute_suite(suite, server))

    failed = results["test_cleans_up"]
    assert failed.status == "failed"
    assert instant(failed.finished_at) - instant(failed.started_at) >= timedelta(seconds=0.05)
    assert failed.duration_ms >= 50
    assert instant(failed.finished_at) <= instant(results["test_skipped"].started_at)
    # a test settled in its setup ends with its teardown too
    skipped = results["test_skipped"]
    assert skipped.status == "skipped"
    assert instant(skipped.finished_at) - instant(skipped.started_at) >= timedelta(seconds=0.05)
    assert instant(skipped.finished_at) <= instant(results["test_next"].started_at)


def test_a_teardown_error_after_a_setup_error_moves_the_end(server: str, tmp_path: Path) -> None:
    suite = write_suite(
        tmp_path,
        """
import time
import pytest

@pytest.fixture
def slow_broken_teardown():
    yield
    time.sleep(0.05)
    raise RuntimeError("teardown broke")

@pytest.fixture
def broken_setup():
    raise RuntimeError("setup broke")

def test_both(slow_broken_teardown, broken_setup):
    pass
""",
    )
    (result,) = execute_suite(suite, server)
    assert result.status == "error"
    assert "setup broke" in (result.message or "")
    assert instant(result.finished_at) - instant(result.started_at) >= timedelta(seconds=0.05)
    assert result.duration_ms >= 50


def test_a_passing_teardown_of_a_test_with_no_result_is_left_alone() -> None:
    plugin = HermeticPlugin("http://svc", timeout=1.0)
    # a teardown whose test never settled: nothing to extend, and nothing to fail on
    teardown = SimpleNamespace(
        nodeid="test_api.py::test_x",
        when="teardown",
        failed=False,
        skipped=False,
        duration=0.01,
        start=1.0,
        stop=1.01,
    )
    plugin.pytest_runtest_logreport(cast(pytest.TestReport, teardown))
    assert plugin.results == []


def test_what_is_not_a_test_has_no_times(server: str, tmp_path: Path) -> None:
    suite = write_suite(tmp_path, "def test_broken(:\n")
    (result,) = execute_suite(suite, server, logs={"docker:api": Printed()})
    assert (result.status, result.started_at, result.finished_at) == ("error", None, None)
    assert result.logs == []


def test_a_record_written_before_logs_existed_still_reads() -> None:
    old = make_result("failed").model_dump(
        mode="json", exclude={"started_at", "finished_at", "logs"}
    )
    result = TestResult.model_validate(old)
    assert (result.started_at, result.finished_at, result.logs) == (None, None, [])


# --- on the failing test ---


def test_a_failing_test_carries_what_the_service_printed_while_it_ran(
    server: str, tmp_path: Path
) -> None:
    Printed.asked = []
    suite = write_suite(
        tmp_path,
        """
def test_ok(hermetic_client):
    assert hermetic_client.get("/ok").status_code == 200

def test_boom(hermetic_client):
    response = hermetic_client.get("/boom", headers={"Authorization": "Bearer s3cret"})
    assert response.status_code == 200
""",
    )
    results = by_name(execute_suite(suite, server, logs={"docker:api": Printed()}))
    assert results["test_ok"].logs == []
    boom = results["test_boom"]
    (excerpt,) = boom.logs
    # the token the test sent is masked in the service's own output too
    assert (excerpt.source, excerpt.text) == ("docker:api", f"api: Traceback, token {REDACTED}")
    assert Printed.asked == [
        (instant(boom.started_at), instant(boom.finished_at) + timedelta(seconds=1))
    ]


def test_run_with_logs_records_and_reports_them(server: str, tmp_path: Path, printed: None) -> None:
    suite = write_suite(
        tmp_path, "def test_a(hermetic_client):\n    assert hermetic_client.get('/ok').text == ''\n"
    )
    reports = tmp_path / "reports"
    result = runner.invoke(
        app,
        [
            "run", str(suite), "--target", server, "--service", "svc",
            "--history-dir", str(tmp_path / "h"), "--report-dir", str(reports),
            "--report", "markdown", "--report", "json",
            "--logs", "docker=api", "--logs", "docker=worker",
        ],
    )  # fmt: skip
    assert result.exit_code == 1, result.output
    record = json.loads(next(reports.glob("*.json")).read_text())
    (failed,) = record["results"]
    assert [(e["source"], e["text"]) for e in failed["logs"]] == [
        ("docker:api", "api: Traceback, token s3cret"),  # no test sent it: it is not known
        ("docker:worker", "worker: Traceback, token s3cret"),
    ]
    text = next(reports.glob("*.md")).read_text()
    assert f"Service logs (docker:api, {failed['started_at']} to {failed['finished_at']}):" in text
    assert "```\nworker: Traceback, token s3cret\n```" in text


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("nope=x", "unknown log source 'nope' (available: docker)"),
        ("docker", "--logs expects KIND=WHERE"),
        ("docker=-v", "log source 'docker' could not be created: a container name or id is"),
    ],
)
def test_a_bad_log_source_stops_the_run_before_any_test(
    value: str, message: str, server: str, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, "def test_a():\n    raise SystemExit('ran')\n")
    history = tmp_path / "h"
    result = runner.invoke(
        app,
        [
            "run", str(suite), "--target", server, "--service", "svc",
            "--history-dir", str(history), "--logs", value,
        ],
    )  # fmt: skip
    assert result.exit_code == 2
    assert f"error: {message}" in result.output
    assert not history.exists()


# --- in the reports and the page ---


def record_with_logs() -> object:
    failed = make_result("failed").model_dump(mode="json")
    failed |= {
        "started_at": "2026-01-01T12:00:00+00:00",
        "finished_at": "2026-01-01T12:00:02+00:00",
        "logs": [
            {"source": "docker:api", "text": "<b>500</b>\n```\nclosing the fence"},
            {"source": "docker:worker_1", "text": "", "error": "docker logs failed: <gone>"},
            {"source": "docker:db", "text": ""},
            {"source": "docker:chatty", "text": "the end", "truncated": True},
        ],
    }
    return failed


def test_markdown_shows_logs_under_the_failure() -> None:
    text = render_markdown(make_record("r1", results=[record_with_logs()]))
    window = "2026-01-01T12:00:00+00:00 to 2026-01-01T12:00:02+00:00"
    assert f"Service logs (docker:api, {window}):\n\n````\n<b>500</b>\n```\nclosing" in text
    assert (
        f"Service logs (docker:worker\\_1, {window}):\n\n"
        "Not read: docker logs failed: \\<gone\\>" in text
    )
    assert f"Service logs (docker:db, {window}):\n\nNothing was printed in that time." in text
    assert "```\nthe end\n```\n\nEarlier lines were left out." in text
    assert text.count("Earlier lines were left out.") == 1


def test_html_shows_logs_escaped() -> None:
    page = render_html(make_record("r1", results=[record_with_logs()]))
    window = "2026-01-01T12:00:00+00:00 to 2026-01-01T12:00:02+00:00"
    assert f"<p>Service logs (docker:api, {window}):</p><pre>&lt;b&gt;500&lt;/b&gt;" in page
    assert "<p>Not read: docker logs failed: &lt;gone&gt;</p>" in page
    assert "<p>Nothing was printed in that time.</p>" in page
    assert "<pre>the end</pre><p>Earlier lines were left out.</p>" in page
    assert "<b>" not in page


def test_reports_of_a_failure_without_logs_say_nothing_of_them() -> None:
    record = make_record("r1", results=[make_result("failed")])
    assert "Service logs" not in render_markdown(record)
    assert "Service logs" not in render_html(record)


def test_the_page_shows_logs_and_tolerates_a_record_without_them() -> None:
    script = (STATIC_DIR / "app.js").read_text()
    assert "Service logs (" in script
    assert "(result.logs ?? []).map((excerpt) => logsView(excerpt, result.test_id))" in script
    assert "result.started_at && result.finished_at" in script
    # shown like the page's other times, with the exact instants kept to search a log for
    assert "Ran from ${formatTime(result.started_at)}" in script
    assert "title: exact" in script
