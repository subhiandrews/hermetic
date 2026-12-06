"""Personal API tokens and the legacy shared token, end to end (docs/prd-dashboard-accounts.md,
"Record a run"): a real SQLite database made by the migrations and a moving clock.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from hermetic.history import FileRunStore, HttpRunStore, RunStoreError
from hermetic.history.accounts import MAX_TOKENS, MemberRuleError
from hermetic.history.sql_models import ApiTokenRow, AuditRow, MembershipRow, RunRow, UserRow
from hermetic.history.sql_store import make_engine
from hermetic.web import create_app
from hermetic.web.auth.tokens import hash_token
from tests.accounts_support import (
    Env,
    Person,
    join,
    make_env,
)
from tests.factories import make_record, make_result

LEGACY = "legacy-shared-token-" + "x" * 20
RUNS = "/api/services/default/runs"


@pytest.fixture
def env(tmp_path: Path) -> Env:
    env = make_env(tmp_path, ingest_token=LEGACY)
    env.register_and_verify()
    return env


@pytest.fixture
def owner(env: Env) -> Person:
    return Person(env, "owner@example.test")


@pytest.fixture
def dev(env: Env, owner: Person) -> Person:
    return join(env, owner, "dev@example.test", "developer")


def make_token(person: Person, name: str = "laptop") -> dict[str, Any]:
    reply = person.call("POST", "/api/tokens", {"name": name})
    assert reply.status_code == 201, reply.text
    body: dict[str, Any] = reply.json()
    return body


def send(env: Env, secret: str | None, run_id: str = "r1") -> Any:
    """A run sent the way the CLI sends it: a bearer token and no cookie."""
    headers = {} if secret is None else {"authorization": f"Bearer {secret}"}
    client = TestClient(env.app, base_url="http://localhost")
    return client.post(RUNS, content=make_record(run_id).model_dump_json(), headers=headers)


def rows(env: Env, table: Any) -> list[Any]:
    with Session(make_engine(env.location)) as session:
        found = session.scalars(select(table).order_by(table.id)).all()
        session.expunge_all()
        return list(found)


def events(env: Env, action: str) -> list[tuple[int | None, str | None, dict[str, Any]]]:
    return [(a, ip, d) for act, a, ip, d in env.audit() if act == action]


def user_id(env: Env, email: str) -> int:
    with Session(make_engine(env.location)) as session:
        return session.scalars(select(UserRow.id).where(UserRow.email == email)).one()


# --- creating, listing, revoking ---


def test_a_developer_creates_a_token_whose_secret_is_shown_once_and_stored_only_as_a_hash(
    env: Env, dev: Person
) -> None:
    made = make_token(dev, "ci laptop")
    secret = made["secret"]
    assert secret.startswith("hm_") and len(secret) > 40
    assert made["name"] == "ci laptop" and made["prefix"] == secret[:9]
    assert made["last_used_at"] is None and made["owner_email"] == "dev@example.test"
    (row,) = rows(env, ApiTokenRow)
    assert row.token_hash == hash_token(secret) and secret not in json.dumps(
        [row.token_hash, row.name, row.prefix]
    )
    listed = dev.call("GET", "/api/tokens").json()["tokens"]
    assert [t["id"] for t in listed] == [made["id"]]
    assert "secret" not in listed[0] and secret not in json.dumps(listed)
    assert secret not in json.dumps(env.audit(), default=str)  # nor in the trail


def test_two_tokens_are_different_and_listed_newest_first(env: Env, dev: Person) -> None:
    first, second = make_token(dev, "one"), make_token(dev, "two")
    assert first["secret"] != second["secret"]
    listed = dev.call("GET", "/api/tokens").json()["tokens"]
    assert [t["name"] for t in listed] == ["two", "one"]


def test_an_admin_and_the_owner_may_create_tokens_too(env: Env, owner: Person) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    assert admin.call("POST", "/api/tokens", {"name": "a"}).status_code == 201
    assert owner.call("POST", "/api/tokens", {"name": "o"}).status_code == 201


def test_a_viewer_gets_403_from_every_token_route_and_never_sees_one(
    env: Env, owner: Person, dev: Person
) -> None:
    made = make_token(dev)
    viewer = join(env, owner, "viewer@example.test", "viewer")
    assert viewer.call("POST", "/api/tokens", {"name": "x"}).status_code == 403
    assert viewer.call("GET", "/api/tokens").status_code == 403
    assert viewer.call("DELETE", f"/api/tokens/{made['id']}").status_code == 403
    assert len(rows(env, ApiTokenRow)) == 1  # nothing was made or ended


def test_a_developer_lists_only_their_own_and_cannot_ask_for_everyones(
    env: Env, owner: Person, dev: Person
) -> None:
    make_token(dev, "mine")
    make_token(owner, "owners")
    assert [t["name"] for t in dev.call("GET", "/api/tokens").json()["tokens"]] == ["mine"]
    refused = dev.call("GET", "/api/tokens?everyone=true")
    assert refused.status_code == 403 and "Admin" in refused.json()["detail"]


def test_an_admin_lists_everyones_tokens_with_their_owners(
    env: Env, owner: Person, dev: Person
) -> None:
    make_token(dev, "mine")
    make_token(owner, "owners")
    everyone = owner.call("GET", "/api/tokens?everyone=true").json()["tokens"]
    assert sorted((t["name"], t["owner_email"]) for t in everyone) == [
        ("mine", "dev@example.test"),
        ("owners", "owner@example.test"),
    ]


def test_a_person_revokes_their_own_token_and_it_stops_working_at_once(
    env: Env, dev: Person
) -> None:
    made = make_token(dev)
    assert send(env, made["secret"]).status_code == 201
    assert dev.call("DELETE", f"/api/tokens/{made['id']}").status_code == 200
    assert send(env, made["secret"], "r2").status_code == 401
    assert dev.call("GET", "/api/tokens").json()["tokens"] == []
    assert dev.call("DELETE", f"/api/tokens/{made['id']}").status_code == 404  # already ended


def test_a_developer_cannot_revoke_anothers_token_and_learns_nothing_of_it(
    env: Env, owner: Person, dev: Person
) -> None:
    theirs = make_token(owner)
    other = join(env, owner, "dev2@example.test", "developer")
    assert other.call("DELETE", f"/api/tokens/{theirs['id']}").status_code == 404
    assert other.call("DELETE", "/api/tokens/999999").status_code == 404  # the same answer
    assert send(env, theirs["secret"]).status_code == 201  # still works


def test_an_admin_and_the_owner_revoke_anyones_token(env: Env, owner: Person, dev: Person) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    one, two = make_token(dev, "one"), make_token(dev, "two")
    assert admin.call("DELETE", f"/api/tokens/{one['id']}").status_code == 200
    assert owner.call("DELETE", f"/api/tokens/{two['id']}").status_code == 200
    assert (
        send(env, one["secret"]).status_code == 401 and send(env, two["secret"]).status_code == 401
    )
    assert [d["owner"] for _, _, d in events(env, "token.revoked")] == [
        user_id(env, "dev@example.test")
    ] * 2


def test_the_token_routes_need_a_session_and_the_csrf_token(env: Env, dev: Person) -> None:
    stranger = TestClient(env.app, base_url="http://localhost")
    stranger.get("/api/auth/status")
    cookie = {"x-csrf-token": stranger.cookies.get("hermetic_csrf") or ""}
    assert stranger.get("/api/tokens").status_code == 401
    assert stranger.post("/api/tokens", json={"name": "x"}, headers=cookie).status_code == 401
    no_csrf = dev.client.post("/api/tokens", json={"name": "x"}, headers={"x-csrf-token": ""})
    assert no_csrf.status_code == 403


def test_creating_is_rate_limited_per_person_and_revoking_is_not(env: Env, dev: Person) -> None:
    made = [dev.call("POST", "/api/tokens", {"name": f"t{i}"}) for i in range(30)]
    assert {r.status_code for r in made} == {201}
    slowed = dev.call("POST", "/api/tokens", {"name": "one more"})
    assert slowed.status_code == 429 and "Retry-After" in slowed.headers
    # Revoking is the emergency action: the cap on creating does not lock a person out of it.
    assert dev.call("DELETE", f"/api/tokens/{made[0].json()['id']}").status_code == 200


def test_a_person_holds_at_most_fifty_open_tokens(env: Env, owner: Person, dev: Person) -> None:
    org = rows(env, ApiTokenRow)
    assert org == []
    uid = user_id(env, "dev@example.test")
    now = env.clock()

    def create(i: int) -> None:
        env.store.create_token(
            org_id=1,
            actor_user_id=uid,
            name=f"t{i}",
            token_hash=hash_token(f"s{i}"),
            prefix="hm_x",
            now=now,
            source_ip=None,
        )

    for i in range(MAX_TOKENS):
        create(i)
    with pytest.raises(MemberRuleError) as raised:
        create(MAX_TOKENS)
    assert raised.value.rule == "limit"
    # An HTTP caller is told with 409 (the token routes' rate limit is not reached first).
    assert dev.call("POST", "/api/tokens", {"name": "over"}).status_code == 409
    assert len(rows(env, ApiTokenRow)) == MAX_TOKENS


def test_a_store_refuses_a_token_for_someone_who_is_no_longer_a_developer(
    env: Env, owner: Person, dev: Person
) -> None:
    uid = user_id(env, "dev@example.test")
    owner.call("PATCH", f"/api/members/{uid}", {"role": "viewer"})
    with pytest.raises(MemberRuleError) as raised:
        env.store.create_token(
            org_id=1,
            actor_user_id=uid,
            name="late",
            token_hash="h" * 64,
            prefix="hm_x",
            now=env.clock(),
            source_ip=None,
        )
    assert raised.value.rule == "forbidden"
    with pytest.raises(MemberRuleError):
        env.store.revoke_token(
            org_id=1, actor_user_id=uid, token_id=1, now=env.clock(), source_ip=None
        )
    with pytest.raises(MemberRuleError):  # and a stranger to the workspace
        env.store.set_legacy_token(
            org_id=1, actor_user_id=424242, enabled=False, now=env.clock(), source_ip=None
        )


def test_the_token_name_is_validated(env: Env, dev: Person) -> None:
    for bad in ("", "   ", "x" * 101, "a\x00b", "line\nbreak"):
        assert dev.call("POST", "/api/tokens", {"name": bad}).status_code == 422, repr(bad)
    assert dev.call("POST", "/api/tokens", {"name": "  padded  "}).json()["name"] == "padded"


# --- using a token to record a run ---


def test_a_run_sent_with_a_personal_token_is_stored_with_who_and_which_token(
    env: Env, dev: Person
) -> None:
    made = make_token(dev)
    reply = send(env, made["secret"])
    assert reply.status_code == 201 and reply.json()["run_id"] == "r1"
    (run,) = rows(env, RunRow)
    assert run.recorded_by == user_id(env, "dev@example.test") and run.via_token == made["id"]
    ((actor, ip, detail),) = events(env, "run.recorded")
    assert actor == user_id(env, "dev@example.test") and ip is not None
    assert detail == {"service": "default", "run_id": "r1", "via_token": made["id"]}
    with Session(make_engine(env.location)) as session:
        target = session.scalars(select(AuditRow.target).where(AuditRow.action == "run.recorded"))
        assert target.one() == "run:default/r1"


def test_the_run_event_holds_no_bodies(env: Env, dev: Person) -> None:
    made = make_token(dev)
    big = make_record(
        "r1",
        results=[make_result("failed", message="SECRET-BODY-TEXT")],
    )
    client = TestClient(env.app, base_url="http://localhost")
    sent = client.post(
        RUNS, content=big.model_dump_json(), headers={"authorization": f"Bearer {made['secret']}"}
    )
    assert sent.status_code == 201
    assert "SECRET-BODY-TEXT" not in json.dumps(env.audit(), default=str)


def test_every_use_stamps_last_used_at_at_most_once_a_minute(env: Env, dev: Person) -> None:
    made = make_token(dev)

    def last_used() -> datetime | None:
        (row,) = rows(env, ApiTokenRow)
        return row.last_used_at  # type: ignore[no-any-return]

    assert last_used() is None
    start = env.clock()
    assert send(env, made["secret"], "a").status_code == 201
    assert last_used() == start
    env.clock.advance(seconds=30)
    assert send(env, made["secret"], "b").status_code == 201
    assert last_used() == start  # within a minute: not written again
    env.clock.advance(seconds=31)
    assert send(env, made["secret"], "c").status_code == 201
    assert last_used() == env.clock()
    assert dev.call("GET", "/api/tokens").json()["tokens"][0]["last_used_at"] is not None


def test_a_token_stops_working_when_its_owner_is_demoted_to_viewer(
    env: Env, owner: Person, dev: Person
) -> None:
    made = make_token(dev)
    assert send(env, made["secret"], "a").status_code == 201
    uid = user_id(env, "dev@example.test")
    assert owner.call("PATCH", f"/api/members/{uid}", {"role": "viewer"}).status_code == 200
    refused = send(env, made["secret"], "b")
    assert refused.status_code == 401 and [s.run_id for s in env.runs.list()] == ["a"]
    # Demotion revokes (audited), so promoting the person again does not revive the token.
    assert owner.call("PATCH", f"/api/members/{uid}", {"role": "admin"}).status_code == 200
    assert send(env, made["secret"], "c").status_code == 401
    assert [d["reason"] for _, _, d in events(env, "token.revoked")] == ["owner demoted"]
    assert send(env, make_token(dev, "again")["secret"], "d").status_code == 201  # a new one works


def test_a_token_is_refused_for_an_owner_below_developer_even_if_nothing_revoked_it(
    env: Env, dev: Person
) -> None:
    """Defence in depth: a role changed by any other means than the route (a repair by hand)."""
    made = make_token(dev)
    with Session(make_engine(env.location)) as session, session.begin():
        for member in session.scalars(select(MembershipRow)):
            if member.user_id == user_id(env, "dev@example.test"):
                member.role = "viewer"
    assert send(env, made["secret"], "a").status_code == 401


def test_a_move_between_roles_that_make_tokens_revokes_nothing(
    env: Env, owner: Person, dev: Person
) -> None:
    made = make_token(dev)
    uid = user_id(env, "dev@example.test")
    assert owner.call("PATCH", f"/api/members/{uid}", {"role": "admin"}).status_code == 200
    assert owner.call("PATCH", f"/api/members/{uid}", {"role": "developer"}).status_code == 200
    assert send(env, made["secret"], "a").status_code == 201
    assert events(env, "token.revoked") == []


def test_a_token_stops_for_good_when_its_owner_is_removed(
    env: Env, owner: Person, dev: Person
) -> None:
    made = make_token(dev)
    uid = user_id(env, "dev@example.test")
    assert owner.call("DELETE", f"/api/members/{uid}").status_code == 200
    assert send(env, made["secret"]).status_code == 401
    assert env.runs.list() == []
    # Invited again, the person gets nothing back from before: the token was revoked.
    join(env, owner, "dev@example.test", "developer")
    assert send(env, made["secret"]).status_code == 401
    revoked = events(env, "token.revoked")
    assert [d["reason"] for _, _, d in revoked] == ["owner removed"]


def test_unknown_revoked_and_demoted_tokens_are_refused_alike_and_store_nothing(
    env: Env, owner: Person, dev: Person
) -> None:
    revoked, demoted = make_token(dev, "r"), make_token(dev, "d")
    dev.call("DELETE", f"/api/tokens/{revoked['id']}")
    uid = user_id(env, "dev@example.test")
    owner.call("PATCH", f"/api/members/{uid}", {"role": "viewer"})
    replies = [
        send(env, secret)
        for secret in (None, "hm_" + "a" * 43, "wrong", revoked["secret"], demoted["secret"])
    ]
    assert {r.status_code for r in replies} == {401}
    assert len({(r.text, r.headers["www-authenticate"]) for r in replies}) == 1
    assert env.runs.list() == []
    assert events(env, "run.recorded") == []


def test_an_unknown_token_costs_the_same_lookups_as_a_known_one(tmp_path: Path) -> None:
    calls: list[str] = []

    class Counting:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            target = getattr(self._inner, name)
            if name not in ("authenticate_token", "legacy_token_enabled"):
                return target

            def counted(*args: Any, **kwargs: Any) -> Any:
                calls.append(name)
                return target(*args, **kwargs)

            return counted

    env = make_env(tmp_path, ingest_token=LEGACY, store_wrapper=Counting)
    env.register_and_verify()
    owner = Person(env, "owner@example.test")
    made = make_token(owner)
    calls.clear()
    assert send(env, made["secret"]).status_code == 201
    known = list(calls)
    calls.clear()
    assert send(env, "hm_" + "z" * 43, "r2").status_code == 401
    assert calls == known == ["authenticate_token", "legacy_token_enabled"]


def test_ingest_ignores_cookies_and_needs_no_csrf_token(env: Env, dev: Person) -> None:
    made = make_token(dev)
    # A browser session alone is not a credential for ingest...
    csrf = {"x-csrf-token": dev.client.cookies.get("hermetic_csrf") or ""}
    body = make_record("c1").model_dump_json()
    assert dev.client.post(RUNS, content=body, headers=csrf).status_code == 401
    # ...and a token needs no cookie and no CSRF header, as before.
    fresh = TestClient(env.app, base_url="http://localhost")
    ok = fresh.post(RUNS, content=body, headers={"authorization": f"Bearer {made['secret']}"})
    assert ok.status_code == 201 and "set-cookie" not in ok.headers


def test_ingest_keeps_its_413_and_its_bounded_reader_with_a_personal_token(
    env: Env, dev: Person
) -> None:
    made = make_token(dev)
    client = TestClient(env.app, base_url="http://localhost")
    big = client.post(
        RUNS,
        content=b" " * (10 * 1024 * 1024 + 1),
        headers={"authorization": f"Bearer {made['secret']}"},
    )
    assert big.status_code == 413 and big.json()["detail"] == "the run is too large"
    # An unauthenticated client is refused before its body is read.
    assert client.post(RUNS, content=b" " * (10 * 1024 * 1024 + 1)).status_code == 401


def test_a_token_from_a_person_who_only_became_a_viewer_never_reads_the_body(
    env: Env, owner: Person, dev: Person
) -> None:
    made = make_token(dev)
    owner.call("PATCH", f"/api/members/{user_id(env, 'dev@example.test')}", {"role": "viewer"})
    client = TestClient(env.app, base_url="http://localhost")
    big = client.post(
        RUNS,
        content=b"x" * (10 * 1024 * 1024 + 1),
        headers={"authorization": f"Bearer {made['secret']}"},
    )
    assert big.status_code == 401


# --- the legacy shared token ---


def test_the_legacy_token_records_runs_as_the_legacy_actor_with_no_person(env: Env) -> None:
    assert send(env, LEGACY).status_code == 201
    (run,) = rows(env, RunRow)
    assert run.recorded_by is None and run.via_token is None
    ((actor, _, detail),) = events(env, "run.recorded")
    assert actor is None
    assert detail == {"service": "default", "run_id": "r1", "actor": "legacy shared token"}


def test_the_owner_turns_the_legacy_token_off_and_on_and_personal_tokens_are_unaffected(
    env: Env, owner: Person, dev: Person
) -> None:
    made = make_token(dev)
    state = owner.call("GET", "/api/settings/legacy-token").json()
    assert state == {"deprecated": True, "configured": True, "enabled": True, "accepted": True}
    off = owner.call("PUT", "/api/settings/legacy-token", {"enabled": False})
    assert off.json() == {
        "deprecated": True,
        "configured": True,
        "enabled": False,
        "accepted": False,
    }
    assert send(env, LEGACY, "a").status_code == 401
    assert send(env, made["secret"], "b").status_code == 201
    on = owner.call("PUT", "/api/settings/legacy-token", {"enabled": True})
    assert on.json()["accepted"] is True and send(env, LEGACY, "c").status_code == 201
    changed = events(env, "legacy_token.changed")
    assert [d for _, _, d in changed] == [{"enabled": False}, {"enabled": True}]
    assert {a for a, _, _ in changed} == {user_id(env, "owner@example.test")}
    # Saying what already is writes nothing.
    owner.call("PUT", "/api/settings/legacy-token", {"enabled": True})
    assert len(events(env, "legacy_token.changed")) == 2


def test_an_admin_reads_the_legacy_state_as_deprecated_but_only_the_owner_changes_it(
    env: Env, owner: Person, dev: Person
) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    assert admin.call("GET", "/api/settings/legacy-token").json()["deprecated"] is True
    assert admin.call("PUT", "/api/settings/legacy-token", {"enabled": False}).status_code == 403
    assert dev.call("GET", "/api/settings/legacy-token").status_code == 403
    assert dev.call("PUT", "/api/settings/legacy-token", {"enabled": False}).status_code == 403
    assert send(env, LEGACY).status_code == 201  # nobody turned it off


def test_the_legacy_state_says_when_the_server_has_no_shared_token(tmp_path: Path) -> None:
    env = make_env(tmp_path)  # no HERMETIC_API_TOKEN
    env.register_and_verify()
    owner = Person(env, "owner@example.test")
    state = owner.call("GET", "/api/settings/legacy-token").json()
    assert state["configured"] is False and state["accepted"] is False and state["enabled"] is True
    made = make_token(owner)
    assert send(env, made["secret"]).status_code == 201  # personal tokens need no shared token
    assert send(env, None).status_code == 401 and send(env, "anything").status_code == 401


def test_before_the_first_account_ingest_is_the_shared_token_alone_and_off_without_it(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path)  # accounts on, no workspace yet, no shared token
    assert send(env, "anything").status_code == 403


def test_before_the_first_account_the_shared_token_still_records_runs(tmp_path: Path) -> None:
    env = make_env(tmp_path, ingest_token=LEGACY)
    assert send(env, LEGACY).status_code == 201
    assert send(env, "wrong").status_code == 401


def test_accounts_need_a_history_that_records_who_sent_a_run(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    with pytest.raises(ValueError, match="who sent a run"):
        create_app(FileRunStore(tmp_path / "files"), ["*"], None, env.accounts)


def test_a_server_without_accounts_answers_the_token_routes_with_404(tmp_path: Path) -> None:
    client = TestClient(create_app(FileRunStore(tmp_path)), base_url="http://localhost")
    for method, path, body in (
        ("POST", "/api/tokens", {"name": "x"}),
        ("GET", "/api/tokens", None),
        ("DELETE", "/api/tokens/1", None),
        ("GET", "/api/settings/legacy-token", None),
        ("PUT", "/api/settings/legacy-token", {"enabled": False}),
        ("GET", "/api/audit", None),
        ("GET", "/api/audit/export", None),
    ):
        assert client.request(method, path, json=body).status_code == 404, path


def test_creating_a_token_writes_its_event_in_the_same_transaction(
    env: Env, dev: Person, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the event cannot be written, the token does not exist."""
    from hermetic.history import sql_accounts

    def broken(*_: object, **__: object) -> None:
        raise SQLAlchemyError("audit write failed")

    monkeypatch.setattr(sql_accounts, "_audit", broken)
    reply = dev.call("POST", "/api/tokens", {"name": "x"})
    assert reply.status_code == 500
    assert rows(env, ApiTokenRow) == []


def test_the_http_run_store_the_cli_uses_records_with_a_personal_token_and_needs_no_change(
    env: Env, dev: Person
) -> None:
    """`hermetic run --history-dir <url>` saves through HttpRunStore with HERMETIC_API_TOKEN as
    the bearer: a personal token is one more value for it, and run only ever saves."""
    made = make_token(dev)
    client = TestClient(env.app, base_url="http://localhost")
    store = HttpRunStore(
        "http://localhost", token=made["secret"], client=cast(httpx.Client, client)
    )
    store.save(make_record("from-cli"))
    assert [s.run_id for s in env.runs.list()] == ["from-cli"]
    (run,) = rows(env, RunRow)
    assert run.via_token == made["id"]
    with pytest.raises(RunStoreError, match="check the token"):
        HttpRunStore(
            "http://localhost", token="hm_" + "a" * 43, client=cast(httpx.Client, client)
        ).save(make_record("refused"))


def test_a_request_with_no_bearer_value_never_matches_an_empty_shared_token(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path, ingest_token="")
    env.register_and_verify()
    anonymous = TestClient(env.app, base_url="http://localhost")
    body = make_record("r1").model_dump_json()
    for headers in ({}, {"authorization": "Bearer "}, {"authorization": "Basic x"}):
        assert anonymous.post(RUNS, content=body, headers=headers).status_code == 401
    assert rows(env, RunRow) == []


def test_a_person_cannot_replace_a_run_someone_else_recorded(
    env: Env, owner: Person, dev: Person
) -> None:
    mine = make_token(dev)
    other = join(env, owner, "other@example.test", "developer")
    theirs = make_token(other)
    assert send(env, mine["secret"]).status_code == 201
    refused = send(env, theirs["secret"])
    assert refused.status_code == 409
    (run,) = rows(env, RunRow)
    assert run.recorded_by == user_id(env, "dev@example.test")
    assert len(events(env, "run.recorded")) == 1


def test_a_person_replaces_their_own_run_and_the_event_says_so(env: Env, dev: Person) -> None:
    made = make_token(dev)
    assert send(env, made["secret"]).status_code == 201
    assert send(env, made["secret"]).status_code == 201
    first, second = (detail for _, _, detail in events(env, "run.recorded"))
    assert "replaced" not in first
    assert second["replaced"] is True
    assert second["previous_recorded_by"] == user_id(env, "dev@example.test")


def test_the_shared_token_still_replaces_any_run(env: Env, dev: Person) -> None:
    made = make_token(dev)
    assert send(env, made["secret"]).status_code == 201
    assert send(env, LEGACY).status_code == 201
    (run,) = rows(env, RunRow)
    assert run.recorded_by is None
    assert events(env, "run.recorded")[-1][2]["previous_recorded_by"] == user_id(
        env, "dev@example.test"
    )
