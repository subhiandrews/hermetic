"""Account state: the interface the web API's auth code depends on, beside `RunStore`.

Accounts need a database: only `SqlAccountStore` implements this. A file history has no accounts
and `hermetic serve` then runs as it always has (see "Accounts" in docs/architecture.md).

Every method that changes state writes its audit event in the same transaction, so the trail
cannot disagree with the data. Methods are blocking; the web layer calls them in a thread pool.
Times are passed in (`now`) so the caller owns the clock.
"""

from __future__ import annotations

import hmac
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Literal, Protocol

MAX_TOKENS = 50  # open personal tokens one person may hold


class Role(StrEnum):
    """What a person may do in a workspace. Ordered: each role includes the ones below it."""

    viewer = "viewer"
    developer = "developer"
    admin = "admin"
    owner = "owner"

    @property
    def rank(self) -> int:
        return list(Role).index(self)

    def at_least(self, least: Role) -> bool:
        return self.rank >= least.rank


TokenKind = Literal["verification", "reset"]


class AccountError(Exception):
    """The account store could not complete the operation. Its text never quotes data."""


MemberRule = Literal[
    "not_found",  # no such member or invitation in this workspace
    "forbidden",  # the person asking may not do this
    "owner_protected",  # the Owner cannot be changed, removed or leave, and Owner is never granted
    "already_member",  # the address belongs to a member
    "not_an_admin",  # ownership goes to an Admin only
    "limit",  # a person already holds as many tokens as one may
]


class MemberRuleError(Exception):
    """A request the Owner rules or the roles refuse. `rule` says which kind; the text is the
    reason shown to the person (an admin, who may see an address they typed)."""

    def __init__(self, rule: MemberRule, reason: str) -> None:
        super().__init__(reason)
        self.rule = rule


@dataclass(frozen=True)
class UserRecord:
    id: int
    email: str
    name: str | None
    password_hash: str | None
    verified_at: datetime | None


@dataclass(frozen=True)
class SessionContext:
    """Who a session belongs to and what they may do: all that permission code gets to see."""

    user: UserRecord
    org_id: int
    org_name: str
    role: Role
    token_hash: str


@dataclass(frozen=True)
class MemberRecord:
    user_id: int
    email: str
    name: str | None
    role: Role
    joined_at: datetime
    last_active_at: datetime | None


@dataclass(frozen=True)
class InvitationRecord:
    id: int
    email: str
    role: Role
    invited_by: int
    created_at: datetime
    expires_at: datetime


@dataclass(frozen=True)
class InvitationPreview:
    """What the person opening an invitation link is shown."""

    org_name: str
    email: str
    role: Role


@dataclass(frozen=True)
class AuditEntry:
    """One audit event. `detail` must hold no secret or password, and no email except on the
    `invite.*` events (the address an invitation went to)."""

    action: str
    actor_user_id: int | None = None
    org_id: int | None = None
    target: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    source_ip: str | None = None


@dataclass(frozen=True)
class ApiTokenRecord:
    """A personal API token as a list shows it: never the secret, only its prefix."""

    id: int
    user_id: int
    owner_email: str
    name: str
    prefix: str
    created_at: datetime
    last_used_at: datetime | None


@dataclass(frozen=True)
class TokenAuth:
    """Whose token it was and what that person may do now (not when it was made)."""

    token_id: int
    user_id: int
    org_id: int
    role: Role


@dataclass(frozen=True)
class AuditRecord:
    """One audit event as the trail shows it. The actor's name and email are those the person
    has now (an event keeps only their id); a person without an account has neither."""

    id: int
    created_at: datetime
    action: str
    actor_user_id: int | None
    actor_name: str | None
    actor_email: str | None
    target: str | None
    detail: dict[str, Any]
    source_ip: str | None


@dataclass(frozen=True)
class AuditFilter:
    """Which events to read: all of them, narrowed by person, action and a date range."""

    person: int | None = None
    action: str | None = None
    since: datetime | None = None  # inclusive
    until: datetime | None = None  # exclusive


class AccountStore(Protocol):
    def has_workspace(self) -> bool:
        """Whether any workspace exists, which is whether the install has accounts."""
        ...

    def user_by_email(self, email: str) -> UserRecord | None:
        """The user with this (lower-case) email, or None."""
        ...

    def start_registration(
        self,
        *,
        email: str,
        password_hash: str,
        workspace: str,
        token_hash: str,
        now: datetime,
        expires_at: datetime,
        source_ip: str | None,
    ) -> bool:
        """Record an unverified user and their verification token, replacing any earlier
        unverified registration. False (nothing written) when a workspace already exists."""
        ...

    def issue_token(
        self,
        *,
        user_id: int,
        kind: TokenKind,
        token_hash: str,
        now: datetime,
        expires_at: datetime,
        source_ip: str | None,
    ) -> None:
        """Add a token of `kind` for the user and void their earlier unused ones of that kind
        (a registration's workspace name moves to the new token)."""
        ...

    def verify_email(
        self, *, token_hash: str, now: datetime, source_ip: str | None
    ) -> UserRecord | None:
        """Use a verification token: mark the user verified and create their workspace with
        them as its Owner (attributing the existing services and runs to it). None for a token
        that is unknown, expired, used, or when a workspace already exists."""
        ...

    def reset_token_valid(self, *, token_hash: str, now: datetime) -> bool:
        """Whether a reset token is unused and not expired, without using it: the caller checks
        before it does the costly work of hashing a new password."""
        ...

    def reset_password(
        self, *, token_hash: str, password_hash: str, now: datetime, source_ip: str | None
    ) -> bool:
        """Use a reset token: set the password and end every session of the user. False for a
        token that is unknown, expired or used."""
        ...

    def open_session(
        self,
        *,
        user_id: int,
        token_hash: str,
        now: datetime,
        expires_at: datetime,
        source_ip: str | None,
        replaces: str | None,
    ) -> None:
        """Start a session for the user; `replaces` (the hash of the session cookie the request
        arrived with) is ended, so a session id never survives a sign-in."""
        ...

    def session(self, *, token_hash: str, now: datetime, idle: timedelta) -> SessionContext | None:
        """The session's owner and role, or None when it is unknown, past its absolute expiry
        or unused for `idle`. A use refreshes its last-seen time."""
        ...

    def close_session(self, *, token_hash: str, now: datetime, source_ip: str | None) -> None:
        """End a session (no error when it is already gone)."""
        ...

    def change_password(
        self,
        *,
        user_id: int,
        password_hash: str,
        keep_token_hash: str,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        """Set the password, end every session of the user except `keep_token_hash`, and void the
        user's unused reset links (a link asked for before the change must not outlive it)."""
        ...

    def is_member(self, user_id: int) -> bool:
        """Whether the user belongs to the workspace (a removed person does not)."""
        ...

    def list_members(
        self, *, org_id: int
    ) -> tuple[Sequence[MemberRecord], Sequence[InvitationRecord]]:
        """The workspace's members (oldest membership first) and its open invitations: not
        accepted, not revoked, expired or not (the caller tells them apart by `expires_at`)."""
        ...

    def invite(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        token_hashes: Mapping[str, str],
        role: Role,
        now: datetime,
        expires_at: datetime,
        source_ip: str | None,
    ) -> Sequence[InvitationRecord]:
        """Invite each address (the keys of `token_hashes`, whose values are the link hashes)
        as `role`, all or none: an address that is already a member refuses the whole request
        (`already_member`). An address with an open invitation keeps that invitation, with the
        new role, link and expiry (the earlier link stops working). Writes `invite.sent`, or
        `invite.resent` for those. `forbidden` unless the actor is an Admin or Owner."""
        ...

    def resend_invitation(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        invitation_id: int,
        token_hash: str,
        now: datetime,
        expires_at: datetime,
        source_ip: str | None,
    ) -> InvitationRecord:
        """Replace the link of an open invitation (`not_found` for one that is accepted,
        revoked or unknown). Writes `invite.resent`."""
        ...

    def revoke_invitation(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        invitation_id: int,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        """End an open invitation. Writes `invite.revoked`."""
        ...

    def invitation_preview(self, *, token_hash: str, now: datetime) -> InvitationPreview | None:
        """The workspace, address and role of an open, unexpired invitation, else None (the same
        for unknown, expired, revoked and used links)."""
        ...

    def accept_invitation(
        self,
        *,
        token_hash: str,
        name: str,
        password_hash: str,
        session_token_hash: str,
        now: datetime,
        session_expires_at: datetime,
        source_ip: str | None,
    ) -> UserRecord | None:
        """Use an invitation: create the user (verified: the link proves the address) and their
        membership with the invited role, and open a session for them, all in one transaction.
        A person who was removed earlier gets the same account back with the new password. None
        for a link that is unknown, expired, revoked or used. Writes `invite.accepted`."""
        ...

    def change_role(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        user_id: int,
        role: Role,
        now: datetime,
        source_ip: str | None,
    ) -> MemberRecord:
        """Set a member's role. Never to Owner and never for the Owner (`owner_protected`); the
        actor must be an Admin or Owner and may change their own role. Writes
        `member.role_changed` (nothing when the role is already that)."""
        ...

    def remove_member(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        user_id: int,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        """Remove a member: end all their sessions and delete their membership. Never the Owner
        (`owner_protected`) and never the actor themselves (`forbidden`). Their audit events and
        the runs they recorded stay. Writes `member.removed`."""
        ...

    def leave(
        self,
        *,
        org_id: int,
        user_id: int,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        """A member leaves on their own: the same as removing them (sessions ended, the
        invitations they issued and their tokens revoked, the membership deleted; their audit
        events and runs stay), written as `member.left` with the person as actor. Never the
        Owner (`owner_protected`: transfer ownership first); `not_found` for someone who is not
        a member."""
        ...

    def transfer_ownership(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        user_id: int,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        """Make an Admin the Owner and the Owner an Admin in one transaction (`forbidden`
        unless the actor is the Owner, `not_an_admin` unless the target is an Admin). Writes
        `ownership.transferred`."""
        ...

    def record(self, entry: AuditEntry, now: datetime) -> None:
        """Write an audit event that no state change carries (a throttled sign-in)."""
        ...

    # --- personal API tokens ---

    def create_token(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        name: str,
        token_hash: str,
        prefix: str,
        now: datetime,
        source_ip: str | None,
    ) -> ApiTokenRecord:
        """Add a token for the actor, who must still be a Developer or above (`forbidden`) and
        hold fewer than `MAX_TOKENS` open ones (`limit`). Writes `token.created`."""
        ...

    def list_tokens(self, *, org_id: int, user_id: int | None) -> Sequence[ApiTokenRecord]:
        """The open (not revoked) tokens of one person, or of everyone when `user_id` is None,
        newest first."""
        ...

    def revoke_token(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        token_id: int,
        now: datetime,
        source_ip: str | None,
    ) -> None:
        """End an open token: the actor's own, or anyone's for an Admin or the Owner. Another
        person's token is `not_found` to a Developer. Writes `token.revoked`."""
        ...

    def authenticate_token(self, *, token_hash: str, now: datetime) -> TokenAuth | None:
        """Whose open token this is, with the role its owner has now; None for an unknown or
        revoked token, an owner who is no longer a member or is a Viewer. Stamps `last_used_at`
        at most once a minute."""
        ...

    # --- the legacy shared token ---

    def legacy_token_enabled(self) -> bool:
        """Whether the shared `HERMETIC_API_TOKEN` may still record runs (true until the Owner
        turns it off, and before any workspace exists)."""
        ...

    def set_legacy_token(
        self,
        *,
        org_id: int,
        actor_user_id: int,
        enabled: bool,
        now: datetime,
        source_ip: str | None,
    ) -> bool:
        """Turn the shared token on or off (`forbidden` unless the actor is the Owner). Writes
        `legacy_token.changed` (nothing when it already is so); returns the new state."""
        ...

    # --- the audit trail ---

    def list_audit(
        self, *, filter: AuditFilter, before_id: int | None, limit: int
    ) -> Sequence[AuditRecord]:
        """Events matching `filter`, newest first, at most `limit`, those with an id below
        `before_id` (the page after the last one read) when given."""
        ...

    def newest_audit_id(self) -> int:
        """The id of the newest event, or 0 when there is none."""
        ...

    def purge_audit(self, *, older_than: datetime, now: datetime) -> int:
        """Delete the events created before `older_than` (the retention job: nothing else
        removes one) and say how many went. Writes `audit.purged` when any did."""
        ...


def same_token_hash(known: str, presented: str) -> bool:
    """Compare two token hashes in constant time."""
    return hmac.compare_digest(known.encode(), presented.encode())
