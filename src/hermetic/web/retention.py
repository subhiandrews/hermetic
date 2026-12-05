"""The audit retention job: remove events older than the retention, at startup and then daily.

It runs in the server process (`hermetic serve` runs one), started by the app's lifespan. The
clock is the one `Accounts` was given, so a test moves time instead of waiting for it. The job
logs how many events went and never what they held; a database failure is logged as its kind and
the job tries again at the next turn, it does not stop the server.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

from hermetic.history.accounts import AccountError
from hermetic.web.auth.service import Accounts

DAY = 24 * 3600.0

_logger = logging.getLogger("hermetic.web")


async def purge_once(accounts: Accounts) -> int:
    """One pass: the number of events removed (0 when it could not read the database)."""
    try:
        removed = await accounts.purge_audit()
    except AccountError as exc:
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
