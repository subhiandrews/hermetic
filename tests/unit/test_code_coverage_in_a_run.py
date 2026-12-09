"""Code coverage from `--coverage` to the record and the reports, and a source that cannot lose
the run."""

from __future__ import annotations

import json
import logging
from datetime import datetime
from pathlib import Path

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.contract.coverage import CodeCoverage, FileCoverage
from hermetic.coverage.reports import BUILTIN_COVERAGE_SOURCES
from hermetic.execute.auth import Auth, Login
from hermetic.history import FileRunStore, RunRecord
from hermetic.report.html_sink import render_html
from hermetic.report.markdown import render_markdown
from hermetic.runner import run_suite
from tests.conftest import GOOD_CLIENT, GOOD_SECRET
from tests.factories import make_record

runner = CliRunner()

LCOV = "SF:src/a.py\nDA:1,1\nDA:2,0\nBRDA:1,0,0,1\nBRDA:1,0,1,-\nend_of_record\n"


def write_suite(tmp_path: Path, source: str) -> Path:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(source)
    return suite


def invoke(server: str, tmp_path: Path, suite: Path, *extra: str) -> tuple[int, str, Path]:
    history = tmp_path / "h"
    result = runner.invoke(
        app,
        [
            "run", str(suite), "--target", server, "--service", "svc",
            "--no-auth", "--history-dir", str(history), "--no-service-checks", *extra,
        ],
    )  # fmt: skip
    return result.exit_code, result.output, history


def recorded(history: Path) -> RunRecord:
    store = FileRunStore(history)
    (summary,) = store.list()
    return store.get("svc", summary.run_id)


OK = "def test_a(hermetic_client):\n    assert hermetic_client.get('/ok').status_code == 200\n"


class Fake:
    """A source that notes when it was asked, and says what the test sets."""

    events: list[tuple[str, datetime]] = []  # noqa: RUF012
    begin_raises: Exception | None = None
    collect_raises: Exception | None = None
    returns: object = None

    def __init__(self, where: str) -> None:
        self.where = where

    def begin(self) -> None:
        Fake.events.append(("begin", datetime.now().astimezone()))
        if Fake.begin_raises:
            raise Fake.begin_raises

    def collect(self) -> object:
        Fake.events.append(("collect", datetime.now().astimezone()))
        if Fake.collect_raises:
            raise Fake.collect_raises
        return Fake.returns


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> type[Fake]:
    Fake.events = []
    Fake.begin_raises = Fake.collect_raises = None
    Fake.returns = CodeCoverage(
        source="ignored",
        tool="Fake <b>tool</b>",
        lines_covered=3,
        lines_total=4,
        files=[FileCoverage(path="a.py", lines_covered=3, lines_total=4)],
    )
    monkeypatch.setitem(BUILTIN_COVERAGE_SOURCES, "fake", Fake)
    return Fake


def test_the_source_begins_before_the_tests_and_collects_after_them(
    server: str, tmp_path: Path, fake: type[Fake]
) -> None:
    code, output, history = invoke(
        server, tmp_path, write_suite(tmp_path, OK), "--coverage", "fake=x"
    )
    assert code == 0, output
    record = recorded(history)
    (test,) = record.results
    assert [name for name, _ in fake.events] == ["begin", "collect"]
    begun, collected = (at for _, at in fake.events)
    assert test.started_at is not None and test.finished_at is not None
    assert begun <= datetime.fromisoformat(test.started_at)
    assert datetime.fromisoformat(test.finished_at) <= collected
    # the run's own label, not what the plugin put in its result
    assert record.code_coverage is not None
    assert record.code_coverage.source == "fake:x"
    assert (record.code_coverage.lines_covered, record.code_coverage.lines_total) == (3, 4)
    assert "## Code coverage" in output
    assert r"Lines executed: 3 of 4 \(75%\)" in output
    assert "<b>" not in output  # what the plugin named itself is escaped
    (summary,) = FileRunStore(history).list()
    assert summary.lines_percent == 75.0


def test_a_run_given_a_report_the_service_wrote_reads_it(server: str, tmp_path: Path) -> None:
    report = tmp_path / "cov" / "lcov.info"
    suite = write_suite(
        tmp_path,
        "from pathlib import Path\n\n"
        "def test_a(hermetic_client):\n"
        "    assert hermetic_client.get('/ok').status_code == 200\n"
        f"    Path({str(report.parent)!r}).mkdir(exist_ok=True)\n"
        f"    Path({str(report)!r}).write_text({LCOV!r})\n",
    )
    code, output, history = invoke(server, tmp_path, suite, "--coverage", f"lcov={report}")
    assert code == 0, output
    found = recorded(history).code_coverage
    assert found is not None and found.error is None
    assert (found.lines_covered, found.lines_total) == (1, 2)
    assert (found.branches_covered, found.branches_total) == (1, 2)
    assert "Branches taken: 1 of 2" in output


def test_a_report_nobody_wrote_is_noted_on_the_run_and_logged_never_fatal(
    server: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    missing = tmp_path / "never.lcov"
    with caplog.at_level(logging.WARNING, logger="hermetic.runner"):
        code, output, history = invoke(
            server, tmp_path, write_suite(tmp_path, OK), "--coverage", f"lcov={missing}"
        )
    assert code == 0, output  # the tests passed, so does the run
    found = recorded(history).code_coverage
    assert found is not None and found.error is not None
    assert "no lcov report at" in found.error and found.lines_total == 0
    assert "Not collected: no lcov report at" in output
    assert "which lines ran" not in output  # no claim about numbers there are none of
    assert any("failed at collect" in r.getMessage() for r in caplog.records)
    (summary,) = FileRunStore(history).list()
    assert summary.lines_percent is None


@pytest.mark.parametrize("stage", ["begin", "collect"])
def test_any_exception_from_a_source_is_logged_and_recorded_and_the_run_is_kept(
    stage: str, server: str, tmp_path: Path, fake: type[Fake], caplog: pytest.LogCaptureFixture
) -> None:
    boom = KeyError("secret\x1b[2J-detail")  # not a CoverageSourceError: anything can be raised
    if stage == "begin":
        fake.begin_raises = boom
    else:
        fake.collect_raises = boom
    with caplog.at_level(logging.WARNING, logger="hermetic.runner"):
        code, output, history = invoke(
            server, tmp_path, write_suite(tmp_path, OK), "--coverage", "fake=x"
        )
    assert code == 0, output
    record = recorded(history)
    assert record.results[0].status == "passed"
    assert record.code_coverage is not None
    assert record.code_coverage.error is not None
    assert "secret\\x1b[2J-detail" in record.code_coverage.error
    assert [r.getMessage() for r in caplog.records if "failed at" in r.getMessage()] == [
        f"code coverage source fake:x failed at {stage}: {record.code_coverage.error}"
    ]
    # a source that failed to begin is not asked to collect
    assert [name for name, _ in fake.events] == (
        ["begin"] if stage == "begin" else ["begin", "collect"]
    )


def test_a_source_that_fails_does_not_hide_failing_tests(
    server: str, tmp_path: Path, fake: type[Fake]
) -> None:
    fake.collect_raises = RuntimeError("x")
    suite = write_suite(tmp_path, OK.replace("== 200", "== 418"))
    code, _, history = invoke(server, tmp_path, suite, "--coverage", "fake=x")
    assert code == 1
    assert recorded(history).results[0].status == "failed"


def test_what_is_not_a_code_coverage_is_recorded_as_a_failure(
    server: str, tmp_path: Path, fake: type[Fake]
) -> None:
    fake.returns = {"lines_covered": 1}
    code, output, history = invoke(
        server, tmp_path, write_suite(tmp_path, OK), "--coverage", "fake=x"
    )
    assert code == 0, output
    found = recorded(history).code_coverage
    assert found is not None and found.error == "collect() returned dict, not a CodeCoverage"


def test_the_runs_credentials_are_masked_in_what_a_source_says(
    server: str, tmp_path: Path, fake: type[Fake], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("COV_TOKEN", "tok-1234567890")
    fake.collect_raises = RuntimeError("login failed with tok-1234567890")
    history = tmp_path / "h"
    result = runner.invoke(
        app,
        [
            "run", str(write_suite(tmp_path, OK)), "--target", server, "--service", "svc",
            "--auth", "bearer=COV_TOKEN", "--history-dir", str(history), "--coverage", "fake=x",
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    found = recorded(history).code_coverage
    assert found is not None and found.error is not None
    assert "tok-1234567890" not in found.error and "tok-1234567890" not in result.output


@pytest.mark.parametrize("field", ["error", "tool", "path"])
def test_the_runs_credentials_are_masked_in_a_result_a_source_returns(
    server: str,
    tmp_path: Path,
    fake: type[Fake],
    monkeypatch: pytest.MonkeyPatch,
    field: str,
) -> None:
    secret = "tok-1234567890"
    monkeypatch.setenv("COV_TOKEN", secret)
    files = [FileCoverage(path=f"/{secret}/a.py" if field == "path" else "a.py",
                          lines_covered=1, lines_total=2)]  # fmt: skip
    fake.returns = CodeCoverage(
        source="x",
        tool=f"T {secret}" if field == "tool" else "T",
        lines_covered=0 if field == "error" else 1,
        lines_total=0 if field == "error" else 2,
        files=[] if field == "error" else files,
        error=f"login failed with {secret}" if field == "error" else None,
    )
    history = tmp_path / "h"
    result = runner.invoke(
        app,
        [
            "run", str(write_suite(tmp_path, OK)), "--target", server, "--service", "svc",
            "--auth", "bearer=COV_TOKEN", "--history-dir", str(history), "--coverage", "fake=x",
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    record = recorded(history)
    assert record.code_coverage is not None
    store = FileRunStore(history)
    served = store.coverage("svc", record.run_id).model_dump_json()
    for text in (
        record.model_dump_json(),
        render_markdown(record),
        render_html(record),
        served,
        result.output,
    ):
        assert secret not in text


def test_a_token_a_login_fetches_during_the_run_is_masked_in_what_a_source_says(
    server: str, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The masking set is read when the source's words are masked, not when the run began."""
    basic = (GOOD_CLIENT, GOOD_SECRET)
    login = Login(f"{server}/token", {"grant_type": "client_credentials"}, basic, 5.0, frozenset())
    auth = Auth(headers={}, params={}, secrets=frozenset(), uses=(), login=login)
    seen: list[str] = []

    class Refreshing:
        def begin(self) -> None:
            pass

        def collect(self) -> CodeCoverage:
            before = auth.all_secrets()
            login._login()  # a refresh that happens while the tests run
            (token,) = auth.all_secrets() - before
            seen.append(token)
            if len(seen) == 1:
                return CodeCoverage(
                    source="x",
                    tool=f"T {token}",
                    lines_covered=1,
                    lines_total=2,
                    files=[FileCoverage(path=f"/{token}/a.py", lines_covered=1, lines_total=2)],
                )
            if len(seen) == 2:
                return CodeCoverage(source="x", error=f"refused {token}")
            raise RuntimeError(f"cannot read with {token}")

    store = FileRunStore(tmp_path / "h")
    caplog.set_level(logging.DEBUG)
    for number in range(3):
        (tmp_path / f"s{number}").mkdir()
        suite = write_suite(tmp_path / f"s{number}", OK)
        record = run_suite(
            suite, server, store, [], service="svc", auth=auth, coverage=("fake:x", Refreshing())
        )
        assert record.code_coverage is not None
        for text in (
            record.model_dump_json(),
            render_markdown(record),
            render_html(record),
            store.coverage("svc", record.run_id).model_dump_json(),
            caplog.text,
        ):
            assert seen[-1] not in text
    assert len(set(seen)) == 3


def test_without_the_option_there_is_no_coverage_and_no_section(
    server: str, tmp_path: Path
) -> None:
    code, output, history = invoke(server, tmp_path, write_suite(tmp_path, OK))
    assert code == 0, output
    assert recorded(history).code_coverage is None
    assert "Code coverage" not in output


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("nope=x", "unknown coverage source 'nope' (available: cobertura, jacoco, lcov)"),
        ("lcov", "--coverage expects KIND=WHERE"),
    ],
)
def test_a_bad_coverage_source_stops_the_run_before_any_test(
    value: str, message: str, server: str, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, "def test_a():\n    raise SystemExit('ran')\n")
    code, output, history = invoke(server, tmp_path, suite, "--coverage", value)
    assert code == 2
    assert f"error: {message}" in output
    assert not history.exists()  # not even the store was opened


def test_a_coverage_source_that_cannot_be_made_exits_2(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(where: str) -> object:
        raise RuntimeError("no daemon\x1b[2J")

    monkeypatch.setitem(BUILTIN_COVERAGE_SOURCES, "fake", broken)
    code, output, history = invoke(
        server, tmp_path, write_suite(tmp_path, OK), "--coverage", "fake=x"
    )
    assert code == 2
    assert "error: coverage source 'fake' could not be created: no daemon\\x1b[2J" in output
    assert not history.exists()


# --- in the reports ---


def record_with_code(**code: object) -> RunRecord:
    return make_record(
        "r1",
        code_coverage={
            "source": "lcov:<b>cov</b>",
            "tool": "lcov",
            "lines_covered": 6,
            "lines_total": 8,
            "branches_covered": 0,
            "branches_total": 0,
            "files": [{"path": "<i>a.py</i>", "lines_covered": 1, "lines_total": 3}],
            "files_omitted": 5,
            **code,
        },
    )


def test_markdown_has_a_code_coverage_section_with_recorded_text_escaped() -> None:
    text = render_markdown(record_with_code())
    assert "## Code coverage" in text
    assert r"- Source: lcov:\<b\>cov\</b\> \(lcov\)" in text
    assert r"- Lines executed: 6 of 8 \(75%\)" in text
    assert "- Branches taken: 0 of 0" in text  # a total of none has no share
    assert r"- \<i\>a.py\</i\>: 1 of 3 lines" in text
    assert "- and 5 more files" in text
    assert "not that any test checked what they did" in text
    assert "<b>" not in text and "<i>" not in text


def test_html_has_a_code_coverage_section_with_recorded_text_escaped() -> None:
    page = render_html(record_with_code(branches_covered=1, branches_total=2))
    assert "<h2>Code coverage</h2>" in page
    assert "<li>Lines executed: 6 of 8 (75%)</li>" in page
    assert "<li>Branches taken: 1 of 2 (50%)</li>" in page
    assert "<li>&lt;i&gt;a.py&lt;/i&gt;: 1 of 3 lines</li>" in page
    assert "lcov:&lt;b&gt;cov&lt;/b&gt;" in page
    assert "<b>" not in page and "<i>" not in page


def test_reports_say_why_a_report_was_not_read_and_without_a_claim_about_lines() -> None:
    broken = make_record("r1", code_coverage={"source": "lcov:x", "error": "no lcov report at <x>"})
    text, page = render_markdown(broken), render_html(broken)
    assert r"Not collected: no lcov report at \<x\>" in text
    assert "<li>Not collected: no lcov report at &lt;x&gt;</li>" in page
    assert "Lines executed" not in text and "which lines ran" not in page


def test_a_report_without_files_or_branches_lists_neither() -> None:
    plain = make_record(
        "r1", code_coverage={"source": "lcov:x", "lines_covered": 0, "lines_total": 0}
    )
    text = render_markdown(plain)
    assert "Branches" not in text and "Files with" not in text
    assert (
        "Lines executed: 0 of 0" in text
        and "%" not in text.split("Lines executed")[1].split("\n")[0]
    )
    assert "Files with" not in render_html(plain)


def test_a_record_survives_a_json_round_trip() -> None:
    record = record_with_code()
    assert RunRecord.model_validate(json.loads(record.model_dump_json())) == record
