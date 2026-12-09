"""Kill, survive and not-exercised; flakiness; determinism; and one run through the real CLI."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from eval.common import EvalError
from eval.mutation.operators import Mutant, MutationError
from eval.mutation.run import (
    ERRORED,
    KILLED,
    NOT_EXERCISED,
    SURVIVED,
    Evaluation,
    Execution,
    RunnerError,
    build_baseline,
    classify,
    evaluate,
    login_operation_ids,
    login_requests,
    main,
    render,
    summarize,
)
from eval.tests.upstream import SPEC, serve_upstream
from hermetic.ingest import ingest
from hermetic.routes import Routes

M1 = Mutant("a:flip_status:1", "a", "flip_status", {"status": 404})
M2 = Mutant("b:empty_body", "b", "empty_body", {})
M3 = Mutant("c:server_error", "c", "server_error", {})


def passed(*names: str, failed: tuple[str, ...] = ()) -> dict[str, str]:
    return {**dict.fromkeys(names, "passed"), **dict.fromkeys(failed, "failed")}


def test_baseline_subtracts_failures_and_drops_flaky_tests() -> None:
    runs = [
        {"t1": "passed", "t2": "failed", "t3": "passed", "t4": "passed", "t5": "skipped"},
        {"t1": "passed", "t2": "failed", "t3": "failed", "t4": "passed", "t5": "skipped"},
        {"t1": "passed", "t2": "error", "t3": "passed", "t4": "passed"},  # t5 is missing
    ]
    baseline = build_baseline(runs)
    assert baseline.stable_pass == {"t1", "t4"}
    assert baseline.failing == {"t2"}  # failed or errored every time
    assert baseline.flaky == {"t3", "t5"}  # differs between runs, or absent from one
    assert baseline.tests == 5


def test_classify_killed_survived_not_exercised() -> None:
    baseline = build_baseline([passed("t1", "t2", failed=("t3",))] * 2)
    killed = classify(
        M1, baseline, Execution(passed("t1", failed=("t2", "t3")), reached=2, fired=1)
    )
    assert (killed.verdict, killed.killed_by) == (KILLED, ["t2"])
    survived = classify(
        M1, baseline, Execution(passed("t1", "t2", failed=("t3",)), reached=3, fired=3)
    )
    assert survived.verdict == SURVIVED
    unused = classify(
        M1, baseline, Execution(passed("t1", "t2", failed=("t3",)), reached=0, fired=0)
    )
    assert unused.verdict == NOT_EXERCISED
    reached_only = classify(M1, baseline, Execution(passed("t1", "t2"), reached=4, fired=0))
    assert reached_only.verdict == NOT_EXERCISED  # reached but never applicable


def test_a_test_failing_in_the_control_cannot_kill_and_a_new_failure_can() -> None:
    baseline = build_baseline([passed("t1", failed=("bad",))] * 2)
    result = classify(M1, baseline, Execution(passed(failed=("t1", "bad")), fired=1))
    assert result.killed_by == ["t1"]  # `bad` failed before the mutation too


def test_a_missing_or_skipped_test_does_not_count_as_a_kill() -> None:
    baseline = build_baseline([passed("t1", "t2")] * 2)
    result = classify(M1, baseline, Execution({"t1": "skipped"}, fired=1))
    assert result.verdict == SURVIVED


def test_a_failure_without_a_change_is_not_a_kill() -> None:
    baseline = build_baseline([passed("t1", "t2")] * 2)
    result = classify(M1, baseline, Execution(passed("t1", failed=("t2",)), reached=1, fired=0))
    assert result.verdict == NOT_EXERCISED and result.killed_by == []


def test_a_proxy_error_makes_the_mutant_errored_and_the_text_is_escaped() -> None:
    baseline = build_baseline([passed("t1", "t2")] * 2)
    run = Execution(
        passed("t1", failed=("t2",)), reached=1, fired=1, proxy_errors=("ReadTimeout: <b>|x",)
    )
    result = classify(M1, baseline, run)
    assert result.verdict == ERRORED and result.killed_by == []
    assert result.error is not None and "ReadTimeout" in result.error
    assert summarize([result])["recall"] is None
    data = {
        "service": "s", "seed": 0, "cost_usd": 0, "sanity": None, "problems": [],
        "control": {"runs": 2, "tests": 2, "passing": ["t1", "t2"], "failing": [], "flaky": [],
                    "proxy_errors": []},
        "summary": summarize([result]),
    }  # fmt: skip
    evaluation = Evaluation(baseline, [], [result], None, [])
    text = render(data, evaluation)
    assert "ReadTimeout: \\<b\\>\\|x" in text


def test_proxy_errors_in_the_control_are_a_problem() -> None:
    def execute(mutant: Mutant | None) -> Execution:
        return Execution(passed("t1"), proxy_errors=("ReadTimeout: <slow>",))

    evaluation = evaluate(execute, [], control_runs=2, sanity=False)
    assert any("proxy failed during the control" in p for p in evaluation.problems)
    data = {
        "service": "s", "seed": 0, "cost_usd": 0, "sanity": None,
        "problems": evaluation.problems,
        "control": {"runs": 2, "tests": 1, "passing": ["t1"], "failing": [], "flaky": [],
                    "proxy_errors": evaluation.control_errors},
        "summary": summarize([]),
    }  # fmt: skip
    text = render(data, evaluation)
    assert "PROBLEM: the proxy failed during the control: ReadTimeout: \\<slow\\>" in text


def test_a_failure_with_a_change_and_no_proxy_error_is_a_kill() -> None:
    baseline = build_baseline([passed("t1")] * 2)
    assert classify(M1, baseline, Execution(passed(failed=("t1",)), fired=1)).verdict == KILLED


class Fake:
    """An executor that answers per mutant id."""

    def __init__(self, control: list[dict[str, str]], mutants: dict[str, Execution]) -> None:
        self.control = list(control)
        self.mutants = mutants
        self.calls: list[str | None] = []

    def __call__(self, mutant: Mutant | None) -> Execution:
        self.calls.append(mutant.id if mutant else None)
        if mutant is None:
            return Execution(self.control.pop(0))
        return self.mutants[mutant.id]


def test_evaluate_reports_recall_without_the_unexercised() -> None:
    fake = Fake(
        [passed("t1", "t2")] * 3,
        {
            M1.id: Execution(passed("t1", failed=("t2",)), fired=1),
            M2.id: Execution(passed("t1", "t2"), fired=2),
            M3.id: Execution(passed("t1", "t2"), fired=0),
        },
    )
    evaluation = evaluate(fake, [M1, M2, M3], control_runs=3, sanity=False)
    assert evaluation.problems == []
    summary = summarize(evaluation.results)
    assert (summary[KILLED], summary[SURVIVED], summary[NOT_EXERCISED]) == (1, 1, 1)
    assert summary["recall"] == 0.5  # 1 / (1 + 1): the unexercised mutant is not a survivor
    assert summary["by_operator"]["flip_status"]["recall"] == 1.0
    assert summary["by_operation"]["c"]["recall"] is None
    assert fake.calls == [None, None, None, M1.id, M2.id, M3.id]


def test_flaky_tests_cannot_kill() -> None:
    fake = Fake(
        [passed("t1", "t2"), passed("t1", failed=("t2",)), passed("t1", "t2")],
        {M1.id: Execution(passed("t1", failed=("t2",)), fired=1)},
    )
    evaluation = evaluate(fake, [M1], control_runs=3, sanity=False)
    assert evaluation.baseline.flaky == {"t2"}
    assert evaluation.results[0].verdict == SURVIVED  # only the flaky test failed


def test_sanity_passes_when_all_500_is_killed() -> None:
    all_500 = Execution(passed(failed=("t1", "t2")), fired=5)
    fake = Fake([passed("t1", "t2")] * 2, {"all_500": all_500})
    evaluation = evaluate(fake, [], control_runs=2, sanity=True)
    assert evaluation.problems == []
    assert evaluation.sanity is not None and evaluation.sanity["ok"]


def test_sanity_fails_loudly_when_all_500_survives() -> None:
    fake = Fake([passed("t1")] * 2, {"all_500": Execution(passed("t1"), fired=3)})
    evaluation = evaluate(fake, [], control_runs=2, sanity=True)
    assert evaluation.sanity is not None and not evaluation.sanity["ok"]
    assert evaluation.sanity["still_passing"] == ["t1"]
    assert evaluation.problems and "sanity" in evaluation.problems[0]


def test_a_suite_that_passes_nothing_cannot_be_scored() -> None:
    fake = Fake([passed(failed=("t1",))] * 2, {})
    evaluation = evaluate(fake, [], control_runs=2, sanity=True)
    assert any("nothing can kill" in p for p in evaluation.problems)
    assert evaluation.sanity is not None and not evaluation.sanity["ok"]


def test_a_run_that_gives_no_record_is_an_error_not_a_survivor() -> None:
    def execute(mutant: Mutant | None) -> Execution:
        if mutant is None:
            return Execution(passed("t1"))
        raise RunnerError("hermetic run exited 2 without a record: boom")

    evaluation = evaluate(execute, [M1], control_runs=1, sanity=False)
    assert evaluation.results[0].verdict == ERRORED
    assert summarize(evaluation.results)["recall"] is None


def test_a_proxy_that_will_not_start_errors_one_mutant_and_keeps_the_others(
    tmp_path: Path,
) -> None:
    def execute(mutant: Mutant | None) -> Execution:
        if mutant is M2:
            raise MutationError("the proxy did not start")
        if mutant is M3:
            raise OSError("address in use")
        return Execution(
            passed("t1", failed=()) if mutant is None else passed(failed=("t1",)), fired=1
        )

    evaluation = evaluate(execute, [M1, M2, M3], control_runs=1, sanity=False)
    verdicts = {r.mutant.id: r.verdict for r in evaluation.results}
    assert verdicts == {M1.id: KILLED, M2.id: ERRORED, M3.id: ERRORED}
    assert "did not start" in str(evaluation.results[1].error)
    # and the results file is still written by main from what was gathered
    data = {"mutants": [r.to_json() for r in evaluation.results]}
    out = tmp_path / "r.json"
    out.write_text(json.dumps(data))
    assert [m["verdict"] for m in json.loads(out.read_text())["mutants"]] == [
        KILLED, ERRORED, ERRORED,
    ]  # fmt: skip


def test_a_control_that_cannot_start_is_a_one_line_error() -> None:
    def execute(mutant: Mutant | None) -> Execution:
        raise OSError("no space left")

    with pytest.raises(EvalError, match="control run failed: no space left"):
        evaluate(execute, [M1], control_runs=1, sanity=False)


def test_a_failing_control_stops_the_run() -> None:
    def execute(mutant: Mutant | None) -> Execution:
        raise RunnerError("no record")

    with pytest.raises(EvalError, match="control run failed"):
        evaluate(execute, [M1], control_runs=2, sanity=False)


@pytest.mark.parametrize(
    "extra",
    [
        ["--control-runs", "0"],
        ["--mutants", "0"],
        ["--service", "Bad Name"],
        ["--timeout", "0"],
        ["--target", "ftp://x"],
        ["--auth", "bearer=X", "--no-auth"],
        ["--suite", "/nonexistent-suite"],
        ["--spec", "/nonexistent-spec.yml"],
    ],
)
def test_bad_arguments_are_one_line_errors(
    extra: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = tmp_path / "openapi.yml"
    spec.write_text(SPEC)
    base = [
        "--suite", str(tmp_path), "--spec", str(spec), "--target", "http://127.0.0.1:1/api",
        "--service", "items", "--out", str(tmp_path / "out.json"),
    ]  # fmt: skip
    code = main([*base, *extra])
    err = capsys.readouterr().err
    assert code == 2
    assert err.startswith("error: ") and err.count("\n") == 1


SUITE = """\
import pytest


@pytest.mark.operation("getItem")
def test_get_item(hermetic_client):
    response = hermetic_client.get("/items/1")
    assert response.status_code == 200
    assert response.json()["name"] == "widget"


@pytest.mark.operation("listItems")
def test_list_items(hermetic_client):
    response = hermetic_client.get("/items")
    assert response.status_code == 200
    assert response.json()[0]["id"] == 1


@pytest.mark.operation("getItem")
def test_missing_item(hermetic_client):
    assert hermetic_client.get("/items/2").status_code == 404


def test_known_to_fail(hermetic_client):
    assert hermetic_client.get("/items/1").status_code == 418
"""


def run_cli(tmp_path: Path, seed: int, name: str) -> tuple[int, dict[str, object]]:
    spec = tmp_path / "openapi.yml"
    spec.write_text(SPEC)
    suite = tmp_path / "suite"
    suite.mkdir(exist_ok=True)
    (suite / "test_items.py").write_text(SUITE)
    out = tmp_path / f"{name}.json"
    with serve_upstream() as upstream:
        code = main(
            [
                "--suite", str(suite), "--spec", str(spec), "--target", upstream.url,
                "--service", "items", "--no-auth", "--sanity", "--control-runs", "2",
                "--per-operation", "1", "--mutants", "10", "--seed", str(seed),
                "--out", str(out), "--history-root", str(tmp_path),
            ]
        )  # fmt: skip
    return code, json.loads(out.read_text())


def test_end_to_end_against_a_tiny_service(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, data = run_cli(tmp_path, seed=3, name="first")
    assert code == 0, capsys.readouterr().out
    control = data["control"]
    assert isinstance(control, dict)
    assert len(control["passing"]) == 5  # 3 tests and 2 response checks, all green
    assert [t.rsplit("::", 1)[-1] for t in control["failing"]] == ["test_known_to_fail"]
    assert control["flaky"] == []
    sanity = data["sanity"]
    assert (
        isinstance(sanity, dict) and sanity["ok"] and sanity["killed_by"] == 3
    )  # the three real tests; response checks ignore a 500
    mutants = {m["operation_id"]: m for m in data["mutants"]}  # type: ignore[attr-defined]
    assert mutants["getSecure"]["verdict"] == NOT_EXERCISED  # the suite never calls it
    assert mutants["getItem"]["verdict"] in (KILLED, SURVIVED)
    summary = data["summary"]
    assert isinstance(summary, dict) and summary[KILLED] >= 1
    assert summary[NOT_EXERCISED] >= 1
    assert data["cost_usd"] == 0
    assert (tmp_path / "first.md").read_text().startswith("# Fault recall: items")
    assert not list(tmp_path.glob("hermetic-mutation-*"))  # the scratch directory is gone


def test_the_same_seed_gives_the_same_result(tmp_path: Path) -> None:
    _, first = run_cli(tmp_path, seed=5, name="a")
    _, second = run_cli(tmp_path, seed=5, name="b")
    assert first == second


def login_file(tmp_path: Path, route: str = "/items") -> Path:
    path = tmp_path / "login.json"
    path.write_text(
        json.dumps(
            {
                "request": f"POST {route}",
                "body": {"name": "n"},
                "token": "/id",
                "header": "Authorization: Bearer {token}",
            }
        ),
        encoding="utf-8",
    )
    return path


def test_login_requests_find_the_run_own_login_under_the_base_path(tmp_path: Path) -> None:
    file = login_file(tmp_path)
    found = login_requests(["bearer=X", f"login={file}", "header:k=V"], "http://h:1/api/")
    assert found == {("POST", "/api/items")}
    assert login_requests(["bearer=X"], "http://h:1/api") == frozenset()


def test_every_step_of_a_login_is_the_run_own_request(tmp_path: Path) -> None:
    steps = {
        "steps": [
            {"request": "GET /csrf", "capture": {"c": "cookie:csrftoken"}},
            {"request": "POST /items", "headers": ["X-CSRFToken: {c}"], "capture": {"t": "/id"}},
        ],
        "headers": ["Authorization: Bearer {t}", "X-CSRFToken: {c}"],
    }
    (tmp_path / "steps.json").write_text(json.dumps(steps), encoding="utf-8")
    found = login_requests([f"login={tmp_path / 'steps.json'}"], "http://h:1/api")
    assert found == {("GET", "/api/csrf"), ("POST", "/api/items")}


def test_the_refresh_request_of_a_login_is_the_run_own_too(tmp_path: Path) -> None:
    login = {
        "steps": [{"request": "POST /items", "capture": {"t": "/id", "r": "/refresh"}}],
        "headers": ["Authorization: Bearer {t}"],
        "expires_in": "/expires_in",
        "refresh": {"request": "POST /refresh", "body": {"r": "{r}"}, "capture": {"t": "/id"}},
    }
    (tmp_path / "refresh.json").write_text(json.dumps(login), encoding="utf-8")
    found = login_requests([f"login={tmp_path / 'refresh.json'}"], "http://h:1/api")
    assert found == {("POST", "/api/items"), ("POST", "/api/refresh")}


def test_a_bad_login_file_is_a_one_line_error(tmp_path: Path) -> None:
    (tmp_path / "bad.json").write_text("{}")
    with pytest.raises(EvalError, match="--auth login="):
        login_requests([f"login={tmp_path / 'bad.json'}"], "http://h:1/api")


def test_the_login_operation_is_named_so_it_gets_no_mutant(tmp_path: Path) -> None:
    spec = tmp_path / "openapi.yml"
    spec.write_text(SPEC)
    routes = Routes(ingest(spec), "http://h:1/api")
    assert login_operation_ids(routes, frozenset({("POST", "/api/items")})) == {"createItem"}
    assert login_operation_ids(routes, frozenset({("POST", "/api/nowhere")})) == frozenset()
    # A templated path is reached on other paths too: it keeps its mutants.
    assert login_operation_ids(routes, frozenset({("GET", "/api/items/1")})) == frozenset()


@pytest.mark.parametrize("flag", ["--auth", "--identity"])
def test_main_leaves_the_login_operation_out_of_the_plan_and_passes_it_through(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    flag: str,
) -> None:
    spec = tmp_path / "openapi.yml"
    spec.write_text(SPEC)
    suite = tmp_path / "suite"
    suite.mkdir()
    file = login_file(tmp_path)
    value = f"login={file}" if flag == "--auth" else f"second=login={file}"
    seen: dict[str, Any] = {}

    def fake_executor(**kwargs: Any) -> Any:
        seen.update(kwargs)
        raise EvalError("stop after the plan")

    monkeypatch.setattr("eval.mutation.run.make_executor", fake_executor)
    main(
        [
            "--suite", str(suite), "--spec", str(spec), "--target", "http://127.0.0.1:1/api",
            "--service", "items", flag, value, "--control-runs", "1",
            "--out", str(tmp_path / "out.json"), "--history-root", str(tmp_path),
        ]
    )  # fmt: skip
    assert "not mutated, the run's own login: createItem" in capsys.readouterr().out
    assert seen["passthrough"] == frozenset({("POST", "/api/items")})
