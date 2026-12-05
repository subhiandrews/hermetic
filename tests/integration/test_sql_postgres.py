"""SqlRunStore and its migrations on a real PostgreSQL. The unit tests run the same code on
SQLite; this is for what only PostgreSQL does (JSONB, U+0000 refused in text, real concurrency
control). Needs Docker."""

from __future__ import annotations

import socket
import subprocess
import time
import uuid
from collections.abc import Iterator

import pytest

from hermetic.contract.record import Cause, TestStatus
from hermetic.history import ResultNotFoundError, RunNotFoundError
from hermetic.history.migrate import MigrationError, current_revision, head_revision, upgrade
from hermetic.history.results import failed_curls, results_page
from hermetic.history.sql_store import SqlRunStore
from tests.factories import make_record, make_result
from tests.integration.helpers import require_docker
from tests.unit.test_run_store import results_record
from tests.unit.test_sql_store import rich_record

pytestmark = pytest.mark.integration

IMAGE = "postgres:16-alpine"  # the one `hermetic compose` already provisions and CI pulls


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def postgres_url() -> Iterator[str]:
    require_docker()
    name = f"hermetic-pg-{uuid.uuid4().hex[:8]}"
    port = _free_port()
    subprocess.run(
        [
            "docker", "run", "-d", "--rm", "--name", name,
            "-e", "POSTGRES_USER=hermetic", "-e", "POSTGRES_PASSWORD=hermetic",
            "-e", "POSTGRES_DB=hermetic", "-p", f"127.0.0.1:{port}:5432", IMAGE,
        ],
        check=True,
        capture_output=True,
    )  # fmt: skip
    try:
        url = f"postgresql://hermetic:hermetic@127.0.0.1:{port}/hermetic"
        # pg_isready answers while the image's init server is still up (it restarts after), so
        # wait until the published port accepts a real connection.
        for _ in range(60):
            try:
                current_revision(url)
                break
            except MigrationError:
                time.sleep(1)
        else:
            pytest.fail("PostgreSQL did not become ready")
        yield url
    finally:
        subprocess.run(["docker", "rm", "-f", name], capture_output=True, check=False)


@pytest.fixture(scope="module")
def store(postgres_url: str) -> SqlRunStore:
    assert current_revision(postgres_url) is None
    assert upgrade(postgres_url) == head_revision()
    assert upgrade(postgres_url) == head_revision()  # running it again changes nothing
    return SqlRunStore(postgres_url)


def test_a_full_record_round_trips_through_jsonb(store: SqlRunStore) -> None:
    record = rich_record("pg-rich")
    store.save(record)
    assert store.get("default", "pg-rich") == record


def test_a_nul_character_does_not_lose_the_run(store: SqlRunStore) -> None:
    # PostgreSQL rejects U+0000 in text and JSONB; the store replaces it.
    result = make_result("failed").model_copy(update={"message": "a\x00b"})
    store.save(make_record("pg-nul", results=[result]))
    assert store.get("default", "pg-nul").results[0].message == "a�b"


def test_saving_a_run_again_replaces_it_and_lists_newest_first(store: SqlRunStore) -> None:
    store.save(make_record("pg-a", service="pg-svc", started_at="2026-01-01T00:00:00+00:00"))
    store.save(make_record("pg-b", service="pg-svc", started_at="2026-01-02T00:00:00+00:00"))
    store.save(make_record("pg-a", service="pg-svc", results=[make_result("failed")]))
    runs = store.list("pg-svc")
    assert [(s.run_id, s.failed) for s in runs] == [("pg-b", 0), ("pg-a", 1)]
    (found,) = [s for s in store.services() if s.service == "pg-svc"]
    assert (found.runs, found.latest.run_id) == (2, "pg-b")


def test_paged_filtered_results_match_what_the_record_says(store: SqlRunStore) -> None:
    # The in-memory helpers the file store uses are the oracle for the SQL queries.
    record = results_record(service="pg-results")
    store.save(record)
    cases: list[tuple[list[TestStatus] | None, Cause | None, int, int]] = [
        (None, None, 100, 0),
        (["failed", "error"], None, 2, 1),
        (["skipped"], None, 10, 0),
        (None, "service", 10, 0),
        (["failed"], "expectation", 10, 0),
        (None, None, 3, 9),
    ]
    for statuses, cause, limit, offset in cases:
        want = results_page(
            record.results, statuses=statuses, cause=cause, limit=limit, offset=offset
        )
        got = store.results(
            "pg-results", record.run_id, statuses=statuses, cause=cause, limit=limit, offset=offset
        )
        assert got == want
    for result in record.results:
        assert store.result("pg-results", record.run_id, result.test_id) == result
    assert store.curls("pg-results", record.run_id) == failed_curls(record.results, None)
    assert store.curls("pg-results", record.run_id, "test") == failed_curls(record.results, "test")
    with pytest.raises(ResultNotFoundError):
        store.result("pg-results", record.run_id, "nope")
    with pytest.raises(RunNotFoundError):
        store.results("pg-results", "nope", limit=1)


def test_a_nul_character_in_a_curl_or_a_test_id_still_reads_back(store: SqlRunStore) -> None:
    result = make_result("failed", test_id="t::a\x00b", curl="curl a\x00b")
    store.save(make_record("pg-nul2", service="pg-results", results=[result]))
    found = store.curls("pg-results", "pg-nul2")
    assert found.items[0].curl == "curl a�b"
    assert store.result("pg-results", "pg-nul2", "t::a�b").curl == "curl a�b"
