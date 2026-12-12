"""Running a plan: requests leave at the planned rate, whether or not earlier ones have answered.

The engine knows nothing about HTTP. It is given a `send` that makes one request, and a clock,
so tests need neither a service nor real time. A `Shard` sends one share of the rate; a `Fleet` is
the shards of a run, one in this process or several in workers (`workers.py`), and the decisions
(what to run next, whether a level broke) are made here from what they saw together.

The time box is enforced around the whole run, so neither a hung request nor a slow step can
overrun it; a run cut by it, or interrupted, still returns what it saw.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import NamedTuple, Protocol

from hermetic.contract.load import MAX_EXEMPLARS, LoadSLO
from hermetic.contract.record import Exchange, NoResponse
from hermetic.load.detect import StepResult, judge
from hermetic.load.profile import RECOVERY, Controller, Plan, Step
from hermetic.load.series import Recorder, Tally, error_class, stats_of

STALL_S = 5.0  # how long an unanswered request waits before it counts, with no latency limit
SETTLING = -1  # the step of a recovery's first half, which nothing is judged by
BEHIND_S = 0.1  # this late for a request, the generator is not keeping its own schedule

_logger = logging.getLogger(__name__)


class Clock(Protocol):
    def now(self) -> float: ...

    async def sleep(self, seconds: float) -> None: ...


class MonotonicClock:
    def now(self) -> float:
        return time.monotonic()

    async def sleep(self, seconds: float) -> None:
        await asyncio.sleep(seconds)


class Reply(NamedTuple):
    """How one request went. The exchange is built only for a request that is kept."""

    status: int | None
    no_response: NoResponse | None
    trace_id: str | None
    exchange: Callable[[], Exchange]


Send = Callable[[], Awaitable[Reply]]
# Called before each step with it and the run's own clock (seconds since it began): what a run
# does to the service between steps, such as killing a container (`chaos.py`).
Before = Callable[[Step, Callable[[], float]], Awaitable[None]]


async def nothing(step: Step, elapsed: Callable[[], float]) -> None:
    return None


class Kept(NamedTuple):
    """A request kept as an exemplar."""

    reason: str
    at_second: int
    reply: Reply
    duration_s: float = 0


@dataclass
class Collected:
    """What a shard saw of a whole run."""

    seconds: dict[int, Tally]
    failures: list[Kept]  # the first of each error class
    slowest: Kept | None
    login_problem: str | None = None  # a worker's sender says why a token was not replaced


@dataclass
class Outcome:
    results: list[StepResult] = field(default_factory=list)
    recorder: Recorder = field(default_factory=Recorder)
    kept: list[Kept] = field(default_factory=list)
    stopped_because: str = "completed"
    partial: bool = False
    elapsed_s: float = 0
    login_problem: str | None = None


def stall_after(slo: LoadSLO) -> float:
    """How long a request may wait before it counts as hung."""
    return slo.p99_ms / 1000 if slo.p99_ms else STALL_S


class Shard:
    """Sends one share of every step's rate: all of it, or one worker's part."""

    def __init__(
        self,
        send: Send,
        *,
        slo: LoadSLO,
        max_concurrency: int,
        clock: Clock,
        shares: int = 1,
        part: int = 0,
        origin: float | None = None,
    ) -> None:
        self._send = send
        self._max_concurrency = max_concurrency
        self._clock = clock
        self._shares = shares
        self._part = part
        self._stall_s = stall_after(slo)
        self._waiting: set[asyncio.Task[None]] = set()
        self._failures: dict[str, Kept] = {}
        self._slowest: Kept | None = None
        self._faulted = False
        # Shards of one run are given one origin, so their seconds are the same seconds.
        self._origin = clock.now() if origin is None else origin
        self.recorder = Recorder()

    def elapsed(self) -> float:
        return self._clock.now() - self._origin

    async def run_step(self, index: int, step: Step) -> Tally:
        started = self.elapsed()
        end = started + step.seconds
        # A recovery is judged on its second half: the first is the backlog of the load before.
        judged_from = started + step.seconds / 2 if step.phase == RECOVERY else started
        number = 0
        # The shards' requests are spread evenly between one another.
        while (due := started + (number * self._shares + self._part) / step.rps) < end:
            await self._clock.sleep(max(0.0, due - self.elapsed()))
            counted = index if due >= judged_from else SETTLING
            full = len(self._waiting) >= self._max_concurrency
            lag = self.elapsed() - due
            # One too late is dropped, not sent late: a generator that works through its backlog
            # never gets back to the rate it was asked for.
            if self.elapsed() >= end or full or lag > BEHIND_S:
                # The service's doing only if the limit was full and the generator was on time:
                # one that is running late lets replies pile up unread, which fills the limit too.
                self.recorder.skipped(
                    counted, self.elapsed(), target_rps=step.rps, behind=not full or lag > BEHIND_S
                )
            else:
                token = self.recorder.sent(counted, self.elapsed(), target_rps=step.rps)
                task = asyncio.create_task(self._one(token))
                self._waiting.add(task)
                task.add_done_callback(self._waiting.discard)
            number += 1
        await self._clock.sleep(max(0.0, end - self.elapsed()))
        return self.recorder.step_tally(index, self.elapsed(), stall_s=self._stall_s)

    async def drain(self, left_s: float) -> None:
        """Let the last requests answer, but not for ever, and not past the budget."""
        if self._waiting:
            await asyncio.wait(self._waiting, timeout=max(0.0, min(self._stall_s, left_s)))

    async def _one(self, token: int) -> None:
        sent_at = self.elapsed()
        try:
            reply = await self._send()
        except Exception as fault:  # a fault of ours or of the client: counted, never lost
            self.recorder.done(token, self.elapsed(), "other")
            if not self._faulted:  # once: a fault that repeats would flood the log
                self._faulted = True
                _logger.warning("a load request failed: %s", type(fault).__name__)
            return
        at = self.elapsed()
        error = error_class(reply.status, reply.no_response)
        self.recorder.done(token, at, error)
        if error is not None and error not in self._failures:
            self._failures[error] = Kept(f"first {error}", int(at), reply, at - sent_at)
        if self._slowest is None or at - sent_at > self._slowest.duration_s:
            self._slowest = Kept("slowest", int(at), reply, at - sent_at)

    async def close(self) -> Collected:
        for task in list(self._waiting):
            task.cancel()
        await asyncio.gather(*self._waiting, return_exceptions=True)
        return Collected(self.recorder.seconds(), list(self._failures.values()), self._slowest)


class Fleet(Protocol):
    """The shards of one run, driven together."""

    async def run_step(self, index: int, step: Step) -> list[Tally]: ...

    async def drain(self, left_s: float) -> None: ...

    async def close(self) -> list[Collected]: ...


class _Alone:
    """One shard, in this process."""

    def __init__(self, shard: Shard) -> None:
        self._shard = shard

    async def run_step(self, index: int, step: Step) -> list[Tally]:
        return [await self._shard.run_step(index, step)]

    async def drain(self, left_s: float) -> None:
        await self._shard.drain(left_s)

    async def close(self) -> list[Collected]:
        return [await self._shard.close()]


def _gather(outcome: Outcome, collected: list[Collected]) -> None:
    """The shards' series as one, and of their exemplars the first of each error class and the
    slowest of all."""
    failures: dict[str, Kept] = {}
    for one in collected:
        outcome.recorder.merge(one.seconds)
        outcome.login_problem = outcome.login_problem or one.login_problem
        for kept in one.failures:
            if kept.reason not in failures or kept.at_second < failures[kept.reason].at_second:
                failures[kept.reason] = kept
    outcome.kept = sorted(failures.values(), key=lambda k: k.at_second)[: MAX_EXEMPLARS - 1]
    slowest = [one.slowest for one in collected if one.slowest is not None]
    if slowest:
        outcome.kept.append(max(slowest, key=lambda k: k.duration_s))


async def run_fleet(
    plan: Plan,
    fleet: Fleet,
    *,
    slo: LoadSLO,
    budget_s: float,
    clock: Clock,
    on_step: Callable[[StepResult], None] = lambda result: None,
    drifted: Callable[[Sequence[StepResult]], bool] = lambda results: False,
    before: Before = nothing,
) -> Outcome:
    """Run `plan` inside `budget_s`. Cut short by the budget or interrupted, the outcome is
    `partial` and says which."""
    outcome = Outcome()
    origin = clock.now()

    def elapsed() -> float:
        return clock.now() - origin

    async def climb() -> None:
        controller = Controller(plan)
        step = controller.next()
        index = 0
        while step is not None:
            await before(step, elapsed)
            started = elapsed()
            stats = stats_of(await fleet.run_step(index, step))
            result = StepResult(step, int(started), stats, judge(stats, slo))
            outcome.results.append(result)
            on_step(result)
            step = controller.next(
                broke=bool(result.verdict.broke),
                outage=result.verdict.outage,
                limited=result.verdict.limited,
                drifted=drifted(outcome.results),
            )
            index += 1
        outcome.stopped_because = controller.stopped_because

    try:
        async with asyncio.timeout(budget_s):
            await climb()
        # Outside the time box: a run whose steps all ran is not partial for its last replies.
        await fleet.drain(budget_s - elapsed())
    except TimeoutError:
        outcome.stopped_because = "budget"
        outcome.partial = True
    except asyncio.CancelledError:  # Ctrl-C: asyncio cancels the run, which keeps what it saw
        task = asyncio.current_task()
        assert task is not None
        task.uncancel()
        outcome.stopped_because = "interrupted"
        outcome.partial = True
    finally:
        _gather(outcome, await fleet.close())
        outcome.elapsed_s = elapsed()
    return outcome


async def run(
    plan: Plan,
    send: Send,
    *,
    slo: LoadSLO,
    max_concurrency: int,
    budget_s: float,
    clock: Clock | None = None,
    on_step: Callable[[StepResult], None] = lambda result: None,
    drifted: Callable[[Sequence[StepResult]], bool] = lambda results: False,
    before: Before = nothing,
) -> Outcome:
    """`run_fleet` with every request sent from this process."""
    clock = clock or MonotonicClock()
    shard = Shard(send, slo=slo, max_concurrency=max_concurrency, clock=clock)
    return await run_fleet(
        plan,
        _Alone(shard),
        slo=slo,
        budget_s=budget_s,
        clock=clock,
        on_step=on_step,
        drifted=drifted,
        before=before,
    )
