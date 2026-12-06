"""The machine-readable code of every error answer.

An error body is `{"detail": ...}` plus `"code"`: a stable snake_case name from the closed
`ErrorCode` set. Clients match on `code`, never on the wording of `detail`, which is written for
a person and may change. The code is assigned in one place: a route raises `Refusal` with the
specific code where one exists, and `error_code` gives anything else a generic code from its
status. The handlers in `create_app` call `error_body`, so every JSON error answer carries one
(the Host guard's plain-text 421 has no body to put it in).
"""

from __future__ import annotations

from collections.abc import Mapping
from enum import StrEnum
from typing import Any

from starlette.exceptions import HTTPException as StarletteHTTPException

from hermetic.history.accounts import MemberRule


class ErrorCode(StrEnum):
    # Generic, derived from the status when a route names nothing more specific.
    unauthenticated = "unauthenticated"  # 401
    forbidden = "forbidden"  # 403
    not_found = "not_found"  # 404
    conflict = "conflict"  # 409
    too_large = "too_large"  # 413
    validation = "validation"  # 422
    throttled = "throttled"  # 429
    unavailable = "unavailable"  # 503
    error = "error"  # anything else
    # Specific.
    wrong_credentials = "wrong_credentials"  # sign-in: the email or password is wrong
    csrf = "csrf"  # the CSRF token is missing or wrong
    unverified = "unverified"  # the email address is not verified yet
    removed = "removed"  # the account is no longer a member of the workspace
    setup_code = "setup_code"  # registration: the setup code is wrong
    registration_closed = "registration_closed"  # registration: the workspace exists already
    ingest_off = "ingest_off"  # the server accepts no runs yet
    no_accounts = "no_accounts"  # this server keeps no accounts
    bad_link = "bad_link"  # an emailed link or invitation is invalid, expired or used
    busy = "busy"  # every password-hashing slot is taken: retry shortly
    no_mail = "no_mail"  # the server cannot send email
    wrong_password = "wrong_password"  # the current password is wrong
    owner_protected = "owner_protected"  # the Owner cannot be changed, removed or leave
    not_an_admin = "not_an_admin"  # ownership goes to an Admin only
    already_member = "already_member"  # the address belongs to a member
    limit = "limit"  # a person holds as many tokens as one may


_BY_STATUS: Mapping[int, ErrorCode] = {
    401: ErrorCode.unauthenticated,
    403: ErrorCode.forbidden,
    404: ErrorCode.not_found,
    409: ErrorCode.conflict,
    413: ErrorCode.too_large,
    422: ErrorCode.validation,
    429: ErrorCode.throttled,
    503: ErrorCode.unavailable,
}

# Every `MemberRule` the store can refuse with, as the code the answer carries.
RULE_CODES: Mapping[MemberRule, ErrorCode] = {
    "not_found": ErrorCode.not_found,
    "forbidden": ErrorCode.forbidden,
    "owner_protected": ErrorCode.owner_protected,
    "already_member": ErrorCode.already_member,
    "not_an_admin": ErrorCode.not_an_admin,
    "limit": ErrorCode.limit,
}


class Refusal(StarletteHTTPException):
    """An HTTP error that names its code, for a refusal a client acts on."""

    def __init__(
        self,
        status_code: int,
        detail: Any,
        code: ErrorCode,
        headers: Mapping[str, str] | None = None,
    ) -> None:
        super().__init__(status_code, detail, dict(headers) if headers else None)
        self.code = code


def status_code_of(status: int) -> ErrorCode:
    """The generic code of a status."""
    return _BY_STATUS.get(status, ErrorCode.error)


def error_code(exc: StarletteHTTPException) -> ErrorCode:
    """The code of an HTTP error: the one it names, else the generic code of its status."""
    return exc.code if isinstance(exc, Refusal) else status_code_of(exc.status_code)


def error_body(detail: Any, code: ErrorCode) -> dict[str, Any]:
    """The JSON body of an error answer."""
    return {"detail": detail, "code": code.value}
