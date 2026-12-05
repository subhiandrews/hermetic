"""Throttling that never locks a person out.

Sign-in failures are counted per (account, source IP): the pauses grow, and the fifth failure from
one source pauses that source for 15 minutes. A source is one address (an IPv6 /56 network counts
as one), as the proxy settings report it. Another source is unaffected, so a stranger on a
different address cannot lock the Owner out by failing on purpose; but anyone behind the same
source address as the Owner (a shared NAT, or every visitor when the proxy chain is not configured
to pass the client's address on: see `--proxy-hops`) can pause the Owner's sign-in from that source
with five wrong passwords, again and again. An Owner on another source is unaffected. A second
counter per account, across every source, only adds a delay (at most a minute), so guessing from
many addresses is slowed without a hard lock, and it never holds an Owner who is signing in from a
source they have signed in from before: that delay is skipped for a "known source", a (account,
source) pair that has had a right password (so only someone who had the password can become one).
The memory of known sources is small (eight per account, the least recently signed-in one goes)
and per process, so it is empty after a restart. The cost: during a distributed guessing attack
the Owner's first sign-in from a new source can wait up to a minute (the cap above). A known
source is still held by its own per-(account, source) pause and by the per-source counter below.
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
KNOWN_PER_ACCOUNT = 8  # sources remembered per account as having signed in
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
        # account -> sources that had a right password, least recently signed in first. Only
        # `succeeded` adds to it, so a guesser cannot enter without the password.
        self._known: OrderedDict[str, OrderedDict[str, None]] = OrderedDict()

    def wait(self, account: str, source: str) -> float:
        """Seconds to wait before this (account, source) may try again; 0 when it may. The
        account-wide delay does not apply to a source that has signed in on this account."""
        now = self._clock()
        pair = (account, source)
        everyone = None if source in self._known.get(account, ()) else self._accounts.get(account)
        found = (self._sources.get(pair), everyone, self._origins.get(source))
        paused = max((c.until for c in found if c is not None), default=0.0) - now
        return max(paused, 0.0)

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
        attempt from the source's count (other addresses it tried stay counted). The source is
        remembered as known for this account."""
        sources = self._known.get(account)
        if sources is None:
            if len(self._known) >= self._max:
                self._known.popitem(last=False)
            sources = self._known[account] = OrderedDict()
        self._known.move_to_end(account)
        sources[source] = None
        sources.move_to_end(source)
        if len(sources) > KNOWN_PER_ACCOUNT:
            sources.popitem(last=False)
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
