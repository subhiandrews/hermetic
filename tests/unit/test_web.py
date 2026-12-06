from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest
from fastapi.testclient import TestClient

from hermetic.contract import SCHEMA_VERSION
from hermetic.contract.coverage import RunCoverage
from hermetic.contract.record import DEFAULT_RESULT_LIMIT, MAX_RESULT_LIMIT, RECENT_RUNS
from hermetic.history import (
    Cause,
    FailedCurls,
    FileRunStore,
    ResultsPage,
    RunCanary,
    RunNotFoundError,
    RunRecord,
    RunStore,
    RunStoreError,
    RunSummary,
    ServiceSummary,
    SuiteChange,
    TestResult,
    TestStatus,
    summarize,
)
from hermetic.history.results import failed_curls, find_result, results_page
from hermetic.web import LOOPBACK_HOSTS, create_app
from hermetic.web.app import (
    DEFAULT_RUN_LIMIT,
    MAX_INGEST_BYTES,
    MAX_RUN_LIMIT,
    hostname,
)
from tests.factories import make_record, make_result

SECRET = "secret-marker"


Summaries = list[RunSummary]  # `list` is a method name inside the fake stores
Services = list[ServiceSummary]


class MemoryStore:
    """A RunStore that is not the file store: the web UI must work over the protocol alone."""

    def __init__(self, *records: RunRecord) -> None:
        self._records = {(record.service, record.run_id): record for record in records}

    def save(self, record: RunRecord) -> None:
        self._records[(record.service, record.run_id)] = record

    def get(self, service: str, run_id: str) -> RunRecord:
        record = self._records.get((service, run_id))
        if record is None:
            raise RunNotFoundError(run_id)
        return record

    def results(
        self,
        service: str,
        run_id: str,
        *,
        statuses: Sequence[TestStatus] | None = None,
        cause: Cause | None = None,
        limit: int,
        offset: int = 0,
    ) -> ResultsPage:
        return results_page(
            self.get(service, run_id).results,
            statuses=statuses,
            cause=cause,
            limit=limit,
            offset=offset,
        )

    def result(self, service: str, run_id: str, test_id: str) -> TestResult:
        return find_result(self.get(service, run_id).results, test_id)

    def curls(self, service: str, run_id: str, cause: Cause | None = None) -> FailedCurls:
        return failed_curls(self.get(service, run_id).results, cause)

    def coverage(self, service: str, run_id: str) -> RunCoverage:
        record = self.get(service, run_id)
        return RunCoverage(spec=record.spec_coverage, code=record.code_coverage)

    def canary(self, service: str, run_id: str) -> RunCanary:
        return RunCanary(canary=self.get(service, run_id).canary)

    def list(self, service: str | None = None) -> Summaries:
        summaries = [
            summarize(record)
            for record in self._records.values()
            if service is None or record.service == service
        ]
        return sorted(summaries, key=lambda summary: summary.started_at, reverse=True)

    def services(self) -> Services:
        found: dict[str, list[RunSummary]] = {}
        for summary in self.list():
            found.setdefault(summary.service, []).append(summary)
        return [
            ServiceSummary(service=n, runs=len(r), latest=r[0], recent=r[:RECENT_RUNS])
            for n, r in sorted(found.items())
        ]


class BrokenStore:
    """Every read fails, with a message that quotes stored data."""

    def save(self, record: RunRecord) -> None:
        raise RunStoreError(SECRET)

    def get(self, service: str, run_id: str) -> RunRecord:
        raise RunStoreError(f"run {run_id} is corrupt: {SECRET}")

    def results(
        self,
        service: str,
        run_id: str,
        *,
        statuses: Sequence[TestStatus] | None = None,
        cause: Cause | None = None,
        limit: int,
        offset: int = 0,
    ) -> ResultsPage:
        raise RunStoreError(f"run {run_id} is corrupt: {SECRET}")

    def result(self, service: str, run_id: str, test_id: str) -> TestResult:
        raise RunStoreError(f"run {run_id} is corrupt: {SECRET}")

    def curls(self, service: str, run_id: str, cause: Cause | None = None) -> FailedCurls:
        raise RunStoreError(f"run {run_id} is corrupt: {SECRET}")

    def coverage(self, service: str, run_id: str) -> RunCoverage:
        raise RunStoreError(f"run {run_id} is corrupt: {SECRET}")

    def canary(self, service: str, run_id: str) -> RunCanary:
        raise RunStoreError(f"run {run_id} is corrupt: {SECRET}")

    def list(self, service: str | None = None) -> Summaries:
        raise RunStoreError(f"index is corrupt: {SECRET}")

    def services(self) -> Services:
        raise RunStoreError(f"index is corrupt: {SECRET}")


OLD = make_record("old", started_at="2026-01-01T00:00:00+00:00", results=[make_result("passed")])
NEW = make_record(
    "new",
    started_at="2026-01-02T00:00:00+00:00",
    results=[make_result("failed"), make_result("passed")],
    changes=[SuiteChange(kind="added", test_id="t::new", reason="a new operation in the spec")],
)


@pytest.fixture
def client() -> TestClient:
    return TestClient(create_app(MemoryStore(OLD, NEW)), base_url="http://localhost")


def test_runs_are_listed_newest_first_with_their_counts(client: TestClient) -> None:
    response = client.get("/api/runs")
    assert response.status_code == 200
    runs = response.json()
    assert [run["run_id"] for run in runs] == ["new", "old"]
    assert runs[0]["failed"] == 1 and runs[0]["passed"] == 1 and runs[0]["added"] == 1


def test_the_run_list_is_capped_and_the_cap_can_be_set() -> None:
    def started(index: int) -> str:  # strictly increasing, so a higher index is newer
        return f"2026-01-01T00:{index // 60:02d}:{index % 60:02d}+00:00"

    runs = [
        make_record(f"run-{index:03d}", started_at=started(index))
        for index in range(DEFAULT_RUN_LIMIT + 5)
    ]
    client = TestClient(create_app(MemoryStore(*runs)), base_url="http://localhost")
    everything = client.get("/api/runs").json()
    assert len(everything) == DEFAULT_RUN_LIMIT
    assert everything[0]["run_id"] == f"run-{DEFAULT_RUN_LIMIT + 4:03d}"  # the newest survive
    assert [run["run_id"] for run in client.get("/api/runs?limit=2").json()] == [
        "run-204",
        "run-203",
    ]
    assert client.get("/api/runs?limit=0").status_code == 422
    assert client.get(f"/api/runs?limit={MAX_RUN_LIMIT + 1}").status_code == 422


def test_a_run_comes_back_with_its_results_and_changes(client: TestClient) -> None:
    response = client.get("/api/services/default/runs/new")
    assert response.status_code == 200
    body = response.json()
    assert [result["status"] for result in body["results"]] == ["failed", "passed"]
    assert body["changes"][0]["reason"] == "a new operation in the spec"


def test_a_run_is_addressed_by_its_service_and_the_same_id_can_repeat() -> None:
    first = make_record("run-1", service="alpha", started_at="2026-01-01T00:00:00+00:00")
    second = make_record("run-1", service="beta", started_at="2026-01-02T00:00:00+00:00")
    client = TestClient(create_app(MemoryStore(first, second)), base_url="http://localhost")
    assert client.get("/api/services/alpha/runs/run-1").json()["service"] == "alpha"
    assert client.get("/api/services/gamma/runs/run-1").status_code == 404
    assert client.get("/api/services/Bad%20Name/runs/run-1").status_code == 404


def test_the_runs_of_every_service_are_listed_with_their_service() -> None:
    first = make_record("a-run", service="alpha", started_at="2026-01-01T00:00:00+00:00")
    second = make_record("b-run", service="beta", started_at="2026-01-02T00:00:00+00:00")
    client = TestClient(create_app(MemoryStore(first, second)), base_url="http://localhost")
    assert [r["service"] for r in client.get("/api/runs").json()] == ["beta", "alpha"]


def test_the_hosts_answered_to_by_default_are_loopback_as_a_host_header_writes_them() -> None:
    assert LOOPBACK_HOSTS == ("localhost", "127.0.0.1", "[::1]")


def test_the_service_listing_the_page_draws_carries_what_each_row_shows() -> None:
    first = make_record("a-1", service="alpha", started_at="2026-01-01T00:00:00+00:00")
    second = make_record("a-2", service="alpha", started_at="2026-01-02T00:00:00+00:00")
    other = make_record("b-1", service="beta", started_at="2026-01-03T00:00:00+00:00")
    client = TestClient(create_app(MemoryStore(first, second, other)), base_url="http://localhost")
    rows = {row["service"]: row for row in client.get("/api/services").json()}
    assert rows["alpha"]["runs"] == 2
    assert rows["alpha"]["latest"]["run_id"] == "a-2"
    assert rows["beta"]["latest"]["service"] == "beta"
    # the trend column is drawn from the listing itself: newest first, one request for all
    assert [r["run_id"] for r in rows["alpha"]["recent"]] == ["a-2", "a-1"]
    assert [r["run_id"] for r in rows["beta"]["recent"]] == ["b-1"]


def test_the_file_store_serves_the_same_api(tmp_path: Path) -> None:
    store = FileRunStore(tmp_path / "runs")
    store.save(OLD)
    store.save(NEW)
    client = TestClient(create_app(store), base_url="http://localhost")
    assert [run["run_id"] for run in client.get("/api/runs").json()] == ["new", "old"]
    assert client.get("/api/services/default/runs/old").json()["run_id"] == "old"


@pytest.mark.parametrize("run_id", ["nope", "index", ".hidden"])
def test_an_unknown_or_malformed_run_id_is_not_found(tmp_path: Path, run_id: str) -> None:
    client = TestClient(create_app(FileRunStore(tmp_path / "runs")), base_url="http://localhost")
    response = client.get(f"/api/services/default/runs/{run_id}")
    assert response.status_code == 404
    assert response.json() == {"detail": "run not found", "code": "not_found"}


@pytest.mark.parametrize("run_id", ["..%2Fsecret", "a%2Fb", "..%5Csecret"])
def test_an_id_that_names_a_path_never_reaches_the_store(tmp_path: Path, run_id: str) -> None:
    # The router decodes `%2F` to a slash, so no route matches and the id is never used.
    (tmp_path / "secret.json").write_text("{}")
    client = TestClient(create_app(FileRunStore(tmp_path / "runs")), base_url="http://localhost")
    assert client.get(f"/api/services/default/runs/{run_id}").status_code == 404


def test_an_unreadable_store_is_a_500_that_leaks_nothing(caplog: pytest.LogCaptureFixture) -> None:
    client = TestClient(create_app(BrokenStore()), base_url="http://localhost")
    with caplog.at_level(logging.WARNING, logger="hermetic.web"):
        listing = client.get("/api/runs")
        detail = client.get("/api/services/default/runs/any")
    for response in (listing, detail):
        assert response.status_code == 500
        assert response.json() == {"detail": "the run history could not be read", "code": "error"}
        assert SECRET not in response.text
    # The operator still learns that it failed and how, but not what the stored record held.
    assert "run history could not be read (RunStoreError)" in caplog.text
    assert SECRET not in caplog.text


def test_an_unexpected_error_is_a_500_that_still_carries_the_security_headers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    class Crashing(MemoryStore):
        def list(self, service: str | None = None) -> Summaries:
            raise RuntimeError(SECRET)

    client = TestClient(
        create_app(Crashing()), base_url="http://localhost", raise_server_exceptions=False
    )
    with caplog.at_level(logging.WARNING, logger="hermetic.web"):
        response = client.get("/api/runs")
    assert response.status_code == 500 and SECRET not in response.text
    assert SECRET not in caplog.text and "RuntimeError at test_web.py:" in caplog.text
    assert "in list" in caplog.text  # the function it was raised in
    assert response.headers["Content-Security-Policy"].startswith("default-src 'self'")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Cache-Control"] == "no-store"


def test_a_corrupt_run_file_is_a_500_without_its_content(tmp_path: Path) -> None:
    root = tmp_path / "runs"
    (root / "default").mkdir(parents=True)
    (root / "default" / "bad.json").write_text(f'{{"{SECRET}": 1}}')
    client = TestClient(create_app(FileRunStore(root)), base_url="http://localhost")
    response = client.get("/api/services/default/runs/bad")
    assert response.status_code == 500
    assert SECRET not in response.text


@pytest.mark.parametrize("path", ["/healthz", "/api/runs"])
def test_an_unexpected_host_header_is_refused(client: TestClient, path: str) -> None:
    # A web page that rebinds its own domain to 127.0.0.1 sends that domain as the host.
    response = client.get(path, headers={"host": "evil.example"})
    assert response.status_code == 421
    assert "Content-Security-Policy" in response.headers  # refusals carry the headers too


@pytest.mark.parametrize(
    "host", ["localhost", "localhost:8000", "LOCALHOST:8000", "127.0.0.1:9", "[::1]:8000", "[::1]"]
)
def test_loopback_host_headers_are_accepted(client: TestClient, host: str) -> None:
    assert client.get("/api/runs", headers={"host": host}).status_code == 200


@pytest.mark.parametrize("entry", ["", " ", ":8000"])
def test_an_empty_allowed_host_is_refused_rather_than_matching_a_missing_header(
    entry: str,
) -> None:
    with pytest.raises(ValueError, match="cannot be empty"):
        create_app(MemoryStore(), ["localhost", entry])


def test_an_unbracketed_ipv6_allowed_host_matches_its_bracketed_header() -> None:
    served = TestClient(create_app(MemoryStore(), ["fd00::7"]))
    assert served.get("/api/runs", headers={"host": "[fd00::7]:8000"}).status_code == 200


def test_the_accepted_hosts_can_be_set_or_opened_up() -> None:
    store = MemoryStore()
    named = TestClient(create_app(store, ["example.test"]))
    assert named.get("/api/runs", headers={"host": "example.test:8080"}).status_code == 200
    with_port = TestClient(create_app(store, ["Example.Test:8080"]))  # the port is not compared
    assert with_port.get("/api/runs", headers={"host": "example.test:9999"}).status_code == 200
    assert with_port.get("/api/runs", headers={"host": "evil.example:8080"}).status_code == 421
    assert named.get("/api/runs", headers={"host": "localhost"}).status_code == 421
    anything = TestClient(create_app(store, ["*"]))
    assert anything.get("/api/runs", headers={"host": "whatever.example"}).status_code == 200


@pytest.mark.parametrize(
    ("header", "expected"),
    [
        ("", ""),
        ("localhost", "localhost"),
        (" Example.Test:8080 ", "example.test"),
        ("[::1]:8000", "[::1]"),
        ("[fe80::1]", "[fe80::1]"),
    ],
)
def test_hostname_drops_the_port_and_keeps_ipv6_brackets(header: str, expected: str) -> None:
    assert hostname(header) == expected


@pytest.mark.parametrize(
    "path", ["/healthz", "/api/runs", "/api/services/default/runs/new", "/nowhere"]
)
def test_every_response_carries_the_security_headers(client: TestClient, path: str) -> None:
    headers = client.get(path).headers
    policy = headers["Content-Security-Policy"]
    assert "default-src 'self'" in policy and "frame-ancestors 'none'" in policy
    assert "unsafe-inline" not in policy and "unsafe-eval" not in policy
    assert headers["X-Content-Type-Options"] == "nosniff"
    assert headers["X-Frame-Options"] == "DENY"
    assert headers["Referrer-Policy"] == "no-referrer"


def test_only_the_api_is_marked_uncacheable(client: TestClient) -> None:
    assert client.get("/api/runs").headers["Cache-Control"] == "no-store"
    assert "Cache-Control" not in client.get("/nowhere").headers


def test_the_interactive_docs_are_off_but_the_schema_is_there(client: TestClient) -> None:
    assert client.get("/docs").status_code == 404
    assert client.get("/redoc").status_code == 404
    assert "/api/runs" in client.get("/api/openapi.json").json()["paths"]


def test_the_ui_is_read_only(client: TestClient) -> None:
    for method in ("post", "put", "delete", "patch"):
        response = getattr(client, method)("/api/runs")
        assert response.status_code == 405
        assert "Content-Security-Policy" in response.headers


# --- the service listings and run ingest ---

TOKEN = "ingest-token-9c1"
BEARER = {"Authorization": f"Bearer {TOKEN}"}


def ingesting(store: MemoryStore | None = None, token: str | None = TOKEN) -> TestClient:
    app = create_app(store or MemoryStore(), ingest_token=token)
    return TestClient(app, base_url="http://localhost")


def post_run(client: TestClient, record: RunRecord, headers: dict[str, str] | None = None) -> Any:
    return client.post(
        f"/api/services/{record.service}/runs", content=record.model_dump_json(), headers=headers
    )


def test_the_services_and_their_runs_are_listed(client: TestClient) -> None:
    (only,) = client.get("/api/services").json()
    assert only["service"] == "default" and only["runs"] == 2 and only["latest"]["run_id"] == "new"
    assert [r["run_id"] for r in client.get("/api/services/default/runs").json()] == ["new", "old"]
    assert [r["run_id"] for r in client.get("/api/services/default/runs?limit=1").json()] == ["new"]
    assert client.get("/api/services/other/runs").json() == []
    assert client.get("/api/services/default/runs?limit=0").status_code == 422


def test_a_run_is_accepted_with_the_token_and_can_be_read_back() -> None:
    store = MemoryStore()
    client = ingesting(store)
    record = make_record("r1", service="alpha", results=[make_result("passed")])
    response = post_run(client, record, headers=BEARER)
    assert response.status_code == 201
    assert response.json()["run_id"] == "r1" and response.json()["passed"] == 1
    assert client.get("/api/services/alpha/runs/r1").json()["service"] == "alpha"
    assert store.get("alpha", "r1") == record


def test_ingest_is_off_unless_a_token_is_configured() -> None:
    for token in (None, ""):
        client = ingesting(token=token)
        response = post_run(client, make_record("r1"), headers=BEARER)
        assert response.status_code == 403
        assert "HERMETIC_API_TOKEN" in response.text
        assert client.get("/api/services").json() == []  # and nothing was stored


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer wrong"},
        {"Authorization": TOKEN},
        {"Authorization": f"Basic {TOKEN}"},
        {"Authorization": "Bearer "},
        {"Authorization": f"Bearer {TOKEN} "},
    ],
)
def test_a_missing_or_wrong_token_is_refused_and_nothing_is_stored(
    headers: dict[str, str],
) -> None:
    client = ingesting()
    response = post_run(client, make_record("r1"), headers=headers)
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"
    assert client.get("/api/services").json() == []


def test_the_token_is_checked_before_the_body_is_read() -> None:
    # An unauthenticated client must not make the server read (or parse) a large body.
    client = ingesting()
    big = b"x" * (MAX_INGEST_BYTES + 1)
    assert client.post("/api/services/alpha/runs", content=big).status_code == 401


def test_a_scheme_is_case_insensitive_but_the_token_is_not() -> None:
    client = ingesting()
    ok = post_run(client, make_record("r1"), headers={"Authorization": f"bearer {TOKEN}"})
    assert ok.status_code == 201
    bad = post_run(client, make_record("r2"), headers={"Authorization": f"Bearer {TOKEN.upper()}"})
    assert bad.status_code == 401


def test_a_run_for_another_service_than_the_address_is_refused() -> None:
    client = ingesting()
    record = make_record("r1", service="alpha")
    response = client.post(
        "/api/services/beta/runs", content=record.model_dump_json(), headers=BEARER
    )
    assert response.status_code == 422 and "does not match" in response.text
    assert client.get("/api/services").json() == []


_GOOD_AXIS = {"covered": 1, "total": 2, "uncovered": ["GET /b"]}


def _spec_with(**axes: dict[str, Any]) -> dict[str, Any]:
    empty = {"covered": 0, "total": 0}
    base = dict.fromkeys(
        ("operations", "responses", "parameters", "body_fields", "security"), empty
    )
    return {**base, **axes}


def test_a_run_with_consistent_axes_is_accepted_unchanged() -> None:
    store = MemoryStore()
    spec = _spec_with(
        operations=_GOOD_AXIS,
        responses={"covered": 1, "total": 3, "unknown": 1, "uncovered_omitted": 1},
        parameters_by_location={"query": _GOOD_AXIS},
    )
    spec = {**spec, "undocumented": [f"GET /a -> {n}" for n in range(50)]}  # as many as a CLI lists
    record = make_record("r1", spec_coverage=spec)
    assert post_run(ingesting(store), record, headers=BEARER).status_code == 201
    assert store.get("default", "r1") == record


@pytest.mark.parametrize(
    "axis",
    [
        {"covered": -1, "total": 2},
        {"covered": 0, "total": -2},
        {"covered": 0, "total": 2, "unknown": -1},
        {"covered": 0, "total": 2, "uncovered_omitted": -1},
        {"covered": 3, "total": 2},
        {"covered": 1, "total": 2, "unknown": 2},
        {"covered": 0, "total": 1, "uncovered": ["a", "b"]},
        {"covered": 1, "total": 2, "uncovered_omitted": 2},
        {"covered": 0, "total": 100, "uncovered": [f"item {i}" for i in range(51)]},
    ],
)
@pytest.mark.parametrize("where", ["operations", "security", "parameters_by_location"])
def test_a_run_with_an_inconsistent_axis_is_refused_and_not_stored(
    axis: dict[str, Any], where: str
) -> None:
    store = MemoryStore()
    spec = (
        _spec_with(parameters_by_location={"query": axis})
        if (where == "parameters_by_location")
        else _spec_with(**{where: axis})
    )
    response = post_run(ingesting(store), make_record("r1", spec_coverage=spec), headers=BEARER)
    assert response.status_code == 422
    assert response.json()["code"] == "validation"
    (problem,) = response.json()["detail"]
    expected = ["spec_coverage", where] + (["*"] if where == "parameters_by_location" else [])
    assert problem["loc"] == expected
    assert "query" not in response.text  # a client-chosen key is never echoed
    assert store.list() == []


@pytest.mark.parametrize(
    ("field", "value"),
    [("undocumented_omitted", -1), ("undocumented", [f"GET /a -> {n}" for n in range(51)])],
)
def test_a_run_with_bad_undocumented_statuses_is_refused_and_not_stored(
    field: str, value: object
) -> None:
    store = MemoryStore()
    spec = {**_spec_with(), field: value}
    response = post_run(ingesting(store), make_record("r1", spec_coverage=spec), headers=BEARER)
    assert response.status_code == 422 and response.json()["code"] == "validation"
    (problem,) = response.json()["detail"]
    assert problem["loc"] == ["spec_coverage", field]
    assert store.list() == []


def test_a_stored_run_with_an_out_of_range_axis_is_still_read() -> None:
    spec = _spec_with(operations={"covered": 5, "total": 2}, security={"covered": -1, "total": 2})
    client = TestClient(
        create_app(MemoryStore(make_record("old", spec_coverage=spec))), base_url="http://localhost"
    )
    assert client.get("/api/services/default/runs/old").status_code == 200
    body = client.get("/api/services/default/runs/old/coverage").json()
    assert body["spec"]["operations"]["covered"] == 5
    (summary,) = client.get("/api/services/default/runs").json()
    assert summary["operations_percent"] == 100.0


@pytest.mark.parametrize("run_id", ["index", "Index", "../x", ".hidden", "a/b", ""])
def test_a_run_id_the_store_cannot_use_is_a_client_error_not_a_server_error(run_id: str) -> None:
    client = ingesting()
    body = make_record("r1").model_dump_json().replace('"run_id":"r1"', f'"run_id":"{run_id}"')
    response = client.post("/api/services/default/runs", content=body, headers=BEARER)
    assert response.status_code == 422 and "run id" in response.text
    assert client.get("/api/services").json() == []


def test_a_run_newer_than_the_server_is_refused_naming_both_versions() -> None:
    store = MemoryStore()
    client = ingesting(store)
    newer = SCHEMA_VERSION + 1
    record = make_record("r1").model_dump(mode="json") | {"schema_version": newer}
    response = client.post("/api/services/default/runs", content=json.dumps(record), headers=BEARER)
    assert response.status_code == 422
    assert f"schema_version is {newer}" in response.json()["detail"]
    assert f"this server's {SCHEMA_VERSION}" in response.json()["detail"]
    assert store.list("default") == []


def test_a_newer_run_the_model_cannot_read_is_still_refused_as_too_new() -> None:
    client = ingesting()
    body = json.dumps({"schema_version": SCHEMA_VERSION + 1, "run_id": {"shape": "changed"}})
    response = client.post("/api/services/default/runs", content=body, headers=BEARER)
    assert response.status_code == 422 and "newer than this server's" in response.json()["detail"]


def test_a_deeply_nested_body_is_a_validation_error_not_a_server_error() -> None:
    client = ingesting()
    response = client.post("/api/services/default/runs", content=b"[" * 100_000, headers=BEARER)
    assert response.status_code == 422


@pytest.mark.parametrize("version", [True, "9", 0, SCHEMA_VERSION])
def test_a_bad_version_in_an_unreadable_run_is_an_ordinary_validation_error(
    version: object,
) -> None:
    client = ingesting()
    body = json.dumps({"schema_version": version, "run_id": 1})
    response = client.post("/api/services/default/runs", content=body, headers=BEARER)
    assert response.status_code == 422 and isinstance(response.json()["detail"], list)


def test_older_and_unversioned_runs_are_still_accepted() -> None:
    client = ingesting()
    record = make_record("r1").model_dump(mode="json")
    older = json.dumps(record | {"schema_version": SCHEMA_VERSION - 1})
    assert (
        client.post("/api/services/default/runs", content=older, headers=BEARER).status_code == 201
    )
    del record["schema_version"], record["run_id"]
    legacy = json.dumps(record | {"run_id": "r2"})
    assert (
        client.post("/api/services/default/runs", content=legacy, headers=BEARER).status_code == 201
    )


@pytest.mark.parametrize(
    "body", ["not json", "[]", "{}", '{"run_id": 1}', '{"service": "Bad Name"}', "\xff"]
)
def test_a_body_that_is_not_a_run_is_refused_without_echoing_it(body: str) -> None:
    client = ingesting()
    marked = body if body != "{}" else f'{{"{SECRET}": 1}}'
    response = client.post("/api/services/default/runs", content=marked, headers=BEARER)
    assert response.status_code == 422 and SECRET not in response.text
    assert isinstance(response.json()["detail"], list)  # where and what, nothing quoted


def test_a_value_the_model_rejects_is_not_quoted_back() -> None:
    client = ingesting()
    record = make_record("r1").model_dump(mode="json")
    record["target"] = None
    record["started_at"] = SECRET * 3
    record["spec_hash"] = {SECRET: 1}
    response = client.post("/api/services/default/runs", content=json.dumps(record), headers=BEARER)
    assert response.status_code == 422 and SECRET not in response.text


def test_a_dict_key_in_the_body_is_not_echoed_in_the_error_location() -> None:
    client = ingesting()
    record = make_record("r1", results=[make_result("passed")]).model_dump(mode="json")
    record["doc_hashes"] = {SECRET: 1}  # invalid value under a client-chosen key
    record["results"][0]["exchanges"] = [
        {"method": "GET", "url": "u", "request_headers": {SECRET + "2": 1}}
    ]
    response = client.post("/api/services/default/runs", content=json.dumps(record), headers=BEARER)
    assert response.status_code == 422 and SECRET not in response.text
    locations = [problem["loc"] for problem in response.json()["detail"]]
    assert ["doc_hashes", "*"] in locations  # where, without the key
    assert ["results", 0, "exchanges", 0, "request_headers", "*"] in locations  # positions stay


def test_a_body_over_the_limit_is_refused_by_its_declared_length() -> None:
    client = ingesting()
    big = b"x" * (MAX_INGEST_BYTES + 1)
    response = client.post("/api/services/default/runs", content=big, headers=BEARER)
    assert response.status_code == 413 and "too large" in response.text
    assert response.headers["Content-Security-Policy"]  # the headers are on error replies too


def test_a_body_over_the_limit_is_refused_while_streaming_when_no_length_is_declared() -> None:
    client = ingesting()

    def chunks() -> Iterator[bytes]:
        for _ in range(MAX_INGEST_BYTES // 65_536 + 2):
            yield b"x" * 65_536

    response = client.post("/api/services/default/runs", content=chunks(), headers=BEARER)
    assert response.status_code == 413


def test_a_run_just_under_the_limit_is_accepted() -> None:
    client = ingesting()
    padding = "x" * (MAX_INGEST_BYTES - 4_096)
    record = make_record("r1", doc_hashes={"padding": padding})
    assert post_run(client, record, headers=BEARER).status_code == 201


def test_a_run_replaces_an_earlier_one_with_the_same_id() -> None:
    client = ingesting()
    post_run(client, make_record("r1", target="http://first"), headers=BEARER)
    post_run(client, make_record("r1", target="http://second"), headers=BEARER)
    assert client.get("/api/services/default/runs/r1").json()["target"] == "http://second"
    assert len(client.get("/api/services/default/runs").json()) == 1


def test_a_store_that_cannot_save_is_a_500_that_leaks_nothing(
    caplog: pytest.LogCaptureFixture,
) -> None:
    client = TestClient(
        create_app(BrokenStore(), ingest_token=TOKEN),
        base_url="http://localhost",
    )
    with caplog.at_level(logging.WARNING, logger="hermetic.web"):
        response = post_run(client, make_record("r1"), headers=BEARER)
    assert response.status_code == 500 and SECRET not in response.text
    assert "could not be saved" in response.text  # not "could not be read"
    assert "run could not be saved (RunStoreError)" in caplog.text and SECRET not in caplog.text


def test_concurrent_ingests_are_saved_one_at_a_time() -> None:
    class SlowStore(MemoryStore):
        active = 0
        most = 0

        def save(self, record: RunRecord) -> None:
            SlowStore.active += 1
            SlowStore.most = max(SlowStore.most, SlowStore.active)
            time.sleep(0.03)  # long enough for the other requests to arrive
            super().save(record)
            SlowStore.active -= 1

    store = SlowStore()
    client = ingesting(store)
    records = [make_record(f"r{i}") for i in range(6)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        replies = list(pool.map(lambda record: post_run(client, record, headers=BEARER), records))
    assert [reply.status_code for reply in replies] == [201] * 6
    assert SlowStore.most == 1 and len(store.list()) == 6


def test_ingest_replies_carry_the_security_headers_and_the_host_check_applies() -> None:
    client = ingesting()
    response = post_run(client, make_record("r1"), headers=BEARER)
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    evil = post_run(client, make_record("r2"), headers={**BEARER, "host": "evil.example"})
    assert evil.status_code == 421
    assert client.get("/api/services/default/runs/r2").status_code == 404


TEST_ID = "tests/test_a.py::test_boom[a/b c%]"


def results_client(store: RunStore | None = None) -> TestClient:
    record = make_record(
        "r1",
        results=[
            make_result("passed", test_id="tests/test_a.py::test_ok"),
            make_result(
                "failed",
                test_id=TEST_ID,
                curl="curl http://svc/boom",
                cause="service",
                warnings=["slow"],
                logs=[{"source": "docker:api", "text": SECRET}],
            ),
            make_result("error", test_id="t::err", curl="curl http://svc/err", cause="test"),
            make_result("skipped", test_id="t::skip"),
        ],
    )
    memory = MemoryStore(record)
    return TestClient(create_app(store or memory), base_url="http://localhost")


def test_results_are_listed_without_payloads_and_with_counts() -> None:
    response = results_client().get("/api/services/default/runs/r1/results")
    body = response.json()
    assert response.status_code == 200
    assert (body["total"], body["offset"], body["limit"]) == (4, 0, DEFAULT_RESULT_LIMIT)
    assert body["counts"] == {"passed": 1, "failed": 1, "error": 1, "skipped": 1}
    assert [item["position"] for item in body["items"]] == [0, 1, 2, 3]
    assert SECRET not in response.text
    for item in body["items"]:
        assert not {"exchanges", "logs", "curl", "warnings"} & set(item)
    assert body["items"][1]["cause"] == "service"


def test_results_take_a_repeated_status_a_cause_and_a_page() -> None:
    client = results_client()
    failing = client.get(
        "/api/services/default/runs/r1/results", params={"status": ["failed", "error"]}
    ).json()
    assert [item["test_id"] for item in failing["items"]] == [TEST_ID, "t::err"]
    assert failing["total"] == 2 and failing["counts"]["passed"] == 1
    caused = client.get("/api/services/default/runs/r1/results", params={"cause": "test"}).json()
    assert [item["test_id"] for item in caused["items"]] == ["t::err"]
    page = client.get(
        "/api/services/default/runs/r1/results", params={"limit": 1, "offset": 3}
    ).json()
    assert [item["test_id"] for item in page["items"]] == ["t::skip"] and page["total"] == 4


@pytest.mark.parametrize(
    "params",
    [
        {"status": "weird"},
        {"status": ["failed", "weird"]},
        {"cause": "weird"},
        {"limit": 0},
        {"limit": MAX_RESULT_LIMIT + 1},
        {"limit": "x"},
        {"offset": -1},
        {"offset": "x"},
    ],
)
def test_results_refuse_a_bad_filter_without_echoing_it(params: dict[str, Any]) -> None:
    response = results_client().get("/api/services/default/runs/r1/results", params=params)
    assert response.status_code == 422


def test_the_largest_results_page_is_allowed() -> None:
    response = results_client().get(
        "/api/services/default/runs/r1/results", params={"limit": MAX_RESULT_LIMIT}
    )
    assert response.status_code == 200 and response.json()["limit"] == MAX_RESULT_LIMIT


def test_one_result_is_read_by_a_test_id_with_slashes_and_colons() -> None:
    client = results_client()
    for address in (
        quote(TEST_ID, safe=""),  # a client that encodes everything, as HttpRunStore does
        quote(TEST_ID, safe="/:"),  # one that keeps the slashes
    ):
        response = client.get(f"/api/services/default/runs/r1/results/{address}")
        assert response.status_code == 200
        assert response.json()["test_id"] == TEST_ID
        assert response.json()["curl"] == "curl http://svc/boom"
        assert response.json()["logs"][0]["text"] == SECRET  # the payload is here


def test_the_routes_do_not_shadow_each_other() -> None:
    client = results_client()
    # "results" and "curls" alone are the lists, whatever a test is called
    assert "items" in client.get("/api/services/default/runs/r1/results").json()
    assert "items" in client.get("/api/services/default/runs/r1/curls").json()
    assert client.get("/api/services/default/runs/r1").json()["run_id"] == "r1"


@pytest.mark.parametrize(
    "path,detail",
    [
        ("/api/services/default/runs/nope/results", "run not found"),
        ("/api/services/nope/runs/r1/results", "run not found"),
        ("/api/services/default/runs/..%2Fx/results", None),
        ("/api/services/default/runs/index/results", "run not found"),
        ("/api/services/default/runs/nope/results/t%3A%3Aerr", "run not found"),
        ("/api/services/default/runs/r1/results/missing", "result not found"),
        ("/api/services/default/runs/r1/results/%3Cscript%3E", "result not found"),
        ("/api/services/default/runs/nope/curls", "run not found"),
        ("/api/services/default/runs/nope/coverage", "run not found"),
        ("/api/services/nope/runs/r1/coverage", "run not found"),
        ("/api/services/default/runs/index/coverage", "run not found"),
        ("/api/services/default/runs/nope/canary", "run not found"),
        ("/api/services/nope/runs/r1/canary", "run not found"),
    ],
)
def test_a_missing_run_or_result_is_a_404_that_quotes_nothing(
    path: str, detail: str | None
) -> None:
    response = results_client().get(path)
    assert response.status_code == 404
    if detail is not None:
        assert response.json() == {"detail": detail, "code": "not_found"}
    assert "script" not in response.text and "nope" not in response.text


def test_the_curls_of_failed_tests_come_with_their_cause() -> None:
    client = results_client()
    body = client.get("/api/services/default/runs/r1/curls").json()
    assert body == {
        "items": [
            {"test_id": TEST_ID, "cause": "service", "curl": "curl http://svc/boom"},
            {"test_id": "t::err", "cause": "test", "curl": "curl http://svc/err"},
        ],
        "total": 2,
        "truncated": False,
    }
    only = client.get("/api/services/default/runs/r1/curls", params={"cause": "test"}).json()
    assert [item["test_id"] for item in only["items"]] == ["t::err"]
    assert (
        client.get("/api/services/default/runs/r1/curls", params={"cause": "x"}).status_code == 422
    )


@pytest.mark.parametrize(
    "path",
    [
        "/api/services/default/runs/r1/results",
        "/api/services/default/runs/r1/results/t%3A%3Aerr",
        "/api/services/default/runs/r1/curls",
        "/api/services/default/runs/r1/coverage",
        "/api/services/default/runs/r1/canary",
    ],
)
def test_a_broken_store_is_a_500_that_leaks_nothing_on_the_new_routes(path: str) -> None:
    client = TestClient(create_app(BrokenStore()), base_url="http://localhost")
    response = client.get(path)
    assert response.status_code == 500
    assert response.json() == {"detail": "the run history could not be read", "code": "error"}
    assert SECRET not in response.text


@pytest.mark.parametrize(
    "path",
    [
        "/api/services/default/runs/r1/results",
        "/api/services/default/runs/r1/results/t%3A%3Aerr",
        "/api/services/default/runs/r1/curls",
        "/api/services/default/runs/nope/curls",
        "/api/services/default/runs/r1/coverage",
        "/api/services/default/runs/nope/coverage",
        "/api/services/default/runs/r1/canary",
        "/api/services/default/runs/nope/canary",
    ],
)
def test_the_new_routes_carry_the_headers_and_are_not_cached(path: str) -> None:
    response = results_client().get(path)
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Content-Security-Policy"].startswith("default-src 'self'")


def test_the_new_routes_refuse_an_unexpected_host() -> None:
    client = TestClient(create_app(MemoryStore()), base_url="http://evil.test")
    assert client.get("/api/services/default/runs/r1/results").status_code == 421
    assert client.get("/healthz").status_code == 421


def test_the_new_routes_are_in_the_schema() -> None:
    paths = results_client().get("/api/openapi.json").json()["paths"]
    assert "/api/services/{service}/runs/{run_id}/results" in paths
    assert "/api/services/{service}/runs/{run_id}/results/{test_id}" in paths
    assert "/api/services/{service}/runs/{run_id}/curls" in paths
    assert "/api/services/{service}/runs/{run_id}/coverage" in paths
    assert "/api/services/{service}/runs/{run_id}/canary" in paths


def test_the_file_store_serves_the_new_routes(tmp_path: Path) -> None:
    store = FileRunStore(tmp_path / "runs")
    store.save(make_record("r1", results=[make_result("failed", test_id="a/b.py::t", curl="c")]))
    client = TestClient(create_app(store), base_url="http://localhost")
    assert client.get("/api/services/default/runs/r1/results").json()["total"] == 1
    assert client.get("/api/services/default/runs/r1/results/a%2Fb.py%3A%3At").status_code == 200
    assert client.get("/api/services/default/runs/r1/results/a/b.py::t").status_code == 200
    assert client.get("/api/services/default/runs/r1/curls").json()["items"][0]["curl"] == "c"


def test_the_coverage_of_a_run_is_its_coverage_alone() -> None:
    spec = {
        "operations": {"covered": 1, "total": 2, "uncovered": ["GET /b"]},
        "responses": {"covered": 1, "total": 1},
        "parameters": {"covered": 0, "total": 0},
        "body_fields": {"covered": 0, "total": 0},
        "security": {"covered": 0, "total": 0},
    }
    store = MemoryStore(
        make_record(
            "with",
            spec_coverage=spec,
            code_coverage={"source": "lcov:x", "lines_covered": 3, "lines_total": 4},
            results=[make_result("passed")],
        ),
        make_record("without"),
    )
    client = TestClient(create_app(store), base_url="http://localhost")
    body = client.get("/api/services/default/runs/with/coverage").json()
    assert set(body) == {"spec", "code"}  # never the results
    assert body["spec"]["operations"]["uncovered"] == ["GET /b"]
    assert body["code"]["lines_covered"] == 3 and body["code"]["source"] == "lcov:x"
    assert client.get("/api/services/default/runs/without/coverage").json() == {
        "spec": None,
        "code": None,
    }


def test_the_canary_of_a_run_is_its_canary_alone() -> None:
    canary = {
        "canaries": [{"kind": "strict", "state": "watched", "operation": "GET /a", "probes": 3}],
        "fails_run": False,
    }
    store = MemoryStore(
        make_record("with", canary=canary, results=[make_result("passed")]),
        make_record("without"),
    )
    client = TestClient(create_app(store), base_url="http://localhost")
    body = client.get("/api/services/default/runs/with/canary").json()
    assert set(body) == {"canary"}  # never the results
    assert body["canary"]["canaries"][0]["probes"] == 3
    assert client.get("/api/services/default/runs/without/canary").json() == {"canary": None}


def test_healthz_is_liveness_only() -> None:
    client = TestClient(create_app(BrokenStore()), base_url="http://localhost")
    response = client.get("/healthz")
    assert response.status_code == 200 and response.json() == {"status": "ok"}
    assert response.headers["Cache-Control"] == "no-store"
    assert response.headers["X-Content-Type-Options"] == "nosniff"  # the store is never read


@pytest.mark.parametrize("host", ["localhost:8000", "127.0.0.1:8000", "[::1]:8000"])
def test_healthz_answers_on_loopback_for_a_container_health_check(host: str) -> None:
    client = TestClient(create_app(MemoryStore()), base_url="http://localhost")
    assert client.get("/healthz", headers={"Host": host}).status_code == 200


def test_healthz_is_not_in_the_schema() -> None:
    assert "/healthz" not in results_client().get("/api/openapi.json").json()["paths"]
