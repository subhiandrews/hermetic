"""The account routes end to end: a real SQLite database, an in-memory mailer, a moving clock."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from hermetic.history.accounts import AccountError
from hermetic.web.auth import Passwords
from hermetic.web.auth.throttle import RateLimiter, SignInThrottle
from tests.accounts_support import CHEAP, PASSWORD, SETUP_CODE, Env, MemoryMailer, make_env

OWNER = "owner@example.test"
REGISTER = {"email": OWNER, "password": PASSWORD, "workspace": "Acme", "setup_code": SETUP_CODE}


@pytest.fixture
def env(tmp_path: Path) -> Env:
    return make_env(tmp_path)


def test_status_says_setup_while_there_is_no_account_and_not_after(env: Env) -> None:
    before = env.client.get("/api/auth/status").json()
    assert before == {
        "accounts": True,
        "setup": True,
        "registration_open": True,
        "email": True,
        "signed_in": False,
    }
    env.register_and_verify()
    after = env.client.get("/api/auth/status").json()
    assert after["setup"] is False and after["registration_open"] is False
    assert after["signed_in"] is False
    assert env.sign_in().status_code == 200
    assert env.client.get("/api/auth/status").json()["signed_in"] is True


def test_the_first_registration_needs_the_setup_code_and_creates_the_owner_on_verification(
    env: Env,
) -> None:
    env.client.get("/api/auth/status")
    wrong = env.post("/api/auth/register", {**REGISTER, "setup_code": "guess"})
    assert wrong.status_code == 403 and "setup code" in wrong.json()["detail"]
    assert env.mailer.sent == []
    ok = env.post("/api/auth/register", REGISTER)
    assert ok.status_code == 202
    (mail,) = env.mailer.sent
    assert mail.to == OWNER
    assert mail.body.count("http://localhost/verify-email#token=") == 1
    # Not signed in until the link is opened, and no workspace yet.
    assert env.sign_in().status_code == 403
    assert env.client.get("/api/auth/status").json()["setup"] is True
    verified = env.post("/api/auth/verify-email", {"token": env.mailer.token()})
    assert verified.status_code == 200
    me = env.sign_in().json()
    assert me["role"] == "owner" and me["workspace"]["name"] == "Acme"
    assert me["user"]["email"] == OWNER
    assert env.client.get("/api/auth/session").json() == me


def test_the_shared_api_token_is_not_a_setup_code(tmp_path: Path) -> None:
    env = make_env(tmp_path, ingest_token="t" * 40)
    env.client.get("/api/auth/status")
    refused = env.post("/api/auth/register", {**REGISTER, "setup_code": "t" * 40})
    assert refused.status_code == 403


def test_registration_is_closed_once_the_install_has_accounts(env: Env) -> None:
    env.register_and_verify()
    again = env.post("/api/auth/register", {**REGISTER, "email": "late@example.test"})
    assert again.status_code == 403 and "invitation" in again.json()["detail"]
    assert len(env.mailer.sent) == 1


def test_a_second_registration_before_verifying_replaces_the_first(env: Env) -> None:
    env.client.get("/api/auth/status")
    env.post("/api/auth/register", {**REGISTER, "email": "typo@example.test"})
    first = env.mailer.token()
    env.post("/api/auth/register", REGISTER)
    assert env.post("/api/auth/verify-email", {"token": first}).status_code == 400
    assert env.post("/api/auth/verify-email", {"token": env.mailer.token()}).status_code == 200
    assert env.sign_in("typo@example.test").status_code == 401


def test_passwords_under_twelve_characters_are_refused(env: Env) -> None:
    env.client.get("/api/auth/status")
    short = env.post("/api/auth/register", {**REGISTER, "password": "elevenchars"})
    assert short.status_code == 422
    assert "12" in str(short.json()["detail"])
    assert env.mailer.sent == []


def test_a_verification_link_works_once_and_for_24_hours(env: Env) -> None:
    env.client.get("/api/auth/status")
    env.post("/api/auth/register", REGISTER)
    token = env.mailer.token()
    env.clock.advance(hours=24, seconds=1)
    assert env.post("/api/auth/verify-email", {"token": token}).status_code == 400
    env.clock.advance(hours=-1)
    assert env.post("/api/auth/verify-email", {"token": token}).status_code == 200
    again = env.post("/api/auth/verify-email", {"token": token})
    assert again.status_code == 400 and "already used" in again.json()["detail"]


def test_resend_gives_the_same_reply_for_any_address_and_is_limited_to_once_a_minute(
    env: Env,
) -> None:
    env.client.get("/api/auth/status")
    env.post("/api/auth/register", REGISTER)
    known = env.post("/api/auth/resend-verification", {"email": OWNER})
    unknown = env.post("/api/auth/resend-verification", {"email": "nobody@example.test"})
    assert known.status_code == unknown.status_code == 202
    assert known.json() == unknown.json()
    assert len(env.mailer.sent) == 2  # the registration's, and one resend to the known address
    assert env.mailer.sent[-1].to == OWNER
    again = env.post("/api/auth/resend-verification", {"email": OWNER})
    again_unknown = env.post("/api/auth/resend-verification", {"email": "nobody@example.test"})
    assert again.status_code == again_unknown.status_code == 429
    assert again.json() == again_unknown.json()
    assert again.headers["retry-after"].isdigit()
    env.clock.advance(seconds=61)
    assert env.post("/api/auth/resend-verification", {"email": OWNER}).status_code == 202
    # The newest link works; an older one no longer does.
    assert env.post("/api/auth/verify-email", {"token": env.mailer.token(0)}).status_code == 400
    assert env.post("/api/auth/verify-email", {"token": env.mailer.token()}).status_code == 200


def test_resend_does_nothing_for_an_account_that_is_already_verified(env: Env) -> None:
    env.register_and_verify()
    sent = len(env.mailer.sent)
    assert env.post("/api/auth/resend-verification", {"email": OWNER}).status_code == 202
    assert len(env.mailer.sent) == sent


def test_one_source_is_limited_across_different_addresses_to_ten_link_requests(
    env: Env,
) -> None:
    env.client.get("/api/auth/status")
    for index in range(10):
        reply = env.post("/api/auth/password-reset", {"email": f"user{index}@example.test"})
        assert reply.status_code == 202
    assert (
        env.post("/api/auth/password-reset", {"email": "one-more@example.test"}).status_code == 429
    )


def test_a_flood_of_made_up_addresses_from_one_source_cannot_lock_others_out_of_resend_or_reset(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path, trusted_proxy=True)
    env.register_and_verify()
    accounts = env.accounts
    accounts.limits = RateLimiter(lambda: env.clock().timestamp(), max_entries=12)
    accounts.addresses = RateLimiter(lambda: env.clock().timestamp(), max_entries=12)
    flood = {"x-forwarded-for": "198.51.100.1"}
    statuses = [
        env.post("/api/auth/password-reset", {"email": f"ghost{i}@example.test"}, headers=flood)
        for i in range(40)
    ]
    assert [r.status_code for r in statuses] == [202] * 10 + [429] * 30
    assert len(accounts.addresses._hits) == 10  # the refused ones made no entry
    elsewhere = {"x-forwarded-for": "198.51.100.2"}
    reset = env.post("/api/auth/password-reset", {"email": OWNER}, headers=elsewhere)
    assert reset.status_code == 202
    resend = env.post("/api/auth/resend-verification", {"email": OWNER}, headers=elsewhere)
    assert resend.status_code == 202
    confirm = env.post(
        "/api/auth/password-reset/confirm",
        {"token": "made-up", "password": PASSWORD},
        headers=elsewhere,
    )
    assert confirm.status_code == 400  # a bad link, not a 429


def test_a_flood_of_sign_in_failures_cannot_make_the_owner_wait_from_a_new_address(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path, trusted_proxy=True)
    env.register_and_verify()
    env.accounts.throttle = SignInThrottle(lambda: env.clock().timestamp(), max_entries=3)
    for ghost in range(3):  # each (account, source) pair driven to its 15-minute pause
        for _ in range(5):
            fail(env, email=f"ghost{ghost}@example.test", ip="198.51.100.1")
    ok = env.post(
        "/api/auth/sign-in",
        {"email": OWNER, "password": PASSWORD},
        headers={"x-forwarded-for": "198.51.100.2"},
    )
    assert ok.status_code == 200


def test_addresses_in_one_56_are_one_source_and_the_audit_keeps_the_full_address(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path, trusted_proxy=True)
    env.register_and_verify()
    env.client.get("/api/auth/status")
    for index in range(5):  # a host rotating through its /64s
        fail(env, ip=f"2001:db8:1:{index:x}::1")
    blocked = fail(env, ip="2001:db8:1:ff:ffff::7")
    assert blocked.status_code == 429
    other = fail(env, ip="2001:db8:1:100::7")
    assert other.status_code == 401
    (event,) = [r for r in env.audit() if r[0] == "auth.sign_in_throttled"]
    assert event[2] == "2001:db8:1:4::1"


def test_an_ipv4_mapped_address_is_the_same_source_as_its_ipv4(tmp_path: Path) -> None:
    env = make_env(tmp_path, trusted_proxy=True)
    env.register_and_verify()
    env.client.get("/api/auth/status")
    for index in range(5):
        fail(env, ip="203.0.113.9" if index % 2 else "::ffff:203.0.113.9")
    assert fail(env, ip="::ffff:203.0.113.9").status_code == 429
    assert fail(env, ip="203.0.113.9").status_code == 429


# --- sign in ---


def test_a_wrong_password_and_an_unknown_address_get_the_same_reply(env: Env) -> None:
    env.register_and_verify()
    wrong = env.sign_in(password="not the password")
    unknown = env.sign_in("nobody@example.test")
    assert wrong.status_code == unknown.status_code == 401
    assert (
        wrong.json()
        == unknown.json()
        == {
            "detail": "wrong email or password",
            "code": "wrong_credentials",
        }
    )
    assert "set-cookie" not in {k.lower() for k in wrong.headers}


def test_an_unverified_account_is_told_to_verify(env: Env) -> None:
    env.client.get("/api/auth/status")
    env.post("/api/auth/register", REGISTER)
    reply = env.sign_in()
    assert reply.status_code == 403 and "verify" in reply.json()["detail"]


def test_sign_in_sets_http_only_same_site_cookies_and_rotates_the_session_id(env: Env) -> None:
    env.register_and_verify()
    first = env.sign_in()
    cookies = first.headers.get_list("set-cookie")
    session = next(c for c in cookies if c.startswith("hermetic_session="))
    csrf = next(c for c in cookies if c.startswith("hermetic_csrf="))
    assert "HttpOnly" in session and "SameSite=lax" in session
    assert "HttpOnly" not in csrf and "SameSite=lax" in csrf
    assert "Secure" not in session  # plain http to localhost: a browser would refuse it
    old = env.client.cookies.get("hermetic_session")
    assert env.sign_in().status_code == 200
    new = env.client.cookies.get("hermetic_session")
    assert old and new and old != new
    other = TestClient(env.app, base_url="http://localhost")
    other.cookies.set("hermetic_session", old)
    assert other.get("/api/auth/session").status_code == 401  # the old id ended at sign-in


@pytest.mark.parametrize(
    ("public_url", "base_url", "headers", "trusted", "secure"),
    [
        # No public URL: judged from the request, Secure except over plain http to this machine.
        (None, "https://hermetic.example.test", {}, False, True),
        (None, "http://hermetic.example.test", {}, False, True),
        (None, "http://localhost", {}, False, False),
        (None, "http://[::1]:8000", {}, False, False),
        (None, "http://localhost", {"x-forwarded-proto": "https"}, True, True),
        (None, "http://localhost", {"x-forwarded-proto": "https"}, False, False),
        # An https public URL makes them always Secure: a TLS proxy in front of the server that
        # rewrites Host to loopback and sends no forwarded headers cannot downgrade them.
        ("https://hermetic.example.test", "http://localhost", {}, False, True),
        ("https://hermetic.example.test", "http://127.0.0.1:8000", {}, True, True),
        # An http public URL says the deployment is plain http: a browser would refuse Secure.
        ("http://localhost:8080", "http://localhost", {}, False, False),
        ("http://hermetic.example.test", "http://hermetic.example.test", {}, False, False),
    ],
)
def test_cookies_are_secure_by_the_public_url_and_else_by_the_request(
    tmp_path: Path,
    public_url: str | None,
    base_url: str,
    headers: dict[str, str],
    trusted: bool,
    secure: bool,
) -> None:
    env = make_env(tmp_path, base_url=base_url, trusted_proxy=trusted, public_url=public_url)
    reply = env.client.get("/api/auth/status", headers=headers)
    assert ("Secure" in reply.headers["set-cookie"]) is secure


def test_a_signed_in_person_sees_the_session_and_signing_out_ends_it(env: Env) -> None:
    env.register_and_verify()
    env.sign_in()
    assert env.client.get("/api/auth/session").status_code == 200
    out = env.post("/api/auth/sign-out")
    assert out.status_code == 200
    assert env.client.get("/api/auth/session").status_code == 401
    assert env.post("/api/auth/sign-out").status_code == 200  # signing out twice is not an error


def test_a_session_ends_after_12_hours_idle(env: Env) -> None:
    env.register_and_verify()
    env.sign_in()
    for _ in range(3):  # activity keeps it alive well past 12 hours in all
        env.clock.advance(hours=11)
        assert env.client.get("/api/auth/session").status_code == 200
    env.clock.advance(hours=12, seconds=1)
    assert env.client.get("/api/auth/session").status_code == 401


def test_a_session_ends_after_7_days_however_active(env: Env) -> None:
    env.register_and_verify()
    env.sign_in()
    for _ in range(27):  # 6 days 18 hours of use every 6 hours
        env.clock.advance(hours=6)
        assert env.client.get("/api/auth/session").status_code == 200
    env.clock.advance(hours=6)  # past 7 days
    assert env.client.get("/api/auth/session").status_code == 401


def test_changing_the_password_ends_the_other_sessions_but_not_this_one(env: Env) -> None:
    env.register_and_verify()
    env.sign_in()
    elsewhere = TestClient(env.app, base_url="http://localhost")
    elsewhere.get("/api/auth/status")
    signed = elsewhere.post(
        "/api/auth/sign-in",
        json={"email": OWNER, "password": PASSWORD},
        headers={"x-csrf-token": elsewhere.cookies.get("hermetic_csrf") or ""},
    )
    assert signed.status_code == 200
    new = "an entirely new password"
    wrong = env.post(
        "/api/account/password", {"current_password": "nope nope nope", "new_password": new}
    )
    assert wrong.status_code == 403
    done = env.post("/api/account/password", {"current_password": PASSWORD, "new_password": new})
    assert done.status_code == 200
    assert env.client.get("/api/auth/session").status_code == 200
    assert elsewhere.get("/api/auth/session").status_code == 401
    assert env.sign_in(password=PASSWORD).status_code == 401
    assert env.sign_in(password=new).status_code == 200


def test_a_short_new_password_is_refused(env: Env) -> None:
    env.register_and_verify()
    env.sign_in()
    reply = env.post(
        "/api/account/password", {"current_password": PASSWORD, "new_password": "short"}
    )
    assert reply.status_code == 422


def test_guessing_the_current_password_is_throttled_like_a_sign_in(env: Env) -> None:
    env.register_and_verify()
    env.sign_in()
    body = {"current_password": "wrong wrong wrong", "new_password": "an entirely new password"}
    statuses = []
    for _ in range(6):
        statuses.append(env.post("/api/account/password", body).status_code)
        env.clock.advance(seconds=5)
    assert statuses == [403, 403, 403, 403, 403, 429]


# --- throttling ---


def fail(env: Env, email: str = OWNER, ip: str = "10.0.0.1") -> Any:
    reply = env.post(
        "/api/auth/sign-in",
        {"email": email, "password": "wrong wrong wrong"},
        headers={"x-forwarded-for": ip},
    )
    env.clock.advance(seconds=5)  # past the short pauses between early failures
    return reply


def test_five_failures_pause_that_source_for_15_minutes_but_not_other_sources(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path, trusted_proxy=True)
    env.register_and_verify()
    env.client.get("/api/auth/status")
    assert [fail(env).status_code for _ in range(5)] == [401] * 5
    paused = env.post(
        "/api/auth/sign-in",
        {"email": OWNER, "password": PASSWORD},  # even the right password
        headers={"x-forwarded-for": "10.0.0.1"},
    )
    assert paused.status_code == 429
    assert 800 < int(paused.headers["retry-after"]) <= 900
    elsewhere = env.post(
        "/api/auth/sign-in",
        {"email": OWNER, "password": PASSWORD},
        headers={"x-forwarded-for": "10.0.0.2"},
    )
    assert elsewhere.status_code == 200  # the Owner is not locked out by someone else's guesses
    env.clock.advance(minutes=15)
    back = env.post(
        "/api/auth/sign-in",
        {"email": OWNER, "password": PASSWORD},
        headers={"x-forwarded-for": "10.0.0.1"},
    )
    assert back.status_code == 200
    throttled = [row for row in env.audit() if row[0] == "auth.sign_in_throttled"]
    assert len(throttled) == 1
    assert throttled[0][2] == "10.0.0.1" and throttled[0][1] is not None


def test_an_unknown_address_is_throttled_with_the_same_reply_and_no_email_is_recorded(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path, trusted_proxy=True)
    env.register_and_verify()
    env.client.get("/api/auth/status")
    ghost = "ghost@example.test"
    first = [fail(env, ghost).json() for _ in range(5)]
    assert first == [{"detail": "wrong email or password", "code": "wrong_credentials"}] * 5
    paused = fail(env, ghost)
    known = [fail(env, OWNER, "10.0.0.9") for _ in range(5)]
    paused_known = fail(env, OWNER, "10.0.0.9")
    assert paused.status_code == paused_known.status_code == 429
    assert paused.json() == paused_known.json()
    events = [row for row in env.audit() if row[0] == "auth.sign_in_throttled"]
    assert len(events) == 2 and len(known) == 5
    unknown_event = next(row for row in events if row[1] is None)
    assert unknown_event[2] == "10.0.0.1"
    assert ghost not in repr(env.audit())


def test_failures_from_many_sources_delay_only_sources_that_failed_and_never_lock_the_owner(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path, trusted_proxy=True)
    env.register_and_verify()
    env.client.get("/api/auth/status")
    for index in range(10):
        assert fail(env, ip=f"10.1.0.{index}").status_code == 401
    # The 11th failure from yet another source starts the per-account delay.
    env.clock.advance(seconds=-5)
    assert fail(env, ip="10.1.0.99").status_code == 401
    env.clock.advance(seconds=-5)
    sign_in = {"email": OWNER, "password": PASSWORD}
    # A source that already failed on the account is delayed ...
    slowed = env.post("/api/auth/sign-in", sign_in, headers={"x-forwarded-for": "10.1.0.99"})
    assert slowed.status_code == 429 and int(slowed.headers["retry-after"]) <= 60
    # ... a source that has not (the Owner on a new network) signs in at once.
    ok = env.post("/api/auth/sign-in", sign_in, headers={"x-forwarded-for": "10.1.0.100"})
    assert ok.status_code == 200
    assert any(
        row[0] == "auth.sign_in_throttled" and row[3] == {"limit": "account"} for row in env.audit()
    )


def test_the_source_ip_comes_from_the_peer_unless_a_trusted_proxy_is_declared(
    tmp_path: Path,
) -> None:
    plain = make_env(tmp_path)
    plain.register_and_verify()
    plain.client.get("/api/auth/status")
    # Forging X-Forwarded-For does not choose the source: all five failures count against the peer.
    for index in range(5):
        fail(plain, ip=f"10.2.0.{index}")
    blocked = plain.post(
        "/api/auth/sign-in",
        {"email": OWNER, "password": PASSWORD},
        headers={"x-forwarded-for": "10.2.0.77"},
    )
    assert blocked.status_code == 429
    peer = [row[2] for row in plain.audit() if row[0] == "auth.sign_in_throttled"]
    assert peer == ["testclient"]


def test_a_trusted_proxy_header_that_is_not_an_address_falls_back_to_the_peer(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path, trusted_proxy=True)
    env.register_and_verify()
    env.client.get("/api/auth/status")
    for _ in range(5):
        fail(env, ip="not-an-address")
    assert [r[2] for r in env.audit() if r[0] == "auth.sign_in_throttled"] == ["testclient"]


def test_proxy_hops_pick_the_client_behind_a_host_proxy(tmp_path: Path) -> None:
    env = make_env(tmp_path, trusted_proxy=True, proxy_hops=2)
    env.register_and_verify()
    env.client.get("/api/auth/status")
    # nginx appended the host proxy to the client's address: the host proxy is entry 1.
    for _ in range(5):
        fail(env, ip="198.51.100.2, 10.9.9.9")
    assert fail(env, ip="198.51.100.2, 10.9.9.9").status_code == 429
    assert fail(env, ip="198.51.100.3, 10.9.9.9").status_code == 401  # another client, same proxy
    audit = [r[2] for r in env.audit() if r[0] == "auth.sign_in_throttled"]
    assert audit == ["198.51.100.2"]


# --- password reset ---


def test_a_reset_link_works_once_for_an_hour_and_ends_every_session(env: Env) -> None:
    env.register_and_verify()
    env.sign_in()
    reply = env.post("/api/auth/password-reset", {"email": OWNER})
    unknown = env.post("/api/auth/password-reset", {"email": "ghost@example.test"})
    assert reply.status_code == unknown.status_code == 202 and reply.json() == unknown.json()
    mail = env.mailer.sent[-1]
    assert mail.to == OWNER and "reset-password#token=" in mail.body
    token = env.mailer.token()
    env.clock.advance(hours=1, seconds=1)
    assert (
        env.post(
            "/api/auth/password-reset/confirm", {"token": token, "password": "x" * 14}
        ).status_code
        == 400
    )
    env.clock.advance(seconds=-2)
    new = "a brand new password"
    ok = env.post("/api/auth/password-reset/confirm", {"token": token, "password": new})
    assert ok.status_code == 200
    assert (
        env.post("/api/auth/password-reset/confirm", {"token": token, "password": new}).status_code
        == 400
    )  # single use
    assert env.client.get("/api/auth/session").status_code == 401  # every session ended
    assert env.sign_in(password=new).status_code == 200


def test_a_newer_reset_link_voids_the_older_one(env: Env) -> None:
    env.register_and_verify()
    env.post("/api/auth/password-reset", {"email": OWNER})
    env.clock.advance(seconds=61)
    env.post("/api/auth/password-reset", {"email": OWNER})
    old, new = env.mailer.token(-2), env.mailer.token(-1)
    body = {"password": "yet another password"}
    assert env.post("/api/auth/password-reset/confirm", {"token": old, **body}).status_code == 400
    assert env.post("/api/auth/password-reset/confirm", {"token": new, **body}).status_code == 200


def test_an_unverified_account_gets_no_reset_link_and_the_same_reply(env: Env) -> None:
    env.client.get("/api/auth/status")
    env.post("/api/auth/register", REGISTER)
    sent = len(env.mailer.sent)
    assert env.post("/api/auth/password-reset", {"email": OWNER}).status_code == 202
    assert len(env.mailer.sent) == sent


# --- mail ---


def test_without_a_mailer_every_flow_that_issues_a_link_is_refused_with_how_to_fix_it(
    tmp_path: Path,
) -> None:
    env = make_env(tmp_path, public_url=None)
    env.client.get("/api/auth/status")
    paths = {
        "/api/auth/register": REGISTER,
        "/api/auth/resend-verification": {"email": OWNER},
        "/api/auth/password-reset": {"email": OWNER},
    }
    for path, body in paths.items():
        reply = env.post(path, body)
        assert reply.status_code == 503, path
        assert (
            "--smtp-host" in reply.json()["detail"] and "--log-mail-links" in reply.json()["detail"]
        )
    assert env.client.get("/api/auth/status").json()["email"] is False
    assert env.audit() == []  # nothing was changed


def test_a_mailer_that_fails_does_not_change_the_reply(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    env = make_env(tmp_path, mailer=MemoryMailer(fail=True))
    env.client.get("/api/auth/status")
    with caplog.at_level(logging.ERROR, logger="hermetic.web"):
        reply = env.post("/api/auth/register", REGISTER)
    assert reply.status_code == 202
    assert "could not send a mail (OSError)" in caplog.text
    assert "smtp is down" not in caplog.text


# --- csrf ---


def test_every_state_changing_route_refuses_a_missing_or_wrong_csrf_token(env: Env) -> None:
    env.register_and_verify()
    env.sign_in()
    for path in (
        "/api/auth/register",
        "/api/auth/verify-email",
        "/api/auth/resend-verification",
        "/api/auth/sign-in",
        "/api/auth/sign-out",
        "/api/auth/password-reset",
        "/api/auth/password-reset/confirm",
        "/api/account/password",
    ):
        without = env.client.post(path, json={})
        wrong = env.client.post(path, json={}, headers={"x-csrf-token": "forged"})
        assert without.status_code == wrong.status_code == 403, path
        assert "CSRF" in without.json()["detail"]
    assert env.client.get("/api/auth/session").status_code == 200  # reads need none


def test_a_csrf_token_from_before_sign_in_is_replaced_by_a_new_one(env: Env) -> None:
    env.register_and_verify()
    env.client.get("/api/auth/status")
    before = env.client.cookies.get("hermetic_csrf")
    env.sign_in()
    assert env.client.cookies.get("hermetic_csrf") != before


# --- audit ---


def test_each_state_change_writes_its_audit_event_without_secrets(env: Env) -> None:
    env.register_and_verify()
    env.sign_in()
    env.post("/api/account/password", {"current_password": PASSWORD, "new_password": "n" * 14})
    env.post("/api/auth/password-reset", {"email": OWNER})
    env.post(
        "/api/auth/password-reset/confirm",
        {"token": env.mailer.token(), "password": "z" * 14},
    )
    env.client.get("/api/auth/status")
    env.sign_in(password="z" * 14)
    env.post("/api/auth/sign-out")
    actions = [row[0] for row in env.audit()]
    assert actions == [
        "account.registration_started",
        "email.verified",
        "account.created",
        "auth.sign_in",
        "password.changed",
        "password.reset_requested",
        "password.reset",
        "auth.sign_in",
        "auth.sign_out",
    ]
    text = repr(env.audit())
    for secret in (PASSWORD, "n" * 14, "z" * 14, OWNER, SETUP_CODE, env.mailer.token()):
        assert secret not in text
    created = next(row for row in env.audit() if row[0] == "account.created")
    assert created[3] == {"workspace": "Acme"}


def test_an_audit_event_is_written_in_the_same_transaction_as_its_change(
    tmp_path: Path,
) -> None:
    # If the audit insert fails the change must not stand: make the audit table refuse writes.
    env = make_env(tmp_path)
    from sqlalchemy import text

    from hermetic.history.sql_store import make_engine

    with make_engine(env.location).begin() as connection:
        connection.execute(text("DROP TABLE audit_events"))
    env.client.get("/api/auth/status")
    reply = env.post("/api/auth/register", REGISTER)
    assert reply.status_code == 500
    assert env.store.user_by_email(OWNER) is None  # the user was rolled back with it


# --- failures ---


def test_a_failing_account_store_is_a_500_that_quotes_nothing(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def __getattr__(self, name: str) -> Any:
            if name == "has_workspace":

                def boom() -> bool:
                    raise AccountError("secret-detail")

                return boom
            return getattr(self._inner, name)

    env = make_env(tmp_path, store_wrapper=Broken)
    with caplog.at_level(logging.WARNING, logger="hermetic.web"):
        reply = env.client.get("/api/auth/status")
    assert reply.status_code == 500
    assert reply.json() == {"detail": "the account data could not be read", "code": "error"}
    assert "secret-detail" not in caplog.text and "secret-detail" not in reply.text


def test_a_registration_that_lost_the_race_to_another_is_refused(tmp_path: Path) -> None:
    class Late:
        """The workspace appears between the check and the write."""

        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def start_registration(self, **kwargs: Any) -> bool:
            return False

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    env = make_env(tmp_path, store_wrapper=Late)
    env.client.get("/api/auth/status")
    reply = env.post("/api/auth/register", REGISTER)
    assert reply.status_code == 403 and "invitation" in reply.json()["detail"]
    assert env.mailer.sent == []


def test_the_default_clock_is_the_current_time_in_utc() -> None:
    from datetime import UTC, datetime

    from hermetic.web.auth.service import utcnow

    assert abs((utcnow() - datetime.now(UTC)).total_seconds()) < 5


# --- argon2 work that anyone can ask for, and guesses that arrive together ---


class CountingPasswords(Passwords):
    """Counts the argon2 work asked of it and holds each check for a moment, so requests that
    arrive together overlap."""

    def __init__(self, hold: float = 0.0) -> None:
        super().__init__(CHEAP._hasher)
        self.hold = hold
        self.hashes = 0
        self.verifies = 0
        self._lock = threading.Lock()

    def hash(self, password: str) -> str:
        with self._lock:
            self.hashes += 1
        return super().hash(password)

    def verify(self, stored: str | None, password: str) -> bool:
        with self._lock:
            self.verifies += 1
        time.sleep(self.hold)
        return super().verify(stored, password)


async def together(env: Env, path: str, bodies: list[dict[str, Any]]) -> list[httpx.Response]:
    """POST all the bodies at the same moment, as one browser session's cookies would."""
    cookies = dict(env.client.cookies.items())
    cookies["hermetic_csrf"] = "csrf-for-the-test"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=env.app),
        base_url="http://localhost",
        cookies=cookies,
        headers={"x-csrf-token": "csrf-for-the-test"},
    ) as client:
        return list(await asyncio.gather(*(client.post(path, json=body) for body in bodies)))


def test_concurrent_wrong_passwords_cannot_all_be_checked_before_the_first_is_counted(
    tmp_path: Path,
) -> None:
    passwords = CountingPasswords(hold=0.2)
    env = make_env(tmp_path, passwords=passwords, hashing_slots=50)
    env.register_and_verify()
    passwords.verifies = 0
    bodies = [{"email": OWNER, "password": f"wrong guess {i}"} for i in range(20)]
    replies = asyncio.run(together(env, "/api/auth/sign-in", bodies))
    statuses = sorted(r.status_code for r in replies)
    assert statuses.count(401) == passwords.verifies <= 5  # at most five guesses were checked
    assert set(statuses) <= {401, 429} and statuses.count(429) >= 15
    assert all(r.headers["retry-after"].isdigit() for r in replies if r.status_code == 429)


def test_concurrent_wrong_current_passwords_are_limited_the_same_way(tmp_path: Path) -> None:
    passwords = CountingPasswords(hold=0.2)
    env = make_env(tmp_path, passwords=passwords, hashing_slots=50)
    env.register_and_verify()
    env.sign_in()
    passwords.verifies = 0
    bodies = [
        {"current_password": f"wrong guess {i}", "new_password": "an entirely new password"}
        for i in range(20)
    ]
    replies = asyncio.run(together(env, "/api/account/password", bodies))
    statuses = sorted(r.status_code for r in replies)
    assert statuses.count(403) == passwords.verifies <= 5
    assert set(statuses) <= {403, 429} and statuses.count(429) >= 15


def test_one_source_cannot_guess_at_many_addresses_without_being_slowed(tmp_path: Path) -> None:
    env = make_env(tmp_path)
    env.client.get("/api/auth/status")
    statuses = [
        env.post("/api/auth/sign-in", {"email": f"user{i}@example.test", "password": "x" * 12})
        for i in range(34)
    ]
    codes = [r.status_code for r in statuses]
    assert codes[:30] == [401] * 30  # the first thirty are free
    assert codes[30] == 401 and 429 in codes[31:]  # then each address from here is delayed
    assert [r for r in env.audit() if r[3] == {"limit": "origin"}]


def test_when_every_argon2_place_is_taken_a_sign_in_gets_503_and_is_not_counted(
    tmp_path: Path,
) -> None:
    passwords = CountingPasswords(hold=0.3)
    env = make_env(tmp_path, passwords=passwords, hashing_slots=1)
    env.register_and_verify()
    passwords.verifies = 0
    bodies = [{"email": f"u{i}@example.test", "password": "x" * 12} for i in range(4)]
    replies = asyncio.run(together(env, "/api/auth/sign-in", bodies))
    codes = sorted(r.status_code for r in replies)
    assert codes == [401, 503, 503, 503] and passwords.verifies == 1
    busy = next(r for r in replies if r.status_code == 503)
    assert busy.headers["retry-after"] == "1" and "busy" in busy.json()["detail"]
    (origin,) = env.accounts.throttle._origins.values()
    assert origin.failures == 1  # only the one that ran was counted
    assert env.accounts._hashing_now == 0  # and the place is free again
    assert env.sign_in().status_code == 200


def test_a_made_up_reset_token_costs_no_argon2_hash_and_is_limited_per_source(
    tmp_path: Path,
) -> None:
    passwords = CountingPasswords()
    env = make_env(tmp_path, passwords=passwords)
    env.register_and_verify()
    passwords.hashes = 0
    body = {"token": "made-up", "password": "a perfectly good password"}
    codes = [env.post("/api/auth/password-reset/confirm", body).status_code for _ in range(10)]
    assert codes == [400] * 10 and passwords.hashes == 0
    limited = env.post("/api/auth/password-reset/confirm", body)
    assert limited.status_code == 429 and limited.headers["retry-after"].isdigit()
    assert passwords.hashes == 0
    env.clock.advance(minutes=11)
    assert env.post("/api/auth/password-reset/confirm", body).status_code == 400


def test_a_real_reset_token_hashes_once_and_a_busy_server_leaves_it_unused(tmp_path: Path) -> None:
    passwords = CountingPasswords()
    env = make_env(tmp_path, passwords=passwords)
    env.register_and_verify()
    env.post("/api/auth/password-reset", {"email": OWNER})
    token = env.mailer.token()
    body = {"token": token, "password": "a perfectly good password"}
    env.accounts._hashing_slots = 0
    busy = env.post("/api/auth/password-reset/confirm", body)
    assert busy.status_code == 503 and busy.headers["retry-after"] == "1"
    env.accounts._hashing_slots = 4
    passwords.hashes = 0
    assert env.post("/api/auth/password-reset/confirm", body).status_code == 200
    assert passwords.hashes == 1


def test_registration_is_refused_busy_too_when_every_place_is_taken(tmp_path: Path) -> None:
    env = make_env(tmp_path, hashing_slots=0)
    env.client.get("/api/auth/status")
    reply = env.post("/api/auth/register", REGISTER)
    assert reply.status_code == 503 and "busy" in reply.json()["detail"]
    assert env.mailer.sent == []


def test_a_right_password_for_an_unverified_account_is_not_counted_as_a_failure(
    env: Env,
) -> None:
    env.client.get("/api/auth/status")
    env.post("/api/auth/register", REGISTER)
    assert [env.sign_in().status_code for _ in range(8)] == [403] * 8  # never throttled


def test_the_session_is_looked_up_once_per_request_by_the_permission_dependency(env: Env) -> None:
    env.register_and_verify()
    env.sign_in()
    seen: list[str | None] = []
    real = env.accounts.session

    async def counting(cookie: str | None) -> Any:
        seen.append(cookie)
        return await real(cookie)

    env.accounts.session = counting  # type: ignore[method-assign]
    assert env.client.get("/api/auth/session").status_code == 200
    assert len(seen) == 1
    body = {"current_password": PASSWORD, "new_password": "an entirely new password"}
    assert env.post("/api/account/password", body).status_code == 200
    assert len(seen) == 2


def test_a_session_gone_by_the_next_request_is_a_clean_401(env: Env) -> None:
    env.register_and_verify()
    env.sign_in()
    real = env.accounts.session
    state = {"calls": 0}

    async def vanishing(cookie: str | None) -> Any:
        state["calls"] += 1
        return await real(cookie) if state["calls"] == 1 else None  # gone by the next request

    env.accounts.session = vanishing  # type: ignore[method-assign]
    assert env.client.get("/api/auth/session").status_code == 200
    body = {"current_password": PASSWORD, "new_password": "an entirely new password"}
    assert env.post("/api/account/password", body).status_code == 401  # a clean 401, no 500


def test_changing_the_password_voids_a_reset_link_asked_for_earlier(env: Env) -> None:
    env.register_and_verify()
    env.post("/api/auth/password-reset", {"email": OWNER})
    link = env.mailer.token()
    env.sign_in()
    new = "an entirely new password"
    assert (
        env.post(
            "/api/account/password", {"current_password": PASSWORD, "new_password": new}
        ).status_code
        == 200
    )
    stale = env.post("/api/auth/password-reset/confirm", {"token": link, "password": "z" * 14})
    assert stale.status_code == 400
    assert env.sign_in(password=new).status_code == 200


def test_the_change_password_403_documents_its_own_reason(env: Env) -> None:
    responses = env.app.openapi()["paths"]["/api/account/password"]["post"]["responses"]
    assert responses["403"]["description"] == "The current password is wrong, or a CSRF failure."
    assert "401" in responses


def test_a_reset_link_used_between_the_check_and_the_change_is_refused(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    env.register_and_verify()
    monkeypatch.setattr(env.store, "reset_token_valid", lambda **kwargs: True)
    body = {"token": "used-by-someone-else-meanwhile", "password": "a perfectly good password"}
    reply = env.post("/api/auth/password-reset/confirm", body)
    assert reply.status_code == 400 and "already used" in reply.json()["detail"]
