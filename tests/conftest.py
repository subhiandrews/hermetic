"""Shared fixtures."""

from __future__ import annotations

import base64
import gzip
import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest

from tests.fake_admin import FakeAdmin

GOOD_USER, GOOD_PASSWORD = "good-user", "good-pass-1"
GOOD_CLIENT, GOOD_SECRET = "client-id-1", "client-secret-1"
ADMIN_USER = "admin-user"  # on /token-scoped only: logs in with GOOD_PASSWORD, holds more scopes
SCOPED_PATH = "/token-scoped"  # a token endpoint whose reply says which scopes it granted
TOKEN_CALLS: list[dict[str, Any]] = []  # what each request to a token endpoint carried
TOKEN_STATE = {"issued": 0}  # how many tokens the endpoint has given this test
TOKEN_LIFETIMES = {"/token": 3600, "/token-short": 10}  # seconds; others give none
TOKEN_FIXED: dict[str, tuple[int, bytes]] = {
    "/token-refused": (400, b'{"detail": "bad"}'),
    "/token-weird-error": (400, b'{"error": "<script>"}'),
    "/token-boom": (500, b"oops"),
    "/token-not-json": (200, b"nope"),
    "/token-not-object": (200, b"[1]"),
    "/token-no-token": (200, b'{"token_type": "bearer"}'),
    "/token-bad-type": (200, b'{"access_token": "tok-9999-abcd", "token_type": "mac"}'),
    "/token-bad-token": (200, b'{"access_token": "has space", "token_type": "bearer"}'),
    "/token-short-token": (200, b'{"access_token": "abc", "token_type": "bearer"}'),
    "/token-huge": (200, b" " * (70 * 1024)),
    "/token-deep": (200, b"[" * 60_000),
}


LOGIN_CALLS: list[dict[str, Any]] = []  # what each request to a login endpoint carried
LOGIN_LIFETIMES = {"/users/login": 3600, "/users/login-short": 10}  # seconds; others give none
LOGIN_FIXED: dict[str, tuple[int, bytes]] = {
    "/users/login-refused": (422, b'{"errors": {"email or password": ["is invalid"]}, "x": "y"}'),
    "/users/login-created": (201, b'{"user": {"token": "jwt-created-1"}}'),
    "/users/login-text": (200, b"welcome"),
    "/users/login-no-token": (200, b'{"user": {"name": "u"}}'),
    "/users/login-empty-token": (200, b'{"user": {"token": ""}}'),
    "/users/login-number-token": (200, b'{"user": {"token": 12345678}}'),
    "/users/login-bad-token": (200, b'{"user": {"token": "has space"}}'),
    "/users/login-short-token": (200, b'{"user": {"token": "abc"}}'),
    "/users/login-bad-expiry": (200, b'{"user": {"token": "jwt-9999-abcd", "expires_in": "soon"}}'),
    "/users/login-list": (200, b'[{"token": "jwt-list-1"}]'),
    "/users/login-huge": (200, b" " * (70 * 1024)),
    "/users/login-deep": (200, b"[" * 60_000),
}


class _Handler(BaseHTTPRequestHandler):
    def _reply(self, status: int, payload: object) -> None:
        body = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        if self.path == "/boom":
            self._reply(500, {"error": "boom", "token": "server-secret"})
        elif self.path == "/chunked":
            self.send_response(200)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            self.wfile.write(b"5\r\nhello\r\n0\r\n\r\n")
        elif urlsplit(self.path).path == "/whoami":  # what the request carried, for auth tests
            self._reply(
                200,
                {
                    "authorization": self.headers.get("Authorization"),
                    "custom": self.headers.get("X-Custom-Key"),
                    "query": urlsplit(self.path).query,
                },
            )
        elif self.path == "/headers":  # every header the request carried, by name as sent
            self._reply(200, dict(self.headers.items()))
        elif self.path == "/echo-auth":
            self._reply(401, {"detail": f"bad credential {self.headers.get('Authorization')}"})
        elif self.path == "/echo-header":
            body = b"{}"
            self.send_response(200)
            auth_header = self.headers.get("Authorization", "")
            safe_auth_header = auth_header.replace("\r", "").replace("\n", "")
            self.send_header("X-Debug", safe_auth_header)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header(
                "Location", "http://u:LOCPASS99@elsewhere.invalid/cb?access_token=LOCTOK99"
            )
            self.send_header("Refresh", "0; url=http://elsewhere.invalid/r?token=REFTOK99")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/bad-location":
            self.send_response(302)
            self.send_header("Location", "http://[bad")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/cookie":
            self.send_response(200)
            self.send_header("Set-Cookie", "session=COOKIEVAL99; Path=/; HttpOnly")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/gzip":
            body = gzip.compress(b'{"big": "' + b"a" * 5000 + b'"}')
            self.send_response(200)
            self.send_header("Content-Encoding", "gzip")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/deep":
            body = b"[" * 3000 + b"]" * 3000
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/empty":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/drop":  # what a crash looks like: the connection closes, unanswered
            self.close_connection = True
        elif self.path == "/slow":
            time.sleep(1)
            try:
                self._reply(200, {"ok": True})
            except (BrokenPipeError, ConnectionResetError):
                # The test that asked for this route gave up first (that is what it tests), so
                # nobody is left to read the answer. Without this the server thread prints a
                # traceback into the log of every run that passes through here.
                self.close_connection = True
        else:
            self._reply(200, {"ok": True})

    def _raw(self, status: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _token(self, path: str) -> None:
        """An OAuth2 token endpoint: `/token` and its variants, each a way a real one answers."""
        length = int(self.headers.get("Content-Length", "0"))
        form = {k: v[0] for k, v in parse_qs(self.rfile.read(length).decode()).items()}
        authorization = self.headers.get("Authorization")
        TOKEN_CALLS.append({"path": path, "form": form, "authorization": authorization})
        if path == "/token-redirect":
            self._raw(302, b"", {"Location": "http://elsewhere.invalid/token"})
        elif path == "/token-gzip":  # a reply that ignores `Accept-Encoding: identity`
            self._raw(200, gzip.compress(b"{}"), {"Content-Encoding": "gzip"})
        elif path in TOKEN_FIXED:
            self._raw(*TOKEN_FIXED[path])
        elif form.get("grant_type") == "password":
            users = {GOOD_USER, ADMIN_USER} if path == SCOPED_PATH else {GOOD_USER}
            granted = form.get("username") in users and form.get("password") == GOOD_PASSWORD
            self._granted(path, granted, 400, form.get("username"))
        else:
            basic = base64.b64encode(f"{GOOD_CLIENT}:{GOOD_SECRET}".encode()).decode()
            self._granted(path, authorization == f"Basic {basic}", 401)

    def _granted(self, path: str, granted: bool, refusal: int, user: str | None = None) -> None:
        if not granted:
            self._reply(refusal, {"error": "invalid_grant"})
            return
        TOKEN_STATE["issued"] += 1
        reply: dict[str, Any] = {
            "access_token": f"tok-{TOKEN_STATE['issued']:04d}-abcd",
            "token_type": "Bearer",
        }
        if path in TOKEN_LIFETIMES:
            reply["expires_in"] = TOKEN_LIFETIMES[path]
        if path == SCOPED_PATH:
            reply["scope"] = "read write" if user == ADMIN_USER else "read"
        self._reply(200, reply)

    def _login(self, path: str) -> None:
        """A service's own login endpoint: JSON in, `{"user": {"token": ...}}` out."""
        length = int(self.headers.get("Content-Length", "0"))
        sent = json.loads(self.rfile.read(length) or b"null")
        LOGIN_CALLS.append(
            {
                "path": self.path,
                "body": sent,
                "content_type": self.headers.get("Content-Type"),
                "encoding": self.headers.get("Accept-Encoding"),
            }
        )
        user = sent.get("user", {}) if isinstance(sent, dict) else {}
        if path == "/users/login-redirect":
            self._raw(302, b"", {"Location": "http://elsewhere.invalid/login"})
        elif path in LOGIN_FIXED:
            self._raw(*LOGIN_FIXED[path])
        elif user.get("email") != GOOD_USER or user.get("password") != GOOD_PASSWORD:
            self._reply(422, {"errors": {"email or password": ["is invalid"]}})
        else:
            TOKEN_STATE["issued"] += 1
            reply: dict[str, Any] = {"token": f"jwt-{TOKEN_STATE['issued']:04d}-abcd"}
            if path in LOGIN_LIFETIMES:
                reply["expires_in"] = LOGIN_LIFETIMES[path]
            self._reply(200, {"user": reply})

    def do_POST(self) -> None:
        path = urlsplit(self.path).path
        if path.startswith("/token"):
            self._token(path)
            return
        if path.removeprefix("/api").startswith("/users/login"):
            self._login(path.removeprefix("/api"))
            return
        length = int(self.headers.get("Content-Length", "0"))
        self._reply(201, {"received": json.loads(self.rfile.read(length) or b"null")})

    def log_message(self, format: str, *args: object) -> None:  # silence request logging
        pass


@pytest.fixture
def mock_admin() -> Iterator[FakeAdmin]:
    """A fake WireMock admin API; its `url` is what a test passes as a mock."""
    admin = FakeAdmin()
    admin.start()
    try:
        yield admin
    finally:
        admin.stop()


@pytest.fixture
def idp(server: str) -> Iterator[str]:
    """A second fake service on another port: another origin, such as an identity provider.

    It answers like `server` and shares its token state, so it needs `server` first.
    """
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()


@pytest.fixture
def server() -> Iterator[str]:
    """A tiny local HTTP service; yields its base URL."""
    TOKEN_CALLS.clear()
    LOGIN_CALLS.clear()
    TOKEN_STATE["issued"] = 0
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()
