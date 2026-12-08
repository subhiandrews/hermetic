"""What was sent and what came back: per-second buckets, and the figures of each step.

Times are seconds from the start of the run, handed in by the caller. A request belongs to the
step that sent it. A second counts it as sent when it left, and its latency and error when it
ended.
"""

from __future__ import annotations

import itertools
import math
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field, replace

from hermetic.contract.load import MAX_ITEMS, MAX_SERIES, LoadBucket
from hermetic.contract.record import NoResponse

STALLED = "stalled"  # still unanswered long after it should have been


def error_class(status: int | None, no_response: NoResponse | None = None) -> str | None:
    """The class a request counts as an error under, or None. A 4xx is an answer, not a sign of
    load, except a timeout (408), a refusal for load (429) and a refused credential (401, 403):
    every operation sent had answered with success before the run (`Sender.preflight`)."""
    if no_response is not None:
        return no_response
    if status is not None and (status >= 500 or status in (401, 403, 408, 429)):
        return str(status)
    return None


def percentile(ordered: Sequence[float], share: float) -> float | None:
    """The nearest-rank percentile of an ascending list; None when it is empty."""
    if not ordered:
        return None
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


@dataclass(frozen=True)
class StepStats:
    sent: int
    skipped: int  # due and not sent: too many already waiting, or the generator fell behind
    completed: int  # answered or failed, and the stalled ones
    errors: dict[str, int]
    p50_ms: float | None
    p95_ms: float | None
    p99_ms: float | None
    behind: int = 0  # of `skipped`: the generator's doing, not the service's

    @property
    def error_rate(self) -> float:
        return sum(self.errors.values()) / self.completed if self.completed else 0.0


@dataclass
class Tally:
    """The raw figures of a step or a second. Plain data, so a worker can send it back."""

    sent: int = 0
    skipped: int = 0
    behind: int = 0
    completed: int = 0
    in_flight: int = 0
    target_rps: float = 0
    latencies: list[float] = field(default_factory=list)
    errors: Counter[str] = field(default_factory=Counter)

    def add(self, latency_ms: float, error: str | None) -> None:
        self.completed += 1
        self.latencies.append(latency_ms)
        if error is not None:
            self.errors[error] += 1


def stats_of(tallies: Sequence[Tally]) -> StepStats:
    """The figures of the tallies together: one step as each sender of it saw it."""
    latencies = sorted(itertools.chain.from_iterable(t.latencies for t in tallies))
    errors: Counter[str] = Counter()
    for tally in tallies:
        errors.update(tally.errors)
    return StepStats(
        sent=sum(t.sent for t in tallies),
        skipped=sum(t.skipped for t in tallies),
        behind=sum(t.behind for t in tallies),
        completed=sum(t.completed for t in tallies),
        errors=dict(errors),
        p50_ms=percentile(latencies, 0.50),
        p95_ms=percentile(latencies, 0.95),
        p99_ms=percentile(latencies, 0.99),
    )


class Recorder:
    def __init__(self) -> None:
        self._seconds: dict[int, Tally] = {}
        self._steps: dict[int, Tally] = {}
        self._waiting: dict[int, tuple[int, float]] = {}  # token -> (step, sent at)
        self._tokens = 0

    def sent(self, step: int, at: float, *, target_rps: float) -> int:
        """Note a request as sent; the token is handed back to `done`."""
        self._tokens += 1
        self._waiting[self._tokens] = (step, at)
        second = self._second(at)
        second.sent += 1
        second.target_rps = target_rps
        second.in_flight = max(second.in_flight, len(self._waiting))
        self._step(step).sent += 1
        return self._tokens

    def skipped(self, step: int, at: float, *, target_rps: float, behind: bool = False) -> None:
        """Note a request that was due and not sent; `behind` when the generator was the cause."""
        self._second(at).target_rps = target_rps
        tally = self._step(step)
        tally.skipped += 1
        tally.behind += behind

    def done(self, token: int, at: float, error: str | None = None) -> None:
        step, sent_at = self._waiting.pop(token)
        latency_ms = (at - sent_at) * 1000
        self._second(at).add(latency_ms, error)
        self._step(step).add(latency_ms, error)

    def step_tally(self, step: int, now: float, *, stall_s: float) -> Tally:
        """The step's figures at `now`. Its requests still waiting after `stall_s` count as
        errors that took at least that long, so a service that hangs does not look healthy."""
        tally = self._step(step)
        ages = [
            (now - sent_at) * 1000
            for waiting_step, sent_at in self._waiting.values()
            if waiting_step == step and now - sent_at > stall_s
        ]
        errors = Counter(tally.errors)
        if ages:
            errors[STALLED] = len(ages)
        return replace(
            tally,
            completed=tally.completed + len(ages),
            latencies=tally.latencies + ages,
            errors=errors,
        )

    def step_stats(self, step: int, now: float, *, stall_s: float) -> StepStats:
        return stats_of([self.step_tally(step, now, stall_s=stall_s)])

    def seconds(self) -> dict[int, Tally]:
        return self._seconds

    def merge(self, seconds: dict[int, Tally]) -> None:
        """Add what another sender saw of the same run, second by second."""
        for second, other in seconds.items():
            tally = self._seconds.setdefault(second, Tally())
            tally.sent += other.sent
            tally.completed += other.completed
            tally.in_flight += other.in_flight
            tally.target_rps = max(tally.target_rps, other.target_rps)  # each holds the total
            tally.latencies += other.latencies
            tally.errors.update(other.errors)

    def buckets(self) -> tuple[list[LoadBucket], int]:
        """One bucket a second from the start, quiet seconds included, cut to the record's cap;
        and how many were left out. A quiet second keeps the rate last asked for and shows what
        was still waiting."""
        total = max(self._seconds, default=-1) + 1
        buckets = []
        waiting, target_rps = 0, 0.0  # carried from one second into the next
        for second in range(min(total, MAX_SERIES)):
            tally = self._seconds.get(second, Tally())
            latencies = sorted(tally.latencies)
            target_rps = tally.target_rps or target_rps
            in_flight = max(tally.in_flight, waiting)
            waiting += tally.sent - tally.completed
            buckets.append(
                LoadBucket(
                    second=second,
                    sent=tally.sent,
                    completed=tally.completed,
                    p50_ms=percentile(latencies, 0.50),
                    p95_ms=percentile(latencies, 0.95),
                    p99_ms=percentile(latencies, 0.99),
                    errors=_capped(tally.errors),
                    in_flight=in_flight,
                    target_rps=target_rps,
                )
            )
        return buckets, max(0, total - MAX_SERIES)

    def _second(self, at: float) -> Tally:
        return self._seconds.setdefault(int(at), Tally())

    def _step(self, step: int) -> Tally:
        return self._steps.setdefault(step, Tally())


def _capped(errors: Counter[str]) -> dict[str, int]:
    """The error classes, the rarest folded into `other` past the record's cap."""
    if len(errors) <= MAX_ITEMS:
        return dict(errors)
    ranked = errors.most_common()
    kept = dict(ranked[: MAX_ITEMS - 1])
    kept["other"] = kept.get("other", 0) + sum(count for _, count in ranked[MAX_ITEMS - 1 :])
    return kept
