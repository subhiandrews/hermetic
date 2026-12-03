"""Sample the failures of each service's latest run into a sheet to label by hand.

    uv run python -m eval.sample_failures --history-dir ~/hermetic-test-petstore/runs --seed 1

One row per sampled failed or errored test, with an empty `label` column to fill with
`real-bug`, `bad-test` or `unclear`; `eval.precision` reads the sheet back. The same history,
seed and sample size give the same sheet.

What a run recorded is already masked (`hermetic.redact`) when it is written; the sheet does not
read anything else. Text from a run goes into a cell with control characters escaped and a
formula-looking start quoted (`eval.common.csv_text`).
"""

from __future__ import annotations

import argparse
import csv
import random
import sys
from collections.abc import Sequence
from pathlib import Path

from eval.common import EvalError, csv_text, open_history, select_records
from hermetic.history import RunRecord, TestResult
from hermetic.text import printable

DEFAULT_OUT = Path(__file__).parent / "results" / "failures.csv"
LABELS = ("real-bug", "bad-test", "unclear")
COLUMNS = (
    "service",
    "run_id",
    "test_id",
    "operation",
    "status",
    "cause",
    "cause_detail",
    "message",
    "curl",
    "label",
)
MESSAGE_CHARS = 300
CURL_CHARS = 2000
DEFAULT_PER_SERVICE = 30


def sample(record: RunRecord, count: int, seed: int) -> list[TestResult]:
    """Up to `count` failed or errored results of `record`, chosen by `seed` and the service's
    name alone (not by the order the record lists them in), sorted by test id."""
    failing = sorted(
        (r for r in record.results if r.status in ("failed", "error")), key=lambda r: r.test_id
    )
    chosen = random.Random(f"{seed}:{record.service}").sample(failing, min(count, len(failing)))
    return sorted(chosen, key=lambda r: r.test_id)


def row(record: RunRecord, result: TestResult) -> list[str]:
    return [
        csv_text(record.service),
        csv_text(record.run_id),
        csv_text(result.test_id),
        csv_text(result.cause_operation or result.operation_id or ""),
        csv_text(result.status),
        csv_text(result.cause or ""),
        csv_text(result.cause_detail or ""),
        csv_text(result.message or "", MESSAGE_CHARS),
        csv_text(result.curl or "", CURL_CHARS),
        "",
    ]


def write_sheet(
    records: Sequence[RunRecord], count: int, seed: int, out: Path, force: bool = False
) -> int:
    """Write the sheet to `out`. A file already there may hold hand-made labels, so it is not
    replaced unless `force`."""
    rows = [row(rec, res) for rec in records for res in sample(rec, count, seed)]
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = out.open("w" if force else "x", encoding="utf-8", newline="")
    except FileExistsError as exc:
        raise EvalError(
            f"{printable(str(out))} exists and may hold labels; use --force to replace it"
        ) from exc
    with handle:
        writer = csv.writer(handle, lineterminator="\n")
        writer.writerow(COLUMNS)
        writer.writerows(rows)
    return len(rows)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="sample_failures", description="Sample failures to label."
    )
    parser.add_argument("--history-dir", type=Path, required=True)
    parser.add_argument("--service", action="append", default=[], help="only this service")
    parser.add_argument("--run-id", help="this run instead of each service's latest")
    parser.add_argument("--seed", type=int, default=0)
    parser.add_argument("--per-service", type=int, default=DEFAULT_PER_SERVICE)
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT)
    parser.add_argument("--force", action="store_true", help="replace an existing sheet")
    args = parser.parse_args(argv)
    try:
        if args.per_service < 0:
            raise EvalError("--per-service must not be negative")
        with open_history(args.history_dir) as store:
            records = select_records(store, args.service, args.run_id)
        written = write_sheet(records, args.per_service, args.seed, args.out, args.force)
    except (EvalError, OSError) as exc:
        print(f"error: {printable(str(exc))}", file=sys.stderr)
        return 2
    print(f"wrote {written} rows for {len(records)} services to {printable(str(args.out))}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
