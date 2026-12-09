"""One line for a run whose target's certificate was rejected, so it is not read as an outage."""

from __future__ import annotations

from hermetic.contract.record import RunRecord
from hermetic.tls_checks import CERTIFICATE_ID


def tls_notice(record: RunRecord) -> str | None:
    """Why the certificate check failed, to be said before the failures it explains.

    Such a run sends no test or probe, so this is why it has no test results. The text is plain,
    and the caller escapes it for its own format.
    """
    return next(
        (r.message for r in record.results if r.test_id == CERTIFICATE_ID and r.status == "failed"),
        None,
    )
