"""Login files for services that log in with a form, a cookie or a header, not a JSON token."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs, quote_plus

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.execute.auth import Auth, AuthError, resolve_auth
from hermetic.history import FileRunStore

runner = CliRunner()
USER, PASS = "u1@example.com", "p@ss word&1-1234"
ENV = {"APP_USER": USER, "APP_PASS": PASS}
SESSION = "sess-abc123-9f"
CSRF = "csrf-def456-7a"


class _Service(BaseHTTPRequestHandler):
    calls: ClassVar[list[tuple[str, str, str]]] = []  # path, content type, body
    logins: ClassVar[int] = 0

    def _reply(
        self, status: int, body: bytes = b"", cookies: tuple[str, ...] = (), **h: str
    ) -> None:
        self.send_response(status)
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        for name, value in h.items():
            self.send_header(name.replace("_", "-"), value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        _Service.calls.append((self.path, self.headers.get("Content-Type", ""), raw))
        _Service.logins += 1
        n = _Service.logins
        if self.path == "/form-login":
            form = parse_qs(raw)
            if form.get("user") != [USER] or form.get("password") != [PASS]:
                self._reply(401)
                return
            cookies = (
                f"sessionid={SESSION}{n}; Path=/; HttpOnly; Secure",
                f"csrftoken={CSRF}{n}; Path=/",
            )
            self._reply(302, cookies=cookies, Location="/home")
        elif self.path == "/json-cookie":
            body = json.dumps({"expires_in": 1, "user": {"token": f"tok-{n}-abcdef"}}).encode()
            self._reply(200, body, (f"sessionid={SESSION}{n}; Max-Age=3600",))
        elif self.path == "/header-login":
            self._reply(204, X_Auth_Token=f"hdr-token-{n}-ab")
        elif self.path == "/cookies":  # old and deleted cookies come before the live one
            old = ("a=old-value-1", "a=; Max-Age=0", f"a=live-value-{n}", "b=one-two")
            self._reply(200, b"{}", old)
        elif self.path == "/space":
            self._reply(200, b"{}", ("a=has a space",))
        elif self.path == "/nothing":
            self._reply(200, b"{}")
        else:
            self._reply(404)

    def do_GET(self) -> None:
        said = {k: self.headers.get(k) for k in ("Cookie", "X-CSRFToken", "Authorization")}
        self._reply(200, json.dumps(said).encode())

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def service() -> Iterator[str]:
    _Service.calls, _Service.logins = [], 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


FORM: dict[str, Any] = {
    "request": "POST /form-login",
    "format": "form",
    "body": {"user": "${APP_USER}", "password": "${APP_PASS}"},
    "ok": [302],
    "capture": {"sid": "cookie:sessionid", "csrf": "cookie:csrftoken"},
    "headers": ["Cookie: sessionid={sid}; csrftoken={csrf}", "X-CSRFToken: {csrf}"],
}


def write(tmp_path: Path, base: dict[str, Any] | None = None, **changes: Any) -> str:
    data = {**(FORM if base is None else base), **changes}
    path = tmp_path / "login.json"
    path.write_text(json.dumps({k: v for k, v in data.items() if v is not None}))
    return str(path)


def resolve(values: list[str], target: str, **extra: Any) -> Auth:
    auth = resolve_auth(
        values,
        no_auth=False,
        model=None,
        environ=extra.pop("environ", ENV),
        target=target,
        timeout=5.0,
        **extra,
    )
    assert auth is not None
    return auth


def refused(tmp_path: Path, target: str = "http://127.0.0.1:9", **changes: Any) -> str:
    with pytest.raises(AuthError) as caught:
        resolve([f"login={write(tmp_path, **changes)}"], target)
    return str(caught.value)


# --- a form login that sets cookies ------------------------------------------------------------


def test_a_form_login_that_sets_cookies_sends_them_and_a_csrf_header(
    service: str, tmp_path: Path
) -> None:
    auth = resolve([f"login={write(tmp_path)}"], service)
    (path, kind, raw) = _Service.calls[0]
    assert path == "/form-login" and kind == "application/x-www-form-urlencoded"
    assert parse_qs(raw) == {"user": [USER], "password": [PASS]}
    assert auth.request_headers() == {
        "Cookie": f"sessionid={SESSION}1; csrftoken={CSRF}1",
        "X-CSRFToken": f"{CSRF}1",
    }
    # every captured value, the headers built from them and the form-encoded password are hidden
    hidden = auth.all_secrets()
    assert {f"{SESSION}1", f"{CSRF}1", f"sessionid={SESSION}1; csrftoken={CSRF}1"} <= hidden
    assert {PASS, quote_plus(PASS), USER} <= hidden
    (use,) = auth.recorded_uses()
    assert (use.scheme, use.variables) == ("login", ["APP_USER", "APP_PASS"])


def test_a_status_the_file_does_not_list_is_a_refusal(service: str, tmp_path: Path) -> None:
    assert "refused with status 302" in refused(tmp_path, service, ok=None)
    assert "refused with status 302" in refused(tmp_path, service, ok=[200, 204])
    resolve([f"login={write(tmp_path, ok=[200, 302])}"], service)  # listed with another one


def test_a_wrong_password_in_a_form_is_a_refusal_that_quotes_nothing(
    service: str, tmp_path: Path
) -> None:
    text = refused(tmp_path, service, body={"user": "${APP_USER}", "password": "${APP_USER}"})
    assert text == "the login was refused with status 401"


def test_the_last_cookie_of_a_name_wins_and_its_attributes_are_ignored(
    service: str, tmp_path: Path
) -> None:
    login: dict[str, Any] = {
        "request": "POST /cookies",
        "body": {},
        "capture": {"x": "cookie:a", "y": "cookie:b"},
        "headers": ["Cookie: a={x}; b={y}"],
    }
    auth = resolve([f"login={write(tmp_path, login)}"], service)
    assert auth.request_headers() == {"Cookie": "a=live-value-1; b=one-two"}


# --- a header or a JSON pointer beside a cookie -------------------------------------------------


def test_a_token_in_a_reply_header_needs_no_json_body(service: str, tmp_path: Path) -> None:
    login: dict[str, Any] = {
        "request": "POST /header-login",
        "body": {},
        "capture": {"t": "header:X-Auth-Token"},
        "headers": ["Authorization: Bearer {t}"],
    }
    auth = resolve([f"login={write(tmp_path, login)}"], service)
    assert auth.request_headers() == {"Authorization": "Bearer hdr-token-1-ab"}
    # a lifetime points into the body, which here is not JSON
    with pytest.raises(AuthError, match="reply is not JSON"):
        resolve([f"login={write(tmp_path, login, expires_in='/expires_in')}"], service)


def test_pointers_cookies_and_a_lifetime_may_be_mixed_and_a_token_is_fetched_again(
    service: str, tmp_path: Path
) -> None:
    login: dict[str, Any] = {
        "request": "POST /json-cookie",
        "body": {},
        "capture": {"t": "/user/token", "sid": "cookie:sessionid"},
        "headers": ["Authorization: Bearer {t}", "Cookie: sessionid={sid}"],
        "expires_in": "/expires_in",  # 1 second: under the refresh margin, so every call logs in
    }
    auth = resolve([f"login={write(tmp_path, login)}"], service)
    assert auth.request_headers() == {
        "Authorization": "Bearer tok-1-abcdef",
        "Cookie": f"sessionid={SESSION}1",
    }
    auth.ensure()
    assert auth.request_headers()["Authorization"] == "Bearer tok-2-abcdef"
    assert {f"{SESSION}1", f"{SESSION}2", "tok-1-abcdef", "tok-2-abcdef"} <= auth.all_secrets()


def test_a_value_the_reply_does_not_give_or_cannot_be_sent_is_refused_by_name(
    service: str, tmp_path: Path
) -> None:
    def one(path: str, source: str) -> str:
        return refused(
            tmp_path,
            service,
            request=path,
            body={},
            capture={"v": source},
            headers=["X-V: {v}"],
            format=None,
            ok=None,
        )

    assert "no non-empty value for v" in one("POST /nothing", "cookie:a")
    assert "no non-empty value for v" in one("POST /nothing", "header:X-Missing")
    assert "no non-empty string at the v pointer" in one("POST /nothing", "/token")
    assert "v cannot be sent in a header" in one("POST /space", "cookie:a")


# --- the file ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"token": "/t"}, "token and header, or capture and headers, not both"),
        ({"header": "X: {token}"}, "not both"),
        ({"headers": None}, "has no 'headers'"),
        ({"capture": None}, "has no 'capture'"),
        ({"capture": []}, "capture is an object"),
        ({"capture": {}}, "capture is an object"),
        ({"capture": {"1bad": "cookie:a"}}, "capture is an object"),
        ({"capture": {"sid": 5}}, "capture is an object"),
        ({"headers": "Cookie: x"}, "headers are a list"),
        ({"headers": []}, "headers are a list"),
        ({"headers": [5]}, "headers are a list"),
        ({"headers": ["Cookie: {sid}; {csrf}", "Cookie: {csrf}"]}, "give a header twice"),
        ({"headers": ["cookie: {sid} {csrf}", "Cookie: {sid}"]}, "give a header twice"),
        ({"headers": ["X: {sid}", "Y: {nobody}"]}, "that is not captured"),
        ({"headers": ["X: {sid}"]}, "captures a value that no header uses"),
        ({"headers": ["X-Api-Key: a-literal", "C: {sid}{csrf}"]}, "holds no {name}"),
        ({"headers": ["Authorization: Bearer abc", "C: {sid}{csrf}"]}, "holds no {name}"),
        ({"headers": ["cookie: a=b", "C: {sid}{csrf}"]}, "holds no {name}"),
        ({"body": {"a": "\ud800"}}, "form body cannot be sent as text"),
        ({"body": {"\ud800": "x"}}, "form body cannot be sent as text"),
        ({"headers": ["Host: {sid}{csrf}"]}, "does not start with a header name"),
        ({"headers": ["no colon"]}, "does not start with a header name"),
        ({"headers": ["X: {sid}{csrf}é"]}, "printable ASCII on one line"),
        ({"format": "xml"}, "format is json or form"),
        ({"format": 3}, "are strings"),
        ({"body": {"a": {"b": 1}}}, "flat object of strings and numbers"),
        ({"body": {"a": True}}, "flat object of strings and numbers"),
        ({"body": ["a"]}, "flat object of strings and numbers"),
        ({"ok": 302}, "ok is a list"),
        ({"ok": [199]}, "ok is a list"),
        ({"ok": [400]}, "ok is a list"),
        ({"ok": [True]}, "ok is a list"),
        ({"ok": list(range(200, 212))}, "ok is a list"),
        ({"capture": {"sid": "cookie:", "csrf": "cookie:csrftoken"}}, "are JSON pointers"),
        ({"capture": {"sid": "cookie:bad;name", "csrf": "cookie:c"}}, "are JSON pointers"),
        ({"capture": {"sid": "header:Bad Name", "csrf": "cookie:c"}}, "are JSON pointers"),
        ({"capture": {"sid": "header:", "csrf": "cookie:c"}}, "are JSON pointers"),
        ({"capture": {"sid": "token", "csrf": "cookie:c"}}, "are JSON pointers"),
        ({"expires_in": "cookie:a"}, "are JSON pointers"),
        ({"body": {"a": "${not a name}"}}, "does not name a variable"),
    ],
)
def test_a_login_file_that_is_wrong_is_refused_before_any_request(
    service: str, tmp_path: Path, changes: dict[str, Any], said: str
) -> None:
    assert said in refused(tmp_path, service, **changes)
    assert _Service.calls == []


def test_the_older_form_may_take_a_form_body_and_a_status_list(
    service: str, tmp_path: Path
) -> None:
    older: dict[str, Any] = {
        "request": "POST /form-login",
        "format": "form",
        "ok": [302],
        "body": {"user": "${APP_USER}", "password": "${APP_PASS}"},
        "token": "/token",
        "header": "Authorization: Bearer {token}",
    }
    # the reply holds no JSON token: the older form still wants one, and says so
    with pytest.raises(AuthError, match="reply is not JSON"):
        resolve([f"login={write(tmp_path, older)}"], service)


def test_a_header_of_the_older_form_keeps_any_other_braces_as_text(
    service: str, tmp_path: Path
) -> None:
    older: dict[str, Any] = {
        "request": "POST /json-cookie",
        "body": {},
        "token": "/user/token",
        "header": "Authorization: Bearer {token}/{other}",
    }
    auth = resolve([f"login={write(tmp_path, older)}"], service)
    assert auth.request_headers() == {"Authorization": "Bearer tok-1-abcdef/{other}"}


def test_a_header_that_carries_no_credential_may_be_constant(service: str, tmp_path: Path) -> None:
    headers = [*FORM["headers"], "X-Requested-With: XMLHttpRequest"]
    auth = resolve([f"login={write(tmp_path, headers=headers)}"], service)
    assert auth.request_headers()["X-Requested-With"] == "XMLHttpRequest"


def test_a_form_body_may_hold_numbers(service: str, tmp_path: Path) -> None:
    body = {"user": "${APP_USER}", "password": "${APP_PASS}", "remember": 1, "scale": 0.5}
    resolve([f"login={write(tmp_path, body=body)}"], service)
    assert parse_qs(_Service.calls[0][2])["remember"] == ["1"]
    assert parse_qs(_Service.calls[0][2])["scale"] == ["0.5"]


def test_a_fixed_credential_may_not_set_a_header_the_login_sets(
    service: str, tmp_path: Path
) -> None:
    file = f"login={write(tmp_path)}"
    with pytest.raises(AuthError, match="also given by --auth"):
        resolve([file, "header:x-csrftoken=APP_USER"], service)


# --- in a run ----------------------------------------------------------------------------------


def test_a_run_sends_the_cookies_and_keeps_every_value_out_of_the_record(
    service: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_who.py").write_text(
        "def test_who(hermetic_client):\n"
        "    body = hermetic_client.get('/whoami').json()\n"
        "    assert body['Cookie'].startswith('sessionid=') and body['X-CSRFToken']\n"
        "    assert body['Cookie'] == 'nope'  # fails, so the exchange is kept in the record\n"
    )
    args = ["run", str(suite), "--target", service, "--service", "svc", "--no-canary"]
    args += ["--auth", f"login={write(tmp_path)}", "--history-dir", str(tmp_path / "h")]
    result = runner.invoke(app, [*args, "--no-service-checks"])
    assert result.exit_code == 1, result.output
    store = FileRunStore(tmp_path / "h")
    kept = store.get("svc", store.list()[0].run_id).model_dump_json() + result.output
    assert "sessionid=" in kept  # the header's name and the cookie's name are shown
    for secret in (SESSION, CSRF, PASS, quote_plus(PASS)):
        assert secret not in kept
