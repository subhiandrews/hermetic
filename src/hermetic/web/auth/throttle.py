"""Throttling that never locks a person out.

Sign-in failures are counted per (account, source IP): the pauses grow, and the fifth failure from
one source pauses that source for 15 minutes. Another source is unaffected, so a stranger cannot
lock the Owner out by failing on purpose. A second counter per account, across every source, only
adds a delay (at most a minute), so guessing from many addresses is slowed without a hard lock.
Unknown addresses are counted exactly like known ones, so the reply tells nothing about who has
an account.

State is in memory, bounded, and per process: `hermetic serve` runs one. The clock is injected.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Literal

SOURCE_PAUSES = (0.0, 1.0, 2.0, 4.0, 900.0)  # seconds after the 1st, 2nd, ... 5th failure
ACCOUNT_FREE = 10  # failures across all sources before the per-account delay starts
ACCOUNT_MAX_DELAY = 60.0
SOURCE_FORGET = 24 * 3600.0  # a quiet source is forgotten after a day
ACCOUNT_FORGET = 3600.0  # the account counter after an hour of no failures
MAX_ENTRIES = 10_000

Throttled = Literal["source", "account"]


@dataclass
class _Count:
    failures: int = 0
    until: float = 0.0  # attempts before this moment are refused
    last: float = 0.0


def _trim(entries: dict[Hashable, _Count], now: float, forget: float, limit: int) -> None:
    """Keep the table bounded: drop what is forgotten, then the oldest, so a flood of made-up
    addresses cannot grow it without end."""
    if len(entries) <= limit:
        return
    for key in [k for k, v in entries.items() if now - v.last > forget]:
        del entries[key]
    while len(entries) > limit:
        del entries[next(iter(entries))]


class SignInThrottle:
    def __init__(self, clock: Callable[[], float], max_entries: int = MAX_ENTRIES) -> None:
        self._clock = clock
        self._max = max_entries
        self._sources: dict[Hashable, _Count] = {}
        self._accounts: dict[Hashable, _Count] = {}

    def wait(self, account: str, source: str) -> float:
        """Seconds to wait before this (account, source) may try again; 0 when it may."""
        now = self._clock()
        source_count = self._sources.get((account, source))
        account_count = self._accounts.get(account)
        until = max(
            source_count.until if source_count else 0.0,
            account_count.until if account_count else 0.0,
        )
        return max(until - now, 0.0)

    def failed(self, account: str, source: str) -> Throttled | None:
        """Count a failure. Says which limit it started a pause at, if any (once per pause)."""
        now = self._clock()
        key = (account, source)
        mine = self._sources.setdefault(key, _Count())
        if now - mine.last > SOURCE_FORGET:
            mine.failures = 0
        mine.failures += 1
        mine.last = now
        pause = SOURCE_PAUSES[min(mine.failures, len(SOURCE_PAUSES)) - 1]
        mine.until = now + pause
        _trim(self._sources, now, SOURCE_FORGET, self._max)

        everyone = self._accounts.setdefault(account, _Count())
        if now - everyone.last > ACCOUNT_FORGET:
            everyone.failures = 0
        everyone.failures += 1
        everyone.last = now
        over = everyone.failures - ACCOUNT_FREE
        everyone.until = now + (min(2.0 ** (over - 1), ACCOUNT_MAX_DELAY) if over > 0 else 0.0)
        _trim(self._accounts, now, ACCOUNT_FORGET, self._max)

        if pause == SOURCE_PAUSES[-1]:
            return "source"
        return "account" if over == 1 else None

    def succeeded(self, account: str, source: str) -> None:
        self._sources.pop((account, source), None)
        self._accounts.pop(account, None)


class RateLimiter:
    """At most `limit` hits per key in a sliding `window` of seconds; used for the resend, reset
    and registration routes, whose replies are the same for every address."""

    def __init__(self, clock: Callable[[], float], max_entries: int = MAX_ENTRIES) -> None:
        self._clock = clock
        self._max = max_entries
        self._hits: dict[Hashable, list[float]] = {}

    def hit(self, key: Hashable, limit: int, window: float) -> float:
        """Count a request. Seconds until one is allowed again when over the limit, else 0."""
        now = self._clock()
        recent = [t for t in self._hits.get(key, []) if now - t < window]
        if len(recent) >= limit:
            self._hits[key] = recent
            return recent[0] + window - now
        recent.append(now)
        self._hits[key] = recent
        while len(self._hits) > self._max:
            del self._hits[next(iter(self._hits))]
        return 0.0
