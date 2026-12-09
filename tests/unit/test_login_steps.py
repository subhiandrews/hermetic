"""Logins of several requests: a CSRF cookie or crumb is fetched first, and the login uses it."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs, quote_plus

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.execute.auth import Auth, AuthError, login_file_requests, resolve_auth
from hermetic.history import FileRunStore

runner = CliRunner()
USER, PASS = "u1@example.com", "hunter2-pass-1234"
ENV = {"APP_USER": USER, "APP_PASS": PASS}


class _Service(BaseHTTPRequestHandler):
    seen: ClassVar[list[tuple[str, str, str, str]]] = []  # method, path, cookie header, body
    issued: ClassVar[int] = 0
    csrf_says: ClassVar[str] = ""  # what the CSRF cookie holds; empty means a fresh token
    crumb_says: ClassVar[str] = ""  # what the crumb is; empty means a fresh one

    def _reply(self, status: int, body: bytes = b"", cookies: tuple[str, ...] = ()) -> None:
        self.send_response(status)
        for cookie in cookies:
            self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        _Service.seen.append(("GET", self.path, self.headers.get("Cookie", ""), ""))
        _Service.issued += 1
        n = _Service.issued
        if self.path == "/admin/login/":
            token = _Service.csrf_says or f"csrf-{n}-abcdef"
            self._reply(200, b"<html></html>", (f"csrftoken={token}; Path=/",))
        elif self.path == "/crumb":
            crumb = _Service.crumb_says or f"crumb-{n}-abcdef"
            self._reply(200, json.dumps({"crumb": crumb}).encode())
        else:
            self._reply(404)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        _Service.seen.append(("POST", self.path, self.headers.get("Cookie", ""), raw))
        _Service.issued += 1
        n = _Service.issued
        if self.path == "/admin/login/":  # Django-like: the cookie, the header and the field agree
            cookie = SimpleCookie(self.headers.get("Cookie", ""))
            token = cookie["csrftoken"].value if "csrftoken" in cookie else None
            form = parse_qs(raw)
            agree = [self.headers.get("X-CSRFToken")] == form.get("csrfmiddlewaretoken") == [token]
            if not agree or form.get("password") != [PASS]:
                self._reply(403)
                return
            self._reply(302, cookies=(f"sessionid=sess-{n}-abcdef; Path=/",))
        elif self.path == "/crumb-login":  # Jenkins-like: a crumb in a header and in the body
            body = json.loads(raw)
            if body.get("crumb") != self.headers.get("X-Crumb") or not body.get("crumb"):
                self._reply(403)
                return
            reply = {"session": {"token": f"tok-{n}-abcdef", "lifetime": 1}}
            self._reply(200, json.dumps(reply).encode())
        else:
            self._reply(404)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def service() -> Iterator[str]:
    _Service.seen, _Service.issued, _Service.csrf_says, _Service.crumb_says = [], 0, "", ""
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


DJANGO: dict[str, Any] = {
    "steps": [
        {"request": "GET /admin/login/", "capture": {"csrf": "cookie:csrftoken"}},
        {
            "request": "POST /admin/login/",
            "format": "form",
            "ok": [302],
            "headers": ["X-CSRFToken: {csrf}"],
            "body": {
                "username": "${APP_USER}",
                "password": "${APP_PASS}",
                "csrfmiddlewaretoken": "{csrf}",
            },
            "capture": {"sid": "cookie:sessionid"},
        },
    ],
    "headers": ["Cookie: sessionid={sid}; csrftoken={csrf}", "X-CSRFToken: {csrf}"],
}
CRUMB: dict[str, Any] = {
    "steps": [
        {"request": "GET /crumb", "capture": {"crumb": "/crumb"}},
        {
            "request": "POST /crumb-login",
            "headers": ["X-Crumb: {crumb}"],
            "body": {"user": "${APP_USER}", "crumb": "{crumb}", "list": ["{crumb}", 1], "n": 2},
            "capture": {"tok": "/session/token"},
        },
    ],
    "headers": ["Authorization: Bearer {tok}"],
    "expires_in": "/session/lifetime",  # 1 second: under the refresh margin
}


def write(tmp_path: Path, base: dict[str, Any], **changes: Any) -> str:
    data = {**base, **changes}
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


def refused(tmp_path: Path, base: dict[str, Any], target: str, **changes: Any) -> str:
    with pytest.raises(AuthError) as caught:
        resolve([f"login={write(tmp_path, base, **changes)}"], target)
    return str(caught.value)


# --- the login ---------------------------------------------------------------------------------


def test_the_cookie_of_one_step_is_sent_by_the_next_and_a_capture_goes_into_its_body(
    service: str, tmp_path: Path
) -> None:
    auth = resolve([f"login={write(tmp_path, DJANGO)}"], service)
    (get, post) = _Service.seen
    assert (get[0], get[1]) == ("GET", "/admin/login/")
    assert post[2] == "csrftoken=csrf-1-abcdef"  # the client carried it, the file did not say to
    assert parse_qs(post[3])["csrfmiddlewaretoken"] == ["csrf-1-abcdef"]
    assert auth.request_headers() == {
        "Cookie": "sessionid=sess-2-abcdef; csrftoken=csrf-1-abcdef",
        "X-CSRFToken": "csrf-1-abcdef",
    }
    assert {"csrf-1-abcdef", "sess-2-abcdef", PASS} <= auth.all_secrets()
    (use,) = auth.recorded_uses()
    assert (use.scheme, use.variables) == ("login", ["APP_USER", "APP_PASS"])


def test_a_json_login_uses_a_value_an_earlier_reply_gave_and_is_fetched_again(
    service: str, tmp_path: Path
) -> None:
    auth = resolve([f"login={write(tmp_path, CRUMB)}"], service)
    (_, post) = _Service.seen
    assert json.loads(post[3]) == {
        "user": USER,
        "crumb": "crumb-1-abcdef",
        "list": ["crumb-1-abcdef", 1],
        "n": 2,
    }
    assert auth.request_headers() == {"Authorization": "Bearer tok-2-abcdef"}
    auth.ensure()  # a lifetime under the margin: the whole login runs again
    assert auth.request_headers() == {"Authorization": "Bearer tok-4-abcdef"}
    hidden = auth.all_secrets()
    assert {"crumb-1-abcdef", "crumb-3-abcdef", "tok-2-abcdef", "tok-4-abcdef"} <= hidden


def test_a_captured_value_is_masked_as_a_form_or_json_would_spell_it(
    service: str, tmp_path: Path
) -> None:
    # A header may hold a quote, a backslash, + / and =: JSON escapes the first two and a form
    # encodes the rest, so each spelling of the value is a different string to mask.
    crumb = 'ab"cd\\ef+gh/ij=kl-1234'
    _Service.crumb_says = crumb
    auth = resolve([f"login={write(tmp_path, CRUMB)}"], service)
    hidden = auth.all_secrets()
    assert crumb in hidden
    assert json.dumps(crumb)[1:-1] in hidden and json.dumps(crumb)[1:-1] != crumb
    assert quote_plus(crumb) in hidden and quote_plus(crumb) != crumb


def test_a_variable_that_changes_during_the_run_is_masked_at_the_next_login(
    service: str, tmp_path: Path
) -> None:
    env = dict(ENV)
    auth = resolve([f"login={write(tmp_path, CRUMB)}"], service, environ=env)
    env["APP_USER"] = "second-user@example.com"  # the next login reads it again
    auth.ensure()
    assert json.loads(_Service.seen[-1][3])["user"] == "second-user@example.com"
    assert {USER, "second-user@example.com"} <= auth.all_secrets()


def test_a_value_a_reply_gave_is_never_read_as_a_variable_and_a_variable_never_as_a_name(
    service: str, tmp_path: Path
) -> None:
    _Service.csrf_says = "${APP_USER}-zz"  # a reply that tries to have the run read a variable
    # the password holds a {name}: it is sent as it is, not as the captured value
    weird = {**ENV, "APP_PASS": "pw-{csrf}-9999"}
    with pytest.raises(AuthError, match=r"refused with status 403 \(step 2 of 2\)"):
        resolve([f"login={write(tmp_path, DJANGO)}"], service, environ=weird)
    post = _Service.seen[1]
    assert parse_qs(post[3])["csrfmiddlewaretoken"] == ["${APP_USER}-zz"]
    assert parse_qs(post[3])["password"] == ["pw-{csrf}-9999"]


def test_a_step_that_is_refused_is_named(service: str, tmp_path: Path) -> None:
    first = refused(
        tmp_path,
        DJANGO,
        service,
        steps=[{**DJANGO["steps"][0], "request": "GET /nope"}, DJANGO["steps"][1]],
    )
    assert "refused with status 404 (step 1 of 2)" in first
    strict = {**DJANGO["steps"][1], "ok": [200]}  # the service answers 302
    second = refused(tmp_path, DJANGO, service, steps=[DJANGO["steps"][0], strict])
    assert "refused with status 302 (step 2 of 2)" in second


def test_a_tool_is_told_every_request_of_the_login_and_its_method(tmp_path: Path) -> None:
    assert login_file_requests(write(tmp_path, DJANGO)) == (
        ("GET", "/admin/login/"),
        ("POST", "/admin/login/"),
    )
    assert login_file_requests(write(tmp_path, CRUMB)) == (
        ("GET", "/crumb"),
        ("POST", "/crumb-login"),
    )


# --- the file ----------------------------------------------------------------------------------

GET = {"request": "GET /a", "capture": {"c": "cookie:x"}}
POST = {"request": "POST /b", "headers": ["X: {c}"]}


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"headers": None}, "has no 'headers'"),
        ({"request": "POST /x"}, "a key it does not know"),
        ({"expires_in": 5}, "are strings"),
        ({"expires_in": "no pointer"}, "are JSON pointers"),
        ({"steps": "GET /a"}, "steps are a list of 1 to 5"),
        ({"steps": []}, "steps are a list of 1 to 5"),
        ({"steps": [GET] * 6}, "steps are a list of 1 to 5"),
        ({"steps": ["GET /a"]}, "steps are a list of 1 to 5"),
        ({"steps": [{**GET, "extra": 1}, POST]}, "a key it does not know"),
        ({"steps": [{"capture": {}}]}, "has no 'request'"),
        ({"steps": [{"request": 5}]}, "are strings"),
        ({"steps": [{"request": "GET /a", "format": 5}]}, "are strings"),
        ({"steps": [{"request": "PUT /a"}]}, "is not GET or POST and a path"),
        ({"steps": [{"request": "POST //evil.test/a"}]}, "is not GET or POST and a path"),
        ({"steps": [{"request": "POST /a", "format": "xml"}]}, "format is json or form"),
        ({"steps": [{"request": "GET /a", "body": {}}]}, "GET step has no body or format"),
        ({"steps": [{"request": "GET /a", "format": "form"}]}, "GET step has no body or format"),
        ({"steps": [{"request": "POST /a", "format": "form", "body": [1]}]}, "flat object"),
        ({"steps": [{"request": "POST /a", "body": {"password": "literal"}}]}, "literal value"),
        ({"steps": [{"request": "POST /a", "body": {"a": "${no name}"}}]}, "does not name"),
        ({"steps": [{"request": "POST /a", "body": {"a": "{c}"}}]}, "no earlier step captured"),
        ({"steps": [{"request": "POST /a", "body": {"{c}": 1}}]}, "no earlier step captured"),
        ({"steps": [{"request": "POST /a", "body": {"a": ["{c}"]}}]}, "no earlier step captured"),
        ({"steps": [{**GET, "headers": ["X: {c}"]}, POST]}, "that is not captured"),
        ({"steps": [GET, {**POST, "headers": ["X-Api-Key: lit"]}]}, "holds no {name}"),
        ({"steps": [{"request": "GET /a", "capture": []}]}, "capture is an object of up to 10"),
        ({"steps": [{"request": "GET /a", "capture": {"1x": "cookie:a"}}]}, "up to 10 names"),
        ({"steps": [{"request": "GET /a", "capture": {"a": 1}}]}, "up to 10 names"),
        ({"steps": [{"request": "GET /a", "capture": {"a": "cookie:"}}]}, "are JSON pointers"),
        ({"steps": [GET, {**POST, "capture": {"c": "cookie:y"}}]}, "captures a name twice"),
        ({"steps": [{"request": "GET /a", "ok": [500]}]}, "ok is a list"),
        (
            {"steps": [{"request": "GET /a", "capture": {"c": "cookie:x", "d": "cookie:y"}}]},
            "captures a value that nothing uses",
        ),
        (
            {"steps": [{"request": "GET /a"}], "headers": ["X-Requested-With: XMLHttpRequest"]},
            "captures nothing",
        ),
        ({"headers": ["Authorization: {nobody}"]}, "that is not captured"),
        ({"headers": []}, "headers are a list of 1 to 10"),
    ],
)
def test_a_steps_file_that_is_wrong_is_refused_before_any_request(
    service: str, tmp_path: Path, changes: dict[str, Any], said: str
) -> None:
    base: dict[str, Any] = {"steps": [GET, POST], "headers": ["Authorization: Bearer {c}"]}
    assert said in refused(tmp_path, base, service, **changes)
    assert _Service.seen == []


def test_a_capture_may_be_used_by_the_final_headers_alone(service: str, tmp_path: Path) -> None:
    only_final = {
        "steps": [{"request": "GET /crumb", "capture": {"c": "/crumb"}}],
        "headers": ["X-Crumb: {c}"],
    }
    auth = resolve([f"login={write(tmp_path, only_final)}"], service)
    assert auth.request_headers() == {"X-Crumb": "crumb-1-abcdef"}


# --- in a run ----------------------------------------------------------------------------------


def test_a_run_logs_in_in_steps_and_keeps_every_value_out_of_the_record(
    service: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_a.py").write_text(
        "def test_a(hermetic_client):\n"
        "    assert hermetic_client.get('/nowhere').status_code == 200\n"
    )
    args = ["run", str(suite), "--target", service, "--service", "svc", "--no-canary"]
    args += ["--auth", f"login={write(tmp_path, DJANGO)}", "--history-dir", str(tmp_path / "h")]
    result = runner.invoke(app, [*args, "--no-service-checks"])
    assert result.exit_code == 1, result.output  # the test fails on purpose: its exchange is kept
    store = FileRunStore(tmp_path / "h")
    kept = store.get("svc", store.list()[0].run_id).model_dump_json() + result.output
    for secret in ("csrf-1-abcdef", "sess-2-abcdef", PASS):
        assert secret not in kept
