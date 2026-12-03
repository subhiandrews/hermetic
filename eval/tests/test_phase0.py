from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from eval import phase0
from eval.common import EvalError, md_cell
from eval.tests.builders import record, result, standard_results
from hermetic.coverage.spec import spec_coverage
from hermetic.history import TestResult
from hermetic.ingest import ingest


def _results(rows: list[dict[str, object]]) -> list[TestResult]:
    return record(results=rows).results


def test_recall_is_computed_for_a_record_without_it(spec_file: Path) -> None:
    rec = record(results=standard_results())
    out = phase0.recall(rec, ingest(spec_file))
    assert out["source"] == "computed"
    assert out["axes"]["operations"]["covered"] == 3
    assert out["axes"]["operations"]["total"] == 3
    # documented pairs: GET 200, GET 404, POST 201, DELETE 204, DELETE 404 -> three were seen
    assert (out["axes"]["responses"]["covered"], out["axes"]["responses"]["total"]) == (3, 5)
    # the 404 on DELETE was seen by a failing test only
    assert out["responses"]["seen_by_passing_tests"] == 2
    assert out["responses"]["seen_only_by_other_tests"] == 1
    # POST answered 500, which the spec does not declare
    assert out["responses"]["undocumented_seen"] == 1


def test_recorded_coverage_wins_and_needs_no_spec(spec_file: Path) -> None:
    computed = phase0.recall(record(results=standard_results()), ingest(spec_file))
    from hermetic.coverage.spec import spec_coverage

    coverage = spec_coverage(ingest(spec_file), _results(standard_results()), "http://svc")
    out = phase0.recall(record(results=[], spec_coverage=coverage.model_dump()), None)
    assert out["source"] == "recorded"
    assert out["axes"]["operations"] == computed["axes"]["operations"]
    assert out["responses"]["seen_by_passing_tests"] is None  # no spec to split it by


def test_recall_without_spec_or_record_is_unavailable() -> None:
    out = phase0.recall(record(results=standard_results()), None)
    assert out["source"] == "unavailable"
    assert out["axes"] == {}


def test_recall_flags_a_spec_that_is_not_the_runs(spec_file: Path) -> None:
    out = phase0.recall(record(spec_hash="not-this-one"), ingest(spec_file))
    assert out["spec_matches_run"] is False


def test_cost_per_operation_and_tokens() -> None:
    rec = record(generation={"calls": 2, "input_tokens": 300, "output_tokens": 90, "cost_usd": 0.6})
    out = phase0.cost(rec, 3)
    assert out["scope"] == "per run"
    assert out["cost_usd_per_operation"] == 0.2
    assert out["input_tokens_per_operation"] == 100
    assert out["output_tokens_per_operation"] == 30


def test_cost_without_generation_or_operations() -> None:
    assert phase0.cost(record(), 3)["recorded"] is False
    unpriced = record(generation={"input_tokens": 5})  # cost_usd None: not every reply priced
    out = phase0.cost(unpriced, 0)
    assert out["cost_usd_per_operation"] is None
    assert out["input_tokens_per_operation"] is None


def test_outcomes_count_causes_of_what_did_not_pass() -> None:
    out = phase0.outcomes(record(results=standard_results()))
    assert out["by_status"] == {"failed": 2, "passed": 2, "skipped": 1}
    assert out["not_passed_by_cause"] == {"expectation": 1, "service": 1, "unlabelled": 1}


def test_divergence_matching_and_not_caught() -> None:
    divergences = [
        {
            "id": "add-500",
            "service": "pets",
            "description": "d",
            "matchers": [{"operation": "ADDPET", "cause": "service", "status": 500}],
        },
        {
            "id": "login",
            "service": "pets",
            "description": "d",
            "matchers": [{"test": "login"}],
        },
        {"id": "x", "service": "other", "description": "d", "matchers": [{"test": "test_"}]},
        {
            "id": "by-message",
            "service": "pets",
            "description": "d",
            "matchers": [{"message": "assert 404"}, {"test": "no-such-test"}],
        },
    ]
    hits = phase0.divergence_hits(divergences, "pets", _results(standard_results()))
    assert [h["id"] for h in hits] == ["add-500", "login", "by-message"]  # not the other service's
    assert hits[0]["caught"] is True
    assert hits[0]["tests"] == [
        {"test_id": "tests/test_pets.py::test_add_empty", "status": "failed", "cause": "service"}
    ]
    assert hits[1] == {"id": "login", "description": "d", "caught": False, "tests": []}
    assert hits[2]["tests"][0]["cause"] == "expectation"


def test_a_passing_test_never_matches_a_divergence() -> None:
    divergences = [
        {"id": "a", "service": "pets", "description": "d", "matchers": [{"test": "test_list"}]}
    ]
    assert (
        phase0.divergence_hits(divergences, "pets", _results(standard_results()))[0]["caught"]
        is False
    )


def test_a_matcher_needs_every_one_of_its_keys() -> None:
    divergences = [
        {
            "id": "a",
            "service": "pets",
            "description": "d",
            "matchers": [{"operation": "addPet", "cause": "expectation"}],
        }
    ]
    assert (
        phase0.divergence_hits(divergences, "pets", _results(standard_results()))[0]["caught"]
        is False
    )


def test_the_shipped_divergence_table_is_valid_and_covers_the_known_services() -> None:
    rows = phase0.load_divergences(phase0.DEFAULT_DIVERGENCES)
    assert {r["service"] for r in rows} == {
        "petstore",
        "conduit-node",
        "conduit-rust",
        "fsft",
        "petclinic",
    }


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"divergences": [1]}',
        '{"divergences": [{"id": "a", "service": "s", "description": "d", "matchers": []}]}',
        '{"divergences": [{"id": "a", "service": "s", "description": "d", '
        '"matchers": [{"x": 1}]}]}',
        '{"divergences": [{"id": "a", "service": "s", "description": "d", "matchers": '
        '[{"status": "500"}]}]}',
        '{"divergences": [{"id": "a", "service": "Bad Id", "description": "d", '
        '"matchers": [{"test": "t"}]}]}',
        '{"divergences": [{"id": "a", "service": "s", "description": "d", '
        '"matchers": [{"test": "t"}]}, {"id": "a", "service": "s", "description": "d", '
        '"matchers": [{"test": "t"}]}]}',
    ],
)
def test_a_bad_divergence_table_is_an_error(tmp_path: Path, content: str) -> None:
    path = tmp_path / "d.json"
    path.write_text(content, encoding="utf-8")
    with pytest.raises(EvalError):
        phase0.load_divergences(path)


def test_main_reports_and_is_repeatable(
    history: Path,
    spec_file: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    before = sorted((p.name, p.stat().st_mtime_ns) for p in history.rglob("*"))
    args = ["--history-dir", str(history), "--spec", f"pets={spec_file}", "--out"]
    assert phase0.main([*args, str(tmp_path / "a.json")]) == 0
    first = capsys.readouterr().out
    assert phase0.main([*args, str(tmp_path / "b.json")]) == 0
    assert capsys.readouterr().out == first
    assert (tmp_path / "a.json").read_text() == (tmp_path / "b.json").read_text()
    # the latest run of each service, and the history left as it was
    reports = json.loads((tmp_path / "a.json").read_text())
    assert [(r["service"], r["run_id"]) for r in reports] == [
        ("other", "20260103T000000Z-cccccc"),
        ("pets", "20260102T000000Z-bbbbbb"),
    ]
    assert "| pets |" in first
    assert sorted((p.name, p.stat().st_mtime_ns) for p in history.rglob("*")) == before
    pets = reports[1]
    assert pets["cost"]["cost_usd_per_operation"] == 0.2
    assert pets["spec"] == {"error": None, "file": "openapi.yml", "operations": 3}


def test_main_selects_by_run_id_and_service(
    history: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "o.json"
    code = phase0.main(
        [
            *("--history-dir", str(history), "--service", "pets"),
            *("--run-id", "20260101T000000Z-aaaaaa", "--out", str(out)),
        ]
    )
    assert code == 0
    assert [r["run_id"] for r in json.loads(out.read_text())] == ["20260101T000000Z-aaaaaa"]
    assert "No runs" not in capsys.readouterr().out


def test_main_survives_an_unreadable_spec_and_a_missing_service(
    history: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bad = tmp_path / "bad.yml"
    bad.write_text("not: [an openapi", encoding="utf-8")
    out = tmp_path / "o.json"
    args = ["--history-dir", str(history), "--spec", str(bad), "--service", "pets"]
    assert phase0.main([*args, "--service", "nope", "--out", str(out)]) == 0
    captured = capsys.readouterr()
    assert "no runs for service 'nope'" in captured.err
    report = json.loads(out.read_text())[0]
    assert report["spec"]["error"].startswith("cannot read the spec")
    assert report["recall"]["source"] == "unavailable"


def test_main_reports_a_missing_history(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert phase0.main(["--history-dir", str(tmp_path / "none")]) == 2
    assert "history directory not found" in capsys.readouterr().err


def test_an_old_record_without_causes_or_generation_is_read(history: Path, tmp_path: Path) -> None:
    out = tmp_path / "o.json"
    assert phase0.main(["--history-dir", str(history), "--out", str(out)]) == 0
    other = json.loads(out.read_text())[0]
    assert other["cost"]["recorded"] is False
    assert other["recall"]["source"] == "unavailable"


def test_markdown_cells_cannot_break_a_table() -> None:
    cell = md_cell("a|b\n`c` <img> *d* [e]")
    assert "\n" not in cell
    assert "|" not in cell.replace("\\|", "")
    assert "<" not in cell.replace("\\<", "")


def test_markdown_escapes_recorded_test_names() -> None:
    rec = record(service="pets", results=[result("test_a|b", "failed", cause="service")])
    div = [{"id": "d", "service": "pets", "description": "d", "matchers": [{"cause": "service"}]}]
    text = phase0.render_markdown([phase0.build_report(rec, None, None, div)])
    assert "test_a\\|b" in text


@pytest.mark.parametrize("value", ["", "   "])
def test_an_empty_matcher_value_is_an_error(tmp_path: Path, value: str) -> None:
    row = {"id": "a", "service": "s", "description": "d", "matchers": [{"test": value}]}
    path = tmp_path / "d.json"
    path.write_text(json.dumps({"divergences": [row]}), encoding="utf-8")
    with pytest.raises(EvalError, match="must not be empty"):
        phase0.load_divergences(path)


def test_cause_unlabelled_matches_a_failure_with_no_cause() -> None:
    rows = [result("test_a", "failed"), result("test_b", "failed", cause="service")]
    div = [
        {"id": "d", "service": "pets", "description": "d", "matchers": [{"cause": "unlabelled"}]}
    ]
    hits = phase0.divergence_hits(div, "pets", _results(rows))
    assert [t["test_id"] for t in hits[0]["tests"]] == ["tests/test_pets.py::test_a"]


def test_a_failed_passing_split_is_reported(
    spec_file: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = spec_coverage
    calls: list[int] = []

    def flaky(*args: Any, **kwargs: Any) -> Any:
        calls.append(1)
        if len(calls) > 1:  # the first call is the whole run, the second the passing tests
            raise ValueError("boom")
        return real(*args, **kwargs)

    monkeypatch.setattr("eval.phase0.spec_coverage", flaky)
    rec = record(results=standard_results())
    out = phase0.recall(rec, ingest(spec_file))
    assert out["responses"]["seen_by_passing_tests"] is None
    assert out["responses"]["error"] == "ValueError: boom"
    calls.clear()
    report = phase0.build_report(rec, ingest(spec_file), None, [])
    assert "error: ValueError: boom" in phase0.render_markdown([report])


def test_a_misspelled_cause_is_an_error(tmp_path: Path) -> None:
    row = {"id": "a", "service": "s", "description": "d", "matchers": [{"cause": "servce"}]}
    path = tmp_path / "d.json"
    path.write_text(json.dumps({"divergences": [row]}), encoding="utf-8")
    with pytest.raises(EvalError, match="unknown cause 'servce'"):
        phase0.load_divergences(path)


def test_the_summary_says_why_recall_or_the_spec_is_missing(tmp_path: Path) -> None:
    bad = tmp_path / "bad.yml"
    bad.write_text("not: [an openapi", encoding="utf-8")
    report = phase0.build_report(record(), None, "bad.yml", [], "cannot read the spec: nope")
    assert "(error: cannot read the spec: nope)" in phase0.render_markdown([report])
    failed = phase0.build_report(record(), None, None, [])
    failed["recall"]["error"] = "ValueError: boom"
    assert "(error: ValueError: boom)" in phase0.render_markdown([failed])
