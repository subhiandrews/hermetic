"""Fixtures over the builders: a spec file and a two-service history."""

from __future__ import annotations

from pathlib import Path

import pytest

from eval.tests.builders import SPEC, record, result, standard_results
from hermetic.history import FileRunStore


@pytest.fixture
def spec_file(tmp_path: Path) -> Path:
    path = tmp_path / "openapi.yml"
    path.write_text(SPEC, encoding="utf-8")
    return path


@pytest.fixture
def history(tmp_path: Path) -> Path:
    """A history with two services; `pets` has two runs, the older one first."""
    root = tmp_path / "runs"
    store = FileRunStore(root)
    store.save(record("pets", "20260101T000000Z-aaaaaa", results=[result("test_old")]))
    store.save(
        record(
            "pets",
            "20260102T000000Z-bbbbbb",
            started_at="2026-01-02T00:00:00+00:00",
            results=standard_results(),
            generation={
                "models": ["m"],
                "calls": 2,
                "input_tokens": 300,
                "output_tokens": 90,
                "cost_usd": 0.6,
            },
        )
    )
    store.save(record("other", "20260103T000000Z-cccccc", results=[result("test_x")]))
    return root
