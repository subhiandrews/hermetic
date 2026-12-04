"""The proxy: it forwards requests untouched and changes only the named operation's response."""

from __future__ import annotations

import asyncio
import json
import socket
from collections.abc import Iterator, MutableMapping
from pathlib import Path
from typing import Any

import httpx
import pytest

from eval.mutation import proxy as proxy_module
from eval.mutation.operators import ALL_500, Mutant, MutationError
from eval.mutation.proxy import ProxyApp, ProxyServer, _forwarded, load_plan, main, split_target
from eval.tests.upstream import SPEC, Upstream, serve_upstream
from hermetic.ingest import ingest
from hermetic.routes import Routes


@pytest.fixture
def upstream() -> Iterator[Upstream]:
    with serve_upstream() as running:
        yield running


@pytest.fixture
def routes(upstream: Upstream, tmp_path: Path) -> Routes:
    path = tmp_path / "openapi.yml"
    path.write_text(SPEC, encoding="utf-8")
    return Routes(ingest(path), upstream.url)


def through(upstream: Upstream, routes: Routes, mutant: Mutant | None) -> ProxyServer:
    return ProxyServer(upstream.url, routes, mutant)


def test_control_passes_everything_through_unchanged(upstream: Upstream, routes: Routes) -> None:
    direct = httpx.get(f"{upstream.url}/items/1")
    with through(upstream, routes, None) as proxy:
        proxied = httpx.get(f"{proxy.url}/items/1")
    assert (proxied.status_code, proxied.content) == (direct.status_code, direct.content)
    assert proxied.headers["content-type"] == direct.headers["content-type"]
    assert proxy.stats.fired == 0


def test_the_request_reaches_the_target_unchanged(upstream: Upstream, routes: Routes) -> None:
    upstream.seen.clear()
    with through(upstream, routes, Mutant(ALL_500, None, ALL_500, {})) as proxy:
        httpx.post(
            f"{proxy.url}/items?a=1&a=2&b=%2F&c=%C3%A9",
            content=b'{"name": "n"}',
            headers={"x-custom": "Value", "content-type": "application/json", "x-key": "k"},
        )
        httpx.get(f"{proxy.url}/items/%2e%2e/items/1")
    post, get = upstream.seen
    assert post.method == "POST"
    assert post.raw_path == b"/api/items"
    assert post.query == b"a=1&a=2&b=%2F&c=%C3%A9"
    assert post.body == b'{"name": "n"}'
    assert (post.headers["x-custom"], post.headers["x-key"]) == ("Value", "k")
    assert post.headers["host"] == f"127.0.0.1:{upstream.port}"  # the target's, not the proxy's
    assert get.raw_path == b"/api/items/%2e%2e/items/1"  # not normalised or decoded


def test_a_get_without_a_body_stays_without_one(upstream: Upstream, routes: Routes) -> None:
    upstream.seen.clear()
    with through(upstream, routes, None) as proxy:
        httpx.get(f"{proxy.url}/items")
    assert "content-length" not in upstream.seen[0].headers


def test_only_the_named_operation_is_changed(upstream: Upstream, routes: Routes) -> None:
    mutant = Mutant("m", "getItem", "flip_status", {"status": 404})
    with through(upstream, routes, mutant) as proxy:
        changed = httpx.get(f"{proxy.url}/items/1")
        other = httpx.get(f"{proxy.url}/items")
        unmatched = httpx.get(f"{proxy.url}/nothing-in-the-spec")
    assert changed.status_code == 404
    assert other.status_code == 200
    assert unmatched.status_code == 404  # the target's own answer, passed through
    assert (proxy.stats.reached, proxy.stats.fired) == (1, 1)


def test_a_mutant_that_never_applies_does_not_fire(upstream: Upstream, routes: Routes) -> None:
    mutant = Mutant("m", "getSecure", "remove_auth_check", {"status": 200})
    with through(upstream, routes, mutant) as proxy:
        httpx.get(
            f"{proxy.url}/secure", headers={"x-key": "secret"}
        )  # answered 200: nothing to undo
        httpx.get(f"{proxy.url}/items")
    assert (proxy.stats.reached, proxy.stats.fired) == (1, 0)
    with through(upstream, routes, mutant) as proxy:
        answer = httpx.get(f"{proxy.url}/secure")  # refused with 401: the mutant lets it in
    assert (answer.status_code, answer.json()) == (200, {"ok": True})
    assert proxy.stats.fired == 1


def test_drop_field_through_the_proxy(upstream: Upstream, routes: Routes) -> None:
    mutant = Mutant("m", "getItem", "drop_field", {"field": "name"})
    with through(upstream, routes, mutant) as proxy:
        body = httpx.get(f"{proxy.url}/items/1").json()
    assert "name" not in body and body["id"] == 1


def test_wrong_content_type_and_empty_body_set_the_headers(
    upstream: Upstream, routes: Routes
) -> None:
    with through(upstream, routes, Mutant("m", "getItem", "wrong_content_type", {})) as proxy:
        answer = httpx.get(f"{proxy.url}/items/1")
    assert answer.headers["content-type"] == "text/plain"
    with through(upstream, routes, Mutant("m", "getItem", "empty_body", {})) as proxy:
        answer = httpx.get(f"{proxy.url}/items/1")
    assert (answer.status_code, answer.content, answer.headers["content-length"]) == (200, b"", "0")


def test_redirects_are_not_followed(upstream: Upstream, routes: Routes) -> None:
    with through(upstream, routes, None) as proxy:
        answer = httpx.get(f"{proxy.url}/redirect")
    assert answer.status_code == 302
    assert answer.headers["location"] == "/api/items"


def test_head_keeps_the_length_of_the_body_it_stands_for(
    upstream: Upstream, routes: Routes
) -> None:
    with through(upstream, routes, None) as proxy:
        answer = httpx.head(f"{proxy.url}/big")
    assert answer.status_code == 200
    assert answer.headers["content-length"] == "5000"
    assert answer.content == b""


def test_an_absolute_form_request_goes_to_the_target_only(
    upstream: Upstream, routes: Routes
) -> None:
    upstream.seen.clear()
    with through(upstream, routes, None) as proxy:
        port = int(proxy.url.split(":")[2].split("/")[0])
        with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
            sock.sendall(
                b"GET http://evil.example/api/items HTTP/1.1\r\nHost: evil.example\r\n"
                b"Connection: close\r\n\r\n"
            )
            reply = b""
            while chunk := sock.recv(65536):
                reply += chunk
    assert reply.startswith(b"HTTP/1.1")
    assert [(s.raw_path, s.headers["host"]) for s in upstream.seen] in (
        [(b"/api/items", f"127.0.0.1:{upstream.port}")],
        [],  # or refused outright
    )


def test_the_proxy_listens_on_loopback_only(upstream: Upstream, routes: Routes) -> None:
    with through(upstream, routes, None) as proxy:
        assert proxy._sock is not None
        assert proxy._sock.getsockname()[0] == "127.0.0.1"


def test_an_unreachable_target_is_a_502_and_is_recorded(routes: Routes) -> None:
    with socket.socket() as free:
        free.bind(("127.0.0.1", 0))
        dead = f"http://127.0.0.1:{free.getsockname()[1]}/api"
    with ProxyServer(dead, routes, None) as proxy:
        answer = httpx.get(f"{proxy.url}/items")
    assert answer.status_code == 502
    assert len(proxy.stats.errors) == 1


def test_a_response_over_the_limit_is_refused_and_recorded(
    upstream: Upstream, routes: Routes, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(proxy_module, "MAX_BODY", 1000)
    with through(upstream, routes, None) as proxy:
        answer = httpx.get(f"{proxy.url}/big")
        too_big = httpx.post(f"{proxy.url}/items", content=b"y" * 2000)
    assert answer.status_code == 502
    assert too_big.status_code == 413
    assert len(proxy.stats.errors) == 2


def test_hop_by_hop_headers_are_not_forwarded() -> None:
    headers = [
        (b"Connection", b"keep-alive, X-Private"),
        (b"X-Private", b"1"),
        (b"Keep-Alive", b"timeout=5"),
        (b"Transfer-Encoding", b"chunked"),
        (b"Upgrade", b"h2c"),
        (b"Host", b"proxy"),
        (b"X-Keep", b"yes"),
        (b"Set-Cookie", b"a=1"),
        (b"Set-Cookie", b"b=2"),
    ]
    kept = _forwarded(headers, drop=frozenset({b"host"}))
    assert kept == [(b"X-Keep", b"yes"), (b"Set-Cookie", b"a=1"), (b"Set-Cookie", b"b=2")]


@pytest.mark.parametrize(
    "target",
    ["ftp://x/api", "http://", "http://u:p@host/api", "http://host/api?x=1", "http://host:99999/"],
)
def test_split_target_refuses(target: str) -> None:
    with pytest.raises(MutationError):
        split_target(target)


def test_split_target() -> None:
    assert split_target("https://host:8443/api/v3/") == ("https://host:8443", "/api/v3")
    assert split_target("http://host") == ("http://host", "")


def test_load_plan_validates(tmp_path: Path) -> None:
    good = tmp_path / "plan.json"
    mutant = {"id": "a", "operation_id": "x", "operator": "empty_body", "params": {}}
    good.write_text(json.dumps({"mutants": [mutant]}))
    assert [m.id for m in load_plan(good)] == ["a"]
    for text in ("not json", "[]", json.dumps({"mutants": [mutant, mutant]})):
        bad = tmp_path / "bad.json"
        bad.write_text(text)
        with pytest.raises(MutationError):
            load_plan(bad)
    with pytest.raises(MutationError):
        load_plan(tmp_path / "missing.json")


def test_main_reports_a_bad_plan_in_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    spec = tmp_path / "openapi.yml"
    spec.write_text(SPEC)
    code = main(["--target", "http://127.0.0.1:1/api", "--spec", str(spec), "--mutant", "x"])
    assert code == 2
    assert capsys.readouterr().err.startswith("error: --mutant needs --plan")


def test_a_set_cookie_is_passed_on_but_never_replayed(upstream: Upstream, routes: Routes) -> None:
    upstream.seen.clear()
    with through(upstream, routes, None) as proxy:
        first = httpx.get(f"{proxy.url}/cookie")
        with httpx.Client() as client:  # a client of its own, so only the proxy could replay it
            client.get(f"{proxy.url}/items")
            client.get(f"{proxy.url}/secure")
    assert first.headers["set-cookie"] == "sid=abc"
    assert all("cookie" not in seen.headers for seen in upstream.seen)


def test_non_ascii_header_values_round_trip_as_bytes(upstream: Upstream, routes: Routes) -> None:
    upstream.seen.clear()
    with through(upstream, routes, None) as proxy:
        answer = httpx.get(f"{proxy.url}/raw", headers=[(b"x-name", "caf\u00e9".encode())])
    assert answer.status_code == 200
    assert (b"x-raw", "caf\u00e9".encode()) in answer.headers.raw
    assert upstream.seen[0].headers["x-name"] == "caf\u00e9"
    assert proxy.stats.errors == []


def test_an_operator_that_cannot_apply_is_an_error_not_a_firing(
    upstream: Upstream, routes: Routes
) -> None:
    broken = Mutant("m", "getItem", "flip_status", {})  # built by hand: from_json would refuse it
    with through(upstream, routes, broken) as proxy:
        answer = httpx.get(f"{proxy.url}/items/1")
    assert answer.status_code == 200  # the real answer, not an unrecorded 500
    assert proxy.stats.fired == 0
    assert len(proxy.stats.errors) == 1 and "flip_status" in proxy.stats.errors[0]


def test_deeply_nested_json_is_recorded_and_passed_through(
    upstream: Upstream, routes: Routes
) -> None:
    mutant = Mutant("m", "getItem", "drop_field", {"field": "name"})
    with through(upstream, routes, mutant) as proxy:
        answer = httpx.get(f"{proxy.url}/items/7")
    assert answer.status_code == 200
    assert answer.text.startswith("[[[[")  # the real answer, unchanged
    assert proxy.stats.fired == 0
    assert any("RecursionError" in e for e in proxy.stats.errors)


def test_a_url_httpx_rejects_is_a_recorded_502(upstream: Upstream, routes: Routes) -> None:
    app = ProxyApp(upstream.url, routes, None)
    sent: list[MutableMapping[str, Any]] = []

    async def drive() -> None:
        started = asyncio.Event()
        messages = [{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}]

        async def lifespan_in() -> dict[str, Any]:
            if messages[0]["type"] == "lifespan.shutdown":
                await started.wait()
            return messages.pop(0)

        async def lifespan_out(message: MutableMapping[str, Any]) -> None:
            if message["type"] == "lifespan.startup.complete":
                started.set()

        async def receive() -> dict[str, Any]:
            return {"type": "http.request", "body": b""}

        async def send(message: MutableMapping[str, Any]) -> None:
            sent.append(message)

        task = asyncio.create_task(app({"type": "lifespan"}, lifespan_in, lifespan_out))
        await started.wait()
        scope = {
            "type": "http",
            "method": "GET",
            "path": "/api/items/\x01",
            "raw_path": b"/api/items/\x01",
            "query_string": b"",
            "headers": [],
        }
        await app(scope, receive, send)
        await task

    asyncio.run(drive())
    assert sent[0]["status"] == 502
    assert len(app.stats.errors) == 1 and "InvalidURL" in app.stats.errors[0]


def test_a_passthrough_request_is_answered_unchanged_by_every_mutant(
    upstream: Upstream, routes: Routes
) -> None:
    named = frozenset({("POST", "/api/items")})  # stands for the run's own login request
    for mutant in (
        Mutant("m", "createItem", "server_error", {}),
        Mutant(ALL_500, None, ALL_500, {}),
    ):
        everything = mutant.operator == ALL_500
        with ProxyServer(upstream.url, routes, mutant, named) as proxy:
            login = httpx.post(f"{proxy.url}/items", json={"name": "n"})
            other = httpx.get(f"{proxy.url}/items")
        assert login.status_code == 201  # what the target answered, not the mutant's 500
        assert (other.status_code == 500) == everything
        assert proxy.stats.passed_through == 1
        assert proxy.stats.reached == 0  # not counted as reaching the mutated operation
        assert proxy.stats.fired == (1 if everything else 0)
