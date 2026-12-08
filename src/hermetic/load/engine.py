"""Running a plan: requests leave at the planned rate, whether or not earlier ones have answered.

The engine knows nothing about HTTP. It is given a `send` that makes one request, and a clock,
so tests need neither a service nor real time. The time box is enforced around the whole run,
so neither a hung request nor a slow step can overrun it; a run cut by it, or interrupted,
still returns what it saw.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import NamedTuple, Protocol

from hermetic.contract.load import MAX_EXEMPLARS, LoadSLO
from hermetic.contract.record import Exchange, NoResponse
from hermetic.load.detect import StepResult, judge
from hermetic.load.profile import RECOVERY, Controller, Plan, Step
from hermetic.load.series import Recorder, error_class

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


class Kept(NamedTuple):
    """A request kept as an exemplar."""

    reason: str
    at_second: int
    reply: Reply


@dataclass
class Outcome:
    results: list[StepResult] = field(default_factory=list)
    recorder: Recorder = field(default_factory=Recorder)
    kept: list[Kept] = field(default_factory=list)
    stopped_because: str = "completed"
    partial: bool = False
    elapsed_s: float = 0


def stall_after(slo: LoadSLO) -> float:
    """How long a request may wait before it counts as hung."""
    return slo.p99_ms / 1000 if slo.p99_ms else STALL_S


class _Run:
    def __init__(
        self,
        send: Send,
        slo: LoadSLO,
        max_concurrency: int,
        clock: Clock,
        on_step: Callable[[StepResult], None],
    ) -> None:
        self._send = send
        self._slo = slo
        self._max_concurrency = max_concurrency
        self._clock = clock
        self._on_step = on_step
        self._stall_s = stall_after(slo)
        self._waiting: set[asyncio.Task[None]] = set()
        self._failures: dict[str, Kept] = {}  # the first of each error class
        self._slowest: tuple[float, Kept] | None = None
        self._faulted = False
        self._origin = clock.now()
        self.outcome = Outcome()

    def elapsed(self) -> float:
        return self._clock.now() - self._origin

    async def climb(self, plan: Plan) -> None:
        controller = Controller(plan)
        step = controller.next()
        index = 0
        while step is not None:
            result = await self._step(index, step)
            self.outcome.results.append(result)
            self._on_step(result)
            step = controller.next(
                broke=bool(result.verdict.broke),
                outage=result.verdict.outage,
                limited=result.verdict.limited,
            )
            index += 1
        self.outcome.stopped_because = controller.stopped_because

    async def drain(self, left_s: float) -> None:
        """Let the last requests answer, but not for ever, and not past the budget."""
        if self._waiting:
            await asyncio.wait(self._waiting, timeout=max(0.0, min(self._stall_s, left_s)))

    async def _step(self, index: int, step: Step) -> StepResult:
        started = self.elapsed()
        end = started + step.seconds
        # A recovery is judged on its second half: the first is the backlog of the load before.
        judged_from = started + step.seconds / 2 if step.phase == RECOVERY else started
        number = 0
        while (due := started + number / step.rps) < end:
            await self._clock.sleep(max(0.0, due - self.elapsed()))
            counted = index if due >= judged_from else SETTLING
            full = len(self._waiting) >= self._max_concurrency
            # Behind its own step's end, the rate was never offered: counted, not sent late.
            if self.elapsed() >= end or full:
                # The service's doing only if the limit was full and the generator was on time:
                # one that is running late lets replies pile up unread, which fills the limit too.
                behind = not full or self.elapsed() - due > BEHIND_S
                self.outcome.recorder.skipped(
                    counted, self.elapsed(), target_rps=step.rps, behind=behind
                )
            else:
                token = self.outcome.recorder.sent(counted, self.elapsed(), target_rps=step.rps)
                task = asyncio.create_task(self._one(token))
                self._waiting.add(task)
                task.add_done_callback(self._waiting.discard)
            number += 1
        await self._clock.sleep(max(0.0, end - self.elapsed()))
        stats = self.outcome.recorder.step_stats(index, self.elapsed(), stall_s=self._stall_s)
        return StepResult(step, int(started), stats, judge(stats, self._slo))

    async def _one(self, token: int) -> None:
        sent_at = self.elapsed()
        try:
            reply = await self._send()
        except Exception as fault:  # a fault of ours or of the client: counted, never lost
            self.outcome.recorder.done(token, self.elapsed(), "other")
            if not self._faulted:  # once: a fault that repeats would flood the log
                self._faulted = True
                _logger.warning("a load request failed: %s", type(fault).__name__)
            return
        at = self.elapsed()
        error = error_class(reply.status, reply.no_response)
        self.outcome.recorder.done(token, at, error)
        if error is not None and error not in self._failures:
            self._failures[error] = Kept(f"first {error}", int(at), reply)
        if self._slowest is None or at - sent_at > self._slowest[0]:
            self._slowest = (at - sent_at, Kept("slowest", int(at), reply))

    async def close(self) -> None:
        for task in list(self._waiting):
            task.cancel()
        await asyncio.gather(*self._waiting, return_exceptions=True)
        kept = list(self._failures.values())[: MAX_EXEMPLARS - 1]
        if self._slowest is not None:
            kept.append(self._slowest[1])
        self.outcome.kept = kept
        self.outcome.elapsed_s = self.elapsed()


async def run(
    plan: Plan,
    send: Send,
    *,
    slo: LoadSLO,
    max_concurrency: int,
    budget_s: float,
    clock: Clock | None = None,
    on_step: Callable[[StepResult], None] = lambda result: None,
) -> Outcome:
    """Run `plan` inside `budget_s`. Cut short by the budget or interrupted, the outcome is
    `partial` and says which."""
    running = _Run(send, slo, max_concurrency, clock or MonotonicClock(), on_step)
    try:
        async with asyncio.timeout(budget_s):
            await running.climb(plan)
        # Outside the time box: a run whose steps all ran is not partial for its last replies.
        await running.drain(budget_s - running.elapsed())
    except TimeoutError:
        running.outcome.stopped_because = "budget"
        running.outcome.partial = True
    except asyncio.CancelledError:  # Ctrl-C: asyncio cancels the run, which keeps what it saw
        task = asyncio.current_task()
        assert task is not None
        task.uncancel()
        running.outcome.stopped_because = "interrupted"
        running.outcome.partial = True
    finally:
        await running.close()
    return running.outcome
