"""Precision of the failures Hermetic reports, from sheets labelled by hand.

    uv run python -m eval.precision eval/results/failures.csv

Precision is the share of labelled failures that are `real-bug`, per service and per cause. A
row left empty is not yet labelled and is counted as such, not as a miss; `unclear` stays in the
denominator, since a failure nobody can call a bug is not one worth a reader's time. A label
that is none of the three is an error: the sheet is not read at all rather than read wrongly.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from eval.common import UNLABELLED, EvalError, md_cell
from eval.sample_failures import COLUMNS, LABELS
from hermetic.text import printable

Json = dict[str, Any]


def read_rows(paths: Sequence[Path]) -> list[dict[str, str]]:
    rows: list[dict[str, str]] = []
    for path in paths:
        try:
            with path.open(encoding="utf-8", newline="") as handle:
                reader = csv.DictReader(handle)
                missing = [
                    c for c in ("service", "cause", "label") if c not in (reader.fieldnames or [])
                ]
                if missing:
                    raise EvalError(f"{printable(str(path))}: missing columns {missing}")
                for number, record in enumerate(reader, start=2):
                    rows.append({c: (record.get(c) or "") for c in COLUMNS})
                    label = rows[-1]["label"].strip().lower()
                    if label and label not in LABELS:
                        raise EvalError(
                            f"{printable(str(path))} line {number}: label {printable(label)!r} "
                            f"is not one of {', '.join(LABELS)}"
                        )
                    rows[-1]["label"] = label
        except (OSError, UnicodeDecodeError, csv.Error) as exc:
            raise EvalError(f"cannot read {printable(str(path))}: {exc}") from exc
    return rows


def _share(rows: Sequence[dict[str, str]]) -> Json:
    labels = Counter(r["label"] for r in rows if r["label"])
    labelled = sum(labels.values())
    return {
        "rows": len(rows),
        "labelled": labelled,
        "unlabelled": len(rows) - labelled,
        "real_bug": labels["real-bug"],
        "bad_test": labels["bad-test"],
        "unclear": labels["unclear"],
        "precision": round(labels["real-bug"] / labelled, 4) if labelled else None,
    }


def precision(rows: Sequence[dict[str, str]]) -> Json:
    by_service: dict[str, list[dict[str, str]]] = {}
    by_cause: dict[str, list[dict[str, str]]] = {}
    for r in rows:
        by_service.setdefault(r["service"], []).append(r)
        by_cause.setdefault(r["cause"] or UNLABELLED, []).append(r)
    return {
        "overall": _share(rows),
        "by_service": {k: _share(v) for k, v in sorted(by_service.items())},
        "by_cause": {k: _share(v) for k, v in sorted(by_cause.items())},
    }


def render_markdown(result: Json) -> str:
    lines = ["# Precision", ""]
    for title, key, noun in (
        ("Per service", "by_service", "service"),
        ("Per cause", "by_cause", "cause"),
    ):
        lines += [
            f"## {title}",
            "",
            f"| {noun} | rows | labelled | real-bug | bad-test | unclear | precision |",
            "|---|---|---|---|---|---|---|",
        ]
        for name, s in [*result[key].items(), ("all", result["overall"])]:
            share = "n/a" if s["precision"] is None else f"{100 * s['precision']:.1f}%"
            cells = (
                name,
                s["rows"],
                s["labelled"],
                s["real_bug"],
                s["bad_test"],
                s["unclear"],
                share,
            )
            lines.append("| " + " | ".join(md_cell(c) for c in cells) + " |")
        lines.append("")
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="precision", description="Precision from labelled sheets."
    )
    parser.add_argument("sheets", nargs="+", type=Path, help="CSV sheets from sample_failures")
    parser.add_argument("--out", type=Path, help="also write the figures here as JSON")
    args = parser.parse_args(argv)
    try:
        result = precision(read_rows(args.sheets))
        if args.out is not None:
            args.out.parent.mkdir(parents=True, exist_ok=True)
            args.out.write_text(
                json.dumps(result, indent=2, sort_keys=True) + "\n", encoding="utf-8"
            )
    except (EvalError, OSError) as exc:
        print(f"error: {printable(str(exc))}", file=sys.stderr)
        return 2
    sys.stdout.write(render_markdown(result))
    return 0


if __name__ == "__main__":
    sys.exit(main())
