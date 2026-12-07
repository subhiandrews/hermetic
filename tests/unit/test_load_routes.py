"""The load-run routes: ingest (token, validation, masking) and the dashboard's reads."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hermetic.contract import SCHEMA_VERSION
from hermetic.contract.load import (
    DEFAULT_LOAD_LIMIT,
    LoadBucket,
    LoadExemplar,
    LoadFinding,
    LoadProfile,
    LoadRun,
)
from hermetic.contract.record import Exchange
from hermetic.history import FileRunStore
from hermetic.history.file_load_store import FileLoadStore
from hermetic.history.load_store import LoadStoreError
from hermetic.redact import REDACTED
from hermetic.web import create_app
from hermetic.web import load_routes as routes_module
from hermetic.web.masking import Unmaskable
from tests.unit.test_permissions import undeclared

TOKEN = "ingest-token-9c1"
BEARER = {"Authorization": f"Bearer {TOKEN}"}
SECRET = "zqLoadSecret9X7wLkP3mN"
HOST = "http://localhost"  # a host the app answers to


def _run(load_id: str = "r1", service: str = "pets", **overrides: object) -> LoadRun:
    fields: dict[str, object] = {
        "load_id": load_id,
        "service": service,
        "kind": "stress",
        "target": "http://localhost:8080",
        "started_at": "2026-12-06T10:00:00+00:00",
        "budget_s": 300,
        "profile": LoadProfile(shape="ramp"),
        "series": [LoadBucket(second=0, completed=40)],
        "findings": [LoadFinding(kind="breakpoint", title="breaks at 120 rps")],
        **overrides,
    }
    return LoadRun.model_validate(fields)


@pytest.fixture
def loads(tmp_path: Path) -> FileLoadStore:
    return FileLoadStore(tmp_path / "runs")


@pytest.fixture
def client(tmp_path: Path, loads: FileLoadStore) -> TestClient:
    app = create_app(FileRunStore(tmp_path / "runs"), ingest_token=TOKEN, loads=loads)
    return TestClient(app, base_url=HOST)


def _post(client: TestClient, run: LoadRun | bytes, service: str = "pets", **kw: Any) -> Any:
    body = run if isinstance(run, bytes) else run.model_dump_json().encode()
    return client.post(
        f"/api/services/{service}/loads",
        content=body,
        headers={"Content-Type": "application/json", **kw.pop("headers", BEARER)},
        **kw,
    )


def test_an_ingested_load_run_can_be_read_back_and_listed(
    client: TestClient, loads: FileLoadStore
) -> None:
    response = _post(client, _run())
    assert response.status_code == 201
    assert response.json()["load_id"] == "r1" and response.json()["first_finding"]
    assert client.get("/api/services/pets/loads/r1").json() == loads.get_load(
        "pets", "r1"
    ).model_dump(mode="json")
    assert [s["load_id"] for s in client.get("/api/services/pets/loads").json()] == ["r1"]
    assert [s["load_id"] for s in client.get("/api/loads").json()] == ["r1"]


def test_the_listings_are_newest_first_and_take_a_limit(client: TestClient) -> None:
    for n, minute in enumerate(("10", "12", "11")):
        _post(client, _run(f"r{n}", started_at=f"2026-12-06T10:{minute}:00+00:00"))
    assert [s["load_id"] for s in client.get("/api/loads").json()] == ["r1", "r2", "r0"]
    assert [s["load_id"] for s in client.get("/api/loads?limit=1").json()] == ["r1"]
    assert client.get("/api/services/nothing/loads").json() == []
    for bad in ("0", "-1", "501", "x"):
        assert client.get(f"/api/loads?limit={bad}").status_code == 422
    assert DEFAULT_LOAD_LIMIT <= 500


def test_a_missing_load_run_is_a_404_with_a_code(client: TestClient) -> None:
    for path in ("/api/services/pets/loads/nope", "/api/services/Bad/loads/r1"):
        response = client.get(path)
        assert response.status_code == 404 and response.json()["code"] == "not_found"
        assert response.json()["detail"] == "load run not found"


def test_sending_a_load_run_needs_the_token(tmp_path: Path, client: TestClient) -> None:
    assert _post(client, _run(), headers={}).status_code == 401
    assert _post(client, _run(), headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/api/loads").json() == []  # nothing was stored
    other = tmp_path / "r2"
    off = TestClient(create_app(FileRunStore(other), loads=FileLoadStore(other)), base_url=HOST)
    response = _post(off, _run())
    assert response.status_code == 403 and response.json()["code"] == "ingest_off"


def test_a_load_run_for_another_service_or_with_a_bad_id_is_refused(client: TestClient) -> None:
    assert _post(client, _run(service="cart")).status_code == 422
    assert "match the address" in _post(client, _run(service="cart")).json()["detail"]
    bad_id = _run().model_copy(update={"load_id": "../x"}).model_dump_json().encode()
    assert "load id" in _post(client, bad_id).json()["detail"]


def test_an_invalid_body_lists_where_and_never_the_input(client: TestClient) -> None:
    body = _run().model_dump()
    body["series"] = [{"second": 0, "errors": {"secret-key": "not a number"}}]
    response = _post(client, json.dumps(body).encode())
    assert response.status_code == 422
    text = response.text
    assert "secret-key" not in text
    assert any("*" in problem["loc"] for problem in response.json()["detail"])
    assert _post(client, b"not json").status_code == 422


def test_a_load_run_newer_than_the_server_is_refused_by_version(client: TestClient) -> None:
    newer = _run().model_copy(update={"schema_version": SCHEMA_VERSION + 1})
    response = _post(client, newer)
    assert response.status_code == 422 and "newer than this server's" in response.json()["detail"]
    unreadable = b'{"schema_version": %d, "load_id": 7}' % (SCHEMA_VERSION + 1)
    assert "newer than this server's" in _post(client, unreadable).json()["detail"]
    assert "newer" not in _post(client, b'{"schema_version": true}').text


def test_a_body_over_the_limit_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(routes_module, "MAX_LOAD_BYTES", 100)
    assert _post(client, _run()).status_code == 413


def test_credentials_are_masked_before_a_load_run_is_stored(
    client: TestClient, loads: FileLoadStore
) -> None:
    exchange = Exchange(
        method="GET",
        url="http://localhost:8080/pets",
        request_headers={"Authorization": f"Bearer {SECRET}"},
        request_body=None,
        status_code=503,
        response_headers={},
        response_body=None,
        duration_ms=900.0,
    )
    run = _run(
        findings=[LoadFinding(kind="k", title="t", detail=f"the server echoed {SECRET}")],
        exemplars=[LoadExemplar(reason="first 503", exchange=exchange)],
    )
    assert _post(client, run).status_code == 201
    stored = loads.get_load("pets", "r1")
    assert SECRET not in stored.model_dump_json()
    assert REDACTED in stored.findings[0].detail
    assert SECRET not in client.get("/api/services/pets/loads/r1").text


def test_a_load_run_that_cannot_be_masked_is_refused(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(run: LoadRun) -> LoadRun:
        raise Unmaskable("the record could not be masked")

    monkeypatch.setattr(routes_module, "mask_load", refuse)
    response = _post(client, _run())
    assert response.status_code == 422 and "could not be masked" in response.json()["detail"]


def test_a_failing_store_is_a_500_that_hides_what_it_held(tmp_path: Path) -> None:
    class Broken(FileLoadStore):
        def save_load(self, run: LoadRun) -> None:
            raise LoadStoreError(f"cannot write {SECRET}")

        def get_load(self, service: str, load_id: str) -> LoadRun:
            raise LoadStoreError(f"corrupt {SECRET}")

    app = create_app(FileRunStore(tmp_path), ingest_token=TOKEN, loads=Broken(tmp_path))
    client = TestClient(app, base_url=HOST)
    saved = _post(client, _run())
    assert saved.status_code == 500 and SECRET not in saved.text
    read = client.get("/api/services/pets/loads/r1")
    assert read.status_code == 500 and SECRET not in read.text


def test_without_a_load_store_there_are_no_load_routes(tmp_path: Path) -> None:
    client = TestClient(create_app(FileRunStore(tmp_path), ingest_token=TOKEN), base_url=HOST)
    assert client.get("/api/loads").status_code == 404
    assert _post(client, _run()).status_code in (404, 405)


def test_every_load_route_declares_its_access(tmp_path: Path, loads: FileLoadStore) -> None:
    app = create_app(FileRunStore(tmp_path), ingest_token=TOKEN, loads=loads)
    assert undeclared(app) == []
    paths = {getattr(r, "path", "") for r in app.routes}
    assert {"/api/loads", "/api/services/{service}/loads/{load_id}"} <= paths
