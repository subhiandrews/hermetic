"""The routes under /api/auth and /api/account. Thin: the flows are in `service.Accounts`.

Without accounts on the server they answer 404 (`status` answers that there are none). Every route
reads its JSON body through `parse_json`, which bounds its size and parses it off the event loop.
"""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import BackgroundTasks, Depends, FastAPI, Request, Response

from hermetic.history.accounts import SessionContext
from hermetic.web.auth.models import (
    AuthStatus,
    ChangePasswordRequest,
    EmailRequest,
    Me,
    Message,
    RegisterRequest,
    ResetConfirmRequest,
    SignInRequest,
    TokenRequest,
    UserOut,
    WorkspaceOut,
)
from hermetic.web.auth.network import (
    CSRF_COOKIE,
    SESSION_COOKIE,
    clear_cookie,
    client_ip,
    set_cookie,
)
from hermetic.web.auth.permissions import AUTHENTICATED, NO_ACCOUNTS, PUBLIC, declare
from hermetic.web.auth.service import BAD_LINK, LINK_SENT, WRONG_CREDENTIALS, Accounts
from hermetic.web.auth.tokens import new_token
from hermetic.web.body import parse_json
from hermetic.web.errors import ErrorCode, Refusal

TAG = "accounts"
Responses = dict[int | str, dict[str, Any]]

_BODY: Responses = {
    413: {"description": "The body is larger than 64 KiB."},
    422: {"description": "The body is not valid JSON of the shape this route takes."},
}
NO_MAIL_RESPONSES: Responses = {
    503: {"description": "The server cannot send email: the message says how to set it up."},
    429: {"description": "Too many requests: wait for `Retry-After` seconds."},
}
NO_ACCOUNTS_RESPONSE: Responses = {404: {"description": NO_ACCOUNTS}}
_ONLY_401: Responses = {
    401: {"description": "No valid session: sign in."}
}  # a GET: no CSRF, no role
SESSION_RESPONSES: Responses = {
    **_ONLY_401,
    403: {"description": "A missing or wrong CSRF token, or a role that is too low."},
}


# The session the permission dependency already resolved (FastAPI runs it once per request, and
# `declare(AUTHENTICATED)` names the same one), so a handler never looks the session up again.
Signed = Annotated[SessionContext, Depends(AUTHENTICATED)]


def body_schema(model: type[Any]) -> dict[str, Any]:
    """The OpenAPI request body of a route that reads its JSON through `parse_json`."""
    return {
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": {"$ref": f"#/components/schemas/{model.__name__}"}}
            },
        }
    }


def account_state(request: Request) -> Accounts:
    accounts: Accounts | None = request.app.state.accounts
    if accounts is None:
        raise Refusal(404, NO_ACCOUNTS, ErrorCode.no_accounts)
    return accounts


def me_of(context: SessionContext) -> Me:
    user = context.user
    return Me(
        user=UserOut(id=user.id, email=user.email, name=user.name),
        workspace=WorkspaceOut(id=context.org_id, name=context.org_name),
        role=context.role,
    )


def start_session(response: Response, request: Request, accounts: Accounts, cookie: str) -> None:
    set_cookie(response, request, accounts, SESSION_COOKIE, cookie)
    # A new CSRF token with every session, so one that leaked from an earlier one is useless.
    set_cookie(response, request, accounts, CSRF_COOKIE, new_token())


def add_account_routes(router: FastAPI) -> None:
    """Declare the account routes on the app itself (not an included router, so the route list
    the permission test walks is complete)."""

    @router.get(
        "/api/auth/status",
        tags=[TAG],
        summary="Say whether accounts are on and whether the install needs its first one",
        operation_id="authStatus",
        **declare(PUBLIC),
    )
    async def auth_status(request: Request, response: Response) -> AuthStatus:
        """What the signed-out page needs: whether this server keeps accounts, whether it is in
        setup mode (no account yet: reads are open and a banner asks for the Owner), whether
        registration is open, and whether the server can send email. Also hands out the CSRF
        cookie when the browser has none."""
        accounts: Accounts | None = request.app.state.accounts
        if accounts is None:
            return AuthStatus(
                accounts=False, setup=False, registration_open=False, email=False, signed_in=False
            )
        setup = not await accounts.has_workspace()
        if not request.cookies.get(CSRF_COOKIE):
            set_cookie(response, request, accounts, CSRF_COOKIE, new_token())
        context = await accounts.session(request.cookies.get(SESSION_COOKIE))
        return AuthStatus(
            accounts=True,
            setup=setup,
            registration_open=setup,
            email=accounts.mailer is not None and accounts.public_url is not None,
            signed_in=context is not None,
        )

    @router.post(
        "/api/auth/register",
        status_code=202,
        tags=[TAG],
        summary="Register the first account (the Owner)",
        operation_id="register",
        responses={403: {"description": "Registration is closed, or the setup code is wrong."}}
        | _BODY
        | NO_MAIL_RESPONSES
        | NO_ACCOUNTS_RESPONSE,
        **declare(PUBLIC, extra=body_schema(RegisterRequest)),
    )
    async def register(request: Request, background: BackgroundTasks) -> Message:
        """Only while the install has no accounts, and only with the one-time setup code the
        server printed to its log at startup. Sends a verification link (valid 24 hours, one
        use); opening it creates the workspace with this person as its Owner. Refused (503) when
        the server cannot send email."""
        accounts = account_state(request)
        body = await parse_json(request, RegisterRequest)
        await accounts.register(
            email=body.email,
            password=body.password,
            workspace=body.workspace,
            setup_code=body.setup_code,
            source_ip=client_ip(request, accounts.trusted_proxy, accounts.proxy_hops),
            background=background,
        )
        return Message(detail="check your email for a link to confirm this address")

    @router.post(
        "/api/auth/verify-email",
        tags=[TAG],
        summary="Confirm an email address with the link's token",
        operation_id="verifyEmail",
        responses={400: {"description": BAD_LINK}} | _BODY | NO_ACCOUNTS_RESPONSE,
        **declare(PUBLIC, extra=body_schema(TokenRequest)),
    )
    async def verify_email(request: Request) -> Message:
        """Uses the token from the verification link (single use, valid 24 hours). The first
        one creates the workspace and makes the person its Owner. They then sign in."""
        accounts = account_state(request)
        body = await parse_json(request, TokenRequest)
        await accounts.verify_email(
            body.token, client_ip(request, accounts.trusted_proxy, accounts.proxy_hops)
        )
        return Message(detail="email confirmed: you can sign in")

    @router.post(
        "/api/auth/resend-verification",
        status_code=202,
        tags=[TAG],
        summary="Send a new verification link",
        operation_id="resendVerification",
        responses=_BODY | NO_MAIL_RESPONSES | NO_ACCOUNTS_RESPONSE,
        **declare(PUBLIC, extra=body_schema(EmailRequest)),
    )
    async def resend_verification(request: Request, background: BackgroundTasks) -> Message:
        """The same reply for every address, registered or not. One link a minute per address;
        a faster request gets 429 whatever the address."""
        accounts = account_state(request)
        body = await parse_json(request, EmailRequest)
        await accounts.resend_verification(
            body.email, client_ip(request, accounts.trusted_proxy, accounts.proxy_hops), background
        )
        return Message(detail=LINK_SENT)

    @router.post(
        "/api/auth/sign-in",
        tags=[TAG],
        summary="Sign in with email and password",
        operation_id="signIn",
        responses={
            401: {"description": WRONG_CREDENTIALS + " (the same for both)"},
            403: {"description": "The email is not verified yet, or a missing CSRF token."},
            429: {
                "description": "Throttled: wait for `Retry-After` seconds. The same reply for "
                "an address with no account."
            },
        }
        | _BODY
        | NO_ACCOUNTS_RESPONSE,
        **declare(PUBLIC, extra=body_schema(SignInRequest)),
    )
    async def sign_in(request: Request, response: Response) -> Me:
        """Starts a session: sets the HttpOnly session cookie and a fresh CSRF cookie (send its
        value as `X-CSRF-Token` on every state-changing request). The session id is always new.
        Failures are throttled per (account, source IP) with growing delays, five from one
        source pause that source for 15 minutes, and a per-account delay across all sources applies
        only to a source that already failed on the account and counts from that source's own last
        attempt, so it never locks the account and other sources cannot renew it."""
        accounts = account_state(request)
        body = await parse_json(request, SignInRequest)
        cookie, context = await accounts.sign_in(
            email=body.email,
            password=body.password,
            source_ip=client_ip(request, accounts.trusted_proxy, accounts.proxy_hops),
            old_cookie=request.cookies.get(SESSION_COOKIE),
        )
        start_session(response, request, accounts, cookie)
        return me_of(context)

    @router.post(
        "/api/auth/sign-out",
        tags=[TAG],
        summary="Sign out",
        operation_id="signOut",
        responses=NO_ACCOUNTS_RESPONSE,
        **declare(PUBLIC),
    )
    async def sign_out(request: Request, response: Response) -> Message:
        """Ends the session the request came with, if any. Always succeeds."""
        accounts = account_state(request)
        await accounts.sign_out(
            request.cookies.get(SESSION_COOKIE),
            client_ip(request, accounts.trusted_proxy, accounts.proxy_hops),
        )
        clear_cookie(response, request, accounts, SESSION_COOKIE)
        return Message(detail="signed out")

    @router.get(
        "/api/auth/session",
        tags=[TAG],
        summary="Say who is signed in",
        operation_id="getSession",
        responses=_ONLY_401 | NO_ACCOUNTS_RESPONSE,  # a GET sends no CSRF token, needs no role
        **declare(AUTHENTICATED),
    )
    async def get_session(context: Signed) -> Me:
        """The person, the workspace and the role of the session."""
        return me_of(context)

    @router.post(
        "/api/auth/password-reset",
        status_code=202,
        tags=[TAG],
        summary="Ask for a password reset link",
        operation_id="requestPasswordReset",
        responses=_BODY | NO_MAIL_RESPONSES | NO_ACCOUNTS_RESPONSE,
        **declare(PUBLIC, extra=body_schema(EmailRequest)),
    )
    async def request_password_reset(request: Request, background: BackgroundTasks) -> Message:
        """The same reply for every address. The link is valid 1 hour and works once."""
        accounts = account_state(request)
        body = await parse_json(request, EmailRequest)
        await accounts.request_reset(
            body.email, client_ip(request, accounts.trusted_proxy, accounts.proxy_hops), background
        )
        return Message(detail=LINK_SENT)

    @router.post(
        "/api/auth/password-reset/confirm",
        tags=[TAG],
        summary="Set a new password with a reset link's token",
        operation_id="confirmPasswordReset",
        responses={400: {"description": BAD_LINK}} | _BODY | NO_ACCOUNTS_RESPONSE,
        **declare(PUBLIC, extra=body_schema(ResetConfirmRequest)),
    )
    async def confirm_password_reset(request: Request) -> Message:
        """Sets the password and ends every session of the person."""
        accounts = account_state(request)
        body = await parse_json(request, ResetConfirmRequest)
        await accounts.confirm_reset(
            body.token,
            body.password,
            client_ip(request, accounts.trusted_proxy, accounts.proxy_hops),
        )
        return Message(detail="password changed: sign in with the new one")

    @router.post(
        "/api/account/password",
        tags=[TAG],
        summary="Change your password",
        operation_id="changePassword",
        responses=SESSION_RESPONSES
        | _BODY
        | NO_ACCOUNTS_RESPONSE
        | {403: {"description": "The current password is wrong, or a CSRF failure."}},
        **declare(AUTHENTICATED, extra=body_schema(ChangePasswordRequest)),
    )
    async def change_password(request: Request, context: Signed) -> Message:
        """Needs the current password. Ends every other session of the person."""
        accounts = account_state(request)
        body = await parse_json(request, ChangePasswordRequest)
        await accounts.change_password(
            context,
            body.current_password,
            body.new_password,
            client_ip(request, accounts.trusted_proxy, accounts.proxy_hops),
        )
        return Message(detail="password changed; your other sessions were signed out")
