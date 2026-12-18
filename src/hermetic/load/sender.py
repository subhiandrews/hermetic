"""Sending the load: the spec's safe reads, in turn, to the target and nowhere else.

Credentials ride as they do in a functional run: no redirect is followed, no proxy is taken from
the environment, and another origin is refused. What is kept of a request is masked with the same
helpers a test's exchanges are.

A token is fetched before the first request and replaced beside the requests, never inside one,
so a login's time and failures are not counted against the service.

Before a run, `preflight` keeps only the operations that answer with success, so load is never
measured on refusals, and a refusal that starts during the run is a change worth reporting.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import math
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from http.cookiejar import CookieJar, DefaultCookiePolicy
from types import TracebackType
from typing import NamedTuple

import httpx

from hermetic.contract.record import Exchange, NoResponse
from hermetic.execute.auth import NO_PROXY, Auth, AuthError
from hermetic.execute.canary import CanaryOperation, no_answer_kind
from hermetic.load.engine import Reply
from hermetic.net import origin_of
from hermetic.redact import (
    MAX_BODY_CHARS,
    Secrets,
    capture_body,
    mask_secrets,
    redact_headers,
    redact_url,
    secret_values,
    url_secrets,
)
from hermetic.trace import HEADER, new_trace_id, traceparent

REQUEST_TIMEOUT = 30.0
LOGIN_CHECK_S = 1.0  # how often a token is looked at for replacing
_LONGEST_WAIT = 60  # times that, between tries of a login that keeps being refused
PREFLIGHT_S = 30.0  # for all the checks together, however many operations there are
PREFLIGHT_AT_ONCE = 10  # so a slow operation does not use up the others' time
POOL_SIZE = 50  # connections in one pool: httpx's cost of a large one grows with its square
_NAMED = 5  # operations named when none can be loaded

_logger = logging.getLogger(__name__)


class LeftOut(NamedTuple):
    """An operation that is not loaded."""

    operation: str  # as the spec writes it: `GET /pets/{id}`
    why: str  # the status, how it got no answer, or that it was not checked


async def _on_a_thread(work: Callable[[], None]) -> None:
    """`work` on a daemon thread. A thread of asyncio's executor would hold up the end of the
    process, so a login that hangs would outlast the run's time box."""
    loop = asyncio.get_running_loop()
    done: asyncio.Future[None] = loop.create_future()

    def finish(error: BaseException | None) -> None:
        if done.done():  # no longer awaited
            return
        if error is None:
            done.set_result(None)
        else:
            done.set_exception(error)

    def run() -> None:
        failure: BaseException | None = None
        try:
            work()
        except BaseException as error:  # handed to whoever awaits
            failure = error
        with contextlib.suppress(RuntimeError):  # the loop has closed
            loop.call_soon_threadsafe(finish, failure)

    threading.Thread(target=run, daemon=True).start()
    await done


class Fetched(NamedTuple):
    """One answer with its body, for a caller that reads what came back (`pages.py`)."""

    reply: Reply
    content: bytes | None  # None: no answer, compressed, or more than was asked to be held
    size: int  # of the body as it was sent, in bytes


async def _read(response: httpx.Response, keep: int) -> tuple[bytes | None, int, bool]:
    """(the body, its size, whether it is plain). It is read to its end, so the time includes it,
    but no more than `keep` bytes are held (None past that) and nothing is decompressed."""
    plain = response.headers.get("content-encoding", "identity").lower() == "identity"
    chunks = response.aiter_bytes() if plain else response.aiter_raw()
    kept = bytearray()
    size = 0
    async for chunk in chunks:
        size += len(chunk)
        if plain and size <= keep:
            kept += chunk
        else:
            kept.clear()
    return (bytes(kept) if plain and size <= keep else None), size, plain


class Sender:
    """An `engine.Send`: each call makes the next request of the mix."""

    def __init__(
        self,
        operations: Sequence[CanaryOperation],
        target: str,
        auth: Auth,
        *,
        max_concurrency: int,
        timeout: float = REQUEST_TIMEOUT,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not operations:
            raise ValueError("there is no operation to send")
        self._operations = list(operations)
        self._turn = itertools.cycle(self._operations)
        self._auth = auth
        self._allowed = origin_of(target)
        self._secrets = Secrets(credentials=set(auth.all_secrets()))
        self._login_checked = float("-inf")
        self._login_wait = 1  # times LOGIN_CHECK_S; doubles with each refusal
        self._refreshing: asyncio.Task[None] | None = None
        self.login_problem: str | None = None  # why a token could not be replaced
        pools = math.ceil(max_concurrency / POOL_SIZE)
        size = math.ceil(max_concurrency / pools)
        # No cookie is kept, as the canary keeps none: one would tie the load to a session or to
        # one instance behind a balancer.
        cookies = CookieJar(DefaultCookiePolicy(allowed_domains=[]))
        self._clients = [
            httpx.AsyncClient(
                base_url=target,
                timeout=timeout,
                follow_redirects=False,
                cookies=cookies,
                mounts=dict.fromkeys(NO_PROXY),
                limits=httpx.Limits(max_connections=size, max_keepalive_connections=size),
                event_hooks={"request": [self._guard]},
                transport=transport,
            )
            for _ in range(pools)
        ]
        self._busy = [0] * pools  # requests waiting in each

    async def __aenter__(self) -> Sender:
        """Log in before anything is timed; `AuthError` when it cannot be done."""
        try:
            await _on_a_thread(self._auth.ensure)
        except BaseException:
            await self._close()
            raise
        self._login_checked = time.monotonic()
        return self

    async def __aexit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        # A login already on its thread cannot be stopped, and nothing waits for it.
        if self._refreshing is not None:
            self._refreshing.cancel()
        await self._close()

    async def _close(self) -> None:
        for client in self._clients:
            await client.aclose()

    async def _guard(self, request: httpx.Request) -> None:
        if origin_of(str(request.url)) != self._allowed:
            raise httpx.UnsupportedProtocol("not the target")

    def _keep_fresh(self) -> None:
        """Start replacing a token about to expire: looked at once a second, one login at a
        time, and no request waits for it. Refusals are tried less and less often, so a
        wrong password does not lock the account."""
        wait = LOGIN_CHECK_S * self._login_wait
        if self._auth.login is None or time.monotonic() - self._login_checked < wait:
            return
        if self._refreshing is None or self._refreshing.done():
            self._refreshing = asyncio.create_task(self._refresh())

    async def _refresh(self) -> None:
        try:
            await _on_a_thread(self._auth.ensure)
            self._login_wait = 1
        except AuthError as error:
            self._login_wait = min(self._login_wait * 2, _LONGEST_WAIT)
            if self.login_problem is None:  # once: it is tried again later
                self.login_problem = str(error)
                _logger.warning("the token could not be replaced: %s", error)
        finally:
            self._login_checked = time.monotonic()  # a refused login waits like a good one

    @property
    def operations(self) -> list[CanaryOperation]:
        """What is being loaded."""
        return list(self._operations)

    async def preflight(self, limit_s: float = PREFLIGHT_S) -> list[LeftOut]:
        """Send each operation once and load only those that answer with success; the others
        are returned. `ValueError` when none does."""
        deadline = asyncio.get_running_loop().time() + limit_s
        gate = asyncio.Semaphore(PREFLIGHT_AT_ONCE)

        async def refusal(operation: CanaryOperation) -> str | None:
            try:
                async with asyncio.timeout_at(deadline), gate:
                    reply = (await self._request(operation)).reply
            except TimeoutError:
                return "not checked in time"
            except Exception as fault:  # an example in the spec that cannot be sent, say
                return f"could not be sent: {type(fault).__name__}"
            if reply.status is not None and 200 <= reply.status < 300:
                return None
            return str(reply.status or reply.no_response)

        reasons = await asyncio.gather(*(refusal(o) for o in self._operations))
        answering: list[CanaryOperation] = []
        left_out: list[LeftOut] = []
        for operation, why in zip(self._operations, reasons, strict=True):
            if why is None:
                answering.append(operation)
            else:
                left_out.append(LeftOut(f"{operation.method} {operation.template}", why))
        if not answering:
            named = ", ".join(f"{o.operation} ({o.why})" for o in left_out[:_NAMED])
            raise ValueError(f"no operation answered with success: {named}")
        self._operations = answering
        self._turn = itertools.cycle(answering)
        return left_out

    async def __call__(self) -> Reply:
        return (await self._request(next(self._turn))).reply

    async def fetch(self, operation: CanaryOperation, *, keep: int) -> Fetched:
        """Send `operation` as it is given and hand back its body too, up to `keep` bytes."""
        return await self._request(operation, keep)

    async def _request(self, operation: CanaryOperation, keep: int = MAX_BODY_CHARS) -> Fetched:
        self._keep_fresh()
        trace_id = new_trace_id()
        headers = httpx.Headers(operation.headers)
        headers.update(
            {
                **self._auth.request_headers(),
                "Accept-Encoding": "identity",
                HEADER: traceparent(trace_id),
            }
        )
        slot = min(range(len(self._clients)), key=self._busy.__getitem__)
        client = self._clients[slot]
        request = client.build_request(
            operation.method,
            operation.path,
            params={**operation.query, **self._auth.params},
            headers=headers,
            content=operation.body,
        )
        self._secrets.update(Secrets(credentials=set(operation.secrets)))  # masked from now on
        response: httpx.Response | None = None
        content: bytes | None = None
        size, plain = 0, True
        no_response: NoResponse | None = None
        sent_at = datetime.now(UTC).isoformat()
        started = time.perf_counter()
        self._busy[slot] += 1
        try:
            answer = await client.send(request, stream=True)
            try:
                content, size, plain = await _read(answer, max(keep, MAX_BODY_CHARS))
            finally:
                await answer.aclose()
            response = answer
        except httpx.TransportError as error:  # a body cut off is no answer either
            kind = no_answer_kind(error)
            no_response = "other" if kind == "login" else kind  # a login is not a request
        finally:
            self._busy[slot] -= 1
        duration_ms = (time.perf_counter() - started) * 1000

        omitted: str | None = None
        if not plain:
            omitted = f"<{size} bytes of compressed data, not kept>"
        elif size > MAX_BODY_CHARS:  # a part of a body cannot be masked by its fields
            omitted = f"<{size} bytes, too large to keep>"
        small = content if content is not None and omitted is None else b""

        def exchange() -> Exchange:
            body = omitted
            if response is not None and body is None:
                body = capture_body(small, self._learn()).text
            sent = capture_body(operation.body or b"", self._learn())
            return self._exchange(
                request, response, body, no_response, duration_ms, sent_at, sent.text
            )

        status = None if response is None else response.status_code
        held = content if size <= keep else None
        return Fetched(Reply(status, no_response, trace_id, exchange), held, size)

    def _learn(self) -> Secrets:
        """The values to hide, with every token received by now."""
        self._secrets.update(Secrets(credentials=set(self._auth.all_secrets())))
        return self._secrets

    def _exchange(
        self,
        request: httpx.Request,
        response: httpx.Response | None,
        body: str | None,
        no_response: NoResponse | None,
        duration_ms: float,
        sent_at: str,
        request_body: str | None = None,
    ) -> Exchange:
        url = str(request.url)
        self._learn()
        self._secrets.update(secret_values(request.headers) | url_secrets(url))
        if response is not None:
            self._secrets.update(secret_values(response.headers))
        return Exchange(
            method=request.method,
            url=mask_secrets(redact_url(url), self._secrets),
            request_headers=self._headers(request.headers),
            request_body=request_body,
            status_code=None if response is None else response.status_code,
            response_headers={} if response is None else self._headers(response.headers),
            response_body=body,
            duration_ms=duration_ms,
            no_response=no_response,
            sent_at=sent_at,
        )

    def _headers(self, headers: httpx.Headers) -> dict[str, str]:
        return {
            name: mask_secrets(value, self._secrets)
            for name, value in redact_headers(headers).items()
        }

    def remask(self, exchange: Exchange) -> Exchange:
        """The exchange masked again with every credential seen since it was built."""
        known = self._learn()
        return exchange.model_copy(
            update={
                "url": mask_secrets(exchange.url, known),
                "request_headers": {
                    k: mask_secrets(v, known) for k, v in exchange.request_headers.items()
                },
                "response_headers": {
                    k: mask_secrets(v, known) for k, v in exchange.response_headers.items()
                },
                "response_body": None
                if exchange.response_body is None
                else mask_secrets(exchange.response_body, known),
                "request_body": None
                if exchange.request_body is None
                else mask_secrets(exchange.request_body, known),
            }
        )
