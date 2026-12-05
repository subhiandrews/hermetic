"""What the auth code reads off a request: the source IP, the scheme, and the cookies it sets."""

from __future__ import annotations

import ipaddress

from fastapi import Request, Response

from hermetic.net import LOOPBACK_NAMES

SESSION_COOKIE = "hermetic_session"
CSRF_COOKIE = "hermetic_csrf"
CSRF_HEADER = "x-csrf-token"
COOKIE_MAX_AGE = 7 * 24 * 3600  # the server enforces the real limits; this only bounds the cookie
_LOOPBACK = frozenset(LOOPBACK_NAMES)


def client_ip(request: Request, trusted_proxy: bool) -> str | None:
    """The address the request came from.

    `X-Forwarded-For` is read only when the server was told a trusted proxy sets it
    (`--trusted-proxy`); then the last entry is used, the one the proxy itself appended, which a
    client cannot forge. Otherwise it is the socket peer, so a client cannot choose its own
    source to dodge the sign-in throttle.
    """
    if trusted_proxy:
        last = request.headers.get("x-forwarded-for", "").rsplit(",", 1)[-1].strip()
        try:
            return str(ipaddress.ip_address(last))
        except ValueError:
            pass  # absent or not an address: fall back to the peer
    return request.client.host[:64] if request.client else None


def _scheme(request: Request, trusted_proxy: bool) -> str:
    if trusted_proxy and request.headers.get("x-forwarded-proto", "").lower() == "https":
        return "https"
    return request.url.scheme


def _secure(request: Request, trusted_proxy: bool) -> bool:
    """Cookies are Secure, except over plain http to this machine, where a browser would refuse
    them and nothing can intercept them."""
    host = request.headers.get("host", "").strip().lower()
    name = host[1 : host.find("]")] if host.startswith("[") else host.partition(":")[0]
    return not (_scheme(request, trusted_proxy) == "http" and name in _LOOPBACK)


def set_cookie(
    response: Response, request: Request, trusted_proxy: bool, name: str, value: str
) -> None:
    """A cookie the browser keeps: HttpOnly except the CSRF one (the page reads it to send it
    back in a header), SameSite=Lax, Secure as described above."""
    response.set_cookie(
        name,
        value,
        max_age=COOKIE_MAX_AGE,
        path="/",
        httponly=name != CSRF_COOKIE,
        samesite="lax",
        secure=_secure(request, trusted_proxy),
    )


def clear_cookie(response: Response, request: Request, trusted_proxy: bool, name: str) -> None:
    response.delete_cookie(
        name,
        path="/",
        httponly=name != CSRF_COOKIE,
        samesite="lax",
        secure=_secure(request, trusted_proxy),
    )
