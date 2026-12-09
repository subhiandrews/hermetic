"""Markdown report, written to a file and printed by the stdout sink."""

from __future__ import annotations

import re

import typer

from hermetic.contract.coverage import Axis, CodeCoverage, SpecCoverage, lines_percent, percent
from hermetic.contract.record import (
    CanaryProbeReport,
    CanaryReport,
    Cause,
    CauseGroup,
    LogExcerpt,
    Outage,
    RunRecord,
    TestResult,
    first_causes_first,
    summarize,
)
from hermetic.report.auth_notice import auth_notice
from hermetic.report.sinks import SinkContext
from hermetic.report.tls_notice import tls_notice


def _fence(text: str) -> str:
    """Wrap text in a code fence longer than any backtick run inside it."""
    longest = current = 0
    for char in text:
        current = current + 1 if char == "`" else 0
        longest = max(longest, current)
    ticks = "`" * max(3, longest + 1)
    return f"{ticks}\n{text}\n{ticks}"


_MARKDOWN_SPECIAL = re.compile(r"([\\`*_{}\[\]<>()#+!|~&])")


def _escape(text: str) -> str:
    """Escape Markdown syntax in recorded text, so an id or reason cannot render as a link or
    an image. Text is kept on one line."""
    return _MARKDOWN_SPECIAL.sub(r"\\\1", " ".join(text.split()))


def _window(result: TestResult) -> str:
    """When the test ran, for the heading of its logs: the times to search any other log for."""
    return f"{result.started_at} to {result.finished_at}"


OWN_MARK = ">"  # in the gutter of a line that carries this test's trace id
OTHER_MARK = "~"  # ... and of one that carries another test's


def _gutter(excerpt: LogExcerpt, owner: str) -> str:
    """The excerpt's text, with a mark before each line that carries a trace id of the run.

    Only an excerpt with marks gets the gutter, so an unmarked one copies as it was printed.
    """
    if not excerpt.marks:
        return excerpt.text
    by_line = {mark.line: mark.test_id for mark in excerpt.marks}
    shown = []
    for index, line in enumerate(excerpt.text.split("\n")):
        test = by_line.get(index)
        sign = " " if test is None else OWN_MARK if test == owner else OTHER_MARK
        shown.append(f"{sign} {line}")
    return "\n".join(shown)


def marked(excerpt: LogExcerpt, owner: str) -> tuple[bool, list[str]]:
    """Whether a line carries `owner`'s trace id, and the other tests whose ids lines carry."""
    others = list(dict.fromkeys(m.test_id for m in excerpt.marks if m.test_id != owner))
    return any(mark.test_id == owner for mark in excerpt.marks), others


def _logs(excerpt: LogExcerpt, window: str, owner: str) -> list[str]:
    lines = ["", f"Service logs ({_escape(excerpt.source)}, {window}):"]
    if excerpt.error:
        lines += ["", f"Not read: {_escape(excerpt.error)}"]
    elif excerpt.text:
        lines += ["", _fence(_gutter(excerpt, owner))]
        own, others = marked(excerpt, owner)
        if own:
            lines += ["", f"Lines marked `{OWN_MARK}` carry this test's trace id."]
        if others:
            named = _escape(", ".join(others))
            lines += [
                "",
                f"Lines marked `{OTHER_MARK}` carry the trace id of another test: {named}.",
            ]
    else:
        lines += ["", "Nothing was printed in that time."]
    if excerpt.truncated:
        lines += ["", "Earlier lines were left out."]
    return lines


CAUSE_TITLES: dict[Cause, str] = {
    "unprotected": "Security: protected operation answered without the run's credential",
    "service": "Service",
    "test": "Test could not set up",
    "undocumented": "Undocumented status",
    "schema": "Body does not match the declared schema",
    "expectation": "Declared status the test did not expect",
}
CAUSE_SHORT: dict[Cause, str] = {  # beside a failure's status in its heading
    "unprotected": "security: served without the run's credential",
    "service": "service",
    "test": "test setup",
    "undocumented": "undocumented status",
    "schema": "body does not match the declared schema",
    "expectation": "check the expectation",
}


def counted(number: int, word: str) -> str:
    """`1 test`, `2 tests`: a count and its noun."""
    return f"{number} {word}{'' if number == 1 else 's'}"


def cause_line(group: CauseGroup) -> str:
    """One line for a group of tests that went wrong for one reason. `app.js` writes the same."""
    tests = counted(group.tests, "test")
    if group.cause == "test":
        return f"{CAUSE_TITLES['test']}: {group.operation} refused with {group.status} ({tests})"
    answer = "no answer" if group.status is None else str(group.status)
    operations = counted(group.operations, "operation")
    logged = f", logged as {group.signature}" if group.signature else ""
    return f"{CAUSE_TITLES[group.cause]}: {answer} from {operations}{logged} ({tests})"


def heading_status(result: TestResult) -> str:
    """A failure's status, and its likely cause when it has one: `failed, service`."""
    return (
        result.status if result.cause is None else f"{result.status}, {CAUSE_SHORT[result.cause]}"
    )


def cause_tests(group: CauseGroup) -> str:
    """The tests a group names, and how many more it holds."""
    more = group.tests - len(group.test_ids)
    return ", ".join(group.test_ids) + (f" and {more} more" if more else "")


def single_request(outage: Outage) -> bool:
    """True for an outage of one request, with the next one answered: the service did not stay
    down. A server that drops one connection it cannot answer (an invalid header, say) and goes
    on serving reads that way, and so does a crash that was over at once; it is not told as the
    service having stopped. `app.js` holds the same rule."""
    return outage.unanswered == 1 and outage.answered_again_at is not None


def outages_heading(outages: list[Outage]) -> str:
    """The heading over a run's outages: a dropped request only when every one of them was
    one (see `single_request`), and a stop otherwise, an empty list included."""
    if outages and all(single_request(outage) for outage in outages):
        return "A request got no answer"
    return "The service stopped answering"


def outage_summary(outage: Outage) -> str:
    """One sentence on an outage: what was asked, how far the silence reached, how it ended."""
    how = (
        "the connection was dropped before an answer"
        if outage.request.no_response == "dropped"
        else "nothing accepted the connection"
    )
    asked = f"{outage.request.method} {outage.request.url} got no answer: {how}."
    if single_request(outage):
        failed = " The test failed on it." if outage.failed else ""
        return (
            f"{asked}{failed} The next request was answered, at {outage.answered_again_at}, "
            "so the service did not stay down."
        )
    after = outage.unanswered - 1
    reach = f" The {after} request(s) after it got no answer either." if after else ""
    failed = (
        f" {outage.failed} test(s) failed on a request left unanswered." if outage.failed else ""
    )
    end = (
        f" The service answered again at {outage.answered_again_at}."
        if outage.answered_again_at
        else " The service did not answer again before the run ended."
    )
    return f"{asked}{reach}{failed}{end}"


def axis_line(label: str, axis: Axis) -> str:
    """One line for an axis of the spec coverage: `Operations: 3 of 4 (75%)`. The html report
    uses the same words."""
    # A stored axis can break its counts (see `axis_problem`); they are clamped as `percent` is,
    # so a line never reads "-3 of 2" or "5 of 2"; `unknown` is held within what `covered` leaves
    # of `total`, and left out when that is nothing.
    total = max(axis.total, 0)
    covered = min(max(axis.covered, 0), total)
    share = percent(axis)
    shown = "" if share is None else f" ({share:g}%)"
    unknown = min(axis.unknown, total - covered)
    noted = f", {unknown} not shown by the record" if unknown > 0 else ""
    return f"{label}: {covered} of {total}{shown}{noted}"


def coverage_axes(coverage: SpecCoverage) -> list[tuple[str, Axis]]:
    """The axes of a spec coverage with their labels, in the order the reports show them."""
    return [
        ("Operations", coverage.operations),
        ("Documented responses", coverage.responses),
        ("Parameters", coverage.parameters),
        *[
            (f"Parameters in {name}", axis)
            for name, axis in coverage.parameters_by_location.items()
        ],
        ("Request body fields", coverage.body_fields),
        ("Security schemes tried without a credential", coverage.security),
    ]


def uncovered_note(axis: Axis) -> str:
    """The uncovered items an axis lists, and how many more it holds."""
    more = f" and {axis.uncovered_omitted} more" if axis.uncovered_omitted > 0 else ""
    return ", ".join(axis.uncovered) + more


def undocumented_note(coverage: SpecCoverage) -> str:
    """The undocumented statuses a record lists, and how many more it holds."""
    more = max(coverage.undocumented_omitted, 0)  # a stored count can be out of range
    return ", ".join(coverage.undocumented) + (f" and {more} more" if more else "")


def _spec_coverage(coverage: SpecCoverage) -> list[str]:
    lines = ["", "## Spec coverage", ""]
    lines += [f"- {_escape(axis_line(label, axis))}" for label, axis in coverage_axes(coverage)]
    for label, axis in coverage_axes(coverage):
        if axis.uncovered:
            lines += ["", f"Not covered, {label.lower()}: {_escape(uncovered_note(axis))}"]
    if coverage.undocumented:
        names = undocumented_note(coverage)
        lines += ["", f"Answered with a status the spec does not declare: {_escape(names)}"]
    return lines


CODE_COVERAGE_CAVEAT = (
    "This shows which lines ran while the tests did, not that any test checked what they did."
)


def code_coverage_lines(code: CodeCoverage) -> list[str]:
    """What a run's code coverage says, one plain line each (the reports escape them): the
    source and what wrote the report, the lines, the branches, and the files with the most lines
    left unexecuted. The html report uses the same words."""
    named = f" ({code.tool})" if code.tool else ""
    if code.error is not None:
        return [f"Source: {code.source}", f"Not collected: {code.error}"]
    share = lines_percent(code)
    shown = "" if share is None else f" ({share:g}%)"
    lines = [
        f"Source: {code.source}{named}",
        f"Lines executed: {code.lines_covered} of {code.lines_total}{shown}",
    ]
    if code.branches_covered is not None and code.branches_total is not None:
        branch = (
            f" ({round(100 * code.branches_covered / code.branches_total, 1):g}%)"
            if code.branches_total
            else ""
        )
        lines.append(f"Branches taken: {code.branches_covered} of {code.branches_total}{branch}")
    return lines


def code_coverage_files(code: CodeCoverage) -> list[str]:
    """The per-file rows, as `path: 3 of 10 lines`, and how many more the record left out."""
    rows = [f"{f.path}: {f.lines_covered} of {f.lines_total} lines" for f in code.files]
    if code.files_omitted:
        rows.append(f"and {code.files_omitted} more files")
    return rows


def _code_coverage(code: CodeCoverage) -> list[str]:
    lines = ["", "## Code coverage", ""]
    lines += [f"- {_escape(line)}" for line in code_coverage_lines(code)]
    if code.error is None:
        lines += ["", CODE_COVERAGE_CAVEAT]
    if code.files:
        lines += ["", "Files with the most lines not executed:", ""]
        lines += [f"- {_escape(row)}" for row in code_coverage_files(code)]
    return lines


CANARY_TITLES = {
    "strict": "Canary",
    "tolerant": "Canary for a missing id (any answer below 500 is healthy)",
}


FAILS_RUN = (
    "This run fails because of --fail-on-break (exit code 1): the tests' own results are unchanged"
)


def probe_lines(canary: CanaryProbeReport) -> list[str]:
    """What one canary saw, one plain line each (the reports escape them): the read it sent
    after every test, and for each break the test it followed and what the canary answered
    before and after. The html report uses the same words. A canary that was never broken has one
    line, so a healthy run says so without a section of its own."""
    title = CANARY_TITLES[canary.kind]
    if canary.state == "unavailable":
        what = f" {canary.operation}" if canary.operation else ""
        return [f"{title}{what}: not run: {canary.reason or 'no reason was recorded'}"]
    name = canary.operation or "no operation"
    lines = []
    if not canary.breaks and not canary.breaks_omitted and not canary.transient:
        lines.append(
            f"{title} {name}: {counted(canary.probes, 'request')}, answered after every test"
        )
    else:
        lines.append(
            f"{title} {name} is sent after every test; {counted(canary.probes, 'request')} sent"
        )
    if canary.transient:
        lines.append(
            f"{counted(canary.transient, 'failure')} answered again on the next request, sent "
            "moments later: counted as transient, and no test is blamed"
        )
    for found in canary.breaks:
        before = "nothing healthy" if found.before is None else str(found.before)
        at = f", at {found.at}" if found.at else ""
        lines.append(
            f"Stopped answering after {found.test_id} ({name}): it had answered {before}, then "
            f"{found.detail}{at}; {counted(found.tests_after, 'test')} ran after it while it "
            "still failed"
        )
        if found.recovered_after:
            lines.append(f"Answered again after {found.recovered_after}")
    if canary.breaks_omitted:
        lines.append(f"and {counted(canary.breaks_omitted, 'more break')}")
    if canary.tests_after_break:
        lines.append(
            f"{counted(canary.tests_after_break, 'test')} ran while the canary was failing: "
            "their failures may be consequences of the break, not faults of their own"
        )
    if canary.note:
        lines.append(f"Note: {canary.note}")
    return lines


def canary_lines(canary: CanaryReport) -> list[str]:
    """The lines of every canary of a run, the strict one first."""
    lines = [line for probe in canary.canaries for line in probe_lines(probe)]
    if canary.fails_run:
        lines.append(FAILS_RUN)
    return lines or ["Not run: no canary was recorded"]


def _canary(canary: CanaryReport) -> list[str]:
    lines = ["", "## Service health between tests", ""]
    return lines + [f"- {_escape(line)}" for line in canary_lines(canary)]


def _outage(outage: Outage) -> list[str]:
    lines = ["", f"### During {_escape(outage.test_id)}"]
    if outage.operation_id:
        lines.append(f"Operation: {_escape(outage.operation_id)}")
    if outage.trace_id:
        lines.append(f"Trace id: {_escape(outage.trace_id)}")
    lines += ["", _escape(outage_summary(outage))]
    lines += ["", "The request:", "", _fence(outage.curl)]
    if outage.failed_tests and not single_request(outage):  # one test: the one named above
        more = outage.failed - len(outage.failed_tests)
        lines += ["", "Tests that failed on a request left unanswered:", ""]
        lines += [f"- {_escape(test_id)}" for test_id in outage.failed_tests]
        if more:
            lines.append(f"- and {more} more")
    window = f"{outage.started_at} to {outage.answered_again_at or 'the end of the run'}"
    for excerpt in outage.logs:
        lines += _logs(excerpt, window, outage.test_id)
    return lines


def render_markdown(record: RunRecord) -> str:
    summary = summarize(record)
    lines = [
        f"# Hermetic run {_escape(record.run_id)}",
        "",
        f"- Target: {_escape(record.target)}",
        f"- Started: {record.started_at}",
        f"- Passed: {summary.passed}, failed: {summary.failed}, errors: {summary.errors}, "
        f"skipped: {summary.skipped}",
    ]
    if record.changes:
        lines.append(
            f"- Suite changes: {summary.added} added, {summary.modified} modified, "
            f"{summary.dropped} dropped"
        )
    notice = auth_notice(record)
    if notice:
        lines += ["", f"**Auth:** {_escape(notice)}"]
    rejected = tls_notice(record)
    if rejected:
        lines += ["", f"**TLS:** {_escape(rejected)}"]
    if record.spec_coverage:
        lines += _spec_coverage(record.spec_coverage)
    if record.code_coverage:
        lines += _code_coverage(record.code_coverage)
    if record.canary:
        lines += _canary(record.canary)
    if record.cause_groups:
        # First: a run of many failures is read by the few reasons behind them, a security
        # finding before any of them.
        lines += ["", "## Why tests did not pass", ""]
        lines += [
            f"- {_escape(cause_line(group))}: {_escape(cause_tests(group))}"
            for group in first_causes_first(record.cause_groups)
        ]
        if record.cause_groups_omitted:
            lines.append(f"- and {counted(record.cause_groups_omitted, 'more group')}")
    if record.outages:
        # Before the failures: it explains a run of them that no single one explains.
        lines += ["", f"## {outages_heading(record.outages)}"]
        for outage in record.outages:
            lines += _outage(outage)
    broken = [r for r in record.results if r.status in ("failed", "error")]
    if broken:
        lines += ["", "## Failures"]
        for result in broken:
            lines += ["", f"### {_escape(result.test_id)} ({heading_status(result)})"]
            if result.operation_id:
                lines.append(f"Operation: {_escape(result.operation_id)}")
            if result.cause_detail:
                lines.append(f"Likely cause: {_escape(result.cause_detail)}")
            if result.trace_id:
                lines.append(f"Trace id: {_escape(result.trace_id)}")
            if result.message:
                lines += ["", _fence(result.message)]
            if result.curl:
                lines += ["", "Repro:", "", _fence(result.curl)]
            for excerpt in result.logs:
                lines += _logs(excerpt, _window(result), result.test_id)
    warned = [r for r in record.results if r.warnings]
    if warned:
        lines += ["", "## Warnings"]
        for result in warned:
            lines += ["", f"### {_escape(result.test_id)}", ""]
            lines += [f"- {_escape(warning)}" for warning in result.warnings]
    if record.changes:
        lines += ["", "## Suite changes"]
        lines += [f"- {c.kind}: {_escape(c.test_id)}: {_escape(c.reason)}" for c in record.changes]
    return "\n".join(lines) + "\n"


class MarkdownSink:
    def __init__(self, context: SinkContext) -> None:
        self._dir = context.output_dir

    def publish(self, record: RunRecord) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        (self._dir / f"{record.run_id}.md").write_text(render_markdown(record), encoding="utf-8")


_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


def _printable(text: str) -> str:
    """Escape control characters (ANSI, OSC) so target-controlled text cannot drive a terminal."""
    return _CONTROL.sub(lambda m: f"\\x{ord(m.group()):02x}", text)


class StdoutSink:
    def __init__(self, context: SinkContext) -> None:
        del context

    def publish(self, record: RunRecord) -> None:
        typer.echo(_printable(render_markdown(record)))
