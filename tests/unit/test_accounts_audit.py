"""The audit trail: reading it, exporting it, and the retention job (docs/prd-dashboard-accounts.md,
"Audit trail"). A real SQLite database made by the migrations and a moving clock.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import logging
import time
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session
from typer.testing import CliRunner

from hermetic.cli import app as cli
from hermetic.history import FileRunStore
from hermetic.history.accounts import AccountError, AuditEntry, AuditFilter
from hermetic.history.migrate import upgrade
from hermetic.history.sql_models import AuditRow, UserRow
from hermetic.history.sql_store import make_engine
from hermetic.web import create_app
from hermetic.web.auth import service as service_module
from hermetic.web.auth.audit_routes import FORMULA_STARTS, add_audit_routes, cell, csv_row
from hermetic.web.auth.service import DEFAULT_AUDIT_RETENTION_DAYS
from hermetic.web.retention import DAY, purge_once, run_retention
from tests.accounts_support import Env, Person, accept, invite, join, make_env
from tests.factories import make_record

LEGACY = "legacy-shared-token-" + "x" * 20


@pytest.fixture
def env(tmp_path: Path) -> Env:
    env = make_env(tmp_path, ingest_token=LEGACY)
    env.register_and_verify()
    return env


@pytest.fixture
def owner(env: Env) -> Person:
    return Person(env, "owner@example.test")


def uid(env: Env, email: str) -> int:
    with Session(make_engine(env.location)) as session:
        return session.scalars(select(UserRow.id).where(UserRow.email == email)).one()


def page(owner: Person, query: str = "") -> dict[str, Any]:
    reply = owner.call("GET", f"/api/audit{query}")
    assert reply.status_code == 200, reply.text
    body: dict[str, Any] = reply.json()
    return body


def count(env: Env, action: str) -> int:
    with Session(make_engine(env.location)) as session:
        found = session.scalar(
            select(func.count()).select_from(AuditRow).where(AuditRow.action == action)
        )
        return int(found or 0)


# --- reading ---


def test_the_trail_lists_events_newest_first_with_who_did_them(env: Env, owner: Person) -> None:
    owner.call("POST", "/api/tokens", {"name": "t"})
    events = page(owner)["events"]
    ids = [e["id"] for e in events]
    assert ids == sorted(ids, reverse=True) and events[0]["action"] == "token.created"
    first = events[0]
    assert first["actor_user_id"] == uid(env, "owner@example.test")
    assert first["actor_email"] == "owner@example.test" and first["source_ip"]
    assert first["target"].startswith("token:") and first["detail"] == {"name": "t"}


def test_the_trail_pages_with_next_before_and_ends(env: Env, owner: Person) -> None:
    for i in range(5):
        owner.call("POST", "/api/tokens", {"name": f"t{i}"})
    seen: list[int] = []
    query = "?limit=2&action=token.created"
    while True:
        body = page(owner, query)
        seen += [e["id"] for e in body["events"]]
        if body["next_before"] is None:
            break
        query = f"?limit=2&action=token.created&before={body['next_before']}"
    assert len(seen) == 5 and seen == sorted(seen, reverse=True)


def test_it_filters_by_person_action_and_date_range(env: Env, owner: Person) -> None:
    dev = join(env, owner, "dev@example.test", "developer")
    owner.call("POST", "/api/tokens", {"name": "owners"})
    with Session(make_engine(env.location)) as session, session.begin():  # that was 20 days ago
        session.execute(update(AuditRow).values(created_at=env.clock() - timedelta(days=20)))
    dev.call("POST", "/api/tokens", {"name": "devs"})
    dev_id, owner_id = uid(env, "dev@example.test"), uid(env, "owner@example.test")

    by_person = page(owner, f"?person={dev_id}")["events"]
    assert by_person and {e["actor_user_id"] for e in by_person} == {dev_id}
    by_action = page(owner, "?action=token.created")["events"]
    assert [e["detail"]["name"] for e in by_action] == ["devs", "owners"]
    both = page(owner, f"?person={owner_id}&action=token.created")["events"]
    assert [e["detail"]["name"] for e in both] == ["owners"]

    middle = env.clock() - timedelta(days=10)
    zoned = middle.isoformat().replace("+", "%2B")
    after = page(owner, f"?action=token.created&since={zoned}")
    assert [e["detail"]["name"] for e in after["events"]] == ["devs"]
    before = page(owner, f"?action=token.created&until={zoned}")
    assert [e["detail"]["name"] for e in before["events"]] == ["owners"]
    naive = middle.replace(tzinfo=None).isoformat()  # UTC when no zone is given
    assert len(page(owner, f"?action=token.created&since={naive}")["events"]) == 1


def test_a_bad_filter_is_a_422_and_never_a_500(owner: Person) -> None:
    for bad in (
        "person=0",
        f"person={2**64}",
        "person=abc",
        "action=Bad Action",
        "action=" + "a" * 65,
        "action=a%00b",
        "since=yesterday",
        "until=0001-01-01T00:00:00%2B14:00",
        "before=0",
        "limit=0",
        "limit=201",
        "limit=" + "9" * 5000,
    ):
        reply = owner.call("GET", f"/api/audit?{bad}")
        assert reply.status_code == 422, bad
        assert reply.json()["detail"] != ""
    assert owner.call("GET", "/api/audit/export?format=xml").status_code == 422


def test_no_route_edits_or_deletes_an_event() -> None:
    app = FastAPI()  # no routes of its own: only the audit ones
    add_audit_routes(app)
    methods = {
        method
        for route in app.routes
        if isinstance(route, APIRoute)
        for method in route.methods or ()
        if method not in {"HEAD", "OPTIONS"}
    }
    assert methods == {"GET"}


def test_a_run_recorded_is_an_event_with_the_service_and_run_and_no_body(
    env: Env, owner: Person
) -> None:
    made = owner.call("POST", "/api/tokens", {"name": "ci"}).json()
    client = TestClient(env.app, base_url="http://localhost")
    for token, run_id in ((made["secret"], "a"), (LEGACY, "b")):
        sent = client.post(
            "/api/services/default/runs",
            content=make_record(run_id).model_dump_json(),
            headers={"authorization": f"Bearer {token}"},
        )
        assert sent.status_code == 201
    recorded = page(owner, "?action=run.recorded")["events"]
    legacy, personal = recorded
    assert personal["actor_user_id"] == uid(env, "owner@example.test")
    assert personal["detail"] == {"service": "default", "run_id": "a", "via_token": made["id"]}
    assert legacy["actor_user_id"] is None and legacy["actor_email"] is None
    assert legacy["detail"] == {"service": "default", "run_id": "b", "actor": "legacy shared token"}
    assert legacy["target"] == "run:default/b"


def test_the_trail_holds_no_email_but_on_invitations_and_no_secret_anywhere(
    env: Env, owner: Person
) -> None:
    token = invite(env, owner, "new@example.test", "viewer")
    accept(env, token)
    stranger = TestClient(env.app, base_url="http://localhost")
    stranger.get("/api/auth/status")
    csrf = {"x-csrf-token": stranger.cookies.get("hermetic_csrf") or ""}
    for _ in range(6):  # failed sign-ins for an address nobody has, until it is throttled
        stranger.post(
            "/api/auth/sign-in",
            json={"email": "ghost@example.test", "password": "wrong password here"},
            headers=csrf,
        )
    made = owner.call("POST", "/api/tokens", {"name": "ci"}).json()
    rows = env.audit()
    assert rows
    for action, _, ip, detail in rows:
        if "email" in detail:
            assert action.startswith("invite."), action
        if action.startswith("auth.sign_in"):
            assert ip is not None  # the source IP is kept
    dump = json.dumps(rows, default=str)
    for secret in (token, made["secret"], LEGACY, "wrong password here", "ghost@example.test"):
        assert secret not in dump


# --- exporting ---


def parse_csv(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))


def test_the_csv_export_has_the_same_rows_and_is_itself_an_event(env: Env, owner: Person) -> None:
    owner.call("POST", "/api/tokens", {"name": "one"})
    owner.call("POST", "/api/tokens", {"name": "two"})
    expected = page(owner, "?action=token.created&limit=200")["events"]
    reply = owner.client.get("/api/audit/export?format=csv&action=token.created")
    assert reply.status_code == 200
    assert reply.headers["content-type"].startswith("text/csv")
    assert 'filename="hermetic-audit.csv"' in reply.headers["content-disposition"]
    rows = parse_csv(reply.text)
    assert [int(r["id"]) for r in rows] == [e["id"] for e in expected]
    assert rows[0]["actor_email"] == "owner@example.test" and rows[0]["action"] == "token.created"
    assert json.loads(rows[0]["detail"]) == {"name": "two"}
    exported = page(owner, "?action=audit.exported")["events"]
    assert len(exported) == 1 and exported[0]["actor_user_id"] == uid(env, "owner@example.test")
    assert exported[0]["detail"] == {"format": "csv", "action": "token.created"}
    # The export did not hold its own event; the next one holds this one.
    assert "audit.exported" not in {r["action"] for r in rows}
    second = parse_csv(owner.client.get("/api/audit/export").text)
    assert "audit.exported" in {r["action"] for r in second}


@pytest.mark.parametrize(
    ("site", "status"),
    [
        ("cross-site", 403),
        ("same-site", 403),
        ("Cross-Site", 403),
        ("same-origin", 200),
        ("none", 200),
        (None, 200),
    ],
)
def test_a_browser_that_says_it_came_from_another_site_cannot_start_an_export(
    env: Env, owner: Person, site: str | None, status: int
) -> None:
    headers = {} if site is None else {"Sec-Fetch-Site": site}
    reply = owner.client.get("/api/audit/export?format=json", headers=headers)
    assert reply.status_code == status
    written = page(owner, "?action=audit.exported")["events"]
    assert len(written) == (1 if status == 200 else 0)  # a refused export is no event


def test_the_json_export_is_the_same_filter_as_an_array(env: Env, owner: Person) -> None:
    owner.call("POST", "/api/tokens", {"name": "one"})
    since = (env.clock() - timedelta(days=1)).isoformat().replace("+", "%2B")
    reply = owner.client.get(f"/api/audit/export?format=json&since={since}&person=1&until={since}")
    assert reply.status_code == 200 and reply.headers["content-type"] == "application/json"
    assert reply.json() == []  # an empty filter is an empty array, not an error
    everything = owner.client.get("/api/audit/export?format=json").json()
    listed = page(owner, "?limit=200")["events"]
    own = listed[0]  # the second export's own event: not in what it exported
    assert own["action"] == "audit.exported"
    assert [e["id"] for e in everything] == [e["id"] for e in listed[1:]]
    assert {"id", "at", "action", "actor_email", "detail", "source_ip"} <= set(everything[0])
    detail = page(owner, "?action=audit.exported")["events"][1]["detail"]  # the first export
    assert detail["format"] == "json" and "since" in detail and detail["person"] == 1
    assert "until" in detail


def test_the_export_reads_a_page_at_a_time(
    env: Env, owner: Person, monkeypatch: pytest.MonkeyPatch
) -> None:
    for i in range(5):
        owner.call("POST", "/api/tokens", {"name": f"t{i}"})
    monkeypatch.setattr(service_module, "AUDIT_PAGE", 2)
    rows = parse_csv(owner.client.get("/api/audit/export?action=token.created").text)
    assert len(rows) == 5
    assert [int(r["id"]) for r in rows] == sorted((int(r["id"]) for r in rows), reverse=True)
    # An exact multiple of the page size ends on an empty page.
    assert len(parse_csv(owner.client.get("/api/audit/export?action=token.created").text)) == 5


def test_a_name_a_person_chose_cannot_run_as_a_spreadsheet_formula(env: Env, owner: Person) -> None:
    chosen = {
        "=cmd@example.test": "=HYPERLINK(1)",
        "+1@example.test": "+1",
        "-1@example.test": "-1",
        "ok@example.test": "@SUM(A1)",
    }
    for email, name in chosen.items():
        person = accept(env, invite(env, owner, email, "developer"), name=name)
        person.call("POST", "/api/tokens", {"name": "t"})
    text = owner.client.get("/api/audit/export?action=token.created").text
    rows = {r["actor_email"]: r for r in parse_csv(text)}
    assert set(rows) == {"'" + email if email[0] in "=+-@" else email for email in chosen}
    for email, name in chosen.items():
        row = rows["'" + email if email[0] in "=+-@" else email]
        assert row["actor_name"] == "'" + name  # one quote, then the name as chosen
    assert all(not value.startswith(FORMULA_STARTS) for r in rows.values() for value in r.values())


def test_a_cell_is_defused_exactly_when_it_starts_with_a_formula_character() -> None:
    for risky in ("=1+1", "+1", "-1", "@x", "\tx", "\rx"):
        assert cell(risky) == "'" + risky
    for safe in ("x=1", "a-b", "", "12", "'quoted"):
        assert cell(safe) == safe
    assert cell(None) == "" and cell(7) == "7"
    assert csv_row(["=a", "b,c", 3]) == '\'=a,"b,c",3\r\n'


def test_a_viewer_and_a_developer_never_see_the_trail_or_export_it(env: Env, owner: Person) -> None:
    viewer = join(env, owner, "viewer@example.test", "viewer")
    dev = join(env, owner, "dev@example.test", "developer")
    before = count(env, "audit.exported")
    for person in (viewer, dev):
        assert person.call("GET", "/api/audit").status_code == 403
        assert person.client.get("/api/audit/export").status_code == 403
    assert count(env, "audit.exported") == before  # a refused export is not an event


# --- retention ---


def test_events_older_than_the_retention_are_removed_and_the_removal_is_an_event(
    env: Env, owner: Person
) -> None:
    owner.call("POST", "/api/tokens", {"name": "old"})
    env.clock.advance(days=300)
    owner = Person(env, "owner@example.test")  # the old session has expired
    owner.call("POST", "/api/tokens", {"name": "middle"})
    env.clock.advance(days=101)  # the first is now 401 days old, the second 101
    removed = asyncio.run(env.accounts.purge_audit())
    owner = Person(env, "owner@example.test")
    assert removed > 0
    names = [e["detail"].get("name") for e in page(owner, "?action=token.created")["events"]]
    assert names == ["middle"]
    purged = page(owner, "?action=audit.purged")["events"]
    assert purged[0]["detail"]["removed"] == removed and purged[0]["actor_user_id"] is None
    assert asyncio.run(env.accounts.purge_audit()) == 0  # nothing more: and no new event
    assert count(env, "audit.purged") == 1


def test_the_retention_is_400_days_unless_configured(env: Env, owner: Person) -> None:
    assert env.accounts.audit_retention_days == DEFAULT_AUDIT_RETENTION_DAYS == 400
    owner.call("POST", "/api/tokens", {"name": "x"})
    env.clock.advance(days=399)
    assert asyncio.run(env.accounts.purge_audit()) == 0
    env.accounts.audit_retention_days = 30
    assert asyncio.run(env.accounts.purge_audit()) > 0
    assert count(env, "token.created") == 0


def test_the_job_purges_at_start_and_then_every_day(env: Env, owner: Person) -> None:
    owner.call("POST", "/api/tokens", {"name": "x"})
    env.clock.advance(days=401)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 1:
            env.clock.advance(days=1)  # a day passes; events created now are not yet old
            owner_events = count(env, "audit.purged")
            assert owner_events == 1  # the first pass ran before the first sleep
        else:
            raise asyncio.CancelledError

    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_retention(env.accounts, sleep=sleep))
    assert waits == [DAY, DAY]


def test_a_database_failure_is_logged_by_kind_and_the_job_goes_on(
    env: Env, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(**_: Any) -> int:
        raise AccountError("cannot purge the audit trail (OperationalError): secret detail")

    monkeypatch.setattr(env.store, "purge_audit", broken)
    with caplog.at_level(logging.WARNING, logger="hermetic.web"):
        assert asyncio.run(purge_once(env.accounts)) == 0
    assert "OperationalError" not in caplog.text and "secret detail" not in caplog.text
    assert "AccountError" in caplog.text


def test_an_unexpected_error_in_a_pass_does_not_end_the_job_or_change_its_schedule(
    env: Env, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = 0
    real = env.accounts.purge_audit

    async def flaky() -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom: password=hunter2 and a query")
        return await real()

    monkeypatch.setattr(env.accounts, "purge_audit", flaky)
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 3:
            raise asyncio.CancelledError  # cancelled while it waits: it stops cleanly

    with (
        caplog.at_level(logging.WARNING, logger="hermetic.web"),
        pytest.raises(asyncio.CancelledError),
    ):
        asyncio.run(run_retention(env.accounts, sleep=sleep))
    assert calls == 3 and waits == [DAY, DAY, DAY]  # the failed pass was followed by two more
    assert "RuntimeError" in caplog.text
    assert "hunter2" not in caplog.text and "boom" not in caplog.text


def test_cancelling_the_job_during_a_pass_stops_it(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def cancelled() -> int:
        raise asyncio.CancelledError

    monkeypatch.setattr(env.accounts, "purge_audit", cancelled)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(run_retention(env.accounts))


def test_the_job_logs_how_many_went_and_never_what_they_held(
    env: Env, owner: Person, caplog: pytest.LogCaptureFixture
) -> None:
    owner.call("POST", "/api/tokens", {"name": "private-name"})
    env.clock.advance(days=401)
    with caplog.at_level(logging.INFO, logger="hermetic.web"):
        assert asyncio.run(purge_once(env.accounts)) > 0
    assert "removed" in caplog.text and "private-name" not in caplog.text


def test_the_server_runs_the_job_at_startup_and_stops_it_at_shutdown(
    env: Env, owner: Person
) -> None:
    owner.call("POST", "/api/tokens", {"name": "x"})
    env.clock.advance(days=401)
    with TestClient(env.app, base_url="http://localhost"):
        deadline = time.monotonic() + 10
        while count(env, "audit.purged") == 0 and time.monotonic() < deadline:
            time.sleep(0.02)
    assert count(env, "audit.purged") == 1


def test_a_server_without_accounts_starts_no_job(tmp_path: Path) -> None:
    with TestClient(create_app(FileRunStore(tmp_path)), base_url="http://localhost") as client:
        assert client.get("/healthz").status_code == 200


def test_the_store_filters_by_range_with_since_inclusive_and_until_exclusive(env: Env) -> None:
    now = env.clock()
    with Session(make_engine(env.location)) as session, session.begin():
        session.execute(update(AuditRow).values(created_at=now - timedelta(days=5)))
    env.store.record(AuditEntry("x.one"), now)
    end = now + timedelta(seconds=1)
    found = env.store.list_audit(filter=AuditFilter(since=now, until=end), before_id=None, limit=10)
    assert [r.action for r in found] == ["x.one"]
    older = env.store.list_audit(filter=AuditFilter(until=now), before_id=None, limit=10)
    assert older and "x.one" not in {r.action for r in older}
    assert env.store.list_audit(filter=AuditFilter(since=end), before_id=None, limit=10) == []


# --- the flag ---

runner = CliRunner()


def served(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: calls.append(app))
    return calls


def db(tmp_path: Path) -> str:
    url = f"sqlite:///{tmp_path / 'h.db'}"
    upgrade(url)
    return url


def test_the_retention_flag_and_variable_set_the_days(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = served(monkeypatch)
    assert runner.invoke(cli, ["serve", "--history-dir", db(tmp_path)]).exit_code == 0
    assert calls[0].state.accounts.audit_retention_days == 400
    flagged = runner.invoke(
        cli, ["serve", "--history-dir", db(tmp_path), "--audit-retention-days", "30"]
    )
    assert flagged.exit_code == 0 and calls[1].state.accounts.audit_retention_days == 30
    empty = runner.invoke(  # the compose file passes an unset variable as an empty one
        cli, ["serve", "--history-dir", db(tmp_path)], env={"HERMETIC_AUDIT_RETENTION_DAYS": ""}
    )
    assert empty.exit_code == 0 and calls[2].state.accounts.audit_retention_days == 400
    from_env = runner.invoke(
        cli,
        ["serve", "--history-dir", db(tmp_path)],
        env={"HERMETIC_AUDIT_RETENTION_DAYS": "90"},
    )
    assert from_env.exit_code == 0 and calls[3].state.accounts.audit_retention_days == 90


def test_the_retention_must_be_a_sensible_number_of_days_and_needs_a_database(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    calls = served(monkeypatch)
    for bad in ("0", "-5", "36501", "many"):
        result = runner.invoke(
            cli, ["serve", "--history-dir", db(tmp_path), "--audit-retention-days", bad]
        )
        assert result.exit_code == 2, bad
    files = runner.invoke(
        cli, ["serve", "--history-dir", str(tmp_path / "files"), "--audit-retention-days", "30"]
    )
    assert files.exit_code == 2 and "need a database history" in files.output and calls == []
