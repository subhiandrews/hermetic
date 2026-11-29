"""Shared fixtures."""

from __future__ import annotations

import gzip
import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import pytest

from tests.fake_admin import FakeAdmin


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
        elif self.path == "/echo-auth":
            self._reply(401, {"detail": f"bad credential {self.headers.get('Authorization')}"})
        elif self.path == "/echo-header":
            body = b"{}"
            self.send_response(200)
            self.send_header("X-Debug", self.headers.get("Authorization", ""))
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
        else:
            self._reply(200, {"ok": True})

    def do_POST(self) -> None:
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
def server() -> Iterator[str]:
    """A tiny local HTTP service; yields its base URL."""
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{httpd.server_address[1]}"
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join()
