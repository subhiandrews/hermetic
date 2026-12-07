from __future__ import annotations

import re
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

from hermetic.history import RunRecord, SuiteChange
from hermetic.report import BUILTIN_SINKS, SinkContext, SinkError, load_sinks
from hermetic.report.html_sink import render_html
from hermetic.report.markdown import render_markdown
from tests.factories import make_record


def failing_record() -> RunRecord:
    result = {
        "test_id": "test_api.py::test_<b>",
        "operation_id": "getPet",
        "status": "failed",
        "duration_ms": 2.0,
        "message": "assert 500 == 200\n```injected```",
        "exchanges": [
            {
                "method": "GET",
                "url": "http://svc/x",
                "request_headers": {},
                "request_body": None,
                "status_code": None,
                "response_headers": {},
                "response_body": None,
                "duration_ms": 0.0,
            },
            {
                "method": "GET",
                "url": "http://svc/pets/1",
                "request_headers": {},
                "request_body": None,
                "status_code": 500,
                "response_headers": {},
                "response_body": "<script>alert(1)</script>",
                "duration_ms": 1.0,
            },
        ],
        "curl": "curl -sS -i -X GET http://svc/x",
    }
    passing = {**result, "test_id": "t::ok", "status": "passed", "message": None, "curl": None}
    return make_record(
        "r1",
        results=[
            result,
            passing,
            {**result, "status": "error", "operation_id": None, "curl": None, "message": None},
        ],
        changes=[SuiteChange(kind="added", test_id="t::new", reason="new <op>")],
    )


def test_markdown_lists_failures_with_repro_and_changes() -> None:
    text = render_markdown(failing_record())
    assert "Passed: 1, failed: 1, errors: 1" in text
    assert "### test\\_api.py::test\\_\\<b\\> (failed)" in text
    assert "Operation: getPet" in text
    assert "curl -sS -i -X GET http://svc/x" in text
    assert "- Suite changes: 1 added, 0 modified, 0 dropped" in text
    assert "- added: t::new: new \\<op\\>" in text
    # a backtick run inside the message must not close the fence early
    assert "````\nassert 500 == 200\n```injected```\n````" in text


def test_markdown_for_a_clean_run_has_no_failure_section() -> None:
    text = render_markdown(make_record())
    assert "## Failures" not in text and "Suite changes" not in text


def test_html_escapes_everything_recorded() -> None:
    page = render_html(failing_record())
    assert "<script>" not in page
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert "test_&lt;b&gt;" in page
    assert "new &lt;op&gt;" in page
    assert "http://svc/pets/1 &rarr; 500" in page
    assert "http://svc/x &rarr;" not in page  # only the last exchange is shown per failure


def coverage_record() -> RunRecord:
    axis = {"covered": 1, "total": 3, "uncovered": ["GET /<b>", "POST /x"], "uncovered_omitted": 4}
    return make_record(
        "r1",
        spec_coverage={
            "operations": axis,
            "responses": {"covered": 0, "total": 0},
            "parameters": {"covered": 2, "total": 2},
            "parameters_by_location": {"query": {"covered": 2, "total": 2}},
            "body_fields": {"covered": 0, "total": 2, "unknown": 2},
            "security": {"covered": 1, "total": 1},
            "undocumented": ["GET /<i> -> 418"],
            "undocumented_omitted": 3,
        },
    )


def test_markdown_has_a_spec_coverage_section_with_the_recorded_text_escaped() -> None:
    text = render_markdown(coverage_record())
    assert "## Spec coverage" in text
    assert r"- Operations: 1 of 3 \(33.3%\)" in text
    assert "- Documented responses: 0 of 0" in text
    assert r"- Parameters in query: 2 of 2 \(100%\)" in text
    assert r"- Request body fields: 0 of 2 \(0%\), 2 not shown by the record" in text
    assert "Not covered, operations: GET /\\<b\\>, POST /x and 4 more" in text
    assert r"GET /\<i\> -\> 418 and 3 more" in text
    assert "<b>" not in text and "<i>" not in text


def test_markdown_without_spec_coverage_has_no_such_section() -> None:
    assert "Spec coverage" not in render_markdown(make_record())
    assert "Spec coverage" not in render_html(make_record())


def test_html_has_a_spec_coverage_section_with_the_recorded_text_escaped() -> None:
    page = render_html(coverage_record())
    assert "<h2>Spec coverage</h2>" in page
    assert "<li>Operations: 1 of 3 (33.3%)</li>" in page
    assert "Not covered, operations: GET /&lt;b&gt;, POST /x and 4 more" in page
    assert "GET /&lt;i&gt; -&gt; 418 and 3 more" in page
    assert "<b>" not in page and "<i>" not in page


def out_of_range_record() -> RunRecord:
    """A run stored before the ingest route checked its axes: the counts are out of range."""
    return make_record(
        "r2",
        spec_coverage={
            "operations": {"covered": 5, "total": 2, "unknown": 5},
            "responses": {"covered": -1, "total": 2},
            "parameters": {"covered": 0, "total": -2},
            "parameters_by_location": {"query": {"covered": 10**400, "total": 1}},
            "body_fields": {"covered": 1, "total": 3, "unknown": -3, "uncovered_omitted": -2},
            "security": {
                "covered": 0,
                "total": 2,
                "unknown": 10**400,
                "uncovered": ["key"],
                "uncovered_omitted": -1,
            },
            "undocumented": ["GET /pets -> 418"],
            "undocumented_omitted": -2,
        },
    )


EXPECTED_OUT_OF_RANGE = [
    "Operations: 2 of 2 (100%)",
    "Documented responses: 0 of 2 (0%)",
    "Parameters: 0 of 0",
    "Parameters in query: 1 of 1 (100%)",
    "Request body fields: 1 of 3 (33.3%)",
    "Security schemes tried without a credential: 0 of 2 (0%), 2 not shown by the record",
]


def test_markdown_clamps_a_stored_axis_that_is_out_of_range() -> None:
    section = render_markdown(out_of_range_record()).split("## Spec coverage")[1]
    for line in EXPECTED_OUT_OF_RANGE:
        assert "- " + line.replace("(", r"\(").replace(")", r"\)") in section
    assert not re.search(r"-\d", section)  # no negative number
    assert "more" not in section and "0000" not in section
    assert section.count("not shown") == 1  # none when negative or nothing is left of total
    assert "Not covered, security schemes tried without a credential: key" in section
    assert "does not declare: GET /pets -\\> 418" in section


def test_html_clamps_a_stored_axis_that_is_out_of_range() -> None:
    section = render_html(out_of_range_record()).split("<h2>Spec coverage</h2>")[1]
    for line in EXPECTED_OUT_OF_RANGE:
        assert f"<li>{line}</li>" in section
    assert not re.search(r"-\d", section)  # no negative number
    assert "more" not in section and "0000" not in section
    assert section.count("not shown") == 1  # none when negative or nothing is left of total
    assert "Not covered, security schemes tried without a credential: key</p>" in section
    assert "does not declare: GET /pets -&gt; 418</p>" in section


def test_html_for_a_clean_run_has_no_failure_section() -> None:
    page = render_html(make_record())
    assert "Failures" not in page and "Suite changes" not in page


def test_html_shows_missing_response() -> None:
    record = failing_record()
    result = record.results[0].model_copy(update={"exchanges": record.results[0].exchanges[:1]})
    page = render_html(record.model_copy(update={"results": [result]}))
    assert "no response" in page


def test_file_sinks_write_one_file_per_run(tmp_path: Path) -> None:
    out = tmp_path / "reports"
    sinks = load_sinks(["markdown", "html", "json"], SinkContext(output_dir=out))
    for sink in sinks:
        sink.publish(failing_record())
    assert sorted(p.name for p in out.iterdir()) == ["r1.html", "r1.json", "r1.md"]
    assert RunRecord.model_validate_json((out / "r1.json").read_text()) == failing_record()


def test_stdout_sink_prints_markdown(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    (sink,) = load_sinks(["stdout"], SinkContext(output_dir=tmp_path))
    sink.publish(make_record("r9"))
    assert "# Hermetic run r9" in capsys.readouterr().out


def test_builtin_names() -> None:
    assert set(BUILTIN_SINKS) == {"markdown", "html", "json", "stdout"}


class RecordingSink:
    published: list[str] = []  # noqa: RUF012

    def __init__(self, context: SinkContext) -> None:
        self.context = context

    def publish(self, record: RunRecord) -> None:
        RecordingSink.published.append(record.run_id)


def _entry_points(*eps: EntryPoint) -> object:
    return lambda group: [ep for ep in eps if ep.group == group]


def test_third_party_sinks_load_through_entry_points(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ep = EntryPoint("custom", f"{__name__}:RecordingSink", "hermetic.sinks")
    monkeypatch.setattr("hermetic.report.sinks.entry_points", _entry_points(ep))
    (sink,) = load_sinks(["custom"], SinkContext(output_dir=tmp_path))
    sink.publish(make_record("viaplugin"))
    assert RecordingSink.published == ["viaplugin"]


def test_a_third_party_sink_cannot_replace_a_builtin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ep = EntryPoint("json", f"{__name__}:RecordingSink", "hermetic.sinks")
    monkeypatch.setattr("hermetic.report.sinks.entry_points", _entry_points(ep))
    (sink,) = load_sinks(["json"], SinkContext(output_dir=tmp_path))
    assert type(sink) is BUILTIN_SINKS["json"]


def test_a_sink_that_fails_to_import_is_a_sink_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ep = EntryPoint("broken", "no_such_module_xyz:Sink", "hermetic.sinks")
    monkeypatch.setattr("hermetic.report.sinks.entry_points", _entry_points(ep))
    with pytest.raises(SinkError, match="failed to load"):
        load_sinks(["broken"], SinkContext(output_dir=tmp_path))


def test_unknown_sink_lists_the_available_ones(tmp_path: Path) -> None:
    with pytest.raises(SinkError, match=r"unknown sink 'nope' \(available: html, json"):
        load_sinks(["nope"], SinkContext(output_dir=tmp_path))


def test_a_factory_that_raises_is_a_sink_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken_factory(context: SinkContext) -> RecordingSink:
        raise RuntimeError("bad config")

    monkeypatch.setitem(BUILTIN_SINKS, "broken", broken_factory)
    with pytest.raises(SinkError, match="could not be created: bad config"):
        load_sinks(["broken"], SinkContext(output_dir=tmp_path))


def test_report_can_be_imported_first() -> None:
    import subprocess
    import sys

    done = subprocess.run(
        [sys.executable, "-c", "from hermetic.report import SinkContext"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stderr


def test_stdout_escapes_terminal_control_sequences(
    capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    record = failing_record()
    result = record.results[0].model_copy(update={"message": "evil \x1b]0;pwned\x07 \x1b[31mred"})
    (sink,) = load_sinks(["stdout"], SinkContext(output_dir=tmp_path))
    sink.publish(record.model_copy(update={"results": [result]}))
    out = capsys.readouterr().out
    assert "\x1b" not in out and "\x07" not in out
    assert "\\x1b]0;pwned\\x07" in out and "\n" in out


def test_markdown_does_not_render_recorded_text_as_markup() -> None:
    record = failing_record()
    evil = record.results[0].model_copy(
        update={"test_id": "t[![x](http://evil/p.png)](http://evil)\n# injected"}
    )
    text = render_markdown(record.model_copy(update={"results": [evil]}))
    assert "![x](" not in text and "\n# injected" not in text
    assert "t\\[\\!\\[x\\]\\(http://evil/p.png\\)\\]\\(http://evil\\) \\# injected" in text
