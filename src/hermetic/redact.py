"""Secret redaction for recorded requests and responses."""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Callable, Iterable, Iterator, Mapping
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from http.cookies import CookieError, SimpleCookie
from typing import Any, NamedTuple
from urllib.parse import (
    parse_qsl,
    quote,
    quote_plus,
    unquote,
    unquote_plus,
    urlencode,
    urlsplit,
    urlunsplit,
)

REDACTED = "[REDACTED]"
MAX_BODY_CHARS = 64 * 1024
NESTED_BODY = "<body omitted: nested too deeply to redact>"

_SENSITIVE_HEADERS = frozenset(
    {
        "authorization",
        "proxy-authorization",
        "cookie",
        "set-cookie",
        "x-api-key",
        "x-auth-token",
        "x-csrf-token",
        "x-xsrf-token",
    }
)
_SENSITIVE_KEY_PARTS = (
    "password",
    "passwd",
    "passphrase",
    "passcode",
    "pwd",
    "secret",
    "token",
    "apikey",
    "api_key",
    "api-key",
    "authorization",
    "credential",
    "private_key",
    "private-key",
    "privatekey",
    "access_key",
    "access-key",
    "accesskey",
    "cookie",
    "session",
    "subscription-key",
    "subscription_key",
    "functions-key",
    "authentication",
    "signature",
    "assertion",
)
# Too short to match as a fragment ("key" is inside "monkey" and "keyword").
_SENSITIVE_EXACT_KEYS = frozenset({"key", "sig", "jwt"})


def _is_sensitive_key(key: str) -> bool:
    lowered = key.lower()
    return lowered in _SENSITIVE_EXACT_KEYS or any(part in lowered for part in _SENSITIVE_KEY_PARTS)


def is_sensitive_header(name: str) -> bool:
    return name.lower() in _SENSITIVE_HEADERS or _is_sensitive_key(name)


_URL_HEADERS = frozenset({"location", "content-location"})
_REFRESH_URL = re.compile(r"(url\s*=\s*)(\S+)", re.IGNORECASE)


def _redact_header(name: str, value: str) -> str:
    lowered = name.lower()
    if is_sensitive_header(name):
        return REDACTED
    if lowered in _URL_HEADERS:
        return redact_url(value)
    if lowered == "refresh":  # "0; url=https://..."
        return _REFRESH_URL.sub(lambda m: m.group(1) + redact_url(m.group(2)), value)
    return value


def redact_headers(headers: Mapping[str, str]) -> dict[str, str]:
    return {name: _redact_header(name, value) for name, value in headers.items()}


# A request extension: values a generated check made up as secrets (a sign-up's password), which
# the recorder masks as credentials before it keeps the exchange.
SECRETS_MARK = "hermetic_secrets"
MIN_MASKED_LENGTH = 4  # shorter values would mangle the text they are replaced in
# A value read from a credential-like field of a body or a query string is masked in that
# field whatever its length. Elsewhere in a request or response it is masked only from this
# length on, because a short one is more often data that happens to match (a test that sends
# the password "12345" and the phone number "12345"). Eight is the shortest password NIST SP
# 800-63B lets a service accept, and the tokens and session ids such a field carries are
# longer still. Free text masks a shorter one too, as a whole word (`mask_prose`).
MIN_LEARNED_LENGTH = 8


@dataclass
class Secrets:
    """Values to mask, kept apart by how sure Hermetic is that they are credentials.

    `credentials` are the run's own (configured, or a token its login received) and the values
    of credential headers, cookies and URL user info: they are masked wherever they appear,
    from `MIN_MASKED_LENGTH` on. `learned` are the values of credential-like fields of a JSON
    or form body and of a query string, which a test often makes up (`"password": "wrong"`):
    the field itself is always masked, but elsewhere such a value is masked only from
    `MIN_LEARNED_LENGTH` on, or as a whole word in free text (`mask_prose`). A test id is
    masked only in its parametrize part, as free text (`mask_test_id`). A value in both sets
    is a credential.
    """

    credentials: set[str] = field(default_factory=set)
    learned: set[str] = field(default_factory=set)

    def __or__(self, other: Secrets) -> Secrets:
        return Secrets(self.credentials | other.credentials, self.learned | other.learned)

    def update(self, other: Secrets) -> None:
        self.credentials |= other.credentials
        self.learned |= other.learned

    def copy(self) -> Secrets:
        return Secrets(set(self.credentials), set(self.learned))

    def everything(self) -> set[str]:
        """Every value, whatever its kind."""
        return self.credentials | self.learned

    def maskable(self) -> set[str]:
        """The values masked wherever they appear in text."""
        return {s for s in self.credentials if len(s) >= MIN_MASKED_LENGTH} | {
            s for s in self.learned if len(s) >= MIN_LEARNED_LENGTH
        }


# What masking takes: a `Secrets`, or a plain set, whose values are all treated as credentials.
MaskWith = Secrets | AbstractSet[str]


def _maskable(secrets: MaskWith) -> set[str]:
    if isinstance(secrets, Secrets):
        return secrets.maskable()
    return {s for s in secrets if len(s) >= MIN_MASKED_LENGTH}


def secret_values(
    headers: Mapping[str, str], max_values: int | None = None, max_chars: int = sys.maxsize
) -> Secrets:
    """Raw values of the sensitive headers, plus the credential after a scheme word.

    `Authorization: Bearer abc` yields both the whole value and `abc`, so free text that
    quotes only the token can still be masked. These are credentials; the query values of a
    `Location` URL are learned (see `url_secrets`, whose limits `max_values` and `max_chars`
    apply to each URL).
    """
    found = Secrets()
    for name, value in headers.items():
        lowered = name.lower()
        if lowered in _URL_HEADERS:
            found.update(url_secrets(value, max_values, max_chars))
        elif is_sensitive_header(name) and value:
            found.credentials.add(value)
            _, _, credential = value.partition(" ")
            if credential:
                found.credentials.add(credential)
            if lowered in ("cookie", "set-cookie"):
                found.credentials |= _cookie_values(value)
    return found


def _cookie_values(header: str) -> set[str]:
    """The value of each cookie in a Cookie or Set-Cookie header."""
    jar: SimpleCookie = SimpleCookie()
    try:
        jar.load(header)
    except CookieError:
        return set()
    return {morsel.value for morsel in jar.values() if morsel.value}


class _Node:
    """A trie node: the values passing through it, and the one ending here."""

    __slots__ = ("end", "kids")

    def __init__(self) -> None:
        self.end: str | None = None
        self.kids: dict[str, _Node] = {}


class PatternTooDeep(ValueError):
    """A trie pattern would nest its groups deeper than the caller allows."""


def _build_trie(values: Iterable[str]) -> _Node:
    root = _Node()
    for value in values:
        node = root
        for char in value:
            node = node.kids.setdefault(char, _Node())
        node.end = value
    return root


def trie_fanout(values: Iterable[str]) -> int:
    """The most alternatives a scan can try at one position of a text, over the pattern of
    `values`: the largest sum, along one path of the trie, of the branches each node offers (a
    node with one way on and no end offers none). It is the part of the per-position cost that
    grows with the number of values; a long literal is the other part (see `_trie_pattern`).
    """
    best = 0
    stack = [(_build_trie(values), 0)]
    while stack:
        node, spent = stack.pop()
        options = len(node.kids) + (node.end is not None)
        spent += options if options > 1 else 0
        if node.kids:
            stack.extend((child, spent) for child in node.kids.values())
        else:
            best = max(best, spent)
    return best


def _trie_pattern(
    values: Iterable[str],
    tail: Callable[[str], str] = lambda _: "",
    max_depth: int | None = None,
) -> str:
    """A regex source matching any of `values` (non-empty), longest first, as a trie.

    Values that share a prefix share the part of the pattern that matches it, so a scan tries
    one branch per character, not one per value: a flat alternation retries every value that
    begins like the text does, at every position. `tail(value)` is appended where a value
    ends (a lookahead). A chain of single-child nodes is one literal; only a branch or an end
    opens a group, so the nesting is as deep as the longest run of values that are each a
    prefix of the next, or of branches along one path. `max_depth` (None: no limit) is the
    deepest nesting allowed, which also bounds the recursion of rendering it and of compiling
    it: more raises `PatternTooDeep`.
    """
    root = _build_trie(values)

    def render(node: _Node, depth: int) -> str:
        if max_depth is not None and depth > max_depth:
            raise PatternTooDeep(f"more than {max_depth} nested groups")
        alternatives = []
        for char, child in node.kids.items():
            literal = char
            while child.end is None and len(child.kids) == 1:
                ((char, child),) = child.kids.items()
                literal += char
            alternatives.append(re.escape(literal) + render(child, depth + 1))
        if node.end is not None:  # after the longer values: the longest wins
            alternatives.append(tail(node.end))
        if not node.kids:
            return alternatives[0]
        return "(?:" + "|".join(alternatives) + ")"

    return render(root, 1)


def secrets_pattern(secrets: MaskWith, max_depth: int | None = None) -> re.Pattern[str] | None:
    """One compiled pattern that finds any maskable value, longest first; None when there is none.

    For masking many strings with one set (`mask_secrets` sorts and replaces afresh on every
    call). A trie (see `_trie_pattern`), so a scan over a long text does not try every value
    at every position, whatever prefix the values share. `max_depth` limits the nesting of its
    groups (see `_trie_pattern`), for a caller that takes its values from untrusted input.
    """
    maskable = _maskable(secrets)
    return re.compile(_trie_pattern(maskable, max_depth=max_depth)) if maskable else None


def mask_secrets(text: str, secrets: MaskWith) -> str:
    """`text` with every maskable value replaced, wherever it appears (inside a word too).

    For what a request or response held, where a learned value is masked by its field and a
    short one elsewhere is more likely data (see `MIN_LEARNED_LENGTH`).
    """
    for secret in sorted(_maskable(secrets), key=len, reverse=True):  # longest first
        text = text.replace(secret, REDACTED)
    return text


def mask_prose(text: str, secrets: MaskWith) -> str:
    """`mask_secrets`, and a learned value too short for it where it stands as a whole word.

    For text a person reads with no field to tell a value by: a failure message (pytest prints
    `{'password': '12345'}`), a log line. Matching whole words keeps the value a test made up
    (`wrong`) from cutting into the words around it (`wrongly`).
    """
    text = mask_secrets(text, secrets)
    if isinstance(secrets, Secrets):
        text = mask_whole(text, {s for s in secrets.learned if len(s) < MIN_LEARNED_LENGTH})
    return text


CASE_MARK = "#"  # between a masked parametrize part and the case's position (`mask_test_id`)


def mask_test_id(nodeid: str, secrets: MaskWith, case: str | None = None, count: int = 1) -> str:
    """A pytest node id with `secrets` masked in its parametrize part only.

    The part before `[` (file, class and function names) is the suite's own source text: a
    value written there is in the committed file already, and masking it would only break the
    id (the made-up password `wrong` turned `test_login_wrong_credentials` into
    `test_login_[REDACTED]_credentials`). The part from `[` on is built at collection from
    parametrize values, verbatim, which a suite can read from the environment and then send
    in a header or in a body field, so it is masked as free text is (`mask_prose`): learned
    values included, a short one as a whole word.

    Masking can make the cases of one test alike (`test_x[[REDACTED]]` five times), so when it
    changed something and `case` (the case's position in its parametrization, see
    `case_position`) is given, the position goes inside the closing bracket:
    `test_x[[REDACTED]#3]`. It says nothing about the value, and an id masking left alone is
    returned as it was, byte for byte. A `count` above 1 is the last resort for a masked id
    that still matches another (see `HermeticPlugin._test_id`): `~count` follows the position,
    inside the brackets, or ends the id when there is no position. Positions are digits and
    `-`, so a counted id never reads as another case's position.
    """
    name, bracket, parameters = nodeid.partition("[")
    masked = mask_prose(parameters, secrets)
    if masked == parameters:
        return nodeid
    counter = f"~{count}" if count > 1 else ""
    inside = parameters.removesuffix("]")
    # Only where pytest's own closing bracket is still there: a value that took it with it
    # (`abc]`) leaves no place for the position.
    if case is not None and inside != parameters and mask_prose(inside, secrets) + "]" == masked:
        return f"{name}{bracket}{masked[:-1]}{CASE_MARK}{case}{counter}]"
    return name + bracket + masked + counter


def whole_pattern(
    secrets: AbstractSet[str], max_depth: int | None = None
) -> re.Pattern[str] | None:
    """The pattern `mask_whole` replaces with; None when no value is long enough to mask.

    A trie like `secrets_pattern`, with one `(?<!\\w)` for the values that begin with a word
    character (a value that begins with another needs none) and a `(?!\\w)` where one ends in
    a word character.
    """
    values = _maskable(secrets)
    starts_word = [v for v in values if re.match(r"\w", v[0])]
    others = [v for v in values if not re.match(r"\w", v[0])]

    def tail(value: str) -> str:
        return r"(?!\w)" if re.match(r"\w", value[-1]) else ""

    parts = []
    if starts_word:
        parts.append(r"(?<!\w)" + _trie_pattern(starts_word, tail, max_depth))
    if others:
        parts.append(_trie_pattern(others, tail, max_depth))
    return re.compile("|".join(parts)) if parts else None


def mask_whole(text: str, secrets: AbstractSet[str]) -> str:
    """`text` with each value of `secrets` replaced where it stands as a whole word.

    Values shorter than `MIN_MASKED_LENGTH` are left. An end of a value that is not a word
    character needs no boundary. One pass over the text, longest value first, since a log
    excerpt can be long and a run can have learned many values.
    """
    pattern = whole_pattern(secrets)
    return text if pattern is None else pattern.sub(REDACTED, text)


def _mask_params(encoded: str) -> str:
    """Mask the secret-looking parameters of a query string or an OAuth-style fragment."""
    return urlencode(
        [
            (key, REDACTED if _is_sensitive_key(key) else value)
            for key, value in parse_qsl(encoded, keep_blank_values=True)
        ]
    )


# `user:password@` in an address `urlsplit` may reject (read from the text, not parsed).
# The user part may hold `@` (an email address), as `web.masking`'s user-info pattern reads it;
# it ends at the first colon, so the match stays linear in the authority. It is read from the
# text before any `?` or `#`: what follows is read one parameter at a time (below), because a
# password may hold `&` and `=` in an authority, but never ends at one in a query.
USER_PASSWORD = re.compile(r"(?:^|//)[^/\s:?#]*:([^/\s?#]+)@")
# A link nested in a query or fragment (`next=http://u:pw@h`). What is the password is not
# decidable from the text: `&`, spaces and `@` may all be inside it or after it. So every
# reading is learned: the text between the first `:` after `//` and each `@` that follows
# before a `/`, `?` or `#` (a wrong one only masks more). `&` is not a boundary here.
_NESTED_START = re.compile(r"//[^/\s:?#]*:")
_NESTED_REGION = re.compile(r"[^/?#\r\n]*")
MAX_NESTED_ENDS = 8  # `@` readings of one link
MAX_NESTED_PASSWORDS = 64  # distinct password readings of one URL


class TooManySecrets(ValueError):
    """A URL would make `url_secrets` learn more than the caller allows."""


def _nested_passwords(text: str) -> Iterator[str]:
    """Every reading of the password of each link in `text`, at most `MAX_NESTED_ENDS` a link.
    A match starts at `//` and stops at the next `/`, so the cost is linear in the text."""
    for link in _NESTED_START.finditer(text):
        start = link.end()
        region = _NESTED_REGION.match(text, start)
        assert region is not None  # it matches the empty string at worst
        end, at = region.end(), start
        for _ in range(MAX_NESTED_ENDS):
            at = text.find("@", at, end)
            if at < 0:
                break
            if at > start:
                password = text[start:at]
                yield password
                # A raw `&` in a query splits the stored URL there (`redact_url` reads
                # parameters), so the password is stored in pieces: each is learned too.
                if "&" in password:
                    yield from (piece for piece in password.split("&") if piece)
            at += 1


_URI_SAFE = "!'()*~"  # what JavaScript's `encodeURIComponent` leaves unescaped, besides letters


def _lower_hex(text: str) -> str:
    return re.sub(r"%[0-9A-F]{2}", lambda m: m.group().lower(), text)


def _nested_forms(password: str) -> set[str]:
    """Every form a password read from a decoded nested link can have in the stored URL:
    `redact_url` re-encodes a query value (`quote_plus`), a fragment with no parameter is kept
    as the client wrote it (`quote`, or `encodeURIComponent`, with either case of hex), and
    the link's own user info may have been encoded once more before the whole was."""
    forms: set[str] = set()
    for base in (password, unquote(password)):
        for form in (
            base,
            quote(base, safe=""),
            quote_plus(base),
            quote(base, safe=_URI_SAFE),
        ):
            forms |= {form, _lower_hex(form)}
    return forms


def url_secrets(url: str, max_values: int | None = None, max_chars: int = sys.maxsize) -> Secrets:
    """The userinfo password (a credential) and the secret-looking query and fragment values
    (learned: a test chooses them, as it does a body's) of a URL.

    A link nested in a query or fragment value has its password read every way it can be (see
    `_nested_passwords`), over the whole query and fragment and per `&`-separated parameter, as
    written and decoded, each in every form the stored URL can hold it. `max_values` (None: no
    limit) is the most values to learn, and `max_chars` their length together: more raises
    `TooManySecrets` as soon as it is reached, and so do more than `MAX_NESTED_PASSWORDS`
    readings (without a limit, the readings after those are not learned).
    """
    found = Secrets()
    chars = 0

    def add(into: set[str], values: Iterable[str]) -> None:
        nonlocal chars
        for value in values:
            if value not in into:
                into.add(value)
                chars += len(value)
                count = len(found.credentials) + len(found.learned)
                if chars > max_chars or (max_values is not None and count > max_values):
                    raise TooManySecrets("a URL holds too many values to learn")

    # Read from the text, not the parse: also an address `urlsplit` rejects.
    add(
        found.credentials,
        (m.group(1) for m in USER_PASSWORD.finditer(url.partition("#")[0].partition("?")[0])),
    )
    try:
        parts = urlsplit(url)
    except ValueError:  # a malformed URL (`[bad`): read the query and fragment from the text
        before, _, fragment = url.partition("#")
        query = before.partition("?")[2]
    else:
        query, fragment = parts.query, parts.fragment
        if parts.password:
            add(found.credentials, [parts.password])
    seen: set[str] = set()

    def texts() -> Iterator[str]:
        # A link nested in a value is percent-encoded by clients
        # (`?next=http%3A%2F%2Fu%3Apw%40h`), and read once decoded; as written too, for one that
        # is kept as written (a fragment with no parameter). The whole first, so a password with
        # a raw `&` is read whole; then each parameter, which reads one cleanly.
        for encoded in (query, fragment):
            yield encoded
            yield unquote_plus(encoded)
        for encoded in (query, fragment):
            for pair in encoded.split("&"):
                yield pair
                yield unquote_plus(pair)

    for text in texts():
        stop = False
        for password in _nested_passwords(text):
            if password in seen:
                continue
            if len(seen) >= MAX_NESTED_PASSWORDS:
                if max_values is not None:
                    raise TooManySecrets("a URL holds too many nested passwords to learn")
                stop = True
                break
            seen.add(password)
            add(found.credentials, _nested_forms(password))
        if stop:
            break
    for encoded in (query, fragment):
        for pair in encoded.split("&"):
            key, _, raw = pair.partition("=")
            if raw and _is_sensitive_key(unquote_plus(key)):
                # Both forms: error text quotes the encoded URL, a test quotes the decoded value.
                add(found.learned, (raw, unquote_plus(raw)))
    return found


UNPARSEABLE_URL = "<unparseable URL>"


def settle_url(masked: str) -> str:
    """A URL that was cleaned by `redact_url` and then had secrets masked in its text, in the
    form masking it again gives.

    A secret masked inside a query value (a nested link's password) leaves `[REDACTED]` as the
    text has it, and `redact_url` writes the brackets encoded: it is applied once more, so a
    URL that was masked once is the same when it is masked again.
    """
    again = redact_url(masked)
    return masked if again == UNPARSEABLE_URL else again  # `[REDACTED]` in a host is not one


def redact_url(url: str) -> str:
    """Drop userinfo and mask the values of secret-looking query and fragment parameters.

    The fragment is read as parameters when it has any (`#access_token=...`, as OAuth
    implicit flows return it); other fragments are kept.
    """
    try:
        parts = urlsplit(url)
    except ValueError:  # too malformed to clean, so it is not shown
        return UNPARSEABLE_URL
    return urlunsplit(
        parts._replace(
            netloc=parts.netloc.rpartition("@")[2],
            query=_mask_params(parts.query) if parts.query else "",
            fragment=_mask_params(parts.fragment) if "=" in parts.fragment else parts.fragment,
        )
    )


def _mask_json_strings(value: Any, secrets: set[str], mask: Callable[[str], str]) -> Any:
    """Mask `secrets` (maskable values) inside decoded string values, so JSON escaping cannot
    hide them. `mask` masks one string with them."""
    if isinstance(value, str):
        return mask(value)
    if isinstance(value, int | float) and not isinstance(value, bool):
        # A numeric credential echoed as a JSON number.
        return REDACTED if str(value) in secrets else value
    if isinstance(value, dict):
        return {key: _mask_json_strings(item, secrets, mask) for key, item in value.items()}
    if isinstance(value, list):
        return [_mask_json_strings(item, secrets, mask) for item in value]
    return value


def _collect_secret_values(value: Any, found: set[str]) -> None:
    """Add every string and number inside `value` to `found`.

    Iterative: the value may be nested as deeply as the JSON parser allows.
    """
    stack = [value]
    while stack:
        item = stack.pop()
        if isinstance(item, str):
            found.add(item)
        elif isinstance(item, int | float) and not isinstance(item, bool):
            found.add(str(item))
        elif isinstance(item, dict):
            stack.extend(item.values())
        elif isinstance(item, list):
            stack.extend(item)


def _redact_json(value: Any, found: set[str]) -> Any:
    """Mask secret-looking fields; the string values masked are added to `found`."""
    if isinstance(value, dict):
        masked: dict[str, Any] = {}
        for key, item in value.items():
            if _is_sensitive_key(key):
                _collect_secret_values(item, found)
                masked[key] = REDACTED
            else:
                masked[key] = _redact_json(item, found)
        return masked
    if isinstance(value, list):
        return [_redact_json(item, found) for item in value]
    return value


class Captured(NamedTuple):
    text: str | None
    complete: bool  # False when the text only describes the body (binary) or cuts it short


def _redact_form(text: str, found: set[str]) -> str | None:
    """Mask secret fields of a form-urlencoded body, or return None if it is not one."""
    if "=" not in text or any(char.isspace() for char in text):
        return None
    try:
        pairs = parse_qsl(text, keep_blank_values=True, strict_parsing=True)
    except ValueError:
        return None
    for key, value in pairs:
        if _is_sensitive_key(key) and value:
            found.add(value)
    return urlencode([(k, REDACTED if _is_sensitive_key(k) else v) for k, v in pairs])


def capture_body(
    raw: bytes,
    secrets: Secrets | None = None,
    limit: int | None = MAX_BODY_CHARS,
    mask: Callable[[str], str] | None = None,
) -> Captured:
    """Decode a body for storage.

    Secret-looking JSON and form fields are masked, then every maskable value of `secrets`,
    then the text is cut to `limit` characters (None: not cut, for a body that was cut once
    already). The values masked by field are added to `secrets` (when
    given) as learned, so later text that quotes a long enough one is masked too. An empty body
    has no text; a body that is not UTF-8 is described, not stored. `mask` masks one string
    with `secrets`, for a caller that built its pattern once for many bodies (default:
    `mask_secrets`, which sorts the values on every call).
    """
    if not raw:
        return Captured(None, True)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return Captured(f"<{len(raw)} bytes of binary data>", False)
    found: set[str] = set()
    try:
        parsed = json.loads(text)
    except ValueError:  # not JSON: a form, or plain text kept as is
        text = _redact_form(text, found) or text
        if secrets is not None:
            secrets.learned |= found
            # Before the cut: a credential across it would escape.
            text = mask(text) if mask else mask_secrets(text, secrets)
    except RecursionError:  # nested too deeply to parse, so too deeply to redact
        return Captured(NESTED_BODY, False)
    else:
        try:
            redacted = _redact_json(parsed, found)
            if secrets is not None:
                secrets.learned |= found
                # On values, not escaped text.
                maskable = secrets.maskable()
                redacted = _mask_json_strings(
                    redacted, maskable, mask or (lambda text: mask_secrets(text, maskable))
                )
            text = json.dumps(redacted)
        except RecursionError:  # parsed, but too deep for the redaction walk: store nothing
            return Captured(NESTED_BODY, False)
    if limit is not None and len(text) > limit:
        return Captured(text[:limit] + f"... [truncated, {len(text)} characters]", False)
    return Captured(text, True)


def redact_body(raw: bytes, secrets: Secrets | None = None) -> str | None:
    """The text of `capture_body`."""
    return capture_body(raw, secrets).text
