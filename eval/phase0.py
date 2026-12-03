"""Phase 0 of the test generation evaluation: what the runs already on disk say.

Reads the latest run of each service from a run history and reports, with no new run and no model
call:

* spec recall: how much of the spec the suite exercised, per axis;
* cost: what generating the suite cost, per operation of the spec, and its tokens;
* outcomes: passed and failed counts, and the failures by cause;
* known divergences: for each place a service is known to depart from its spec
  (`divergences.json`), the failing tests that hit it and their cause, or "not caught".

Usage, from the repository root:

    uv run python -m eval.phase0 --history-dir ~/hermetic-test-petstore/runs \\
        --spec ~/hermetic-test-petstore/openapi.json

A summary in Markdown goes to stdout and the full figures, as JSON, to `eval/results/phase0.json`.
The history is read from a copy; nothing in it is changed.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any, get_args

from eval.common import (
    UNLABELLED,
    EvalError,
    md_cell,
    open_history,
    select_records,
    short_id,
    warn,
)
from hermetic.coverage.models import Axis, SpecCoverage, percent
from hermetic.coverage.spec import spec_coverage
from hermetic.history import RunRecord, TestResult
from hermetic.history.models import Cause
from hermetic.ingest import IngestError, ServiceModel, ingest
from hermetic.service import is_valid_service
from hermetic.text import printable

DEFAULT_OUT = Path(__file__).parent / "results" / "phase0.json"
DEFAULT_DIVERGENCES = Path(__file__).parent / "divergences.json"
_MATCHER_KEYS = frozenset({"test", "operation", "cause", "status", "message"})
_NOT_PASSED = ("failed", "error")
_CAUSES = (*get_args(Cause), UNLABELLED)
Json = dict[str, Any]


# --- known divergences ---------------------------------------------------------------------


def load_divergences(path: Path) -> list[Json]:
    """The divergence table, checked: a mistake in it is a usage error, not a silent miss."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise EvalError(f"cannot read divergences {printable(str(path))}: {exc}") from exc
    rows = data.get("divergences") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        raise EvalError("divergences: expected an object with a 'divergences' list")
    seen: set[str] = set()
    for row in rows:
        problem = _divergence_problem(row, seen)
        if problem:
            raise EvalError(f"divergences: {problem}")
    return rows


def _divergence_problem(row: object, seen: set[str]) -> str | None:
    if not isinstance(row, dict):
        return "each entry must be an object"
    name = row.get("id")
    if not isinstance(name, str) or not name or name in seen:
        return f"missing or repeated id {name!r}"
    seen.add(name)
    if not isinstance(row.get("service"), str) or not is_valid_service(row["service"]):
        return f"{name}: 'service' must be a service id"
    if not isinstance(row.get("description"), str):
        return f"{name}: 'description' must be a string"
    matchers = row.get("matchers")
    if not isinstance(matchers, list) or not matchers:
        return f"{name}: 'matchers' must be a non-empty list"
    for matcher in matchers:
        if not isinstance(matcher, dict) or not matcher or set(matcher) - _MATCHER_KEYS:
            return f"{name}: a matcher must be an object with keys from {sorted(_MATCHER_KEYS)}"
        for key, value in matcher.items():
            want = int if key == "status" else str
            if not isinstance(value, want) or isinstance(value, bool):
                return f"{name}: matcher key {key!r} must be a {want.__name__}"
            if isinstance(value, str) and not value.strip():
                return f"{name}: matcher key {key!r} must not be empty (it would match every test)"
            if key == "cause" and value not in _CAUSES:
                return f"{name}: unknown cause {value!r}"
    return None


def _contains(haystack: str | None, needle: str) -> bool:
    return haystack is not None and needle.casefold() in haystack.casefold()


def _matches(matcher: Json, result: TestResult) -> bool:
    return all(_matches_key(key, value, result) for key, value in matcher.items())


def _matches_key(key: str, value: Any, result: TestResult) -> bool:
    if key == "test":
        return _contains(result.test_id, value)
    if key == "operation":
        return _contains(result.operation_id, value) or _contains(result.cause_operation, value)
    if key == "cause":
        return bool((result.cause or UNLABELLED) == value)
    if key == "status":
        return bool(result.cause_status == value)
    return _contains(result.message, value)  # "message": the loader allows no other key


def divergence_hits(
    divergences: Sequence[Json], service: str, results: Sequence[TestResult]
) -> list[Json]:
    """For each divergence of `service`: the failed or errored tests that matched it."""
    found: list[Json] = []
    failing = [r for r in results if r.status in _NOT_PASSED]
    for divergence in divergences:
        if divergence["service"] != service:
            continue
        hits = [r for r in failing if any(_matches(m, r) for m in divergence["matchers"])]
        found.append(
            {
                "id": divergence["id"],
                "description": divergence["description"],
                "caught": bool(hits),
                "tests": [
                    {"test_id": r.test_id, "status": r.status, "cause": r.cause or UNLABELLED}
                    for r in sorted(hits, key=lambda r: r.test_id)
                ],
            }
        )
    return found


# --- figures of one run --------------------------------------------------------------------


def _axis(axis: Axis) -> Json:
    return {
        "covered": axis.covered,
        "total": axis.total,
        "unknown": axis.unknown,
        "percent": percent(axis),
    }


def _axes(coverage: SpecCoverage) -> Json:
    axes = {
        "operations": _axis(coverage.operations),
        "responses": _axis(coverage.responses),
        "parameters": _axis(coverage.parameters),
        "body_fields": _axis(coverage.body_fields),
        "security": _axis(coverage.security),
    }
    for location, axis in sorted(coverage.parameters_by_location.items()):
        axes[f"parameters.{location}"] = _axis(axis)
    return axes


def recall(record: RunRecord, model: ServiceModel | None) -> Json:
    """Spec recall of the run: the figures it recorded, or, for an older record, worked out from
    its results against `model`. `source` says which."""
    out: Json = {"source": "unavailable", "axes": {}, "responses": None, "spec_matches_run": None}
    if model is not None and record.spec_hash is not None:
        out["spec_matches_run"] = record.spec_hash == model.spec_hash
    coverage = record.spec_coverage
    if coverage is not None:
        out["source"] = "recorded"
    elif model is not None:
        try:
            coverage = spec_coverage(model, record.results, record.target)
        except Exception as exc:  # informational: odd input must not stop the other figures
            out["error"] = f"{type(exc).__name__}: {exc}"
            return out
        out["source"] = "computed"
    if coverage is None:
        return out
    out["axes"] = _axes(coverage)
    out["responses"] = _responses(record, model, coverage)
    return out


def _responses(record: RunRecord, model: ServiceModel | None, coverage: SpecCoverage) -> Json:
    """Documented (operation, status) pairs seen, and which of them only a test that did not pass
    saw. A passing test is the nearest the record gets to "asserted": it may still not check the
    status, so the figure is a ceiling."""
    seen = coverage.responses.covered
    info: Json = {
        "seen": seen,
        "documented": coverage.responses.total,
        "undocumented_seen": len(coverage.undocumented) + coverage.undocumented_omitted,
        "seen_by_passing_tests": None,
        "seen_only_by_other_tests": None,
    }
    if model is not None:
        passing = [r for r in record.results if r.status == "passed"]
        try:
            by_passing = spec_coverage(model, passing, record.target).responses.covered
        except Exception as exc:  # informational: say why the split is missing
            info["error"] = f"{type(exc).__name__}: {exc}"
            return info
        info["seen_by_passing_tests"] = min(by_passing, seen)
        info["seen_only_by_other_tests"] = max(seen - by_passing, 0)
    return info


def cost(record: RunRecord, operations: int | None) -> Json:
    """What generation cost. It is the cost of the run that generated, in total: a run that reused
    a suite has none, and a regeneration of part of a suite is divided over all operations."""
    usage = record.generation
    out: Json = {"scope": "per run", "operations": operations, "recorded": usage is not None}
    if usage is None:
        return out
    per_op = operations if operations else None
    out.update(
        {
            "cost_usd": usage.cost_usd,
            "cost_usd_per_operation": _ratio(usage.cost_usd, per_op),
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cached_tokens": usage.cached_tokens,
            "input_tokens_per_operation": _ratio(usage.input_tokens, per_op),
            "output_tokens_per_operation": _ratio(usage.output_tokens, per_op),
            "calls": usage.calls,
            "retries": usage.retries,
            "models": sorted(usage.models),
        }
    )
    return out


def _ratio(total: float | None, count: int | None) -> float | None:
    return None if total is None or not count else round(total / count, 6)


def outcomes(record: RunRecord) -> Json:
    statuses = Counter(r.status for r in record.results)
    causes = Counter(r.cause or UNLABELLED for r in record.results if r.status != "passed")
    return {
        "total": len(record.results),
        "by_status": {k: statuses[k] for k in sorted(statuses)},
        "not_passed_by_cause": {k: causes[k] for k in sorted(causes)},
    }


def build_report(
    record: RunRecord,
    model: ServiceModel | None,
    spec_name: str | None,
    divergences: Sequence[Json],
    spec_error: str | None = None,
) -> Json:
    recalled = recall(record, model)
    operations: int | None = None
    if model is not None:
        operations = len(model.operations)
    elif record.spec_coverage is not None:
        operations = record.spec_coverage.operations.total
    return {
        "service": record.service,
        "run_id": record.run_id,
        "started_at": record.started_at,
        "target": record.target,
        "schema_version": record.schema_version,
        "tool_version": record.tool_version,
        "spec": {"file": spec_name, "operations": operations, "error": spec_error},
        "recall": recalled,
        "cost": cost(record, operations),
        "outcomes": outcomes(record),
        "divergences": divergence_hits(divergences, record.service, record.results),
    }


# --- command line --------------------------------------------------------------------------


def parse_specs(values: Sequence[str]) -> tuple[dict[str, Path], Path | None]:
    """`--spec` values: `SERVICE=PATH` for one service, a bare `PATH` for any other."""
    by_service: dict[str, Path] = {}
    fallback: Path | None = None
    for value in values:
        name, sep, path = value.partition("=")
        if sep and is_valid_service(name) and not os.path.exists(value):
            by_service[name] = Path(path)
        else:
            fallback = Path(value)
    return by_service, fallback


Loaded = tuple[ServiceModel | None, str | None]  # a spec's model, or why there is none


def _load_model(path: Path, cache: dict[Path, Loaded]) -> Loaded:
    if path not in cache:
        try:
            cache[path] = (ingest(path), None)
        except (IngestError, OSError) as exc:
            cache[path] = (None, f"cannot read the spec: {exc}")
    return cache[path]


def run(args: argparse.Namespace) -> list[Json]:
    divergences = load_divergences(args.divergences)
    by_service, fallback = parse_specs(args.spec)
    cache: dict[Path, Loaded] = {}
    reports: list[Json] = []
    with open_history(args.history_dir) as store:
        for record in select_records(store, args.service, args.run_id):
            path = by_service.get(record.service, fallback)
            model, error = (None, None) if path is None else _load_model(path, cache)
            if error:
                warn(f"{record.service}: {error}")
            name = None if path is None else path.name
            reports.append(build_report(record, model, name, divergences, error))
    return reports


def _num(value: float | None, digits: int = 4) -> str:
    return "n/a" if value is None else f"{value:.{digits}f}".rstrip("0").rstrip(".")


def _axis_cell(axes: Json, name: str) -> str:
    axis = axes.get(name)
    if axis is None:
        return "n/a"
    shown = "n/a" if axis["percent"] is None else f"{axis['percent']}%"
    return f"{axis['covered']}/{axis['total']} ({shown})"


def render_markdown(reports: Sequence[Json]) -> str:
    lines = ["# Phase 0 summary", ""]
    if not reports:
        return "\n".join([*lines, "No runs found.", ""])
    lines += ["## Spec recall", ""]
    lines += [
        "| service | run | schema | source | operations | responses | parameters "
        "| body fields | security | documented seen by passing tests | undocumented seen |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for r in reports:
        axes, responses = r["recall"]["axes"], r["recall"]["responses"]
        passing = "n/a"
        undocumented = "n/a"
        if responses is not None:
            undocumented = str(responses["undocumented_seen"])
            if responses["seen_by_passing_tests"] is not None:
                passing = f"{responses['seen_by_passing_tests']}/{responses['documented']}"
            elif "error" in responses:
                passing = f"error: {responses['error']}"
        source = r["recall"]["source"]
        if r["recall"]["spec_matches_run"] is False:
            source += " (spec differs from the run's)"
        for why in (r["spec"].get("error"), r["recall"].get("error")):
            if why:
                source += f" (error: {why})"
        lines.append(
            "| "
            + " | ".join(
                md_cell(c)
                for c in (
                    r["service"],
                    r["run_id"],
                    r["schema_version"],
                    source,
                    *(
                        _axis_cell(axes, n)
                        for n in (
                            "operations",
                            "responses",
                            "parameters",
                            "body_fields",
                            "security",
                        )
                    ),
                    passing,
                    undocumented,
                )
            )
            + " |"
        )
    lines += ["", "## Generation cost (per run, not per suite)", ""]
    lines += [
        "| service | operations | cost USD | USD per operation | input tokens | output tokens "
        "| output tokens per operation |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in reports:
        c = r["cost"]
        row = (
            [
                r["service"],
                _count(c["operations"]),
                "no generation recorded",
                "n/a",
                "n/a",
                "n/a",
                "n/a",
            ]
            if not c["recorded"]
            else [
                r["service"],
                _count(c["operations"]),
                _num(c["cost_usd"]),
                _num(c["cost_usd_per_operation"]),
                c["input_tokens"],
                c["output_tokens"],
                _num(c["output_tokens_per_operation"], 1),
            ]
        )
        lines.append("| " + " | ".join(md_cell(x) for x in row) + " |")
    lines += ["", "## Outcomes", ""]
    for r in reports:
        o = r["outcomes"]
        status = ", ".join(f"{k} {v}" for k, v in o["by_status"].items()) or "no results"
        causes = ", ".join(f"{k} {v}" for k, v in o["not_passed_by_cause"].items()) or "none"
        lines.append(f"- {md_cell(r['service'])}: {o['total']} tests: {md_cell(status)}.")
        lines.append(f"  Not passed by cause: {md_cell(causes)}.")
    lines += ["", "## Known divergences", ""]
    lines += ["| service | divergence | caught | tests (cause) |", "|---|---|---|---|"]
    for r in reports:
        for d in r["divergences"]:
            tests = d["tests"]
            shown = ", ".join(f"{short_id(t['test_id'])} ({t['cause']})" for t in tests[:3])
            if len(tests) > 3:
                shown += f", and {len(tests) - 3} more"
            lines.append(
                "| "
                + " | ".join(
                    md_cell(c)
                    for c in (
                        r["service"],
                        d["id"],
                        f"{len(tests)} tests" if tests else "not caught",
                        shown or "-",
                    )
                )
                + " |"
            )
    return "\n".join([*lines, ""])


def _count(value: int | None) -> str:
    return "n/a" if value is None else str(value)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="phase0", description="What the runs already on disk say about test generation."
    )
    parser.add_argument("--history-dir", type=Path, required=True, help="a run history directory")
    parser.add_argument(
        "--spec",
        action="append",
        default=[],
        metavar="[SERVICE=]PATH",
        help="the OpenAPI file; SERVICE=PATH names the service it is for (repeatable)",
    )
    parser.add_argument("--service", action="append", default=[], help="only this service")
    parser.add_argument("--run-id", help="this run instead of each service's latest")
    parser.add_argument("--divergences", type=Path, default=DEFAULT_DIVERGENCES)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where the JSON goes")
    args = parser.parse_args(argv)
    try:
        reports = run(args)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(
            json.dumps(reports, indent=2, sort_keys=True, ensure_ascii=True) + "\n",
            encoding="utf-8",
        )
    except (EvalError, OSError) as exc:
        print(f"error: {printable(str(exc))}", file=sys.stderr)
        return 2
    sys.stdout.write(render_markdown(reports))
    return 0


if __name__ == "__main__":
    sys.exit(main())
