"""The engine that runs a plan, and the sender that makes its requests."""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import AsyncIterator
from dataclasses import replace

import httpx
import pytest

from hermetic.contract.load import MAX_EXEMPLARS, LoadSLO
from hermetic.contract.record import Exchange
from hermetic.execute.auth import Auth, AuthError
from hermetic.execute.canary import CanaryOperation, safe_reads
from hermetic.ingest.models import Operation, Response, ServiceModel
from hermetic.load import engine
from hermetic.load.engine import (
    Collected,
    Kept,
    MonotonicClock,
    Outcome,
    Reply,
    _gather,
    run,
)
from hermetic.load.profile import CONFIRM, RAMP, RECOVERY, Plan, Step
from hermetic.load.sender import LeftOut, Sender, _on_a_thread
from hermetic.redact import MAX_BODY_CHARS, REDACTED

SLO = LoadSLO(p99_ms=500, error_rate=0.01)
PLAN = Plan((Step(RAMP, 2, 2), Step(RAMP, 4, 2)), 2, Step(RECOVERY, 2, 2))
SECRET = "zqLoadSender9X7wLkP3mN"


class FakeClock:
    """Time moves only when the engine sleeps."""

    def __init__(self) -> None:
        self.time = 100.0

    def now(self) -> float:
        return self.time

    async def sleep(self, seconds: float) -> None:
        self.time += seconds
        for _ in range(3):  # let the requests that were started run
            await asyncio.sleep(0)


def _exchange() -> Exchange:
    return Exchange(
        method="GET",
        url="http://localhost/pets",
        request_headers={},
        request_body=None,
        status_code=200,
        response_headers={},
        response_body=None,
        duration_ms=1.0,
    )


def _reply(status: int | None = 200) -> Reply:
    return Reply(status, None, "t", _exchange)


def _drive(send: engine.Send, plan: Plan = PLAN, **options: object) -> Outcome:
    arguments: dict[str, object] = {
        "slo": SLO,
        "max_concurrency": 10,
        "budget_s": 60.0,
        "clock": FakeClock(),
        **options,
    }
    return asyncio.run(run(plan, send, **arguments))  # type: ignore[arg-type]


def test_a_healthy_service_is_climbed_and_recovered() -> None:
    async def send() -> Reply:
        return _reply()

    seen: list[str] = []
    outcome = _drive(send, on_step=lambda r: seen.append(r.step.phase))
    assert seen == [RAMP, RAMP, RECOVERY]
    assert [r.stats.sent for r in outcome.results] == [4, 8, 2]  # half the recovery is judged
    assert (outcome.stopped_because, outcome.partial) == ("completed", False)
    assert [k.reason for k in outcome.kept] == ["slowest"]
    assert outcome.elapsed_s == pytest.approx(6, abs=0.5)


def test_failures_are_confirmed_and_one_of_each_class_is_kept() -> None:
    statuses = iter([503, 500, 503] * 20)

    async def send() -> Reply:
        return _reply(next(statuses))

    outcome = _drive(send)
    assert [r.step.phase for r in outcome.results] == [RAMP, CONFIRM, RECOVERY]
    assert outcome.stopped_because == "breakpoint_found"
    assert [k.reason for k in outcome.kept] == ["first 503", "first 500", "slowest"]


def test_the_exemplars_stay_within_the_record_cap() -> None:
    statuses = iter(range(500, 600))

    async def send() -> Reply:
        return _reply(next(statuses))

    outcome = _drive(send, Plan((Step(RAMP, 20, 2),), 2, Step(RECOVERY, 20, 2)))
    assert len(outcome.kept) == MAX_EXEMPLARS


def test_a_hung_service_fills_the_concurrency_and_then_nothing_more_is_sent() -> None:
    async def send() -> Reply:
        await asyncio.Event().wait()
        raise AssertionError("never answered")  # pragma: no cover

    outcome = _drive(send, max_concurrency=2, slo=LoadSLO(p99_ms=100))
    first = outcome.results[0]
    assert (first.stats.sent, first.stats.skipped, first.stats.behind) == (2, 2, 0)
    assert "saturation" in first.verdict.broke and not first.verdict.limited
    assert outcome.kept == []


def test_a_send_that_raises_is_counted_and_logged_once(caplog: pytest.LogCaptureFixture) -> None:
    async def send() -> Reply:
        raise RuntimeError("boom")

    outcome = _drive(send)
    assert outcome.results[0].stats.errors == {"other": 4}
    assert [r.getMessage() for r in caplog.records] == ["a load request failed: RuntimeError"]


def test_the_budget_cuts_a_run_and_keeps_what_it_saw() -> None:
    async def send() -> Reply:
        return _reply()

    outcome = _drive(send, clock=MonotonicClock(), budget_s=0.05)
    assert (outcome.stopped_because, outcome.partial) == ("budget", True)
    assert outcome.recorder.buckets()[0][0].sent == 1


def test_an_interrupted_run_returns_a_partial_outcome() -> None:
    async def send() -> Reply:
        return _reply()

    async def main() -> Outcome:
        running = asyncio.create_task(run(PLAN, send, slo=SLO, max_concurrency=5, budget_s=30))
        await asyncio.sleep(0.05)
        running.cancel()
        return await running

    outcome = asyncio.run(main())
    assert (outcome.stopped_because, outcome.partial) == ("interrupted", True)


def test_late_replies_do_not_make_a_finished_run_partial() -> None:
    async def send() -> Reply:
        await asyncio.Event().wait()
        raise AssertionError("never answered")  # pragma: no cover

    clock = FakeClock()
    plan = Plan((Step(RAMP, 1, 1),), 1, Step(RECOVERY, 2, 1))
    outcome = _drive(send, plan, clock=clock, budget_s=2.05, slo=LoadSLO(p99_ms=60_000))
    assert (outcome.stopped_because, outcome.partial) == ("completed", False)


class SlowClock(FakeClock):
    """Every sleep runs far over."""

    async def sleep(self, seconds: float) -> None:
        await super().sleep(seconds + 5)


def test_requests_a_late_generator_could_not_send_are_counted_as_skipped() -> None:
    async def send() -> Reply:
        return _reply()

    outcome = _drive(send, clock=SlowClock())
    first = outcome.results[0]
    assert (first.stats.sent, first.stats.skipped, first.stats.behind) == (0, 4, 4)
    assert first.verdict.broke == () and first.verdict.limited
    assert outcome.stopped_because == "generator_limit" and not outcome.partial
    assert [r.step.phase for r in outcome.results] == [RAMP, RECOVERY]


def test_of_the_shards_exemplars_the_earliest_failure_and_the_slowest_are_kept() -> None:
    def kept(reason: str, at: int, took: float) -> Kept:
        return Kept(reason, at, _reply(), took)

    outcome = Outcome()
    _gather(
        outcome,
        [
            Collected({}, [kept("first 503", 2, 0)], kept("slowest", 1, 0.5)),
            Collected({}, [kept("first 503", 5, 0)], kept("slowest", 3, 0.2)),
            Collected({}, [kept("first 503", 1, 0)], None, "refused"),
        ],
    )
    assert [(k.reason, k.at_second) for k in outcome.kept] == [("first 503", 1), ("slowest", 1)]
    assert outcome.login_problem == "refused"


class StallsOnce(FakeClock):
    """One sleep runs 0.5s over, then time is kept again."""

    stalled = False

    async def sleep(self, seconds: float) -> None:
        extra = 0.0 if self.stalled or not seconds else 0.5
        self.stalled = self.stalled or bool(extra)
        await super().sleep(seconds + extra)


def test_requests_overdue_after_a_stall_are_dropped_and_the_schedule_resumes() -> None:
    async def send() -> Reply:
        return _reply()

    plan = Plan((Step(RAMP, 20, 2),), 2, Step(RECOVERY, 20, 1))
    first = _drive(send, plan, clock=StallsOnce(), max_concurrency=100).results[0]
    # 40 due; the stall of half a second costs the requests more than 100 ms overdue, no more.
    assert (first.stats.sent, first.stats.behind) == (32, 8)


class LateClock(FakeClock):
    """Each sleep that waits at all runs 0.3s over, so requests leave late but in their step."""

    async def sleep(self, seconds: float) -> None:
        await super().sleep(seconds + 0.3 if seconds else 0)


def test_a_full_limit_while_the_generator_runs_late_is_not_the_services_doing() -> None:
    async def send() -> Reply:
        await asyncio.Event().wait()
        raise AssertionError("never answered")  # pragma: no cover

    plan = Plan((Step(RAMP, 10, 1),), 1, Step(RECOVERY, 2, 1))
    outcome = _drive(send, plan, clock=LateClock(), max_concurrency=1, slo=LoadSLO(p99_ms=60_000))
    first = outcome.results[0]
    assert first.stats.behind > first.stats.skipped / 2  # most were due while it was late
    assert "saturation" not in first.verdict.broke and first.verdict.limited


def _operation(path: str = "/pets") -> CanaryOperation:
    return CanaryOperation(
        method="GET",
        template=path,
        path=path,
        query={"limit": "1"},
        headers={},
        statuses=frozenset({200}),
        any_2xx=False,
        needs_credential=False,
    )


def _auth(**fields: object) -> Auth:
    values: dict[str, object] = {
        "headers": {},
        "params": {},
        "secrets": frozenset(),
        "uses": (),
        **fields,
    }
    return Auth(**values)  # type: ignore[arg-type]


def _send(transport: httpx.MockTransport, auth: Auth, count: int = 1) -> tuple[Sender, list[Reply]]:
    async def main() -> tuple[Sender, list[Reply]]:
        async with Sender(
            [_operation(), _operation("/owners")],
            "http://localhost:8080",
            auth,
            max_concurrency=2,
            transport=transport,
        ) as sender:
            return sender, [await sender() for _ in range(count)]

    return asyncio.run(main())


def test_the_operations_are_sent_in_turn_with_a_trace_and_the_credential() -> None:
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"echo": SECRET}, headers={"set-cookie": "sid=abc123456"})

    auth = _auth(headers={"Authorization": f"Bearer {SECRET}"}, secrets=frozenset({SECRET}))
    sender, replies = _send(httpx.MockTransport(answer), auth, count=3)
    assert [r.url.path for r in seen] == ["/pets", "/owners", "/pets"]
    assert seen[0].headers["Authorization"] == f"Bearer {SECRET}"
    assert replies[0].trace_id and replies[0].trace_id in seen[0].headers["traceparent"]
    exchange = replies[0].exchange()
    assert exchange.status_code == 200 and SECRET not in exchange.model_dump_json()
    assert exchange.request_headers["authorization"] == REDACTED
    assert "abc123456" not in sender.remask(exchange).model_dump_json()
    assert seen[0].headers["Accept-Encoding"] == "identity"


def test_a_request_with_no_answer_says_why() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    sender, (reply,) = _send(httpx.MockTransport(refuse), _auth())
    assert (reply.status, reply.no_response) == (None, "unreachable")
    exchange = reply.exchange()
    assert exchange.response_body is None and exchange.response_headers == {}
    assert sender.remask(exchange) == exchange


async def _pieces(*pieces: bytes) -> AsyncIterator[bytes]:
    for piece in pieces:
        yield piece


@pytest.mark.parametrize(
    ("headers", "pieces", "kept"),
    [
        ({}, (b"short ", b"body"), "short body"),
        ({}, (b"x" * MAX_BODY_CHARS, b"y"), f"<{MAX_BODY_CHARS + 1} bytes, too large to keep>"),
        (
            {"content-encoding": "gzip"},
            (b"not even gzip",),
            "<13 bytes of compressed data, not kept>",
        ),
    ],
)
def test_a_body_is_read_to_its_end_and_kept_only_when_small_and_plain(
    headers: dict[str, str], pieces: tuple[bytes, ...], kept: str
) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers=headers, content=_pieces(*pieces))

    _, (reply,) = _send(httpx.MockTransport(answer), _auth())
    assert reply.status == 200
    assert reply.exchange().response_body == kept


def test_a_body_cut_off_is_no_answer() -> None:
    async def cut() -> AsyncIterator[bytes]:
        yield b"half"
        raise httpx.ReadError("cut")

    _, (reply,) = _send(httpx.MockTransport(lambda r: httpx.Response(200, content=cut())), _auth())
    assert (reply.status, reply.no_response) == (None, "dropped")


class _Login:
    """A token that is replaced: each `ensure` runs the next of `outcomes`."""

    def __init__(self, *outcomes: Exception | str) -> None:
        self.secrets: set[str] = set()
        self.calls = 0
        self._outcomes = list(outcomes)
        self._token = ""

    def ensure(self) -> None:
        self.calls += 1
        if not self._outcomes:
            return
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        self._token = outcome
        self.secrets.add(outcome)

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"}


def _with_login(login: _Login, echo: str = "") -> Sender:
    return Sender(
        [_operation()],
        "http://localhost",
        _auth(login=login),
        max_concurrency=5,
        transport=httpx.MockTransport(lambda r: httpx.Response(200, text=echo)),
    )


def test_a_token_is_fetched_first_then_looked_at_once_a_second() -> None:
    login = _Login("first-token-9X7wLkP3")

    async def main() -> None:
        async with _with_login(login) as sender:
            assert login.calls == 1
            await asyncio.gather(*(sender() for _ in range(5)))

    asyncio.run(main())
    assert login.calls == 1


def test_a_refused_refresh_is_noted_and_not_tried_for_every_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    login = _Login("first-token-9X7wLkP3", AuthError("refused"), AuthError("again"))

    async def main() -> Sender:
        async with _with_login(login) as sender:
            sender._login_checked = float("-inf")
            replies = [await sender() for _ in range(3)]
            while sender._refreshing is not None and not sender._refreshing.done():
                await asyncio.sleep(0.01)
            await sender()
            assert login.calls == 2  # the refusal holds off the next try
            monkeypatch.setattr("hermetic.load.sender.LOGIN_CHECK_S", 0.0)
            await sender()
            assert sender._refreshing is not None
            await sender._refreshing
            assert [r.status for r in replies] == [200, 200, 200]
            return sender

    sender = asyncio.run(main())
    assert sender.login_problem == "refused" and sender._login_wait == 4  # two refusals


def test_a_token_that_is_replaced_ends_the_longer_waits() -> None:
    login = _Login("first-token-9X7wLkP3", "next-token-4Hn8QzR2")

    async def main() -> Sender:
        async with _with_login(login) as sender:
            sender._login_checked, sender._login_wait = float("-inf"), 8
            await sender()
            assert sender._refreshing is not None
            await sender._refreshing
            return sender

    sender = asyncio.run(main())
    assert (sender._login_wait, login.calls, sender.login_problem) == (1, 2, None)


def test_a_login_that_cannot_start_stops_the_run_before_it_begins() -> None:
    async def main() -> None:
        async with _with_login(_Login(AuthError("refused"))):
            raise AssertionError("not entered")  # pragma: no cover

    with pytest.raises(AuthError):
        asyncio.run(main())


def test_a_token_learned_later_is_hidden_in_what_was_already_built() -> None:
    later = "later-token-4Hn8QzR2vB"
    login = _Login("first-token-9X7wLkP3")

    async def main() -> None:
        async with _with_login(login, echo=f"next: {later}") as sender:
            exchange = (await sender()).exchange()
            assert later in (exchange.response_body or "")
            login.secrets.add(later)
            assert later not in (sender.remask(exchange).response_body or "")

    asyncio.run(main())


def _preflight(handler: object, limit_s: float = 5.0) -> tuple[list[LeftOut], list[str]]:
    """What is left out, and the paths loaded afterwards."""
    seen: list[str] = []

    async def main() -> list[LeftOut]:
        async with Sender(
            [_operation(), _operation("/owners")],
            "http://localhost",
            _auth(),
            max_concurrency=2,
            transport=httpx.MockTransport(handler),  # type: ignore[arg-type]
        ) as sender:
            left_out = await sender.preflight(limit_s)
            for _ in range(2):
                exchange = (await sender()).exchange()
                seen.append(httpx.URL(exchange.url).path)
            return left_out

    return asyncio.run(main()), seen


def test_only_operations_that_answer_with_success_are_loaded() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401 if request.url.path == "/pets" else 200)

    left_out, loaded = _preflight(answer)
    assert left_out == [LeftOut("GET /pets", "401")]
    assert loaded == ["/owners", "/owners"]


def test_an_operation_not_checked_in_time_is_left_out() -> None:
    hung: set[str] = set()

    async def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/owners" and not hung:
            hung.add("/owners")
            await asyncio.Event().wait()
        return httpx.Response(200)

    left_out, loaded = _preflight(answer, limit_s=0.05)
    assert left_out == [LeftOut("GET /owners", "not checked in time")]
    assert loaded == ["/pets", "/pets"]


def test_a_slow_first_operation_does_not_use_up_the_others_time() -> None:
    async def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/pets":
            await asyncio.Event().wait()
        return httpx.Response(200)

    left_out, loaded = _preflight(answer, limit_s=0.05)
    assert left_out == [LeftOut("GET /pets", "not checked in time")]
    assert loaded == ["/owners", "/owners"]


def test_no_cookie_is_sent_back_and_a_large_concurrency_has_several_pools() -> None:
    seen: list[str | None] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("cookie"))
        return httpx.Response(200, headers={"set-cookie": "sid=abc123456"})

    async def main() -> list[int]:
        async with Sender(
            [_operation()],
            "http://localhost",
            _auth(),
            max_concurrency=120,
            transport=httpx.MockTransport(answer),
        ) as sender:
            await sender()
            await asyncio.gather(sender(), sender())
            return [len(sender._clients), *sender._busy]

    assert asyncio.run(main()) == [3, 0, 0, 0]
    assert seen == [None, None, None]


def test_an_operation_that_cannot_be_sent_is_left_out_not_fatal() -> None:
    bad = replace(_operation("/bad"), headers={"X-Name": "caf\u00e9"})

    async def main() -> list[LeftOut]:
        async with Sender(
            [bad, _operation()],
            "http://localhost",
            _auth(),
            max_concurrency=2,
            transport=httpx.MockTransport(lambda r: httpx.Response(200)),
        ) as sender:
            return await sender.preflight()

    (left,) = asyncio.run(main())
    assert left == LeftOut("GET /bad", "could not be sent: UnicodeEncodeError")


def test_nothing_that_answers_means_nothing_to_load() -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    with pytest.raises(ValueError, match=r"GET /pets \(unreachable\)"):
        _preflight(refuse)


def test_a_hung_login_does_not_hold_up_the_end_of_the_run() -> None:
    release = threading.Event()
    hanging = threading.Event()

    class Hung(_Login):
        def ensure(self) -> None:
            self.calls += 1
            if self.calls > 1:
                hanging.set()
                release.wait(10)

    login = Hung()

    async def main() -> None:
        async with _with_login(login) as sender:
            sender._login_checked = float("-inf")
            await sender()
            while not hanging.is_set():
                await asyncio.sleep(0.01)

    started = time.monotonic()
    asyncio.run(main())  # closes the loop and its executor
    assert time.monotonic() - started < 5
    assert login.calls == 2
    release.set()


def test_a_login_that_ends_after_nobody_waits_for_it_is_ignored() -> None:
    release = threading.Event()
    ended = threading.Event()

    def work() -> None:
        release.wait(5)
        ended.set()

    async def main() -> None:
        waiting = asyncio.create_task(_on_a_thread(work))
        await asyncio.sleep(0)
        waiting.cancel()
        release.set()
        await asyncio.to_thread(ended.wait, 5)
        await asyncio.sleep(0.05)  # its result arrives at a loop that no longer wants it

    asyncio.run(main())
    assert ended.is_set()


def test_only_the_target_is_called_and_there_must_be_something_to_send() -> None:
    async def main() -> None:
        async with Sender([_operation()], "http://localhost", _auth(), max_concurrency=1) as sender:
            with pytest.raises(httpx.UnsupportedProtocol):
                await sender._clients[0].get("http://elsewhere.invalid/")

    asyncio.run(main())
    with pytest.raises(ValueError):
        Sender([], "http://localhost", _auth(), max_concurrency=1)


def _spec_operation(path: str, method: str = "GET", secured: bool = False) -> Operation:
    return Operation(
        operation_id=f"{method.lower()}{path.replace('/', '_')}",
        method=method,
        path=path,
        summary=None,
        description=None,
        tags=[],
        deprecated=False,
        parameters=[],
        request_body=None,
        responses=[Response(status="200", description="ok", content={})],
        security=[{"key": []}] if secured else [],
        fragment_hash="h",
    )


def test_only_safe_reads_are_sent_and_protected_ones_need_a_credential() -> None:
    model = ServiceModel(
        title="pets",
        version="1",
        openapi_version="3.1.0",
        servers=[],
        operations=[
            _spec_operation("/open"),
            _spec_operation("/secret", secured=True),
            _spec_operation("/pets", method="POST"),
        ],
        docs=[],
        spec_hash="h",
    )
    assert [o.path for o in safe_reads(model, has_credential=False)] == ["/open"]
    assert [o.path for o in safe_reads(model, has_credential=True)] == ["/open", "/secret"]
