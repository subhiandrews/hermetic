"""Random tokens for sessions, email links and the CSRF check. Only a hash is ever stored."""

from __future__ import annotations

import hashlib
import hmac
import secrets


def new_token() -> str:
    """256 random bits, URL safe."""
    return secrets.token_urlsafe(32)


def hash_token(token: str) -> str:
    """What the database keeps: the SHA-256 of a high-entropy token, so a leaked table holds
    nothing that can be presented. (A slow hash is for passwords; this input cannot be guessed.)"""
    return hashlib.sha256(token.encode()).hexdigest()


def same(known: str, presented: str) -> bool:
    """Compare two secrets in constant time."""
    return hmac.compare_digest(known.encode(), presented.encode())


API_TOKEN_PREFIX = "hm_"
DISPLAY_PREFIX = 9  # characters of a personal token a list shows: `hm_` and six more


def new_api_token() -> str:
    """A personal API token: `hm_` and 256 random bits. The prefix lets a person (and the masking
    on ingest) tell it from a password; it adds nothing a guesser could use."""
    return API_TOKEN_PREFIX + new_token()
