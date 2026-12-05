"""Password hashing with argon2id, the algorithm the OWASP password guidance recommends first.

`argon2-cffi` is the maintained binding to the reference implementation: memory-hard (a GPU or
ASIC attacker pays for memory, not only time), and its defaults are the RFC 9106 low-memory
profile. Its parameters are stored in each hash, so they can be raised later without a migration.
"""

from __future__ import annotations

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

MIN_LENGTH = 12
MAX_LENGTH = 1024  # bounds the work a request can ask for


class Passwords:
    def __init__(self, hasher: PasswordHasher | None = None) -> None:
        self._hasher = hasher or PasswordHasher()  # argon2id
        # Made now, not on first use, so the first unknown address costs the same as the rest.
        self._decoy = self._hasher.hash("decoy for an address with no account")

    def hash(self, password: str) -> str:
        return self._hasher.hash(password)

    def verify(self, stored: str | None, password: str) -> bool:
        """Whether `password` matches `stored`. With nothing stored (an unknown address) it
        still does the same work against a decoy, so the answer takes as long either way."""
        if stored is None:
            stored = self._decoy
            password = password + "!"  # never matches the decoy
        try:
            return self._hasher.verify(stored, password)
        except (VerificationError, InvalidHashError):
            return False
