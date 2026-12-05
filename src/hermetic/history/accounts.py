"""Account state: the interface the web API's auth code depends on, beside `RunStore`.

Accounts need a database: only `SqlAccountStore` implements this. A file history has no accounts
and `hermetic serve` then runs as it always has (see "Accounts" in docs/architecture.md).

Every method that changes state writes its audit event in the same transaction, so the trail
cannot disagree with the data. Methods are blocking; the web layer calls them in a thread pool.
Times are passed in (`now`) so the caller owns the clock.
"""

from __future__ import annotations

import hmac
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any, Literal, Protocol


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
class AuditEntry:
    """One audit event. `detail` must hold no secret, password or email."""

    action: str
    actor_user_id: int | None = None
    org_id: int | None = None
    target: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    source_ip: str | None = None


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

    def record(self, entry: AuditEntry, now: datetime) -> None:
        """Write an audit event that no state change carries (a throttled sign-in)."""
        ...


def same_token_hash(known: str, presented: str) -> bool:
    """Compare two token hashes in constant time."""
    return hmac.compare_digest(known.encode(), presented.encode())
