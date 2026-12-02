"""Seed the access file from what the spec and the logins say, for what they can decide.

An operation's `security` names OAuth2 scopes, and a login says which scopes its token
carries (RFC 6749 section 5.1). Where both are known, who may call the operation follows
from them, and the entry is marked `found`. Where either is not known, no entry is written:
Hermetic never records a refusal it cannot justify, and an earlier `found` entry is dropped,
because the identities it was written for may not be this run's. That is every operation when
an identity has a fixed credential (a bearer token says nothing of its scopes), because a name
left out of `allow` is expected to be refused.
"""

from __future__ import annotations

from dataclasses import dataclass

from hermetic.execute.auth import Auth
from hermetic.generate.access import ACCESS_VERSION, MAX_ALLOWED, AccessEntry, AccessFile
from hermetic.identity import DEFAULT_IDENTITY
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation


@dataclass(frozen=True)
class Seeded:
    access: AccessFile
    seeded: int  # operations given a `found` entry
    undecided: int  # operations with scopes in the spec that this run could not decide
    reason: str | None  # why nothing could be decided, when that is so for the whole run
    dropped: int  # `found` entries of an earlier seeding that this one no longer holds


def seed_access(model: ServiceModel, auth: Auth | None, access: AccessFile) -> Seeded:
    """`access` with its `found` entries replaced by what this run's logins decide.

    An entry written by hand is never changed. A `found` entry from an earlier run is dropped
    and written again only if this run decides it again: the identities may have changed.
    """
    kept = {k: v for k, v in access.operations.items() if v.origin == "manual"}
    logins, reason = _logins(auth)
    found: dict[str, AccessEntry] = {}
    undecided = 0
    if logins:
        for operation in model.operations:
            if not _scoped(operation, model) or operation.operation_id in kept:
                continue  # an entry written by hand stands, and is not "left for you to write"
            allowed = _decide(operation, logins)
            if allowed is None:
                undecided += 1
            elif len(allowed) < len(logins):
                # Everyone may call it otherwise: nothing is refused, so there is no entry.
                found[operation.operation_id] = AccessEntry(allow=allowed, origin="found")
    result = AccessFile(version=ACCESS_VERSION, operations={**kept, **found})
    old = {k for k, v in access.operations.items() if v.origin == "found"}
    return Seeded(result, len(found), undecided, reason, len(old - set(found)))


def _logins(auth: Auth | None) -> tuple[dict[str, tuple[str, frozenset[str]]], str | None]:
    """name -> (the scheme it logged in with, the scopes it holds), or why that cannot be said."""
    if auth is None or not auth.identities:
        return {}, "the run has no identity besides the default"
    logins: dict[str, tuple[str, frozenset[str]]] = {}
    for name, own in {DEFAULT_IDENTITY: auth, **auth.identities}.items():
        scopes = own.known_scopes()
        scheme = next((u.name for u in own.uses if u.scheme.startswith("oauth2-")), None)
        if scopes is None or scheme is None:
            return {}, (
                f"the scopes of identity {name} are not known: it does not log in with OAuth2, "
                "or its token reply names no scope and none was asked for"
            )
        logins[name] = (scheme, scopes)
    return logins, None


def _scoped(operation: Operation, model: ServiceModel) -> bool:
    """Whether the spec asks this operation for OAuth2 scopes, in any alternative."""
    for requirement in operation.security:
        for scheme, scopes in requirement.items():
            found = model.security_schemes.get(scheme)
            if found is not None and found.type == "oauth2" and scopes:
                return True
    return False


def _decide(
    operation: Operation, logins: dict[str, tuple[str, frozenset[str]]]
) -> list[str] | None:
    """The identities that may call `operation`, or None when that cannot be said, when nobody
    may (more likely a run that asked for too little) or when more than an entry can list."""
    allowed: list[str] = []
    for name, (scheme, scopes) in logins.items():
        verdict = _may(operation.security, scheme, scopes)
        if verdict is None:
            return None
        if verdict:
            allowed.append(name)
    return allowed if 0 < len(allowed) <= MAX_ALLOWED else None


def _may(
    alternatives: list[dict[str, list[str]]], scheme: str, scopes: frozenset[str]
) -> bool | None:
    """Whether a token of `scheme` with `scopes` meets one of the alternatives; None if unsure.

    Only an alternative of one scheme, the one the identity logged in with, can be judged: a
    token of another scheme may or may not be accepted, and one token cannot meet two.
    """
    unsure = False
    for requirement in alternatives:
        if set(requirement) != {scheme}:
            unsure = True
        elif set(requirement[scheme]) <= scopes:
            return True
    return None if unsure else False
