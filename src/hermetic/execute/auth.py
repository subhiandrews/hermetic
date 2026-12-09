"""Credentials for a run: read from the environment, sent with every request, never stored."""

from __future__ import annotations

import base64
import json
import math
import os
import re
import stat
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote, quote_plus, urljoin, urlsplit

import httpx

from hermetic.contract.record import AuthScheme, AuthUse
from hermetic.identity import DEFAULT_IDENTITY
from hermetic.identity import NAME as IDENTITY_NAME
from hermetic.ingest import ServiceModel
from hermetic.net import LOOPBACK_NAMES, is_header_token, origin_of
from hermetic.redact import MIN_MASKED_LENGTH, mask_prose

# Capitals only, so that a secret pasted by mistake in place of a variable name (a token with
# lower-case letters, dots or dashes) is refused without being printed back.
_VARIABLE = re.compile(r"[A-Z_][A-Z0-9_]{0,63}\Z")
# A header name is an RFC 9110 token (section 5.1): any `tchar`, so `api_key` is one. Every one of
# them is printable ASCII and none is a separator, so h11 sends the name as given.
_HEADER = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,100}\Z")
# A query parameter name is kept to the RFC 3986 `unreserved` characters: the ones a URL carries
# unencoded, so the name in the request, the recorded URL and a curl line is the one given, and
# none of them (`&`, `=`, `+`, `%`, `#`) can split or end the query string.
_PARAMETER = re.compile(r"[A-Za-z0-9_.~-]{1,100}\Z")
_SCHEME_NAME = re.compile(r"[A-Za-z0-9_.-]{1,100}\Z")
_SCOPE = re.compile(r"[A-Za-z0-9:._/-]{1,100}\Z")
IDENTITY_FORM = (
    "--identity expects NAME=<an --auth value>, for example admin=bearer=ADMIN_TOKEN: a name "
    "of lower-case letters, digits, - and _ that starts with a letter, and is not "
    f"{DEFAULT_IDENTITY!r}"
)
_ORIGIN_FORM = "--token-origin expects an origin only: https://HOST or https://HOST:PORT"
_ERROR_CODE = re.compile(r"[a-z_]{1,40}\Z")  # an RFC 6749 error code, safe to show

FORMS = (
    "--auth expects bearer=VAR, basic=USER_VAR:PASS_VAR, header:NAME=VAR, query:NAME=VAR, "
    "oauth2-password=USER_VAR:PASS_VAR or oauth2-client=ID_VAR:SECRET_VAR (add @SCHEME after "
    "oauth2-password or oauth2-client to name one of several schemes), where VAR names an "
    "environment variable in capitals, for example HERMETIC_TOKEN; or login=FILE, where FILE is "
    "a JSON file that describes a login to the service's own endpoint"
)
# What each part of an --auth value may hold, said when that part is the one refused. None of
# these messages quotes the part itself: it may be a secret typed in the wrong place.
_NO_VARIABLE = f"--auth names no variable after its =. {FORMS}"
_BAD_KIND = f"--auth names a kind of credential (the part before =) it does not know. {FORMS}"
_BAD_NAME = {
    "header": (
        "--auth header:NAME=VAR has a NAME that is not a header name: 1 to 100 letters, digits "
        "and ! # $ % & ' * + - . ^ _ ` | ~ (an RFC 9110 token)"
    ),
    "query": (
        "--auth query:NAME=VAR has a NAME that is not a query parameter name: 1 to 100 letters, "
        "digits and - . _ ~ (the characters a URL carries unencoded)"
    ),
}
_BAD_SCHEME_NAME = (
    "--auth names a scheme after @ that is not a security scheme name: 1 to 100 letters, digits "
    "and - . _"
)
_BAD_VARIABLE = (
    "--auth names an environment variable that is not one: capitals, digits and _, at most 64, "
    "not starting with a digit, for example HERMETIC_TOKEN"
)

# The OAuth2 flows a run can log in with, by the `--auth` form that asks for each: the two
# that need no person (RFC 6749 sections 4.3 and 4.4).
_LOGIN_FLOWS: dict[str, tuple[AuthScheme, str]] = {
    "oauth2-password": ("oauth2-password", "password"),
    "oauth2-client": ("oauth2-client", "clientCredentials"),
}
MAX_LOGIN_FILE_BYTES = 16 * 1024
MAX_LOGIN_FILE_DEPTH = 16  # levels of JSON a login file may nest
REFRESH_MARGIN = 30.0  # seconds before expiry at which a token is replaced
MAX_EXPIRES = 10_000_000.0  # seconds; a longer lifetime is the same as one that never ends
MAX_LOGIN_BYTES = 64 * 1024
MAX_SHOWN_REPLY = 200  # characters of the setup request's reply that a refusal quotes

# A mount of None sends a request over the client's own transport, which replaces the proxy
# httpx would build from HTTP_PROXY, HTTPS_PROXY or ALL_PROXY for that pattern.
NO_PROXY: dict[str, httpx.BaseTransport | None] = {
    "http://": None,
    "https://": None,
    "all://": None,
}


class AuthError(Exception):
    """The credentials could not be set up. Messages never hold a credential value."""


class LoginRefused(AuthError):
    """A login the service answered with a status that is not success."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.status = status


class Login:
    """A bearer token from an OAuth2 token endpoint, replaced shortly before it expires.

    The request carries the person's credentials, so it goes the way a credentialed test
    request does: no redirect, no proxy from the environment.
    """

    def __init__(
        self,
        url: str,
        form: dict[str, str],
        basic: tuple[str, str] | None,
        timeout: float,
        secrets: frozenset[str],
    ) -> None:
        self._url = url
        self._form = form
        self._basic = basic
        self._timeout = timeout
        self._token = ""
        self._expires_at: float | None = None
        self.secrets: set[str] = set(secrets)  # what was sent, and every token received
        # The scopes the token carries: what the server says it granted, or else what the
        # login asked for (RFC 6749 section 5.1). None when neither is known.
        self.granted: frozenset[str] | None = None

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    def ensure(self) -> None:
        """Log in if there is no token yet or it is about to expire."""
        due = self._expires_at is not None and time.monotonic() >= self._expires_at - REFRESH_MARGIN
        if not self._token or due:
            self._login()

    def _login(self) -> None:
        status, body = _post(self._url, self._timeout, data=self._form, auth=self._basic)
        if status != 200:
            raise LoginRefused(
                f"the login was refused with status {status}{_error_code(body)}", status
            )
        token, lifetime = _token_from(body)
        self._token = token
        self.granted = _granted_from(body, self._form.get("scope"))
        self.secrets.add(token)
        self._expires_at = None if lifetime is None else time.monotonic() + lifetime


class FileLogin(Login):
    """A token from the service's own login endpoint, as a login file describes it.

    The requests, the replies and the refresh are the OAuth2 login's: they go through `_exchange`,
    so there is no redirect, no proxy and a capped reply, and `ensure` replaces the token the same
    way. The steps of a login run in one client, so a cookie one sets is sent by the next.
    """

    def __init__(
        self,
        base: str,
        plan: _LoginFile,
        environ: Mapping[str, str],
        timeout: float,
        secrets: frozenset[str],
    ) -> None:
        super().__init__(base, {}, None, timeout, secrets)  # `base` is the target, base path too
        self._plan = plan
        self._environ = environ
        self._values: dict[str, str] = {}  # what the last login captured, by name

    def headers(self) -> dict[str, str]:
        return self._rendered() if self._token else {}

    def _rendered(self) -> dict[str, str]:
        """The headers every request carries: each template with the captured values in it."""
        return {name: _substitute(template, self._values) for name, template in self._plan.headers}

    def _request(self, step: _Step, values: dict[str, str]) -> dict[str, Any]:
        """The keyword arguments that send `step`, with what the steps before it captured."""
        headers = {name: _substitute(template, values) for name, template in step.headers}
        if step.method == "GET":
            return {"headers": headers}
        # The body is encoded here, the one place it is sent from. JSON is in the form httpx's
        # `json=` gives it (compact, UTF-8): whatever it cannot encode (a lone surrogate in the
        # file, NaN, infinity) is a refusal and not a traceback at the first request. A form is
        # flat text. An environment value that is not valid text is refused when it is read.
        read: dict[str, str] = {}
        body = _fill(step.body, self._environ, read, values if self._plan.substitutes else None)
        # Read again at every login, so what this one sent is masked too, as the first was.
        self.secrets |= {*read.values(), *(json.dumps(v)[1:-1] for v in read.values())}
        self.secrets |= {q for v in read.values() for q in (quote_plus(v), quote(v, safe=""))}
        if step.format == "form":
            return {"data": {k: str(v) for k, v in body.items()}, "headers": headers}
        headers["Content-Type"] = "application/json"
        return {"content": _json_content(body, "login"), "headers": headers}

    def _login(self) -> None:
        refresh = self._plan.refresh
        if refresh is not None and self._values:  # there is a login to refresh
            try:
                self._run((refresh,), dict(self._values))
                return
            except AuthError:
                pass  # a refresh the service does not take is no end: log in again
        self._run(self._plan.steps, {})

    def _run(self, steps: tuple[_Step, ...], values: dict[str, str]) -> None:
        """Send `steps` in one client, then keep what they captured (over `values`, which a
        refresh starts with) and when it runs out. A refusal leaves what was kept as it was."""
        data: Any = None
        with _client(self._timeout) as client:
            for number, step in enumerate(steps, 1):
                status, body, reply_headers = _exchange(
                    client,
                    step.method,
                    self._url + step.path,
                    "login",
                    **self._request(step, values),
                )
                if not (status in step.ok if step.ok else 200 <= status < 300):
                    where = f" (step {number} of {len(steps)})" if len(steps) > 1 else ""
                    raise LoginRefused(f"the login was refused with status {status}{where}", status)
                data = None
                last = number == len(steps)
                if step.reads_json() or (last and self._plan.expires_in is not None):
                    try:  # a cookie or header login need not answer in JSON
                        data = json.loads(body)
                    except (ValueError, RecursionError) as exc:
                        raise AuthError("the login reply is not JSON") from exc
                for name, source in step.captures.items():
                    values[name] = _captured(name, source, data, reply_headers)
                    self._mask(values[name])  # now: a later failure must not leave it shown
        lifetime = None
        if self._plan.expires_in is not None:
            seconds = _find(data, self._plan.expires_in)
            # `not seconds > 0` also refuses NaN, which JSON parsers accept; infinity is capped.
            if not isinstance(seconds, int | float) or isinstance(seconds, bool) or not seconds > 0:
                raise AuthError(
                    "the login reply holds no positive number at the expires_in pointer"
                )
            lifetime = float(min(seconds, MAX_EXPIRES))
        self._values = values
        # Only a marker that a login has run (`ensure` and `headers` look at it): the steps form
        # may capture nothing a person would call a token, such as a CSRF cookie and a session id.
        self._token = next(iter(values.values()))  # a file captures at least one value
        self.secrets |= set(self._rendered().values())
        self._expires_at = None if lifetime is None else time.monotonic() + lifetime

    def _mask(self, value: str) -> None:
        """Keep `value`, and the forms JSON and a form spell it in (it may hold + / or =, and a
        reply may echo it), among what is never shown."""
        self.secrets |= {value, json.dumps(value)[1:-1], quote_plus(value), quote(value, safe="")}


def _captured(name: str, source: str, data: Any, reply_headers: httpx.Headers) -> str:
    """The value a login file's `capture` entry names: a JSON pointer into the reply body, a
    reply header (`header:NAME`) or a cookie the reply sets (`cookie:NAME`). Every value is a
    secret, and goes into a header, so it must be printable ASCII with no space and long
    enough to be hidden in reports."""
    kind, _, key = source.partition(":")
    if kind == "header" and key:
        value: Any = reply_headers.get(key)
    elif kind == "cookie" and key:
        value = None
        for line in reply_headers.get_list("set-cookie"):  # the last one wins, as a browser's does
            cookie_name, _, cookie_value = line.split(";", 1)[0].partition("=")
            if cookie_name.strip() == key:
                value = cookie_value.strip()
    else:
        value = _find(data, source)
        if not isinstance(value, str) or not value:
            raise AuthError(f"the login reply holds no non-empty string at the {name} pointer")
    if not isinstance(value, str) or not value:
        raise AuthError(f"the login reply holds no non-empty value for {name}")
    if not is_header_token(value) or len(value) < MIN_MASKED_LENGTH:
        raise AuthError(f"the {name} cannot be sent in a header or hidden in reports")
    return value


def _json_content(body: Any, what: str) -> bytes:
    """`body` as httpx's `json=` would send it (compact, UTF-8): whatever it cannot encode (a
    lone surrogate in the file, NaN, infinity) is a refusal here, not a traceback."""
    try:
        return json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )  # UnicodeEncodeError is a ValueError
    except (ValueError, RecursionError) as exc:
        raise AuthError(f"the {what} body cannot be sent as JSON") from exc


def _substitute(template: str, values: Mapping[str, str]) -> str:
    """`template` with each `{name}` that is a captured value replaced by it, in one pass. Any
    other `{...}` is text (the older form only ever replaced `{token}`)."""
    return _TEMPLATE_NAME.sub(lambda m: values.get(m.group(1), m.group(0)), template)


def _client(timeout: float) -> httpx.Client:
    """The client of a login: no redirect, no proxy from the environment. It keeps the cookies a
    reply sets, so the next request of the same login sends them."""
    return httpx.Client(
        timeout=timeout,
        follow_redirects=False,
        mounts=NO_PROXY,
        headers={"Accept": "application/json", "Accept-Encoding": "identity"},
    )


def _exchange(
    client: httpx.Client, method: str, url: str, what: str, **request: Any
) -> tuple[int, bytes, httpx.Headers]:
    """(status, capped body, reply headers) of a login or setup request (`what` names it in an
    error), sent the way a credentialed request is: a capped reply."""
    try:
        with client.stream(method, url, **request) as response:
            return response.status_code, _read_capped(response), response.headers
    except (httpx.HTTPError, httpx.InvalidURL) as exc:  # InvalidURL is not an HTTPError
        raise AuthError(f"the {what} request failed ({type(exc).__name__})") from exc


def _send(
    url: str, timeout: float, what: str = "login", **request: Any
) -> tuple[int, bytes, httpx.Headers]:
    """`_exchange` of one POST in a client of its own."""
    with _client(timeout) as client:
        return _exchange(client, "POST", url, what, **request)


def _post(url: str, timeout: float, what: str = "login", **request: Any) -> tuple[int, bytes]:
    """`_send` without the reply headers."""
    status, body, _ = _send(url, timeout, what, **request)
    return status, body


@dataclass(frozen=True)
class Auth:
    """What every request to the target carries, and which values must never be printed."""

    headers: dict[str, str]
    params: dict[str, str]
    secrets: frozenset[str]
    uses: tuple[AuthUse, ...]
    login: Login | None = None  # a token that is fetched, and fetched again when it runs out
    # The other identities of the run, by name (`--identity`). This one, the default, is what
    # `--auth` gives; each of these has its own credentials and its own login.
    identities: dict[str, Auth] = field(default_factory=dict)

    def request_headers(self) -> dict[str, str]:
        """The headers every request carries: the fixed ones and the login's current token."""
        return {**self.headers, **(self.login.headers() if self.login else {})}

    def all_secrets(self) -> frozenset[str]:
        """Every value to hide, the tokens received so far included, of every identity."""
        own = self.secrets | (frozenset(self.login.secrets) if self.login else frozenset())
        return own.union(*(other.all_secrets() for other in self.identities.values()))

    def recorded_uses(self) -> list[AuthUse]:
        """What the run record keeps: every credential of every identity, never a value."""
        return [*self.uses, *(u for other in self.identities.values() for u in other.uses)]

    def known_scopes(self) -> frozenset[str] | None:
        """The scopes this identity's token carries, or None when they are not known.

        Only a login can say: a fixed credential carries whatever the service decides, and a
        login with a fixed credential beside it may too.
        """
        if self.login is None or self.headers or self.params:
            return None
        return self.login.granted

    def is_empty(self) -> bool:
        """Whether the run was given no credential at all, as with `--no-auth`."""
        return not (self.headers or self.params or self.login or self.identities or self.uses)

    def ensure(self) -> None:
        """Replace a token that is about to expire."""
        if self.login is not None:
            self.login.ensure()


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
    return [o.operation_id for o in model.operations if o.required_security()]


def resolve_auth(
    values: Sequence[str],
    *,
    no_auth: bool,
    model: ServiceModel | None,
    environ: Mapping[str, str] | None = None,
    target: str | None = None,
    timeout: float = 30.0,
    scopes: Sequence[str] = (),
    token_origin: str | None = None,
    identities: Sequence[str] = (),
    setups: Sequence[str] = (),
) -> Auth | None:
    """The credentials for a run, or None when it runs without any on purpose.

    `values` are the `--auth` ones: the default identity. `identities` are `--identity
    NAME=<an --auth value>`; a name given twice adds a credential to it. `setups` are `--setup
    [NAME=]FILE`: the request that makes that identity's user, sent when its login is refused
    with a 4xx (`default` or no name is the `--auth` identity). A spec with protected
    operations and no choice made is refused: a skipped or refused test must not pass as an
    authenticated result, least of all in a pipeline nobody watches. A login (OAuth2 or a login
    file) is done here, once for each identity, so a refused one stops the run before any test
    or any paid step.
    """
    if no_auth and values:
        raise AuthError("--auth and --no-auth cannot be used together")
    if no_auth and identities:
        raise AuthError("--identity and --no-auth cannot be used together")
    named = parse_identities(identities)
    files = parse_setups(setups)
    if no_auth and files:
        raise AuthError("--setup and --no-auth cannot be used together")
    for name in files:
        if name != DEFAULT_IDENTITY and name not in named:
            raise AuthError(f"--setup names identity {name}, which the run was not given")
        if name == DEFAULT_IDENTITY and not values:
            raise AuthError("--setup for the default identity needs --auth with a login")
    if no_auth:
        _refuse_login_options(scopes, token_origin)
        return None
    env = os.environ if environ is None else environ
    asked = [*values, *(v for vs in named.values() for v in vs)]
    if not any(_is_oauth(v) for v in asked):
        _refuse_login_options(scopes, token_origin)
    if not values:
        protected = protected_operations(model) if model is not None else []
        if protected and named:
            raise AuthError(
                f"{len(protected)} operation(s) in the spec declare security, and --auth gave "
                f"the default identity no credential: --identity names only the others. {FORMS}"
            )
        if protected:
            raise AuthError(
                f"{len(protected)} operation(s) in the spec declare security, and no credential "
                f"was given. {FORMS}; or pass --no-auth to run without credentials"
            )
        if not named:
            return None
    ask = (env, model, target, timeout, scopes, token_origin)
    try:
        default = (
            _credentials(values, *ask, files.get(DEFAULT_IDENTITY))
            if values
            else Auth({}, {}, frozenset(), ())
        )
    except AuthError as exc:
        if not named:  # one identity needs no name to tell which one failed
            raise
        raise AuthError(f"identity {DEFAULT_IDENTITY}: {exc}") from exc
    others: dict[str, Auth] = {}
    for name, own in named.items():
        try:
            found = _credentials(own, *ask, files.get(name))
        except AuthError as exc:
            raise AuthError(f"identity {name}: {exc}") from exc
        uses = tuple(u.model_copy(update={"identity": name}) for u in found.uses)
        others[name] = replace(found, uses=uses)
    return replace(default, identities=others)


def check_identity_name(name: str) -> str:
    """`name` itself, if `--identity` can take it. The access file takes the same names, and also
    "default", which it may list as allowed."""
    if not IDENTITY_NAME.match(name) or name == DEFAULT_IDENTITY:
        raise AuthError(
            "an identity name is lower-case letters, digits, - and _, starts with a letter, "
            f"and is not {DEFAULT_IDENTITY!r}"
        )
    return name


def parse_identities(values: Sequence[str]) -> dict[str, list[str]]:
    """`--identity NAME=<an --auth value>` as name -> the --auth values, in the order given."""
    named: dict[str, list[str]] = {}
    for value in values:
        name, separator, rest = value.partition("=")
        if not separator or not rest or not IDENTITY_NAME.match(name) or name == DEFAULT_IDENTITY:
            raise AuthError(IDENTITY_FORM)
        named.setdefault(name, []).append(rest)
    return named


def parse_setups(values: Sequence[str]) -> dict[str, str]:
    """`--setup [NAME=]FILE` as identity -> file path. A value starts with a name only when what
    precedes its first `=` is an identity name (or `default`), so a path may hold `=`."""
    files: dict[str, str] = {}
    for value in values:
        name, separator, rest = value.partition("=")
        if separator and IDENTITY_NAME.match(name):
            path = rest
        else:
            name, path = DEFAULT_IDENTITY, value
        if not path:
            raise AuthError("--setup takes [IDENTITY=]FILE, with the path of a setup file")
        if name in files:
            raise AuthError(f"--setup names identity {name} twice")
        files[name] = path
    return files


def _is_oauth(value: str) -> bool:
    return value.partition("=")[0].startswith("oauth2-")


def _is_file_login(value: str) -> bool:
    # What follows the first = is a path, which may hold = and : itself.
    return value.partition("=")[0] == "login"


def _is_login(value: str) -> bool:
    return _is_oauth(value) or _is_file_login(value)


def _credentials(
    values: Sequence[str],
    environ: Mapping[str, str],
    model: ServiceModel | None,
    target: str | None,
    timeout: float,
    scopes: Sequence[str],
    token_origin: str | None,
    setup_path: str | None = None,
) -> Auth:
    """One identity's credentials: the fixed ones, and the token its login gives, if any."""
    logins = [v for v in values if _is_login(v)]
    fixed = parse_auth([v for v in values if v not in logins], environ)
    if not logins:
        if setup_path is not None:
            raise AuthError("--setup needs a login (an OAuth2 flow or a login file) to retry")
        return fixed
    setup = _prepare_setup(setup_path, environ, target, timeout) if setup_path else None
    return _with_login(fixed, logins, environ, model, target, timeout, scopes, token_origin, setup)


def _with_login(
    fixed: Auth,
    logins: list[str],
    environ: Mapping[str, str],
    model: ServiceModel | None,
    target: str | None,
    timeout: float,
    scopes: Sequence[str],
    token_origin: str | None,
    setup: _Setup | None = None,
) -> Auth:
    """`fixed` plus the token a login gives, fetched now so a refusal stops the run.

    The login is an OAuth2 flow the spec declares, or `login=FILE`, which goes to
    `_with_file_login`. With `setup`, a refused login is tried again after the setup request."""
    if len(logins) > 1:
        raise AuthError("--auth gives a login twice: a run carries one token")
    if _is_file_login(logins[0]):
        return _with_file_login(fixed, logins[0].partition("=")[2], environ, target, timeout, setup)
    if any(name.lower() == "authorization" for name in fixed.headers):
        raise AuthError("--auth gives Authorization twice")
    if model is None or target is None:
        raise AuthError("an OAuth2 login needs --spec, to find the token URL, and --target")
    if not all(_SCOPE.match(scope) for scope in scopes):
        raise AuthError("--scope holds a value that is not a scope name")
    named = _named_origin(token_origin) if token_origin is not None else None
    kind, picked, variables = _parse_login(logins[0])
    flow = _LOGIN_FLOWS[kind][1]
    first, second = (_read(variable, environ) for variable in variables)
    scheme, token_url = _token_endpoint(model, flow, picked)
    try:
        url = urljoin(target.rstrip("/") + "/", token_url)  # a token URL may be relative
        permitted = {origin_of(target)} | ({origin_of(named)} if named else set())
        allowed = origin_of(url) in permitted
    except ValueError as exc:  # the spec is untrusted: a bad bracket or port is not a URL
        raise AuthError("the spec's token URL is not a valid URL") from exc
    if not allowed and named:
        raise AuthError("the spec's token URL is on neither the target's origin nor --token-origin")
    if not allowed:
        raise AuthError(
            "the spec's token URL is not on the target's origin, and a login may only go "
            "to the target unless the run names another origin with --token-origin"
        )
    form = {"grant_type": "password" if flow == "password" else "client_credentials"}
    basic: tuple[str, str] | None = None
    if flow == "password":
        form |= {"username": first, "password": second}
    else:
        if ":" in first:
            raise AuthError(f"the client id in {variables[0]} holds a colon, which basic forbids")
        basic = (first, second)
    if scopes:
        form["scope"] = " ".join(scopes)
    login = Login(url, form, basic, timeout, frozenset({first, second}))
    created = _login_or_set_up(login, setup)
    use = AuthUse(
        scheme=kind,
        variables=_with_setup_variables(variables, setup),
        name=scheme,
        token_origin=named,
        provisioned=created,
    )
    return Auth(fixed.headers, fixed.params, fixed.secrets, (*fixed.uses, use), login)


@dataclass
class _Setup:
    """The request that makes a test user. Its body is filled in from the environment only when
    it is sent, so a run whose user exists needs none of the variables that only it names."""

    url: str
    template: Any
    environ: Mapping[str, str] = field(repr=False)  # the whole environment: never printed
    timeout: float
    used: dict[str, str] = field(
        default_factory=dict, repr=False
    )  # the variables the sent body named

    def sent_values(self) -> set[str]:
        """What the request carried, as text and as JSON would spell it, to be masked."""
        return {*self.used.values(), *(json.dumps(v)[1:-1] for v in self.used.values())}

    def send(self) -> tuple[int, str]:
        """(status, what the service said) of the signup request.

        What it said is returned only for a refusal, masked and cut short. A success reply is
        never quoted: it may carry the new user's session token, and a message goes to a log.
        """
        self.used.clear()
        body = _fill(self.template, self.environ, self.used)
        status, reply = _post(
            self.url,
            self.timeout,
            "setup",
            content=_json_content(body, "setup"),
            headers={"Content-Type": "application/json"},
        )
        if 200 <= status < 300:
            return status, ""
        text = reply.decode("utf-8", errors="replace")
        # Masked first, while a value with a character that does not print still matches.
        masked = mask_prose(text, self.sent_values())
        shown = "".join(c if c.isprintable() else " " for c in masked)
        shown = shown[:MAX_SHOWN_REPLY] + ("..." if len(shown) > MAX_SHOWN_REPLY else "")
        return status, f" ({shown.strip()})" if shown.strip() else ""


def _prepare_setup(
    path: str, environ: Mapping[str, str], target: str | None, timeout: float
) -> _Setup:
    """The setup file at `path`, checked as a login file is. Its `${NAME}`s are filled in later,
    when the request is sent."""
    if target is None:
        raise AuthError("--setup needs --target")
    data = _login_file_json(path, "setup file")
    if set(data) != {"request", "body"}:
        raise AuthError("the setup file has exactly the keys 'request' and 'body'")
    if not isinstance(data["request"], str):
        raise AuthError("the setup file's request is a string")
    route = _route(data["request"], "setup file")
    _check_no_literal_secret(data["body"], None, "setup file")
    _check_placeholders(data["body"], "setup file")
    return _Setup(target.rstrip("/") + route, data["body"], environ, timeout)


def _with_setup_variables(variables: list[str], setup: _Setup | None) -> list[str]:
    """The variables a credential was read from, and those the setup request's body names."""
    return [*variables, *(name for name in (setup.used if setup else ()) if name not in variables)]


def _login_or_set_up(login: Login, setup: _Setup | None) -> bool:
    """Log in. When the service refuses with a 4xx and the identity has a setup file, send the
    setup request once and log in again. True when the setup request succeeded (a 2xx), so the
    run made the user; a setup the service refused (the user was there after all, and the first
    login was refused for another reason) is not recorded as one made.

    A refusal that is not a client error (a 5xx, no answer) says nothing about the user, so it
    stops the run as before. When the second login is refused too, the message holds all three
    statuses and what the service said to a refused setup request, so a person can tell a user
    that exists with another password from a setup request the service does not accept.
    """
    try:
        login.ensure()
        return False
    except LoginRefused as refused:
        if setup is None or not 400 <= refused.status < 500 or refused.status in (408, 429):
            raise
        first = refused.status
    status, said = setup.send()
    login.secrets |= setup.sent_values()
    made = 200 <= status < 300
    try:
        login.ensure()
    except LoginRefused as again:
        # A success may have made a user the run then cannot log in as: say so.
        left = ", so the service may now hold a new user" if made else ""
        raise AuthError(
            f"the login was refused with status {first}; the --setup request answered "
            f"{status}{said}{left}; the login was refused again with status {again.status}"
        ) from again
    return made


def _with_file_login(
    fixed: Auth,
    path: str,
    environ: Mapping[str, str],
    target: str | None,
    timeout: float,
    setup: _Setup | None = None,
) -> Auth:
    """`fixed` plus the token the service's own login endpoint gives, fetched now."""
    if not path:
        raise AuthError("--auth login= needs the path of a login file after its =")
    plan = _load_login_file(path)
    given = {name.lower() for name in fixed.headers}
    if any(name.lower() in given for name, _ in plan.headers):
        raise AuthError("the login file's header is also given by --auth")
    if target is None:
        raise AuthError("a login needs --target")
    # Every body is filled once now (the refresh's too, which would otherwise fail only when the
    # token is due, and be answered by a login again), so an unset variable stops the run before
    # any request and the values sent are known (to be masked). A `{name}` is kept as it is, to be
    # filled in a login.
    used: dict[str, str] = {}
    keep = {name: "{" + name + "}" for name in plan.captures} if plan.substitutes else None
    for step in (*plan.steps, *([plan.refresh] if plan.refresh is not None else [])):
        _fill(step.body, environ, used, keep)
    # What may come back in a reply: as JSON spells it, and as a form encodes it.
    sent = {
        *used.values(),
        *(json.dumps(v)[1:-1] for v in used.values()),
        *(quote_plus(v) for v in used.values()),
        *(quote(v, safe="") for v in used.values()),
    }
    # The target carries the base path the spec's servers give, as it does for every test.
    login = FileLogin(target.rstrip("/"), plan, environ, timeout, frozenset(sent))
    created = _login_or_set_up(login, setup)
    use = AuthUse(
        scheme="login", variables=_with_setup_variables(list(used), setup), provisioned=created
    )
    return Auth(fixed.headers, fixed.params, fixed.secrets, (*fixed.uses, use), login)


def login_file_requests(path: str) -> tuple[tuple[str, str], ...]:
    """(method, path under the target's base path) of every request a login file sends, in order,
    once the file is checked as `--auth login=FILE` checks it. For a tool that must know which
    requests are the run's own login (each step of one, a GET that fetches a CSRF cookie too, and
    the refresh's request, which is sent when a token is about to expire)."""
    plan = _load_login_file(path)
    return tuple(
        (s.method, s.path) for s in (*plan.steps, *([plan.refresh] if plan.refresh else []))
    )


@dataclass(frozen=True)
class _Step:
    """One request of a login: what it sends, the statuses that mean it worked, what it gives."""

    method: str  # "GET" or "POST"
    path: str
    body: Any  # None for a GET
    format: str  # "json" or "form"
    ok: tuple[int, ...]  # the statuses that mean it worked; empty is any 2xx
    captures: dict[str, str]  # name -> a JSON pointer, `header:NAME` or `cookie:NAME`
    headers: tuple[tuple[str, str], ...]  # sent with this request, from earlier captures

    def reads_json(self) -> bool:
        """Whether the reply must be JSON: a capture points into its body."""
        return any(
            not source.startswith(("header:", "cookie:")) for source in self.captures.values()
        )


@dataclass(frozen=True)
class _LoginFile:
    """What a login file says, checked; bodies still hold their `${NAME}` placeholders.

    The older form (`token` and `header`) is read as one capture, `token`, and one header, and a
    file with `capture` and `headers` is one step. The `steps` form is several.
    """

    steps: tuple[_Step, ...]  # run in order, in one client, so its cookies carry over
    headers: tuple[tuple[str, str], ...]  # sent with every request after the login
    expires_in: str | None  # a pointer into the last step's reply
    substitutes: bool  # `{name}` in a body is an earlier capture (the steps form only)
    refresh: _Step | None = None  # sent instead of the steps when the token runs out

    @property
    def captures(self) -> dict[str, str]:
        return {name: source for step in self.steps for name, source in step.captures.items()}


_LOGIN_KEYS = ("request", "body", "token", "header")  # the older form; `expires_in` may follow
_LOGIN_NEW_KEYS = ("request", "body", "capture", "headers")  # the form with named captures
_LOGIN_OPTIONAL = ("expires_in", "format", "ok")
_POINTER_MESSAGE = (
    "the login file's token, capture and expires_in are JSON pointers (RFC 6901); a capture may "
    "also be header:NAME or cookie:NAME"
)
_TEMPLATE_NAME = re.compile(r"\{([A-Za-z][A-Za-z0-9_]{0,30})\}")
_CAPTURE_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_]{0,30}\Z")
_COOKIE_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,100}\Z")
# Headers that carry a credential by their name, beside the names `_CREDENTIAL_KEY` finds.
_CREDENTIAL_HEADERS = {"authorization", "cookie", "proxy-authorization"}
# Headers a login file may not set: the client sets them, and a wrong one breaks every request.
_HEADERS_NOT_SET = {"accept-encoding", "content-length", "host", "transfer-encoding"}
_LOGIN_PATH = re.compile(r"/[A-Za-z0-9._~!$&'()*+,;=:@%/-]{0,500}\Z")  # RFC 3986 path characters
_PLACEHOLDER = re.compile(r"\$\{([^}]{0,100})\}")
_MISSING = object()


def _method_route(request: str, kind: str, methods: tuple[str, ...]) -> tuple[str, str]:
    """The method and path of a file's `"POST /path"` request: under the target, never another
    host."""
    method, _, route = request.partition(" ")
    if (
        method not in methods
        or not _LOGIN_PATH.match(route)
        or route.startswith("//")
        or {".", ".."} & set(route.split("/"))
    ):
        raise AuthError(
            f"the {kind}'s request is not {' or '.join(methods)} and a path that starts with /: "
            "no scheme, host, query or fragment"
        )
    return method, route


def _route(request: str, kind: str) -> str:
    """The path of a file's `"POST /path"` request (a setup file's, or a login file's)."""
    return _method_route(request, kind, ("POST",))[1]


def _load_login_file(path: str) -> _LoginFile:
    """The login file at `path`: a regular file, small, a JSON object of the known keys only.

    No message quotes the path or anything the file holds: it describes a credential's use.
    """
    data = _login_file_json(path)
    if "steps" in data:
        return _load_steps(data)
    named = "capture" in data or "headers" in data  # the form with named captures
    if named and ("token" in data or "header" in data):
        raise AuthError("the login file gives token and header, or capture and headers, not both")
    for key in _LOGIN_NEW_KEYS if named else _LOGIN_KEYS:
        if key not in data:
            raise AuthError(f"the login file has no {key!r}")
    known = {*(_LOGIN_NEW_KEYS if named else _LOGIN_KEYS), *_LOGIN_OPTIONAL}
    if set(data) - known:
        raise AuthError("the login file has a key it does not know")
    texts = [data[k] for k in ("request", "token", "header", "expires_in", "format") if k in data]
    if not all(isinstance(v, str) for v in texts):
        raise AuthError(
            "the login file's request, token, header, expires_in and format are strings"
        )
    route = _route(data["request"], "login file")
    form = data.get("format", "json")
    if form not in ("json", "form"):
        raise AuthError("the login file's format is json or form")
    if form == "form":
        _check_flat_form(data["body"])
    ok = _parse_ok(data.get("ok", []))
    if named:
        captures, headers = _named_shape(data)
    else:
        captures, headers = {"token": data["token"]}, (_older_header(data["header"]),)
    for source in captures.values():
        _check_source(source)
    if "expires_in" in data and not _valid_pointer(data["expires_in"]):
        raise AuthError(_POINTER_MESSAGE)
    _check_no_literal_secret(data["body"])
    _check_placeholders(data["body"], "login file")
    step = _Step("POST", route, data["body"], form, ok, captures, ())
    return _LoginFile((step,), headers, data.get("expires_in"), False)


_STEP_KEYS = {"request", "body", "format", "ok", "capture", "headers"}
_BODY_NAME = re.compile(r"(?<!\$)\{([A-Za-z][A-Za-z0-9_]{0,30})\}")


def _load_steps(data: dict[str, Any]) -> _LoginFile:
    """The `steps` form: requests that run in order in one client (its cookies carry over),
    each able to use what the earlier ones captured, then the headers every later request gets.

    Checked together before any request: a `{name}` is captured by an earlier step, a name is
    captured once, and every capture is used by a later step or by the final headers.
    """
    for key in ("steps", "headers"):
        if key not in data:
            raise AuthError(f"the login file has no {key!r}")
    if set(data) - {"steps", "headers", "expires_in", "refresh"}:
        raise AuthError("the login file has a key it does not know")
    lifetime = data.get("expires_in")
    if lifetime is not None and not isinstance(lifetime, str):
        raise AuthError(
            "the login file's request, token, header, expires_in and format are strings"
        )
    if lifetime is not None and not _valid_pointer(lifetime):
        raise AuthError(_POINTER_MESSAGE)
    raw = data["steps"]
    if (
        not isinstance(raw, list)
        or not 0 < len(raw) <= 5
        or not all(isinstance(s, dict) for s in raw)
    ):
        raise AuthError("the login file's steps are a list of 1 to 5 objects")
    known: set[str] = set()  # captured by the steps so far
    used: set[str] = set()
    steps: list[_Step] = []
    for item in raw:
        step = _load_step(item, known, used)
        known |= set(step.captures)
        steps.append(step)
    headers = _headers_list(data["headers"], known)
    used |= {n for _, template in headers for n in _TEMPLATE_NAME.findall(template)}
    if not known:  # a login that gives nothing to send would have nothing to be logged in with
        raise AuthError("the login file captures nothing")
    refresh = _load_refresh(data["refresh"], known, used) if "refresh" in data else None
    if refresh is not None and lifetime is None:  # a token is due only by `expires_in`
        raise AuthError("the login file has a refresh but no expires_in, so it would never run")
    if known - used:
        raise AuthError("the login file captures a value that nothing uses")
    return _LoginFile(tuple(steps), headers, lifetime, True, refresh)


def _load_refresh(item: Any, known: set[str], used: set[str]) -> _Step:
    """The `refresh` request: one step that may use any value the login captured and gives new
    values for some of them (it must give at least one). What it does not give stays as it was."""
    if not isinstance(item, dict):
        raise AuthError("the login file's refresh is an object")
    step = _load_step(item, known, used, again=True)
    if not step.captures:
        raise AuthError("the login file's refresh captures nothing")
    return step


def _load_step(
    item: dict[str, Any], earlier: set[str], used: set[str], again: bool = False
) -> _Step:
    """One step of the `steps` form, checked against the names the steps before it captured.
    With `again` (the refresh), its captures are names the login already has."""
    if set(item) - _STEP_KEYS:
        raise AuthError("the login file has a key it does not know")
    if "request" not in item:
        raise AuthError("the login file has no 'request'")
    if not isinstance(item["request"], str) or not isinstance(item.get("format", ""), str):
        raise AuthError(
            "the login file's request, token, header, expires_in and format are strings"
        )
    method, route = _method_route(item["request"], "login file", ("GET", "POST"))
    form = item.get("format", "json")
    if form not in ("json", "form"):
        raise AuthError("the login file's format is json or form")
    body: Any = None
    if method == "POST":
        body = item.get("body", {})
        if form == "form":
            _check_flat_form(body)
        _check_no_literal_secret(body, None, "login file", _WHOLE_STEP_PLACEHOLDER)
        _check_placeholders(body, "login file")
        names = _body_names(body)
        if not names <= earlier:
            raise AuthError("the login file's body holds a {name} that no earlier step captured")
        used |= names
    elif "body" in item or "format" in item:
        raise AuthError("the login file's GET step has no body or format")
    captures = _step_captures(item.get("capture", {}), earlier, again)
    sent = _headers_list(item["headers"], earlier) if "headers" in item else ()
    used |= {n for _, template in sent for n in _TEMPLATE_NAME.findall(template)}
    return _Step(method, route, body, form, _parse_ok(item.get("ok", [])), captures, sent)


def _step_captures(capture: Any, earlier: set[str], again: bool = False) -> dict[str, str]:
    """A step's `capture`: up to 10 names, each mapped to a source. New names, or with `again`
    (a refresh) names the login already has."""
    if (
        not isinstance(capture, dict)
        or len(capture) > 10
        or not all(_CAPTURE_NAME.match(k) and isinstance(v, str) for k, v in capture.items())
    ):
        raise AuthError("the login file's capture is an object of up to 10 names, each a string")
    if again and not set(capture) <= earlier:
        raise AuthError("the login file's refresh captures a name the login does not")
    if not again and set(capture) & earlier:
        raise AuthError("the login file captures a name twice")
    for source in capture.values():
        _check_source(source)
    return dict(capture)


def _body_names(value: Any) -> set[str]:
    """The `{name}`s a step's body holds, in its keys and strings (not `${NAME}`)."""
    if isinstance(value, str):
        return set(_BODY_NAME.findall(value))
    if isinstance(value, list):
        return {n for item in value for n in _body_names(item)}
    if isinstance(value, dict):
        return {n for k, v in value.items() for n in _body_names(k) | _body_names(v)}
    return set()


def _check_flat_form(body: Any) -> None:
    """A form body is one level of text and numbers: it is sent URL-encoded."""
    if not isinstance(body, dict) or not all(
        isinstance(v, str | int | float) and not isinstance(v, bool) for v in body.values()
    ):
        raise AuthError("the login file's form body is a flat object of strings and numbers")
    try:  # a lone surrogate escape ("\ud800") parses, and cannot be URL-encoded
        for key, value in body.items():
            key.encode("utf-8")
            if isinstance(value, str):
                value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise AuthError("the login file's form body cannot be sent as text") from exc


def _parse_ok(value: Any) -> tuple[int, ...]:
    """The statuses that mean a login worked, 200 to 399 (redirects are not followed, and a
    cookie login often answers 302). Empty means any 2xx."""
    if (
        not isinstance(value, list)
        or len(value) > 10
        or not all(
            isinstance(s, int) and not isinstance(s, bool) and 200 <= s <= 399 for s in value
        )
    ):
        raise AuthError("the login file's ok is a list of at most 10 statuses from 200 to 399")
    return tuple(value)


def _older_header(text: str) -> tuple[str, str]:
    """The `header` of the older form: a name, a colon and a template that holds {token} once."""
    name, _, template = text.partition(":")
    template = template.lstrip(" ")
    if not _HEADER.match(name) or name.lower() in _HEADERS_NOT_SET:
        raise AuthError("the login file's header does not start with a header name and a colon")
    if template.count("{token}") != 1 or not template.isascii() or not template.isprintable():
        raise AuthError(
            "the login file's header must hold {token} once and be printable ASCII on one line"
        )
    return name, template


def _named_shape(data: dict[str, Any]) -> tuple[dict[str, str], tuple[tuple[str, str], ...]]:
    """`capture` (name -> source) and `headers` (templates that use the names), checked
    against each other: every {name} is captured, every capture is used, no header twice."""
    capture, headers = data["capture"], data["headers"]
    if (
        not isinstance(capture, dict)
        or not 0 < len(capture) <= 10
        or not all(_CAPTURE_NAME.match(k) and isinstance(v, str) for k, v in capture.items())
    ):
        raise AuthError(
            "the login file's capture is an object of 1 to 10 names, each a string source"
        )
    parsed = _headers_list(headers, set(capture))
    used = {n for _, template in parsed for n in _TEMPLATE_NAME.findall(template)}
    if set(capture) - used:
        raise AuthError("the login file captures a value that no header uses")
    return dict(capture), parsed


def _headers_list(headers: Any, names: set[str]) -> tuple[tuple[str, str], ...]:
    """A `headers` list: 1 to 10 `"Name: template"` strings that use only `names`, none twice."""
    if (
        not isinstance(headers, list)
        or not 0 < len(headers) <= 10
        or not all(isinstance(h, str) for h in headers)
    ):
        raise AuthError("the login file's headers are a list of 1 to 10 strings")
    parsed = tuple(_header_template(text, names) for text in headers)
    given = [name.lower() for name, _ in parsed]
    if len(set(given)) != len(given):
        raise AuthError("the login file's headers give a header twice")
    return parsed


def _header_template(text: str, names: set[str]) -> tuple[str, str]:
    name, _, template = text.partition(":")
    template = template.lstrip(" ")
    if not _HEADER.match(name) or name.lower() in _HEADERS_NOT_SET:
        raise AuthError("the login file's header does not start with a header name and a colon")
    if not template.isascii() or not template.isprintable():
        raise AuthError("the login file's header must be printable ASCII on one line")
    found = set(_TEMPLATE_NAME.findall(template))
    if not found <= names:
        raise AuthError("the login file's header holds a {name} that is not captured")
    if not found and (_CREDENTIAL_KEY.search(name) or name.lower() in _CREDENTIAL_HEADERS):
        # A header that carries a credential would have to hold it in the file. One that does
        # not (`X-Requested-With: XMLHttpRequest`) may be constant.
        raise AuthError(
            "the login file's header holds no {name}: a secret is captured, not written"
        )
    return name, template


def _check_source(source: str) -> None:
    """A capture's source is a JSON pointer, `header:NAME` or `cookie:NAME`: refused when it is
    none of them. (The lifetime's source, `expires_in`, is only a pointer.)"""
    kind, _, key = source.partition(":")
    if kind == "header" and key:
        ok = bool(_HEADER.match(key))
    elif kind == "cookie" and key:
        ok = bool(_COOKIE_NAME.match(key))
    else:
        ok = _valid_pointer(source)
    if not ok:
        raise AuthError(_POINTER_MESSAGE)


def _refuse_constant(name: str, kind: str = "login file") -> Any:
    """`NaN` and `Infinity` parse as floats but are not JSON: httpx will not send them, and the
    run would end in a traceback at the first request instead of this refusal."""
    raise AuthError(f"the {kind} holds {name}, which is not JSON")


def _finite_float(text: str, kind: str = "login file") -> float:
    """A number such as `1e999` parses to infinity, which httpx will not send either."""
    number = float(text)
    if not math.isfinite(number):
        raise AuthError(f"the {kind} holds a number too large for JSON")
    return number


def _login_file_json(path: str, kind: str = "login file") -> dict[str, Any]:
    """The JSON object in `path`, which is `kind` (a login file, or a setup file) in messages."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        with os.fdopen(os.open(path, flags), "rb") as handle:
            if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
                raise AuthError(f"the {kind} is not a regular file")
            raw = handle.read(MAX_LOGIN_FILE_BYTES + 1)
    except (OSError, ValueError) as exc:  # missing, a symlink (O_NOFOLLOW), a NUL in the path
        raise AuthError(f"the {kind} cannot be read ({type(exc).__name__})") from exc
    if len(raw) > MAX_LOGIN_FILE_BYTES:
        raise AuthError(f"the {kind} is larger than {MAX_LOGIN_FILE_BYTES // 1024} KiB")
    try:
        data = json.loads(
            raw.decode("utf-8"),
            parse_constant=lambda name: _refuse_constant(name, kind),
            parse_float=lambda text: _finite_float(text, kind),
        )
    except (ValueError, RecursionError) as exc:  # UnicodeDecodeError is a ValueError
        raise AuthError(f"the {kind} is not UTF-8 JSON") from exc
    if not isinstance(data, dict):
        raise AuthError(f"the {kind} is not a JSON object")
    if _depth(data) > MAX_LOGIN_FILE_DEPTH:
        raise AuthError(f"the {kind} nests deeper than {MAX_LOGIN_FILE_DEPTH} levels")
    return data


def _depth(value: Any) -> int:
    """How deeply `value` nests, counted with a stack: a file of a few hundred levels fits the
    size cap and the JSON parser, and must not overflow the interpreter's own stack here."""
    deepest = 0
    stack = [(value, 0)]
    while stack:
        item, depth = stack.pop()
        if isinstance(item, dict | list):
            depth += 1
            deepest = max(deepest, depth)
            stack.extend(
                (child, depth) for child in (item.values() if isinstance(item, dict) else item)
            )
    return deepest


_CREDENTIAL_KEY = re.compile(
    r"pass|pwd|(?<![a-z])(?:pw|pin)(?![a-z])|otp|secret|token|credential|jwt|assertion"
    r"|(?:api|access|private)[_\- ]?key",
    re.IGNORECASE,
)
_WHOLE_PLACEHOLDER = re.compile(r"\$\{[^}]{0,100}\}\Z")


_WHOLE_STEP_PLACEHOLDER = re.compile(
    r"(?:\$\{[^}]{0,100}\}|\{[A-Za-z][A-Za-z0-9_]{0,30}\})\Z"
)  # `${NAME}`, or in the steps form a `{name}` an earlier step captured


def _check_no_literal_secret(
    value: Any,
    under: str | None = None,
    kind: str = "login file",
    whole: re.Pattern[str] = _WHOLE_PLACEHOLDER,
) -> None:
    """Refuse a literal string or number under a key that names a credential: a secret belongs
    in the environment, where it is masked, not in the file. A value that is wholly one
    `${NAME}` is the way to give one (and, in the steps form, a `{name}` an earlier step
    captured: `whole` says which). Only the key's name is ever shown."""
    if isinstance(value, dict):
        for key, child in value.items():
            under_key = key if _CREDENTIAL_KEY.search(key) else under
            _check_no_literal_secret(child, under_key, kind, whole)
    elif isinstance(value, list):
        for child in value:
            _check_no_literal_secret(child, under, kind, whole)
    elif (
        under is not None
        and isinstance(value, str | int | float)
        and not isinstance(value, bool)
        and not (isinstance(value, str) and whole.match(value))
    ):
        raise AuthError(
            f"the {kind}'s body holds a literal value under {under!r}, which looks like "
            "a credential: give it as ${VARIABLE} so it is read from the environment"
        )


_STEP_PLACEHOLDER = re.compile(r"\$\{([^}]{0,100})\}|(?<!\$)\{([A-Za-z][A-Za-z0-9_]{0,30})\}")


def _fill(
    value: Any,
    environ: Mapping[str, str],
    used: dict[str, str],
    captured: Mapping[str, str] | None = None,
) -> Any:
    """`value` with each `${NAME}` in a string replaced by the variable NAME, in one pass.

    The replacement is done on the parsed value, never on the text, so what a variable holds
    cannot change the structure, and is not looked at for placeholders again. The names were
    checked with the file (`_check_placeholders`), before any variable is read.

    With `captured` (the steps form), a `{name}` that is one of its names is replaced in the same
    pass, so a value a reply gave is never read as a `${NAME}`, nor a variable as a `{name}`.
    """
    if isinstance(value, str):
        if captured is None:
            return _PLACEHOLDER.sub(lambda match: _expand(match.group(1), environ, used), value)

        def one(match: re.Match[str]) -> str:
            if match.group(1) is not None:
                return _expand(match.group(1), environ, used)
            return captured.get(match.group(2), match.group(0))

        return _STEP_PLACEHOLDER.sub(one, value)
    if isinstance(value, list):
        return [_fill(item, environ, used, captured) for item in value]
    if isinstance(value, dict):
        return {
            _fill(k, environ, used, captured): _fill(v, environ, used, captured)
            for k, v in value.items()
        }
    return value


def _check_placeholders(value: Any, kind: str) -> None:
    """Refuse a `${...}` that does not name a variable, without reading any: the file's form is
    checked before the run, and the variables when they are needed."""
    if isinstance(value, str):
        for name in _PLACEHOLDER.findall(value):
            if not _VARIABLE.match(name):
                raise AuthError(f"the {kind}'s body holds a ${{...}} that does not name a variable")
    elif isinstance(value, list):
        for item in value:
            _check_placeholders(item, kind)
    elif isinstance(value, dict):
        for key, item in value.items():
            _check_placeholders(key, kind)
            _check_placeholders(item, kind)


def _expand(name: str, environ: Mapping[str, str], used: dict[str, str]) -> str:
    used[name] = _read(name, environ)
    return used[name]


def _valid_pointer(pointer: str) -> bool:
    """RFC 6901: empty, or segments after a `/`, where `~` only starts `~0` or `~1`."""
    return (
        len(pointer) <= 200
        and pointer.isascii()
        and pointer.isprintable()
        and (pointer == "" or pointer.startswith("/"))
        and not re.search(r"~(?![01])", pointer)
    )


def _find(data: Any, pointer: str) -> Any:
    """What the JSON pointer names in `data`, or `_MISSING`."""
    for part in pointer.split("/")[1:]:
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(data, dict) and key in data:
            data = data[key]
        elif (
            isinstance(data, list)
            and key.isascii()
            and key.isdigit()
            and (key == "0" or not key.startswith("0"))
            and int(key) < len(data)
        ):
            data = data[int(key)]
        else:
            return _MISSING
    return data


def _refuse_login_options(scopes: Sequence[str], token_origin: str | None) -> None:
    """--scope and --token-origin only mean something to an OAuth2 login: refuse them without one,
    so a run never goes on as if it had asked for something it did not."""
    # `is not None` for the origin: an empty value is still one the run was given.
    for given, option in ((bool(scopes), "--scope"), (token_origin is not None, "--token-origin")):
        if given:
            raise AuthError(f"{option} needs an --auth oauth2-password or oauth2-client login")


def _named_origin(value: str) -> str:
    """The origin a `--token-origin` names, as `scheme://host[:port]`, or an error.

    A login sends a password or a client secret, so the origin must be https, or http on this
    machine. The value is never printed back: it may hold a password in its user info.
    """
    try:
        parts = urlsplit(value)
        host = parts.hostname
        parts.port  # noqa: B018  (reading it validates the port; it raises for a bad one)
    except ValueError as exc:
        raise AuthError(_ORIGIN_FORM) from exc
    if (
        parts.scheme not in ("http", "https")
        or not host
        or parts.username is not None
        or parts.password is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise AuthError(_ORIGIN_FORM)
    if parts.scheme == "http" and host not in LOOPBACK_NAMES:
        raise AuthError(
            "--token-origin would send the login's credentials over plain http to a host that "
            "is not this machine; use https"
        )
    return f"{parts.scheme}://{parts.netloc.lower()}"


def _parse_login(value: str) -> tuple[AuthScheme, str | None, list[str]]:
    """(form, scheme named after `@` if any, environment variables) of an OAuth2 `--auth`."""
    kind, separator, rest = value.partition("=")
    base, at, picked = kind.partition("@")
    if not separator or not rest:
        raise AuthError(_NO_VARIABLE)
    if base not in _LOGIN_FLOWS:
        raise AuthError(_BAD_KIND)
    if at and not _SCHEME_NAME.match(picked):
        raise AuthError(_BAD_SCHEME_NAME)
    return _LOGIN_FLOWS[base][0], picked or None, _checked_variables(rest.split(":"), base)


def _token_endpoint(model: ServiceModel, flow: str, picked: str | None) -> tuple[str, str]:
    """(scheme name, token URL) of the spec's OAuth2 scheme with this flow."""
    found = {
        name: scheme.flows[flow].token_url
        for name, scheme in model.security_schemes.items()
        if scheme.type == "oauth2" and flow in scheme.flows and scheme.flows[flow].token_url
    }
    if picked is not None:
        url = found.get(picked)
        if url is None:
            raise AuthError(f"the spec has no OAuth2 {flow} scheme with a token URL named {picked}")
        return picked, url
    if not found:
        raise AuthError(f"the spec declares no OAuth2 {flow} flow with a token URL to log in to")
    if len(found) > 1:
        names = ", ".join(ascii(name) for name in sorted(found))
        raise AuthError(
            f"the spec declares several OAuth2 {flow} schemes ({names}); name one with @"
        )
    ((name, url),) = found.items()
    return name, str(url)


def _read_capped(response: httpx.Response) -> bytes:
    """The reply body, refused above a size: a token endpoint's reply is small."""
    # Reading decodes a compressed body, so its size would not be bounded by the cap below.
    if response.headers.get("content-encoding", "identity").lower() != "identity":
        raise AuthError("the login reply is compressed, and Hermetic asked for it not to be")
    chunks: list[bytes] = []
    size = 0
    for chunk in response.iter_bytes():
        size += len(chunk)
        if size > MAX_LOGIN_BYTES:
            raise AuthError(f"the login reply is larger than {MAX_LOGIN_BYTES // 1024} KiB")
        chunks.append(chunk)
    return b"".join(chunks)


def _error_code(body: bytes) -> str:
    """` (invalid_grant)` when the reply names an RFC 6749 error, else nothing: never a body."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError):
        return ""
    code = data.get("error") if isinstance(data, dict) else None
    return f" ({code})" if isinstance(code, str) and _ERROR_CODE.match(code) else ""


def _token_from(body: bytes) -> tuple[str, float | None]:
    """(access token, seconds it lasts or None) from a token reply, which must be a bearer."""
    try:
        data = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise AuthError("the login reply is not JSON") from exc
    if not isinstance(data, dict):
        raise AuthError("the login reply is not a JSON object")
    token = data.get("access_token")
    if not isinstance(token, str) or not token:
        raise AuthError("the login reply has no access_token")
    kind = data.get("token_type")
    if not isinstance(kind, str) or kind.lower() != "bearer":
        raise AuthError("the login reply is not a bearer token")
    if not is_header_token(token) or len(token) < MIN_MASKED_LENGTH:
        raise AuthError("the access token cannot be sent in a header or hidden in reports")
    expires = data.get("expires_in")
    if isinstance(expires, int | float) and not isinstance(expires, bool) and expires > 0:
        return token, float(min(expires, MAX_EXPIRES))
    return token, None


def _granted_from(body: bytes, requested: str | None) -> frozenset[str] | None:
    """The scopes of a token reply that `_token_from` accepted, or None when they are not known.

    A reply may leave `scope` out when it is what the login asked for (RFC 6749 section 5.1).
    A `scope` that is not a list of scope names is not trusted: it is treated as unknown. So is
    one that holds more than the login asked for, which a server that ignores the request may
    do. That is the only check there is: without `--scope` nothing was asked, and the server's
    own account of what it granted is taken as it stands.
    """
    data = json.loads(body)
    scope = data.get("scope", requested)
    if not isinstance(scope, str):
        return None
    names = scope.split()
    if not names or not all(_SCOPE.match(name) for name in names):
        return None
    if requested is not None and not set(names) <= set(requested.split()):
        return None
    return frozenset(names)


def _parse(value: str) -> tuple[AuthScheme, str | None, list[str]]:
    """(scheme, header or parameter name, environment variables) of one `--auth` value."""
    kind, separator, rest = value.partition("=")
    if not separator or not rest:
        raise AuthError(_NO_VARIABLE)  # the value is not echoed: it may be the secret itself
    word, colon, name = kind.partition(":")
    scheme = _FIXED.get(word)
    if scheme is None or bool(colon) != (scheme in _NAMES):
        raise AuthError(_BAD_KIND)
    if scheme in _NAMES and not _NAMES[scheme].match(name):
        raise AuthError(_BAD_NAME[scheme])
    return scheme, name or None, _checked_variables(rest.split(":"), scheme)


# The forms `_parse` reads, and the pattern of the name the two named ones take.
_FIXED: dict[str, AuthScheme] = {
    "bearer": "bearer",
    "basic": "basic",
    "header": "header",
    "query": "query",
}
_NAMES: dict[AuthScheme, re.Pattern[str]] = {"header": _HEADER, "query": _PARAMETER}


# How many variables each form reads, and how they are written.
_VARIABLES = {
    "bearer": (1, "VAR"),
    "basic": (2, "USER_VAR:PASS_VAR"),
    "header": (1, "VAR"),
    "query": (1, "VAR"),
    "oauth2-password": (2, "USER_VAR:PASS_VAR"),
    "oauth2-client": (2, "ID_VAR:SECRET_VAR"),
}


def _checked_variables(variables: list[str], form: str) -> list[str]:
    count, written = _VARIABLES[form]
    if len(variables) != count:
        raise AuthError(f"--auth {form} reads {written} after its =, {count} variable(s)")
    if not all(_VARIABLE.match(v) for v in variables):
        raise AuthError(_BAD_VARIABLE)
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
    try:
        value.encode()
    except UnicodeEncodeError:  # a lone surrogate: the shell held bytes that are not text
        raise AuthError(f"environment variable {variable} does not hold valid text") from None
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
