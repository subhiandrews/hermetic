"""The routes of load runs: records of non-functional runs (stress, soak, ...).

Reads are the dashboard's (`DASHBOARD_READ`); sending a run is `INGEST`, with the same tokens
and the same server-side masking as a functional run (see `masking_load`). Only the `LoadStore`
protocol is used. With accounts, who sent a load run is kept with it and written to the audit
trail as `load.recorded`, and a person cannot replace one that someone else recorded.
"""

from __future__ import annotations

import json
import logging
import threading
from collections.abc import Awaitable, Callable
from typing import Annotated, Any, cast

from fastapi import FastAPI, HTTPException, Query, Request, Security
from fastapi import Path as PathParam
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool

from hermetic.contract import SCHEMA_VERSION
from hermetic.contract.load import (
    DEFAULT_LOAD_LIMIT,
    MAX_LOAD_LIMIT,
    LoadBucket,
    LoadExemplar,
    LoadFinding,
    LoadProfile,
    LoadRun,
    LoadSLO,
    LoadSummary,
    ResourceSample,
    summarize_load,
)
from hermetic.contract.record import Exchange, LineMark, LogExcerpt
from hermetic.history.load_store import (
    AttributingLoadStore,
    LoadConflictError,
    LoadNotFoundError,
    LoadStore,
    LoadStoreError,
)
from hermetic.history.store import Attribution, is_valid_run_id
from hermetic.keep import DEFAULT_KEEP, KeepBodies, trim_load
from hermetic.web.app import ErrorBody
from hermetic.web.auth.network import client_ip
from hermetic.web.auth.permissions import DASHBOARD_READ, INGEST, declare
from hermetic.web.auth.service import Accounts, IngestActor
from hermetic.web.body import read_limited
from hermetic.web.errors import ErrorCode, error_body
from hermetic.web.masking import Unmaskable
from hermetic.web.masking_load import mask_load

MAX_LOAD_BYTES = 10 * 1024 * 1024  # the caps bound a run's lists, not its bytes: this does
TAG = "loads"
_logger = logging.getLogger("hermetic.web")
_SERVICE = PathParam(description="The service name.")
_LOAD_ID = PathParam(description="The load run id, unique only within its service.")
_LIMIT_DOC = "The most load runs to return, newest first."
_FIELD_NAMES = frozenset(
    name
    for model in (
        LoadRun,
        LoadProfile,
        LoadSLO,
        LoadBucket,
        ResourceSample,
        LoadFinding,
        LoadExemplar,
        Exchange,
        LogExcerpt,
        LineMark,
    )
    for name in model.model_fields
)
_NO_LOAD: dict[int | str, dict[str, object]] = {
    404: {"description": "No such load run for that service.", "model": ErrorBody}
}
_INGEST_ERRORS: dict[int | str, dict[str, object]] = {
    401: {
        "description": "The bearer token is missing, wrong or revoked; the load run is not stored.",
        "model": ErrorBody,
    },
    403: {
        "description": "Ingest is off: the server has no `HERMETIC_API_TOKEN` and no accounts yet.",
        "model": ErrorBody,
    },
    409: {
        "description": (
            "Someone else recorded a load run with this id, or two saves of it arrived at once; "
            "send it again, and under a new id if that is refused too."
        ),
        "model": ErrorBody,
    },
    413: {"description": "The body is larger than 10 MiB.", "model": ErrorBody},
    422: {
        "description": (
            "The body is not a valid load run, the run's `service` differs from the address, "
            "the `load_id` is not valid, its `schema_version` is newer than the server's, or it "
            "holds more distinct credentials than the server can mask, has an id or time that "
            "holds a credential, has a command line that cannot be read, or no longer fits its "
            "limits once masked. For a bad record "
            "`detail` lists `{loc, msg}` problems (never the input); otherwise it is a message."
        ),
        "model": ErrorBody,
    },
}


def _known(part: str | int) -> str | int:
    """A location element as the client may see it: a declared field or position, else "*"."""
    return part if isinstance(part, int) or part in _FIELD_NAMES else "*"


def _newer_schema(body: bytes) -> int | None:
    """The `schema_version` of a body this server cannot read, when it is newer than its own."""
    try:
        version = json.loads(body).get("schema_version")
    except (ValueError, AttributeError, RecursionError):
        return None
    if isinstance(version, int) and not isinstance(version, bool) and version > SCHEMA_VERSION:
        return version
    return None


def _too_new(version: int) -> str:
    return (
        f"the load run's schema_version is {version}, newer than this server's {SCHEMA_VERSION}: "
        "upgrade the server, or send a record this version can read"
    )


def add_load_routes(
    app: FastAPI,
    loads: LoadStore,
    authorize: Callable[[Request], Awaitable[IngestActor | None]],
    bearer: HTTPBearer,
    accounts: Accounts | None = None,
    keep: KeepBodies = DEFAULT_KEEP,
    save_lock: threading.Lock | None = None,
) -> None:
    @app.exception_handler(LoadNotFoundError)
    async def load_not_found(request: Request, exc: LoadNotFoundError) -> JSONResponse:
        return JSONResponse(error_body("load run not found", ErrorCode.not_found), status_code=404)

    # A file store writes a file: two saves at once must not race. The app passes the lock a
    # purge of this history takes.
    lock = save_lock or threading.Lock()

    def save(run: LoadRun, who: Attribution | None) -> None:
        with lock:
            if who is None:
                loads.save_load(run)
            else:
                cast(AttributingLoadStore, loads).save_load_attributed(run, who)

    @app.get(
        "/api/loads",
        tags=[TAG],
        summary="List the newest load runs of every service",
        operation_id="listLoads",
        **declare(DASHBOARD_READ),
    )
    def list_loads(
        limit: Annotated[int, Query(ge=1, le=MAX_LOAD_LIMIT, description=_LIMIT_DOC)] = (
            DEFAULT_LOAD_LIMIT
        ),
    ) -> list[LoadSummary]:
        """Load run summaries across all services, newest first, capped at `limit`."""
        return loads.list_loads(limit=limit)

    @app.get(
        "/api/services/{service}/loads",
        tags=[TAG],
        summary="List a service's load runs",
        operation_id="listServiceLoads",
        **declare(DASHBOARD_READ),
    )
    def list_service_loads(
        service: Annotated[str, _SERVICE],
        limit: Annotated[int, Query(ge=1, le=MAX_LOAD_LIMIT, description=_LIMIT_DOC)] = (
            DEFAULT_LOAD_LIMIT
        ),
    ) -> list[LoadSummary]:
        """The service's load run summaries, newest first, capped at `limit`. An unknown
        service gives an empty list."""
        return loads.list_loads(service, limit=limit)

    @app.get(
        "/api/services/{service}/loads/{load_id}",
        tags=[TAG],
        summary="Get a whole load run",
        operation_id="getLoad",
        responses=_NO_LOAD,
        **declare(DASHBOARD_READ),
    )
    def get_load(service: Annotated[str, _SERVICE], load_id: Annotated[str, _LOAD_ID]) -> LoadRun:
        """The full record: the series, the findings with their repro steps, the exemplar
        requests and the service's log lines."""
        return loads.get_load(service, load_id)

    @app.post(
        "/api/services/{service}/loads",
        status_code=201,
        tags=[TAG],
        summary="Send a load run to the server",
        operation_id="ingestLoad",
        responses=_INGEST_ERRORS,
        **declare(
            INGEST,
            # Security(bearer) only documents the scheme: `authorize` enforces it.
            dependencies=[Security(bearer)],
            extra={
                "requestBody": {
                    "required": True,
                    "description": "A load run record (at most 10 MiB).",
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/LoadRun"}}
                    },
                }
            },
        ),
    )
    async def ingest_load(service: Annotated[str, _SERVICE], request: Request) -> LoadSummary:
        """Store a load run under `service`. Needs `Authorization: Bearer <token>`. The record's
        `service` must equal the address and its `load_id` must be valid. Credentials in it are
        masked before it is stored. Answers with the run's summary."""
        actor = await authorize(request)  # before the body is read: a stranger costs no body
        body = await read_limited(request, MAX_LOAD_BYTES, "the load run")
        try:
            run = await run_in_threadpool(LoadRun.model_validate_json, body)
        except ValidationError as exc:
            newer = await run_in_threadpool(_newer_schema, body)
            if newer is not None:
                raise HTTPException(422, _too_new(newer)) from exc
            # Only where and what, never the input, which is untrusted and may hold secrets.
            problems: list[dict[str, Any]] = [
                {"loc": [_known(part) for part in e["loc"]], "msg": e["msg"]}
                for e in exc.errors(include_input=False, include_url=False, include_context=False)
            ]
            raise HTTPException(422, problems) from exc
        if run.schema_version > SCHEMA_VERSION:
            raise HTTPException(422, _too_new(run.schema_version))
        if run.service != service:
            raise HTTPException(422, "the load run's service does not match the address")
        if not is_valid_run_id(run.load_id):
            raise HTTPException(422, "the load id is not valid")
        try:
            # What this client leaked must not become everyone's: mask, whoever sent it.
            run = await run_in_threadpool(mask_load, run)
        except Unmaskable as exc:
            raise HTTPException(422, str(exc)) from None
        # After masking, which learns from what is about to go.
        run = await run_in_threadpool(trim_load, run, keep)
        who = None
        if actor is not None and accounts is not None:
            who = Attribution(
                user_id=actor.user_id,
                token_id=actor.token_id,
                source_ip=client_ip(request, accounts.trusted_proxy, accounts.proxy_hops),
                now=accounts.clock(),
            )
        try:
            await run_in_threadpool(save, run, who)  # file I/O must not block the loop
        except LoadConflictError:
            raise HTTPException(
                409,
                "a load run with this id was recorded by someone else, or saved at the same "
                "moment; send it again, and under a new id if that is refused too",
            ) from None
        except LoadStoreError as exc:  # the message can quote stored data: log only the kind
            _logger.warning("load run could not be saved (%s)", type(exc).__name__)
            raise HTTPException(500, "the load run could not be saved") from exc
        return summarize_load(run)
