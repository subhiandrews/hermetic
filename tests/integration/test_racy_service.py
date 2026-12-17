"""The concurrency profile end to end, over real sockets, against a service whose races are real:
each finding shows on the racy service, and none on the same service with the races fixed.

Opt-in with the other integration tests: `uv run pytest -m integration` (no Docker needed).
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
import uvicorn
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.history import open_load_store
from tests.integration.racy_service import make_app

pytestmark = pytest.mark.integration
cli_runner = CliRunner()


def _serve(racy: bool) -> Iterator[str]:
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(make_app(racy=racy), log_level="warning"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 10
        while not server.started:
            assert time.monotonic() < deadline, "the racy service did not start"
            time.sleep(0.05)
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=10)
        sock.close()


@pytest.fixture
def racy() -> Iterator[str]:
    yield from _serve(racy=True)


@pytest.fixture
def fixed() -> Iterator[str]:
    yield from _serve(racy=False)


def _race(target: str, tmp_path: Path) -> tuple[int, str, dict[str, str]]:
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(make_app(racy=True).openapi()), encoding="utf-8")
    result = cli_runner.invoke(
        app,
        [
            "load", "--profile", "concurrency", "--target", target, "--spec", str(spec),
            "--service", "racy", "--history-dir", str(tmp_path / "runs"),
            "--report-dir", str(tmp_path / "reports"),
        ],
    )  # fmt: skip
    store = open_load_store(tmp_path / "runs")
    (summary,) = store.list_loads(limit=10)
    run = store.get_load("racy", summary.load_id)
    return result.exit_code, result.output, {f.kind: f.title for f in run.findings}


def test_each_race_of_the_racy_service_is_found(racy: str, tmp_path: Path) -> None:
    code, output, found = _race(racy, tmp_path)
    assert code == 1, output
    assert sorted(found) == ["duplicate_create", "key_not_honoured", "torn_update"], output
    assert found["duplicate_create"].startswith("POST /users"), output
    assert found["key_not_honoured"].startswith("POST /orders"), output
    assert found["torn_update"].startswith("PUT /notes/{slug}"), output


def test_the_fixed_service_has_no_finding(fixed: str, tmp_path: Path) -> None:
    code, output, found = _race(fixed, tmp_path)
    assert code == 0, output
    assert found == {}, output
