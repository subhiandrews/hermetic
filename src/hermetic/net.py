"""Which host names mean this machine, and what an origin is."""

from urllib.parse import urlsplit

# As urlsplit's `hostname` and a bind address give them; a `Host` header brackets the IPv6 one.
LOOPBACK_NAMES = ("localhost", "127.0.0.1", "::1")


def origin_of(url: str) -> tuple[str, str, int]:
    """(scheme, host, port) of a URL, with the default port filled in: what makes two URLs one
    origin."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    port = parts.port or {"http": 80, "https": 443}.get(scheme, 0)
    return scheme, (parts.hostname or "").lower(), port


def is_header_token(token: str) -> bool:
    """Whether a token can travel in an Authorization header: printable ASCII, no spaces."""
    return token.isascii() and token.isprintable() and not any(c.isspace() for c in token)
