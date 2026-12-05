"""The bodies of the account routes. They are flat on purpose (no nested models), and refuse
fields they do not declare."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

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
Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200), Clean]
MAX_INVITES = 20  # addresses in one invitation request
BIGGEST_ID = 2**63 - 1  # what a database integer holds: a larger id is a 422, not an overflow
# What a role menu offers: never Owner, which is granted only by a transfer.
GrantableRole = Literal["admin", "developer", "viewer"]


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


class InviteRequest(Request):
    emails: list[Email] = Field(
        min_length=1,
        max_length=MAX_INVITES,
        description=f"One to {MAX_INVITES} addresses; repeats are sent once.",
    )
    role: GrantableRole = Field(default="viewer", description="Never Owner.")


class PreviewInvitationRequest(Request):
    token: Token = Field(description="The token from the invitation link.")


class AcceptInvitationRequest(Request):
    """The invitee sets only a name and a password: the address comes from the invitation."""

    token: Token = Field(description="The token from the invitation link.")
    name: Name
    password: NewPassword


class ChangeRoleRequest(Request):
    role: GrantableRole = Field(description="Never Owner: that is granted only by a transfer.")


class TransferOwnershipRequest(Request):
    user_id: int = Field(ge=1, le=BIGGEST_ID, description="The Admin who becomes the Owner.")
    password: AnyPassword = Field(description="The Owner's own, current password.")


REQUEST_MODELS: tuple[type[Request], ...] = (
    RegisterRequest,
    TokenRequest,
    EmailRequest,
    SignInRequest,
    ResetConfirmRequest,
    ChangePasswordRequest,
    InviteRequest,
    PreviewInvitationRequest,
    AcceptInvitationRequest,
    ChangeRoleRequest,
    TransferOwnershipRequest,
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


class MemberOut(BaseModel):
    user_id: int
    email: str
    name: str | None
    role: Role
    status: Literal["active"] = "active"
    joined_at: datetime
    last_active_at: datetime | None = Field(description="Null until they have signed in.")


class InvitationOut(BaseModel):
    id: int
    email: str
    role: GrantableRole
    status: Literal["invited", "expired"] = Field(
        description="`expired` after 7 days: it can still be resent or revoked."
    )
    invited_by: int = Field(description="The user id of the person who invited them.")
    created_at: datetime
    expires_at: datetime


class MembersOut(BaseModel):
    members: list[MemberOut]
    invitations: list[InvitationOut] = Field(description="Open invitations, oldest first.")


class InvitedOut(BaseModel):
    invitations: list[InvitationOut]


class InvitationPreviewOut(BaseModel):
    workspace: str
    email: str
    role: GrantableRole
