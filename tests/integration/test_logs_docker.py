"""The `docker` log source against a real container: `uv run pytest -m integration`."""

from __future__ import annotations

import secrets
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

from hermetic.execute import execute_suite
from hermetic.logs import LogSourceError, load_log_sources
from hermetic.provision.images import ENGINES
from tests.integration.helpers import require_docker

pytestmark = pytest.mark.integration


def _status(url: str) -> int | None:
    """The status `url` answers with, or None while nothing listens."""
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return int(response.status)
    except urllib.error.HTTPError as exc:
        return exc.code
    except OSError:
        return None


def _docker(*args: str) -> str:
    done = subprocess.run(
        ["docker", *args], capture_output=True, text=True, check=True, timeout=300
    )
    return done.stdout.strip()


def test_a_failing_test_carries_what_a_real_container_printed_while_it_ran(
    tmp_path: Path,
) -> None:
    require_docker()
    name = f"hermetic-logs-{secrets.token_hex(4)}"
    # WireMock stands in for a service under test: with --verbose it prints every request.
    _docker(
        "run", "--detach", "--name", name, "--publish", "127.0.0.1::8080",
        ENGINES["http"].image, "--verbose",
    )  # fmt: skip
    try:
        target = f"http://127.0.0.1:{_docker('port', name, '8080').rpartition(':')[2]}"
        deadline = time.monotonic() + 120
        while _status(f"{target}/__admin/health") != 200:
            assert time.monotonic() < deadline, "the container did not start answering"
            time.sleep(0.5)
        assert _status(f"{target}/printed-before-the-test") == 404
        time.sleep(2)  # so that line is clearly before the test's window

        suite = tmp_path / "suite"
        suite.mkdir()
        (suite / "test_api.py").write_text(
            "def test_ok(hermetic_client):\n"
            "    assert hermetic_client.get('/printed-by-a-passing-test').status_code == 404\n"
            "def test_missing(hermetic_client):\n"
            "    assert hermetic_client.get('/printed-during-the-test').status_code == 200\n"
        )
        sources = load_log_sources([f"docker={name}"])
        passed, failed = execute_suite(suite, target, logs=sources)

        assert (passed.status, passed.logs) == ("passed", [])
        (excerpt,) = failed.logs
        assert (failed.status, excerpt.source, excerpt.error) == ("failed", f"docker:{name}", None)
        assert "/printed-during-the-test" in excerpt.text
        assert "/printed-before-the-test" not in excerpt.text
    finally:
        _docker("rm", "--force", "--volumes", name)

    with pytest.raises(LogSourceError, match="docker has no container"):
        load_log_sources([f"docker={name}"])
