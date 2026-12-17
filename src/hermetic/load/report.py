"""A load run as text: a few lines for the terminal, Markdown and JSON files."""

from __future__ import annotations

import itertools
from collections.abc import Callable
from pathlib import Path

from hermetic.contract.load import LoadRun
from hermetic.load.pages import VOLUME
from hermetic.load.profile import GENERATOR_LIMIT, RECOVERED
from hermetic.load.races import CONCURRENCY
from hermetic.report.markdown import _escape, _fence

FORMATS = ("stdout", "markdown", "json")
_RATES_NOTE = (
    "A request still waiting past the latency limit (5s without one) when its level ended counts "
    "as an error in the findings, not in this table. The seconds after a heavy level include the "
    "answers it left behind."
)


def _headline(run: LoadRun) -> str:
    cut = ", partial" if run.partial else ""
    return (
        f"load run {run.load_id}: {run.stopped_because}{cut}, "
        f"{run.elapsed_s:.0f}s of a {run.budget_s:.0f}s budget"
    )


def _nothing_found(run: LoadRun) -> str:
    if run.kind == "recovery":
        if run.stopped_because == RECOVERED:
            return "the service came back within its limits"
        return "the restart was not seen through, so nothing is known of the recovery"
    if run.kind == VOLUME:
        return "nothing was found in the lists that were read"
    if run.kind == CONCURRENCY:
        return "no race was found in the writes that were tried"
    reached = "reached" if run.stopped_because == GENERATOR_LIMIT else "run"
    return f"no limit was broken at the rates that were {reached}"


def summary(run: LoadRun) -> list[str]:
    """What the terminal shows."""
    lines = [_headline(run)]
    if not run.findings:
        lines.append(_nothing_found(run))
    for finding in run.findings:
        sure = f" ({finding.confidence})" if finding.confidence else ""
        lines.append(f"{finding.kind}: {finding.title}{sure}")
        lines += [f"  {line}" for line in [finding.detail, *finding.evidence] if line]
        if finding.repro:
            lines.append(f"  again: {finding.repro}")
    lines += [f"note: {note}" for note in run.notes]
    return lines


def _rates(run: LoadRun) -> list[str]:
    """A row for each stretch of seconds at one rate."""
    rows = [
        "| Rate asked (rps) | Seconds | Sent | Failed answers | Worst p99 (ms) |",
        "| --- | --- | --- | --- | --- |",
    ]
    for rps, group in itertools.groupby(run.series, key=lambda bucket: bucket.target_rps):
        buckets = list(group)
        worst = max((b.p99_ms for b in buckets if b.p99_ms is not None), default=None)
        errors = sum(sum(b.errors.values()) for b in buckets)
        rows.append(
            f"| {rps:g} | {len(buckets)} | {sum(b.sent for b in buckets)} | {errors} | "
            f"{'-' if worst is None else f'{worst:.0f}'} |"
        )
    return rows


def _resources(run: LoadRun) -> list[str]:
    """Each thing watched: its first, last and highest reading."""
    named: dict[str, list[float]] = {}
    for sample in run.samples:
        named.setdefault(sample.name, []).append(sample.value)
    if not named:
        return []
    rows = [
        "",
        "## Resources",
        "",
        "| Reading | First | Last | Highest |",
        "| --- | --- | --- | --- |",
    ]
    for name, values in named.items():
        shown = [values[0], values[-1], max(values)]
        scale = 1024**2 if name == "memory_bytes" else 1
        label = "memory (MiB)" if name == "memory_bytes" else name
        rows.append(f"| {_escape(label)} | " + " | ".join(f"{v / scale:.1f}" for v in shown) + " |")
    return rows


def render_markdown(run: LoadRun) -> str:
    lines = [
        f"# Load run of {_escape(run.service)}",
        "",
        _escape(_headline(run)),
        "",
        f"Target: {_escape(run.target)}",
        "",
        "## Findings",
    ]
    if not run.findings:
        lines += ["", f"{_nothing_found(run).capitalize()}."]
    for finding in run.findings:
        lines += ["", f"### {_escape(finding.title)}", ""]
        if finding.detail:
            lines += [_escape(finding.detail), ""]
        lines += [f"- {_escape(line)}" for line in finding.evidence]
        if finding.confidence:
            lines.append(f"- Confidence: {_escape(finding.confidence)}")
        if finding.repro:
            lines += ["", "Run it again:", "", _fence(finding.repro)]
    if run.notes:
        lines += ["", "## Notes", "", *(f"- {_escape(note)}" for note in run.notes)]
    lines += ["", "## Rates", "", *_rates(run), "", _RATES_NOTE, *_resources(run)]
    if run.exemplars:
        lines += ["", "## Requests kept"]
    for exemplar in run.exemplars:
        status = exemplar.exchange.status_code or exemplar.exchange.no_response
        lines += ["", f"### {_escape(exemplar.reason)}: {_escape(str(status))}", ""]
        lines.append(f"Trace id: {_escape(exemplar.trace_id or '-')}")
        if exemplar.curl:
            lines += ["", _fence(exemplar.curl)]
    if run.profile.command:
        lines += ["", "## This run", "", _fence(run.profile.command)]
    return "\n".join(lines) + "\n"


def publish(run: LoadRun, formats: list[str], directory: Path, say: Callable[[str], None]) -> None:
    """Write the run in each format asked for; `OSError` when a file cannot be written."""
    files: dict[str, tuple[str, Callable[[], str]]] = {
        "markdown": (f"{run.load_id}.md", lambda: render_markdown(run)),
        "json": (f"{run.load_id}.json", lambda: run.model_dump_json(indent=2)),
    }
    for name in formats:
        if name == "stdout":
            for line in summary(run):
                say("".join(c if c.isprintable() else " " for c in line))
            continue
        file, render = files[name]
        directory.mkdir(parents=True, exist_ok=True)
        (directory / file).write_text(render(), encoding="utf-8")
        say(f"wrote {directory / file}")
