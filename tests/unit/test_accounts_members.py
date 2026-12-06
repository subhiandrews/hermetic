"""Members and invitations end to end: a real SQLite database, an in-memory mailer, a moving clock.

Each test names the rule of the PRD (docs/prd-dashboard-accounts.md) it holds.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from hermetic.history.sql_models import (
    ApiTokenRow,
    InvitationRow,
    MembershipRow,
    RunRow,
    SessionRow,
    UserRow,
)
from hermetic.history.sql_store import make_engine
from tests.accounts_support import (
    PASSWORD,
    Env,
    MemoryMailer,
    Person,
    accept,
    invite,
    join,
    make_env,
)
from tests.factories import make_record

OWNER = "owner@example.test"
BAD_INVITATION = "this invitation is not valid, has expired or was already used: ask an admin"


@pytest.fixture
def env(tmp_path: Path) -> Env:
    env = make_env(tmp_path)
    env.register_and_verify()
    return env


@pytest.fixture
def owner(env: Env) -> Person:
    return Person(env, OWNER)


def roles(env: Env) -> dict[str, str]:
    with Session(make_engine(env.location)) as session:
        rows = session.execute(
            select(UserRow.email, MembershipRow.role).join(
                MembershipRow, MembershipRow.user_id == UserRow.id
            )
        ).all()
        return dict(rows)


def user_id(env: Env, email: str) -> int:
    with Session(make_engine(env.location)) as session:
        return session.scalars(select(UserRow.id).where(UserRow.email == email)).one()


def audit_actions(env: Env) -> list[str]:
    return [row[0] for row in env.audit()]


def by_action(env: Env, action: str) -> list[dict[str, Any]]:
    return [row[3] for row in env.audit() if row[0] == action]


def open_invitations(env: Env) -> int:
    with Session(make_engine(env.location)) as session:
        return (
            session.scalar(
                select(func.count())
                .select_from(InvitationRow)
                .where(InvitationRow.accepted_at.is_(None), InvitationRow.revoked_at.is_(None))
            )
            or 0
        )


# --- listing: Admin or Owner only ---


def test_the_owner_sees_members_with_role_status_and_last_activity_and_the_open_invitations(
    env: Env, owner: Person
) -> None:
    dev = join(env, owner, "dev@example.test", "developer")
    env.clock.advance(minutes=5)
    assert dev.call("GET", "/api/auth/session").status_code == 200  # a touch, after a minute
    invite(env, owner, "later@example.test", "admin")
    listed = owner.call("GET", "/api/members").json()
    by_email = {m["email"]: m for m in listed["members"]}
    assert [m["email"] for m in listed["members"]] == [OWNER, "dev@example.test"]
    assert by_email[OWNER]["role"] == "owner" and by_email[OWNER]["status"] == "active"
    assert by_email["dev@example.test"]["role"] == "developer"
    assert by_email["dev@example.test"]["name"] == "New Person"
    assert (
        by_email["dev@example.test"]["last_active_at"] > by_email["dev@example.test"]["joined_at"]
    )
    assert by_email[OWNER]["last_active_at"] is not None  # signing in counts
    (pending,) = listed["invitations"]
    assert pending["email"] == "later@example.test" and pending["role"] == "admin"
    assert pending["status"] == "invited" and pending["invited_by"] == user_id(env, OWNER)
    assert "token" not in json.dumps(listed)


def test_an_invitation_past_seven_days_is_listed_as_expired_and_can_still_be_resent(
    env: Env, owner: Person
) -> None:
    token = invite(env, owner, "late@example.test")
    env.clock.advance(days=7, seconds=1)
    owner = Person(env, OWNER)  # the old session passed its own 7 days
    (pending,) = owner.call("GET", "/api/members").json()["invitations"]
    assert pending["status"] == "expired"
    assert owner.call("POST", "/api/invitations/preview", {"token": token}).status_code == 400
    resent = owner.call("POST", f"/api/invitations/{pending['id']}/resend")
    assert resent.status_code == 202 and resent.json()["status"] == "invited"
    assert accept_status(env, env.mailer.token()) == 200


def accept_status(env: Env, token: str) -> int:
    browser = TestClient(env.app, base_url="http://localhost")
    browser.get("/api/auth/status")
    return browser.post(
        "/api/invitations/accept",
        json={"token": token, "name": "Late", "password": PASSWORD},
        headers={"x-csrf-token": browser.cookies.get("hermetic_csrf") or ""},
    ).status_code


@pytest.mark.parametrize("role", ["viewer", "developer"])
def test_a_viewer_or_developer_never_sees_the_members_list(
    env: Env, owner: Person, role: str
) -> None:
    person = join(env, owner, f"{role}@example.test", role)
    refused = person.call("GET", "/api/members")
    assert refused.status_code == 403 and "admin" in refused.json()["detail"]
    assert "owner@example.test" not in refused.text
    assert owner.call("GET", "/api/members").status_code == 200


def test_an_admin_sees_the_members_list(env: Env, owner: Person) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    assert len(admin.call("GET", "/api/members").json()["members"]) == 2


# --- inviting ---


def test_inviting_sends_one_link_per_address_with_the_default_role_viewer(
    env: Env, owner: Person
) -> None:
    reply = owner.call(
        "POST",
        "/api/invitations",
        {"emails": ["A@Example.test", "b@example.test", "a@example.test"]},  # one repeated
    )
    assert reply.status_code == 202
    assert [i["email"] for i in reply.json()["invitations"]] == ["a@example.test", "b@example.test"]
    assert {i["role"] for i in reply.json()["invitations"]} == {"viewer"}
    assert [m.to for m in env.mailer.sent[-2:]] == ["a@example.test", "b@example.test"]
    for mail in env.mailer.sent[-2:]:
        assert mail.body.count("http://localhost/accept-invitation#token=") == 1
        assert "Acme" in mail.body and "viewer" in mail.body and "7 days" in mail.body
    assert env.mailer.token(-1) != env.mailer.token(-2)
    assert by_action(env, "invite.sent")[-1] == {"email": "b@example.test", "role": "viewer"}


@pytest.mark.parametrize("role", ["admin", "developer", "viewer"])
def test_the_roles_an_invitation_can_carry(env: Env, owner: Person, role: str) -> None:
    person = join(env, owner, f"{role}@example.test", role)
    assert roles(env)[f"{role}@example.test"] == role
    assert person.call("GET", "/api/auth/session").json()["role"] == role


def test_owner_is_never_offered_and_never_accepted_by_the_role_menu(
    env: Env, owner: Person
) -> None:
    refused = owner.call(
        "POST", "/api/invitations", {"emails": ["x@example.test"], "role": "owner"}
    )
    assert refused.status_code == 422 and env.mailer.sent[-1].to == OWNER
    admin = join(env, owner, "admin@example.test", "admin")
    other = join(env, owner, "other@example.test", "viewer")
    for role in ("owner", "Owner", "", None, 3):
        body = {"role": role}
        assert (
            owner.call("PATCH", f"/api/members/{user_id(env, other.email)}", body).status_code
            == 422
        )
        assert (
            admin.call("PATCH", f"/api/members/{user_id(env, other.email)}", body).status_code
            == 422
        )
    assert roles(env)["other@example.test"] == "viewer"
    schema = env.app.openapi()["components"]["schemas"]
    assert schema["ChangeRoleRequest"]["properties"]["role"]["enum"] == [
        "admin",
        "developer",
        "viewer",
    ]
    assert schema["InviteRequest"]["properties"]["role"]["enum"] == ["admin", "developer", "viewer"]


def test_one_to_twenty_addresses_and_nothing_else_in_the_body(env: Env, owner: Person) -> None:
    assert owner.call("POST", "/api/invitations", {"emails": []}).status_code == 422
    too_many = {"emails": [f"p{i}@example.test" for i in range(21)]}
    assert owner.call("POST", "/api/invitations", too_many).status_code == 422
    assert owner.call("POST", "/api/invitations", {"emails": ["not an address"]}).status_code == 422
    assert owner.call("POST", "/api/invitations", {"emails": "a@b.test"}).status_code == 422
    assert (
        owner.call("POST", "/api/invitations", {"emails": ["a@b.test"], "x": 1}).status_code == 422
    )
    assert (
        owner.call(
            "POST", "/api/invitations", {"emails": [f"p{i}@b.test" for i in range(20)]}
        ).status_code
        == 202
    )


def test_inviting_a_member_is_refused_with_a_clear_message_and_nothing_is_sent_or_written(
    env: Env, owner: Person
) -> None:
    join(env, owner, "dev@example.test", "developer")
    sent = len(env.mailer.sent)
    before = len(env.audit())
    refused = owner.call(
        "POST", "/api/invitations", {"emails": ["fresh@example.test", "DEV@example.test"]}
    )
    assert refused.status_code == 409
    assert refused.json()["detail"] == "dev@example.test is already a member"
    assert len(env.mailer.sent) == sent and len(env.audit()) == before
    assert open_invitations(env) == 0  # all or none
    self_invite = owner.call("POST", "/api/invitations", {"emails": [OWNER]})
    assert self_invite.status_code == 409


def test_only_an_admin_or_owner_can_invite(env: Env, owner: Person) -> None:
    for role in ("viewer", "developer"):
        person = join(env, owner, f"{role}@example.test", role)
        sent = len(env.mailer.sent)
        refused = person.call("POST", "/api/invitations", {"emails": ["x@example.test"]})
        assert refused.status_code == 403 and len(env.mailer.sent) == sent
    admin = join(env, owner, "admin@example.test", "admin")
    assert admin.call("POST", "/api/invitations", {"emails": ["x@example.test"]}).status_code == 202


def test_inviting_an_open_invitation_again_replaces_its_link_and_role(
    env: Env, owner: Person
) -> None:
    first = invite(env, owner, "again@example.test", "viewer")
    second = invite(env, owner, "again@example.test", "developer")
    assert first != second and open_invitations(env) == 1
    assert accept_status(env, first) == 400
    person = accept(env, second)
    assert person.call("GET", "/api/auth/session").json()["role"] == "developer"
    assert audit_actions(env).count("invite.sent") == 1
    assert by_action(env, "invite.resent") == [{"email": "again@example.test", "role": "developer"}]


def test_an_address_with_a_pending_verification_registration_is_adopted_by_the_invitation(
    env: Env, owner: Person
) -> None:
    """Choice (docs/architecture.md): a stale unverified user row with the address is not a
    member, so the invitation goes out; accepting it verifies that row and replaces its password
    (the link proves the address), and any verification link it had stops working."""
    now = env.clock()
    with Session(make_engine(env.location)) as session, session.begin():
        session.add(UserRow(email="stale@example.test", password_hash="x", created_at=now))
    token = invite(env, owner, "stale@example.test", "developer")
    person = accept(env, token, name="Stale Person")
    me = person.call("GET", "/api/auth/session").json()
    assert me["role"] == "developer" and me["user"]["name"] == "Stale Person"
    with Session(make_engine(env.location)) as session:
        assert (
            session.scalars(select(UserRow).where(UserRow.email == "stale@example.test"))
            .one()
            .verified_at
        )
        assert session.scalar(select(func.count()).select_from(UserRow)) == 2  # no second row


def test_inviting_without_a_mailer_is_refused_with_the_smtp_hint_and_writes_nothing(
    env: Env, owner: Person
) -> None:
    env.accounts.mailer = None
    refused = owner.call("POST", "/api/invitations", {"emails": ["x@example.test"]})
    assert refused.status_code == 503 and "--smtp-host" in refused.json()["detail"]
    assert open_invitations(env) == 0
    assert owner.call("POST", "/api/invitations/1/resend").status_code == 503
    env.accounts.mailer, env.accounts.public_url = env.mailer, None  # a mailer, no --public-url
    assert owner.call("POST", "/api/invitations", {"emails": ["x@example.test"]}).status_code == 503
    assert open_invitations(env) == 0


# --- resend and revoke ---


def test_a_resend_replaces_the_earlier_link_and_is_limited_to_one_a_minute(
    env: Env, owner: Person
) -> None:
    first = invite(env, owner, "r@example.test")
    (pending,) = owner.call("GET", "/api/members").json()["invitations"]
    again = owner.call("POST", f"/api/invitations/{pending['id']}/resend")
    assert again.status_code == 202
    second = env.mailer.token()
    assert second != first and env.mailer.sent[-1].to == "r@example.test"
    assert accept_status(env, first) == 400  # the earlier link is dead
    too_soon = owner.call("POST", f"/api/invitations/{pending['id']}/resend")
    assert too_soon.status_code == 429 and "retry-after" in too_soon.headers
    env.clock.advance(seconds=61)
    assert owner.call("POST", f"/api/invitations/{pending['id']}/resend").status_code == 202
    assert accept_status(env, second) == 400  # replaced again
    assert accept_status(env, env.mailer.token()) == 200
    assert len(by_action(env, "invite.resent")) == 2


def test_the_new_link_is_valid_for_seven_days_from_the_resend(env: Env, owner: Person) -> None:
    invite(env, owner, "r@example.test")
    (pending,) = owner.call("GET", "/api/members").json()["invitations"]
    env.clock.advance(days=3)
    owner = Person(env, OWNER)  # the session was idle past 12 hours
    assert owner.call("POST", f"/api/invitations/{pending['id']}/resend").status_code == 202
    env.clock.advance(days=6, hours=23)  # 9 days 23 hours after the first, under 7 after the resend
    assert accept_status(env, env.mailer.token()) == 200


def test_revoking_ends_the_link_and_a_revoked_or_used_invitation_cannot_be_resent_or_revoked(
    env: Env, owner: Person
) -> None:
    token = invite(env, owner, "rev@example.test")
    (pending,) = owner.call("GET", "/api/members").json()["invitations"]
    gone = owner.call("DELETE", f"/api/invitations/{pending['id']}")
    assert gone.status_code == 200
    assert accept_status(env, token) == 400
    assert owner.call("GET", "/api/members").json()["invitations"] == []
    assert owner.call("DELETE", f"/api/invitations/{pending['id']}").status_code == 404
    assert owner.call("POST", f"/api/invitations/{pending['id']}/resend").status_code == 404
    assert by_action(env, "invite.revoked") == [{"email": "rev@example.test", "role": "viewer"}]
    used = invite(env, owner, "used@example.test")
    accept(env, used)
    assert owner.call("GET", "/api/members").json()["invitations"] == []
    for invitation_id in (pending["id"] + 1, 999_999):
        assert owner.call("DELETE", f"/api/invitations/{invitation_id}").status_code == 404
        assert owner.call("POST", f"/api/invitations/{invitation_id}/resend").status_code == 404


def test_only_an_admin_or_owner_can_resend_or_revoke(env: Env, owner: Person) -> None:
    invite(env, owner, "x@example.test")
    (pending,) = owner.call("GET", "/api/members").json()["invitations"]
    dev = join(env, owner, "dev@example.test", "developer")
    assert dev.call("DELETE", f"/api/invitations/{pending['id']}").status_code == 403
    assert dev.call("POST", f"/api/invitations/{pending['id']}/resend").status_code == 403
    assert owner.call("GET", "/api/members").json()["invitations"][0]["id"] == pending["id"]


# --- accepting ---


def test_accepting_creates_the_account_with_the_invited_role_verified_and_signs_in(
    env: Env, owner: Person
) -> None:
    token = invite(env, owner, "new@example.test", "developer")
    browser = TestClient(env.app, base_url="http://localhost")
    browser.get("/api/auth/status")
    csrf = {"x-csrf-token": browser.cookies.get("hermetic_csrf") or ""}
    reply = browser.post(
        "/api/invitations/accept",
        json={"token": token, "name": "  Nia New ", "password": PASSWORD},
        headers=csrf,
    )
    assert reply.status_code == 200
    me = reply.json()
    assert me["role"] == "developer" and me["workspace"]["name"] == "Acme"
    assert me["user"]["email"] == "new@example.test" and me["user"]["name"] == "Nia New"
    set_cookie = reply.headers.get_list("set-cookie")
    assert any(c.startswith("hermetic_session=") and "HttpOnly" in c for c in set_cookie)
    assert any(c.startswith("hermetic_csrf=") for c in set_cookie)
    assert browser.get("/api/auth/session").json() == me  # signed in
    assert browser.get("/api/services").status_code == 200
    # Verified by the invitation, and the password works for a later sign-in.
    assert Person(env, "new@example.test").call("GET", "/api/auth/session").status_code == 200
    assert by_action(env, "invite.accepted") == [{"email": "new@example.test", "role": "developer"}]
    # Single use: the same link now says the one thing every bad link says.
    again = browser.post(
        "/api/invitations/accept",
        json={"token": token, "name": "x", "password": PASSWORD},
        headers={"x-csrf-token": browser.cookies.get("hermetic_csrf") or ""},
    )
    assert again.status_code == 400 and again.json()["detail"] == BAD_INVITATION


def test_the_invitee_cannot_choose_the_email_or_the_role(env: Env, owner: Person) -> None:
    token = invite(env, owner, "fixed@example.test", "viewer")
    browser = TestClient(env.app, base_url="http://localhost")
    browser.get("/api/auth/status")
    csrf = {"x-csrf-token": browser.cookies.get("hermetic_csrf") or ""}
    base = {"token": token, "name": "N", "password": PASSWORD}
    for extra in ({"email": "other@example.test"}, {"role": "owner"}, {"role": "admin"}):
        assert (
            browser.post("/api/invitations/accept", json=base | extra, headers=csrf).status_code
            == 422
        )
    assert (
        browser.post(
            "/api/invitations/accept", json={**base, "password": "short"}, headers=csrf
        ).status_code
        == 422
    )
    assert open_invitations(env) == 1  # none of that used the link


def test_an_unknown_expired_revoked_and_used_link_get_the_same_reply(
    env: Env, owner: Person
) -> None:
    expired = invite(env, owner, "expired@example.test")
    revoked = invite(env, owner, "revoked@example.test")
    used = invite(env, owner, "used@example.test")
    accept(env, used)
    ids = {i["email"]: i["id"] for i in owner.call("GET", "/api/members").json()["invitations"]}
    owner.call("DELETE", f"/api/invitations/{ids['revoked@example.test']}")
    env.clock.advance(days=7, seconds=1)
    replies = []
    for token in ("unknown-token", expired, revoked, used):
        browser = TestClient(env.app, base_url="http://localhost")
        browser.get("/api/auth/status")
        csrf = {"x-csrf-token": browser.cookies.get("hermetic_csrf") or ""}
        accepted = browser.post(
            "/api/invitations/accept",
            json={"token": token, "name": "N", "password": PASSWORD},
            headers=csrf,
        )
        previewed = browser.post("/api/invitations/preview", json={"token": token}, headers=csrf)
        replies.append(
            (accepted.status_code, accepted.json(), previewed.status_code, previewed.json())
        )
        assert "set-cookie" not in accepted.headers or "hermetic_session" not in str(
            accepted.headers.get_list("set-cookie")
        )
    assert len({json.dumps(r) for r in replies}) == 1
    assert replies[0][:2] == (400, {"detail": BAD_INVITATION, "code": "bad_link"})


def test_the_preview_shows_the_workspace_the_fixed_email_and_the_role(
    env: Env, owner: Person
) -> None:
    token = invite(env, owner, "view@example.test", "admin")
    anonymous = TestClient(env.app, base_url="http://localhost")
    anonymous.get("/api/auth/status")
    preview = anonymous.post(
        "/api/invitations/preview",
        json={"token": token},
        headers={"x-csrf-token": anonymous.cookies.get("hermetic_csrf") or ""},
    )
    assert preview.json() == {"workspace": "Acme", "email": "view@example.test", "role": "admin"}
    assert open_invitations(env) == 1  # looking does not use it


def test_opening_and_accepting_are_rate_limited_per_source_like_the_other_public_routes(
    env: Env,
) -> None:
    browser = TestClient(env.app, base_url="http://localhost")
    browser.get("/api/auth/status")
    csrf = {"x-csrf-token": browser.cookies.get("hermetic_csrf") or ""}
    body = {"token": "guess", "name": "N", "password": PASSWORD}
    codes = [
        browser.post("/api/invitations/accept", json=body, headers=csrf).status_code
        for _ in range(11)
    ]
    assert codes == [400] * 10 + [429]
    # Previewing has a budget of its own: a page that previews and then accepts costs one of each.
    previews = [
        browser.post("/api/invitations/preview", json={"token": "x"}, headers=csrf).status_code
        for _ in range(11)
    ]
    assert previews == [400] * 10 + [429]
    env.clock.advance(seconds=601)
    assert (
        browser.post("/api/invitations/preview", json={"token": "x"}, headers=csrf).status_code
        == 400
    )
    assert browser.post("/api/invitations/accept", json=body, headers=csrf).status_code == 400


def test_a_made_up_link_costs_no_argon2_hash_and_a_busy_server_leaves_a_real_one_unused(
    env: Env, owner: Person
) -> None:
    token = invite(env, owner, "busy@example.test")
    env.accounts._hashing_slots = 0  # every place taken
    browser = TestClient(env.app, base_url="http://localhost")
    browser.get("/api/auth/status")
    csrf = {"x-csrf-token": browser.cookies.get("hermetic_csrf") or ""}
    body = {"name": "N", "password": PASSWORD}
    assert (
        browser.post(
            "/api/invitations/accept", json={**body, "token": "nope"}, headers=csrf
        ).status_code
        == 400
    )
    busy = browser.post("/api/invitations/accept", json={**body, "token": token}, headers=csrf)
    assert busy.status_code == 503 and busy.headers["retry-after"] == "1"
    assert open_invitations(env) == 1
    env.accounts._hashing_slots = 4
    assert accept_status(env, token) == 200


def test_accepting_in_a_browser_that_holds_another_session_replaces_that_cookie(
    env: Env, owner: Person
) -> None:
    token = invite(env, owner, "someone@example.test", "viewer")
    reply = owner.call(
        "POST", "/api/invitations/accept", {"token": token, "name": "N", "password": PASSWORD}
    )
    assert reply.status_code == 200 and reply.json()["user"]["email"] == "someone@example.test"
    # The browser now holds the new person's session, not the Owner's.
    assert owner.call("GET", "/api/auth/session").json()["role"] == "viewer"


# --- changing a role ---


def test_a_role_change_takes_effect_on_the_next_request_and_is_audited_with_from_and_to(
    env: Env, owner: Person
) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    assert admin.call("GET", "/api/members").status_code == 200
    changed = owner.call(
        "PATCH", f"/api/members/{user_id(env, 'admin@example.test')}", {"role": "viewer"}
    )
    assert changed.status_code == 200 and changed.json()["role"] == "viewer"
    assert admin.call("GET", "/api/members").status_code == 403  # the very next request
    assert admin.call("GET", "/api/services").status_code == 200
    (event,) = [e for e in env.audit() if e[0] == "member.role_changed"]
    assert event[1] == user_id(env, OWNER) and event[3] == {"from": "admin", "to": "viewer"}
    # Setting the role a person already has writes nothing.
    owner.call("PATCH", f"/api/members/{user_id(env, 'admin@example.test')}", {"role": "viewer"})
    assert audit_actions(env).count("member.role_changed") == 1


def test_an_admin_may_change_their_own_role_and_other_peoples_but_never_the_owners(
    env: Env, owner: Person
) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    other = join(env, owner, "other@example.test", "admin")
    dev = join(env, owner, "dev@example.test", "developer")
    up = admin.call("PATCH", f"/api/members/{user_id(env, dev.email)}", {"role": "admin"})
    assert up.status_code == 200 and roles(env)["dev@example.test"] == "admin"
    down = admin.call("PATCH", f"/api/members/{user_id(env, other.email)}", {"role": "viewer"})
    assert down.status_code == 200
    at_owner = admin.call("PATCH", f"/api/members/{user_id(env, OWNER)}", {"role": "viewer"})
    assert at_owner.status_code == 403 and "Owner" in at_owner.json()["detail"]
    own = admin.call("PATCH", f"/api/members/{user_id(env, admin.email)}", {"role": "developer"})
    assert own.status_code == 200 and own.json()["role"] == "developer"
    assert roles(env)[OWNER] == "owner"
    assert admin.call("GET", "/api/members").status_code == 403  # they lowered themselves


def test_the_owner_cannot_be_demoted_by_anyone_not_even_themselves(env: Env, owner: Person) -> None:
    for role in ("admin", "developer", "viewer"):
        refused = owner.call("PATCH", f"/api/members/{user_id(env, OWNER)}", {"role": role})
        assert refused.status_code == 403 and "transfer ownership" in refused.json()["detail"]
    assert roles(env) == {OWNER: "owner"}


def test_viewers_and_developers_cannot_change_roles_and_unknown_members_are_404(
    env: Env, owner: Person
) -> None:
    viewer = join(env, owner, "v@example.test", "viewer")
    dev = join(env, owner, "d@example.test", "developer")
    for person in (viewer, dev):
        refused = person.call(
            "PATCH", f"/api/members/{user_id(env, viewer.email)}", {"role": "admin"}
        )
        assert refused.status_code == 403
    assert roles(env)["v@example.test"] == "viewer"
    assert owner.call("PATCH", "/api/members/999999", {"role": "viewer"}).status_code == 404
    assert owner.call("PATCH", "/api/members/0", {"role": "viewer"}).status_code == 422
    assert owner.call("PATCH", f"/api/members/{10**30}", {"role": "viewer"}).status_code == 422


# --- removing ---


def test_removing_a_person_signs_them_out_everywhere_and_keeps_their_history(
    env: Env, owner: Person
) -> None:
    dev = join(env, owner, "dev@example.test", "developer")
    second_browser = Person(env, "dev@example.test")
    env.runs.save(make_record("r1"))
    audit_before = len([e for e in env.audit() if e[1] == user_id(env, dev.email)])
    assert audit_before > 0
    removed = owner.call("DELETE", f"/api/members/{user_id(env, dev.email)}")
    assert removed.status_code == 200
    for browser in (dev, second_browser):
        assert browser.call("GET", "/api/auth/session").status_code == 401  # the next request
        assert browser.call("GET", "/api/services").status_code == 401
    assert "dev@example.test" not in roles(env)
    with Session(make_engine(env.location)) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(SessionRow)
                .where(SessionRow.user_id == user_id(env, "dev@example.test"))
            )
            == 0
        )
        assert session.scalar(select(func.count()).select_from(RunRow)) == 1  # the runs stay
        assert session.scalars(select(UserRow).where(UserRow.email == "dev@example.test")).one()
    after = [e for e in env.audit() if e[1] == user_id(env, "dev@example.test")]
    assert len(after) == audit_before  # their history is not touched
    (event,) = [e for e in env.audit() if e[0] == "member.removed"]
    assert event[1] == user_id(env, OWNER) and event[3] == {"role": "developer"}
    listed = [m["email"] for m in owner.call("GET", "/api/members").json()["members"]]
    assert listed == [OWNER]


def test_a_removed_person_cannot_sign_in_and_can_be_invited_again_with_a_new_password(
    env: Env, owner: Person
) -> None:
    joined = join(env, owner, "back@example.test", "developer")
    the_id = user_id(env, joined.email)
    owner.call("DELETE", f"/api/members/{the_id}")
    env.client.get("/api/auth/status")
    refused = env.sign_in("back@example.test")
    assert refused.status_code == 403 and "no longer a member" in refused.json()["detail"]
    assert env.client.get("/api/auth/session").status_code == 401
    sign_ins = [e for e in env.audit() if e[0] == "auth.sign_in" and e[1] == the_id]
    assert sign_ins == []  # the refused sign-in opened no session and wrote no event
    again = accept(
        env, invite(env, owner, "back@example.test", "viewer"), password="a brand new pass"
    )
    assert (
        user_id(env, "back@example.test") == the_id
    )  # the same person, so their history stays theirs
    assert again.call("GET", "/api/auth/session").json()["role"] == "viewer"
    assert env.sign_in("back@example.test", PASSWORD).status_code == 401  # the old password is gone
    assert Person(env, "back@example.test", "a brand new pass")


def test_the_owner_cannot_be_removed_or_leave_and_an_admin_cannot_remove_them(
    env: Env, owner: Person
) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    assert owner.call("DELETE", f"/api/members/{user_id(env, OWNER)}").status_code == 403
    refused = admin.call("DELETE", f"/api/members/{user_id(env, OWNER)}")
    assert refused.status_code == 403 and "transfer ownership" in refused.json()["detail"]
    assert roles(env)[OWNER] == "owner" and owner.call("GET", "/api/members").status_code == 200


def test_an_admin_can_remove_others_but_not_themselves_and_a_viewer_or_developer_cannot(
    env: Env, owner: Person
) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    viewer = join(env, owner, "v@example.test", "viewer")
    dev = join(env, owner, "d@example.test", "developer")
    assert viewer.call("DELETE", f"/api/members/{user_id(env, dev.email)}").status_code == 403
    assert dev.call("DELETE", f"/api/members/{user_id(env, viewer.email)}").status_code == 403
    assert admin.call("DELETE", f"/api/members/{user_id(env, viewer.email)}").status_code == 200
    assert admin.call("DELETE", f"/api/members/{user_id(env, admin.email)}").status_code == 403
    assert owner.call("DELETE", f"/api/members/{user_id(env, OWNER)}").status_code == 403
    assert roles(env) == {
        OWNER: "owner",
        "admin@example.test": "admin",
        "d@example.test": "developer",
    }
    assert owner.call("DELETE", "/api/members/999999").status_code == 404


# --- transferring ownership ---


def test_the_owner_hands_the_workspace_to_an_admin_and_becomes_an_admin(
    env: Env, owner: Person
) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    done = owner.call(
        "POST",
        "/api/members/transfer-ownership",
        {"user_id": user_id(env, admin.email), "password": PASSWORD},
    )
    assert done.status_code == 200
    assert roles(env) == {OWNER: "admin", "admin@example.test": "owner"}
    assert admin.call("GET", "/api/auth/session").json()["role"] == "owner"  # the next request
    assert owner.call("GET", "/api/auth/session").json()["role"] == "admin"
    (event,) = [e for e in env.audit() if e[0] == "ownership.transferred"]
    assert event[1] == user_id(env, OWNER)
    assert event[3] == {"from": user_id(env, OWNER), "to": user_id(env, admin.email)}
    # The old Owner is an ordinary Admin now: they cannot transfer, change or remove the new Owner.
    again = owner.call(
        "POST",
        "/api/members/transfer-ownership",
        {"user_id": user_id(env, admin.email), "password": PASSWORD},
    )
    assert again.status_code == 403
    assert owner.call("DELETE", f"/api/members/{user_id(env, admin.email)}").status_code == 403
    with Session(make_engine(env.location)) as session:
        owners = session.scalar(
            select(func.count()).select_from(MembershipRow).where(MembershipRow.role == "owner")
        )
        assert owners == 1


def test_ownership_goes_to_an_admin_only_and_never_to_oneself_or_a_stranger(
    env: Env, owner: Person
) -> None:
    dev = join(env, owner, "dev@example.test", "developer")
    viewer = join(env, owner, "v@example.test", "viewer")
    for person in (dev, viewer):
        refused = owner.call(
            "POST",
            "/api/members/transfer-ownership",
            {"user_id": user_id(env, person.email), "password": PASSWORD},
        )
        assert refused.status_code == 409 and "Admin" in refused.json()["detail"]
    mine = {"user_id": user_id(env, OWNER), "password": PASSWORD}
    assert owner.call("POST", "/api/members/transfer-ownership", mine).status_code == 409
    nobody = {"user_id": 999_999, "password": PASSWORD}
    assert owner.call("POST", "/api/members/transfer-ownership", nobody).status_code == 404
    assert roles(env)[OWNER] == "owner"
    assert not [e for e in env.audit() if e[0] == "ownership.transferred"]


def test_only_the_owner_can_transfer_even_an_admin(env: Env, owner: Person) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    other = join(env, owner, "other@example.test", "admin")
    body = {"user_id": user_id(env, other.email), "password": PASSWORD}
    for person in (admin, join(env, owner, "d@example.test", "developer")):
        assert person.call("POST", "/api/members/transfer-ownership", body).status_code == 403
    assert roles(env)[OWNER] == "owner"


def test_a_wrong_password_for_a_transfer_is_counted_like_a_failed_sign_in_with_the_same_reply(
    env: Env, owner: Person
) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    body = {"user_id": user_id(env, admin.email), "password": "wrong wrong wrong"}
    wrong_change = owner.call(
        "POST",
        "/api/account/password",
        {"current_password": "wrong wrong wrong", "new_password": "another long password"},
    )
    statuses = []
    for _ in range(6):
        statuses.append(owner.call("POST", "/api/members/transfer-ownership", body))
        env.clock.advance(seconds=5)
    assert statuses[0].json() == wrong_change.json()  # the same reply as a wrong password
    assert statuses[0].status_code == 403 and statuses[-1].status_code == 429
    assert roles(env)[OWNER] == "owner"
    # It is the same counter: the pause also holds the right password, and a sign-in from that
    # source with the Owner's address is paused too.
    right = owner.call(
        "POST",
        "/api/members/transfer-ownership",
        {"user_id": user_id(env, admin.email), "password": PASSWORD},
    )
    assert right.status_code == 429
    assert env.sign_in(OWNER).status_code == 429
    assert [e for e in env.audit() if e[0] == "auth.sign_in_throttled"]


def test_failed_sign_ins_count_against_a_transfer_from_the_same_source(
    env: Env, owner: Person
) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    other = TestClient(env.app, base_url="http://localhost")
    other.get("/api/auth/status")
    for _ in range(5):
        other.post(
            "/api/auth/sign-in",
            json={"email": OWNER, "password": "wrong wrong wrong"},
            headers={"x-csrf-token": other.cookies.get("hermetic_csrf") or ""},
        )
        env.clock.advance(seconds=5)
    paused = owner.call(
        "POST",
        "/api/members/transfer-ownership",
        {"user_id": user_id(env, admin.email), "password": PASSWORD},
    )
    assert paused.status_code == 429 and roles(env)[OWNER] == "owner"


# --- the audit trail and atomicity ---


def test_every_change_writes_its_event_without_a_token_a_password_or_a_hash(
    env: Env, owner: Person
) -> None:
    token = invite(env, owner, "a@example.test", "admin")
    other = invite(env, owner, "b@example.test", "viewer")
    (pending, second) = owner.call("GET", "/api/members").json()["invitations"]
    owner.call("POST", f"/api/invitations/{second['id']}/resend")
    owner.call("DELETE", f"/api/invitations/{second['id']}")
    admin = accept(env, token)
    owner.call("PATCH", f"/api/members/{user_id(env, admin.email)}", {"role": "developer"})
    owner.call("PATCH", f"/api/members/{user_id(env, admin.email)}", {"role": "admin"})
    owner.call(
        "POST",
        "/api/members/transfer-ownership",
        {"user_id": user_id(env, admin.email), "password": PASSWORD},
    )
    admin.call("DELETE", f"/api/members/{user_id(env, OWNER)}")
    seen = set(audit_actions(env))
    assert {
        "invite.sent",
        "invite.resent",
        "invite.revoked",
        "invite.accepted",
        "member.role_changed",
        "member.removed",
        "ownership.transferred",
    } <= seen
    everything = json.dumps(env.audit())
    for secret in (token, other, PASSWORD, "argon2", "token_hash"):
        assert secret not in everything
    # Emails appear only on the invite.* events (the spec allows the address an invitation went to).
    for action, _actor, _ip, detail in env.audit():
        if not action.startswith("invite."):
            assert "@" not in json.dumps(detail), action
    assert all(ip is not None for action, _a, ip, _d in env.audit() if action.startswith("invite"))
    assert pending["email"] == "a@example.test"


STATE_CHANGES = {
    "invite": lambda env, o, ids: o.call(
        "POST", "/api/invitations", {"emails": ["z@example.test"]}
    ),
    "resend": lambda env, o, ids: o.call("POST", f"/api/invitations/{ids['invitation']}/resend"),
    "revoke": lambda env, o, ids: o.call("DELETE", f"/api/invitations/{ids['invitation']}"),
    "role": lambda env, o, ids: o.call("PATCH", f"/api/members/{ids['dev']}", {"role": "viewer"}),
    "remove": lambda env, o, ids: o.call("DELETE", f"/api/members/{ids['dev']}"),
    "transfer": lambda env, o, ids: o.call(
        "POST", "/api/members/transfer-ownership", {"user_id": ids["admin"], "password": PASSWORD}
    ),
}


@pytest.mark.parametrize("name", list(STATE_CHANGES))
def test_a_change_is_written_in_the_same_transaction_as_its_audit_event(
    env: Env, owner: Person, name: str
) -> None:
    """If the audit insert fails the change must not stand: make the audit table refuse writes."""
    dev = join(env, owner, "dev@example.test", "developer")
    admin = join(env, owner, "admin@example.test", "admin")
    invite(env, owner, "pending@example.test")
    (pending,) = owner.call("GET", "/api/members").json()["invitations"]
    ids = {
        "dev": user_id(env, dev.email),
        "admin": user_id(env, admin.email),
        "invitation": pending["id"],
    }
    before = (roles(env), open_invitations(env))
    with make_engine(env.location).begin() as connection:
        connection.execute(text("DROP TABLE audit_events"))
    reply = STATE_CHANGES[name](env, owner, ids)
    assert reply.status_code == 500
    after = (roles(env), open_invitations(env))
    assert after == before
    with Session(make_engine(env.location)) as session:
        assert (
            session.scalar(
                select(func.count()).select_from(SessionRow).where(SessionRow.user_id == ids["dev"])
            )
            or 0
        ) >= 1  # a removal that failed did not end the person's sessions


def test_accepting_is_written_in_the_same_transaction_as_its_audit_event(
    env: Env, owner: Person
) -> None:
    token = invite(env, owner, "new@example.test")
    with make_engine(env.location).begin() as connection:
        connection.execute(text("DROP TABLE audit_events"))
    assert accept_status(env, token) == 500
    with Session(make_engine(env.location)) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(InvitationRow)
                .where(InvitationRow.accepted_at.is_not(None))
            )
            == 0
        )
        assert (
            session.scalars(
                select(UserRow).where(UserRow.email == "new@example.test")
            ).one_or_none()
            is None
        )


# --- mail failures and the shape of the answers ---


def test_a_failing_mailer_is_logged_by_kind_and_changes_no_reply(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    env = make_env(tmp_path, mailer=MemoryMailer())
    env.register_and_verify()
    owner = Person(env, OWNER)
    env.mailer.fail = True
    with caplog.at_level(logging.ERROR, logger="hermetic.web"):
        reply = owner.call("POST", "/api/invitations", {"emails": ["x@example.test"]})
    assert reply.status_code == 202 and "could not send a mail (OSError)" in caplog.text
    assert "x@example.test" not in caplog.text and "smtp is down" not in caplog.text
    assert open_invitations(env) == 1  # the invitation exists: Resend can try again


def test_new_routes_need_the_csrf_header(env: Env, owner: Person) -> None:
    invite(env, owner, "x@example.test")
    (pending,) = owner.call("GET", "/api/members").json()["invitations"]
    for method, path, body in (
        ("POST", "/api/invitations", {"emails": ["y@example.test"]}),
        ("POST", f"/api/invitations/{pending['id']}/resend", None),
        ("DELETE", f"/api/invitations/{pending['id']}", None),
        ("PATCH", f"/api/members/{user_id(env, OWNER)}", {"role": "viewer"}),
        ("DELETE", "/api/members/999999", None),
        ("POST", "/api/members/leave", {"password": PASSWORD}),
        ("POST", "/api/members/transfer-ownership", {"user_id": 1, "password": PASSWORD}),
        ("POST", "/api/invitations/accept", {"token": "t", "name": "n", "password": PASSWORD}),
        ("POST", "/api/invitations/preview", {"token": "t"}),
    ):
        refused = owner.client.request(method, path, json=body)  # no X-CSRF-Token
        assert refused.status_code == 403, (method, path)
        assert "CSRF" in refused.json()["detail"]


def test_a_signed_out_request_to_an_admin_route_is_a_401(env: Env, owner: Person) -> None:
    stranger = TestClient(env.app, base_url="http://localhost")
    stranger.get("/api/auth/status")
    csrf = {"x-csrf-token": stranger.cookies.get("hermetic_csrf") or ""}
    assert stranger.get("/api/members").status_code == 401
    assert (
        stranger.post(
            "/api/invitations", json={"emails": ["x@example.test"]}, headers=csrf
        ).status_code
        == 401
    )
    assert stranger.delete("/api/members/1", headers=csrf).status_code == 401


def test_a_server_without_a_database_answers_404_for_every_new_route(tmp_path: Path) -> None:
    from hermetic.history import FileRunStore
    from hermetic.web import create_app

    client = TestClient(create_app(FileRunStore(tmp_path)), base_url="http://localhost")
    for method, path in (
        ("GET", "/api/members"),
        ("PATCH", "/api/members/1"),
        ("DELETE", "/api/members/1"),
        ("POST", "/api/members/leave"),
        ("POST", "/api/members/transfer-ownership"),
        ("POST", "/api/invitations"),
        ("POST", "/api/invitations/1/resend"),
        ("DELETE", "/api/invitations/1"),
        ("POST", "/api/invitations/preview"),
        ("POST", "/api/invitations/accept"),
    ):
        reply = client.request(method, path, json={})
        assert reply.status_code == 404, path
        assert "database history" in reply.json()["detail"]


# --- an invitation does not outlive its inviter's right to grant the role ---


def test_removing_an_admin_revokes_the_invitations_they_issued(env: Env, owner: Person) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    token = invite(env, admin, "friend@example.test", "admin")
    kept = invite(env, owner, "other@example.test", "viewer")
    assert owner.call("DELETE", f"/api/members/{user_id(env, admin.email)}").status_code == 200
    assert accept_status(env, token) == 400  # the standard answer for a link that is not open
    assert open_invitations(env) == 1
    (event,) = by_action(env, "invite.revoked")
    assert event == {"email": "friend@example.test", "role": "admin"}
    assert accept_status(env, kept) == 200  # an invitation from someone still entitled stays


def test_demoting_an_admin_revokes_their_invitations_but_setting_the_same_role_does_not(
    env: Env, owner: Person
) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    token = invite(env, admin, "friend@example.test", "admin")
    the_id = user_id(env, admin.email)
    assert owner.call("PATCH", f"/api/members/{the_id}", {"role": "admin"}).status_code == 200
    assert open_invitations(env) == 1  # no change of role, nothing revoked
    assert owner.call("PATCH", f"/api/members/{the_id}", {"role": "developer"}).status_code == 200
    assert open_invitations(env) == 0
    assert accept_status(env, token) == 400


# --- a resend is a mail too ---


def test_resends_count_against_the_admins_hourly_cap(
    env: Env, owner: Person, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("hermetic.web.auth.service.INVITES_PER_PERSON", (3, 3600.0))
    invite(env, owner, "one@example.test")  # 1 of 3
    (pending,) = owner.call("GET", "/api/members").json()["invitations"]
    for _ in range(2):  # 2 and 3
        assert owner.call("POST", f"/api/invitations/{pending['id']}/resend").status_code == 202
        env.clock.advance(seconds=61)
    capped = owner.call("POST", f"/api/invitations/{pending['id']}/resend")
    assert capped.status_code == 429 and "retry-after" in capped.headers


def test_an_invitation_sent_again_belongs_to_whoever_sent_it_last(env: Env, owner: Person) -> None:
    first = join(env, owner, "first@example.test", "admin")
    second = join(env, owner, "second@example.test", "admin")
    invite(env, first, "friend@example.test", "viewer")
    token = invite(env, second, "friend@example.test", "admin")  # the same row, a new link
    assert owner.call("DELETE", f"/api/members/{user_id(env, first.email)}").status_code == 200
    assert open_invitations(env) == 1  # the first Admin's removal leaves the second one's link
    assert owner.call("DELETE", f"/api/members/{user_id(env, second.email)}").status_code == 200
    assert accept_status(env, token) == 400


# --- leaving the workspace ---


def tokens_of(env: Env, email: str) -> list[ApiTokenRow]:
    with Session(make_engine(env.location)) as session:
        return list(
            session.scalars(
                select(ApiTokenRow).where(ApiTokenRow.user_id == user_id(env, email))
            ).all()
        )


def test_a_member_leaves_and_loses_every_way_in_but_leaves_their_history(
    env: Env, owner: Person
) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    me = user_id(env, admin.email)
    secret = admin.call("POST", "/api/tokens", {"name": "ci"}).json()["secret"]
    pending = invite(env, admin, "friend@example.test", "viewer")
    second = Person(env, admin.email)  # a second session
    env.runs.save(make_record("r1"))
    left = admin.call("POST", "/api/members/leave", {"password": PASSWORD})
    assert left.status_code == 200 and left.json() == {
        "detail": "you left the workspace: you are signed out everywhere"
    }
    assert "hermetic_session" not in admin.client.cookies or not admin.client.cookies.get(
        "hermetic_session"
    )
    for browser in (admin, second):  # every session ended
        assert browser.call("GET", "/api/auth/session").status_code in (401, 403)
    assert admin.email not in roles(env)
    assert accept_status(env, pending) == 400  # the invitation they issued is revoked
    (token,) = tokens_of(env, admin.email)
    assert token.revoked_at is not None
    assert (
        env.client.post(
            "/api/services/s/runs",
            content=b"{}",
            headers={"authorization": f"Bearer {secret}"},
        ).status_code
        == 401
    )
    assert env.sign_in(admin.email).status_code == 403  # a removed account is told so
    with Session(make_engine(env.location)) as session:
        assert session.get(UserRow, me) is not None  # the person stays, so their history does
    (event,) = [e for e in env.audit() if e[0] == "member.left"]
    assert event[1] == me and event[3] == {"role": "admin"}
    revoked = {a: d for a, _x, _i, d in env.audit() if a in {"token.revoked", "invite.revoked"}}
    assert revoked["token.revoked"]["reason"] == "member left"
    assert revoked["invite.revoked"]["email"] == "friend@example.test"
    assert not [e for e in env.audit() if e[0] == "member.removed"]
    # An Admin can invite them again, and the same account comes back.
    again = accept(env, invite(env, owner, admin.email, "viewer"))
    assert user_id(env, again.email) == me and roles(env)[admin.email] == "viewer"


@pytest.mark.parametrize("role", ["developer", "viewer"])
def test_every_role_but_the_owner_can_leave(env: Env, owner: Person, role: str) -> None:
    person = join(env, owner, f"{role}@example.test", role)
    assert person.call("POST", "/api/members/leave", {"password": PASSWORD}).status_code == 200
    assert f"{role}@example.test" not in roles(env)
    (event,) = by_action(env, "member.left")
    assert event == {"role": role}


def test_the_owner_cannot_leave_and_is_told_to_transfer_ownership(env: Env, owner: Person) -> None:
    refused = owner.call("POST", "/api/members/leave", {"password": PASSWORD})
    assert refused.status_code == 403
    assert refused.json()["code"] == "owner_protected"
    assert "transfer ownership" in refused.json()["detail"]
    assert roles(env)[OWNER] == "owner" and not by_action(env, "member.left")
    assert owner.call("GET", "/api/auth/session").status_code == 200  # still signed in


def test_a_wrong_password_does_not_leave_and_is_throttled_like_a_failed_sign_in(
    env: Env, owner: Person
) -> None:
    dev = join(env, owner, "dev@example.test", "developer")
    wrong = {"password": "wrong wrong wrong"}
    replies = []
    for _ in range(6):
        replies.append(dev.call("POST", "/api/members/leave", wrong))
        env.clock.advance(seconds=5)
    assert replies[0].status_code == 403 and replies[0].json()["code"] == "wrong_password"
    assert replies[-1].status_code == 429 and replies[-1].json()["code"] == "throttled"
    right = dev.call("POST", "/api/members/leave", {"password": PASSWORD})
    assert right.status_code == 429  # the same counter: the pause holds the right password too
    assert dev.email in roles(env) and not by_action(env, "member.left")


def test_someone_who_is_no_longer_a_member_cannot_leave_again(env: Env, owner: Person) -> None:
    dev = join(env, owner, "dev@example.test", "developer")
    owner.call("DELETE", f"/api/members/{user_id(env, dev.email)}")
    assert dev.call("POST", "/api/members/leave", {"password": PASSWORD}).status_code in (401, 403)
    assert not by_action(env, "member.left")


def test_leaving_is_written_in_the_same_transaction_as_its_audit_event(
    env: Env, owner: Person
) -> None:
    dev = join(env, owner, "dev@example.test", "developer")
    with make_engine(env.location).begin() as connection:
        connection.execute(text("DROP TABLE audit_events"))
    assert dev.call("POST", "/api/members/leave", {"password": PASSWORD}).status_code == 500
    assert dev.email in roles(env)
    with Session(make_engine(env.location)) as session:
        assert (
            session.scalar(
                select(func.count())
                .select_from(SessionRow)
                .where(SessionRow.user_id == user_id(env, dev.email))
            )
            or 0
        ) >= 1


def test_the_store_refuses_a_stranger_and_the_owner_directly(env: Env) -> None:
    from hermetic.history.accounts import MemberRuleError

    owner_id = env.store.user_by_email(OWNER).id  # type: ignore[union-attr]
    common = {"org_id": 1, "now": env.clock(), "source_ip": None}
    with pytest.raises(MemberRuleError) as stranger:
        env.store.leave(user_id=99_999, **common)  # type: ignore[arg-type]
    assert stranger.value.rule == "not_found"
    with pytest.raises(MemberRuleError) as owner_refused:
        env.store.leave(user_id=owner_id, **common)  # type: ignore[arg-type]
    assert owner_refused.value.rule == "owner_protected"
