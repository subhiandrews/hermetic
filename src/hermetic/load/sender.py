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
import threading
import time
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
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
PREFLIGHT_S = 30.0  # for all the checks together, however many operations there are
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


async def _read(response: httpx.Response) -> tuple[bytes, str | None]:
    """(the body, None), or (nothing, why it is not kept). It is read to its end, so the time
    includes it, but no more than the cap is held and nothing is decompressed."""
    plain = response.headers.get("content-encoding", "identity").lower() == "identity"
    chunks = response.aiter_bytes() if plain else response.aiter_raw()
    kept = bytearray()
    size = 0
    async for chunk in chunks:
        size += len(chunk)
        if plain and size <= MAX_BODY_CHARS:
            kept += chunk
    if not plain:
        return b"", f"<{size} bytes of compressed data, not kept>"
    if size > MAX_BODY_CHARS:  # a part of a body cannot be masked by its fields
        return b"", f"<{size} bytes, too large to keep>"
    return bytes(kept), None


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
        self._refreshing: asyncio.Task[None] | None = None
        self.login_problem: str | None = None  # why a token could not be replaced
        self._client = httpx.AsyncClient(
            base_url=target,
            timeout=timeout,
            follow_redirects=False,
            mounts=dict.fromkeys(NO_PROXY),
            limits=httpx.Limits(
                max_connections=max_concurrency, max_keepalive_connections=max_concurrency
            ),
            event_hooks={"request": [self._guard]},
            transport=transport,
        )

    async def __aenter__(self) -> Sender:
        """Log in before anything is timed; `AuthError` when it cannot be done."""
        try:
            await _on_a_thread(self._auth.ensure)
        except BaseException:
            await self._client.aclose()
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
        await self._client.aclose()

    async def _guard(self, request: httpx.Request) -> None:
        if origin_of(str(request.url)) != self._allowed:
            raise httpx.UnsupportedProtocol("not the target")

    def _keep_fresh(self) -> None:
        """Start replacing a token about to expire: looked at once a second, one login at a
        time, and no request waits for it."""
        if self._auth.login is None or time.monotonic() - self._login_checked < LOGIN_CHECK_S:
            return
        if self._refreshing is None or self._refreshing.done():
            self._refreshing = asyncio.create_task(self._refresh())

    async def _refresh(self) -> None:
        try:
            await _on_a_thread(self._auth.ensure)
        except AuthError as error:
            if self.login_problem is None:  # once: it is tried again every second
                self.login_problem = str(error)
                _logger.warning("the token could not be replaced: %s", error)
        finally:
            self._login_checked = time.monotonic()  # a refused login waits like a good one

    async def preflight(self, limit_s: float = PREFLIGHT_S) -> list[LeftOut]:
        """Send each operation once and load only those that answer with success; the others
        are returned. `ValueError` when none does."""
        answering: list[CanaryOperation] = []
        left_out: list[LeftOut] = []
        deadline = asyncio.get_running_loop().time() + limit_s
        for operation in self._operations:
            name = f"{operation.method} {operation.template}"
            try:
                async with asyncio.timeout_at(deadline):
                    reply = await self._request(operation)
            except TimeoutError:
                left_out.append(LeftOut(name, "not checked in time"))
                continue
            if reply.status is not None and 200 <= reply.status < 300:
                answering.append(operation)
            else:
                left_out.append(LeftOut(name, str(reply.status or reply.no_response)))
        if not answering:
            named = ", ".join(f"{o.operation} ({o.why})" for o in left_out[:_NAMED])
            raise ValueError(f"no operation answered with success: {named}")
        self._operations = answering
        self._turn = itertools.cycle(answering)
        return left_out

    async def __call__(self) -> Reply:
        return await self._request(next(self._turn))

    async def _request(self, operation: CanaryOperation) -> Reply:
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
        request = self._client.build_request(
            operation.method,
            operation.path,
            params={**operation.query, **self._auth.params},
            headers=headers,
        )
        response: httpx.Response | None = None
        content, omitted = b"", None
        no_response: NoResponse | None = None
        sent_at = datetime.now(UTC).isoformat()
        started = time.perf_counter()
        try:
            answer = await self._client.send(request, stream=True)
            try:
                content, omitted = await _read(answer)
            finally:
                await answer.aclose()
            response = answer
        except httpx.TransportError as error:  # a body cut off is no answer either
            kind = no_answer_kind(error)
            no_response = "other" if kind == "login" else kind  # a login is not a request
        duration_ms = (time.perf_counter() - started) * 1000

        def exchange() -> Exchange:
            body = omitted
            if response is not None and body is None:
                body = capture_body(content, self._learn()).text
            return self._exchange(request, response, body, no_response, duration_ms, sent_at)

        status = None if response is None else response.status_code
        return Reply(status, no_response, trace_id, exchange)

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
            request_body=None,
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
            }
        )
