"""The routes under /api/tokens and /api/settings/legacy-token. Thin: the flows are in
`service.Accounts`.

A personal API token can only record runs. A Developer, an Admin or the Owner makes one (the
secret is in the reply of that one request and nowhere else), lists their own and revokes them; an
Admin or the Owner can also list and revoke anyone's. A Viewer gets 403 from every one of them.
The Owner switches the legacy shared token off and on; an Admin may read its state.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import FastAPI, Path, Query, Request

from hermetic.history.accounts import ApiTokenRecord, Role
from hermetic.web.auth.models import (
    BIGGEST_ID,
    CreateTokenRequest,
    LegacyTokenOut,
    LegacyTokenRequest,
    Message,
    TokenCreatedOut,
    TokenOut,
    TokensOut,
)
from hermetic.web.auth.network import client_ip
from hermetic.web.auth.permissions import NO_ACCOUNTS, declare, require
from hermetic.web.auth.routes import (
    NO_ACCOUNTS_RESPONSE,
    NO_MAIL_RESPONSES,
    SESSION_RESPONSES,
    TAG,
    Responses,
    Signed,
    account_state,
    body_schema,
)
from hermetic.web.auth.service import Accounts
from hermetic.web.body import parse_json

_BODY: Responses = {
    413: {"description": "The body is larger than 64 KiB."},
    422: {"description": "The body is not valid JSON of the shape this route takes."},
}
_TOKEN = Path(ge=1, le=BIGGEST_ID, description="The token id (not the token).")
_NO_TOKEN: Responses = {
    404: {
        "description": f"{NO_ACCOUNTS}; or no open token with that id "
        "(also for another person's token, when the caller is a Developer)."
    },
    429: NO_MAIL_RESPONSES[429],
}
_LIST: Responses = {
    401: SESSION_RESPONSES[401],
    403: {"description": "A role that is too low (a Viewer; or `everyone` below Admin)."},
}
_LEGACY_GET: Responses = {
    401: SESSION_RESPONSES[401],
    403: {"description": "A role that is too low."},
}
_LIMITS: Responses = {
    409: {"description": "The person already holds as many open tokens as one may (50)."},
    429: NO_MAIL_RESPONSES[429],
}


def _source(request: Request, accounts: Accounts) -> str | None:
    return client_ip(request, accounts.trusted_proxy, accounts.proxy_hops)


def _out(record: ApiTokenRecord) -> TokenOut:
    return TokenOut(
        id=record.id,
        name=record.name,
        prefix=record.prefix,
        created_at=record.created_at,
        last_used_at=record.last_used_at,
        user_id=record.user_id,
        owner_email=record.owner_email,
    )


async def _legacy(accounts: Accounts) -> LegacyTokenOut:
    enabled = await accounts.legacy_token()
    return LegacyTokenOut(
        configured=accounts.legacy_configured,
        enabled=enabled,
        accepted=accounts.legacy_configured and enabled,
    )


def add_token_routes(router: FastAPI) -> None:
    """Declared on the app itself, like the other account routes, so the permission test sees
    them."""

    @router.post(
        "/api/tokens",
        status_code=201,
        tags=[TAG],
        summary="Create a personal API token",
        operation_id="createToken",
        responses=SESSION_RESPONSES | _BODY | _LIMITS | NO_ACCOUNTS_RESPONSE,
        **declare(require(Role.developer), extra=body_schema(CreateTokenRequest)),
    )
    async def create_token(request: Request, context: Signed) -> TokenCreatedOut:
        """A named token that can only record runs: set it as `HERMETIC_API_TOKEN` for
        `hermetic run --history-dir <url>`. The reply holds the secret once; only its hash is
        kept. The token stops working when its owner is demoted to Viewer or removed, or when it
        is revoked."""
        accounts = account_state(request)
        body = await parse_json(request, CreateTokenRequest)
        record, secret = await accounts.create_token(context, body.name, _source(request, accounts))
        return TokenCreatedOut(**_out(record).model_dump(), secret=secret)

    @router.get(
        "/api/tokens",
        tags=[TAG],
        summary="List personal API tokens",
        operation_id="listTokens",
        responses=_LIST | NO_ACCOUNTS_RESPONSE,
        **declare(require(Role.developer)),
    )
    async def list_tokens(
        request: Request,
        context: Signed,
        everyone: Annotated[
            bool, Query(description="An Admin or the Owner: every person's tokens.")
        ] = False,
    ) -> TokensOut:
        """The person's open tokens, newest first: name, prefix, when made and last used. Never
        the secret."""
        accounts = account_state(request)
        records = await accounts.tokens(context, everyone)
        return TokensOut(tokens=[_out(r) for r in records])

    @router.delete(
        "/api/tokens/{token_id}",
        tags=[TAG],
        summary="Revoke a personal API token",
        operation_id="revokeToken",
        responses=SESSION_RESPONSES | _NO_TOKEN,
        **declare(require(Role.developer)),
    )
    async def revoke_token(
        request: Request, context: Signed, token_id: Annotated[int, _TOKEN]
    ) -> Message:
        """The person's own token; an Admin or the Owner may revoke anyone's. It stops working
        at once."""
        accounts = account_state(request)
        await accounts.revoke_token(context, token_id, _source(request, accounts))
        return Message(detail="token revoked: it no longer works")

    @router.get(
        "/api/settings/legacy-token",
        tags=[TAG],
        summary="Say whether the shared API token still records runs",
        operation_id="getLegacyToken",
        responses=_LEGACY_GET | NO_ACCOUNTS_RESPONSE,
        **declare(require(Role.admin)),
    )
    async def get_legacy_token(request: Request, context: Signed) -> LegacyTokenOut:
        """The shared `HERMETIC_API_TOKEN` is deprecated: personal tokens replace it. This says
        whether the server has one and whether the Owner has left it on."""
        return await _legacy(account_state(request))

    @router.put(
        "/api/settings/legacy-token",
        tags=[TAG],
        summary="Turn the shared API token off or on",
        operation_id="setLegacyToken",
        responses=SESSION_RESPONSES | _BODY | NO_ACCOUNTS_RESPONSE,
        **declare(require(Role.owner), extra=body_schema(LegacyTokenRequest)),
    )
    async def set_legacy_token(request: Request, context: Signed) -> LegacyTokenOut:
        """Owner only. Off, the shared token gets 401 like any wrong one; personal tokens are
        not affected."""
        accounts = account_state(request)
        body = await parse_json(request, LegacyTokenRequest)
        await accounts.set_legacy_token(context, body.enabled, _source(request, accounts))
        return await _legacy(accounts)
