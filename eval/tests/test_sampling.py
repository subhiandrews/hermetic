from __future__ import annotations

import csv
from pathlib import Path

import pytest

from eval import precision, sample_failures
from eval.common import EvalError, csv_text
from eval.tests.builders import record, result, standard_results
from hermetic.history import FileRunStore


@pytest.fixture
def big_history(tmp_path: Path) -> Path:
    """A service with 50 failures, one with 2, and one without any."""
    root = tmp_path / "runs"
    store = FileRunStore(root)
    many = [
        result(f"test_{n:02}", "failed", cause="service" if n % 2 else "schema") for n in range(50)
    ]
    store.save(record("many", "20260101T000000Z-aaaaaa", results=[*many, result("test_ok")]))
    store.save(record("few", "20260101T000001Z-bbbbbb", results=standard_results()))
    store.save(record("none", "20260101T000002Z-cccccc", results=[result("test_ok")]))
    return root


def _read(path: Path) -> list[dict[str, str]]:
    with path.open(encoding="utf-8", newline="") as handle:
        return list(csv.DictReader(handle))


def _sample(history: Path, out: Path, *extra: str) -> list[dict[str, str]]:
    assert sample_failures.main(["--history-dir", str(history), "--out", str(out), *extra]) == 0
    return _read(out)


def test_sample_is_capped_per_service_and_has_an_empty_label(
    big_history: Path, tmp_path: Path
) -> None:
    rows = _sample(big_history, tmp_path / "f.csv", "--seed", "3")
    counts = {s: sum(r["service"] == s for r in rows) for s in ("many", "few", "none")}
    assert counts == {"many": 30, "few": 2, "none": 0}  # skipped and passing tests are not failures
    assert {r["label"] for r in rows} == {""}
    assert list(rows[0]) == list(sample_failures.COLUMNS)


def test_same_seed_gives_the_same_bytes_and_another_seed_another_sample(
    big_history: Path, tmp_path: Path
) -> None:
    _sample(big_history, tmp_path / "a.csv", "--seed", "3")
    _sample(big_history, tmp_path / "b.csv", "--seed", "3")
    _sample(big_history, tmp_path / "c.csv", "--seed", "4")
    assert (tmp_path / "a.csv").read_bytes() == (tmp_path / "b.csv").read_bytes()
    assert (tmp_path / "a.csv").read_bytes() != (tmp_path / "c.csv").read_bytes()


def test_sample_does_not_depend_on_the_order_of_results() -> None:
    rows = [result(f"test_{n}", "failed") for n in range(40)]
    forward = sample_failures.sample(record(results=rows), 10, 1)
    backward = sample_failures.sample(record(results=rows[::-1]), 10, 1)
    assert [r.test_id for r in forward] == [r.test_id for r in backward]


def test_recorded_text_is_cut_escaped_and_cannot_be_a_formula(tmp_path: Path) -> None:
    store = FileRunStore(tmp_path / "runs")
    message = "=1+1\n" + "x" * 500
    store.save(record(results=[result("test_a", "failed", message=message, curl="@curl\x1b[31m")]))
    row = _sample(tmp_path / "runs", tmp_path / "f.csv")[0]
    assert row["message"].startswith("'=1+1\\n")
    assert len(row["message"]) <= sample_failures.MESSAGE_CHARS + 1
    assert row["curl"] == "'@curl\\x1b[31m"


def test_csv_text_leaves_ordinary_text_alone() -> None:
    assert csv_text("service 500") == "service 500"
    assert csv_text("") == ""
    assert csv_text(-5) == "'-5"


def test_negative_sample_size_is_an_error(big_history: Path, tmp_path: Path) -> None:
    args = ["--history-dir", str(big_history), "--per-service", "-1", "--out", str(tmp_path / "x")]
    assert sample_failures.main(args) == 2


def _sheet(tmp_path: Path, rows: list[tuple[str, str, str]], name: str = "s.csv") -> Path:
    path = tmp_path / name
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(sample_failures.COLUMNS)
        for service, cause, label in rows:
            writer.writerow([service, "r", "t", "", "failed", cause, "", "", "", label])
    return path


def test_precision_per_service_and_cause(tmp_path: Path) -> None:
    sheet = _sheet(
        tmp_path,
        [
            ("a", "service", "real-bug"),
            ("a", "service", "bad-test"),
            ("a", "schema", "real-bug"),
            ("a", "schema", " Unclear "),
            ("b", "service", "real-bug"),
            ("b", "", ""),
        ],
    )
    figures = precision.precision(precision.read_rows([sheet]))
    assert figures["by_service"]["a"]["precision"] == 0.5
    assert figures["by_service"]["b"]["precision"] == 1.0
    assert figures["by_service"]["b"]["unlabelled"] == 1
    assert figures["by_cause"]["service"]["precision"] == round(2 / 3, 4)
    assert figures["by_cause"]["schema"]["unclear"] == 1
    assert figures["by_cause"]["unlabelled"]["precision"] is None  # nothing labelled: no figure
    assert figures["overall"]["labelled"] == 5


def test_precision_rejects_an_unknown_label_and_a_foreign_sheet(tmp_path: Path) -> None:
    with pytest.raises(EvalError, match="line 2"):
        precision.read_rows([_sheet(tmp_path, [("a", "service", "bug")])])
    other = tmp_path / "o.csv"
    other.write_text("a,b\n1,2\n", encoding="utf-8")
    with pytest.raises(EvalError, match="missing columns"):
        precision.read_rows([other])
    with pytest.raises(EvalError, match="cannot read"):
        precision.read_rows([tmp_path / "missing.csv"])


def test_precision_main_is_repeatable(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    sheet = _sheet(tmp_path, [("a", "service", "real-bug"), ("b", "schema", "bad-test")])
    assert precision.main([str(sheet), "--out", str(tmp_path / "p.json")]) == 0
    first = capsys.readouterr().out
    assert precision.main([str(sheet)]) == 0
    assert capsys.readouterr().out == first
    assert "| a | 1 | 1 | 1 | 0 | 0 | 100.0% |" in first
    assert precision.main([str(tmp_path / "nope.csv")]) == 2


def test_sample_then_precision_round_trip(big_history: Path, tmp_path: Path) -> None:
    rows = _sample(big_history, tmp_path / "f.csv", "--seed", "1")
    labelled = tmp_path / "l.csv"
    with labelled.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.DictWriter(handle, fieldnames=sample_failures.COLUMNS)
        writer.writeheader()
        for index, row in enumerate(rows):
            writer.writerow({**row, "label": "real-bug" if index % 2 else "bad-test"})
    figures = precision.precision(precision.read_rows([labelled]))
    assert figures["overall"]["labelled"] == len(rows) == 32


def test_an_existing_sheet_is_not_overwritten_without_force(
    big_history: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "f.csv"
    out.write_text("my labels", encoding="utf-8")
    args = ["--history-dir", str(big_history), "--out", str(out)]
    assert sample_failures.main(args) == 2
    assert "--force" in capsys.readouterr().err
    assert out.read_text(encoding="utf-8") == "my labels"
    assert sample_failures.main([*args, "--force"]) == 0
    assert out.read_text(encoding="utf-8").startswith("service,")
