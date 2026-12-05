"""Throttling that never locks a person out.

Sign-in failures are counted per (account, source IP): the pauses grow, and the fifth failure from
one source pauses that source for 15 minutes. Another source is unaffected, so a stranger cannot
lock the Owner out by failing on purpose. A second counter per account, across every source, only
adds a delay (at most a minute), so guessing from many addresses is slowed without a hard lock.
A third counter per source, across every address, delays a source that tries many addresses (the
same bound, so cycling through made-up addresses does not dodge the per-account limits). Unknown
addresses are counted exactly like known ones, so the reply tells nothing about who has an
account.

An attempt is counted when it starts, before the slow password check, and taken back when the
password turns out right, so concurrent guesses cannot all slip through before the first failure
is recorded.

State is in memory, bounded, and per process: `hermetic serve` runs one. The clock is injected.
A full table never drops an entry whose pause is still running (that would let a flood of made-up
addresses clear the pause it is under): it drops the least recently seen entry whose pause is
over, and when every entry is paused a new key is answered as throttled.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Hashable
from dataclasses import dataclass
from typing import Literal

SOURCE_PAUSES = (0.0, 1.0, 2.0, 4.0, 900.0)  # seconds after the 1st, 2nd, ... 5th attempt
ACCOUNT_FREE = 10  # attempts across all sources before the per-account delay starts
ORIGIN_FREE = 30  # attempts from one source, across all addresses, before its delay starts
ACCOUNT_MAX_DELAY = 60.0
SOURCE_FORGET = 24 * 3600.0  # a quiet source is forgotten after a day
ACCOUNT_FORGET = 3600.0  # the account and per-source counters after an hour of no attempts
MAX_ENTRIES = 10_000
_MAX_DOUBLINGS = 10  # 2 ** 10 is past the cap; bounding the exponent keeps the float finite

Throttled = Literal["source", "account", "origin"]


@dataclass
class _Count:
    failures: int = 0
    until: float = 0.0  # attempts before this moment are refused
    last: float = 0.0


def _delay(over: int) -> float:
    """The delay after `over` attempts past the free ones: doubling from a second, capped."""
    if over <= 0:
        return 0.0
    return min(2.0 ** min(over - 1, _MAX_DOUBLINGS), ACCOUNT_MAX_DELAY)


def _evictable(table: OrderedDict[Hashable, _Count], now: float) -> Hashable | None:
    """The least recently seen key whose pause is over, or None when every entry is paused."""
    return next((key for key, entry in table.items() if entry.until <= now), None)


def _room(table: OrderedDict[Hashable, _Count], key: Hashable, now: float, limit: int) -> float:
    """0 when `key` can be tracked (it is, or there is or can be made room); otherwise the
    seconds until the first pause in a table full of pauses ends."""
    if key in table or len(table) < limit or _evictable(table, now) is not None:
        return 0.0
    return min(entry.until for entry in table.values()) - now


def _touch(table: OrderedDict[Hashable, _Count], key: Hashable, now: float, limit: int) -> _Count:
    """The entry for `key`, made if new (dropping the least recently seen unpaused one when the
    table is full) and marked most recently seen. `_room` said there is room."""
    entry = table.get(key)
    if entry is None:
        if len(table) >= limit:
            del table[_evictable(table, now)]
        entry = table[key] = _Count()
    table.move_to_end(key)
    return entry


class SignInThrottle:
    def __init__(self, clock: Callable[[], float], max_entries: int = MAX_ENTRIES) -> None:
        self._clock = clock
        self._max = max_entries
        self._sources: OrderedDict[Hashable, _Count] = OrderedDict()  # (account, source)
        self._accounts: OrderedDict[Hashable, _Count] = OrderedDict()
        self._origins: OrderedDict[Hashable, _Count] = OrderedDict()  # source, any address

    def wait(self, account: str, source: str) -> float:
        """Seconds to wait before this (account, source) may try again; 0 when it may."""
        now = self._clock()
        pair = (account, source)
        found = (self._sources.get(pair), self._accounts.get(account), self._origins.get(source))
        paused = max((c.until for c in found if c is not None), default=0.0) - now
        return max(
            paused,
            _room(self._sources, pair, now, self._max),
            _room(self._accounts, account, now, self._max),
            _room(self._origins, source, now, self._max),
            0.0,
        )

    def attempt(self, account: str, source: str) -> Throttled | None:
        """Count an attempt, call it right after `wait` said 0 and before any `await`. Says which
        limit it started a pause at, if any (once per pause). `succeeded` takes it back."""
        now = self._clock()
        mine = _touch(self._sources, (account, source), now, self._max)
        if now - mine.last > SOURCE_FORGET:
            mine.failures = 0
        mine.failures += 1
        mine.last = now
        pause = SOURCE_PAUSES[min(mine.failures, len(SOURCE_PAUSES)) - 1]
        mine.until = now + pause

        everyone = _touch(self._accounts, account, now, self._max)
        if now - everyone.last > ACCOUNT_FORGET:
            everyone.failures = 0
        everyone.failures += 1
        everyone.last = now
        over = everyone.failures - ACCOUNT_FREE
        everyone.until = now + _delay(over)

        origin = _touch(self._origins, source, now, self._max)
        if now - origin.last > ACCOUNT_FORGET:
            origin.failures = 0
        origin.failures += 1
        origin.last = now
        origin_over = origin.failures - ORIGIN_FREE
        origin.until = now + _delay(origin_over)

        if pause == SOURCE_PAUSES[-1]:
            return "source"
        if over == 1:
            return "account"
        return "origin" if origin_over == 1 else None

    def succeeded(self, account: str, source: str) -> None:
        """The password was right: forget this pair and the account's count, and take back the
        attempt from the source's count (other addresses it tried stay counted)."""
        self._sources.pop((account, source), None)
        self._accounts.pop(account, None)
        origin = self._origins.get(source)
        if origin is not None and origin.failures > 0:
            origin.failures -= 1
            if origin.failures <= ORIGIN_FREE:
                origin.until = 0.0


@dataclass
class _Window:
    hits: list[float]
    until: float = 0.0  # while the entry is at its limit: when the oldest hit leaves the window


class RateLimiter:
    """At most `limit` hits per key in a sliding `window` of seconds; used for the resend, reset
    and registration routes, whose replies are the same for every address. A full table keeps
    the keys that are at their limit and drops the least recently seen of the others; when all
    are at their limit a new key is told to wait."""

    def __init__(self, clock: Callable[[], float], max_entries: int = MAX_ENTRIES) -> None:
        self._clock = clock
        self._max = max_entries
        self._hits: OrderedDict[Hashable, _Window] = OrderedDict()

    def hit(self, key: Hashable, limit: int, window: float) -> float:
        """Count a request. Seconds until one is allowed again when over the limit, else 0."""
        now = self._clock()
        entry = self._hits.get(key)
        if entry is None:
            if len(self._hits) >= self._max:
                victim = next((k for k, w in self._hits.items() if w.until <= now), None)
                if victim is None:
                    return min(w.until for w in self._hits.values()) - now
                del self._hits[victim]
            entry = self._hits[key] = _Window([])
        self._hits.move_to_end(key)
        recent = [t for t in entry.hits if now - t < window]
        if len(recent) >= limit:
            entry.hits = recent
            entry.until = recent[0] + window
            return entry.until - now
        recent.append(now)
        entry.hits = recent
        entry.until = recent[0] + window if len(recent) >= limit else 0.0
        return 0.0
