"""One line for a run whose failures are mostly refusals, so it is not read as 28 bugs."""

from __future__ import annotations

from hermetic.contract.record import (
    RESPONSE_CHECK_PREFIX,
    SERVICE_CHECK_PREFIX,
    AuthUse,
    Exchange,
    RunRecord,
)

REFUSED = (401, 403)
MIN_REFUSED = 2  # one refused test is a finding about that test, not about the run


def auth_notice(record: RunRecord) -> str | None:
    """Say so when most failed tests were last refused with 401 or 403, and what was sent.

    Tests that expect a refusal and pass are not counted: only failures are. The text is plain,
    and the caller escapes it for its own format; the names it holds come from the record.
    """
    broken = [
        r
        for r in record.results
        if r.status in ("failed", "error")
        and not r.test_id.startswith((RESPONSE_CHECK_PREFIX, SERVICE_CHECK_PREFIX))
    ]
    refused = [r for r in broken if r.exchanges and _refused_with_credential(r.exchanges[-1])]
    if len(refused) < MIN_REFUSED or len(refused) * 2 <= len(broken):
        return None
    head = f"{len(refused)} of {len(broken)} failures were refused with 401 or 403"
    if record.unauthenticated:
        return f"{head}, and this run used --no-auth, so no credential was sent."
    if record.auth:
        sent = "; ".join(_describe(use) for use in record.auth)
        return (
            f"{head}, although a credential was sent ({sent}). "
            "Check that it is valid and allowed to call these operations."
        )
    return (
        f"{head}, and no credential was sent. Pass --auth, or --no-auth if the service needs none."
    )


def _refused_with_credential(exchange: Exchange) -> bool:
    """A refusal of a request that was meant to carry the run's credential, if any.

    One from `hermetic_anonymous` sent none on purpose, so it says nothing about the run's.
    """
    return exchange.status_code in REFUSED and not exchange.anonymous


def _describe(use: AuthUse) -> str:
    """`bearer from API_TOKEN`: the kind and the variables, never a value."""
    where = f" {use.name}" if use.name else ""
    via = f" via {use.token_origin}" if use.token_origin else ""
    who = f" (identity {use.identity})" if use.identity else ""
    names = (
        f" from {', '.join(use.variables)}" if use.variables else ""
    )  # a login body may use none
    made = ", its user made by --setup in this run" if use.provisioned else ""
    return f"{use.scheme}{where}{names}{via}{who}{made}"
