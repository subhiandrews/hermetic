"""The bodies of the account routes. They are flat on purpose (no nested models), and refuse
fields they do not declare."""

from __future__ import annotations

from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints

from hermetic.history.accounts import Role
from hermetic.web.auth.passwords import MAX_LENGTH, MIN_LENGTH


def _no_control_characters(value: str) -> str:
    """PostgreSQL cannot store a NUL in text and the others have no place in a name, an address
    or a token, so the C0 controls (U+0000-U+001F) and DEL (U+007F) are refused with a 422."""
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in value):
        raise ValueError("must not contain control characters")
    return value


# Every string field of a request body ends in this check (the tests walk the models to prove it).
Clean = AfterValidator(_no_control_characters)

# Shaped like an address and nothing more: the proof is the link sent to it. Lower case, so one
# person is one account however they type it.
Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True,
        to_lower=True,
        min_length=3,
        max_length=254,
        pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$",
    ),
    Clean,
]
NewPassword = Annotated[str, StringConstraints(min_length=MIN_LENGTH, max_length=MAX_LENGTH), Clean]
AnyPassword = Annotated[str, StringConstraints(min_length=1, max_length=MAX_LENGTH), Clean]
Token = Annotated[str, StringConstraints(min_length=1, max_length=256), Clean]
WorkspaceName = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200), Clean
]


class Request(BaseModel):
    model_config = ConfigDict(extra="forbid")


class RegisterRequest(Request):
    """The first registration of an install."""

    email: Email
    password: NewPassword = Field(description=f"At least {MIN_LENGTH} characters.")
    workspace: WorkspaceName
    setup_code: Token = Field(description="The one-time code the server printed to its log.")


class TokenRequest(Request):
    token: Token = Field(description="The token from the link in the email.")


class EmailRequest(Request):
    email: Email


class SignInRequest(Request):
    email: Email
    password: AnyPassword


class ResetConfirmRequest(Request):
    token: Token = Field(description="The token from the link in the email.")
    password: NewPassword


class ChangePasswordRequest(Request):
    current_password: AnyPassword
    new_password: NewPassword


REQUEST_MODELS: tuple[type[Request], ...] = (
    RegisterRequest,
    TokenRequest,
    EmailRequest,
    SignInRequest,
    ResetConfirmRequest,
    ChangePasswordRequest,
)


class Message(BaseModel):
    detail: str


class AuthStatus(BaseModel):
    """What a signed-out page needs to know. Public."""

    accounts: bool = Field(
        description="Whether this server keeps accounts (it needs a database history)."
    )
    setup: bool = Field(
        description="True while the install has no accounts yet: reads are open and the page "
        "shows a banner asking someone to register the Owner."
    )
    registration_open: bool = Field(
        description="Whether 'create an account' is offered: only while `setup` is true."
    )
    email: bool = Field(description="Whether the server can send the links registration needs.")
    signed_in: bool


class UserOut(BaseModel):
    id: int = Field(description="The stable internal id; an email can change, this cannot.")
    email: str
    name: str | None


class WorkspaceOut(BaseModel):
    id: int
    name: str


class Me(BaseModel):
    """Who the session belongs to, in which workspace, with which role."""

    user: UserOut
    workspace: WorkspaceOut
    role: Role
