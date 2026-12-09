"""TLS checks: what a client can see of the target's TLS, by code, beside the tests.

Only clear faults fail: a certificate the test client rejects, and a server that completes a
handshake with TLS 1.0 or 1.1. A certificate that expires soon and a missing
`Strict-Transport-Security` header are warnings. What could not be checked is `skipped` and
says why, never `passed`.

Every request is an anonymous GET of the target itself, sent with httpx so it trusts what the
test client trusts (`SSL_CERT_FILE` included) and takes the proxy it takes. Redirects are not
followed, and no certificate authority or revocation service is contacted.
"""

from __future__ import annotations

import math
import shlex
import ssl
import time
import warnings
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlsplit, urlunsplit

import httpx

from hermetic.contract.record import SERVICE_CHECK_PREFIX, TestResult
from hermetic.net import origin_of
from hermetic.redact import mask_prose, redact_url

EXPIRES_SOON_DAYS = 14  # an automatic renewal at 30 days left has been failing by then
_PREFIX = f"{SERVICE_CHECK_PREFIX}tls"
CERTIFICATE_ID = f"{_PREFIX} certificate"
_OLD = (("1.0", ssl.TLSVersion.TLSv1), ("1.1", ssl.TLSVersion.TLSv1_1))
# The ways a server says no to a handshake. Anything else (a timeout, a fault on this side)
# does not show that it refused the version, so the version counts as not checked.
_REFUSALS = frozenset(
    {
        "TLSV1_ALERT_PROTOCOL_VERSION",
        "TLSV1_ALERT_INSUFFICIENT_SECURITY",
        "SSLV3_ALERT_HANDSHAKE_FAILURE",
        "UNSUPPORTED_PROTOCOL",
        "WRONG_SSL_VERSION",
        "WRONG_VERSION_NUMBER",
    }
)
_CANNOT_OFFER = frozenset({"NO_PROTOCOLS_AVAILABLE", "NO_CIPHERS_AVAILABLE"})
_UNKNOWN_ISSUER = frozenset({18, 19, 20, 21})  # X509_V_ERR_*: self-signed, or no known issuer
_FAILED = (httpx.HTTPError, httpx.InvalidURL, OSError, ImportError, ValueError)


@dataclass(frozen=True)
class _Reply:
    shaken: bool = False  # the TLS handshake with the target completed
    refused_at_handshake: bool = False  # the connection was made and the handshake failed
    error: BaseException | None = None
    headers: httpx.Headers | None = None  # None: no HTTP answer
    not_after: float | None = None


def _chain(error: BaseException | None) -> Iterator[BaseException]:
    seen: set[int] = set()
    while error is not None and id(error) not in seen:
        seen.add(id(error))
        yield error
        error = error.__cause__ or error.__context__


def _connect(
    url: str,
    verify: ssl.SSLContext | bool,
    timeout: float,
    mounts: Mapping[str, httpx.BaseTransport | None] | None,
) -> _Reply:
    events: dict[str, Any] = {}

    certificate: dict[str, Any] = {}

    def trace(name: str, info: dict[str, Any]) -> None:
        events[name] = info
        if name.endswith("start_tls.complete"):  # the last one is the target's
            ssl_object = info["return_value"].get_extra_info("ssl_object")
            certificate.update(ssl_object.getpeercert() or {})  # empty when not verified

    def handshake(end: str) -> bool:
        # Through a proxy, the handshake with the target is the tunnel's, not the first one.
        through = any(name.startswith("proxy.") for name in events)
        return f"{'proxy' if through else 'connection'}.start_tls.{end}" in events

    headers: httpx.Headers | None = None
    error: BaseException | None = None
    try:
        with (
            httpx.Client(
                verify=verify, timeout=timeout, follow_redirects=False, mounts=mounts
            ) as client,
            client.stream("GET", url, extensions={"trace": trace}) as response,
        ):
            headers = response.headers
    except _FAILED as caught:
        error = caught
    # A proxy that would not open the tunnel says nothing about the target.
    failed = not isinstance(error, httpx.ProxyError) and handshake("failed")
    expires = certificate.get("notAfter")
    return _Reply(
        shaken=handshake("complete"),
        refused_at_handshake=failed,
        error=error,
        headers=headers,
        not_after=_expiry(expires),
    )


def _expiry(text: str | None) -> float | None:
    """The certificate's `notAfter` as a time, or None when absent or in a form not read."""
    try:
        return ssl.cert_time_to_seconds(text) if text else None
    except ValueError:
        return None


def _old_context(version: ssl.TLSVersion) -> ssl.SSLContext:
    """A client that offers `version` and nothing else, and judges no certificate."""
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    # OpenSSL 3 offers TLS below 1.2 only at security level 0.
    context.set_ciphers("ALL:@SECLEVEL=0")
    with warnings.catch_warnings():  # asking for a deprecated version is the point
        warnings.simplefilter("ignore", DeprecationWarning)
        context.minimum_version = version
        context.maximum_version = version
    return context


def _try_version(
    url: str,
    version: ssl.TLSVersion,
    timeout: float,
    mounts: Mapping[str, httpx.BaseTransport | None] | None,
    speaks_tls: bool,
) -> bool | str:
    """True: the server accepted it. False: it refused it. A string: why neither is known."""
    try:
        context = _old_context(version)
    except (ssl.SSLError, ValueError):
        return "this machine's OpenSSL cannot offer it"
    reply = _connect(url, context, timeout, mounts)
    if reply.shaken:
        return True
    for error in _chain(reply.error):
        reason = getattr(error, "reason", None) if isinstance(error, ssl.SSLError) else None
        if reason in _CANNOT_OFFER:
            return "this machine's OpenSSL cannot offer it"
        closed = isinstance(error, ssl.SSLEOFError | ConnectionResetError | BrokenPipeError)
        # Only from a server seen to speak TLS: a closed connection from another refuses nothing.
        if reply.refused_at_handshake and speaks_tls and (closed or reason in _REFUSALS):
            return False
    return "the handshake did not show whether it was refused"


def _result(
    name: str,
    status: Literal["passed", "failed", "skipped"],
    message: str | None = None,
    *,
    warnings_: tuple[str, ...] = (),
    curl: str | None = None,
    began: float | None = None,
) -> TestResult:
    return TestResult(
        test_id=f"{_PREFIX} {name}".rstrip(),
        operation_id=None,
        status=status,
        duration_ms=(time.perf_counter() - began) * 1000 if began else 0.0,
        message=message,
        exchanges=[],
        warnings=list(warnings_),
        curl=curl,
    )


def _unchecked(name: str, why: str, began: float) -> TestResult:
    """Skipped, and warned about so a report shows it: not checked is not passed."""
    message = f"could not be checked: {why}"
    return _result(name, "skipped", message, warnings_=(message,), began=began)


def check_tls(
    target: str,
    *,
    timeout: float,
    mounts: Mapping[str, httpx.BaseTransport | None] | None = None,
    secrets: set[str] | frozenset[str] = frozenset(),
) -> list[TestResult]:
    """The TLS results for `target`; for a target that is not https, none."""
    parts = urlsplit(target)
    if parts.scheme.lower() != "https":
        return []  # nothing to check, and a skipped result would lower every http run's pass rate
    # No credential: neither the user information nor the query of the target is sent.
    netloc = parts.netloc.rsplit("@", 1)[-1]
    url = urlunsplit((parts.scheme, netloc, parts.path, "", ""))
    try:
        _, host, port = origin_of(url)
    except ValueError:  # a port that is no number
        return [_result("", "skipped", "not checked: the target is not a valid https address")]
    where = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    shown = shlex.quote(mask_prose(redact_url(url), secrets) or "")

    began = time.perf_counter()
    reply = _connect(url, True, timeout, mounts)
    rejected = next(
        (e for e in _chain(reply.error) if isinstance(e, ssl.SSLCertVerificationError)), None
    )
    if rejected is not None:
        message = (
            f"the certificate of {where} was rejected: {rejected.verify_message}. The tests' "
            "client rejects it too, so their requests cannot get through"
        )
        if rejected.verify_code in _UNKNOWN_ISSUER:
            message += ". If a private CA signed it, set SSL_CERT_FILE to that CA's certificate"
        certificate = _result(
            "certificate",
            "failed",
            mask_prose(message, secrets),
            curl=f"curl -sSv -o /dev/null {shown}",
            began=began,
        )
    elif reply.shaken:
        expiring: tuple[str, ...] = ()
        ends = reply.not_after
        if ends is not None and ends - time.time() < EXPIRES_SOON_DAYS * 86400:
            on = datetime.fromtimestamp(ends, UTC).date().isoformat()
            days = math.ceil((ends - time.time()) / 86400)
            expiring = (f"the certificate of {where} expires on {on}, in {days} days",)
        certificate = _result("certificate", "passed", warnings_=expiring, began=began)
    else:
        why = f"no TLS connection to {where} ({type(reply.error).__name__})"
        certificate = _unchecked("certificate", mask_prose(why, secrets) or why, began)

    hsts = _hsts(reply, where, began)
    if not reply.shaken and not reply.refused_at_handshake:  # nothing there to try versions on
        protocols = _unchecked("protocols", f"no connection to {where}", began)
    else:
        # Those connections verify nothing, so what they send is the origin and no path.
        origin = f"{parts.scheme}://{netloc}/"
        protocols = _protocols(
            origin, where, shown, timeout, mounts, reply.shaken or bool(rejected)
        )
    return [certificate, protocols, hsts]


def _hsts(reply: _Reply, where: str, began: float) -> TestResult:
    name = "hsts header"
    if reply.headers is None:
        return _unchecked(name, f"no answer from {where} over verified TLS", began)
    if "strict-transport-security" in reply.headers:
        return _result(name, "passed")
    warning = f"{where} sent no Strict-Transport-Security header"
    return _result(name, "passed", warnings_=(warning,))


def _protocols(
    url: str,
    where: str,
    shown: str,
    timeout: float,
    mounts: Mapping[str, httpx.BaseTransport | None] | None,
    speaks_tls: bool,
) -> TestResult:
    began = time.perf_counter()
    found = {
        label: _try_version(url, version, timeout, mounts, speaks_tls) for label, version in _OLD
    }
    accepted = [label for label, answer in found.items() if answer is True]
    unknown = tuple(
        f"TLS {label} could not be checked: {answer}"
        for label, answer in found.items()
        if isinstance(answer, str)
    )
    if accepted:
        names = " and ".join(f"TLS {label}" for label in accepted)
        return _result(
            "protocols",
            "failed",
            f"{where} accepts {names}, which should be turned off",
            warnings_=unknown,
            curl=f"curl -sSv -o /dev/null --tlsv{accepted[0]} --tls-max {accepted[0]} "
            f"--ciphers 'ALL:@SECLEVEL=0' {shown}",
            began=began,
        )
    if unknown:
        return _result("protocols", "skipped", "; ".join(unknown), warnings_=unknown, began=began)
    return _result("protocols", "passed", began=began)
