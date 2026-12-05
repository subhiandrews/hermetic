"""The routes under /api/audit: read the audit trail and export it. Admin and Owner only.

A Viewer or Developer gets 403 and never sees an event. No route edits or deletes an event: the
only thing that removes any is the retention job (`retention.py`). An export is itself an event
(`audit.exported`), written before the first row leaves.
"""

from __future__ import annotations

import csv
import io
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import StreamingResponse

from hermetic.history.accounts import AuditFilter, AuditRecord, Role
from hermetic.web.auth.models import BIGGEST_ID, AuditEventOut, AuditPageOut
from hermetic.web.auth.network import client_ip
from hermetic.web.auth.permissions import declare, require
from hermetic.web.auth.routes import (
    NO_ACCOUNTS_RESPONSE,
    SESSION_RESPONSES,
    TAG,
    Responses,
    Signed,
    account_state,
)
from hermetic.web.auth.service import Accounts

# What `Sec-Fetch-Site` says a request came from that this one refuses: another site, or another
# origin of the same site (a sibling subdomain is not the dashboard). A request without the
# header (a script, curl) or that is same-origin or typed by the person (`none`) goes through.
FOREIGN_ORIGINS = frozenset({"cross-site", "same-site"})
MAX_PAGE = 200
DEFAULT_PAGE = 50
# A spreadsheet reads a cell that starts with one of these as a formula: a name or an address a
# person chose must not run as one.
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")
CSV_COLUMNS = (
    "id",
    "time",
    "action",
    "actor_id",
    "actor_name",
    "actor_email",
    "target",
    "source_ip",
    "detail",
)

_FILTER_ERRORS: Responses = {
    401: SESSION_RESPONSES[401],
    403: {"description": "A role that is too low: only an Admin or the Owner reads the trail."},
    422: {
        "description": "A filter is not valid (an unknown shape, a number or date out of range)."
    },
}
Person = Annotated[
    int | None,
    Query(ge=1, le=BIGGEST_ID, description="Only events caused by this user id."),
]
Action = Annotated[
    str | None,
    Query(
        min_length=1,
        max_length=64,
        pattern=r"^[a-z0-9_.]+$",
        description="Only this action, such as `run.recorded` or `token.created`.",
    ),
]
Since = Annotated[
    datetime | None, Query(description="Only events at or after this time (UTC if no zone).")
]
Until = Annotated[
    datetime | None, Query(description="Only events before this time (UTC if no zone).")
]


def _utc(moment: datetime | None) -> datetime | None:
    if moment is None:
        return None
    try:
        return moment.astimezone(UTC) if moment.tzinfo else moment.replace(tzinfo=UTC)
    except (OverflowError, ValueError):  # a year at the edge of what a zone shift can hold
        raise HTTPException(422, "a date is out of range") from None


def _filter(person: int | None, action: str | None, since: Since, until: Until) -> AuditFilter:
    return AuditFilter(person=person, action=action, since=_utc(since), until=_utc(until))


def _event(record: AuditRecord) -> AuditEventOut:
    return AuditEventOut(
        id=record.id,
        at=record.created_at,
        action=record.action,
        actor_user_id=record.actor_user_id,
        actor_name=record.actor_name,
        actor_email=record.actor_email,
        target=record.target,
        detail=record.detail,
        source_ip=record.source_ip,
    )


def cell(value: object) -> str:
    """A CSV cell as text, defused: one that would open as a formula gets a leading quote."""
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(FORMULA_STARTS) else text


def csv_row(values: list[object]) -> str:
    out = io.StringIO()
    csv.writer(out, lineterminator="\r\n").writerow([cell(v) for v in values])
    return out.getvalue()


def _csv_values(record: AuditRecord) -> list[object]:
    return [
        record.id,
        record.created_at.isoformat(),
        record.action,
        record.actor_user_id,
        record.actor_name,
        record.actor_email,
        record.target,
        record.source_ip,
        json.dumps(record.detail, sort_keys=True),
    ]


async def _csv(rows: AsyncIterator[AuditRecord]) -> AsyncIterator[str]:
    yield csv_row(list(CSV_COLUMNS))
    async for record in rows:
        yield csv_row(_csv_values(record))


async def _json(rows: AsyncIterator[AuditRecord]) -> AsyncIterator[str]:
    yield "["
    first = True
    async for record in rows:
        yield ("" if first else ",") + _event(record).model_dump_json()
        first = False
    yield "]"


def _source(request: Request, accounts: Accounts) -> str | None:
    return client_ip(request, accounts.trusted_proxy, accounts.proxy_hops)


def add_audit_routes(router: FastAPI) -> None:
    """Declared on the app itself, like the other account routes, so the permission test sees
    them."""

    @router.get(
        "/api/audit",
        tags=[TAG],
        summary="Read the audit trail",
        operation_id="listAudit",
        responses=_FILTER_ERRORS | NO_ACCOUNTS_RESPONSE,
        **declare(require(Role.admin)),
    )
    async def list_audit(
        request: Request,
        context: Signed,
        person: Person = None,
        action: Action = None,
        since: Since = None,
        until: Until = None,
        before: Annotated[
            int | None,
            Query(ge=1, le=BIGGEST_ID, description="The `next_before` of the page before."),
        ] = None,
        limit: Annotated[int, Query(ge=1, le=MAX_PAGE)] = DEFAULT_PAGE,
    ) -> AuditPageOut:
        """Events, newest first, filtered by person, action and date range. Page with
        `next_before`. An event names the person's id, name and email as they are now."""
        accounts = account_state(request)
        found = await accounts.audit(_filter(person, action, since, until), before, limit + 1)
        page = found[:limit]
        more = len(found) > limit
        return AuditPageOut(
            events=[_event(record) for record in page],
            next_before=page[-1].id if more else None,
        )

    @router.get(
        "/api/audit/export",
        tags=[TAG],
        summary="Export the audit trail as CSV or JSON",
        operation_id="exportAudit",
        responses=_FILTER_ERRORS
        | NO_ACCOUNTS_RESPONSE
        | {
            403: {
                "description": "The role is too low, or a browser says the request comes from "
                "another site or another origin of the same site (`Sec-Fetch-Site`): no event "
                "is written."
            },
            200: {
                "description": "Every event that matches, newest first.",
                "content": {
                    "text/csv": {"schema": {"type": "string"}},
                    "application/json": {
                        "schema": {
                            "type": "array",
                            "items": {"$ref": "#/components/schemas/AuditEventOut"},
                        }
                    },
                },
            },
        },
        **declare(require(Role.admin)),
    )
    async def export_audit(
        request: Request,
        context: Signed,
        file_format: Annotated[Literal["csv", "json"], Query(alias="format")] = "csv",
        person: Person = None,
        action: Action = None,
        since: Since = None,
        until: Until = None,
    ) -> StreamingResponse:
        """Everything that matches the filters, as a file. The export is itself an event
        (`audit.exported`), written first. In the CSV a cell that starts with `=`, `+`, `-`,
        `@`, a tab or a carriage return gets a leading single quote, so a name a person chose
        cannot run as a spreadsheet formula. A browser request that says (`Sec-Fetch-Site`) it
        comes from another site or another origin of the same site is refused with 403, and no
        event is written; same-origin and typed-in requests, and clients that send no such
        header, are served."""
        # The session cookie is SameSite=Lax, so a link on another site opens this URL with it,
        # and the export would write its event: a browser says where the request came from.
        if request.headers.get("sec-fetch-site", "").lower() in FOREIGN_ORIGINS:
            raise HTTPException(403, "an export can only be started from the dashboard itself")
        accounts = account_state(request)
        wanted = _filter(person, action, since, until)
        source = _source(request, accounts)
        newest = await accounts.begin_export(context, wanted, file_format, source)
        rows = accounts.export_rows(wanted, newest)
        if file_format == "csv":
            body, media = _csv(rows), "text/csv; charset=utf-8"
        else:
            body, media = _json(rows), "application/json"
        headers: dict[str, Any] = {
            "Content-Disposition": f'attachment; filename="hermetic-audit.{file_format}"'
        }
        return StreamingResponse(body, media_type=media, headers=headers)
