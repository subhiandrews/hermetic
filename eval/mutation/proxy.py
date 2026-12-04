"""A reverse proxy that forwards every request unchanged to one target and may change one
operation's response.

The proxy is for the suite under evaluation: it listens on 127.0.0.1 only, and it sends a request
to the configured target and nowhere else, whatever the request line or the `Host` header says
(the upstream URL is the target's origin plus the request's path and query). It never changes a
request: method, path, query, headers and body go on as they came, except the hop-by-hop headers
and `Host`, which a proxy has to own. Redirects are not followed; the answer is passed on with its
status, headers (hop-by-hop ones dropped) and body.

A request named in `passthrough` (a method and a full path, such as the run's own login request) is
forwarded and answered unchanged by every mutant, and is not counted as reaching an operation: the
run's credentials are not part of what the suite is tested for.

At most one mutant is active per proxy. The response of an operation the active mutant names (or
every response, for `all_500`) is changed by the mutant's operator when the operator can change it.
`Stats.fired` counts the responses changed; a mutant with none was not exercised.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import http.cookiejar
import json
import socket
import sys
import threading
import time
from collections.abc import Awaitable, Callable, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path
from types import TracebackType
from typing import Any
from urllib.parse import urlsplit

import httpx

from eval.mutation.operators import OPERATORS, Mutant, MutationError, Observed, Replacement
from hermetic.ingest import IngestError, ingest
from hermetic.routes import Routes
from hermetic.text import printable

Scope = MutableMapping[str, Any]
Receive = Callable[[], Awaitable[MutableMapping[str, Any]]]
Send = Callable[[MutableMapping[str, Any]], Awaitable[None]]

MAX_BODY = (
    16 * 1024 * 1024
)  # a request or a response past this is refused (see eval/README.md, Limits)
Headers = list[tuple[bytes, bytes]]  # kept as bytes end to end, so none is re-encoded
_HOP_BY_HOP = frozenset(
    {
        b"connection",
        b"keep-alive",
        b"proxy-authenticate",
        b"proxy-authorization",
        b"proxy-connection",
        b"te",
        b"trailer",
        b"transfer-encoding",
        b"upgrade",
    }
)
_NO_BODY = frozenset({204, 304})


@dataclass
class Stats:
    requests: int = 0
    reached: int = 0  # requests that matched the operation the mutant names
    fired: int = 0  # responses the mutant changed
    passed_through: int = 0  # requests answered unchanged because they were named in `passthrough`
    errors: list[str] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        return {
            "requests": self.requests,
            "reached": self.reached,
            "fired": self.fired,
            "passed_through": self.passed_through,
            "errors": self.errors,
        }


class _TooLarge(Exception):
    pass


def split_target(target: str) -> tuple[str, str]:
    """The origin and the base path of a target URL, or a MutationError saying what is wrong."""
    try:
        parts = urlsplit(target)
        parts.port  # noqa: B018  (raises ValueError on a bad port)
    except ValueError as exc:
        raise MutationError(f"invalid --target: {printable(str(exc))}") from exc
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise MutationError("--target must be an http:// or https:// URL with a host")
    if parts.username is not None or parts.password is not None:
        raise MutationError("--target must not carry credentials: give them with --auth")
    if parts.query or parts.fragment:
        raise MutationError("--target must not have a query or a fragment")
    return f"{parts.scheme}://{parts.netloc}", parts.path.rstrip("/")


def _forwarded(headers: Headers, *, drop: frozenset[bytes]) -> Headers:
    named = {
        token.strip().lower()
        for name, value in headers
        if name.lower() == b"connection"
        for token in value.split(b",")
    }
    skip = _HOP_BY_HOP | named | drop
    return [(name, value) for name, value in headers if name.lower() not in skip]


class ProxyApp:
    """The ASGI application. It runs in one event loop, so its `stats` need no lock."""

    def __init__(
        self,
        target: str,
        routes: Routes,
        mutant: Mutant | None,
        passthrough: frozenset[tuple[str, str]] = frozenset(),
    ) -> None:
        self._origin, _ = split_target(target)
        self._routes = routes
        self._mutant = mutant
        self._passthrough = passthrough
        self.stats = Stats()
        self._client: httpx.AsyncClient | None = None

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
        elif scope["type"] == "http":
            await self._http(scope, receive, send)
        # Nothing else (websockets) is served: the server closes it.

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        while True:
            message = await receive()
            if message["type"] == "lifespan.startup":
                # No redirects, no proxies from the environment, and a cookie jar whose policy
                # allows no domain: it stores nothing, so one caller's session is never replayed
                # on another's request.
                self._client = httpx.AsyncClient(
                    follow_redirects=False, trust_env=False, timeout=60.0
                )
                self._client.cookies.jar.set_policy(
                    http.cookiejar.DefaultCookiePolicy(allowed_domains=[])
                )
                await send({"type": "lifespan.startup.complete"})
            else:
                if self._client is not None:
                    await self._client.aclose()
                await send({"type": "lifespan.shutdown.complete"})
                return

    async def _http(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.stats.requests += 1
        raw_path = (scope.get("raw_path") or scope["path"].encode()).decode("latin-1")
        if not raw_path.startswith("/"):  # an absolute-form target is not served
            await self._reply(send, 400, b"bad request target", head=False)
            return
        head = scope["method"] == "HEAD"
        try:
            body = await self._read_body(receive)
        except _TooLarge:
            self.stats.errors.append("request body over the proxy's limit")
            await self._reply(send, 413, b"request body too large", head=head)
            return
        headers: Headers = [(bytes(k), bytes(v)) for k, v in scope["headers"]]
        had_body = any(
            name.lower() in (b"content-length", b"transfer-encoding") for name, _ in headers
        )
        query = scope.get("query_string", b"").decode("latin-1")
        url = self._origin + raw_path + (f"?{query}" if query else "")
        try:
            upstream = await self._forward(
                scope["method"],
                url,
                _forwarded(headers, drop=frozenset({b"host", b"content-length"})),
                body if had_body else None,
            )
        except _TooLarge:
            self.stats.errors.append("response body over the proxy's limit")
            await self._reply(send, 502, b"response body too large", head=head)
            return
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:  # unreachable, bad URL
            self.stats.errors.append(f"{type(exc).__name__}: {printable(str(exc))[:200]}")
            await self._reply(send, 502, b"target unreachable", head=head)
            return
        status, upstream_headers, content = upstream
        if (scope["method"], raw_path) in self._passthrough:
            self.stats.passed_through += 1
            await self._emit(send, status, upstream_headers, content, None, head=head)
            return
        operation = self._routes.operation_for(scope["method"], scope["path"])
        if (
            self._mutant is not None
            and operation is not None
            and operation.operation_id == self._mutant.operation_id
        ):
            self.stats.reached += 1
        replacement = self._mutate(operation, status, upstream_headers, content)
        await self._emit(send, status, upstream_headers, content, replacement, head=head)

    def _mutate(
        self,
        operation: Any,
        status: int,
        headers: Headers,
        content: bytes,
    ) -> Replacement | None:
        mutant = self._mutant
        if mutant is None:
            return None
        if mutant.operation_id is not None and (
            operation is None or operation.operation_id != mutant.operation_id
        ):
            return None
        content_type = next(
            (v.decode("latin-1") for k, v in headers if k.lower() == b"content-type"), ""
        )
        seen = Observed(status, content_type, content)
        operator = OPERATORS[mutant.operator]
        try:
            if not operator.applicable(operation, seen, mutant.params):
                return None
            replacement = operator.apply(operation, seen, mutant.params)
        except Exception as exc:  # recorded: the run is then reported as errored
            # RecursionError (deeply nested JSON) is one of these; the real answer goes through.
            self.stats.errors.append(
                f"mutant {mutant.operator} failed to apply: {type(exc).__name__}"
            )
            return None
        self.stats.fired += 1
        return replacement

    @staticmethod
    async def _read_body(receive: Receive) -> bytes:
        chunks: list[bytes] = []
        size = 0
        while True:
            message = await receive()
            if message["type"] != "http.request":  # the client went away
                return b"".join(chunks)
            chunk: bytes = message.get("body", b"")
            size += len(chunk)
            if size > MAX_BODY:
                raise _TooLarge
            chunks.append(chunk)
            if not message.get("more_body", False):
                return b"".join(chunks)

    async def _forward(
        self, method: str, url: str, headers: Headers, body: bytes | None
    ) -> tuple[int, Headers, bytes]:
        assert self._client is not None
        request = self._client.build_request(method, url, headers=headers, content=body)
        response = await self._client.send(request, stream=True)
        try:
            chunks: list[bytes] = []
            size = 0
            async for chunk in response.aiter_bytes():
                size += len(chunk)
                if size > MAX_BODY:
                    raise _TooLarge
                chunks.append(chunk)
        finally:
            await response.aclose()
        return response.status_code, list(response.headers.raw), b"".join(chunks)

    @staticmethod
    async def _reply(send: Send, status: int, text: bytes, *, head: bool) -> None:
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/plain"),
                    (b"content-length", str(len(text)).encode()),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b"" if head else text})

    @staticmethod
    async def _emit(
        send: Send,
        status: int,
        headers: Headers,
        content: bytes,
        replacement: Replacement | None,
        *,
        head: bool,
    ) -> None:
        # The body arrives decoded, so its encoding and length are no longer the upstream's.
        out = [
            (n, v)
            for n, v in _forwarded(headers, drop=frozenset({b"content-encoding"}))
            if n.lower() != b"content-length"
        ]
        upstream_length = next((v for n, v in headers if n.lower() == b"content-length"), None)
        if replacement is not None:
            status, content = replacement.status, replacement.body
            if replacement.content_type is not None:
                out = [(n, v) for n, v in out if n.lower() != b"content-type"]
                if replacement.content_type:
                    out.append((b"content-type", replacement.content_type.encode("latin-1")))
        bodiless = status in _NO_BODY or status < 200
        if bodiless:
            content = b""
        if head and replacement is None and upstream_length is not None:
            length: bytes | None = upstream_length  # a HEAD answer states the length of the body
        elif bodiless:
            length = None
        else:
            length = str(len(content)).encode()
        if length is not None:
            out.append((b"content-length", length))
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [(n.lower(), v) for n, v in out],
            }
        )
        await send({"type": "http.response.body", "body": b"" if head else content})


class ProxyServer:
    """A proxy listening on a free port of 127.0.0.1, for the length of a `with` block."""

    def __init__(
        self,
        target: str,
        routes: Routes,
        mutant: Mutant | None,
        passthrough: frozenset[tuple[str, str]] = frozenset(),
    ) -> None:
        _, self._base_path = split_target(target)
        self.app = ProxyApp(target, routes, mutant, passthrough)
        self._sock: socket.socket | None = None
        self._server: Any = None
        self._thread: threading.Thread | None = None

    @property
    def stats(self) -> Stats:
        return self.app.stats

    @property
    def url(self) -> str:
        assert self._sock is not None
        return f"http://127.0.0.1:{self._sock.getsockname()[1]}{self._base_path}"

    def __enter__(self) -> ProxyServer:
        try:
            import uvicorn
        except ImportError as exc:  # uvicorn comes with the dashboard extra
            raise MutationError("the proxy needs uvicorn: run `uv sync --all-extras`") from exc
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.bind(("127.0.0.1", 0))
            sock.listen(128)
        except OSError:
            sock.close()
            raise
        self._sock = sock
        config = uvicorn.Config(
            self.app,
            log_level="warning",
            access_log=False,
            lifespan="on",
            http="h11",
            ws="none",
            server_header=False,
            timeout_keep_alive=5,
        )
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(
            target=self._server.run, kwargs={"sockets": [sock]}, daemon=True
        )
        self._thread.start()
        deadline = time.monotonic() + 15
        while not self._server.started:
            if not self._thread.is_alive() or time.monotonic() > deadline:
                self.__exit__(None, None, None)
                raise MutationError("the proxy did not start")
            time.sleep(0.01)
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._server is not None:
            self._server.should_exit = True
        if self._thread is not None:
            self._thread.join(timeout=15)
        if self._sock is not None:
            self._sock.close()


def load_plan(path: Path) -> list[Mutant]:
    """The mutants of a plan file (a result file of `eval.mutation.run` has the same shape)."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise MutationError(f"cannot read the plan {printable(str(path))}: {exc}") from exc
    items = raw.get("mutants") if isinstance(raw, dict) else None
    if not isinstance(items, list):
        raise MutationError("the plan must be a JSON object with a `mutants` list")
    mutants = [Mutant.from_json(item) for item in items]
    ids = [m.id for m in mutants]
    if len(set(ids)) != len(ids):
        raise MutationError("the plan has two mutants with the same id")
    return mutants


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m eval.mutation.proxy",
        description="Serve a mutating proxy for one mutant until interrupted; print its stats.",
    )
    parser.add_argument("--target", required=True)
    parser.add_argument("--spec", type=Path, required=True)
    parser.add_argument("--plan", type=Path, help="a plan file; without --mutant, no mutation")
    parser.add_argument("--mutant", help="the id of the mutant in --plan to activate")
    args = parser.parse_args(argv)
    try:
        mutant = None
        if args.mutant is not None:
            if args.plan is None:
                raise MutationError("--mutant needs --plan")
            by_id = {m.id: m for m in load_plan(args.plan)}
            if args.mutant not in by_id:
                raise MutationError(f"no mutant {printable(args.mutant)!r} in the plan")
            mutant = by_id[args.mutant]
        try:
            model = ingest(args.spec)
        except IngestError as exc:
            raise MutationError(f"cannot read the spec: {exc}") from exc
        with ProxyServer(args.target, Routes(model, args.target), mutant) as proxy:
            print(proxy.url, flush=True)
            with contextlib.suppress(KeyboardInterrupt):
                asyncio.run(_forever())
            print(json.dumps(proxy.stats.to_json(), sort_keys=True))
    except MutationError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    return 0


async def _forever() -> None:
    await asyncio.Event().wait()


if __name__ == "__main__":
    sys.exit(main())
