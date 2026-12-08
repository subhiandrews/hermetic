"""The retention jobs: remove audit events, and run and load records, older than their retention,
at startup and then daily.

They run in the server process (`hermetic serve` runs one), started by the app's lifespan. The
audit job uses the clock `Accounts` was given and a pass over the records takes a `clock`, so a
test moves time instead of waiting for it. A job logs how many events or records went and never
what they held; any failure of a pass (the history, or something unexpected) is logged as its
kind and the job tries again at the next turn, on the same schedule, it does not stop the server.
Only cancellation ends it.
"""

from __future__ import annotations

import asyncio
import logging
import threading
from collections.abc import Awaitable, Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from starlette.concurrency import run_in_threadpool

from hermetic.history.store import PurgingStore
from hermetic.web.auth.service import Accounts

DAY = 24 * 3600.0

_logger = logging.getLogger("hermetic.web")


async def purge_once(accounts: Accounts) -> int:
    """One pass: the number of events removed (0 when it failed: the log says the kind of error,
    never its message, which could hold a query or a value)."""
    try:
        removed = await accounts.purge_audit()
    except Exception as exc:  # any: a dead job would leave the trail growing, unseen
        _logger.warning("audit retention could not run (%s)", type(exc).__name__)
        return 0
    if removed:
        _logger.info(
            "audit retention removed %d events older than %d days",
            removed,
            accounts.audit_retention_days,
        )
    return removed


async def run_retention(
    accounts: Accounts,
    every: float = DAY,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Purge now, then every `every` seconds, until cancelled."""
    while True:
        await purge_once(accounts)
        await sleep(every)


@dataclass(frozen=True)
class Purged:
    """A history to remove old records from, and the lock its saves take, if it needs one."""

    name: str  # "run" or "load run", for the log
    store: PurgingStore
    lock: threading.Lock | None = None


def _purge(target: Purged, cutoff: datetime) -> int:
    with target.lock or nullcontext():
        return target.store.purge_before(cutoff)


def _now() -> datetime:
    return datetime.now(UTC)


async def purge_records_once(
    targets: Sequence[Purged], days: int, clock: Callable[[], datetime] = _now
) -> None:
    """One pass over every history; one that fails does not keep the others from being done."""
    cutoff = clock() - timedelta(days=days)
    for target in targets:
        try:
            removed = await run_in_threadpool(_purge, target, cutoff)
        except Exception as exc:  # any: a dead job would leave the history growing, unseen
            _logger.warning("%s retention could not run (%s)", target.name, type(exc).__name__)
            continue
        if removed:
            _logger.info(
                "%s retention removed %d records older than %d days", target.name, removed, days
            )


async def run_record_retention(
    targets: Sequence[Purged],
    days: int,
    every: float = DAY,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Purge now, then every `every` seconds, until cancelled."""
    while True:
        await purge_records_once(targets, days)
        await sleep(every)
