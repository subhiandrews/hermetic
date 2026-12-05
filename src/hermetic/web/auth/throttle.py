"""Throttling that never locks a person out.

Sign-in failures are counted per (account, source IP): the pauses grow, and the fifth failure from
one source pauses that source for 15 minutes. A source is one address (an IPv6 /56 network counts
as one), as the proxy settings report it. Another source is unaffected, so a stranger on a
different address cannot lock the Owner out by failing on purpose; but anyone behind the same
source address as the Owner (a shared NAT, or every visitor when the proxy chain is not configured
to pass the client's address on: see `--proxy-hops`) can pause the Owner's sign-in from that source
with five wrong passwords, again and again. An Owner on another source is unaffected. A second
counter per account, across every source, adds a delay (at most a minute), but only to a source
that has already failed on that account (an entry for that (account, source) with failures), and
the delay counts from that source's own last attempt, so attempts from other sources can never push
it later. A
source with no failures on the account, including the Owner's fresh one (a new device, a new
network, a restart), is never held by it, so attackers rotating sources cannot keep the delay
renewing against the Owner and cannot lock the Owner out. The accepted residual risk: guessing
across many fresh sources is bounded only by the per-source limits, the 12-character password
minimum and the decoy cost, since each fresh source gets its first attempts unslowed: a routed /48
(256 sources) can make on the order of a thousand guesses an hour against one account.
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
over. When every entry is paused, a new key is not tracked at all and gets the normal answer
(no pause of its own, the delays of the other counters still apply): it is never refused for
want of room, so filling the tables with paused entries cannot lock the Owner out of signing in
from a new address. The cost is that a key seen then is not counted; filling a table takes ten
thousand keys each at its own pause, every failure behind an argon2 check.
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


def _touch(table: OrderedDict[Hashable, _Count], key: Hashable, now: float, limit: int) -> _Count:
    """The entry for `key`, made if new (dropping the least recently seen unpaused one when the
    table is full) and marked most recently seen. When the table is full of pauses a new key
    gets an entry that is not kept."""
    entry = table.get(key)
    if entry is None:
        entry = _Count()
        if len(table) < limit:
            table[key] = entry
        else:
            victim = _evictable(table, now)
            if victim is None:
                return entry
            del table[victim]
            table[key] = entry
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
        """Seconds to wait before this (account, source) may try again; 0 when it may. The
        account-wide delay applies only to a source that has failures of its own on this account
        (and not a day old: `attempt` forgets those too), and it is counted from that source's own
        last attempt, so attempts from other sources can never push it later."""
        now = self._clock()
        mine = self._sources.get((account, source))
        until = [c.until for c in (mine, self._origins.get(source)) if c is not None]
        if mine is not None and mine.failures > 0 and now - mine.last <= SOURCE_FORGET:
            everyone = self._accounts.get(account)
            if everyone is not None and now - everyone.last <= ACCOUNT_FORGET:
                until.append(mine.last + _delay(everyone.failures - ACCOUNT_FREE))
        return max(max(until, default=0.0) - now, 0.0)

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
        # Only an eviction guard: `wait` counts from the source's own last attempt and ignores it,
        # but a full table must never drop an account entry whose delay is still running.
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
    are at their limit a new key is told to wait (so a table is only ever filled by many keys
    each at its limit; callers check the per-source limit first, in a table of its own, which
    caps the keys one source can add to the others)."""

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
