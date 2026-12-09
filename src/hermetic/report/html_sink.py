"""HTML report: one self-contained file, no scripts. All recorded text is escaped."""

from __future__ import annotations

from html import escape

from hermetic.contract.coverage import CodeCoverage, SpecCoverage
from hermetic.contract.record import (
    FIRST_CAUSE,
    CanaryReport,
    Exchange,
    LogExcerpt,
    Outage,
    RunRecord,
    first_causes_first,
    summarize,
)
from hermetic.report.auth_notice import auth_notice
from hermetic.report.markdown import (
    CODE_COVERAGE_CAVEAT,
    axis_line,
    canary_lines,
    cause_line,
    cause_tests,
    code_coverage_files,
    code_coverage_lines,
    counted,
    coverage_axes,
    heading_status,
    marked,
    outage_summary,
    outages_heading,
    single_request,
    uncovered_note,
    undocumented_note,
)
from hermetic.report.sinks import SinkContext
from hermetic.report.tls_notice import tls_notice

_STYLE = (
    "body{font:14px system-ui,sans-serif;max-width:60rem;margin:2rem auto;padding:0 1rem}"
    "pre{background:#f4f4f4;padding:.5rem;overflow:auto;white-space:pre-wrap}"
    ".failed,.error{color:#b00020}.passed{color:#1b7f3b}"
    "mark{background:#fff3b0}mark.other{background:#e4e4e4}"
    ".security{color:#b00020;font-weight:600}"
)


def _exchange(exchange: Exchange) -> str:
    status = "no response" if exchange.status_code is None else str(exchange.status_code)
    body = exchange.response_body or ""
    who = f" (as {exchange.identity})" if exchange.identity else ""
    return (
        f"<p>{escape(exchange.method)} {escape(exchange.url)} &rarr; {escape(status)}"
        f"{escape(who)}</p>"
        f"<pre>{escape(body)}</pre>"
    )


def _spec_coverage(coverage: SpecCoverage) -> str:
    axes = coverage_axes(coverage)
    items = "".join(f"<li>{escape(axis_line(label, axis))}</li>" for label, axis in axes)
    parts = [f"<h2>Spec coverage</h2><ul>{items}</ul>"]
    for label, axis in axes:
        if axis.uncovered:
            parts.append(
                f"<p>Not covered, {escape(label.lower())}: {escape(uncovered_note(axis))}</p>"
            )
    if coverage.undocumented:
        names = undocumented_note(coverage)
        parts.append(f"<p>Answered with a status the spec does not declare: {escape(names)}</p>")
    return "".join(parts)


def _code_coverage(code: CodeCoverage) -> str:
    items = "".join(f"<li>{escape(line)}</li>" for line in code_coverage_lines(code))
    parts = [f"<h2>Code coverage</h2><ul>{items}</ul>"]
    if code.error is None:
        parts.append(f"<p>{escape(CODE_COVERAGE_CAVEAT)}</p>")
    if code.files:
        rows = "".join(f"<li>{escape(row)}</li>" for row in code_coverage_files(code))
        parts.append(f"<p>Files with the most lines not executed:</p><ul>{rows}</ul>")
    return "".join(parts)


def _canary(canary: CanaryReport) -> str:
    items = "".join(f"<li>{escape(line)}</li>" for line in canary_lines(canary))
    return f"<h2>Service health between tests</h2><ul>{items}</ul>"


def _outage(outage: Outage) -> str:
    parts = [f"<h3>During {escape(outage.test_id)}</h3>"]
    if outage.operation_id:
        parts.append(f"<p>Operation: {escape(outage.operation_id)}</p>")
    if outage.trace_id:
        parts.append(f"<p>Trace id: {escape(outage.trace_id)}</p>")
    parts.append(f"<p>{escape(outage_summary(outage))}</p>")
    parts.append(f"<p>The request:</p><pre>{escape(outage.curl)}</pre>")
    if outage.failed_tests and not single_request(outage):  # one test: the one named above
        more = outage.failed - len(outage.failed_tests)
        items = [f"<li>{escape(test_id)}</li>" for test_id in outage.failed_tests]
        items += [f"<li>and {more} more</li>"] if more else []
        parts.append(
            f"<p>Tests that failed on a request left unanswered:</p><ul>{''.join(items)}</ul>"
        )
    window = f"{outage.started_at} to {outage.answered_again_at or 'the end of the run'}"
    parts += [_logs(excerpt, window, outage.test_id) for excerpt in outage.logs]
    return "".join(parts)


def _marked_text(excerpt: LogExcerpt, owner: str) -> str:
    """The excerpt's lines, escaped, each one that carries a trace id of the run highlighted."""
    by_line = {mark.line: mark.test_id for mark in excerpt.marks}
    shown = []
    for index, line in enumerate(excerpt.text.split("\n")):
        test = by_line.get(index)
        if test is None:
            shown.append(escape(line))
        elif test == owner:
            shown.append(f"<mark>{escape(line)}</mark>")
        else:
            shown.append(f"<mark class='other' title='{escape(test)}'>{escape(line)}</mark>")
    return "\n".join(shown)


def _logs(excerpt: LogExcerpt, window: str, owner: str) -> str:
    head = f"<p>Service logs ({escape(excerpt.source)}, {escape(window)}):</p>"
    if excerpt.error:
        body = f"<p>Not read: {escape(excerpt.error)}</p>"
    elif excerpt.text:
        body = f"<pre>{_marked_text(excerpt, owner)}</pre>"
        own, others = marked(excerpt, owner)
        if own:
            body += "<p>Highlighted lines carry this test's trace id.</p>"
        if others:
            body += (
                "<p>Lines in grey carry the trace id of another test: "
                f"{escape(', '.join(others))}.</p>"
            )
    else:
        body = "<p>Nothing was printed in that time.</p>"
    cut = "<p>Earlier lines were left out.</p>" if excerpt.truncated else ""
    return head + body + cut


def render_html(record: RunRecord) -> str:
    summary = summarize(record)
    parts = [
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>",
        f"<title>Hermetic run {escape(record.run_id)}</title><style>{_STYLE}</style></head><body>",
        f"<h1>Hermetic run {escape(record.run_id)}</h1>",
        f"<p>Target: {escape(record.target)}<br>Started: {escape(record.started_at)}</p>",
        f"<p>Passed {summary.passed}, failed {summary.failed}, errors {summary.errors}, "
        f"skipped {summary.skipped}</p>",
    ]
    notice = auth_notice(record)
    if notice:
        parts.append(f"<p><strong>Auth:</strong> {escape(notice)}</p>")
    rejected = tls_notice(record)
    if rejected:
        parts.append(f"<p><strong>TLS:</strong> {escape(rejected)}</p>")
    if record.spec_coverage:
        parts.append(_spec_coverage(record.spec_coverage))
    if record.code_coverage:
        parts.append(_code_coverage(record.code_coverage))
    if record.canary:
        parts.append(_canary(record.canary))
    if record.cause_groups:
        items = "".join(
            ("<li class='security'>" if group.cause == FIRST_CAUSE else "<li>")
            + f"{escape(cause_line(group))}: {escape(cause_tests(group))}</li>"
            for group in first_causes_first(record.cause_groups)
        )
        if record.cause_groups_omitted:
            items += f"<li>and {counted(record.cause_groups_omitted, 'more group')}</li>"
        parts.append(f"<h2>Why tests did not pass</h2><ul>{items}</ul>")
    if record.outages:
        parts.append(f"<h2>{escape(outages_heading(record.outages))}</h2>")
        parts += [_outage(outage) for outage in record.outages]
    broken = [r for r in record.results if r.status in ("failed", "error")]
    if broken:
        parts.append("<h2>Failures</h2>")
    for result in broken:
        parts.append(
            f"<h3>{escape(result.test_id)} <span class='{result.status}'>"
            f"{escape(heading_status(result))}</span></h3>"
        )
        if result.cause_detail:
            parts.append(f"<p>Likely cause: {escape(result.cause_detail)}</p>")
        if result.trace_id:
            parts.append(f"<p>Trace id: {escape(result.trace_id)}</p>")
        if result.message:
            parts.append(f"<pre>{escape(result.message)}</pre>")
        if result.curl:
            parts.append(f"<p>Repro:</p><pre>{escape(result.curl)}</pre>")
        parts += [_exchange(e) for e in result.exchanges[-1:]]
        window = f"{result.started_at} to {result.finished_at}"
        parts += [_logs(excerpt, window, result.test_id) for excerpt in result.logs]
    warned = [r for r in record.results if r.warnings]
    if warned:
        parts.append("<h2>Warnings</h2>")
    for result in warned:
        items = "".join(f"<li>{escape(warning)}</li>" for warning in result.warnings)
        parts.append(f"<h3>{escape(result.test_id)}</h3><ul>{items}</ul>")
    if record.changes:
        parts.append("<h2>Suite changes</h2><ul>")
        parts += [
            f"<li>{escape(c.kind)}: {escape(c.test_id)}: {escape(c.reason)}</li>"
            for c in record.changes
        ]
        parts.append("</ul>")
    parts.append("</body></html>")
    return "".join(parts)


class HtmlSink:
    def __init__(self, context: SinkContext) -> None:
        self._dir = context.output_dir

    def publish(self, record: RunRecord) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        (self._dir / f"{record.run_id}.html").write_text(render_html(record), encoding="utf-8")
