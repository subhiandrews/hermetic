"""What the auth code reads off a request: the source IP, the scheme, and the cookies it sets."""

from __future__ import annotations

import ipaddress
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from fastapi import Request, Response

from hermetic.net import LOOPBACK_NAMES

if TYPE_CHECKING:
    from hermetic.web.auth.service import Accounts

SESSION_COOKIE = "hermetic_session"
CSRF_COOKIE = "hermetic_csrf"
CSRF_HEADER = "x-csrf-token"
COOKIE_MAX_AGE = 7 * 24 * 3600  # the server enforces the real limits; this only bounds the cookie
_LOOPBACK = frozenset(LOOPBACK_NAMES)


def client_ip(request: Request, trusted_proxy: bool, proxy_hops: int = 1) -> str | None:
    """The address the request came from.

    `X-Forwarded-For` is read only when the server was told trusted proxies set it
    (`--trusted-proxy`). Every header line is joined into one list and the client is the
    `proxy_hops`-th entry from the right: 1 is exactly one appending proxy (the last entry, which
    it appended and a client cannot forge), 2 is a proxy in front of that one, and so on. Entries
    left of the ones the proxies appended are whatever the client sent and are never used. A list
    shorter than `proxy_hops`, or an entry that is not an address, falls back to the socket peer,
    which is also the answer without `--trusted-proxy`, so a client cannot choose its own source
    to dodge the sign-in throttle.
    """
    if trusted_proxy:
        entries = [
            entry.strip()
            for line in request.headers.getlist("x-forwarded-for")
            for entry in line.split(",")
        ]
        if len(entries) >= proxy_hops:
            try:
                return str(ipaddress.ip_address(entries[-proxy_hops]))[:64]
            except ValueError:
                pass  # not an address: fall back to the peer
    return request.client.host[:64] if request.client else None


def throttle_key(source_ip: str | None) -> str:
    """The key every throttle counts a source under: the address for IPv4 (an IPv4-mapped IPv6
    address counts as its IPv4), the /56 network for IPv6. A host is routinely given a whole /64
    and residential allocations run from /56 to /64, so a household shares one key; a routed /48
    yields only 256 keys, not 65,536, which keeps one allocation from filling the throttle
    tables. The full address stays in the audit trail; this is only for counting. Not an address
    (a proxy's name): as is."""
    if source_ip is None:
        return "unknown"
    try:
        address = ipaddress.ip_address(source_ip)
    except ValueError:
        return source_ip
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Network((int(address), 56), strict=False))
    return str(address)


def _scheme(request: Request, trusted_proxy: bool) -> str:
    if trusted_proxy and request.headers.get("x-forwarded-proto", "").lower() == "https":
        return "https"
    return request.url.scheme


def _secure(request: Request, accounts: Accounts) -> bool:
    """Whether the cookies are Secure.

    With a public URL the answer is its scheme (https: always Secure), whatever Host header or
    forwarded headers the request carries: the deployment says what the browser sees, and a
    TLS proxy that rewrites Host cannot downgrade the cookie. Without one, cookies are Secure
    except over plain http to this machine, where a browser would refuse them and nothing can
    intercept them."""
    if accounts.public_url is not None:
        return urlsplit(accounts.public_url).scheme == "https"
    host = request.headers.get("host", "").strip().lower()
    name = host[1 : host.find("]")] if host.startswith("[") else host.partition(":")[0]
    return not (_scheme(request, accounts.trusted_proxy) == "http" and name in _LOOPBACK)


def set_cookie(
    response: Response, request: Request, accounts: Accounts, name: str, value: str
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
        secure=_secure(request, accounts),
    )


def clear_cookie(response: Response, request: Request, accounts: Accounts, name: str) -> None:
    response.delete_cookie(
        name,
        path="/",
        httponly=name != CSRF_COOKIE,
        samesite="lax",
        secure=_secure(request, accounts),
    )
