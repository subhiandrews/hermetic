"""Who a person is: the seam where single sign-on plugs in later.

An `AuthProvider` turns credentials into a user. Everything after that (the session, the role,
every permission check) sees only the user, their role and their workspace, never how they signed
in, so OIDC or SAML can be added as another provider without touching the permission code.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Protocol

from starlette.concurrency import run_in_threadpool

from hermetic.history.accounts import AccountStore, UserRecord
from hermetic.web.auth.passwords import Passwords


class AuthProvider(Protocol):
    name: str

    async def authenticate(self, credentials: Mapping[str, str]) -> UserRecord | None:
        """The user these credentials prove, or None. Must take the same time whether or not an
        account exists, and say nothing about which."""
        ...


class LocalPasswordProvider:
    """Email and password, checked against the argon2id hash in the account store."""

    name = "local"

    def __init__(self, store: AccountStore, passwords: Passwords) -> None:
        self._store = store
        self._passwords = passwords

    async def authenticate(self, credentials: Mapping[str, str]) -> UserRecord | None:
        user = await run_in_threadpool(self._store.user_by_email, credentials["email"])
        stored = user.password_hash if user else None
        ok = await run_in_threadpool(self._passwords.verify, stored, credentials["password"])
        return user if ok else None
