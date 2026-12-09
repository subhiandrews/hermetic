"""A token that runs out is refreshed with a refresh token, and a login is the fallback."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

from hermetic.execute.auth import Auth, AuthError, login_file_requests, resolve_auth

USER = "u1@example.com"
ENV = {"APP_USER": USER}


class _Service(BaseHTTPRequestHandler):
    calls: ClassVar[list[str]] = []
    issued: ClassVar[int] = 0
    refresh_token: ClassVar[str] = ""  # the one refresh token the service accepts
    refresh_status: ClassVar[int] = 0  # forces every refresh to answer this
    rotate: ClassVar[bool] = True  # a refresh gives a new refresh token too
    lifetime: ClassVar[bool] = True  # a refresh says when the new token ends

    def _reply(self, status: int, body: dict[str, Any] | None = None) -> None:
        said = json.dumps(body or {}).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(said)))
        self.end_headers()
        self.wfile.write(said)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0)).decode()
        _Service.calls.append(self.path)
        _Service.issued += 1
        n = _Service.issued
        if self.path == "/token":
            _Service.refresh_token = f"rt-{n}-abcdef"
            tokens = {"access": f"at-{n}-abcdef", "refresh": f"rt-{n}-abcdef", "expires_in": 1}
            self._reply(200, tokens)
        elif self.path == "/refresh":
            if _Service.refresh_status:
                self._reply(_Service.refresh_status)
            elif json.loads(raw).get("refresh_token") != _Service.refresh_token:
                self._reply(401)
            else:
                reply: dict[str, Any] = {"access": f"at-{n}-abcdef"}
                if _Service.rotate:
                    _Service.refresh_token = reply["refresh"] = f"rt-{n}-abcdef"
                if _Service.lifetime:
                    reply["expires_in"] = 1
                self._reply(200, reply)
        else:
            self._reply(404)

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def service() -> Iterator[str]:
    _Service.calls, _Service.issued, _Service.refresh_token = [], 0, ""
    _Service.refresh_status, _Service.rotate, _Service.lifetime = 0, True, True
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


LOGIN: dict[str, Any] = {
    "steps": [
        {
            "request": "POST /token",
            "body": {"user": "${APP_USER}"},
            "capture": {"at": "/access", "rt": "/refresh"},
        }
    ],
    "headers": ["Authorization: Bearer {at}"],
    "expires_in": "/expires_in",  # 1 second: under the refresh margin, so every call is due
    "refresh": {
        "request": "POST /refresh",
        "body": {"refresh_token": "{rt}"},
        "capture": {"at": "/access", "rt": "/refresh"},
    },
}
REFRESH = LOGIN["refresh"]


def write(tmp_path: Path, **changes: Any) -> str:
    data = {**LOGIN, **changes}
    path = tmp_path / "login.json"
    path.write_text(json.dumps({k: v for k, v in data.items() if v is not None}))
    return str(path)


def resolve(tmp_path: Path, target: str, **changes: Any) -> Auth:
    auth = resolve_auth(
        [f"login={write(tmp_path, **changes)}"],
        no_auth=False,
        model=None,
        environ=ENV,
        target=target,
        timeout=5.0,
    )
    assert auth is not None
    return auth


# --- the refresh -------------------------------------------------------------------------------


def test_a_token_that_runs_out_is_refreshed_not_logged_in_again(
    service: str, tmp_path: Path
) -> None:
    auth = resolve(tmp_path, service)
    assert auth.request_headers() == {"Authorization": "Bearer at-1-abcdef"}
    auth.ensure()
    assert _Service.calls == ["/token", "/refresh"]
    assert auth.request_headers() == {"Authorization": "Bearer at-2-abcdef"}
    auth.ensure()  # the rotated refresh token is the one it sends now
    assert _Service.calls == ["/token", "/refresh", "/refresh"]
    assert auth.request_headers() == {"Authorization": "Bearer at-3-abcdef"}
    hidden = auth.all_secrets()
    assert {"at-1-abcdef", "at-2-abcdef", "at-3-abcdef", "rt-1-abcdef", "rt-3-abcdef"} <= hidden


def test_what_a_refresh_does_not_give_stays_as_it_was(service: str, tmp_path: Path) -> None:
    _Service.rotate = False  # the same refresh token works again
    refresh = {**REFRESH, "capture": {"at": "/access"}}
    auth = resolve(tmp_path, service, refresh=refresh)
    auth.ensure()
    auth.ensure()
    assert _Service.calls == ["/token", "/refresh", "/refresh"]
    assert auth.request_headers() == {"Authorization": "Bearer at-3-abcdef"}


# --- when it does not work ---------------------------------------------------------------------


def test_a_refresh_the_service_refuses_falls_back_to_a_login(service: str, tmp_path: Path) -> None:
    _Service.refresh_status = 401
    auth = resolve(tmp_path, service)
    auth.ensure()
    assert _Service.calls == ["/token", "/refresh", "/token"]
    assert auth.request_headers() == {"Authorization": "Bearer at-3-abcdef"}


def test_a_refresh_that_does_not_say_when_it_ends_falls_back_to_a_login(
    service: str, tmp_path: Path
) -> None:
    _Service.lifetime = False
    auth = resolve(tmp_path, service)
    auth.ensure()
    assert _Service.calls == ["/token", "/refresh", "/token"]
    # the refresh gave new tokens before it failed on the missing lifetime: they are masked too
    assert {"at-2-abcdef", "rt-2-abcdef"} <= auth.all_secrets()


def test_a_refresh_with_a_token_the_service_does_not_know_falls_back_to_a_login(
    service: str, tmp_path: Path
) -> None:
    auth = resolve(tmp_path, service)
    _Service.refresh_token = "another"  # the service forgot it
    auth.ensure()
    assert _Service.calls == ["/token", "/refresh", "/token"]


# --- the file ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("refresh", "said"),
    [
        ("POST /refresh", "refresh is an object"),
        ({**REFRESH, "extra": 1}, "a key it does not know"),
        ({**REFRESH, "capture": {}}, "refresh captures nothing"),
        ({**REFRESH, "capture": {"nope": "/x"}}, "refresh captures a name the login does not"),
        ({**REFRESH, "body": {"t": "{missing}"}}, "no earlier step captured"),
        ({**REFRESH, "headers": ["X: {missing}"]}, "that is not captured"),
        ({**REFRESH, "request": "PUT /refresh"}, "is not GET or POST"),
    ],
)
def test_a_refresh_that_is_wrong_is_refused_before_any_request(
    service: str, tmp_path: Path, refresh: Any, said: str
) -> None:
    with pytest.raises(AuthError, match=said):
        resolve(tmp_path, service, refresh=refresh)
    assert _Service.calls == []


def test_a_variable_only_the_refresh_names_stops_the_run_before_any_request(
    service: str, tmp_path: Path
) -> None:
    # It would otherwise fail when the token is due, be answered by a login, and never be said.
    refresh = {**REFRESH, "body": {"refresh_token": "{rt}", "client": "${APP_CLIENT}"}}
    with pytest.raises(AuthError, match="APP_CLIENT"):
        resolve(tmp_path, service, refresh=refresh)
    assert _Service.calls == []


def test_a_tool_is_told_the_refresh_request_too(service: str, tmp_path: Path) -> None:
    assert login_file_requests(write(tmp_path)) == (("POST", "/token"), ("POST", "/refresh"))


def test_a_refresh_with_no_lifetime_to_make_the_token_due_is_refused(
    service: str, tmp_path: Path
) -> None:
    with pytest.raises(AuthError, match="a refresh but no expires_in"):
        resolve(tmp_path, service, expires_in=None)
    assert _Service.calls == []


def test_a_capture_only_the_refresh_would_use_is_unused_without_one(
    service: str, tmp_path: Path
) -> None:
    with pytest.raises(AuthError, match="nothing uses"):
        resolve(tmp_path, service, refresh=None)  # `rt` is then used by nothing


def test_the_older_forms_take_no_refresh(service: str, tmp_path: Path) -> None:
    older = {
        "request": "POST /token",
        "body": {},
        "token": "/access",
        "header": "Authorization: Bearer {token}",
        "refresh": REFRESH,
    }
    path = tmp_path / "older.json"
    path.write_text(json.dumps(older))
    with pytest.raises(AuthError, match="a key it does not know"):
        resolve_auth(
            [f"login={path}"], no_auth=False, model=None, environ=ENV, target=service, timeout=5.0
        )
