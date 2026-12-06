"""The one permission seam: every route under /api declares what it needs, here.

A route says one of:

- `PUBLIC`: anyone (sign-in, registration, the status the signed-out page reads);
- `AUTHENTICATED`: any signed-in person (their own account);
- `require(role)`: signed in, with at least that role in the workspace;
- `DASHBOARD_READ`: the run history's reads, which need a session (any role) once the install
  has accounts, and stay open before the first account exists (setup mode) and on a server with
  no accounts, exactly as before accounts existed;
- `INGEST`: a personal API token or the legacy shared `HERMETIC_API_TOKEN` (checked by the route;
  no cookie is read, so CSRF has nothing to protect).

`tests/unit/test_permissions.py` fails when a route under /api has none of them. Handlers see
only a `SessionContext` (user, workspace, role), never how the person signed in, so a new
`AuthProvider` needs no change here. A session is looked up on every request, so a role change
or a removal takes effect on the person's next request.

State-changing methods also need the CSRF header, except `INGEST`: the `hermetic_csrf` cookie's
value must come back in `X-CSRF-Token` (double submit). A page on another site cannot read the
cookie, and SameSite=Lax keeps the session cookie off its cross-site POSTs.

(No `from __future__ import annotations` here: FastAPI resolves the annotations of a callable
object against its own globals, which an instance does not have.)
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from fastapi import Depends, HTTPException, Request

from hermetic.history.accounts import Role, SessionContext
from hermetic.web.auth.network import CSRF_COOKIE, CSRF_HEADER, SESSION_COOKIE
from hermetic.web.auth.service import Accounts
from hermetic.web.auth.tokens import same
from hermetic.web.errors import ErrorCode, Refusal

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
NO_ACCOUNTS = "accounts are not configured on this server: they need a database history"
CSRF_REFUSED = "missing or wrong CSRF token: send the hermetic_csrf cookie's value as X-CSRF-Token"


class Kind(StrEnum):
    public = "public"
    authenticated = "authenticated"
    role = "role"
    read = "read"
    api_token = "api-token"


@dataclass(frozen=True)
class Permission:
    kind: Kind
    role: Role | None = None

    @property
    def label(self) -> str:
        """What the OpenAPI document says the route needs."""
        return self.role.value if self.role else self.kind.value

    async def __call__(self, request: Request) -> SessionContext | None:
        accounts: Accounts | None = request.app.state.accounts
        if accounts is None:  # no accounts on this server: reads as before, account routes absent
            if self.kind in (Kind.public, Kind.read, Kind.api_token):
                return None
            raise Refusal(404, NO_ACCOUNTS, ErrorCode.no_accounts)
        if request.method not in SAFE_METHODS and self.kind is not Kind.api_token:
            _check_csrf(request)
        if self.kind in (Kind.public, Kind.api_token):
            return None
        if self.kind is Kind.read and not await accounts.has_workspace():
            return None  # setup mode: nobody can sign in yet
        context = await accounts.session(request.cookies.get(SESSION_COOKIE))
        if context is None:
            raise HTTPException(401, "sign in required")
        if self.role is not None and not context.role.at_least(self.role):
            raise HTTPException(403, f"this needs the {self.role.value} role or higher")
        return context


def _check_csrf(request: Request) -> None:
    cookie = request.cookies.get(CSRF_COOKIE)
    header = request.headers.get(CSRF_HEADER)
    if not cookie or not header or not same(cookie, header):
        raise Refusal(403, CSRF_REFUSED, ErrorCode.csrf)


PUBLIC = Permission(Kind.public)
AUTHENTICATED = Permission(Kind.authenticated)
DASHBOARD_READ = Permission(Kind.read, Role.viewer)
INGEST = Permission(Kind.api_token)


def require(role: Role) -> Permission:
    """A route that needs a signed-in person with at least `role`."""
    return Permission(Kind.role, role)


def declare(
    permission: Permission,
    *,
    extra: dict[str, Any] | None = None,
    dependencies: list[Any] | None = None,
) -> dict[str, Any]:
    """The keyword arguments of a route decorator that declare its permission: the dependency
    that enforces it and the OpenAPI extension that documents it (`x-access`)."""
    documented: dict[str, Any] = {"x-access": permission.label, **(extra or {})}
    if permission.kind in (Kind.authenticated, Kind.role, Kind.read):
        documented["security"] = [{"SessionCookie": []}]
    return {
        "dependencies": [Depends(permission), *(dependencies or [])],
        "openapi_extra": documented,
    }
