"""Logging in through the service's own endpoint, as `--auth login=FILE` describes it."""

from __future__ import annotations

import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.execute import execute_suite
from hermetic.execute.auth import (
    FORMS,
    MAX_LOGIN_FILE_BYTES,
    Auth,
    AuthError,
    login_file_requests,
    resolve_auth,
)
from hermetic.history import AuthUse, FileRunStore
from hermetic.ingest import ingest
from hermetic.report.markdown import render_markdown
from tests.conftest import GOOD_PASSWORD, GOOD_USER, LOGIN_CALLS, LOGIN_FIXED, TOKEN_CALLS
from tests.unit.test_login import password, write_spec

runner = CliRunner()
ENV = {"CONDUIT_USER": GOOD_USER, "CONDUIT_PASS": GOOD_PASSWORD}
FIRST = "jwt-0001-abcd"  # the first token the fake login endpoint gives
MARKER = "marker-9f3c-secret"  # a value no message, report or record may ever hold
DEFAULT: dict[str, Any] = {
    "request": "POST /users/login",
    "body": {"user": {"email": "${CONDUIT_USER}", "password": "${CONDUIT_PASS}"}},
    "token": "/user/token",
    "header": "Authorization: Token {token}",
}
WHOAMI = (
    "def test_who(hermetic_client):\n"
    "    body = hermetic_client.get('/whoami').json()\n"
    "    assert body['authorization'].startswith('Token jwt-')\n"
)


def write_login(tmp_path: Path, **changes: Any) -> str:
    """A login file with the usual contents, changed as asked (None drops a key)."""
    data = {**DEFAULT, **changes}
    path = tmp_path / "login.json"
    path.write_text(json.dumps({k: v for k, v in data.items() if v is not None}))
    return str(path)


def resolve(
    values: list[str],
    target: str,
    *,
    environ: dict[str, str] | None = None,
    identities: list[str] | None = None,
    model: Any = None,
) -> Auth:
    auth = resolve_auth(
        values,
        no_auth=False,
        model=model,
        environ=ENV if environ is None else environ,
        target=target,
        timeout=5.0,
        identities=identities or [],
    )
    assert auth is not None
    return auth


def log_in(tmp_path: Path, target: str, **changes: Any) -> Auth:
    return resolve([f"login={write_login(tmp_path, **changes)}"], target)


# --- the login itself ---------------------------------------------------------------------------


def test_a_login_file_logs_in_before_any_test_and_hides_what_it_sent_and_got(
    server: str, tmp_path: Path
) -> None:
    auth = log_in(tmp_path, server)
    assert auth.request_headers() == {"Authorization": f"Token {FIRST}"}
    (call,) = LOGIN_CALLS
    assert call["path"] == "/users/login"
    assert call["body"] == {"user": {"email": GOOD_USER, "password": GOOD_PASSWORD}}
    assert call["content_type"] == "application/json" and call["encoding"] == "identity"
    assert {GOOD_USER, GOOD_PASSWORD, FIRST, f"Token {FIRST}"} <= auth.all_secrets()
    assert auth.recorded_uses() == [
        AuthUse(scheme="login", variables=["CONDUIT_USER", "CONDUIT_PASS"])
    ]
    assert auth.known_scopes() is None and not auth.is_empty()
    auth.ensure()  # no expires_in: never fetched again
    assert len(LOGIN_CALLS) == 1


def test_the_login_goes_under_the_targets_base_path(server: str, tmp_path: Path) -> None:
    log_in(tmp_path, f"{server}/api/")
    assert [c["path"] for c in LOGIN_CALLS] == ["/api/users/login"]


def test_the_header_is_the_one_the_file_names(server: str, tmp_path: Path) -> None:
    auth = log_in(tmp_path, server, header="x_session:   {token}!")
    assert auth.request_headers() == {"x_session": f"{FIRST}!"}


def test_a_path_with_an_equals_sign_and_a_colon_is_taken_whole(server: str, tmp_path: Path) -> None:
    folder = tmp_path / "a=b:c"
    folder.mkdir()
    auth = resolve([f"login={write_login(folder)}"], server)
    assert FIRST in auth.all_secrets()


@pytest.mark.parametrize("status_path", ["/users/login-created"])
def test_any_2xx_status_is_a_success(server: str, tmp_path: Path, status_path: str) -> None:
    file = write_login(tmp_path, request=f"POST {status_path}")
    auth = resolve([f"login={file}"], server)
    assert auth.request_headers() == {"Authorization": "Token jwt-created-1"}


def test_the_token_may_sit_anywhere_a_pointer_reaches(server: str, tmp_path: Path) -> None:
    file = write_login(tmp_path, request="POST /users/login-list", token="/0/token")
    assert resolve([f"login={file}"], server).request_headers() == {
        "Authorization": "Token jwt-list-1"
    }


def test_a_body_value_that_holds_quotes_backslashes_or_a_placeholder_stays_intact(
    server: str, tmp_path: Path
) -> None:
    tricky = 'p"a\\ss", "x": ${CONDUIT_USER} \\u0041'
    body = {
        "user": {"${CONDUIT_USER}": "${CONDUIT_PASS}"},
        "n": 3,
        "list": ["${CONDUIT_PASS}", None],
    }
    file = write_login(tmp_path, request="POST /users/login-created", body=body)
    auth = resolve([f"login={file}"], server, environ={**ENV, "CONDUIT_PASS": tricky})
    assert LOGIN_CALLS[0]["body"] == {
        "user": {GOOD_USER: tricky},
        "n": 3,
        "list": [tricky, None],
    }
    assert tricky in auth.all_secrets() and json_inner(tricky) in auth.all_secrets()
    assert auth.recorded_uses()[0].variables == ["CONDUIT_USER", "CONDUIT_PASS"]


def json_inner(value: str) -> str:
    return json.dumps(value)[1:-1]


def test_a_body_that_names_no_variable_records_none(server: str, tmp_path: Path) -> None:
    file = write_login(tmp_path, request="POST /users/login-created", body="plain")
    assert resolve([f"login={file}"], server).recorded_uses() == [
        AuthUse(scheme="login", variables=[])
    ]


def test_the_variables_are_listed_once_in_the_order_they_first_appear(
    server: str, tmp_path: Path
) -> None:
    body = {"b": "${CONDUIT_PASS}-${CONDUIT_USER}-${CONDUIT_PASS}", "a": "${CONDUIT_USER}"}
    file = write_login(tmp_path, request="POST /users/login-created", body=body)
    assert resolve([f"login={file}"], server).recorded_uses()[0].variables == [
        "CONDUIT_PASS",
        "CONDUIT_USER",
    ]


# --- the file -----------------------------------------------------------------------------------


def refused(values: list[str], target: str = "http://127.0.0.1:9", **kwargs: Any) -> str:
    with pytest.raises(AuthError) as caught:
        resolve(values, target, **kwargs)
    return str(caught.value)


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"request": None}, "has no 'request'"),
        ({"body": None}, "has no 'body'"),
        ({"token": None}, "has no 'token'"),
        ({"header": None}, "has no 'header'"),
        ({"extra": MARKER}, "a key it does not know"),
        ({"token": 7}, "are strings"),
        ({"request": ["POST", "/x"]}, "are strings"),
        ({"expires_in": 5}, "are strings"),
        ({"request": f"GET /{MARKER}"}, "is not POST and a path"),
        ({"request": f"POST {MARKER}"}, "is not POST and a path"),
        ({"request": f"POST http://{MARKER}.example/login"}, "is not POST and a path"),
        ({"request": f"POST //{MARKER}.example/login"}, "is not POST and a path"),
        ({"request": f"POST /login?{MARKER}=1"}, "is not POST and a path"),
        ({"request": f"POST /login#{MARKER}"}, "is not POST and a path"),
        ({"request": f"POST /a/../{MARKER}"}, "is not POST and a path"),
        ({"request": f"POST  /{MARKER}"}, "is not POST and a path"),
        ({"request": f"POST /{MARKER}\r\nX: y"}, "is not POST and a path"),
        ({"header": f"{MARKER} {{token}}"}, "does not start with a header name"),
        ({"header": f"Bad Name: {MARKER}{{token}}"}, "does not start with a header name"),
        ({"header": f"Accept-Encoding: {MARKER}{{token}}"}, "does not start with a header name"),
        ({"header": f"X: {MARKER}"}, "must hold {token} once"),
        ({"header": f"X: {MARKER}{{token}}{{token}}"}, "must hold {token} once"),
        ({"header": f"X: {MARKER}{{token}}\r\nEvil: 1"}, "must hold {token} once"),
        ({"header": f"X: {MARKER}{{token}}\n"}, "must hold {token} once"),
        ({"header": f"X: {MARKER}{{token}}\t"}, "must hold {token} once"),
        ({"header": f"X: {MARKER}é{{token}}"}, "must hold {token} once"),
        ({"token": f"user/{MARKER}"}, "are JSON pointers"),
        ({"token": f"/{MARKER}~2"}, "are JSON pointers"),
        ({"token": "/" + MARKER * 20}, "are JSON pointers"),
        ({"expires_in": f"{MARKER}"}, "are JSON pointers"),
        ({"body": {"a": f"${{{MARKER}}}"}}, "does not name a variable"),
        ({"body": {"a": "${lower_case}"}}, "does not name a variable"),
    ],
)
def test_a_login_file_that_is_wrong_is_refused_without_quoting_it(
    server: str, tmp_path: Path, changes: dict[str, Any], message: str
) -> None:
    text = refused([f"login={write_login(tmp_path, **changes)}"], server)
    assert message in text and MARKER not in text
    assert LOGIN_CALLS == []


def test_a_body_that_cannot_be_encoded_is_refused_whatever_its_source(
    server: str, tmp_path: Path
) -> None:
    for body in ({"name": "\ud800"}, {"\ud800": 1}, {"a": ["x", {"b": "\udfff"}]}):
        text = refused([f"login={write_login(tmp_path, body=body)}"], server)
        assert "the login body cannot be sent as JSON" in text and "Traceback" not in text
    # An environment value with a lone surrogate (bytes that are not UTF-8) is refused when it
    # is read, before the body is built: the same clean refusal, from the other route.
    file = write_login(tmp_path, body={"user": {"password": "${CONDUIT_PASS}"}})
    text = refused([f"login={file}"], server, environ={**ENV, "CONDUIT_PASS": "bad\udc80"})
    assert "does not hold valid text" in text and "bad" not in text
    assert LOGIN_CALLS == []


def test_the_file_must_be_a_small_utf8_json_object_not_nested_too_deep(
    server: str, tmp_path: Path
) -> None:
    path = tmp_path / "f.json"

    def say(content: bytes) -> str:
        path.write_bytes(content)
        return refused([f"login={path}"], server)

    assert "not UTF-8 JSON" in say(b"{nope")
    assert "not UTF-8 JSON" in say(b"\xff\xfe{}")
    assert "not UTF-8 JSON" in say(b"[" * 15_000)  # too deep for the parser itself
    assert "not a JSON object" in say(b'["a"]')
    for constant in ("NaN", "Infinity", "-Infinity"):  # httpx cannot send them
        text = say(b'{"remember": ' + constant.encode() + b"}")
        assert "which is not JSON" in text and "Traceback" not in text
    for number in ("1e999", "-1e999", "1.5E400"):  # parse to infinity, which cannot be sent
        text = say(b'{"remember": ' + number.encode() + b"}")
        assert "number too large for JSON" in text and "Traceback" not in text
    assert "nests deeper than 16" in say(b'{"body": ' + b"[" * 600 + b"]" * 600 + b"}")
    for levels in (5000, 8000):  # 8000 is about the most a 16 KiB file can nest
        text = say(b'{"body": ' + b"[" * levels + b"]" * levels + b"}")
        assert "nests deeper than 16" in text or "not UTF-8 JSON" in text  # by the parser's limit
    assert "nests deeper than 16" in say(
        json.dumps({**DEFAULT, "body": [[[[[[[[[[[[[[[[[1]]]]]]]]]]]]]]]]]}).encode()
    )
    pad = b" " * MAX_LOGIN_FILE_BYTES
    assert "larger than 16 KiB" in say(json.dumps(DEFAULT).encode() + pad)
    assert LOGIN_CALLS == []


def test_a_file_at_the_size_limit_and_a_body_at_the_depth_limit_are_accepted(
    server: str, tmp_path: Path
) -> None:
    deep: Any = "x"
    for _ in range(15):
        deep = [deep]
    path = tmp_path / "f.json"
    body = json.dumps({**DEFAULT, "request": "POST /users/login-created", "body": deep})
    path.write_text(body + " " * (MAX_LOGIN_FILE_BYTES - len(body)))
    assert resolve([f"login={path}"], server).login is not None


def test_a_missing_file_a_directory_a_symlink_and_a_nul_are_refused(
    server: str, tmp_path: Path
) -> None:
    real = write_login(tmp_path)
    link = tmp_path / "link.json"
    link.symlink_to(real)
    for given in (tmp_path / "nope.json", link, f"{real}\x00"):
        assert "cannot be read" in refused([f"login={given}"], server)
    assert "cannot be read" in refused([f"login={tmp_path}"], server)  # a directory
    fifo = tmp_path / "fifo"
    os.mkfifo(fifo)
    assert "not a regular file" in refused([f"login={fifo}"], server)
    assert LOGIN_CALLS == []


def test_a_login_with_no_file_is_refused(server: str) -> None:
    assert "needs the path of a login file" in refused(["login="], server)
    assert "needs the path of a login file" in refused(["login"], server)


def test_login_forms_that_are_not_this_one_stay_refused(server: str, tmp_path: Path) -> None:
    for value in ("login:x=FILE", "logins=FILE"):
        assert refused([value], server).endswith(FORMS)


def test_an_unclosed_placeholder_is_not_one_and_is_sent_as_written(
    server: str, tmp_path: Path
) -> None:
    file = write_login(tmp_path, request="POST /users/login-created", body={"a": "${missing"})
    resolve([f"login={file}"], server)
    assert LOGIN_CALLS[0]["body"] == {"a": "${missing"}


@pytest.mark.parametrize(
    "body",
    [
        {"user": {"password": MARKER}},
        {"PASSWORD": MARKER},
        {"user": {"pwd": MARKER}},
        {"client_secret": MARKER},
        {"a": {"b": [{"accessToken": MARKER}]}},
        {"credentials": {"inner": [MARKER]}},
        {"api_key": MARKER},
        {"apikey": MARKER},
        {"Api-Key": MARKER},
        {"pw": MARKER},
        {"user_pin": MARKER},
        {"PIN": MARKER},
        {"otp": MARKER},
        {"id_jwt": MARKER},
        {"private_key": MARKER},
        {"accessKey": MARKER},
        {"client_assertion": MARKER},
        {"password": 12345678},
        {"password": f"${{CONDUIT_PASS}}{MARKER}"},
    ],
)
def test_a_literal_under_a_credential_key_is_refused_naming_the_key_not_the_value(
    server: str, tmp_path: Path, body: dict[str, Any]
) -> None:
    text = refused([f"login={write_login(tmp_path, body=body)}"], server)
    assert "literal value under" in text and MARKER not in text and "12345678" not in text
    assert LOGIN_CALLS == []


def test_a_whole_placeholder_or_a_literal_under_another_key_is_allowed(
    server: str, tmp_path: Path
) -> None:
    body = {"email": "someone@example.com", "username": "u", "password": "${CONDUIT_PASS}",
            "flag": True, "token": None, "n": 1, "ratio": 1.5, "big": 1e300,
            "secret": ["${CONDUIT_USER}"]}  # fmt: skip
    file = write_login(tmp_path, request="POST /users/login-created", body=body)
    resolve([f"login={file}"], server)
    assert LOGIN_CALLS[0]["body"]["email"] == "someone@example.com"


# --- the environment ----------------------------------------------------------------------------


@pytest.mark.parametrize("value", [None, ""])
def test_an_unset_or_empty_variable_is_refused_by_name(
    server: str, tmp_path: Path, value: str | None
) -> None:
    env = {k: v for k, v in ENV.items() if k != "CONDUIT_PASS"}
    if value is not None:
        env["CONDUIT_PASS"] = value
    text = refused([f"login={write_login(tmp_path)}"], server, environ=env)
    assert text == "environment variable CONDUIT_PASS is not set or is empty"
    assert LOGIN_CALLS == []


def test_a_variable_a_header_cannot_hold_is_refused_not_quoted(server: str, tmp_path: Path) -> None:
    env = {**ENV, "CONDUIT_PASS": f"{MARKER}\nx"}
    text = refused([f"login={write_login(tmp_path)}"], server, environ=env)
    assert "line break" in text and MARKER not in text


# --- what the service answers -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("route", "message"),
    [
        ("/users/login-refused", "the login was refused with status 422"),
        ("/users/login-redirect", "the login was refused with status 302"),
        ("/users/login-text", "the login reply is not JSON"),
        ("/users/login-deep", "the login reply is not JSON"),
        ("/users/login-no-token", "no non-empty string at the token pointer"),
        ("/users/login-empty-token", "no non-empty string at the token pointer"),
        ("/users/login-number-token", "no non-empty string at the token pointer"),
        ("/users/login-bad-token", "cannot be sent in a header or hidden"),
        ("/users/login-short-token", "cannot be sent in a header or hidden"),
        ("/users/login-huge", "the login reply is larger than 64 KiB"),
    ],
)
def test_a_login_the_service_does_not_accept_stops_the_run_with_one_clean_line(
    server: str, tmp_path: Path, route: str, message: str
) -> None:
    text = refused([f"login={write_login(tmp_path, request=f'POST {route}')}"], server)
    assert message in text and text.startswith("the ")
    assert GOOD_PASSWORD not in text and GOOD_USER not in text


def test_a_wrong_password_is_refused_without_the_password_or_the_reply(
    server: str, tmp_path: Path
) -> None:
    env = {**ENV, "CONDUIT_PASS": MARKER}
    text = refused([f"login={write_login(tmp_path)}"], server, environ=env)
    assert text == "the login was refused with status 422"
    assert MARKER not in text and "is invalid" not in text


def test_a_token_pointer_that_finds_nothing_is_refused_without_naming_it(
    server: str, tmp_path: Path
) -> None:
    for pointer in ("/user/nope", "/user/token/deeper", "/0", "/user/~0~1", "/user/00", "/user/-"):
        file = write_login(tmp_path, token=pointer)
        assert refused([f"login={file}"], server) == (
            "the login reply holds no non-empty string at the token pointer"
        )


def test_a_service_that_does_not_answer_is_refused_by_the_kind_of_failure(
    tmp_path: Path,
) -> None:
    text = refused([f"login={write_login(tmp_path)}"], "http://127.0.0.1:9")
    assert text == "the login request failed (ConnectError)"


def test_a_login_with_no_target_is_refused(tmp_path: Path) -> None:
    with pytest.raises(AuthError, match="needs --target"):
        resolve_auth(
            [f"login={write_login(tmp_path)}"], no_auth=False, model=None, environ=ENV, target=None
        )


# --- keeping the token fresh --------------------------------------------------------------------


def test_a_token_about_to_expire_is_fetched_again_and_every_token_stays_hidden(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr("hermetic.execute.auth.time", SimpleNamespace(monotonic=lambda: now[0]))
    file = write_login(tmp_path, expires_in="/user/expires_in")  # lasts 3600 seconds
    auth = resolve([f"login={file}"], server)
    now[0] += 3600 - 31
    auth.ensure()
    assert len(LOGIN_CALLS) == 1
    now[0] += 2
    auth.ensure()
    assert len(LOGIN_CALLS) == 2
    assert auth.request_headers() == {"Authorization": "Token jwt-0002-abcd"}
    assert {FIRST, "jwt-0002-abcd", "Token jwt-0002-abcd"} <= auth.all_secrets()


def test_a_login_that_lasts_less_than_the_margin_is_fetched_every_time(
    server: str, tmp_path: Path
) -> None:
    file = write_login(tmp_path, request="POST /users/login-short", expires_in="/user/expires_in")
    auth = resolve([f"login={file}"], server)
    auth.ensure()
    assert len(LOGIN_CALLS) == 2


@pytest.mark.parametrize(
    "route", ["/users/login", "/users/login-bad-expiry", "/users/login-created"]
)
def test_an_expires_in_that_is_not_a_positive_number_is_refused(
    server: str, tmp_path: Path, route: str
) -> None:
    pointer = "/user/token" if route == "/users/login" else "/user/missing"
    file = write_login(tmp_path, request=f"POST {route}", expires_in=pointer)
    assert refused([f"login={file}"], server) == (
        "the login reply holds no positive number at the expires_in pointer"
    )


def test_an_expires_in_is_capped_at_the_longest_lifetime(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    file = write_login(tmp_path, request="POST /users/login", expires_in="/user/expires_in")
    now = [0.0]
    monkeypatch.setattr("hermetic.execute.auth.time", SimpleNamespace(monotonic=lambda: now[0]))
    monkeypatch.setattr("hermetic.execute.auth.MAX_EXPIRES", 100.0)
    auth = resolve([f"login={file}"], server)
    now[0] += 71  # the reply says 3600, capped at 100: 29 seconds left
    auth.ensure()
    assert len(LOGIN_CALLS) == 2


# --- identities and combining -------------------------------------------------------------------


def test_each_identity_logs_in_by_itself_with_its_own_file(server: str, tmp_path: Path) -> None:
    other = tmp_path / "other"
    other.mkdir()
    env = {**ENV, "OTHER_USER": "user-two", "OTHER_PASS": "pass-two-2"}
    file_two = write_login(
        other,
        request="POST /users/login-created",
        body={"user": {"email": "${OTHER_USER}", "password": "${OTHER_PASS}"}},
        header="X-Token: {token}",
    )
    auth = resolve(
        [f"login={write_login(tmp_path)}"],
        server,
        environ=env,
        identities=[f"admin=login={file_two}"],
    )
    assert auth.request_headers() == {"Authorization": f"Token {FIRST}"}
    assert auth.identities["admin"].request_headers() == {"X-Token": "jwt-created-1"}
    assert [(u.identity, u.variables) for u in auth.recorded_uses()] == [
        (None, ["CONDUIT_USER", "CONDUIT_PASS"]),
        ("admin", ["OTHER_USER", "OTHER_PASS"]),
    ]
    assert {"user-two", "pass-two-2", "jwt-created-1", FIRST, f"Token {FIRST}"} <= (
        auth.all_secrets()
    )


def test_a_refused_login_of_an_identity_names_it(server: str, tmp_path: Path) -> None:
    file = write_login(tmp_path, request="POST /users/login-refused")
    text = refused([], server, identities=[f"admin=login={file}"], model=None)
    assert text == "identity admin: the login was refused with status 422"


def test_one_login_per_identity_whatever_its_kind(server: str, tmp_path: Path) -> None:
    file = f"login={write_login(tmp_path)}"
    assert "a login twice" in refused([file, file], server)
    model = ingest(write_spec(tmp_path, {"pw": password()}))
    both = [file, "oauth2-password=CONDUIT_USER:CONDUIT_PASS"]
    assert "a login twice" in refused(both, server, model=model)
    assert LOGIN_CALLS == [] and TOKEN_CALLS == []


def test_a_fixed_credential_may_go_beside_the_login_unless_it_is_the_same_header(
    server: str, tmp_path: Path
) -> None:
    file = f"login={write_login(tmp_path)}"
    auth = resolve([file, "header:X-Custom-Key=CONDUIT_USER"], server)
    assert auth.request_headers() == {"X-Custom-Key": GOOD_USER, "Authorization": f"Token {FIRST}"}
    assert auth.known_scopes() is None
    assert [u.scheme for u in auth.uses] == ["header", "login"]
    LOGIN_CALLS.clear()
    assert "also given by --auth" in refused([file, "bearer=CONDUIT_USER"], server)
    assert "also given by --auth" in refused([file, "header:authorization=CONDUIT_USER"], server)
    assert LOGIN_CALLS == []


def test_scope_and_token_origin_are_still_for_an_oauth2_login_only(
    server: str, tmp_path: Path
) -> None:
    file = f"login={write_login(tmp_path)}"
    for option in ({"scopes": ["read"]}, {"token_origin": "https://idp.example"}):
        with pytest.raises(AuthError, match="needs an --auth oauth2-password"):
            resolve_auth([file], no_auth=False, model=None, environ=ENV, target=server, **option)
    assert LOGIN_CALLS == []


# --- nothing secret is kept or shown ------------------------------------------------------------


def test_the_token_and_the_header_are_hidden_in_a_failing_tests_exchange_and_repro(
    server: str, tmp_path: Path
) -> None:
    auth = log_in(tmp_path, server)
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(
        "def test_who(hermetic_client):\n"
        "    assert hermetic_client.get('/whoami').status_code == 201\n"
    )
    (result,) = execute_suite(suite, server, auth=auth)
    assert result.status == "failed" and result.curl is not None
    assert "-H 'authorization: '\"$AUTHORIZATION\"" in result.curl
    shown = (
        result.curl
        + (result.message or "")
        + json.dumps([e.model_dump() for e in result.exchanges])
    )
    for secret in (FIRST, f"Token {FIRST}", GOOD_PASSWORD, GOOD_USER):
        assert secret not in shown


@pytest.mark.parametrize("seconds", ["NaN", "-Infinity", "0"])
def test_an_expires_in_of_nan_or_a_negative_infinity_is_refused(
    server: str, tmp_path: Path, seconds: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        LOGIN_FIXED,
        "/users/login-odd",
        (200, b'{"user":{"token":"jwt-odd-1","e":' + seconds.encode() + b"}}"),
    )
    file = write_login(tmp_path, request="POST /users/login-odd", expires_in="/user/e")
    assert "no positive number" in refused([f"login={file}"], server)


def test_an_expires_in_of_infinity_is_capped_like_a_huge_lifetime(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(
        LOGIN_FIXED, "/users/login-odd", (200, b'{"user":{"token":"jwt-odd-1","e":Infinity}}')
    )
    now = [0.0]
    monkeypatch.setattr("hermetic.execute.auth.time", SimpleNamespace(monotonic=lambda: now[0]))
    file = write_login(tmp_path, request="POST /users/login-odd", expires_in="/user/e")
    auth = resolve([f"login={file}"], server)
    now[0] += 9_000_000
    auth.ensure()
    assert len(LOGIN_CALLS) == 1
    now[0] += 1_000_000
    auth.ensure()
    assert len(LOGIN_CALLS) == 2


def test_the_header_reaches_every_test_request(server: str, tmp_path: Path) -> None:
    auth = log_in(tmp_path, server)
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(WHOAMI)
    assert [r.status for r in execute_suite(suite, server, auth=auth)] == ["passed"]


def run_args(server: str, tmp_path: Path, *extra: str) -> list[str]:
    suite = tmp_path / "suite"
    suite.mkdir(exist_ok=True)
    (suite / "test_api.py").write_text(WHOAMI)
    spec = write_spec(tmp_path, {"pw": password()})
    return [
        "run", str(suite), "--target", server, "--service", "svc", "--spec", str(spec),
        "--history-dir", str(tmp_path / "h"), "--report-dir", str(tmp_path / "reports"), *extra,
    ]  # fmt: skip


def test_a_run_records_the_variable_names_and_never_a_value(server: str, tmp_path: Path) -> None:
    args = run_args(
        server, tmp_path, "--auth", f"login={write_login(tmp_path)}", "--report", "markdown"
    )
    result = runner.invoke(app, args, env=ENV)
    assert result.exit_code == 0, result.output
    (summary,) = FileRunStore(tmp_path / "h").list()
    record = FileRunStore(tmp_path / "h").get(summary.service, summary.run_id)
    assert record.auth == [AuthUse(scheme="login", variables=["CONDUIT_USER", "CONDUIT_PASS"])]
    kept = "".join(p.read_text() for p in (tmp_path / "h").rglob("*.json"))
    kept += result.output + render_markdown(record)
    for secret in ("jwt-", GOOD_PASSWORD, GOOD_USER, "login.json"):
        assert secret not in kept


def test_a_refused_login_exits_2_before_any_test(server: str, tmp_path: Path) -> None:
    args = run_args(server, tmp_path, "--auth", f"login={write_login(tmp_path)}")
    result = runner.invoke(app, args, env={**ENV, "CONDUIT_PASS": MARKER})
    assert result.exit_code == 2
    assert "the login was refused with status 422" in result.output
    assert MARKER not in result.output and not any((tmp_path / "h").rglob("*.json"))


def test_an_identity_login_run_records_each_use_with_its_identity(
    server: str, tmp_path: Path
) -> None:
    file = write_login(tmp_path)
    args = run_args(
        server, tmp_path, "--auth", f"login={file}", "--identity", f"second=login={file}"
    )
    result = runner.invoke(app, args, env=ENV)
    assert result.exit_code == 0, result.output
    (summary,) = FileRunStore(tmp_path / "h").list()
    record = FileRunStore(tmp_path / "h").get(summary.service, summary.run_id)
    assert [(u.scheme, u.identity) for u in record.auth] == [("login", None), ("login", "second")]


def test_login_file_requests_are_what_the_login_sends_and_refuse_what_the_run_refuses(
    tmp_path: Path,
) -> None:
    good = tmp_path / "login.json"
    good.write_text(json.dumps(DEFAULT), encoding="utf-8")
    assert login_file_requests(str(good)) == (("POST", "/users/login"),)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({**DEFAULT, "request": "GET /users/login"}), encoding="utf-8")
    with pytest.raises(AuthError, match="not POST"):
        login_file_requests(str(bad))
