"""The member and invitation methods of SqlAccountStore on their own: the rules are checked in the
store, inside the transaction, whatever the route in front of it let through."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from hermetic.history.accounts import MemberRuleError, Role
from hermetic.history.sql_models import MembershipRow, OrgRow
from hermetic.history.sql_store import make_engine
from tests.accounts_support import Env, Person, invite, make_env

OWNER = "owner@example.test"


@pytest.fixture
def env(tmp_path: Path) -> Env:
    env = make_env(tmp_path)
    env.register_and_verify()
    return env


def ids(env: Env) -> tuple[int, int]:
    """The org id and the Owner's user id."""
    return 1, env.store.user_by_email(OWNER).id  # type: ignore[union-attr]


def common(env: Env) -> dict[str, Any]:
    return {"org_id": ids(env)[0], "now": env.clock(), "source_ip": None}


def test_only_an_admin_or_owner_can_act_whoever_the_caller_claims_to_be(env: Env) -> None:
    viewer = env.add_member("v@example.test", "viewer")
    stranger = 99_999  # not a member at all
    for actor in (viewer, stranger):
        with pytest.raises(MemberRuleError) as refused:
            env.store.invite(
                actor_user_id=actor,
                token_hashes={"x@example.test": "h"},
                role=Role.viewer,
                expires_at=env.clock() + timedelta(days=7),
                **common(env),
            )
        assert refused.value.rule == "forbidden"
        with pytest.raises(MemberRuleError):
            env.store.change_role(
                actor_user_id=actor, user_id=viewer, role=Role.admin, **common(env)
            )
        with pytest.raises(MemberRuleError):
            env.store.remove_member(actor_user_id=actor, user_id=viewer, **common(env))
        with pytest.raises(MemberRuleError):
            env.store.revoke_invitation(actor_user_id=actor, invitation_id=1, **common(env))
    assert env.store.list_members(org_id=1)[1] == []


def test_owner_is_never_granted_by_an_invitation_or_a_role_change(env: Env) -> None:
    _, owner = ids(env)
    admin = env.add_member("a@example.test", "admin")
    with pytest.raises(MemberRuleError) as refused:
        env.store.invite(
            actor_user_id=owner,
            token_hashes={"x@example.test": "h"},
            role=Role.owner,
            expires_at=env.clock() + timedelta(days=7),
            **common(env),
        )
    assert refused.value.rule == "owner_protected"
    with pytest.raises(MemberRuleError) as refused:
        env.store.change_role(actor_user_id=owner, user_id=admin, role=Role.owner, **common(env))
    assert refused.value.rule == "owner_protected"


def test_a_second_owner_is_impossible_in_the_database_too(env: Env) -> None:
    admin = env.add_member("a@example.test", "admin")
    engine = make_engine(env.location)
    with pytest.raises(IntegrityError), Session(engine) as session, session.begin():
        row = session.scalars(select(MembershipRow).where(MembershipRow.user_id == admin)).one()
        row.role = "owner"


def test_only_the_owner_can_transfer_and_the_swap_leaves_one_owner(env: Env) -> None:
    _, owner = ids(env)
    admin = env.add_member("a@example.test", "admin")
    other = env.add_member("b@example.test", "admin")
    with pytest.raises(MemberRuleError) as refused:
        env.store.transfer_ownership(actor_user_id=admin, user_id=other, **common(env))
    assert refused.value.rule == "forbidden"
    with pytest.raises(MemberRuleError):
        env.store.transfer_ownership(actor_user_id=99_999, user_id=other, **common(env))
    # The receiver has a lower id than the giver would after a swap in the other direction:
    # the swap works whichever row SQLAlchemy would have flushed first.
    env.store.transfer_ownership(actor_user_id=owner, user_id=other, **common(env))
    env.store.transfer_ownership(actor_user_id=other, user_id=admin, **common(env))
    with Session(make_engine(env.location)) as session:
        found = {m.user_id: m.role for m in session.scalars(select(MembershipRow))}
    assert found == {owner: "admin", admin: "owner", other: "admin"}


def test_a_link_that_is_not_open_accepts_nothing_and_writes_nothing(env: Env) -> None:
    result = env.store.accept_invitation(
        token_hash="0" * 64,
        name="N",
        password_hash="x",
        session_token_hash="s" * 64,
        session_expires_at=env.clock() + timedelta(days=7),
        **{k: v for k, v in common(env).items() if k != "org_id"},
    )
    assert result is None
    assert env.store.user_by_email("n@example.test") is None
    assert len([a for a in env.audit() if a[0].startswith("invite.")]) == 0


def test_the_membership_check_follows_removal(env: Env) -> None:
    _, owner = ids(env)
    member = env.add_member("m@example.test", "viewer")
    assert env.store.is_member(member) and not env.store.is_member(99_999)
    env.store.remove_member(actor_user_id=owner, user_id=member, **common(env))
    assert not env.store.is_member(member)
    assert env.store.user_by_email("m@example.test") is not None  # the person stays


def test_nobody_removes_themselves(env: Env) -> None:
    admin = env.add_member("a@example.test", "admin")
    with pytest.raises(MemberRuleError) as refused:
        env.store.remove_member(actor_user_id=admin, user_id=admin, **common(env))
    assert refused.value.rule == "forbidden"
    assert env.store.is_member(admin)
    _, owner = ids(env)
    with pytest.raises(MemberRuleError) as refused:
        env.store.remove_member(actor_user_id=owner, user_id=owner, **common(env))
    assert refused.value.rule == "owner_protected"  # the Owner is told to transfer ownership


def test_the_second_org_does_not_see_the_first_ones_people(env: Env) -> None:
    """Memberships and invitations are always read for one org id (NOT NULL columns): another
    org id lists nothing. (One workspace per install today; multi-tenancy builds on this.)"""
    owner = Person(env, OWNER)
    invite(env, owner, "x@example.test")
    assert env.store.list_members(org_id=2) == ([], [])
    with Session(make_engine(env.location)) as session:
        assert session.scalars(select(OrgRow)).one().id == 1
    members, invitations = env.store.list_members(org_id=1)
    assert [m.email for m in members] == [OWNER]
    assert [i.email for i in invitations] == ["x@example.test"]


def test_an_invitation_used_between_the_lookup_and_the_claim_is_refused_like_any_bad_link(
    tmp_path: Path,
) -> None:
    class Racing:
        """The link is claimed by another request after the page's lookup and before the write."""

        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

        def accept_invitation(self, **kwargs: Any) -> None:
            return None

    env = make_env(tmp_path, store_wrapper=Racing)
    env.register_and_verify()
    token = invite(env, Person(env, OWNER), "late@example.test")
    from fastapi.testclient import TestClient

    browser = TestClient(env.app, base_url="http://localhost")
    browser.get("/api/auth/status")
    reply = browser.post(
        "/api/invitations/accept",
        json={"token": token, "name": "N", "password": "correct horse battery"},
        headers={"x-csrf-token": browser.cookies.get("hermetic_csrf") or ""},
    )
    assert reply.status_code == 400 and "ask an admin" in reply.json()["detail"]
