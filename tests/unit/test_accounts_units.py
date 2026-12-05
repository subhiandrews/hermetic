"""The small parts of accounts on their own: throttling, passwords, tokens, mail."""

from __future__ import annotations

import logging
import smtplib
from typing import Any, ClassVar

import pytest
from starlette.requests import Request

from hermetic.web.auth import LogMailer, MailMessage, SmtpMailer, SmtpSettings
from hermetic.web.auth.network import client_ip, throttle_key
from hermetic.web.auth.passwords import Passwords
from hermetic.web.auth.throttle import (
    ACCOUNT_FREE,
    ACCOUNT_MAX_DELAY,
    KNOWN_PER_ACCOUNT,
    ORIGIN_FREE,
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
        results.append(throttle.attempt("a", "ip"))
        clock.now += 0.5
    assert results == [None, None, None, None, "source"]
    assert 890 < throttle.wait("a", "ip") <= SOURCE_PAUSES[-1]
    assert throttle.wait("a", "other-ip") == 0  # the account is not locked for everyone else
    assert throttle.wait("b", "ip") == 0
    clock.now += 900
    assert throttle.wait("a", "ip") == 0
    assert throttle.attempt("a", "ip") == "source"  # and it pauses again at once


def test_an_early_failure_pauses_briefly() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    throttle.attempt("a", "ip")
    assert throttle.wait("a", "ip") == 0
    throttle.attempt("a", "ip")
    assert 0 < throttle.wait("a", "ip") <= SOURCE_PAUSES[1]


def test_many_sources_slow_the_account_down_up_to_a_minute_and_never_lock_it() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    results = [throttle.attempt("a", f"ip{i}") for i in range(ACCOUNT_FREE + 1)]
    assert results[:-1] == [None] * ACCOUNT_FREE and results[-1] == "account"
    assert 0 < throttle.wait("a", "fresh-ip") <= 1
    for i in range(30):
        throttle.attempt("a", f"more{i}")
    assert throttle.wait("a", "fresh-ip") == ACCOUNT_MAX_DELAY  # the cap: a minute, not a lock
    clock.now += ACCOUNT_MAX_DELAY
    assert throttle.wait("a", "fresh-ip") == 0


def test_a_known_source_is_not_held_by_the_account_delay_but_by_its_own_pause() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    throttle.succeeded("owner", "home")  # a right password from home, once
    for i in range(ACCOUNT_FREE + 20):  # attackers keep the account delayed
        throttle.attempt("owner", f"bot{i}")
    assert throttle.wait("owner", "bot-new") == ACCOUNT_MAX_DELAY
    assert throttle.wait("owner", "home") == 0  # the Owner at home signs in at once
    assert throttle.wait("owner", "new-cafe") == ACCOUNT_MAX_DELAY  # a new source waits
    assert throttle.wait("other-account", "home") == 0
    for _ in range(5):  # the known source's own failures still pause it
        throttle.attempt("owner", "home")
    assert throttle.wait("owner", "home") > 800
    clock.now += 900
    for _ in range(ORIGIN_FREE + 5):  # and so does the per-source counter
        throttle.attempt("someone", "home")
    assert throttle.wait("owner", "home") > 0


def test_failures_never_make_a_source_known() -> None:
    throttle = SignInThrottle(Time())
    for _ in range(ACCOUNT_FREE + 5):
        throttle.attempt("owner", "guesser")
    assert throttle._known == {}


def test_known_sources_are_bounded_per_account_and_overall() -> None:
    throttle = SignInThrottle(Time(), max_entries=2)
    for i in range(KNOWN_PER_ACCOUNT + 2):
        throttle.succeeded("a", f"s{i}")
    assert list(throttle._known["a"]) == [f"s{i}" for i in range(2, KNOWN_PER_ACCOUNT + 2)]
    throttle.succeeded("a", "s2")  # signing in again keeps it
    throttle.succeeded("a", "extra")
    assert "s2" in throttle._known["a"] and "s3" not in throttle._known["a"]
    throttle.succeeded("b", "s")
    throttle.succeeded("c", "s")  # the least recently seen account is dropped
    assert list(throttle._known) == ["b", "c"]


def test_a_success_forgets_the_failures_and_quiet_counts_are_forgotten() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    for _ in range(4):
        throttle.attempt("a", "ip")
        clock.now += 5
    throttle.succeeded("a", "ip")
    assert throttle.attempt("a", "ip") is None  # counting from one again, not the fifth
    clock.now += 25 * 3600
    for _ in range(4):
        assert throttle.attempt("a", "ip") is None  # a day of quiet reset the count
        clock.now += 5
    throttle.succeeded("never", "seen")  # no error for a pair that has no entry


def test_the_tables_stay_bounded_when_made_up_addresses_flood_them() -> None:
    clock = Time()
    throttle = SignInThrottle(clock, max_entries=5)
    for i in range(50):
        throttle.attempt(f"ghost{i}", f"ip{i}")
    assert len(throttle._sources) <= 5 and len(throttle._accounts) <= 5
    assert len(throttle._origins) <= 5
    clock.now += 2 * 24 * 3600  # everything is forgotten, so trimming drops it by age
    for i in range(7):
        throttle.attempt(f"late{i}", f"ip{i}")
    assert len(throttle._sources) <= 5


def test_a_flood_of_made_up_addresses_does_not_clear_a_pause_that_is_running() -> None:
    clock = Time()
    throttle = SignInThrottle(clock, max_entries=5)
    for _ in range(5):
        throttle.attempt("owner", "attacker")
    assert throttle.wait("owner", "attacker") > 800
    for i in range(500):  # each one a new key with no pause: evictable, the owner's is not
        assert throttle.wait(f"ghost{i}", f"ip{i}") == 0
        throttle.attempt(f"ghost{i}", f"ip{i}")
    assert throttle.wait("owner", "attacker") > 800
    assert ("owner", "attacker") in throttle._sources


def test_the_least_recently_seen_entry_goes_first_and_a_touch_keeps_one() -> None:
    clock = Time()
    throttle = SignInThrottle(clock, max_entries=3)
    for name in ("a", "b", "c"):
        throttle.attempt(name, "ip" + name)
    throttle.attempt("a", "ipa")  # a is now the most recently seen
    throttle.attempt("d", "ipd")
    assert ("a", "ipa") in throttle._sources and ("b", "ipb") not in throttle._sources


def test_a_table_full_of_pauses_never_refuses_a_new_key_and_does_not_track_it() -> None:
    clock = Time()
    throttle = SignInThrottle(clock, max_entries=2)
    for name in ("a", "b"):
        throttle.attempt(name, "ip" + name)
        throttle.attempt(name, "ip" + name)  # the second failure pauses for a second
    assert throttle.wait("a", "ipa") > 0
    assert throttle.wait("new", "ipnew") == 0  # a person signing in from a new address
    assert throttle.attempt("new", "ipnew") is None
    assert ("new", "ipnew") not in throttle._sources and len(throttle._sources) == 2
    assert throttle.wait("a", "ipa") > 0  # and the pauses that were running still are
    clock.now += 2  # the pauses are over: room again
    throttle.attempt("new", "ipnew")
    assert ("new", "ipnew") in throttle._sources and len(throttle._sources) == 2


def test_one_source_trying_many_addresses_is_delayed_but_never_locked() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    results = [throttle.attempt(f"user{i}", "ip") for i in range(ORIGIN_FREE + 1)]
    assert results[:-1] == [None] * ORIGIN_FREE and results[-1] == "origin"
    assert 0 < throttle.wait("another-address", "ip") <= 1
    assert throttle.wait("another-address", "elsewhere") == 0
    for i in range(30):
        throttle.attempt(f"more{i}", "ip")
    assert throttle.wait("fresh", "ip") == ACCOUNT_MAX_DELAY  # a minute at most
    clock.now += ACCOUNT_MAX_DELAY
    assert throttle.wait("fresh", "ip") == 0


def test_a_right_password_takes_back_its_attempt_from_the_source_count() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    for _ in range(3):
        throttle.attempt("a", "ip")
    throttle.succeeded("a", "ip")
    assert throttle._origins["ip"].failures == 2  # the other tries stay counted
    throttle.succeeded("a", "ip")
    throttle.succeeded("a", "ip")
    throttle.succeeded("a", "ip")
    assert throttle._origins["ip"].failures == 0  # never below zero
    for i in range(ORIGIN_FREE + 5):
        throttle.attempt(f"user{i}", "ip")
    assert throttle.wait("x", "ip") > 0
    for _ in range(5):
        throttle.succeeded("user0", "ip")
    assert throttle.wait("x", "ip") == 0  # back under the free count: no delay


def test_two_thousand_failures_never_overflow() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    for i in range(2000):  # 2.0 ** 1999 does not fit a float
        throttle.attempt("a", f"ip{i}")
    assert throttle.wait("a", "fresh") == ACCOUNT_MAX_DELAY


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


def test_a_flood_does_not_reset_a_key_that_is_at_its_limit() -> None:
    clock = Time()
    limiter = RateLimiter(clock, max_entries=3)
    assert limiter.hit("owner", 1, 600) == 0
    assert limiter.hit("owner", 1, 600) == pytest.approx(600)
    for i in range(100):
        limiter.hit(f"ghost{i}", 2, 600)  # below their limit: evictable
    assert limiter.hit("owner", 1, 600) == pytest.approx(600)  # still limited
    assert "owner" in limiter._hits and len(limiter._hits) <= 3


def test_the_throttle_key_is_the_address_for_ipv4_and_the_56_for_ipv6() -> None:
    assert throttle_key("203.0.113.9") == "203.0.113.9"
    assert throttle_key("2001:db8:1:2:aaaa::1") == throttle_key("2001:db8:1:2:bbbb:cccc::2")
    assert throttle_key("2001:db8:1:2::1") == "2001:db8:1::/56"
    assert throttle_key("2001:db8:1:ff::1") == "2001:db8:1::/56"  # the last /64 of the /56
    assert throttle_key("2001:db8:1:100::1") == "2001:db8:1:100::/56"  # the next /56
    # a routed /48 is 256 sources, not 65,536
    keys = {throttle_key(f"2001:db8:1:{n:x}::1") for n in range(0x10000)}
    assert len(keys) == 256
    assert throttle_key("::ffff:203.0.113.9") == throttle_key("203.0.113.9") == "203.0.113.9"
    assert throttle_key("fe80::1%eth0") == "fe80::/56"
    assert throttle_key("testclient") == "testclient"  # not an address: counted as it is
    assert throttle_key(None) == "unknown"


def test_addresses_in_one_56_share_one_origin_counter() -> None:
    clock = Time()
    throttle = SignInThrottle(clock)
    for i in range(ORIGIN_FREE + 1):
        throttle.attempt(f"user{i}", throttle_key(f"2001:db8:1:{i:x}::1"))
    assert throttle.wait("fresh", throttle_key("2001:db8:1:ff:ffff::9")) > 0
    assert throttle.wait("fresh", throttle_key("2001:db8:1:100::9")) == 0


def test_a_rate_limiter_full_of_limited_keys_tells_a_new_key_to_wait() -> None:
    clock = Time()
    limiter = RateLimiter(clock, max_entries=2)
    for key in ("a", "b"):
        assert limiter.hit(key, 1, 60) == 0  # one hit of one: at the limit
    assert limiter.hit("new", 1, 60) == pytest.approx(60)
    assert "new" not in limiter._hits
    clock.now += 61
    assert limiter.hit("new", 1, 60) == 0  # the old ones can go now
    assert len(limiter._hits) == 2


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


def test_the_decoy_is_made_with_the_hasher_not_on_the_first_unknown_address() -> None:
    assert Passwords(CHEAP._hasher)._decoy.startswith("$argon2id$")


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
    scoped = {"x-forwarded-for": "fe80::1%" + "x" * 500}  # a very long IPv6 scope id
    assert len(client_ip(request(scoped, None), trusted_proxy=True) or "") == 64


def request_lines(lines: list[str], client: tuple[str, int] | None = ("10.0.0.5", 1)) -> Request:
    """A request whose X-Forwarded-For arrives as separate header lines."""
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/",
            "query_string": b"",
            "headers": [(b"x-forwarded-for", line.encode()) for line in lines],
            "client": client,
        }
    )


def test_every_forwarded_header_line_counts_and_the_last_entry_wins() -> None:
    # A proxy that adds its own line (HAProxy's forwardfor) after the client's own line.
    two_lines = request_lines(["6.6.6.6", "203.0.113.9"])
    assert client_ip(two_lines, trusted_proxy=True) == "203.0.113.9"
    # The client's lines cannot take the last place, whatever they hold.
    assert client_ip(request_lines(["6.6.6.6, 7.7.7.7", "203.0.113.9"]), True) == "203.0.113.9"
    assert client_ip(request_lines(["203.0.113.9", "junk"]), True) == "10.0.0.5"


def test_the_client_is_the_nth_entry_from_the_right() -> None:
    chain = request_lines(["6.6.6.6, 203.0.113.9", "192.0.2.7"])  # client, host proxy appended
    assert client_ip(chain, True, 1) == "192.0.2.7"
    assert client_ip(chain, True, 2) == "203.0.113.9"
    assert client_ip(chain, True, 3) == "6.6.6.6"
    assert client_ip(chain, True, 4) == "10.0.0.5"  # a list shorter than the hops: the peer
    assert client_ip(request_lines([]), True, 2) == "10.0.0.5"
    assert client_ip(chain, True, 3) != client_ip(chain, True)
    assert client_ip(request_lines(["6.6.6.6, junk"]), True, 1) == "10.0.0.5"
    assert client_ip(request_lines(["junk, 6.6.6.6"]), True, 2) == "10.0.0.5"
    assert client_ip(chain, False, 2) == "10.0.0.5"  # untrusted: hops do not matter
