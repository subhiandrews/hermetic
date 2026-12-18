"""Pytest plugin that runs a suite against a target and records what happened."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Generator, Iterator, Sequence
from datetime import UTC, datetime
from typing import Any, cast
from urllib.parse import urlsplit

import httpx
import pytest

from hermetic.contract.record import CanaryProbeReport, Exchange, NoResponse, TestResult, TestStatus
from hermetic.execute.auth import NO_PROXY, Auth, AuthError
from hermetic.execute.canary import (
    CanaryOperation,
    CanaryProbe,
    CanaryWatch,
    ProbeBudget,
    unavailable,
)
from hermetic.execute.mocks import Declared, MockControl, Mocks
from hermetic.identity import DEFAULT_IDENTITY
from hermetic.net import origin_of
from hermetic.redact import (
    MAX_BODY_CHARS,
    SECRETS_MARK,
    MaskWith,
    Secrets,
    capture_body,
    mask_prose,
    mask_secrets,
    mask_test_id,
    redact_body,
    redact_headers,
    redact_url,
    secret_values,
    url_secrets,
)
from hermetic.report.curl import build_curl
from hermetic.security.response import ResponseCheck
from hermetic.trace import new_trace_id, send_trace

MAX_MESSAGE_CHARS = 4000

_logger = logging.getLogger(__name__)
FAULT_REPORT = "the canary report could not be made (an error of its own)"


ANONYMOUS_MARK = "hermetic_anonymous"


def _mark_anonymous(request: httpx.Request) -> None:
    """Tag a request of the anonymous client, so its exchange says no credential was meant."""
    request.extensions[ANONYMOUS_MARK] = True


IDENTITY_MARK = "hermetic_identity"


def _mark_identity(name: str) -> Callable[[httpx.Request], None]:
    """A hook that tags a request with the identity that sends it, for its exchange."""

    def mark(request: httpx.Request) -> None:
        request.extensions[IDENTITY_MARK] = name

    return mark


class OriginError(Exception):
    """A test tried to reach a host other than the target. Tests may only call the target."""


class _Tee(httpx.SyncByteStream):
    """A response stream that keeps a copy of what its reader takes, up to `MAX_BODY_CHARS`.

    When the stream is closed, `done` gets the body if the reader took all of it and it fitted,
    and None otherwise: a body cut short or past the bound is not kept, because a cut-off JSON
    body could not be parsed to mask its secret fields. Past the bound the copy stops, and the
    reader goes on reading as it would have.
    """

    def __init__(self, inner: httpx.SyncByteStream, done: Callable[[bytes | None], None]) -> None:
        self._inner = inner
        self._done: Callable[[bytes | None], None] | None = done
        self._copy = bytearray()
        self._over = False
        self._ended = False

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self._inner:
            if not self._over:
                self._copy += chunk
                if len(self._copy) > MAX_BODY_CHARS:
                    self._over = True
                    self._copy = bytearray()
            yield chunk
        self._ended = True

    def close(self) -> None:
        try:
            self._inner.close()
        finally:
            done, self._done = self._done, None  # httpx may close a stream more than once
            if done is not None:
                done(bytes(self._copy) if self._ended and not self._over else None)


class _Recording:
    """Collects exchanges for the test that is running and enforces the origin allowlist."""

    def __init__(
        self,
        allowed: set[tuple[str, str, int]],
        secrets: frozenset[str] = frozenset(),
        responses: ResponseCheck | None = None,
    ) -> None:
        self.allowed = allowed
        self._responses = responses
        self.exchanges: list[Exchange] = []
        # One per test, shared by all its clients: its requests are one trace (see `trace.py`).
        self.trace_id = new_trace_id()
        self._lock = threading.Lock()  # a test may share the client across threads
        # Raw credential values seen, to mask failure text. The run's own credentials are known
        # before the first request, so a header the redactor does not recognise by name is masked.
        self.secrets = Secrets(credentials=set(secrets))

    def on_request(self, request: httpx.Request) -> None:
        if origin_of(str(request.url)) not in self.allowed:
            raise OriginError(
                f"refusing {request.method} {redact_url(str(request.url))}: "
                "tests may only call the target"
            )
        try:
            body: bytes | None = request.content
        except httpx.RequestNotRead:
            body = None
        self._learn(secret_values(request.headers) | url_secrets(str(request.url)))
        made = request.extensions.get(SECRETS_MARK, ())  # a generated check's own secrets
        self._learn(Secrets(credentials={value for value in made if isinstance(value, str)}))
        request.extensions["hermetic_started"] = time.perf_counter()
        known = self.known()
        captured = capture_body(body or b"", known)
        self._learn(known)  # includes what capture_body found in this body
        exchange = Exchange(
            method=request.method,
            url=mask_secrets(redact_url(str(request.url)), known),
            request_headers=self._headers(request.headers),
            request_body=captured.text,
            request_body_complete=captured.complete,
            anonymous=bool(request.extensions.get(ANONYMOUS_MARK)),
            identity=request.extensions.get(IDENTITY_MARK),
            status_code=None,
            response_headers={},
            response_body=None,
            duration_ms=0.0,
            sent_at=datetime.now(UTC).isoformat(),
        )
        with self._lock:
            # The response hook finds its exchange through the request, not by position.
            request.extensions["hermetic_index"] = len(self.exchanges)
            self.exchanges.append(exchange)

    def on_no_response(self, request: httpx.Request, error: httpx.TransportError) -> None:
        """Note on a request's exchange why it got no response, and how long that took.

        The kind is what tells a crash (`dropped`) and a service that is down (`unreachable`)
        from one that is slow (`timeout`). The error's own text is not kept: pytest's failure
        text has it.
        """
        index = request.extensions.get("hermetic_index")
        if index is None:  # refused before it was recorded, so there is nothing to note it on
            return
        kind: NoResponse = "other"
        if isinstance(error, httpx.TimeoutException):
            kind = "timeout"
        elif isinstance(error, httpx.ConnectError):
            kind = "unreachable"
        elif isinstance(error, httpx.RemoteProtocolError | httpx.NetworkError):
            kind = "dropped"
        elapsed = (time.perf_counter() - request.extensions["hermetic_started"]) * 1000
        with self._lock:
            # A connection cut while a body was being read fails the request too, but a
            # status had arrived: the target answered, so that is not a missing response.
            if self.exchanges[index].status_code is None:
                self.exchanges[index] = self.exchanges[index].model_copy(
                    update={"no_response": kind, "duration_ms": elapsed}
                )

    def _learn(self, values: Secrets) -> None:
        with self._lock:
            self.secrets.update(values)

    def learn(self, values: frozenset[str]) -> None:
        """Add credentials the run has gained since this recording was made."""
        self._learn(Secrets(credentials=set(values)))

    def known(self) -> Secrets:
        """A snapshot: another thread may add secrets while this one is masking."""
        with self._lock:
            return self.secrets.copy()

    def final_exchanges(self) -> list[Exchange]:
        """The exchanges re-masked with every credential the test eventually saw.

        A credential learned late (a token read from one response, sent in the next request)
        was unknown when the earlier exchanges were recorded.
        """
        known = self.known()
        return [
            e.model_copy(
                update={
                    "url": mask_secrets(e.url, known),
                    "request_headers": {
                        k: mask_secrets(v, known) for k, v in e.request_headers.items()
                    },
                    "request_body": None
                    if e.request_body is None
                    else mask_secrets(e.request_body, known),
                    "response_headers": {
                        k: mask_secrets(v, known) for k, v in e.response_headers.items()
                    },
                    "response_body": None
                    if e.response_body is None
                    else mask_secrets(e.response_body, known),
                }
            )
            for e in self.exchanges
        ]

    def _headers(self, headers: httpx.Headers) -> dict[str, str]:
        """Headers for storage: sensitive ones masked, then any credential already seen."""
        known = self.known()
        return {name: mask_secrets(value, known) for name, value in redact_headers(headers).items()}

    def on_response(self, response: httpx.Response) -> None:
        self._learn(secret_values(response.headers))
        # Read here only a body that is announced and small: reading here would otherwise make
        # client.stream() block on an endless or huge response.
        # A compressed body is skipped: reading decodes it, so its size is not bounded.
        length = response.headers.get("content-length")
        encoding = response.headers.get("content-encoding", "identity").lower()
        body = None
        content: bytes | None = None
        tee = False
        if encoding == "identity" and length is None:
            # No length (chunked, or read to the close): copy the body as the reader takes it
            # rather than read it here. httpx reads it right after this hook for a plain
            # request; a client.stream() caller reads what it wants. Hermetic never reads more
            # than the test does, so nothing blocks, and only a body that ended within the
            # bound is kept (see `_Tee`).
            tee = True
        elif (
            length is not None
            and length.isascii()
            and length.isdigit()
            and int(length) <= MAX_BODY_CHARS
            and encoding == "identity"
        ):
            content = response.read()
            known = self.known()
            body = redact_body(content, known)
            self._learn(known)
        started = response.request.extensions["hermetic_started"]
        index = response.request.extensions["hermetic_index"]
        update = {
            "status_code": response.status_code,
            "response_headers": self._headers(response.headers),
            "response_body": body,
            "duration_ms": (time.perf_counter() - started) * 1000,
        }
        with self._lock:  # the body of a streamed response may be recorded from another thread
            self.exchanges[index] = self.exchanges[index].model_copy(update=update)
        # A teed body is checked once its stream closes; registering the operation now means a
        # stream the test never closes still leaves it reported (skipped), not unmentioned.
        self._check(response, content, pending=tee)
        if tee:
            inner = cast(httpx.SyncByteStream, response.stream)  # the client here is sync
            response.stream = _Tee(inner, lambda raw: self._on_body(response, raw))

    def _on_body(self, response: httpx.Response, content: bytes | None) -> None:
        """Record a body `_Tee` copied, once its stream is closed; None if none was kept.

        A body read to its end is timed again here, so its duration covers the read as it does
        for a body with a Content-Length (read inside the hook). One cut short keeps the hook's
        time: its stream may be closed long after, when the test is done with it.
        """
        if content is None:  # nothing kept: a response that could not be read
            self._check(response, None, registered=True)
            return
        known = self.known()
        update = {
            "response_body": redact_body(content, known),
            "duration_ms": (time.perf_counter() - response.request.extensions["hermetic_started"])
            * 1000,
        }
        self._learn(known)
        index = response.request.extensions["hermetic_index"]
        with self._lock:
            self.exchanges[index] = self.exchanges[index].model_copy(update=update)
        self._check(response, content, registered=True)

    def _check(
        self,
        response: httpx.Response,
        content: bytes | None,
        *,
        pending: bool = False,
        registered: bool = False,
    ) -> None:
        """Hand a response to the field check, which reads the body before it is redacted.

        A `pending` one (a body still to come) is only registered; once its stream closes it is
        observed, `registered`, with what was read of it. So each response counts once.
        """
        if self._responses is None:
            return
        request = response.request
        operation = self._responses.wants(
            request.method, urlsplit(str(request.url)).path, response.status_code
        )
        if operation is not None and pending:
            self._responses.register(operation)
        elif operation is not None:
            content_type = response.headers.get("content-type", "")
            self._responses.observe(
                operation, response.status_code, content_type, content, registered=registered
            )


class _Client(httpx.Client):
    """An httpx client that tells the recording when a request got no response.

    httpx has hooks for a request and for a response, but none for the request that never got
    one, and that is the one a crash leaves behind.
    """

    def __init__(self, recording: _Recording, **options: Any) -> None:
        super().__init__(**options)
        self._recording = recording

    def send(self, request: httpx.Request, **options: Any) -> httpx.Response:
        try:
            return super().send(request, **options)
        except httpx.TransportError as error:
            self._recording.on_no_response(request, error)
            raise


class HermeticPlugin:
    """Gives tests an `hermetic_client` fixture and turns pytest reports into TestResults."""

    def __init__(
        self,
        target: str,
        *,
        timeout: float,
        mocks: dict[str, str] | None = None,
        auth: Auth | None = None,
        responses: ResponseCheck | None = None,
        canary: Sequence[CanaryOperation] = (),
        canary_sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._responses = responses
        self._canary = list(canary)
        self._canary_sleep = canary_sleep
        self._watches: list[CanaryWatch] = []
        self._canary_began = False
        self._canary_fault: str | None = None
        self._target = target
        self._timeout = timeout
        self._mocks = mocks or {}
        self._auth = auth or Auth({}, {}, frozenset(), ())
        self._listings: dict[str, Declared] = {}  # what each mock declares, read once per run
        self._unreset: set[str] = set()  # mocks a test switched and that could not be reset
        # Only the target: the mocks are switched by this plugin (see `hermetic_mocks`), never
        # called by a test.
        self._allowed = {origin_of(target)}
        self._recordings: dict[str, _Recording] = {}
        self._operations: dict[str, str] = {}
        self._cases: dict[str, str] = {}  # nodeid -> its position in its parametrization
        self._warnings: dict[str, list[str]] = {}  # nodeid -> what `hermetic_warn` was told
        self._collected: set[str] = set()  # every nodeid collected
        self._taken: set[str] = set()  # the masked ids given so far
        self._durations: dict[str, float] = {}
        self._started: dict[str, float] = {}  # nodeid -> when its first phase began
        self._finished: dict[str, float] = {}  # nodeid -> when its latest phase ended
        self.results: list[TestResult] = []
        self._position: dict[str, int] = {}  # nodeid -> index in results
        self.collection_failed = False

    def pytest_configure(self, config: pytest.Config) -> None:
        config.addinivalue_line(
            "markers", "operation(operation_id): the OpenAPI operationId this test exercises"
        )
        config.addinivalue_line("markers", "hermetic_last: run after the unmarked tests")

    def _client(
        self,
        request: pytest.FixtureRequest,
        auth: Auth,
        *,
        anonymous: bool = False,
        identity: str | None = None,
    ) -> httpx.Client:
        """A client for the target that sends `auth`'s credentials and records its exchanges.

        An `anonymous` client sends nothing at all: not even the user name and password a
        `--target` URL may carry, which httpx would otherwise turn into a Basic header. An
        `identity` is the name of the `--identity` whose credentials `auth` holds; its
        exchanges say so.

        All the fixtures share one recording per test, so a test that uses several has its
        requests in the order it made them, and everything is masked with the run's credentials,
        those of every identity included.
        """
        if not anonymous:  # an anonymous client sends no token, so it needs no login either
            try:
                auth.ensure()  # a token about to expire is replaced before the test starts
            except AuthError as exc:
                # The run's own logins were refused by name; so is a later refresh. The default
                # one is named only when the run has others to tell it from.
                name = identity or (DEFAULT_IDENTITY if self._auth.identities else None)
                if name is None:
                    raise
                raise AuthError(f"identity {name}: {exc}") from exc
        recording = self._recordings.setdefault(
            request.node.nodeid,
            _Recording(self._allowed, frozenset(self.configured_secrets()), self._responses),
        )
        # The recording may be older than a token this client just fetched: hide it now, not
        # only once a request carries it, so a failure that quotes it is masked too.
        recording.learn(frozenset(self.configured_secrets()))
        return _Client(
            recording,
            base_url=self._target,
            timeout=self._timeout,
            follow_redirects=False,
            # While the run has a credential, ignore proxy variables, for both clients: a proxy
            # on the way would see it in clear on an http:// target, and the anonymous client
            # taking another route could be refused by a proxy and not by the target. The rest
            # of what the environment sets (a CA bundle, netrc) stays, which trust_env=False
            # would drop. Without a credential, a proxy that reaches the target works as before.
            mounts=NO_PROXY if self.configured_secrets() else None,
            # Identity keeps bodies readable and bounded, so credentials in them can be
            # collected and masked; a compressed body is never decoded by the hook. The run's
            # credentials ride on every request, and the origin check above keeps them from
            # reaching any host but the target (redirects are not followed).
            headers={"Accept-Encoding": "identity", **auth.request_headers()},
            params=auth.params,
            # A no-op replaces the URL's user info, which httpx would turn into a Basic header over
            # the identity's own. Only the default client keeps it, as it always has.
            auth=httpx.Auth() if anonymous or identity else None,
            event_hooks={
                # The mark and the trace header go on first, so the recording sees them when it
                # makes the exchange.
                "request": [
                    *([_mark_anonymous] if anonymous else []),
                    *([_mark_identity(identity)] if identity else []),
                    send_trace(recording.trace_id),
                    recording.on_request,
                ],
                "response": [recording.on_response],
            },
        )

    @pytest.fixture
    def hermetic_client(self, request: pytest.FixtureRequest) -> Iterator[httpx.Client]:
        with self._client(request, self._auth) as client:
            yield client

    @pytest.fixture
    def hermetic_as(
        self, request: pytest.FixtureRequest
    ) -> Iterator[Callable[[str], httpx.Client]]:
        """A function that gives the client of a named identity: `hermetic_as("admin")`.

        The identities are the run's `--identity` ones; "default" is what `hermetic_client`
        sends. The same name gives the same client within a test, and every client is closed
        when the test ends. A run with no credentials at all skips the test, saying why. One
        that has credentials but not this identity fails it: a pipeline that lost a secret
        must not read the result as a pass.
        """
        clients: dict[str, httpx.Client] = {}

        def pick(name: str, /) -> httpx.Client:  # positional: the form the pre-run check reads
            if name not in clients:
                clients[name] = self._identity_client(request, name)
            return clients[name]

        try:
            yield pick
        finally:
            for client in clients.values():
                client.close()

    def _identity_client(self, request: pytest.FixtureRequest, name: str) -> httpx.Client:
        if name == DEFAULT_IDENTITY:
            return self._client(request, self._auth)
        if name in self._auth.identities:
            return self._client(request, self._auth.identities[name], identity=name)
        message = f"this run has no identity {name!r}: pass --identity {name}=<an --auth value>"
        if self._auth.is_empty():
            pytest.skip(f"{message} (a run without credentials has none)")
        pytest.fail(message, pytrace=False)

    @pytest.fixture
    def hermetic_anonymous(self, request: pytest.FixtureRequest) -> Iterator[httpx.Client]:
        """A client that sends no credential, for a test that a request without one is refused."""
        with self._client(request, Auth({}, {}, frozenset(), ()), anonymous=True) as client:
            yield client

    @pytest.fixture
    def hermetic_warn(self, request: pytest.FixtureRequest) -> Callable[[str], None]:
        """A function that puts a warning on the test's result, changing no status."""
        return self._warnings.setdefault(request.node.nodeid, []).append

    @pytest.fixture
    def hermetic_mocks(self) -> Iterator[Mocks]:
        """The mocks given with `--mock`; `hermetic_mocks["carts"].answer("getCart", 404)`.

        Whatever a test switched is reset when it ends, also when it failed. The test never
        gets a client or a URL for a mock; only this plugin calls them.
        """
        mocks = Mocks(
            {
                name: MockControl(name, url, timeout=self._timeout, listings=self._listings)
                for name, url in self._mocks.items()
            }
        )
        try:
            yield mocks
        finally:
            try:
                mocks.finish()
            finally:
                self._unreset |= mocks.pending()  # retried before the next test

    @pytest.hookimpl(wrapper=True)
    def pytest_runtest_protocol(
        self, item: pytest.Item, nextitem: pytest.Item | None
    ) -> Generator[None, object, object]:
        """Send the service canary before the first test and after each one (`canary.py`).

        After the test's teardown, so what the test (and its fixtures) did is over, and outside
        its recording: the canary's requests are not the test's exchanges.
        """
        self._canary_begin()
        outcome = yield
        self._canary_after(item.nodeid)
        return outcome

    def _canary_begin(self) -> None:
        if not self._canary or self._canary_began:
            return
        self._canary_began = True
        self._canary_guard("start", self._canary_start)

    def _canary_start(self) -> None:
        budget = ProbeBudget()
        for operation in self._canary:
            probe = CanaryProbe(
                operation,
                self._target,
                self._auth,
                no_proxy=lambda: bool(self.configured_secrets()),
            )
            watch = CanaryWatch(operation, probe, budget=budget, sleep=self._canary_sleep)
            self._watches.append(watch)
            watch.start()

    def _canary_after(self, nodeid: str) -> None:
        if self._watches and self._canary_fault is None:
            self._canary_guard("check", lambda: self._canary_check(nodeid))

    def _canary_check(self, nodeid: str) -> None:
        test_id = self._canary_id(nodeid)
        for watch in self._watches:
            watch.after_test(test_id)

    def _canary_id(self, nodeid: str) -> str:
        """The test's id as its result records it, so the canary names the same test."""
        position = self._position.get(nodeid)
        if position is not None:
            return self.results[position].test_id
        return self._test_id(nodeid, self.known_secrets())

    def _canary_guard(self, what: str, action: Callable[[], None]) -> None:
        """Run a canary step; whatever goes wrong with it is noted, and the canary stops.

        The canary is informational: a fault of its own must not lose the run or fail a test.
        """
        try:
            action()
        except Exception as exc:  # a bug here must never cost the run its results
            _logger.warning("service canary failed at %s: %s", what, type(exc).__name__)
            self._canary_fault = f"the canary stopped after an error of its own (at {what})"

    def finish_canary(self) -> list[CanaryProbeReport]:
        """The canaries' reports, after the tests; each culprit is warned on its result.

        Masked with every credential the run has seen by now, a token a login fetched included.
        A warning is added to the result and nothing else changes: no status, no cause. A fault
        of its own is logged and recorded as the reason, and never loses the run's results.
        """
        try:
            return self._finish_canary()
        except Exception as exc:  # informational: the results must still be read
            _logger.warning("service canary failed at report: %s", type(exc).__name__)
            return [unavailable(FAULT_REPORT, c.name, c.kind) for c in self._canary]

    def _finish_canary(self) -> list[CanaryProbeReport]:
        known = self.known_secrets()
        reports: list[CanaryProbeReport] = []
        for index, operation in enumerate(self._canary):
            if index >= len(self._watches):  # no test ran, or it could not start
                reports.append(
                    unavailable(
                        self._canary_fault or "no test ran, so the canary was not sent",
                        operation.name,
                        operation.kind,
                    )
                )
                continue
            report = self._watches[index].report(lambda text: mask_prose(text, known))
            if self._canary_fault is not None:
                field = "note" if report.state == "watched" else "reason"
                report = report.model_copy(update={field: self._canary_fault})
            if report.state == "watched":
                self._warn_culprits(report)
            reports.append(report)
        return reports

    def _warn_culprits(self, report: CanaryProbeReport) -> None:
        by_id = {result.test_id: index for index, result in enumerate(self.results)}
        for found in report.breaks:
            index = by_id.get(found.test_id)
            if index is None:
                continue
            after = "no answer" if found.after is None else f"answered {found.after}"
            before = "never answered" if found.before is None else f"answered {found.before}"
            warning = (
                f"service canary ({report.kind}): {report.operation} {before} before this test "
                f"and {after} after it ({found.detail}); the service may have been broken by it"
            )
            old = self.results[index]
            self.results[index] = old.model_copy(update={"warnings": [*old.warnings, warning]})

    def pytest_runtest_setup(self) -> None:
        """Put back a mock whose reset failed, so one failure does not spoil the tests after it.

        A retry that fails too is an error on the test about to run, not a silent leftover.
        """
        for name in sorted(self._unreset):
            control = MockControl(name, self._mocks[name], timeout=self._timeout)
            try:
                control.reset()
            finally:
                control.close()
            self._unreset.discard(name)

    def pytest_collection_modifyitems(self, items: list[pytest.Item]) -> None:
        for item in items:
            # Every id a test can keep unmasked; a masked id must never take one (`_test_id`).
            self._collected.add(item.nodeid)
            marker = item.get_closest_marker("operation")
            if marker is not None and marker.args:
                self._operations[item.nodeid] = str(marker.args[0])
            case = case_position(item)
            if case is not None:
                self._cases[item.nodeid] = case
        # Tests that send bad input go last: one that leaves the service broken then fails none
        # that came before it. The sort is stable, so nothing else moves.
        items.sort(key=lambda item: item.get_closest_marker("hermetic_last") is not None)

    def configured_secrets(self) -> set[str]:
        """The run's own credentials: those of `--target` and `--auth`, tokens received too."""
        return url_secrets(self._target).everything() | self._auth.all_secrets()

    def known_secrets(self) -> Secrets:
        """Every credential the run was given or saw, in any test."""
        known = Secrets(credentials=self.configured_secrets())
        for recording in self._recordings.values():
            known.update(recording.known())
        return known

    def check_results(self) -> list[TestResult]:
        """The response check's results, with every credential the run has seen masked.

        A field name comes from the service, which can send back a credential as a key. This is
        done once the tests are over, so a token one of them learned late is masked too.
        """
        if self._responses is None:
            return []
        known = self.known_secrets()
        return [
            result.model_copy(
                update={
                    "message": None
                    if result.message is None
                    else mask_prose(result.message, known),
                    "warnings": [mask_prose(warning, known) for warning in result.warnings],
                }
            )
            for result in self._responses.results()
        ]

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        nodeid = report.nodeid
        self._durations[nodeid] = self._durations.get(nodeid, 0.0) + report.duration * 1000
        self._started.setdefault(nodeid, report.start)
        self._finished[nodeid] = report.stop
        status = _status_of(report)
        position = self._position.get(nodeid)
        if status is None:
            if report.when == "teardown" and position is not None:
                # A teardown that passes still ran: what it printed belongs to this test, so
                # the test ends when its teardown does, and its time includes it. Its setup or
                # its body has settled the test already, so the result is there; a teardown
                # with no result before it has nothing to extend.
                self._extend(nodeid, finished=report.stop)
            return
        if position is not None:
            existing = self.results[position]
            # Only a teardown failure can settle a test twice.
            teardown = self._masked(nodeid, report)
            if existing.status == "failed":  # keep the assertion text, add the teardown error
                teardown = f"{existing.message}\n\nteardown error: {teardown}"[:MAX_MESSAGE_CHARS]
            if existing.status == "error":  # an earlier setup error keeps its own message
                self._extend(nodeid, finished=report.stop)
            else:
                self._replace(nodeid, status="error", message=teardown, finished=report.stop)
            return
        self._position[nodeid] = len(self.results)
        self.results.append(self._result(nodeid, status, self._masked(nodeid, report)))

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.collection_failed = True
            self.results.append(
                TestResult(
                    test_id=report.nodeid,
                    operation_id=None,
                    status="error",
                    duration_ms=0.0,
                    message=_message_of(report, self.configured_secrets()),
                    exchanges=[],
                    curl=None,
                )
            )

    def _masked(self, nodeid: str, report: pytest.TestReport) -> str | None:
        """The report's message with any credential this test sent or received masked."""
        recording = self._recordings.get(nodeid)
        return _message_of(report, recording.known() if recording else self.configured_secrets())

    def _result(self, nodeid: str, status: TestStatus, message: str | None) -> TestResult:
        recording = self._recordings.get(
            nodeid, _Recording(self._allowed, frozenset(self.configured_secrets()))
        )
        exchanges = recording.final_exchanges()
        known = recording.known() | Secrets(credentials=set(self.configured_secrets()))
        return TestResult(
            test_id=self._test_id(nodeid, known),
            operation_id=self._operations.get(nodeid),
            status=status,
            duration_ms=self._durations.get(nodeid, 0.0),
            message=message,
            warnings=[mask_prose(w, known) for w in self._warnings.get(nodeid, [])],
            exchanges=exchanges,
            curl=_repro(status, exchanges),
            started_at=_instant(self._started[nodeid]),
            finished_at=_instant(self._finished[nodeid]),
            # Only when a request carried it: a test that sent none, or set its own header on
            # every request, has no trace of ours to look up.
            trace_id=recording.trace_id
            if any(
                recording.trace_id in value
                for e in exchanges
                for value in e.request_headers.values()
            )
            else None,
        )

    def _test_id(self, nodeid: str, secrets: Secrets) -> str:
        """`nodeid` as the record keeps it: masked, and never the same as another test's.

        pytest puts a parametrize value in the id verbatim, so one can carry a credential the
        test also sent (read from the environment, say), in a header or a body field. An id
        masking leaves alone is returned as it is. A masked one carries its case's position
        (`mask_test_id`), which keeps the cases of one test apart; should it still match an id
        collected in this run or one already given (an id with `[` in a file name, which
        has no position, or a nodeid that happens to read like a masked one), a counter after
        `~` follows: after the position, inside the brackets, or at the end when there is no
        position. Positions are digits and `-`, so a counter never makes an id a later case's
        position would. An unmasked id is never changed, so it is the masked one that gives way.
        """
        case = self._cases.get(nodeid)
        unique = mask_test_id(nodeid, secrets, case)
        if unique == nodeid:
            return nodeid
        count = 1
        while unique in self._collected or unique in self._taken:
            count += 1
            unique = mask_test_id(nodeid, secrets, case, count)
        self._taken.add(unique)
        return unique

    def _extend(self, nodeid: str, *, finished: float) -> None:
        """Move a settled test's end to `finished`, and count every phase in its time."""
        index = self._position[nodeid]
        self.results[index] = self.results[index].model_copy(
            update={"duration_ms": self._durations[nodeid], "finished_at": _instant(finished)}
        )

    def _replace(
        self, nodeid: str, *, status: TestStatus, message: str | None, finished: float
    ) -> None:
        self._extend(nodeid, finished=finished)
        index = self._position[nodeid]
        old = self.results[index]
        self.results[index] = old.model_copy(
            update={"status": status, "message": message, "curl": _repro(status, old.exchanges)}
        )


def case_position(item: pytest.Item) -> str | None:
    """Where a parametrized test's case sits in its parametrization, or None when it has none.

    Read from `callspec.indices`, which pytest fixes when it generates the cases, before any
    is selected or deselected, so the same case gets the same position in every run of the
    same suite. One number per `parametrize` marker, since the arguments of
    `parametrize("a,b", ...)` share one index, and one for each other argument (a fixture's
    `params`, a `pytest_generate_tests` call), in the order of pytest's own id. Every case of
    a test has as many, so when they are all the same number it is given once: pytest gives
    each argument a marker names the case's place among all the test's cases, so a test
    parametrized directly, stacked markers included, gets one number (`3`), and one that
    also uses a parametrized fixture gets two (`1-6`). Nothing is drawn from a value.
    """
    callspec = getattr(item, "callspec", None)
    if callspec is None:
        return None
    together: dict[str, frozenset[str]] = {}
    for mark in item.iter_markers("parametrize"):
        names = mark.args[0] if mark.args else mark.kwargs.get("argnames", ())
        if isinstance(names, str):
            names = names.split(",")
        group = frozenset(str(name).strip() for name in names)
        together.update(dict.fromkeys(group, group))
    indices: dict[str, int] = callspec.indices
    done: set[str] = set()
    parts: list[str] = []
    for name, index in indices.items():
        if name not in done:
            done |= together.get(name, frozenset({name}))
            parts.append(str(index))
    if not parts:
        return None
    return parts[0] if len(set(parts)) == 1 else "-".join(parts)


def _instant(seconds: float) -> str:
    """A pytest report's time (seconds since the epoch) as ISO 8601, UTC."""
    return datetime.fromtimestamp(seconds, UTC).isoformat()


def _status_of(report: pytest.TestReport) -> TestStatus | None:
    """The status this phase settles, or None if the test is still going."""
    if report.when == "call":
        if report.failed:
            return "failed"
        return "skipped" if report.skipped else "passed"
    if report.when == "setup":
        if report.failed:
            return "error"
        return "skipped" if report.skipped else None
    return "error" if report.failed else None  # teardown


def _message_of(
    report: pytest.TestReport | pytest.CollectReport, secrets: MaskWith | None = None
) -> str | None:
    """Failure text for a failed report, the reason for a skipped one, else None."""
    longrepr: Any = report.longrepr
    if report.skipped:
        text = str(longrepr[2]) if isinstance(longrepr, tuple) and len(longrepr) == 3 else None
    elif report.failed:
        crash = getattr(longrepr, "reprcrash", None)
        text = str(crash.message) if crash is not None else str(longrepr)
    else:
        text = None
    if text is None:
        return None
    # Mask before cutting: a credential that straddles the cut would no longer match.
    return mask_prose(text, secrets or set())[:MAX_MESSAGE_CHARS]


def _repro(status: TestStatus, exchanges: list[Exchange]) -> str | None:
    """A curl for the last request the test made, when the test did not pass."""
    if status in ("failed", "error") and exchanges:
        return build_curl(exchanges[-1])
    return None
