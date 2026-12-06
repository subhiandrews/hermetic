"""Masking credentials in a run record the server was sent, before it is stored.

`hermetic run` masks what it records, but a record reaches the server from any client, and one
client's leak must not become the workspace's (docs/prd-dashboard-accounts.md). `mask_record`
applies the same masking code the CLI uses (`hermetic.redact`) to every place a secret can take
into a record:

- headers, by name, and any credential value seen in one, wherever else it appears;
- URLs: user info, and secret-looking query and fragment parameters;
- request and response bodies: secret-looking JSON and form fields, and the values found there;
- the failure message, the cause text, warnings, the spec fragments of a suite change and the
  canary's text, and log excerpts, which are prose: they also lose `Authorization:` lines,
  `Bearer`/`Basic` credentials, URL user info and `password=value` pairs;
- curl commands, word by word (`-H`, `--data-raw`, `-u`, the URL);
- the auth section (the environment variable names, the header or parameter name, the origin);
- any token this server issued (`hm_` followed by its random part), anywhere: the ids a record
  names (test, operation, trace) and the keys of its maps too, though an id is otherwise kept
  as it is (a test id is masked in its parametrize part only, as the CLI does).

A last check reads the masked record whole and refuses it if an issued token or a credential the
record showed is still there.

Ids (service, run, test and operation ids, trace ids) keep their values, except where a
credential or an issued token appears in one, and so do times and statuses: other parts of the
record refer to them. The masking is idempotent (a masked record masks to itself,
which is what a record from the CLI is) and a record it cannot mask (more distinct credentials
than `MAX_SECRETS`, or a record over another limit set beside it, or anything
unexpected) is refused with `Unmaskable`, never stored.
"""

from __future__ import annotations

import logging
import re
import shlex
from collections.abc import Callable, Iterator, Mapping
from typing import Any

from hermetic.contract.coverage import Axis, CodeCoverage, FileCoverage, SpecCoverage
from hermetic.contract.record import (
    AuthUse,
    CanaryProbeReport,
    CanaryReport,
    CauseGroup,
    Exchange,
    LineMark,
    LogExcerpt,
    Outage,
    RunRecord,
    SuiteChange,
    TestResult,
)
from hermetic.redact import (
    MIN_LEARNED_LENGTH,
    REDACTED,
    PatternTooDeep,
    Secrets,
    TooManySecrets,
    capture_body,
    is_sensitive_header,
    redact_headers,
    redact_url,
    secret_values,
    secrets_pattern,
    settle_url,
    trie_fanout,
    url_secrets,
    whole_pattern,
)

# A personal API token: `hm_` and 43 URL-safe characters (see `tokens.new_api_token`). Shorter
# than that is matched too, so a token cut short by a log line is still masked.
# A cut-short one cannot continue a word (`algorithm_selection_for_large_inputs` holds `hm_` and
# 20 more); a `-` before it is a separator (`id-hm_...`), so it still counts.
# A whole one (43 characters) is masked anywhere, glued to a word or not, so masking covers
# exactly what the last check refuses.
TOKEN_PATTERN = re.compile(r"(?<![A-Za-z0-9_])hm_[A-Za-z0-9_-]{20,}|hm_[A-Za-z0-9_-]{43}")
_ISSUED_TOKEN = re.compile(r"hm_[A-Za-z0-9_-]{43}")  # a whole one, what the last check looks for
# What the masker accepts, so that the patterns built from a record's secrets cost a bounded
# amount of memory and time whatever a client sends (docs/architecture.md, Masking on ingest).
# A record over any of them is refused (`Unmaskable`), never stored.
MAX_SECRETS = 1000  # distinct credentials one record may hold: bounds the one pattern built
MAX_SECRET_LENGTH = (
    4096  # characters of one credential: bounds a trie's chain and per-position cost
)
MAX_SECRET_CHARS = 128 * 1024  # characters of all credentials together: bounds a trie's memory
MAX_PATTERN_DEPTH = 64  # nested groups of a pattern: far below the recursion limit of `re`
# Work to scan the record's text: its characters times what one position can cost, which is
# the alternatives the trie offers along its widest path plus how much the values' starts repeat
# themselves, added up over the values and capped at one value's length (see `_work`). The budget
# is set from the time of a whole `mask_record` (learning, the masking scan, the whole-string
# scan and the last check: each reads the text), measured on an Apple M-series laptop, CPython
# 3.13: 1000 values with different first characters over text of one of them took 4.2 ns per
# unit (1.35 s at 3.2e8), 10 random tokens over 10 MB of prose 3.6 ns (0.64 s at 1.8e8), 1000
# values sharing a prefix over 8 MB 1.8 ns, 32 rotations of one block over text of the block 1.1
# ns. So a record at the limit costs about one second of CPU (0.3 to 1.3 s here; a slower
# machine or a different mix scales it, and the figure is a bound on the estimate, not a promise
# of the exact time). `re` holds the GIL for the whole of a scan, so an ingest at the limit can
# stall the server's event loop for about that long: a stated, accepted bound (the per-token
# ingest rate limit and the body cap decide how often it can happen).
MAX_WORK = 3 * 10**8

# A value already masked (quoted or not) is left alone: that is idempotence.
_NOT_MASKED = r"(?!['\"]?\[REDACTED\])"
_HEADER_LINE = re.compile(
    r"\b(authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-auth-token|"
    r"x-csrf-token|x-xsrf-token)\b(['\"]?\s*[:=]\s*)" + _NOT_MASKED + r"(?=\S)[^\r\n]+",
    re.IGNORECASE,
)
_SCHEME_CREDENTIAL = re.compile(
    r"\b(Bearer|Basic)(\s+)" + _NOT_MASKED + r"(?=\S*[0-9.])[A-Za-z0-9._~+/=-]{8,}",
    re.IGNORECASE,
)
# The scheme is bounded: an unbounded one backtracks quadratically on `a.a.a.` repeated. The
# password runs to the last `@` of the authority, as `redact.USER_PASSWORD` reads it (a password
# may hold one), and the user part may hold `@` too (an email address): it ends at the first
# colon, so the match stays linear in the authority.
_USER_INFO = re.compile(r"\b([a-z][a-z0-9+.-]{0,31}://)[^/\s:?#]*:[^/\s?#]*@", re.IGNORECASE)
_PAIR = re.compile(
    r"(?P<key>[A-Za-z][A-Za-z0-9_.-]{1,63})(?P<sep>[\"']?\s*[:=]\s*[\"']?)"
    + _NOT_MASKED
    + r"(?P<value>[^\s\"',;&)}\]]{6,})"
)
_PLACEHOLDER = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")  # what a curl's masked header holds
_HEADER_PLACEHOLDER = re.compile(r"([^:\s]+: )(\$[A-Za-z_][A-Za-z0-9_]*)")
_logger = logging.getLogger(__name__)
_URL = re.compile(r"[a-z][a-z0-9+.-]*://", re.IGNORECASE)
# `user:password@host` with no scheme: what curl accepts as a proxy or a URL.
_BARE_USER_INFO = re.compile(r"[^/\s:@?#]+:[^/\s@?#]*@")
_DRIVE = re.compile(r"[A-Za-z]:[\\/]")  # a Windows path, whose colon is not a separator
_PIN = re.compile(r"(pin-value=)([^;&\s]*)", re.IGNORECASE)
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")  # what an environment variable is called
# curl options whose value is a credential, a header or a body. A value follows as the next word
# (`-u a:b`), or is attached: `--user=a:b` for a long option, `-ua:b` for a short one (and a
# short one may close a cluster of flags: `-sSu a:b`).
_CREDENTIAL = "credential"
_HEADER = "header"
_BODY = "body"
_ADDRESS = "address"  # a URL, which may carry user info
_CERT = "cert"  # `file:password`
_KEY = "key"  # a private key: a file name, or a PKCS#11 URI whose PIN is an attribute
_VARIABLE_OPTION = "variable"  # `name=value`, or `name@file`, which holds no literal
_LONG_OPTIONS = {
    **dict.fromkeys(
        (
            "--user",
            "--proxy-user",
            "--cookie",
            "--oauth2-bearer",
            "--pass",
            "--proxy-pass",
            "--tlspassword",
            "--proxy-tlspassword",
        ),
        _CREDENTIAL,
    ),
    **dict.fromkeys(("--cert", "--proxy-cert"), _CERT),
    **dict.fromkeys(("--key", "--proxy-key"), _KEY),
    "--variable": _VARIABLE_OPTION,
    **dict.fromkeys(("--header", "--proxy-header"), _HEADER),
    **dict.fromkeys(
        (
            "--url",
            "--proxy",
            "--preproxy",
            "--socks4",
            "--socks4a",
            "--socks5",
            "--socks5-hostname",
        ),
        _ADDRESS,
    ),
    "--url-query": _BODY,
    **dict.fromkeys(
        (
            "--data",
            "--data-raw",
            "--data-ascii",
            "--data-binary",
            "--data-urlencode",
            "--json",
            "--form",
            "--form-string",
        ),
        _BODY,
    ),
}
_SHORT_OPTIONS = {"u": _CREDENTIAL, "U": _CREDENTIAL, "b": _CREDENTIAL, "H": _HEADER}
_SHORT_OPTIONS |= {"d": _BODY, "F": _BODY, "x": _ADDRESS, "E": _CERT}
# The other short options of curl that take a value. In a cluster the first of them ends the
# scan: what follows is its value (`-XPUT`, `-oFILE`), not more flags.
_OTHER_VALUE_OPTIONS = frozenset("AcCDeKmoPQrtTwXyYz")


def _option(word: str) -> tuple[str, str, str | None] | None:
    """The option a curl word is that takes a value: its kind, the part that names it, and the
    value attached to it (None: the value is the next word). None for any other word."""
    if word.startswith("--"):
        name, equals, value = word.partition("=")
        kind = _LONG_OPTIONS.get(name)
        if kind is None and name.startswith("--expand-"):  # curl 8.3: the same, with variables
            kind = _LONG_OPTIONS.get("--" + name[len("--expand-") :])
        return None if kind is None else (kind, name + equals, value if equals else None)
    if word.startswith("-"):
        for i, letter in enumerate(word[1:], start=2):
            if letter in _SHORT_OPTIONS:  # the first one takes the rest of the word
                return _SHORT_OPTIONS[letter], word[:i], word[i:] or None
            if letter in _OTHER_VALUE_OPTIONS or not letter.isalnum():
                return None
    return None


def _curl_values(curl: str) -> Iterator[tuple[str, str]]:
    """The kind and value of each option of a curl command that takes one (nothing when the
    command cannot be read)."""
    try:
        words = shlex.split(curl)
    except ValueError:  # its credentials cannot be learned, so a repeat of one could not be found
        raise Unmaskable(
            "a curl command cannot be read, so its credentials cannot be learned"
        ) from None
    waiting: str | None = None
    for word in words:
        if waiting is not None:
            yield waiting, word
            waiting = None
            continue
        option = _option(word)
        if option is None:
            if _URL.match(word) or _BARE_USER_INFO.match(word):  # a bare address
                yield _ADDRESS, word
        elif option[2] is None:
            waiting = option[0]
        else:
            yield option[0], option[2]


def _split_cert(value: str) -> tuple[str, str, str]:
    """A curl `--cert` value as `file`, the colon and the password: curl ends the file name at
    the first colon that is not escaped (`\\:`) and does not follow a Windows drive letter."""
    start = 2 if _DRIVE.match(value) else 0
    i = start
    while i < len(value):
        if value[i] == "\\" and value[i + 1 : i + 2] == ":":
            i += 2
            continue
        if value[i] == ":":
            return value[:i], ":", value[i + 1 :]
        i += 1
    return value, "", ""


def _variable_literal(value: str) -> str:
    """The text of a curl `--variable name=text` (empty for `name@file` and no text)."""
    name, equals, text = value.partition("=")
    return text if equals and "@" not in name else ""  # `%ENV=text`: text is the default


class Unmaskable(Exception):
    """The record cannot be masked, so it must not be stored. The text says why, never what."""


def _exchanges(record: RunRecord) -> Iterator[Exchange]:
    for result in record.results:
        yield from result.exchanges
    for outage in record.outages:
        yield outage.request


def _url_secrets(url: str) -> Secrets:
    """`url_secrets`, refusing a URL that alone would learn more than a record may hold."""
    try:
        return url_secrets(url, 2 * MAX_SECRETS, MAX_SECRET_CHARS)
    except TooManySecrets:
        raise Unmaskable("a URL of the record holds too many credentials to mask") from None


def _header_secrets(headers: Mapping[str, str]) -> Secrets:
    try:
        return secret_values(headers, 2 * MAX_SECRETS, MAX_SECRET_CHARS)
    except TooManySecrets:
        raise Unmaskable("a header of the record holds too many credentials to mask") from None


def _check_size(secrets: Secrets) -> None:
    """Refuse a record as soon as what it has made the learning pass hold is over the count
    limit, before more is added (the check after learning is on the distinct values). A URL's
    own length is limited by `_url_secrets`, and all together by `_within_limits`."""
    if len(secrets.credentials) + len(secrets.learned) > 2 * MAX_SECRETS:
        raise Unmaskable("the record holds too many distinct credentials to mask")


def _curl_secrets(kind: str, value: str) -> Secrets:
    """What a curl option's value holds that must not appear anywhere else in the record."""
    found = Secrets()
    if kind == _CREDENTIAL:
        found.credentials.add(value)
        _, colon, password = value.partition(":")  # `user:password`
        if colon and password:
            found.credentials.add(password)
        if "=" in value:  # `-b 'sid=abc; theme=x'`: the value of each cookie
            found.update(secret_values({"Cookie": value}))
    elif kind in (_CERT, _KEY):
        if value.lower().startswith("pkcs11:"):  # a PKCS#11 URI: its PIN is an attribute
            found.credentials.update(m.group(2) for m in _PIN.finditer(value) if m.group(2))
        elif kind == _CERT:
            _, colon, password = _split_cert(value)
            if colon and password:
                found.credentials.add(password)
    elif kind == _VARIABLE_OPTION:
        literal = _variable_literal(value)
        if literal:
            found.credentials.add(literal)
    elif kind == _HEADER:
        name, colon, text = value.partition(":")
        if colon and not _PLACEHOLDER.fullmatch(text.strip()):
            found.update(_header_secrets({name.strip(): text.strip()}))
    else:  # an address
        found.update(_url_secrets(value if _URL.match(value) else "//" + value))
    return found


def _learn(record: RunRecord) -> Secrets:
    """Every credential the record shows itself: values of credential headers and cookies,
    passwords in URLs, and the values of secret-looking fields of bodies."""
    secrets = _url_secrets(record.target)
    _check_size(secrets)
    # What the bodies are as the masker scans them (re-serialised, as `capture_body` writes
    # them) against what the record holds of them, for the work budget.
    scanned = raw = 0

    def learn_body(text: str) -> None:
        # The learning is what is used, and the length of the text that will be scanned: the
        # text is masked again later, with one pattern. The limit is checked after each body, so
        # what a record can make this pass hold, and the time it takes, stay bounded.
        nonlocal scanned, raw
        captured = capture_body(
            text.encode("utf-8", "surrogatepass"), secrets, limit=None, mask=_keep
        )
        raw += len(text)
        scanned += len(captured.text or "")
        if len(secrets.credentials) + len(secrets.learned) > 2 * MAX_SECRETS:
            raise Unmaskable("the record holds too many distinct credentials to mask")

    # The bodies of a curl command are masked as a body is, which learns their secret fields'
    # values: learn them first, so the patterns built from `secrets` hold every one.
    curls = [r.curl for r in record.results] + [o.curl for o in record.outages]
    for curl in curls:
        for kind, value in _curl_values(curl) if curl else ():
            if kind == _BODY:
                learn_body(value)
            else:  # a credential only the command shows is still one wherever else it appears
                secrets.update(_curl_secrets(kind, value))
                _check_size(secrets)
    for exchange in _exchanges(record):
        secrets.update(_header_secrets(exchange.request_headers))
        secrets.update(_header_secrets(exchange.response_headers))
        secrets.update(_url_secrets(exchange.url))
        _check_size(secrets)
        for body in (exchange.request_body, exchange.response_body):
            if body:  # the bodies learn the secret fields' values into `secrets`
                learn_body(body)
    for found in (secrets.credentials, secrets.learned):
        # What masking left (a "Bearer [REDACTED]" header) stands for nothing to look for.
        found -= {value for value in found if "REDACTED" in value}
    if len(secrets.credentials | secrets.learned) > MAX_SECRETS:
        raise Unmaskable("the record holds too many distinct credentials to mask")
    _within_limits(secrets, record, scanned - raw)
    return secrets


def _repeats(value: str) -> tuple[int, str]:
    """How often the start of `value` repeats itself at most (1 for a random token, 4096 for
    4096 `a`): the prefix function, as `max(k / smallest period of value[:k])`, and the `value[:k]`
    that repeats so. A text made of that repeat matches a long prefix of the value at every
    position, which is the part of the per-position cost that does not come from branching."""
    border = [0] * len(value)
    best, head = 1, 0
    k = 0
    for i in range(1, len(value)):
        while k and value[i] != value[k]:
            k = border[k - 1]
        if value[i] == value[k]:
            k += 1
        border[i] = k
        repeats = -(-(i + 1) // (i + 1 - k))
        if repeats > best:
            best, head = repeats, i + 1
    return best, value[:head]


def _work(secrets: Secrets, text_length: int) -> int:
    """The most a scan of `text_length` characters for the values of `secrets` costs, in the
    units of `MAX_WORK`: at each position, the alternatives tried plus the characters compared.

    The characters compared at a position are those of the value that matches there, so values
    that cover each other's shifted starts (rotations of one block of text) add up: the repeat
    term is the sum of what each value's repeating start repeats, capped at the longest a value
    can be. Values that share that start (`ccc...c-001`, `ccc...c-002`) share the walk along it
    and count once, and a value with no repeat counts for the one comparison every value costs."""
    values = {v for v in secrets.everything() if v}
    if not values:
        return 0
    by_head: dict[str, int] = {}
    for value in values:
        count, head = _repeats(value)
        if count > 1:
            by_head[head] = count
    per_position = trie_fanout(values) + min(MAX_SECRET_LENGTH, max(1, sum(by_head.values())))
    return text_length * per_position


def _within_limits(secrets: Secrets, record: RunRecord, rewritten: int) -> None:
    """Refuse a record whose secrets or text make the patterns too costly (see `MAX_SECRET_LENGTH`
    and the other limits above). The text is every string the masker scans, counted once, with
    each body as the masker scans it: `rewritten` is how much longer (or shorter) the bodies
    are once re-serialised than as the record holds them."""
    values = secrets.everything()
    if any(len(v) > MAX_SECRET_LENGTH for v in values):
        raise Unmaskable("the record holds a credential too long to mask")
    if sum(map(len, values)) > MAX_SECRET_CHARS:
        raise Unmaskable("the record's credentials are too long together to mask")
    text_length = sum(map(len, _strings(record.model_dump(mode="python")))) + rewritten
    if _work(secrets, text_length) > MAX_WORK:
        raise Unmaskable("the record holds too much text for its credentials to mask")


def _keep(text: str) -> str:
    return text


def _bounded(
    build: Callable[..., re.Pattern[str] | None], values: set[str]
) -> re.Pattern[str] | None:
    """A pattern for `values` nesting at most `MAX_PATTERN_DEPTH` groups, or `Unmaskable`."""
    try:
        return build(values, MAX_PATTERN_DEPTH)
    except PatternTooDeep:
        raise Unmaskable("the record's credentials nest too deeply to mask") from None


class _Masker:
    def __init__(self, secrets: Secrets) -> None:
        self.secrets = secrets
        self._known_secrets = secrets.everything()
        self._known_count = self._count()
        # Built once for the record: sorting the secrets and a pass over a string for each
        # of up to MAX_SECRETS of them, for every string of a record, is what this saves.
        maskable = secrets.maskable()
        self._shortest = min(map(len, maskable), default=0)
        self._pattern = _bounded(secrets_pattern, maskable)
        self._whole = _bounded(
            whole_pattern, {v for v in secrets.learned if len(v) < MIN_LEARNED_LENGTH}
        )
        self._ids: dict[str, str] = {}

    def _count(self) -> int:
        return len(self.secrets.credentials) + len(self.secrets.learned)

    # --- one string ---

    def _known(self, value: str) -> str:
        if self._pattern is None or len(value) < self._shortest:
            return value
        return self._pattern.sub(REDACTED, value)

    @staticmethod
    def _issued(value: str) -> str:
        return TOKEN_PATTERN.sub(REDACTED, value) if "hm_" in value else value

    def plain(self, value: str) -> str:
        """For what holds no prose: the known credentials and issued tokens."""
        return self._issued(self._known(value))

    def optional(self, value: str | None) -> str | None:
        return None if value is None else self.plain(value)

    def test_id(self, nodeid: str) -> str:
        """A test id as the CLI masks it (its parametrize part), and any issued token. The same
        id gives the same answer wherever the record names it, so the references still match."""
        if nodeid not in self._ids:
            # Only the parametrize part is masked (`mask_test_id`'s rule), with the patterns
            # built once: the name before `[` is the suite's own source text.
            name, bracket, parameters = nodeid.partition("[")
            masked = name + bracket + self._free(parameters) if bracket else nodeid
            self._ids[nodeid] = self._issued(masked)
        return self._ids[nodeid]

    def ids(self) -> list[str]:
        """The test ids as masked so far."""
        return list(self._ids.values())

    def optional_test_id(self, nodeid: str | None) -> str | None:
        return None if nodeid is None else self.test_id(nodeid)

    def _free(self, value: str) -> str:
        """What `mask_prose` does, with its patterns built once."""
        text = self._known(value)
        return text if self._whole is None else self._whole.sub(REDACTED, text)

    def prose(self, value: str) -> str:
        """For text a person reads: also credentials that no header or field named."""
        text = self._free(value)
        text = _HEADER_LINE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
        text = _SCHEME_CREDENTIAL.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
        text = _USER_INFO.sub(r"\1", text)
        if ":" in text or "=" in text:  # a pair has one of them: no scan for a key without
            text = _PAIR.sub(self._pair, text)
        return self._issued(text)

    @staticmethod
    def _pair(found: re.Match[str]) -> str:
        if not is_sensitive_header(found["key"]):
            return found[0]
        return f"{found['key']}{found['sep']}{REDACTED}"

    def optional_prose(self, value: str | None) -> str | None:
        return None if value is None else self.prose(value)

    def url(self, value: str) -> str:
        return settle_url(self.plain(redact_url(value)))

    def locator(self, value: str) -> str:
        """A `KIND:WHERE` the run was told to read from: a URL keeps nothing but its address."""
        return self.url(value) if _URL.match(value) else self.plain(value)

    def headers(self, headers: dict[str, str]) -> dict[str, str]:
        return {name: self.plain(value) for name, value in redact_headers(headers).items()}

    def body(self, text: str | None) -> str | None:
        if not text:
            return text
        # Not cut again: a body the CLI cut already ends in its note, and cutting twice would
        # make a second pass change what the first left.
        masked = capture_body(
            text.encode("utf-8", "surrogatepass"), self.secrets, limit=None, mask=self._known
        )
        # The patterns were built from what `_learn` found: a value learned now (what masking
        # already masked stands for nothing) would be missing from the text masked before it.
        if self._count() != self._known_count and any(
            "REDACTED" not in v for v in self.secrets.everything() - self._known_secrets
        ):
            raise Unmaskable("a credential was found while masking, after the text before it")
        return self.plain(masked.text or "")

    # --- the parts of a record ---

    def exchange(self, exchange: Exchange) -> Exchange:
        return exchange.model_copy(
            update={
                "method": self.plain(exchange.method),
                "url": self.url(exchange.url),
                "request_headers": self.headers(exchange.request_headers),
                "request_body": self.body(exchange.request_body),
                "response_headers": self.headers(exchange.response_headers),
                "response_body": self.body(exchange.response_body),
                "identity": self.optional(exchange.identity),
            }
        )

    def log(self, excerpt: LogExcerpt) -> LogExcerpt:
        return excerpt.model_copy(
            update={
                "source": self.locator(excerpt.source),
                "text": self.prose(excerpt.text),
                "error": self.optional_prose(excerpt.error),
                "marks": [
                    LineMark(line=mark.line, test_id=self.test_id(mark.test_id))
                    for mark in excerpt.marks
                ],
            }
        )

    def curl(self, curl: str | None) -> str | None:
        """A curl command word by word. One that masking leaves as it is is returned as it
        was, so a command the CLI wrote (with its `"$NAME"` placeholders) is not rewritten."""
        if curl is None:
            return None
        words = shlex.split(curl)  # `_learn` has read it, or the record was refused
        masked: list[str] = []
        waiting: str | None = None  # the kind of option whose value is this word
        for word in words:
            if waiting is not None:
                masked.append(self._value(waiting, word))
                waiting = None
                continue
            option = _option(word)
            if option is None:
                masked.append(self._word(word))
            elif option[2] is None:  # the value is the next word
                masked.append(self.plain(word))
                waiting = option[0]
            else:
                masked.append(option[1] + self._value(option[0], option[2]))
        if masked == words:
            return curl
        return " ".join(_quote(word) for word in masked)

    def _word(self, word: str) -> str:
        if _URL.match(word):
            return self.url(word)
        if _BARE_USER_INFO.match(word):  # no scheme: mask it as one, then drop the scheme again
            masked = self.url("http://" + word)
            return masked[len("http://") :] if masked.startswith("http://") else masked
        return self.plain(word)

    def _value(self, kind: str, word: str) -> str:
        """The value of a curl option, whether it was a word of its own or attached."""
        if kind == _CREDENTIAL:
            return REDACTED
        if kind in (_CERT, _KEY):  # the file name is kept, the password after its colon is not
            if word.lower().startswith("pkcs11:"):
                return self.plain(_PIN.sub(lambda m: m.group(1) + REDACTED, word))
            if kind == _KEY:
                return self.plain(word)
            path, colon, password = _split_cert(word)
            if not colon or not password or password == REDACTED:
                return self.plain(word)
            return f"{self.plain(path)}:{REDACTED}"
        if kind == _VARIABLE_OPTION:
            literal = _variable_literal(word)
            if not literal or literal == REDACTED:
                return self.plain(word)
            return f"{word.partition('=')[0]}={REDACTED}"
        if kind == _ADDRESS:
            return self._word(word)
        if kind == _BODY:
            return self.body(word) or ""
        name, colon, value = word.partition(":")  # a header
        value = value.strip()
        if not colon or _PLACEHOLDER.fullmatch(value) or value == REDACTED:
            return self.plain(word)
        masked = self.plain(redact_headers({name: value})[name])
        return word if masked == value else f"{name}: {masked}"

    def result(self, result: TestResult) -> TestResult:
        return result.model_copy(
            update={
                "test_id": self.test_id(result.test_id),
                "operation_id": self.optional(result.operation_id),
                "trace_id": self.optional(result.trace_id),
                "cause_operation": self.optional(result.cause_operation),
                "message": self.optional_prose(result.message),
                "exchanges": [self.exchange(e) for e in result.exchanges],
                "curl": self.curl(result.curl),
                "warnings": [self.prose(w) for w in result.warnings],
                "logs": [self.log(excerpt) for excerpt in result.logs],
                "cause_detail": self.optional_prose(result.cause_detail),
                "cause_signature": self.optional_prose(result.cause_signature),
            }
        )

    def outage(self, outage: Outage) -> Outage:
        return outage.model_copy(
            update={
                "test_id": self.test_id(outage.test_id),
                "operation_id": self.optional(outage.operation_id),
                "failed_tests": [self.test_id(t) for t in outage.failed_tests],
                "trace_id": self.optional(outage.trace_id),
                "request": self.exchange(outage.request),
                "curl": self.curl(outage.curl),
                "logs": [self.log(excerpt) for excerpt in outage.logs],
            }
        )

    def change(self, change: SuiteChange) -> SuiteChange:
        return change.model_copy(
            update={
                "test_id": self.test_id(change.test_id),
                "reason": self.prose(change.reason),
                "before": self.optional_prose(change.before),
                "after": self.optional_prose(change.after),
            }
        )

    def auth(self, use: AuthUse) -> AuthUse:
        return use.model_copy(
            update={
                # An environment variable's name, never its value: anything else is masked.
                "variables": [
                    self.plain(v) if _VARIABLE.fullmatch(v) else REDACTED for v in use.variables
                ],
                "name": self.optional(use.name),
                "token_origin": None if use.token_origin is None else self.url(use.token_origin),
                "identity": self.optional(use.identity),
            }
        )

    def canary(self, report: CanaryReport) -> CanaryReport:
        def probe(item: CanaryProbeReport) -> CanaryProbeReport:
            return item.model_copy(
                update={
                    "operation": self.optional(item.operation),
                    "reason": self.optional_prose(item.reason),
                    "note": self.optional_prose(item.note),
                    "breaks": [
                        broke.model_copy(
                            update={
                                "test_id": self.test_id(broke.test_id),
                                "detail": self.prose(broke.detail),
                                "recovered_after": self.optional_test_id(broke.recovered_after),
                            }
                        )
                        for broke in item.breaks
                    ],
                }
            )

        return report.model_copy(update={"canaries": [probe(item) for item in report.canaries]})

    def code(self, coverage: CodeCoverage) -> CodeCoverage:
        return coverage.model_copy(
            update={
                "source": self.locator(coverage.source),
                "tool": self.optional(coverage.tool),
                "files": [
                    FileCoverage(
                        path=self.plain(f.path),
                        lines_covered=f.lines_covered,
                        lines_total=f.lines_total,
                    )
                    for f in coverage.files
                ],
                "error": self.optional_prose(coverage.error),
            }
        )

    def _axis(self, axis: Axis) -> Axis:
        return axis.model_copy(update={"uncovered": [self.plain(i) for i in axis.uncovered]})

    def spec(self, coverage: SpecCoverage) -> SpecCoverage:
        return coverage.model_copy(
            update={
                "operations": self._axis(coverage.operations),
                "responses": self._axis(coverage.responses),
                "parameters": self._axis(coverage.parameters),
                "parameters_by_location": {
                    self.plain(k): self._axis(v) for k, v in coverage.parameters_by_location.items()
                },
                "body_fields": self._axis(coverage.body_fields),
                "security": self._axis(coverage.security),
                "undocumented": [self.plain(i) for i in coverage.undocumented],
            }
        )

    def group(self, group: CauseGroup) -> CauseGroup:
        return group.model_copy(
            update={
                "operation": self.optional(group.operation),
                "test_ids": [self.test_id(t) for t in group.test_ids],
                "signature": self.optional_prose(group.signature),
            }
        )


def _quote(word: str) -> str:
    """A word of a rebuilt curl command. A header whose value is a placeholder keeps the form
    the CLI writes, so the shell still expands it."""
    found = _HEADER_PLACEHOLDER.fullmatch(word)
    if found:
        return f'{shlex.quote(found[1])}"{found[2]}"'
    return shlex.quote(word)


def _strings(value: Any) -> Iterator[str]:
    """Every string of a record dumped to plain data: its values, and the keys of its maps."""
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for key, item in value.items():
            yield from _strings(key)
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _check(record: RunRecord, masker: _Masker) -> None:
    """Refuse a masked record that still holds an issued token or a credential it showed
    (every one the masking knew in the end: what it already masked stands for nothing).

    The backstop for a field nobody thought of. A credential shorter than a learned value may
    be is not looked for (it would be found in the words around it). A test id is read from its
    parametrize part on: the name before it is the suite's own source text, as `mask_test_id`
    leaves it."""
    found = _bounded(
        secrets_pattern,
        {
            v
            for v in masker.secrets.everything()
            if len(v) >= MIN_LEARNED_LENGTH and "REDACTED" not in v
        },
    )
    ids = set(masker.ids())
    for text in _strings(record.model_dump(mode="python")):
        if text in ids:
            text = "[" + text.partition("[")[2] if "[" in text else ""
        if _ISSUED_TOKEN.search(text) or (found is not None and found.search(text)):
            raise Unmaskable("the record still holds a credential after masking")


def mask_record(record: RunRecord) -> RunRecord:
    """The record with credentials masked, or `Unmaskable`. Statuses and ids are as they were."""
    try:
        secrets = _learn(record)
        masker = _Masker(secrets)
        masked = record.model_copy(
            update={
                "target": masker.url(record.target),
                "spec_hash": masker.optional(record.spec_hash),
                "service_version": masker.optional(record.service_version),
                "prompt_version": masker.optional(record.prompt_version),
                "tool_version": masker.plain(record.tool_version),
                "doc_hashes": {
                    masker.plain(k): masker.plain(v) for k, v in record.doc_hashes.items()
                },
                "results": [masker.result(r) for r in record.results],
                "outages": [masker.outage(o) for o in record.outages],
                "changes": [masker.change(c) for c in record.changes],
                "auth": [masker.auth(a) for a in record.auth],
                "generation": None
                if record.generation is None
                else record.generation.model_copy(
                    update={"models": [masker.plain(m) for m in record.generation.models]}
                ),
                "cause_groups": [masker.group(g) for g in record.cause_groups],
                "spec_coverage": None
                if record.spec_coverage is None
                else masker.spec(record.spec_coverage),
                "canary": None if record.canary is None else masker.canary(record.canary),
                "code_coverage": None
                if record.code_coverage is None
                else masker.code(record.code_coverage),
            }
        )
        _check(masked, masker)
        return masked
    except Unmaskable:
        raise
    except (
        Exception
    ) as exc:  # whatever the record held: it is refused, and the text names nothing of it
        _logger.warning("a run could not be masked (%s)", type(exc).__name__)  # the kind only
        raise Unmaskable("the record could not be masked") from None


__all__ = ["MAX_SECRETS", "TOKEN_PATTERN", "Unmaskable", "mask_record"]
