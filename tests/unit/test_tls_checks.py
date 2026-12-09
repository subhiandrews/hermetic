"""TLS checks beside the tests, against a local HTTPS server with generated certificates."""

from __future__ import annotations

import contextlib
import json
import socket
import ssl
import threading
import warnings
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import httpx
import pytest
import trustme
from typer.testing import CliRunner

from hermetic import tls_checks
from hermetic.cli import app
from hermetic.contract.record import TestResult
from hermetic.execute.causes import group_causes, label_causes
from hermetic.history import FileRunStore
from hermetic.ingest import ingest
from hermetic.report.html_sink import render_html
from hermetic.report.markdown import render_markdown
from hermetic.service_checks import ServiceChecks
from hermetic.tls_checks import check_tls

runner = CliRunner()


class _Handler(BaseHTTPRequestHandler):
    hsts: ClassVar[bool] = True
    seen: ClassVar[list[tuple[str, dict[str, str]]]] = []

    def do_GET(self) -> None:
        _Handler.seen.append((self.path, dict(self.headers)))
        self.send_response(200)
        if _Handler.hsts:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args: object) -> None:
        pass


class _Server(ThreadingHTTPServer):
    context: ssl.SSLContext

    def get_request(self) -> tuple[socket.socket, Any]:
        sock, address = super().get_request()
        # The handshake happens in the handler's thread, at its first read.
        wrapped = self.context.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        return wrapped, address

    def handle_error(self, request: object, client_address: object) -> None:
        pass  # a refused handshake is what several tests are about


Serve = Callable[..., str]


@pytest.fixture
def ca(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> trustme.CA:
    """A certificate authority that the test client is told to trust."""
    authority = trustme.CA()
    bundle = tmp_path / "ca.pem"
    authority.cert_pem.write_to_path(str(bundle))
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.lower(), raising=False)
    return authority


@pytest.fixture
def serve(ca: trustme.CA) -> Iterator[Serve]:
    _Handler.hsts, _Handler.seen = True, []
    servers: list[_Server] = []

    def start(
        *,
        names: tuple[str, ...] = ("127.0.0.1",),
        issuer: trustme.CA | None = None,
        days: float = 90,
        lowest: ssl.TLSVersion = ssl.TLSVersion.TLSv1_2,
        highest: ssl.TLSVersion = ssl.TLSVersion.MAXIMUM_SUPPORTED,
    ) -> str:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        now = datetime.now(UTC)
        (issuer or ca).issue_cert(
            *names, not_before=now - timedelta(days=100), not_after=now + timedelta(days=days)
        ).configure_cert(context)
        context.set_ciphers("ALL:@SECLEVEL=0")
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            context.minimum_version = lowest
            context.maximum_version = highest
        server = _Server(("127.0.0.1", 0), _Handler)
        server.context = context
        servers.append(server)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        return f"https://127.0.0.1:{server.server_address[1]}"

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def check(target: str, **kwargs: Any) -> dict[str, TestResult]:
    found = check_tls(target, timeout=5.0, **kwargs)
    return {r.test_id.removeprefix("service_check::tls "): r for r in found}


def statuses(found: dict[str, TestResult]) -> list[str]:
    return [found[name].status for name in ("certificate", "protocols", "hsts header")]


def run_checks(checks: ServiceChecks) -> list[TestResult]:
    checks.before()
    return checks.after([], datetime.now(UTC), {})


def test_a_sound_server_passes_with_nothing_to_say(serve: Serve) -> None:
    found = check(serve())
    assert statuses(found) == ["passed", "passed", "passed"]
    assert [w for r in found.values() for w in r.warnings] == []


@pytest.mark.parametrize(
    ("server", "said"),
    [
        ({"days": -1}, "certificate has expired"),
        ({"names": ("elsewhere.test",)}, "not valid for '127.0.0.1'"),
        ({"issuer": trustme.CA()}, "set SSL_CERT_FILE"),
    ],
)
def test_a_certificate_the_test_client_rejects_fails(
    serve: Serve, server: dict[str, Any], said: str
) -> None:
    target = serve(**server)
    found = check(target)
    assert statuses(found) == ["failed", "passed", "skipped"]
    certificate = found["certificate"]
    assert said in (certificate.message or "")
    assert certificate.curl == f"curl -sSv -o /dev/null {target}"
    assert certificate.exchanges == []
    with pytest.raises(httpx.ConnectError):  # as the message says of the tests' client
        httpx.get(target)


def test_a_certificate_that_expires_soon_only_warns(serve: Serve) -> None:
    certificate = check(serve(days=3))["certificate"]
    assert certificate.status == "passed"
    assert "expires on" in certificate.warnings[0] and "in 3 days" in certificate.warnings[0]


def test_an_expiry_in_a_form_that_is_not_read_is_not_judged(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unreadable(text: str) -> float:
        raise ValueError(text)

    monkeypatch.setattr(ssl, "cert_time_to_seconds", unreadable)
    certificate = check(serve(days=3))["certificate"]
    assert certificate.status == "passed" and certificate.warnings == []


def test_a_missing_hsts_header_only_warns(serve: Serve) -> None:
    _Handler.hsts = False
    hsts = check(serve())["hsts header"]
    assert hsts.status == "passed" and "no Strict-Transport-Security" in hsts.warnings[0]


@pytest.mark.parametrize(
    ("lowest", "highest", "said", "tried"),
    [
        (ssl.TLSVersion.TLSv1, ssl.TLSVersion.MAXIMUM_SUPPORTED, "TLS 1.0 and TLS 1.1", "1.0"),
        (ssl.TLSVersion.TLSv1_1, ssl.TLSVersion.MAXIMUM_SUPPORTED, "accepts TLS 1.1,", "1.1"),
        # A server with nothing newer: the test client cannot talk to it, and it still fails.
        (ssl.TLSVersion.TLSv1, ssl.TLSVersion.TLSv1_1, "TLS 1.0 and TLS 1.1", "1.0"),
    ],
)
def test_a_server_that_accepts_an_old_protocol_fails(
    serve: Serve, lowest: ssl.TLSVersion, highest: ssl.TLSVersion, said: str, tried: str
) -> None:
    protocols = check(serve(lowest=lowest, highest=highest))["protocols"]
    assert protocols.status == "failed", protocols.message
    assert said in (protocols.message or "")
    assert f"--tlsv{tried} --tls-max {tried}" in (protocols.curl or "")


def cannot_offer(version: ssl.TLSVersion) -> ssl.SSLContext:
    raise ValueError("unsupported")


def test_a_version_this_openssl_cannot_offer_is_not_a_pass(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tls_checks, "_old_context", cannot_offer)
    protocols = check(serve())["protocols"]
    assert protocols.status == "skipped"
    assert "TLS 1.0 could not be checked: this machine's OpenSSL" in protocols.warnings[0]


def test_an_openssl_that_will_not_start_the_handshake_is_not_a_pass(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    def disabled(version: ssl.TLSVersion) -> ssl.SSLContext:
        # Every version in range is turned off: OpenSSL says NO_PROTOCOLS_AVAILABLE.
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            context.options |= ssl.OP_NO_TLSv1_2 | ssl.OP_NO_TLSv1_3
        return context

    monkeypatch.setattr(tls_checks, "_old_context", disabled)
    protocols = check(serve())["protocols"]
    assert protocols.status == "skipped"
    assert "this machine's OpenSSL cannot offer it" in (protocols.message or "")


def test_one_version_accepted_and_another_unknown_says_both(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tls_checks._old_context

    def only_oldest(version: ssl.TLSVersion) -> ssl.SSLContext:
        return real(version) if version == ssl.TLSVersion.TLSv1 else cannot_offer(version)

    monkeypatch.setattr(tls_checks, "_old_context", only_oldest)
    protocols = check(serve(lowest=ssl.TLSVersion.TLSv1))["protocols"]
    assert protocols.status == "failed" and "TLS 1.1 could not be checked" in protocols.warnings[0]


def test_an_http_target_has_no_tls_result() -> None:
    assert check_tls("http://127.0.0.1:1", timeout=1.0) == []


def test_nothing_listening_is_not_a_pass_and_not_a_fault() -> None:
    found = check("https://[::1]:1")
    assert statuses(found) == ["skipped", "skipped", "skipped"]
    assert "[::1]:1" in (found["certificate"].message or "")


def test_a_port_that_speaks_no_tls_refuses_no_version() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        found = check(f"https://127.0.0.1:{server.server_address[1]}")
    finally:
        server.shutdown()
        server.server_close()
    assert statuses(found) == ["skipped", "skipped", "skipped"]
    assert "did not show whether it was refused" in (found["protocols"].message or "")


def test_a_handshake_with_no_answer_after_it_still_judges_the_certificate(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_Handler, "do_GET", lambda self: None)  # closes without answering
    found = check(serve(days=3))
    assert statuses(found) == ["passed", "passed", "skipped"]
    assert "expires on" in found["certificate"].warnings[0]


@contextlib.contextmanager
def proxy(*, refuses: bool = False) -> Iterator[tuple[str, list[str]]]:
    """An HTTP proxy that tunnels CONNECT, and what was asked of it."""
    asked: list[str] = []
    listener = socket.create_server(("127.0.0.1", 0))

    def pipe(source: socket.socket, sink: socket.socket) -> None:
        with contextlib.suppress(OSError):
            while data := source.recv(65536):
                sink.sendall(data)
        with contextlib.suppress(OSError):
            sink.shutdown(socket.SHUT_WR)

    def handle(client: socket.socket) -> None:
        head = client.recv(65536).decode()
        asked.append(head)
        if refuses:
            client.sendall(b"HTTP/1.1 502 No\r\nContent-Length: 0\r\n\r\n")
            client.close()
            return
        port = head.split()[1].rsplit(":", 1)[1]
        upstream = socket.create_connection(("127.0.0.1", int(port)))
        client.sendall(b"HTTP/1.1 200 OK\r\n\r\n")
        threading.Thread(target=pipe, args=(upstream, client), daemon=True).start()
        pipe(client, upstream)

    def accept() -> None:
        with contextlib.suppress(OSError):
            while True:
                client, _ = listener.accept()
                threading.Thread(target=handle, args=(client,), daemon=True).start()

    threading.Thread(target=accept, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{listener.getsockname()[1]}", asked
    finally:
        listener.close()


def test_with_no_secret_the_proxy_the_tests_take_is_taken(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = serve(lowest=ssl.TLSVersion.TLSv1)
    with proxy() as (address, asked):
        monkeypatch.setenv("HTTPS_PROXY", address)
        found = run_checks(ServiceChecks(None, target))
    assert [r.status for r in found] == ["passed", "failed", "passed"]
    assert len(asked) == 3 and all(head.startswith("CONNECT 127.0.0.1:") for head in asked)


def test_a_run_that_holds_a_secret_goes_to_no_proxy(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = serve()
    with proxy() as (address, asked):
        monkeypatch.setenv("HTTPS_PROXY", address)
        found = run_checks(ServiceChecks(None, target, secrets=lambda: {"hunter2pass"}))
    assert [r.status for r in found] == ["passed", "passed", "passed"] and asked == []


def test_a_proxy_that_opens_no_tunnel_says_nothing_of_the_target(
    serve: Serve, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = serve()
    with proxy(refuses=True) as (address, _):
        monkeypatch.setenv("HTTPS_PROXY", address)
        found = check(target)
    assert statuses(found) == ["skipped", "skipped", "skipped"]
    assert "ProxyError" in (found["certificate"].message or "")


@pytest.mark.parametrize("days", [90, -1])
def test_a_credential_in_the_target_is_neither_sent_nor_kept(serve: Serve, days: int) -> None:
    address = serve(days=days).replace("https://", "https://user:hunter2pass@")
    found = run_checks(ServiceChecks(None, f"{address}/api?token=abc123secretvalue"))
    kept = "".join(r.model_dump_json() for r in found)
    assert "hunter2pass" not in kept and "abc123secretvalue" not in kept
    assert bool(_Handler.seen) is (days > 0)  # a rejected certificate is sent no request
    assert not any("Authorization" in headers for _, headers in _Handler.seen)
    assert {path for path, _ in _Handler.seen} <= {"/api"}


def test_a_connection_that_verifies_nothing_is_sent_no_path(serve: Serve) -> None:
    target = serve(lowest=ssl.TLSVersion.TLSv1)
    check(f"{target}/hooks/hunter2passhunter2")
    # the verified request names the path; the two that judge no certificate name only "/"
    assert sorted(path for path, _ in _Handler.seen) == ["/", "/", "/hooks/hunter2passhunter2"]


def test_a_port_that_is_no_number_is_not_checked_and_not_a_crash() -> None:
    (found,) = check_tls("https://127.0.0.1:abc", timeout=1.0)
    assert found.status == "skipped" and "not a valid https address" in (found.message or "")


def test_a_secret_in_the_targets_path_is_masked(serve: Serve) -> None:
    target = f"{serve(days=-1)}/hooks/hunter2passhunter2"
    certificate = check(target, secrets={"hunter2passhunter2"})["certificate"]
    assert "hunter2passhunter2" not in certificate.model_dump_json()


def spec_file(tmp_path: Path) -> Path:
    operation = {"operationId": "a", "responses": {"200": {"description": "d"}}}
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "T", "version": "1"},
        "paths": {"/things": {"get": operation}},
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return path


def test_a_failed_check_is_the_services_fault_and_joins_no_group(
    serve: Serve, tmp_path: Path
) -> None:
    target = serve(days=-1)
    model = ingest(spec_file(tmp_path))
    labelled = label_causes(list(check(target).values()), model, target)
    assert [r.cause for r in labelled] == ["service", None, None]
    assert labelled[0].cause_status is None
    assert group_causes(labelled) == ([], 0)


@pytest.mark.parametrize(("days", "exit_code"), [(90, 0), (-1, 1)])
def test_a_run_checks_the_targets_tls(
    serve: Serve, tmp_path: Path, days: int, exit_code: int
) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_a.py").write_text(
        "def test_a(hermetic_client):\n    assert hermetic_client.get('/things').is_success\n"
    )
    args = ["run", str(suite), "--target", serve(days=days), "--service", "svc"]
    args += ["--spec", str(spec_file(tmp_path)), "--history-dir", str(tmp_path / "h")]
    result = runner.invoke(app, [*args, "--health", "/healthz", "--no-security"])
    assert result.exit_code == exit_code, result.output
    store = FileRunStore(tmp_path / "h")
    record = store.get("svc", store.list()[0].run_id)
    named = {r.test_id: r for r in record.results}
    certificate = named["service_check::tls certificate"]
    assert certificate.status == ("passed" if days > 0 else "failed")
    tests = [r for r in record.results if not r.test_id.startswith("service_check::")]
    if days > 0:
        assert [r.status for r in tests] == ["passed"]
        return
    # a rejected certificate is said once, and no test, probe or canary is sent after it
    assert tests == [] and "no test was sent" in (certificate.message or "")
    assert _Handler.seen == [] and record.canary is None  # no test, probe or canary got through
    assert not any("health" in r.test_id for r in record.results)
    assert "certificate has expired" in (certificate.message or "")
    for report in (render_markdown(record), render_html(record)):
        assert "TLS:" in report and "certificate has expired" in report


def test_with_service_checks_off_the_tests_run_whatever_the_certificate(
    serve: Serve, tmp_path: Path
) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_a.py").write_text("def test_a(hermetic_client):\n    assert True\n")
    args = ["run", str(suite), "--target", serve(days=-1), "--service", "svc"]
    args += ["--history-dir", str(tmp_path / "h"), "--no-service-checks", "--no-canary"]
    result = runner.invoke(app, [*args, "--no-security", "--no-auth"])
    assert result.exit_code == 0, result.output
    store = FileRunStore(tmp_path / "h")
    record = store.get("svc", store.list()[0].run_id)
    assert [r.test_id for r in record.results] == ["test_a.py::test_a"]
