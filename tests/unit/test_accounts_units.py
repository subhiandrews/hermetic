"""The small parts of accounts on their own: throttling, passwords, tokens, mail."""

from __future__ import annotations

import logging
import smtplib
from typing import Any, ClassVar

import pytest
from starlette.requests import Request

from hermetic.web.auth import LogMailer, MailMessage, SmtpMailer, SmtpSettings
from hermetic.web.auth.network import client_ip
from hermetic.web.auth.passwords import Passwords
from hermetic.web.auth.throttle import (
    ACCOUNT_FREE,
    ACCOUNT_MAX_DELAY,
    SOURCE_PAUSES,
    RateLimiter,
    SignInThrottle,
)
from hermetic.web.auth.tokens import hash_token, new_token, same
from tests.accounts_support import CHEAP


class Time:
    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now


# --- throttle ---


def test_the_pauses_grow_and_the_fifth_failure_pauses_that_source_for_15_minutes() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    assert throttle.wait("a", "ip") == 0
    results = []
    for _ in range(5):
        results.append(throttle.failed("a", "ip"))
        clock.now += 0.5
    assert results == [None, None, None, None, "source"]
    assert 890 < throttle.wait("a", "ip") <= SOURCE_PAUSES[-1]
    assert throttle.wait("a", "other-ip") == 0  # the account is not locked for everyone else
    assert throttle.wait("b", "ip") == 0
    clock.now += 900
    assert throttle.wait("a", "ip") == 0
    assert throttle.failed("a", "ip") == "source"  # and it pauses again at once


def test_an_early_failure_pauses_briefly() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    throttle.failed("a", "ip")
    assert throttle.wait("a", "ip") == 0
    throttle.failed("a", "ip")
    assert 0 < throttle.wait("a", "ip") <= SOURCE_PAUSES[1]


def test_many_sources_slow_the_account_down_up_to_a_minute_and_never_lock_it() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    results = [throttle.failed("a", f"ip{i}") for i in range(ACCOUNT_FREE + 1)]
    assert results[:-1] == [None] * ACCOUNT_FREE and results[-1] == "account"
    assert 0 < throttle.wait("a", "fresh-ip") <= 1
    for i in range(30):
        throttle.failed("a", f"more{i}")
    assert throttle.wait("a", "fresh-ip") == ACCOUNT_MAX_DELAY  # the cap: a minute, not a lock
    clock.now += ACCOUNT_MAX_DELAY
    assert throttle.wait("a", "fresh-ip") == 0


def test_a_success_forgets_the_failures_and_quiet_counts_are_forgotten() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    for _ in range(4):
        throttle.failed("a", "ip")
        clock.now += 5
    throttle.succeeded("a", "ip")
    assert throttle.failed("a", "ip") is None  # counting from one again, not the fifth
    clock.now += 25 * 3600
    for _ in range(4):
        assert throttle.failed("a", "ip") is None  # a day of quiet reset the count
        clock.now += 5
    throttle.succeeded("never", "seen")  # no error for a pair that has no entry


def test_the_tables_stay_bounded_when_made_up_addresses_flood_them() -> None:
    clock = Time()
    throttle = SignInThrottle(clock, max_entries=5)
    for i in range(50):
        throttle.failed(f"ghost{i}", "ip")
    assert len(throttle._sources) <= 5 and len(throttle._accounts) <= 5
    clock.now += 2 * 24 * 3600  # everything is forgotten, so trimming drops it by age
    for i in range(7):
        throttle.failed(f"late{i}", "ip")
    assert len(throttle._sources) <= 5


def test_the_rate_limiter_allows_so_many_a_window_and_says_when_to_come_back() -> None:
    clock = Time()
    limiter = RateLimiter(clock, max_entries=3)
    assert limiter.hit("k", 2, 60) == 0
    clock.now += 10
    assert limiter.hit("k", 2, 60) == 0
    assert limiter.hit("k", 2, 60) == pytest.approx(50)
    clock.now += 51
    assert limiter.hit("k", 2, 60) == 0
    for i in range(10):
        limiter.hit(f"other{i}", 1, 60)
    assert len(limiter._hits) <= 3


# --- passwords and tokens ---


def test_passwords_hash_to_argon2id_and_verify() -> None:
    stored = CHEAP.hash("correct horse battery")
    assert stored.startswith("$argon2id$")
    assert CHEAP.verify(stored, "correct horse battery")
    assert not CHEAP.verify(stored, "correct horse batterY")
    assert not CHEAP.verify("not a hash", "anything")  # a corrupt hash is a mismatch, not a crash


def test_no_stored_hash_still_costs_a_verification_and_never_matches() -> None:
    passwords = Passwords()
    assert not passwords.verify(None, "anything at all")
    assert not passwords.verify(None, "decoy for an address with no account")
    assert passwords._decoy is not None  # made once, then reused


def test_tokens_are_random_and_stored_only_as_hashes_compared_in_constant_time() -> None:
    first, second = new_token(), new_token()
    assert first != second and len(first) >= 43
    digest = hash_token(first)
    assert len(digest) == 64 and first not in digest and digest != hash_token(second)
    assert same(digest, hash_token(first)) and not same(digest, hash_token(second))


# --- mail ---


def test_the_log_mailer_prints_the_message_and_says_so_in_the_log(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with caplog.at_level(logging.WARNING, logger="hermetic.mail"):
        LogMailer().send(MailMessage("a@example.test", "Subject", "open https://x/#token=abc"))
    assert "a@example.test" in caplog.text and "token=abc" in caplog.text


class FakeSmtp:
    instances: ClassVar[list[FakeSmtp]] = []

    def __init__(self, host: str, port: int, timeout: float, **kwargs: Any) -> None:
        self.calls: list[str] = [f"connect {host}:{port}"]
        self.kwargs = kwargs
        self.sent: Any = None
        FakeSmtp.instances.append(self)

    def __enter__(self) -> FakeSmtp:
        return self

    def __exit__(self, *exc: object) -> None:
        self.calls.append("quit")

    def starttls(self, context: Any) -> None:
        self.calls.append("starttls")

    def login(self, user: str, password: str) -> None:
        self.calls.append(f"login {user}:{password}")

    def send_message(self, message: Any) -> None:
        self.sent = message


@pytest.fixture
def smtp(monkeypatch: pytest.MonkeyPatch) -> type[FakeSmtp]:
    FakeSmtp.instances = []
    monkeypatch.setattr(smtplib, "SMTP", FakeSmtp)
    monkeypatch.setattr(smtplib, "SMTP_SSL", FakeSmtp)
    return FakeSmtp


@pytest.mark.parametrize(
    ("security", "login", "calls"),
    [
        ("starttls", True, ["connect mail:587", "starttls", "login u:p", "quit"]),
        ("ssl", True, ["connect mail:587", "login u:p", "quit"]),
        ("none", False, ["connect mail:587", "quit"]),
    ],
)
def test_the_smtp_mailer_connects_secures_logs_in_and_sends(
    smtp: type[FakeSmtp], security: Any, login: bool, calls: list[str]
) -> None:
    settings = SmtpSettings(
        host="mail",
        sender="hermetic@example.test",
        username="u" if login else None,
        password="p" if login else None,
        security=security,
    )
    SmtpMailer(settings).send(MailMessage("to@example.test", "Hello", "Body text"))
    (client,) = smtp.instances
    assert client.calls == calls
    assert (client.sent["To"], client.sent["From"], client.sent["Subject"]) == (
        "to@example.test",
        "hermetic@example.test",
        "Hello",
    )
    assert "Body text" in client.sent.get_content()
    assert ("context" in client.kwargs) is (security == "ssl")


def test_a_login_without_a_password_sends_an_empty_one(smtp: type[FakeSmtp]) -> None:
    settings = SmtpSettings(host="mail", sender="a@b.test", username="u", security="none")
    SmtpMailer(settings).send(MailMessage("to@example.test", "S", "B"))
    assert "login u:" in smtp.instances[0].calls


# --- the source IP ---


def request(headers: dict[str, str], client: tuple[str, int] | None) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "query_string": b"",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
            "client": client,
        }
    )


def test_the_source_is_the_peer_and_a_forwarded_header_counts_only_when_trusted() -> None:
    forged = {"x-forwarded-for": "6.6.6.6"}
    assert client_ip(request(forged, ("10.0.0.5", 1)), trusted_proxy=False) == "10.0.0.5"
    assert client_ip(request(forged, ("10.0.0.5", 1)), trusted_proxy=True) == "6.6.6.6"
    chain = {"x-forwarded-for": "6.6.6.6, 203.0.113.9"}  # the proxy's own entry is the last
    assert client_ip(request(chain, ("10.0.0.5", 1)), trusted_proxy=True) == "203.0.113.9"
    v6 = {"x-forwarded-for": "2001:db8::1"}
    assert client_ip(request(v6, None), trusted_proxy=True) == "2001:db8::1"
    assert client_ip(request({"x-forwarded-for": "junk"}, ("10.0.0.5", 1)), True) == "10.0.0.5"
    assert client_ip(request({}, ("10.0.0.5", 1)), trusted_proxy=True) == "10.0.0.5"
    assert client_ip(request({}, None), trusted_proxy=False) is None
