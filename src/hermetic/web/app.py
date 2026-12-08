"""The API behind the web UI: the run history as JSON under /api and an endpoint that accepts runs
from `hermetic run` (with a shared or personal API token). The UI is the separate `frontend/`
app."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import secrets
import threading
import traceback
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, Any, cast

from fastapi import FastAPI, HTTPException, Query, Request, Response, Security
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, PlainTextResponse
from fastapi.security import HTTPBearer
from pydantic import BaseModel, Field, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from hermetic.contract import API_VERSION as CONTRACT_API_VERSION
from hermetic.contract import SCHEMA_VERSION
from hermetic.contract.coverage import RunCoverage, spec_coverage_problems
from hermetic.contract.record import DEFAULT_RESULT_LIMIT, MAX_RESULT_LIMIT
from hermetic.history import (
    Cause,
    Exchange,
    FailedCurls,
    GenerationUsage,
    ResultNotFoundError,
    ResultsPage,
    RunCanary,
    RunConflictError,
    RunNotFoundError,
    RunRecord,
    RunStore,
    RunStoreError,
    RunSummary,
    ServiceSummary,
    SuiteChange,
    TestResult,
    TestStatus,
    is_valid_run_id,
    summarize,
)
from hermetic.history.accounts import AccountError
from hermetic.history.load_store import LoadStore
from hermetic.history.store import AttributingRunStore, Attribution, PurgingStore
from hermetic.keep import DEFAULT_KEEP, KeepBodies, trim_run
from hermetic.net import LOOPBACK_NAMES
from hermetic.web.auth.audit_routes import add_audit_routes
from hermetic.web.auth.member_routes import add_member_routes
from hermetic.web.auth.models import REQUEST_MODELS
from hermetic.web.auth.network import SESSION_COOKIE, client_ip
from hermetic.web.auth.permissions import DASHBOARD_READ, INGEST, declare
from hermetic.web.auth.routes import add_account_routes
from hermetic.web.auth.service import Accounts, IngestActor
from hermetic.web.auth.token_routes import add_token_routes
from hermetic.web.body import read_limited
from hermetic.web.errors import ErrorCode, Refusal, error_body, error_code
from hermetic.web.masking import Unmaskable, mask_record
from hermetic.web.retention import Purged, run_record_retention, run_retention

LOOPBACK_HOSTS = tuple(f"[{n}]" if ":" in n else n for n in LOOPBACK_NAMES)  # as in a Host header
WILDCARD = "*"
DEFAULT_RUN_LIMIT = 200
MAX_RUN_LIMIT = 10_000
MAX_INGEST_BYTES = 10 * 1024 * 1024  # a run with every exchange recorded is far below this

API_VERSION = str(CONTRACT_API_VERSION)  # of the HTTP API in docs/api/openapi.json

_DESCRIPTION = """\
The run history behind the Hermetic dashboard: services, their runs, the results of a run and
the curl commands that reproduce its failures. Everything under `/api` is JSON.

Accounts. A server on a database history keeps accounts. Until the first one is registered
(setup mode) reads are open, as on a server with no accounts; after that every read needs a
session (a cookie set by `POST /api/auth/sign-in`, with the CSRF token sent back in
`X-CSRF-Token` on state-changing requests). Each operation's minimum access is its `x-access`
(`public`, `authenticated`, `api-token`, or a role).

Sending a run (`POST`) needs a bearer token: a personal API token (made by a Developer, an
Admin or the Owner at `POST /api/tokens`, which can only record runs) or the shared token the
server was started with (`HERMETIC_API_TOKEN`, deprecated, accepted until the Owner turns it
off). A server with neither configured and no accounts has ingest off. The server masks
credentials in every record it is sent before storing it. Every response carries
`Cache-Control: no-store` and the security headers; a request whose `Host` header is not on the
server's allowed list is refused with 421.
"""

_TAGS = [
    {"name": "services", "description": "Services and their newest runs."},
    {"name": "runs", "description": "Runs of a service, and sending a run to the server."},
    {"name": "results", "description": "The results of one run and of one test."},
    {
        "name": "loads",
        "description": "Load runs: stress, soak and other non-functional runs of a service.",
    },
    {"name": "failures", "description": "Reproduction commands for a run's failed tests."},
    {"name": "coverage", "description": "What a run covered, read without the whole run."},
    {
        "name": "accounts",
        "description": "Registration, sign-in and sessions, password reset and change.",
    },
]

_logger = logging.getLogger("hermetic.web")
_SECURITY_HEADERS = {
    # Nothing from another origin and no framing. The UI's own server sends its own policy.
    "Content-Security-Policy": (
        "default-src 'self'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
}


class ErrorBody(BaseModel):
    """The body of every error answer under /api: a reason for a person, and a stable code."""

    detail: str | list[dict[str, Any]] = Field(
        description="Why, written for a person and free to change: never match on it. A 422 "
        "may list its problems as `{loc, msg}` objects instead, or give a string."
    )
    code: ErrorCode = Field(
        description="What kind of error, stable across releases. Match on this, not on "
        "`detail`. A status with nothing more specific gets its generic code (`unauthenticated`, "
        "`forbidden`, `not_found`, `conflict`, `too_large`, `validation`, `throttled`, "
        "`unavailable`, `error`)."
    )


_COMMON_ERRORS: dict[int | str, dict[str, object]] = {
    421: {
        "description": "The `Host` header is not one the server answers to (plain text).",
        "content": {"text/plain": {"example": "unexpected Host header"}},
    },
    500: {
        "description": "The history could not be read, or an unexpected error.",
        "model": ErrorBody,
    },
}
_NO_RUN: dict[int | str, dict[str, object]] = {
    404: {"description": "No such run for that service.", "model": ErrorBody}
}
_NO_RESULT: dict[int | str, dict[str, object]] = {
    404: {"description": "No such run, or no such test in it.", "model": ErrorBody}
}
_INGEST_ERRORS: dict[int | str, dict[str, object]] = {
    401: {
        "description": (
            "The bearer token is missing, wrong, revoked, or its owner is no longer a "
            "Developer or above, or it is the shared token and the Owner turned that off. All "
            "answer alike, and the run is not stored."
        ),
        "model": ErrorBody,
    },
    403: {
        "description": (
            "Ingest is off: the server has no `HERMETIC_API_TOKEN` and no accounts yet."
        ),
        "model": ErrorBody,
    },
    409: {
        "description": (
            "A run with this id was recorded by someone else, and a personal token cannot "
            "replace it. Send the run under a new id."
        ),
        "model": ErrorBody,
    },
    413: {"description": "The body is larger than 10 MiB.", "model": ErrorBody},
    422: {
        "description": (
            "The body is not a valid run record, the run's `service` differs from the address, "
            "the `run_id` is not valid, the record's `schema_version` is newer than the "
            "server's (the message names both versions; upgrade the server, or send a record "
            "this server's version can read), or it holds more distinct credentials than the "
            "server can mask. For a bad record `detail` lists `{loc, msg}` problems (never "
            "the input); otherwise it is a message."
        )
    },
}
_STATUS_DOC = "Keep only results with this status; repeat the parameter for several."
_CAUSE_DOC = "Keep only failures with this cause."
_LIMIT_DOC = "The most runs to return, newest first."
INGEST_OFF = "ingest is off: start the server with HERMETIC_API_TOKEN set"
_SERVICE = PathParam(description="The service name.")
_RUN_ID = PathParam(description="The run id, unique only within its service.")
_bearer = HTTPBearer(
    auto_error=False,
    description="A personal API token (`hm_...`), or the shared `HERMETIC_API_TOKEN`.",
)


def _too_new(version: int) -> str:
    return (
        f"the run's schema_version is {version}, newer than this server's {SCHEMA_VERSION}: "
        "upgrade the server, or send a record this version can read"
    )


def _newer_schema(body: bytes) -> int | None:
    """The `schema_version` of a body this server cannot read, when it is newer than its own."""
    try:
        version = json.loads(body).get("schema_version")
    except (ValueError, AttributeError, RecursionError):
        return None
    if isinstance(version, int) and not isinstance(version, bool) and version > SCHEMA_VERSION:
        return version
    return None


def _harden(response: Response, path: str) -> None:
    response.headers.update(_SECURITY_HEADERS)
    if path.startswith("/api/"):
        response.headers["Cache-Control"] = "no-store"


_FIELD_NAMES = frozenset(
    name
    for model in (RunRecord, TestResult, Exchange, SuiteChange, GenerationUsage)
    for name in model.model_fields
)


def _known(part: str | int) -> str | int:
    """A location element as the client may see it: a declared field or position, else "*"."""
    return part if isinstance(part, int) or part in _FIELD_NAMES else "*"


def _where(exc: BaseException) -> str:
    """Where an exception was raised, without its message, which can quote stored data."""
    innermost = traceback.extract_tb(exc.__traceback__)[-1:]
    return ", ".join(f"{Path(f.filename).name}:{f.lineno} in {f.name}" for f in innermost) or "?"


def hostname(host_header: str) -> str:
    """The host in a `Host` header without its port; an IPv6 address keeps its brackets."""
    host = host_header.strip().lower()
    if host.startswith("["):
        return host[: host.find("]") + 1]
    if host.count(":") > 1:  # a bare IPv6 address, not host:port
        return f"[{host}]"
    return host.partition(":")[0]


def _document_errors(schema: dict[str, Any]) -> None:
    """Make every JSON error response of every operation an `ErrorBody` (`detail` and `code`):
    the error handlers answer all of them alike, so one schema documents them all. FastAPI's own
    422 and the routes' bare descriptions get it too; the plain-text 421 is left as it is."""
    schemas = schema.setdefault("components", {}).setdefault("schemas", {})
    found = ErrorBody.model_json_schema(ref_template="#/components/schemas/{model}")
    schemas.update(found.pop("$defs", {}))
    schemas["ErrorBody"] = found
    body = {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorBody"}}}
    for path in schema.get("paths", {}).values():
        for operation in path.values():
            for status, response in operation.get("responses", {}).items():
                if status.isdigit() and int(status) >= 400 and status != "421":
                    response["content"] = body
    for name in ("HTTPValidationError", "ValidationError"):
        schemas.pop(name, None)


def _document_accounts(app: FastAPI) -> None:
    """Put the account routes' request bodies and the cookie scheme into the OpenAPI document
    (their bodies are read by hand, so FastAPI does not know the models)."""
    original = app.openapi
    done: list[bool] = []

    def openapi() -> dict[str, Any]:
        schema = original()
        if not done:
            components = schema.setdefault("components", {})
            schemas = components.setdefault("schemas", {})
            for model in REQUEST_MODELS:
                found = model.model_json_schema(ref_template="#/components/schemas/{model}")
                schemas.update(found.pop("$defs", {}))
                schemas[model.__name__] = found
            _document_errors(schema)
            components.setdefault("securitySchemes", {})["SessionCookie"] = {
                "type": "apiKey",
                "in": "cookie",
                "name": SESSION_COOKIE,
                "description": "Set by sign-in. Send `X-CSRF-Token` too on state-changing calls.",
            }
            done.append(True)
        return schema

    app.openapi = openapi  # type: ignore[method-assign]


def create_app(
    store: RunStore,
    allowed_hosts: Sequence[str] = LOOPBACK_HOSTS,
    ingest_token: str | None = None,
    accounts: Accounts | None = None,
    loads: LoadStore | None = None,
    keep: KeepBodies = DEFAULT_KEEP,
    record_retention_days: int | None = None,
) -> FastAPI:
    """The app over `store`. `allowed_hosts` are the host names it answers to; "*" allows any.

    Without accounts, runs are accepted only with `ingest_token` as a bearer token; without one,
    ingest is off. With `accounts` (see "Accounts" in docs/architecture.md) a personal API token
    is accepted too, and `ingest_token` only while the Owner leaves it on; without accounts the
    server behaves as it did before they existed and the account routes answer 404.

    With `loads` the app also serves and accepts load runs (non-functional runs); without it
    those routes do not exist.

    `keep` is which bodies and log lines are stored of what is sent in, whatever the sender kept.

    With `record_retention_days`, run and load records older than that are removed at startup and
    then daily; None keeps them for ever.
    """
    if accounts is not None:
        if not hasattr(store, "save_attributed"):
            raise ValueError("accounts need a history that records who sent a run (a database)")
        if loads is not None and not hasattr(loads, "save_load_attributed"):
            raise ValueError("accounts need a load history that records who sent a load run")
        accounts.legacy_configured = bool(ingest_token)
    # Entries are compared like a `Host` header, by name: "example.test:8080" is "example.test".
    allowed = frozenset(hostname(host) for host in allowed_hosts)
    if "" in allowed:  # it would also match a request that sends no Host header
        raise ValueError("an allowed host cannot be empty")

    if record_retention_days is not None and record_retention_days < 1:
        raise ValueError("record_retention_days is at least 1; None keeps the records")
    save_lock = threading.Lock()  # a file store writes a file: two saves at once must not race
    load_lock = threading.Lock()  # the same for load runs, whose routes take it
    purged: list[Purged] = []
    if record_retention_days is not None:
        histories: list[tuple[str, object, threading.Lock]] = [("run", store, save_lock)]
        if loads is not None:
            histories.append(("load run", loads, load_lock))
        for name, history, lock in histories:
            if not hasattr(history, "purge_before"):
                raise ValueError(f"the {name} history cannot remove old records")
            # A store that does not say otherwise is purged under the lock its saves take.
            held = lock if getattr(history, "purge_needs_save_lock", True) else None
            purged.append(Purged(name, cast(PurgingStore, history), held))

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        # With accounts the server holds an audit trail: its retention job runs with it.
        jobs = [asyncio.create_task(run_retention(accounts))] if accounts is not None else []
        if record_retention_days is not None:
            jobs.append(asyncio.create_task(run_record_retention(purged, record_retention_days)))
        try:
            yield
        finally:
            for job in jobs:
                job.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await job

    # The interactive docs load script from a CDN, which the policy above does not allow.
    app = FastAPI(
        lifespan=lifespan,
        title="Hermetic run history API",
        summary="Services, runs, results and failure curls recorded by `hermetic run`.",
        description=_DESCRIPTION,
        version=API_VERSION,
        openapi_tags=_TAGS,
        servers=[{"url": "http://127.0.0.1:8000", "description": "`hermetic serve` defaults"}],
        responses=_COMMON_ERRORS,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.state.accounts = accounts
    add_account_routes(app)
    add_member_routes(app)
    add_token_routes(app)
    add_audit_routes(app)
    _document_accounts(app)

    @app.middleware("http")
    async def guard(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        if WILDCARD not in allowed and hostname(request.headers.get("host", "")) not in allowed:
            response: Response = PlainTextResponse("unexpected Host header", status_code=421)
        else:
            try:
                response = await call_next(request)
            except Exception as exc:
                # Starlette would answer outside this middleware, without the headers, and the
                # server would log the traceback with the exception's message, which can quote
                # stored data. Answer here and log only the kind of failure, as for the store.
                _logger.error(
                    "unexpected error serving the request (%s at %s)",
                    type(exc).__name__,
                    _where(exc),
                )
                response = JSONResponse(
                    error_body("internal server error", ErrorCode.error), status_code=500
                )
        _harden(response, request.url.path)
        return response

    @app.exception_handler(StarletteHTTPException)
    async def http_error(request: Request, exc: StarletteHTTPException) -> JSONResponse:
        # Every HTTP error, a route's own or Starlette's (an unknown path, a wrong method),
        # answers with its code beside the detail. FastAPI's own handler would send no code.
        return JSONResponse(
            error_body(exc.detail, error_code(exc)),
            status_code=exc.status_code,
            headers=exc.headers,
        )

    @app.exception_handler(RequestValidationError)
    async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
        # The same `{loc, msg}` problems as the hand-read bodies, and never the input. `loc` is not
        # masked as body._where does: no route validates a client-keyed dict through FastAPI today.
        problems = [{"loc": list(e["loc"]), "msg": e["msg"]} for e in exc.errors()]
        return JSONResponse(error_body(problems, ErrorCode.validation), status_code=422)

    @app.exception_handler(ResultNotFoundError)
    async def result_not_found(request: Request, exc: ResultNotFoundError) -> JSONResponse:
        return JSONResponse(error_body("result not found", ErrorCode.not_found), status_code=404)

    @app.exception_handler(RunNotFoundError)
    async def not_found(request: Request, exc: RunNotFoundError) -> JSONResponse:
        return JSONResponse(error_body("run not found", ErrorCode.not_found), status_code=404)

    @app.exception_handler(AccountError)
    async def accounts_unreadable(request: Request, exc: AccountError) -> JSONResponse:
        _logger.warning("account data could not be read (%s)", type(exc).__name__)
        return JSONResponse(
            error_body("the account data could not be read", ErrorCode.error), status_code=500
        )

    @app.exception_handler(RunStoreError)
    async def unreadable(request: Request, exc: RunStoreError) -> JSONResponse:
        # The message can quote the stored record (a corrupt file's validation error does), so
        # neither the client nor the log gets it: only what kind of failure it was.
        _logger.warning("run history could not be read (%s)", type(exc).__name__)
        return JSONResponse(
            error_body("the run history could not be read", ErrorCode.error), status_code=500
        )

    def save_run(record: RunRecord) -> None:
        # A file store reads its index, then writes it: two saves at once would drop an entry.
        with save_lock:
            store.save(record)

    def save_attributed(store: AttributingRunStore, record: RunRecord, who: Attribution) -> None:
        # The same lock: the store deletes a run with this id and then writes it, so two at once
        # would collide on the key.
        with save_lock:
            store.save_attributed(record, who)

    async def authorize(request: Request) -> IngestActor | None:
        """Who may send a run. Without accounts: the shared token, as it always was. With
        them: a personal token (its owner's role read now) or the shared token while the Owner
        leaves it on. Every refusal reads alike."""
        refused = HTTPException(
            401, "missing or wrong token", headers={"WWW-Authenticate": "Bearer"}
        )
        scheme, _, credential = request.headers.get("authorization", "").partition(" ")
        bearer = credential if scheme.lower() == "bearer" else ""
        if accounts is None:
            if not ingest_token:
                raise Refusal(403, INGEST_OFF, ErrorCode.ingest_off)
            if not bearer or not secrets.compare_digest(bearer.encode(), ingest_token.encode()):
                raise refused
            return None
        if not ingest_token and not await accounts.has_workspace():
            raise Refusal(403, INGEST_OFF, ErrorCode.ingest_off)
        actor = await accounts.authenticate_ingest(bearer, ingest_token)
        if actor is None:
            raise refused
        return actor

    @app.get(
        "/api/runs",
        tags=["runs"],
        summary="List the newest runs of every service",
        operation_id="listRuns",
        **declare(DASHBOARD_READ),
    )
    def list_runs(
        limit: Annotated[int, Query(ge=1, le=MAX_RUN_LIMIT, description=_LIMIT_DOC)] = (
            DEFAULT_RUN_LIMIT
        ),
    ) -> list[RunSummary]:
        """Run summaries across all services, newest first, capped at `limit`."""
        return store.list()[:limit]  # newest first; history only grows, so the payload is capped

    @app.get(
        "/api/services",
        tags=["services"],
        summary="List services with their newest runs",
        operation_id="listServices",
        **declare(DASHBOARD_READ),
    )
    def list_services() -> list[ServiceSummary]:
        """Every service with its run count, its latest run and its newest runs (`recent`,
        newest first, at most 20), which is what the dashboard's trend is drawn from. The list
        is not paginated."""
        return store.services()

    @app.get(
        "/api/services/{service}/runs",
        tags=["runs"],
        summary="List a service's runs",
        operation_id="listServiceRuns",
        **declare(DASHBOARD_READ),
    )
    def list_service_runs(
        service: Annotated[str, _SERVICE],
        limit: Annotated[int, Query(ge=1, le=MAX_RUN_LIMIT, description=_LIMIT_DOC)] = (
            DEFAULT_RUN_LIMIT
        ),
    ) -> list[RunSummary]:
        """The service's run summaries, newest first, capped at `limit`. An unknown service
        gives an empty list."""
        return store.list(service)[:limit]

    @app.post(
        "/api/services/{service}/runs",
        status_code=201,
        tags=["runs"],
        summary="Send a run to the server",
        operation_id="ingestRun",
        responses=_INGEST_ERRORS,
        **declare(
            INGEST,
            # Security(_bearer) only documents the scheme: `authorize` enforces it.
            dependencies=[Security(_bearer)],
            extra={
                "requestBody": {
                    "required": True,
                    "description": "A run record, as `hermetic run` writes it (at most 10 MiB).",
                    "content": {
                        "application/json": {"schema": {"$ref": "#/components/schemas/RunRecord"}}
                    },
                }
            },
        ),
    )
    async def ingest_run(service: Annotated[str, _SERVICE], request: Request) -> RunSummary:
        """Store a run record under `service`. Needs `Authorization: Bearer <token>`. The
        record's `service` must equal the address and its `run_id` must be valid. Answers with
        the run's summary."""
        # Before the body is read, so an unauthenticated client never costs a body (with accounts it
        # still costs the token lookup).
        actor = await authorize(request)
        body = await read_limited(request, MAX_INGEST_BYTES, "the run")
        try:
            record = await run_in_threadpool(RunRecord.model_validate_json, body)
        except ValidationError as exc:
            # A newer record may not fit this server's model at all: say so, not what is wrong.
            newer = await run_in_threadpool(_newer_schema, body)
            if newer is not None:
                raise HTTPException(422, _too_new(newer)) from exc
            # Only where and what, never the input: it is untrusted and may hold secrets. A dict
            # key is input too, and pydantic puts it in the location, so only names the model
            # declares (and list positions) are kept.
            problems = [
                {"loc": [_known(part) for part in e["loc"]], "msg": e["msg"]}
                for e in exc.errors(include_input=False, include_url=False, include_context=False)
            ]
            raise HTTPException(422, problems) from exc
        if record.schema_version > SCHEMA_VERSION:
            raise HTTPException(422, _too_new(record.schema_version))
        if record.spec_coverage is not None:
            # Only here, never when a run is read: a stored run must stay readable.
            axis_problems = spec_coverage_problems(record.spec_coverage)
            if axis_problems:
                raise HTTPException(422, [{"loc": loc, "msg": msg} for loc, msg in axis_problems])
        if record.service != service:
            raise HTTPException(422, "the run's service does not match the address")
        if not is_valid_run_id(record.run_id):
            raise HTTPException(422, "the run id is not valid")
        try:
            # What this client leaked must not become everyone's: mask, whoever sent it.
            record = await run_in_threadpool(mask_record, record)
        except Unmaskable as exc:
            raise HTTPException(422, str(exc)) from None
        # After masking, which learns credentials from bodies that are about to go.
        record = await run_in_threadpool(trim_run, record, keep)
        try:
            if actor is None or accounts is None:
                await run_in_threadpool(save_run, record)  # file I/O must not block the loop
            else:
                who = Attribution(
                    user_id=actor.user_id,
                    token_id=actor.token_id,
                    source_ip=client_ip(request, accounts.trusted_proxy, accounts.proxy_hops),
                    now=accounts.clock(),
                )
                attributing = cast(AttributingRunStore, store)
                await run_in_threadpool(save_attributed, attributing, record, who)
        except RunConflictError:
            raise HTTPException(
                409, "a run with this id was recorded by someone else; send it under a new id"
            ) from None
        except RunStoreError as exc:  # the message can quote stored data: log only the kind
            _logger.warning("run could not be saved (%s)", type(exc).__name__)
            raise HTTPException(500, "the run could not be saved") from exc
        return summarize(record)

    @app.get(
        "/api/services/{service}/runs/{run_id}",
        tags=["runs"],
        summary="Get a whole run",
        operation_id="getRun",
        responses=_NO_RUN,
        **declare(DASHBOARD_READ),
    )
    def get_run(service: Annotated[str, _SERVICE], run_id: Annotated[str, _RUN_ID]) -> RunRecord:
        """The full record: every result with its exchanges and logs, the suite changes and
        outages. Large; the dashboard reads `/results` instead."""
        # A run id is only unique within its service, so the service is part of the address.
        return store.get(service, run_id)

    @app.get(
        "/api/services/{service}/runs/{run_id}/results",
        tags=["results"],
        summary="Page through a run's results",
        operation_id="listRunResults",
        responses=_NO_RUN,
        **declare(DASHBOARD_READ),
    )
    def get_run_results(
        service: Annotated[str, _SERVICE],
        run_id: Annotated[str, _RUN_ID],
        status: Annotated[list[TestStatus] | None, Query(description=_STATUS_DOC)] = None,
        cause: Annotated[Cause | None, Query(description=_CAUSE_DOC)] = None,
        limit: Annotated[
            int,
            Query(ge=1, le=MAX_RESULT_LIMIT, description="The page size (default 100, max 500)."),
        ] = DEFAULT_RESULT_LIMIT,
        offset: Annotated[int, Query(ge=0, description="How many matching results to skip.")] = 0,
    ) -> ResultsPage:
        """A page of the run's results without their payloads. `status` may repeat (the UI's
        "failed" tab is failed and error); `counts` covers the whole run, `total` the filter."""
        return store.results(
            service, run_id, statuses=status, cause=cause, limit=limit, offset=offset
        )

    @app.get(
        "/api/services/{service}/runs/{run_id}/results/{test_id:path}",
        tags=["results"],
        summary="Get one test's result",
        operation_id="getRunResult",
        responses=_NO_RESULT,
        **declare(DASHBOARD_READ),
    )
    def get_run_result(
        service: Annotated[str, _SERVICE],
        run_id: Annotated[str, _RUN_ID],
        test_id: Annotated[
            str,
            PathParam(
                description="The test id, such as `tests/test_a.py::test_b`; it may contain "
                "`/` and `::`, so it is the rest of the address."
            ),
        ],
    ) -> TestResult:
        """The test's full result: its exchanges (requests and responses), curl command,
        warnings and service log excerpts."""
        # A test id holds "::" and may hold "/" (a file path), hence the path converter.
        return store.result(service, run_id, test_id)

    @app.get(
        "/api/services/{service}/runs/{run_id}/curls",
        tags=["failures"],
        summary="Get the curl commands of a run's failures",
        operation_id="getRunCurls",
        responses=_NO_RUN,
        **declare(DASHBOARD_READ),
    )
    def get_run_curls(
        service: Annotated[str, _SERVICE],
        run_id: Annotated[str, _RUN_ID],
        cause: Annotated[Cause | None, Query(description=_CAUSE_DOC)] = None,
    ) -> FailedCurls:
        """The curl commands of the run's failed and errored tests, capped (see FailedCurls)."""
        return store.curls(service, run_id, cause)

    @app.get(
        "/api/services/{service}/runs/{run_id}/coverage",
        tags=["coverage"],
        summary="Get what a run covered",
        operation_id="getRunCoverage",
        responses=_NO_RUN,
        **declare(DASHBOARD_READ),
    )
    def get_run_coverage(
        service: Annotated[str, _SERVICE], run_id: Annotated[str, _RUN_ID]
    ) -> RunCoverage:
        """What the run exercised of the spec: operations, documented responses, parameters,
        request body fields and security schemes, with the items it left uncovered (`spec`); and
        how much of the service's own code ran, from the report the run was told to read
        (`code`, with its reason when the report could not be read). A field is null when the
        run recorded none of that kind (an older run, no spec was given, or no `--coverage`)."""
        return store.coverage(service, run_id)

    @app.get(
        "/api/services/{service}/runs/{run_id}/canary",
        tags=["runs"],
        summary="Get the service canaries of a run",
        operation_id="getRunCanary",
        responses=_NO_RUN,
        **declare(DASHBOARD_READ),
    )
    def get_run_canary(
        service: Annotated[str, _SERVICE], run_id: Annotated[str, _RUN_ID]
    ) -> RunCanary:
        """What the run's service canaries saw, without its results: for each canary the read it
        sent after every test, the probes sent, the breaks (the test after which it first
        stopped answering) and the failures that answered again at once (`transient`).
        `canary` is null when the run recorded none (`--no-canary`, or an older run)."""
        return store.canary(service, run_id)

    @app.get("/healthz", include_in_schema=False)
    def healthz(response: Response) -> dict[str, str]:
        """Liveness only: the process is up. It reads no store, so a database outage does not
        restart the server; there is nothing here to cache."""
        response.headers["Cache-Control"] = "no-store"
        return {"status": "ok"}

    if loads is not None:
        from hermetic.web.load_routes import add_load_routes  # it imports ErrorBody from here

        add_load_routes(app, loads, authorize, _bearer, accounts, keep, load_lock)

    return app
