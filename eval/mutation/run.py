"""Fault recall of a suite that already exists: run it through a mutating proxy.

For one service, the suite is run `--control-runs` times with no mutation and once per mutant,
each time with `hermetic run` (never `--generate`: no model call, no cost) against a proxy in
front of `--target`. A mutant is killed when a test that passed in every control run fails with
it, survived when no such test fails and the mutant changed at least one response, and not
exercised when it never changed a response (it is left out of the recall).

    uv run python -m eval.mutation.run --suite S --spec openapi.json --target URL --service ID
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from eval.common import EvalError, md_cell, short_id, warn
from eval.mutation.operators import (
    Mutant,
    MutationError,
    all_500_mutant,
    plan_mutants,
)
from eval.mutation.proxy import ProxyServer, Stats, split_target
from hermetic.execute import resolve_target
from hermetic.execute.auth import AuthError, login_file_requests
from hermetic.history.file_store import FileRunStore
from hermetic.history.store import RunStoreError
from hermetic.ingest import IngestError, ingest
from hermetic.routes import Routes
from hermetic.service import SERVICE_PATTERN
from hermetic.text import printable

KILLED, SURVIVED, NOT_EXERCISED, ERRORED = "killed", "survived", "not_exercised", "error"
_FAILED = ("failed", "error")
_HERMETIC = "import sys; from hermetic.cli import app; sys.exit(app())"
DEFAULT_OUT = Path("eval/results")


class RunnerError(Exception):
    """One run of the suite that gave no record; the mutant is reported as an error."""


@dataclass(frozen=True)
class Execution:
    """What one run of the suite against the proxy showed."""

    statuses: dict[str, str]  # test id -> status
    reached: int = 0
    fired: int = 0
    proxy_errors: tuple[str, ...] = ()


Executor = Callable[[Mutant | None], Execution]


@dataclass(frozen=True)
class Baseline:
    """What the control runs say of the suite, before any mutation."""

    stable_pass: frozenset[str]  # passed in every control run: the tests that may kill
    failing: frozenset[str]  # failed or errored in every control run: subtracted
    flaky: frozenset[str]  # status differs between runs, or missing from one: left out
    tests: int


def build_baseline(runs: Sequence[dict[str, str]]) -> Baseline:
    names = sorted(set().union(*(run.keys() for run in runs)))
    stable_pass: set[str] = set()
    failing: set[str] = set()
    flaky: set[str] = set()
    for name in names:
        # A failure and an error are the same to a kill decision: the test did not pass.
        seen = {"failed" if run.get(name) in _FAILED else run.get(name) for run in runs}
        if len(seen) > 1:
            flaky.add(name)
        elif seen == {"passed"}:
            stable_pass.add(name)
        elif seen == {"failed"}:
            failing.add(name)
    return Baseline(frozenset(stable_pass), frozenset(failing), frozenset(flaky), len(names))


@dataclass
class MutantResult:
    mutant: Mutant
    verdict: str
    killed_by: list[str] = field(default_factory=list)
    reached: int = 0
    fired: int = 0
    error: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            **self.mutant.to_json(),
            "verdict": self.verdict,
            "killed_by": self.killed_by,
            "reached": self.reached,
            "fired": self.fired,
            "error": self.error,
        }


def classify(mutant: Mutant, baseline: Baseline, run: Execution) -> MutantResult:
    """Errored when the proxy failed; not exercised when it changed nothing; else killed by the
    control-passing tests that now fail, or survived."""
    if run.proxy_errors:  # the proxy failed: a failing test may be its doing, not the mutant's
        shown = "; ".join(sorted(set(run.proxy_errors))[:3])
        return MutantResult(
            mutant, ERRORED, [], run.reached, run.fired, f"proxy error: {printable(shown)[:300]}"
        )
    if not run.fired:  # nothing was changed, so no failure can be put down to the mutant
        return MutantResult(mutant, NOT_EXERCISED, [], run.reached, run.fired)
    killed_by = sorted(t for t in baseline.stable_pass if run.statuses.get(t) in _FAILED)
    verdict = KILLED if killed_by else SURVIVED
    return MutantResult(mutant, verdict, killed_by, run.reached, run.fired)


def recall(results: Sequence[MutantResult]) -> dict[str, Any]:
    counts = {
        v: sum(1 for r in results if r.verdict == v)
        for v in (KILLED, SURVIVED, NOT_EXERCISED, ERRORED)
    }
    decided = counts[KILLED] + counts[SURVIVED]
    return {**counts, "recall": counts[KILLED] / decided if decided else None}


def summarize(results: Sequence[MutantResult]) -> dict[str, Any]:
    by_operation: dict[str, list[MutantResult]] = defaultdict(list)
    by_operator: dict[str, list[MutantResult]] = defaultdict(list)
    for result in results:
        by_operation[result.mutant.operation_id or "(all)"].append(result)
        by_operator[result.mutant.operator].append(result)
    return {
        **recall(results),
        "by_operation": {k: recall(v) for k, v in sorted(by_operation.items())},
        "by_operator": {k: recall(v) for k, v in sorted(by_operator.items())},
    }


@dataclass
class Evaluation:
    baseline: Baseline
    control_errors: list[str]
    results: list[MutantResult]
    sanity: dict[str, Any] | None
    problems: list[str]  # what makes the run's numbers unusable; any one means exit 1


def evaluate(
    execute: Executor, mutants: Sequence[Mutant], *, control_runs: int, sanity: bool
) -> Evaluation:
    runs: list[dict[str, str]] = []
    control_errors: list[str] = []
    problems: list[str] = []
    for _ in range(control_runs):
        try:
            outcome = execute(None)
        except (RunnerError, MutationError, OSError) as exc:
            raise EvalError(f"the control run failed: {printable(str(exc))[:300]}") from exc
        runs.append(outcome.statuses)
        control_errors.extend(outcome.proxy_errors)
    if control_errors:  # tests the proxy broke would read as failing or flaky tests
        shown = "; ".join(sorted(set(control_errors))[:3])
        problems.append(f"the proxy failed during the control: {printable(shown)[:300]}")
    baseline = build_baseline(runs)
    if control_runs == 1:
        warn("one control run cannot tell a flaky test from a stable one")
    if not baseline.stable_pass:
        problems.append("no test passes in every control run, so nothing can kill a mutant")
    sanity_result: dict[str, Any] | None = None
    if sanity:
        sanity_result = _sanity(execute, baseline)
        if not sanity_result["ok"]:
            problems.append(f"sanity check failed: {sanity_result['detail']}")
    results: list[MutantResult] = []
    for mutant in mutants:
        try:
            results.append(classify(mutant, baseline, execute(mutant)))
        except (RunnerError, MutationError, OSError) as exc:  # one mutant's failure keeps the rest
            results.append(MutantResult(mutant, ERRORED, error=printable(str(exc))[:300]))
    return Evaluation(baseline, control_errors, results, sanity_result, problems)


def _sanity(execute: Executor, baseline: Baseline) -> dict[str, Any]:
    """The all_500 mutant must be killed by a suite that passes anything in the control."""
    if not baseline.stable_pass:
        return {"ok": False, "detail": "no passing test to kill it with", "killed_by": 0}
    try:
        result = classify(all_500_mutant(), baseline, execute(all_500_mutant()))
    except (RunnerError, MutationError, OSError) as exc:
        return {
            "ok": False,
            "detail": f"the run failed: {printable(str(exc))[:300]}",
            "killed_by": 0,
        }
    survivors = sorted(baseline.stable_pass - set(result.killed_by))
    ok = result.verdict == KILLED
    return {
        "ok": ok,
        "detail": "all_500 killed" if ok else f"all_500 was {result.verdict}",
        "killed_by": len(result.killed_by),
        "passing_in_control": len(baseline.stable_pass),
        "still_passing": [short_id(t) for t in survivors],
    }


def login_requests(auth_values: Sequence[str], target: str) -> frozenset[tuple[str, str]]:
    """(method, full path) of each request `hermetic run` makes for a `login=FILE` credential.

    `--auth login=FILE` and `--identity NAME=login=FILE` fetch the token with a request to the
    run's `--target`, which here is the proxy. That request is the run's own, not one of the
    suite's, so the proxy must pass it on untouched (mutated, it fails the run before any test).
    """
    _, base = split_target(target)
    found: set[tuple[str, str]] = set()
    for value in auth_values:
        kind, _, path = value.partition("=")
        if kind != "login":
            continue
        try:  # every step of a login is the run's own request, a GET for a CSRF cookie included
            found |= {(method, base + route) for method, route in login_file_requests(path)}
        except AuthError as exc:
            raise EvalError(f"--auth login=: {printable(str(exc))[:200]}") from exc
    return frozenset(found)


def login_operation_ids(routes: Routes, requests: frozenset[tuple[str, str]]) -> frozenset[str]:
    """The spec's operations that those requests are: they are not mutated, so no mutant is made
    for them (it could only come out not exercised, after a full run of the suite each). An
    operation whose path has parameters is kept: the suite reaches it on other paths, and only the
    login's own path is passed through."""
    found = (routes.operation_for(method, path) for method, path in sorted(requests))
    return frozenset(op.operation_id for op in found if op is not None and "{" not in op.path)


def make_executor(
    *,
    suite: Path,
    spec: Path,
    target: str,
    service: str,
    routes: Routes,
    auth_args: Sequence[str],
    passthrough: frozenset[tuple[str, str]] = frozenset(),
    request_timeout: float,
    run_timeout: float,
    scratch: Path,
) -> Executor:
    counter = 0

    def execute(mutant: Mutant | None) -> Execution:
        nonlocal counter
        counter += 1
        work = scratch / f"run-{counter}"
        history = work / "runs"
        history.mkdir(parents=True)
        try:
            with ProxyServer(target, routes, mutant, passthrough) as proxy:
                command = [
                    sys.executable,
                    "-c",
                    _HERMETIC,
                    "run",
                    str(suite),
                    "--target",
                    proxy.url,
                    "--spec",
                    str(spec),
                    "--service",
                    service,
                    "--history-dir",
                    str(history),
                    "--report-dir",
                    str(work / "reports"),
                    "--report",
                    "json",
                    "--timeout",
                    str(request_timeout),
                    "--no-service-checks",  # only the suite's tests are scored
                    *auth_args,
                ]
                try:
                    done = subprocess.run(
                        command,
                        capture_output=True,
                        text=True,
                        stdin=subprocess.DEVNULL,
                        timeout=run_timeout,
                        check=False,
                        env=os.environ.copy(),
                    )
                except (OSError, subprocess.TimeoutExpired) as exc:
                    raise RunnerError(
                        f"hermetic run did not finish: {printable(str(exc))[:200]}"
                    ) from exc
            statuses = _statuses(history, service, done)
            stats: Stats = proxy.stats
            return Execution(statuses, stats.reached, stats.fired, tuple(stats.errors))
        finally:
            shutil.rmtree(work, ignore_errors=True)

    return execute


def _statuses(
    history: Path, service: str, done: subprocess.CompletedProcess[str]
) -> dict[str, str]:
    store = FileRunStore(history)
    try:
        runs = store.list(service)
        if not runs:
            raise RunnerError(
                f"hermetic run exited {done.returncode} without a record: "
                f"{printable(done.stderr.strip())[-300:]}"
            )
        record = store.get(service, runs[0].run_id)
    except RunStoreError as exc:
        raise RunnerError(f"the run's record cannot be read: {exc}") from exc
    return {r.test_id: r.status for r in record.results}


def _pct(part: int, whole: int) -> str:
    return f"{100 * part / whole:.1f}%" if whole else "n/a"


def _row(name: str, counts: dict[str, Any]) -> str:
    decided = counts[KILLED] + counts[SURVIVED]
    return (
        f"| {md_cell(name)} | {counts[KILLED]} | {counts[SURVIVED]} | {counts[NOT_EXERCISED]} | "
        f"{counts[ERRORED]} | {_pct(counts[KILLED], decided)} |"
    )


def render(data: dict[str, Any], evaluation: Evaluation) -> str:
    summary, control = data["summary"], data["control"]
    lines = [
        f"# Fault recall: {md_cell(data['service'])}",
        "",
        f"Seed {data['seed']}; cost {data['cost_usd']} (no model call). Mutants are response "
        "mutations through a proxy; see eval/README.md for what a kill means and its limits.",
        "",
        f"**Fault recall: {summary[KILLED]}/{summary[KILLED] + summary[SURVIVED]} = "
        f"{_pct(summary[KILLED], summary[KILLED] + summary[SURVIVED])}** "
        f"({summary[NOT_EXERCISED]} not exercised and {summary[ERRORED]} errored, both left out).",
        "",
        "## Control",
        "",
        f"- Control runs: {control['runs']}; tests seen: {control['tests']}",
        f"- Passing in every run (can kill): {len(control['passing'])}",
        f"- Failing in every run (subtracted): {len(control['failing'])}",
        f"- Flaky (left out of kill decisions): {len(control['flaky'])}",
    ]
    for key, title in (("failing", "Baseline failures"), ("flaky", "Flaky tests")):
        if control[key]:
            lines.append(
                f"- {title}: "
                + ", ".join(
                    md_cell(name) for name in sorted({short_id(t) for t in control[key]})[:20]
                )
            )
    if control["proxy_errors"]:
        lines.append(f"- Proxy errors in the control: {len(control['proxy_errors'])}")
    if data["sanity"] is not None:
        sanity = data["sanity"]
        lines += [
            "",
            "## Sanity",
            "",
            f"- {'PASS' if sanity['ok'] else 'FAIL'}: {md_cell(sanity['detail'])}",
        ]
    for problem in data["problems"]:
        lines.append(f"- PROBLEM: {md_cell(problem)}")
    for key, title in (("by_operator", "operator"), ("by_operation", "operation")):
        lines += [
            "",
            f"## By {title}",
            "",
            f"| {title} | killed | survived | not exercised | errored | recall |",
            "| --- | --- | --- | --- | --- | --- |",
        ]
        lines += [_row(name, counts) for name, counts in summary[key].items()]
    survivors = [r for r in evaluation.results if r.verdict == SURVIVED]
    lines += ["", "## Survivors", ""]
    if survivors:
        lines += [
            f"- {md_cell(r.mutant.operation_id)} / {md_cell(r.mutant.operator)} "
            f"{md_cell(json.dumps(r.mutant.params, sort_keys=True))}: changed {r.fired} response(s)"
            for r in survivors
        ]
        lines.append("")
        lines.append(
            "A survivor can be an equivalent mutant: the suite is not necessarily at fault."
        )
    else:
        lines.append("None.")
    errored = [r for r in evaluation.results if r.verdict == ERRORED]
    if errored:
        lines += ["", "## Errors", ""]
        lines += [f"- {md_cell(r.mutant.id)}: {md_cell(r.error)}" for r in errored]
    return "\n".join(lines) + "\n"


def report_data(args: argparse.Namespace, evaluation: Evaluation) -> dict[str, Any]:
    base = evaluation.baseline
    return {
        "schema": 1,
        "service": args.service,
        "seed": args.seed,
        "per_operation": args.per_operation,
        "max_mutants": args.mutants,
        "control_runs": args.control_runs,
        "cost_usd": 0,
        "control": {
            "runs": args.control_runs,
            "tests": base.tests,
            "passing": sorted(base.stable_pass),
            "failing": sorted(base.failing),
            "flaky": sorted(base.flaky),
            "proxy_errors": sorted(set(evaluation.control_errors))[:20],
        },
        "sanity": evaluation.sanity,
        "problems": evaluation.problems,
        "mutants": [r.to_json() for r in evaluation.results],
        "summary": summarize(evaluation.results),
    }


def parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        prog="python -m eval.mutation.run", description=(__doc__ or "").split("\n\n")[0]
    )
    parser.add_argument("--suite", type=Path, required=True, help="an existing pytest suite")
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--target", required=True, help="the real service, with its base path")
    parser.add_argument("--service", required=True)
    parser.add_argument("--auth", action="append", default=[], help="passed to hermetic run")
    parser.add_argument("--no-auth", action="store_true", help="passed to hermetic run")
    parser.add_argument("--identity", action="append", default=[], help="passed to hermetic run")
    parser.add_argument("--timeout", type=float, default=30.0, help="per-request, seconds")
    parser.add_argument("--run-timeout", type=float, default=1800.0, help="per suite run, seconds")
    parser.add_argument("--mutants", "--max-mutants", dest="mutants", type=int, default=20)
    parser.add_argument("--per-operation", type=int, default=2)
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--control-runs", type=int, default=3)
    parser.add_argument("--history-root", type=Path, help="where the scratch histories go")
    parser.add_argument(
        "--sanity", action="store_true", help="also run all_500; exit 1 if it survives"
    )
    parser.add_argument("--out", type=Path, help="JSON result; a .md summary goes beside it")
    return parser.parse_args(argv)


def validate(args: argparse.Namespace) -> None:
    if not re.fullmatch(SERVICE_PATTERN, args.service):
        raise EvalError(f"--service {printable(args.service)!r} is not a valid service name")
    if not args.suite.exists():
        raise EvalError(f"suite not found: {printable(str(args.suite))}")
    if not args.spec.is_file():
        raise EvalError(f"spec not found: {printable(str(args.spec))}")
    if not 1 <= args.control_runs <= 10:
        raise EvalError("--control-runs must be between 1 and 10")
    if args.mutants < 1 or args.per_operation < 1:
        raise EvalError("--mutants and --per-operation must be at least 1")
    if args.timeout <= 0 or args.run_timeout <= 0:
        raise EvalError("--timeout and --run-timeout must be positive")
    if args.no_auth and args.auth:
        raise EvalError("--auth and --no-auth cannot be given together")
    if args.history_root is not None and not args.history_root.is_dir():
        raise EvalError(f"--history-root is not a directory: {printable(str(args.history_root))}")
    split_target(args.target)


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        validate(args)
        try:
            model = ingest(args.spec)
        except IngestError as exc:
            raise EvalError(f"cannot read the spec: {exc}") from exc
        target, note = resolve_target(args.target, model.servers)
        if note:
            print(f"target: {printable(note)}")
        routes = Routes(model, target)
        # --identity gives NAME=<an --auth value>; either may be a login the run makes itself.
        passthrough = login_requests(
            [*args.auth, *(v.partition("=")[2] for v in args.identity)], target
        )
        logins = login_operation_ids(routes, passthrough)
        if logins:
            print(f"not mutated, the run's own login: {printable(', '.join(sorted(logins)))}")
        planned = model.model_copy(
            update={"operations": [o for o in model.operations if o.operation_id not in logins]}
        )
        mutants = plan_mutants(
            planned, seed=args.seed, per_operation=args.per_operation, max_mutants=args.mutants
        )
        auth_args = [a for pair in (("--auth", v) for v in args.auth) for a in pair]
        auth_args += [a for pair in (("--identity", v) for v in args.identity) for a in pair]
        if args.no_auth:
            auth_args.append("--no-auth")
        with tempfile.TemporaryDirectory(
            prefix="hermetic-mutation-", dir=args.history_root
        ) as scratch:
            executor = make_executor(
                suite=args.suite,
                spec=args.spec,
                target=target,
                service=args.service,
                routes=routes,
                auth_args=auth_args,
                passthrough=passthrough,
                request_timeout=args.timeout,
                run_timeout=args.run_timeout,
                scratch=Path(scratch),
            )
            evaluation = evaluate(
                executor, mutants, control_runs=args.control_runs, sanity=args.sanity
            )
        data = report_data(args, evaluation)
        text = render(data, evaluation)
        out = args.out or DEFAULT_OUT / f"mutation-{args.service}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        out.with_suffix(".md").write_text(text, encoding="utf-8")
    except (EvalError, MutationError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    except OSError as exc:
        print(f"error: {printable(str(exc))}", file=sys.stderr)
        return 2
    print(text)
    return 1 if evaluation.problems else 0


if __name__ == "__main__":
    sys.exit(main())
