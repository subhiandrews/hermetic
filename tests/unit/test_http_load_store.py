"""HttpLoadStore: what it sends, what it refuses, and the errors it raises.

There is no server route for load runs yet, so these tests answer with a mock transport. The
transport rules (token only over https or loopback, no redirects, no proxy) belong to the base
class `HttpApi` that HttpRunStore shares and test_http_store.py covers; here only that the load
store raises its own error type with them.
"""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from hermetic.contract.load import MAX_LOAD_LIMIT, LoadProfile, LoadRun, summarize_load
from hermetic.history import API_TOKEN_ENV, RunStoreError, open_load_store
from hermetic.history.file_load_store import FileLoadStore
from hermetic.history.http_load_store import HttpLoadStore
from hermetic.history.load_store import LoadNotFoundError, LoadStore, LoadStoreError
from hermetic.history.sql_load_store import SqlLoadStore

TOKEN = "tok-3f9a"


def _run(load_id: str = "r1", service: str = "pets") -> LoadRun:
    return LoadRun(
        load_id=load_id,
        service=service,
        kind="stress",
        target="http://localhost:8080",
        started_at="2026-12-06T10:00:00+00:00",
        budget_s=300,
        profile=LoadProfile(shape="ramp"),
    )


def _store(handler: httpx.MockTransport, token: str | None = None) -> HttpLoadStore:
    client = httpx.Client(base_url="https://hist.test", transport=handler)
    return HttpLoadStore("https://hist.test", token=token, client=client)


def _answer(status: int, body: str = "[]") -> HttpLoadStore:
    return _store(httpx.MockTransport(lambda request: httpx.Response(status, text=body)))


def _never_asked() -> HttpLoadStore:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"a request was sent: {request.url}")

    return _store(httpx.MockTransport(handler))


def test_it_is_a_load_store() -> None:
    store: LoadStore = _answer(200)
    assert store.list_loads(limit=1) == []


def test_a_save_posts_the_run_with_the_bearer_token() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(201, json={})

    _store(httpx.MockTransport(handler), token=TOKEN).save_load(_run())
    (request,) = seen
    assert request.method == "POST" and request.url.path == "/api/services/pets/loads"
    assert request.headers["authorization"] == f"Bearer {TOKEN}"
    assert request.headers["content-type"] == "application/json"
    assert b'"load_id":"r1"' in request.content


def test_a_get_returns_the_run_the_server_sent() -> None:
    run = _run()
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, text=run.model_dump_json())

    assert _store(httpx.MockTransport(handler)).get_load("pets", "r1") == run
    assert seen[0].url.path == "/api/services/pets/loads/r1"


def test_a_404_is_not_found_and_other_failures_are_store_errors() -> None:
    with pytest.raises(LoadNotFoundError):
        _answer(404).get_load("pets", "r1")
    with pytest.raises(LoadStoreError, match="HTTP 500"):
        _answer(500).get_load("pets", "r1")
    with pytest.raises(LoadStoreError, match="check the token"):
        _answer(401).save_load(_run())


def test_an_id_or_service_nothing_can_have_is_not_found_without_asking() -> None:
    for service, load_id in [("pets", "../x"), ("Pets", "r1"), ("a/b", "r1"), ("pets", "")]:
        with pytest.raises(LoadNotFoundError):
            _never_asked().get_load(service, load_id)


def test_a_reply_that_is_not_a_load_run_or_not_the_one_asked_for_is_refused() -> None:
    with pytest.raises(LoadStoreError, match="not valid"):
        _answer(200, "{}").get_load("pets", "r1")
    with pytest.raises(LoadStoreError, match="different"):
        _answer(200, _run("other").model_dump_json()).get_load("pets", "r1")
    with pytest.raises(LoadStoreError, match="different"):
        _answer(200, _run(service="cart").model_dump_json()).get_load("pets", "r1")


def test_a_listing_asks_for_the_service_or_for_all_and_caps_the_page() -> None:
    seen: list[httpx.Request] = []
    summaries = [summarize_load(_run(f"r{n}")) for n in range(3)]

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json=[s.model_dump() for s in summaries])

    store = _store(httpx.MockTransport(handler))
    assert store.list_loads("pets", limit=10) == summaries
    assert store.list_loads(limit=10) == summaries
    assert store.list_loads(limit=10_000) == summaries
    assert [r.url.path for r in seen] == [
        "/api/services/pets/loads",
        "/api/loads",
        "/api/loads",
    ]
    assert [r.url.params["limit"] for r in seen] == ["10", "10", str(MAX_LOAD_LIMIT)]


def test_a_server_that_sends_more_than_asked_is_cut_to_the_limit() -> None:
    summaries = [summarize_load(_run(f"r{n}")) for n in range(3)]
    store = _answer(200, "[" + ",".join(s.model_dump_json() for s in summaries) + "]")
    assert store.list_loads(limit=2) == summaries[:2]


def test_a_listing_of_a_name_no_service_can_have_is_empty_without_asking() -> None:
    assert _never_asked().list_loads("../x", limit=10) == []


@pytest.mark.parametrize("limit", [0, -1])
def test_a_listing_of_no_more_than_nothing_is_empty_without_asking(limit: int) -> None:
    assert _never_asked().list_loads(limit=limit) == []


def test_a_listing_that_is_not_valid_is_a_store_error() -> None:
    with pytest.raises(LoadStoreError, match="not valid"):
        _answer(200, '[{"load_id": 1}]').list_loads(limit=10)


def test_an_unreachable_server_is_a_store_error_that_hides_the_address() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connect failed for https://hist.test/secret-path")

    with pytest.raises(LoadStoreError, match=r"cannot reach hist\.test") as raised:
        _store(httpx.MockTransport(handler)).list_loads(limit=1)
    assert "secret-path" not in str(raised.value)


def test_the_address_and_token_rules_raise_the_load_stores_error() -> None:
    with pytest.raises(LoadStoreError, match="not a server address"):
        HttpLoadStore("ftp://hist.test")
    with pytest.raises(LoadStoreError, match="over plain http"):
        HttpLoadStore("http://hist.example", token=TOKEN)
    with pytest.raises(LoadStoreError, match="cannot be sent"):
        HttpLoadStore("https://hist.test", token="has space")


def test_open_load_store_picks_the_store_from_the_location(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(API_TOKEN_ENV, TOKEN)
    assert isinstance(open_load_store(tmp_path / "runs"), FileLoadStore)
    assert isinstance(open_load_store(f"sqlite:///{tmp_path / 'h.db'}"), SqlLoadStore)
    assert isinstance(open_load_store("http://127.0.0.1:8000"), HttpLoadStore)
    with pytest.raises(LoadStoreError, match="over plain http"):
        open_load_store(
            "http://hist.example"
        )  # the token from the environment is not sent in clear
    monkeypatch.setenv(API_TOKEN_ENV, "")
    assert isinstance(open_load_store("http://hist.example"), HttpLoadStore)  # empty means none
    with pytest.raises(RunStoreError, match="invalid database URL"):
        open_load_store("gopher://hist.example/x")  # another database: refused without quoting
