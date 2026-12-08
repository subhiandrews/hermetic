"""Shared setup for the account tests: a real SQLite database made by the migrations, an
in-memory mailer, a clock the test moves, and a client that sends the CSRF header."""

from __future__ import annotations

import re
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from argon2 import PasswordHasher
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.orm import Session

from hermetic.history.migrate import upgrade
from hermetic.history.sql_accounts import SqlAccountStore
from hermetic.history.sql_load_store import SqlLoadStore
from hermetic.history.sql_models import AuditRow, MembershipRow, OrgRow, UserRow
from hermetic.history.sql_store import SqlRunStore, make_engine
from hermetic.web import create_app
from hermetic.web.auth import Accounts, MailMessage, Passwords
from hermetic.web.auth.service import HASHING_SLOTS

SETUP_CODE = "setup-code-for-tests"
PASSWORD = "correct horse battery"
CHEAP = Passwords(PasswordHasher(time_cost=1, memory_cost=8, parallelism=1))
PUBLIC_URL = "http://localhost"


class MemoryMailer:
    """Keeps what would have been sent."""

    def __init__(self, fail: bool = False) -> None:
        self.sent: list[MailMessage] = []
        self.fail = fail

    def send(self, message: MailMessage) -> None:
        if self.fail:
            raise OSError("smtp is down")
        self.sent.append(message)

    def token(self, index: int = -1) -> str:
        found = re.search(r"#token=(\S+)", self.sent[index].body)
        assert found is not None
        return found.group(1)


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


@dataclass
class Env:
    location: str
    store: SqlAccountStore
    runs: SqlRunStore
    accounts: Accounts
    mailer: MemoryMailer
    clock: Clock
    client: TestClient
    app: FastAPI
    cookies_seen: list[str] = field(default_factory=list)

    def post(self, path: str, body: Any = None, **kwargs: Any) -> Any:
        """A state-changing request with the CSRF header the page would send."""
        headers = {
            "x-csrf-token": self.client.cookies.get("hermetic_csrf") or "",
            **kwargs.pop("headers", {}),
        }
        return self.client.post(path, json=body, headers=headers, **kwargs)

    def register_and_verify(
        self, email: str = "owner@example.test", workspace: str = "Acme"
    ) -> None:
        self.client.get("/api/auth/status")
        done = self.post(
            "/api/auth/register",
            {
                "email": email,
                "password": PASSWORD,
                "workspace": workspace,
                "setup_code": SETUP_CODE,
            },
        )
        assert done.status_code == 202, done.text
        verified = self.post("/api/auth/verify-email", {"token": self.mailer.token()})
        assert verified.status_code == 200, verified.text

    def sign_in(self, email: str = "owner@example.test", password: str = PASSWORD) -> Any:
        self.client.get("/api/auth/status")
        return self.post("/api/auth/sign-in", {"email": email, "password": password})

    def audit(self) -> list[tuple[str, int | None, str | None, dict[str, Any]]]:
        with Session(make_engine(self.location)) as session:
            rows = session.scalars(select(AuditRow).order_by(AuditRow.id)).all()
            return [(r.action, r.actor_user_id, r.source_ip, dict(r.detail)) for r in rows]  # type: ignore[call-overload]

    def add_member(self, email: str, role: str, password: str = PASSWORD) -> int:
        """A verified member with `role` (members arrive by invitation in a later change)."""
        with Session(make_engine(self.location)) as session, session.begin():
            org = session.scalars(select(OrgRow)).one()
            user = UserRow(
                email=email,
                password_hash=CHEAP.hash(password),
                verified_at=self.clock(),
                created_at=self.clock(),
            )
            session.add(user)
            session.flush()
            session.add(
                MembershipRow(user_id=user.id, org_id=org.id, role=role, created_at=self.clock())
            )
            return user.id


def make_env(
    tmp_path: Path,
    *,
    mailer: MemoryMailer | None = None,
    trusted_proxy: bool = False,
    proxy_hops: int = 1,
    base_url: str = "http://localhost",
    public_url: str | None = PUBLIC_URL,
    ingest_token: str | None = None,
    store_wrapper: Any = None,
    passwords: Passwords | None = None,
    hashing_slots: int | None = None,
    loads: bool = False,
) -> Env:
    location = f"sqlite:///{tmp_path / 'hermetic.db'}"
    upgrade(location)
    mail = mailer if mailer is not None else MemoryMailer()
    clock = Clock()
    store = SqlAccountStore(location)
    accounts = Accounts(
        store_wrapper(store) if store_wrapper else store,
        mailer=mail,
        public_url=public_url,
        trusted_proxy=trusted_proxy,
        proxy_hops=proxy_hops,
        setup_code=SETUP_CODE,
        passwords=passwords or CHEAP,
        clock=clock,
        hashing_slots=HASHING_SLOTS if hashing_slots is None else hashing_slots,
    )
    runs = SqlRunStore(location)
    load_store = SqlLoadStore(location) if loads else None
    app = create_app(runs, ["*"], ingest_token, accounts, load_store)
    return Env(
        location=location,
        store=store,
        runs=runs,
        accounts=accounts,
        mailer=mail,
        clock=clock,
        client=TestClient(app, base_url=base_url),
        app=app,
    )


def all_users(env: Env) -> Iterator[UserRow]:
    with Session(make_engine(env.location)) as session:
        yield from session.scalars(select(UserRow))


class Person:
    """A signed-in person with a browser of their own: a client that sends the CSRF header."""

    def __init__(self, env: Env, email: str, password: str = PASSWORD) -> None:
        self.env = env
        self.email = email
        self.client = TestClient(env.app, base_url="http://localhost")
        self.client.get("/api/auth/status")
        signed = self.call("POST", "/api/auth/sign-in", {"email": email, "password": password})
        assert signed.status_code == 200, signed.text

    def call(self, method: str, path: str, body: Any = None) -> Any:
        headers = {"x-csrf-token": self.client.cookies.get("hermetic_csrf") or ""}
        return self.client.request(method, path, json=body, headers=headers)


def invite(env: Env, by: Person, email: str, role: str = "viewer") -> str:
    """Invite one address and return the token of the link that was mailed."""
    sent = len(env.mailer.sent)
    reply = by.call("POST", "/api/invitations", {"emails": [email], "role": role})
    assert reply.status_code == 202, reply.text
    assert len(env.mailer.sent) == sent + 1  # the mail goes out after the reply, before it ends
    return env.mailer.token()


def accept(env: Env, token: str, name: str = "New Person", password: str = PASSWORD) -> Person:
    """Open an invitation link in a fresh browser; the person is then signed in."""
    browser = TestClient(env.app, base_url="http://localhost")
    browser.get("/api/auth/status")
    reply = browser.post(
        "/api/invitations/accept",
        json={"token": token, "name": name, "password": password},
        headers={"x-csrf-token": browser.cookies.get("hermetic_csrf") or ""},
    )
    assert reply.status_code == 200, reply.text
    person = Person.__new__(Person)
    person.env, person.email, person.client = env, reply.json()["user"]["email"], browser
    return person


def join(env: Env, by: Person, email: str, role: str = "viewer") -> Person:
    return accept(env, invite(env, by, email, role))
