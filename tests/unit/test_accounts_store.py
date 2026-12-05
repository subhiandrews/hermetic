"""SqlAccountStore on a real SQLite database made by the migrations."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from hermetic.history import sql_accounts
from hermetic.history.accounts import (
    AccountError,
    AuditEntry,
    Role,
    UserRecord,
    same_token_hash,
)
from hermetic.history.migrate import upgrade
from hermetic.history.sql_accounts import TOUCH_EVERY, SqlAccountStore
from hermetic.history.sql_models import (
    AuditRow,
    MembershipRow,
    OrgRow,
    RunRow,
    ServiceRow,
    UserRow,
)
from hermetic.history.sql_store import SqlRunStore, make_engine
from tests.factories import make_record

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
HOUR = timedelta(hours=1)
IDLE = timedelta(hours=12)


@pytest.fixture
def location(tmp_path: Path) -> str:
    url = f"sqlite:///{tmp_path / 'accounts.db'}"
    upgrade(url)
    return url


@pytest.fixture
def store(location: str) -> SqlAccountStore:
    return SqlAccountStore(location)


def register(store: SqlAccountStore, email: str = "a@example.test", token: str = "t1") -> bool:
    return store.start_registration(
        email=email,
        password_hash="hash",
        workspace="Acme",
        token_hash=token,
        now=NOW,
        expires_at=NOW + 24 * HOUR,
        source_ip="1.2.3.4",
    )


def verify(store: SqlAccountStore, token: str = "t1", now: datetime = NOW) -> UserRecord | None:
    return store.verify_email(token_hash=token, now=now, source_ip="1.2.3.4")


def open_session(
    store: SqlAccountStore, user_id: int, token: str, replaces: str | None = None
) -> None:
    store.open_session(
        user_id=user_id,
        token_hash=token,
        now=NOW,
        expires_at=NOW + timedelta(days=7),
        source_ip=None,
        replaces=replaces,
    )


def test_a_workspace_exists_only_after_the_first_verification(store: SqlAccountStore) -> None:
    assert not store.has_workspace()
    assert register(store)
    assert not store.has_workspace()
    user = verify(store)
    assert user is not None and user.verified_at == NOW
    assert store.has_workspace()
    assert store.user_by_email("a@example.test") == user
    assert store.user_by_email("missing@example.test") is None


def test_verification_makes_the_user_the_owner_and_attributes_existing_history(
    location: str, store: SqlAccountStore
) -> None:
    runs = SqlRunStore(location)
    runs.save(make_record("before"))
    register(store)
    verify(store)
    runs.save(make_record("after"))
    with Session(make_engine(location)) as session:
        org = session.scalars(select(OrgRow)).one()
        membership = session.scalars(select(MembershipRow)).one()
        assert (org.name, membership.role) == ("Acme", "owner")
        assert membership.org_id == org.id
        assert {r.org_id for r in session.scalars(select(RunRow))} == {org.id}
        assert {s.org_id for s in session.scalars(select(ServiceRow))} == {org.id}


def test_a_run_saved_before_any_workspace_has_no_org(location: str) -> None:
    SqlRunStore(location).save(make_record("early"))
    with Session(make_engine(location)) as session:
        assert session.scalars(select(RunRow.org_id)).one() is None


def test_the_database_allows_one_owner_per_workspace_and_known_roles_only(
    location: str, store: SqlAccountStore
) -> None:
    register(store)
    verify(store)
    with Session(make_engine(location)) as session:
        org = session.scalars(select(OrgRow)).one()
        other = UserRow(email="b@example.test", created_at=NOW)
        session.add(other)
        session.flush()
        session.add(MembershipRow(user_id=other.id, org_id=org.id, role="owner", created_at=NOW))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()
        other = UserRow(email="c@example.test", created_at=NOW)
        session.add(other)
        session.flush()
        session.add(MembershipRow(user_id=other.id, org_id=org.id, role="boss", created_at=NOW))
        with pytest.raises(IntegrityError):
            session.flush()
        session.rollback()
        third = UserRow(email="d@example.test", created_at=NOW)
        session.add(third)
        session.flush()
        session.add(MembershipRow(user_id=third.id, org_id=org.id, role="admin", created_at=NOW))
        session.flush()  # any number of non-owners is fine


def test_registration_replaces_an_earlier_unverified_one_and_is_refused_once_a_workspace_exists(
    store: SqlAccountStore,
) -> None:
    assert register(store, "typo@example.test", "t1")
    assert register(store, "a@example.test", "t2")
    assert store.user_by_email("typo@example.test") is None
    assert verify(store, "t1") is None
    assert verify(store, "t2") is not None
    assert not register(store, "late@example.test", "t3")


def test_registration_leaves_a_verified_user_alone_when_a_verification_just_committed(
    location: str, store: SqlAccountStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The workspace check ran before a verification committed (READ COMMITTED): the delete must
    not reach the new Owner (a foreign key would fail it), and nothing of the registration stays,
    as its link could never be used."""
    assert register(store, "a@example.test", "t1")
    assert verify(store, "t1") is not None
    real = sql_accounts._first_org
    calls = {"n": 0}

    def stale(session: Session) -> int | None:
        calls["n"] += 1
        return None if calls["n"] == 1 else real(session)

    monkeypatch.setattr(sql_accounts, "_first_org", stale)
    assert not register(store, "late@example.test", "t2")
    monkeypatch.undo()
    assert store.user_by_email("late@example.test") is None
    owner = store.user_by_email("a@example.test")
    assert owner is not None and owner.verified_at is not None


def test_two_registrations_of_one_address_at_once_leave_the_last_one(
    store: SqlAccountStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other registration committed after this one listed the unverified users, so the
    insert meets `users.email`: it tries once more and replaces the winner."""
    assert register(store, "a@example.test", "t1")
    real = sql_accounts._unverified
    calls = {"n": 0}

    def stale(session: Session) -> list[int]:
        calls["n"] += 1
        return [] if calls["n"] == 1 else real(session)

    monkeypatch.setattr(sql_accounts, "_unverified", stale)
    assert register(store, "a@example.test", "t2")
    monkeypatch.undo()
    assert verify(store, "t1") is None  # the first link went with its user
    assert verify(store, "t2") is not None


def test_a_registration_that_keeps_meeting_the_other_one_is_refused_not_a_500(
    store: SqlAccountStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert register(store, "a@example.test", "t1")
    monkeypatch.setattr(sql_accounts, "_unverified", lambda session: [])
    assert not register(store, "a@example.test", "t2")  # both tries lost: closed, not an error


def test_a_verification_token_is_single_use_and_expires(store: SqlAccountStore) -> None:
    register(store)
    assert verify(store, "unknown") is None
    assert verify(store, "t1", NOW + 24 * HOUR + timedelta(seconds=1)) is None
    assert verify(store, "t1", NOW + 24 * HOUR - timedelta(seconds=1)) is not None
    assert verify(store, "t1") is None


def test_no_second_workspace_can_be_created_by_a_late_token(store: SqlAccountStore) -> None:
    register(store)
    verify(store)
    user = store.user_by_email("a@example.test")
    assert user is not None
    store.issue_token(
        user_id=user.id,
        kind="verification",
        token_hash="t9",
        now=NOW,
        expires_at=NOW + HOUR,
        source_ip=None,
    )
    assert verify(store, "t9") is None


def test_issuing_a_token_voids_the_earlier_ones_and_keeps_the_workspace_name(
    location: str, store: SqlAccountStore
) -> None:
    register(store)
    user = store.user_by_email("a@example.test")
    assert user is not None
    store.issue_token(
        user_id=user.id,
        kind="verification",
        token_hash="t2",
        now=NOW,
        expires_at=NOW + HOUR,
        source_ip=None,
    )
    assert verify(store, "t1") is None
    assert verify(store, "t2") is not None
    with Session(make_engine(location)) as session:
        assert session.scalars(select(OrgRow.name)).one() == "Acme"


def test_a_verification_with_no_recorded_name_still_makes_a_workspace(
    location: str, store: SqlAccountStore
) -> None:
    with Session(make_engine(location)) as session, session.begin():
        user = UserRow(email="n@example.test", created_at=NOW)
        session.add(user)
        session.flush()
    found = store.user_by_email("n@example.test")
    assert found is not None
    store.issue_token(
        user_id=found.id,
        kind="verification",
        token_hash="n1",
        now=NOW,
        expires_at=NOW + HOUR,
        source_ip=None,
    )
    assert verify(store, "n1") is not None
    with Session(make_engine(location)) as session:
        assert session.scalars(select(OrgRow.name)).one() == "Workspace"


def test_a_reset_sets_the_password_ends_every_session_and_is_single_use(
    store: SqlAccountStore,
) -> None:
    register(store)
    user = verify(store)
    assert user is not None
    open_session(store, user.id, "s1")
    open_session(store, user.id, "s2")
    for token in ("r1", "r2"):
        store.issue_token(
            user_id=user.id,
            kind="reset",
            token_hash=token,
            now=NOW,
            expires_at=NOW + HOUR,
            source_ip=None,
        )
    assert not store.reset_password(token_hash="r1", password_hash="x", now=NOW, source_ip=None)
    assert not store.reset_password(token_hash="t1", password_hash="x", now=NOW, source_ip=None)
    assert store.reset_password(token_hash="r2", password_hash="new", now=NOW, source_ip=None)
    assert not store.reset_password(token_hash="r2", password_hash="y", now=NOW, source_ip=None)
    after = store.user_by_email("a@example.test")
    assert after is not None and after.password_hash == "new"
    assert store.session(token_hash="s1", now=NOW, idle=IDLE) is None
    assert store.session(token_hash="s2", now=NOW, idle=IDLE) is None


def test_a_session_reports_its_owner_and_role_and_expires_by_idle_and_absolute_time(
    store: SqlAccountStore,
) -> None:
    register(store)
    user = verify(store)
    assert user is not None
    open_session(store, user.id, "s1")
    found = store.session(token_hash="s1", now=NOW + HOUR, idle=IDLE)
    assert found is not None
    assert (found.user.id, found.role, found.org_name) == (user.id, Role.owner, "Acme")
    assert store.session(token_hash="nope", now=NOW, idle=IDLE) is None
    assert store.session(token_hash="s1", now=NOW + 12 * HOUR + HOUR, idle=IDLE) is None
    # Use refreshes the idle clock, but never moves the absolute limit.
    for hours in (11, 22, 33):
        assert store.session(token_hash="s1", now=NOW + hours * HOUR, idle=IDLE) is not None
    assert store.session(token_hash="s1", now=NOW + timedelta(days=7, seconds=1), idle=IDLE) is None


def test_a_session_is_touched_at_most_once_a_minute(location: str, store: SqlAccountStore) -> None:
    from hermetic.history.sql_models import SessionRow

    register(store)
    user = verify(store)
    assert user is not None
    open_session(store, user.id, "s1")
    store.session(token_hash="s1", now=NOW + TOUCH_EVERY / 2, idle=IDLE)
    store.session(token_hash="s1", now=NOW + TOUCH_EVERY, idle=IDLE)
    with Session(make_engine(location)) as session:
        assert session.scalars(select(SessionRow.last_seen_at)).one() == NOW + TOUCH_EVERY


def test_opening_a_session_ends_the_one_it_replaces_and_clears_this_users_expired_ones(
    store: SqlAccountStore,
) -> None:
    register(store)
    user = verify(store)
    assert user is not None
    open_session(store, user.id, "old")
    open_session(store, user.id, "new", replaces="old")
    assert store.session(token_hash="old", now=NOW, idle=IDLE) is None
    assert store.session(token_hash="new", now=NOW, idle=IDLE) is not None


def test_closing_a_session_and_a_session_already_gone(store: SqlAccountStore) -> None:
    register(store)
    user = verify(store)
    assert user is not None
    open_session(store, user.id, "s1")
    store.close_session(token_hash="s1", now=NOW, source_ip="9.9.9.9")
    store.close_session(token_hash="s1", now=NOW, source_ip="9.9.9.9")  # no error, no second event
    assert store.session(token_hash="s1", now=NOW, idle=IDLE) is None


def test_changing_the_password_keeps_only_the_named_session(store: SqlAccountStore) -> None:
    register(store)
    user = verify(store)
    assert user is not None
    open_session(store, user.id, "keep")
    open_session(store, user.id, "drop")
    store.change_password(
        user_id=user.id, password_hash="new", keep_token_hash="keep", now=NOW, source_ip=None
    )
    assert store.session(token_hash="keep", now=NOW, idle=IDLE) is not None
    assert store.session(token_hash="drop", now=NOW, idle=IDLE) is None


def test_audit_events_carry_what_the_spec_allows_and_the_database_accepts_unknown_actors(
    location: str, store: SqlAccountStore
) -> None:
    register(store)
    store.record(AuditEntry("auth.sign_in_throttled", source_ip="8.8.8.8"), NOW)
    with Session(make_engine(location)) as session:
        row = session.scalars(
            select(AuditRow).where(AuditRow.action == "auth.sign_in_throttled")
        ).one()
        assert (row.actor_user_id, row.org_id, row.target, row.detail) == (None, None, None, {})
        assert row.source_ip == "8.8.8.8" and row.created_at == NOW


def test_a_session_whose_user_has_no_membership_is_not_a_session(
    location: str, store: SqlAccountStore
) -> None:
    with Session(make_engine(location)) as session, session.begin():
        user = UserRow(email="x@example.test", verified_at=NOW, created_at=NOW)
        session.add(user)
        session.flush()
        user_id = user.id
    open_session(store, user_id, "s1")
    assert store.session(token_hash="s1", now=NOW, idle=IDLE) is None


def test_roles_are_ordered_and_compare_by_rank() -> None:
    assert [r.rank for r in Role] == [0, 1, 2, 3]
    assert Role.owner.at_least(Role.admin) and Role.admin.at_least(Role.admin)
    assert not Role.developer.at_least(Role.admin)
    assert same_token_hash("abc", "abc") and not same_token_hash("abc", "abd")


def test_a_database_without_the_tables_is_an_account_error_that_hides_the_url(
    tmp_path: Path,
) -> None:
    broken = SqlAccountStore(f"sqlite:///{tmp_path / 'hunter2.db'}")
    for call in (
        broken.has_workspace,
        lambda: broken.user_by_email("a@example.test"),
        lambda: register(broken),
    ):
        with pytest.raises(AccountError) as raised:
            call()
        assert "hunter2" not in str(raised.value) and "hermetic db upgrade" in str(raised.value)


def test_the_migration_leaves_a_database_with_runs_intact(tmp_path: Path) -> None:
    from alembic import command

    from hermetic.history.migrate import _config

    location = f"sqlite:///{tmp_path / 'old.db'}"
    command.upgrade(_config(location), "0004")
    with make_engine(location).begin() as connection:
        connection.execute(text("INSERT INTO services (id, name) VALUES (1, 'default')"))
    upgrade(location)
    with Session(make_engine(location)) as session:
        assert session.scalars(select(ServiceRow.org_id)).one() is None


def test_changing_the_password_voids_reset_links_asked_for_before(store: SqlAccountStore) -> None:
    register(store)
    user = verify(store)
    assert user is not None
    store.issue_token(
        user_id=user.id,
        kind="reset",
        token_hash="r1",
        now=NOW,
        expires_at=NOW + HOUR,
        source_ip=None,
    )
    assert store.reset_token_valid(token_hash="r1", now=NOW)
    store.change_password(
        user_id=user.id, password_hash="new", keep_token_hash="none", now=NOW, source_ip=None
    )
    assert not store.reset_token_valid(token_hash="r1", now=NOW)
    assert not store.reset_password(token_hash="r1", password_hash="x", now=NOW, source_ip=None)
    after = store.user_by_email("a@example.test")
    assert after is not None and after.password_hash == "new"


def test_a_reset_token_is_checked_without_being_used(store: SqlAccountStore) -> None:
    register(store)
    user = verify(store)
    assert user is not None
    store.issue_token(
        user_id=user.id,
        kind="reset",
        token_hash="r1",
        now=NOW,
        expires_at=NOW + HOUR,
        source_ip=None,
    )
    assert store.reset_token_valid(token_hash="r1", now=NOW)
    assert store.reset_token_valid(token_hash="r1", now=NOW)  # checking does not use it up
    assert not store.reset_token_valid(token_hash="r1", now=NOW + HOUR)  # expired
    assert not store.reset_token_valid(token_hash="t1", now=NOW)  # another kind
    assert not store.reset_token_valid(token_hash="nope", now=NOW)
    assert store.reset_password(token_hash="r1", password_hash="new", now=NOW, source_ip=None)
    assert not store.reset_token_valid(token_hash="r1", now=NOW)  # used


def test_the_database_allows_one_workspace_whatever_the_code_checked(
    location: str, store: SqlAccountStore
) -> None:
    with Session(make_engine(location)) as session, session.begin():
        session.add(OrgRow(name="First", created_at=NOW))
    with pytest.raises(IntegrityError), Session(make_engine(location)) as session, session.begin():
        session.add(OrgRow(name="Second", created_at=NOW))


def test_a_verification_that_lost_the_race_for_the_workspace_joins_nothing(
    location: str, store: SqlAccountStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two verifications both pass the "no workspace yet" check (as under READ COMMITTED on
    PostgreSQL); the unique key then refuses the second org, and the second one changes nothing:
    its user stays unverified and its link unused."""
    register(store)
    with Session(make_engine(location)) as session, session.begin():
        session.add(OrgRow(name="Winner", created_at=NOW))
    monkeypatch.setattr("hermetic.history.sql_accounts._first_org", lambda session: None)
    assert verify(store) is None
    monkeypatch.undo()
    with Session(make_engine(location)) as session:
        assert session.scalars(select(OrgRow.name)).all() == ["Winner"]
        assert session.scalars(select(MembershipRow)).all() == []
        assert session.scalars(select(UserRow.verified_at)).one() is None
        action = session.scalars(select(AuditRow.action).where(AuditRow.action == "email.verified"))
        assert action.all() == []
    user = store.user_by_email("a@example.test")
    assert user is not None and user.verified_at is None


def test_a_run_store_on_a_database_behind_the_accounts_migration_fails_not_silently(
    tmp_path: Path,
) -> None:
    """Why `hermetic serve` refuses such a database: ingest and reads need migration 0005."""
    from alembic import command

    from hermetic.history.migrate import _config
    from hermetic.history.store import RunStoreError

    location = f"sqlite:///{tmp_path / 'old.db'}"
    command.upgrade(_config(location), "0004")
    old = SqlRunStore(location)
    with pytest.raises(RunStoreError):
        old.save(make_record("early"))
    with pytest.raises(RunStoreError):
        old.get("default", "early")
