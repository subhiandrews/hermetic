"""Credentials for a run: read from the environment, sent with every request, never stored."""

from __future__ import annotations

import base64
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from urllib.parse import quote, quote_plus

from hermetic.history.models import AuthScheme, AuthUse
from hermetic.ingest import ServiceModel
from hermetic.redact import MIN_MASKED_LENGTH

# Capitals only, so that a secret pasted by mistake in place of a variable name (a token with
# lower-case letters, dots or dashes) is refused without being printed back.
_VARIABLE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}\Z")
_HEADER = re.compile(r"[A-Za-z0-9-]{1,100}\Z")
_PARAMETER = re.compile(r"[A-Za-z0-9_.-]{1,100}\Z")

FORMS = (
    "--auth expects bearer=VAR, basic=USER_VAR:PASS_VAR, header:NAME=VAR or query:NAME=VAR, "
    "where VAR names an environment variable in capitals, for example HERMETIC_TOKEN"
)


class AuthError(Exception):
    """The credentials could not be set up. Messages never hold a credential value."""


@dataclass(frozen=True)
class Auth:
    """What every request to the target carries, and which values must never be printed."""

    headers: dict[str, str]
    params: dict[str, str]
    secrets: frozenset[str]
    uses: tuple[AuthUse, ...]


def parse_auth(values: Sequence[str], environ: Mapping[str, str]) -> Auth:
    """The credentials the `--auth` values describe, read from `environ`."""
    headers: dict[str, str] = {}
    params: dict[str, str] = {}
    secrets: set[str] = set()
    uses: list[AuthUse] = []
    for value in values:
        scheme, name, variables = _parse(value)
        # Only a header must be ASCII: a query value is percent-encoded and basic is base64.
        read = [
            _read(variable, environ, ascii_only=scheme in ("bearer", "header"))
            for variable in variables
        ]
        if scheme == "bearer":
            _put(headers, "Authorization", f"Bearer {read[0]}")
            secrets.add(read[0])
        elif scheme == "basic":
            user, password = read
            if ":" in user:
                raise AuthError(
                    f"the user name in {variables[0]} holds a colon, which basic forbids"
                )
            blob = base64.b64encode(f"{user}:{password}".encode()).decode()
            _put(headers, "Authorization", f"Basic {blob}")
            secrets |= {user, password, blob}  # a response may echo the user name too
        elif scheme == "header":
            if (name or "").lower() == "accept-encoding":  # the client sets it, to read bodies
                raise AuthError(
                    "--auth cannot set Accept-Encoding: Hermetic asks for readable bodies"
                )
            _put(headers, name or "", read[0])
            secrets.add(read[0])
        else:  # query
            _put(params, name or "", read[0], fold=False)
            # The URL carries it percent-encoded, in either form httpx and the redactor use.
            secrets |= {read[0], quote(read[0], safe=""), quote_plus(read[0])}
        uses.append(AuthUse(scheme=scheme, variables=variables, name=name))
    return Auth(headers, params, frozenset(secrets), tuple(uses))


def protected_operations(model: ServiceModel) -> list[str]:
    """The operations that cannot be called without a credential, by the spec's own account.

    An empty requirement (`security: [{}]`) makes the others optional, so it does not count.
    """
    return [o.operation_id for o in model.operations if o.security and all(o.security)]


def resolve_auth(
    values: Sequence[str],
    *,
    no_auth: bool,
    model: ServiceModel | None,
    environ: Mapping[str, str] | None = None,
) -> Auth | None:
    """The credentials for a run, or None when it runs without any on purpose.

    A spec with protected operations and no choice made is refused: a skipped or refused test
    must not pass as an authenticated result, least of all in a pipeline nobody watches.
    """
    if no_auth and values:
        raise AuthError("--auth and --no-auth cannot be used together")
    if no_auth:
        return None
    if values:
        return parse_auth(values, os.environ if environ is None else environ)
    protected = protected_operations(model) if model is not None else []
    if protected:
        raise AuthError(
            f"{len(protected)} operation(s) in the spec declare security, and no credential was "
            f"given. {FORMS}; or pass --no-auth to run without credentials"
        )
    return None


def _parse(value: str) -> tuple[AuthScheme, str | None, list[str]]:
    """(scheme, header or parameter name, environment variables) of one `--auth` value."""
    kind, separator, rest = value.partition("=")
    if not separator or not rest:
        raise AuthError(FORMS)  # the value is not echoed: it may be the secret itself
    scheme, colon, name = kind.partition(":")
    if scheme == "bearer" and not colon:
        return "bearer", None, _checked_variables([rest])
    if scheme == "basic" and not colon:
        return "basic", None, _checked_variables(rest.split(":"), count=2)
    if scheme == "header" and _HEADER.match(name):
        return "header", name, _checked_variables([rest])
    if scheme == "query" and _PARAMETER.match(name):
        return "query", name, _checked_variables([rest])
    raise AuthError(FORMS)


def _checked_variables(variables: list[str], *, count: int = 1) -> list[str]:
    if len(variables) != count or not all(_VARIABLE.match(v) for v in variables):
        raise AuthError(FORMS)
    return variables


def _read(variable: str, environ: Mapping[str, str], *, ascii_only: bool = False) -> str:
    value = environ.get(variable, "")
    if not value:
        raise AuthError(f"environment variable {variable} is not set or is empty")
    if ascii_only and not value.isascii():
        # httpx would fail on every test's setup; say so once, without quoting the character
        raise AuthError(
            f"environment variable {variable} holds a character outside ASCII, "
            "which a header cannot carry"
        )
    if value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value):
        raise AuthError(f"environment variable {variable} holds a line break or spaces at its ends")
    if len(value) < MIN_MASKED_LENGTH:
        raise AuthError(
            f"environment variable {variable} is shorter than {MIN_MASKED_LENGTH} characters, "
            "too short to be hidden in reports"
        )
    return value


def _put(target: dict[str, str], name: str, value: str, *, fold: bool = True) -> None:
    """Set a header or parameter once; header names compare without regard to case."""
    key = name.lower() if fold else name
    if any((k.lower() if fold else k) == key for k in target):
        raise AuthError(f"--auth gives {name} twice")
    target[name] = value
