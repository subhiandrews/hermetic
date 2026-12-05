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
- any token this server issued (`hm_` followed by its random part), anywhere.

Ids (service, run, test and operation ids, trace ids, times, statuses) are never changed: other
parts of the record refer to them. The masking is idempotent (a masked record masks to itself,
which is what a record from the CLI is) and a record it cannot mask (more distinct credentials
than `MAX_SECRETS`, or anything unexpected) is refused with `Unmaskable`, never stored.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterator

from hermetic.contract.coverage import CodeCoverage
from hermetic.contract.record import (
    AuthUse,
    CanaryProbeReport,
    CanaryReport,
    CauseGroup,
    Exchange,
    LogExcerpt,
    Outage,
    RunRecord,
    SuiteChange,
    TestResult,
)
from hermetic.redact import (
    REDACTED,
    Secrets,
    capture_body,
    is_sensitive_header,
    mask_prose,
    mask_secrets,
    redact_headers,
    redact_url,
    secret_values,
    url_secrets,
)

# A personal API token: `hm_` and 43 URL-safe characters (see `tokens.new_api_token`). Shorter
# than that is matched too, so a token cut short by a log line is still masked.
TOKEN_PATTERN = re.compile(r"hm_[A-Za-z0-9_-]{20,}")
MAX_SECRETS = 1000  # distinct credentials one record may hold: each is a pass over its text
CURL_OMITTED = "<curl omitted: it could not be read to mask it>"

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
_USER_INFO = re.compile(r"\b([a-z][a-z0-9+.-]*://)[^/\s:@?#]*:[^/\s@?#]*@", re.IGNORECASE)
_PAIR = re.compile(
    r"(?P<key>[A-Za-z][A-Za-z0-9_.-]{1,63})(?P<sep>[\"']?\s*[:=]\s*[\"']?)"
    + _NOT_MASKED
    + r"(?P<value>[^\s\"',;&)}\]]{6,})"
)
_PLACEHOLDER = re.compile(r"\$[A-Za-z_][A-Za-z0-9_]*")  # what a curl's masked header holds
_HEADER_PLACEHOLDER = re.compile(r"([^:\s]+: )(\$[A-Za-z_][A-Za-z0-9_]*)")
_URL = re.compile(r"[a-z][a-z0-9+.-]*://", re.IGNORECASE)
_VARIABLE = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")  # what an environment variable is called
# curl options whose next word is a credential, and those whose next word is a body.
_CREDENTIAL_OPTIONS = frozenset(
    {"-u", "--user", "-U", "--proxy-user", "-b", "--cookie", "--oauth2-bearer"}
)
_BODY_OPTIONS = frozenset(
    {"-d", "--data", "--data-raw", "--data-ascii", "--data-binary", "--data-urlencode", "--json"}
)
_HEADER_OPTIONS = frozenset({"-H", "--header"})


class Unmaskable(Exception):
    """The record cannot be masked, so it must not be stored. The text says why, never what."""


def _exchanges(record: RunRecord) -> Iterator[Exchange]:
    for result in record.results:
        yield from result.exchanges
    for outage in record.outages:
        yield outage.request


def _learn(record: RunRecord) -> Secrets:
    """Every credential the record shows itself: values of credential headers and cookies,
    passwords in URLs, and the values of secret-looking fields of bodies."""
    secrets = url_secrets(record.target)
    for exchange in _exchanges(record):
        secrets.update(secret_values(exchange.request_headers))
        secrets.update(secret_values(exchange.response_headers))
        secrets.update(url_secrets(exchange.url))
        for body in (exchange.request_body, exchange.response_body):
            if body:  # the bodies learn the secret fields' values into `secrets`
                capture_body(body.encode("utf-8", "surrogatepass"), secrets, limit=None)
    for found in (secrets.credentials, secrets.learned):
        # What masking left (a "Bearer [REDACTED]" header) stands for nothing to look for.
        found -= {value for value in found if "REDACTED" in value}
    if len(secrets.credentials | secrets.learned) > MAX_SECRETS:
        raise Unmaskable("the record holds too many distinct credentials to mask")
    return secrets


class _Masker:
    def __init__(self, secrets: Secrets) -> None:
        self.secrets = secrets

    # --- one string ---

    def plain(self, value: str) -> str:
        """For what holds no prose: the known credentials and issued tokens."""
        return TOKEN_PATTERN.sub(REDACTED, mask_secrets(value, self.secrets))

    def optional(self, value: str | None) -> str | None:
        return None if value is None else self.plain(value)

    def prose(self, value: str) -> str:
        """For text a person reads: also credentials that no header or field named."""
        text = mask_prose(value, self.secrets)
        text = _HEADER_LINE.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
        text = _SCHEME_CREDENTIAL.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
        text = _USER_INFO.sub(r"\1", text)
        text = _PAIR.sub(self._pair, text)
        return TOKEN_PATTERN.sub(REDACTED, text)

    @staticmethod
    def _pair(found: re.Match[str]) -> str:
        if not is_sensitive_header(found["key"]):
            return found[0]
        return f"{found['key']}{found['sep']}{REDACTED}"

    def optional_prose(self, value: str | None) -> str | None:
        return None if value is None else self.prose(value)

    def url(self, value: str) -> str:
        return self.plain(redact_url(value))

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
        masked = capture_body(text.encode("utf-8", "surrogatepass"), self.secrets, limit=None)
        return self.plain(masked.text or "")

    # --- the parts of a record ---

    def exchange(self, exchange: Exchange) -> Exchange:
        return exchange.model_copy(
            update={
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
            }
        )

    def curl(self, curl: str | None) -> str | None:
        """A curl command word by word. One that masking leaves as it is is returned as it
        was, so a command the CLI wrote (with its `"$NAME"` placeholders) is not rewritten."""
        if curl is None:
            return None
        try:
            words = shlex.split(curl)
        except ValueError:  # an unbalanced quote
            return CURL_OMITTED
        masked = [self._word(word, words[i - 1] if i else "") for i, word in enumerate(words)]
        if masked == words:
            return curl
        return " ".join(_quote(word) for word in masked)

    def _word(self, word: str, previous: str) -> str:
        if previous in _CREDENTIAL_OPTIONS:
            return REDACTED
        if previous in _HEADER_OPTIONS:
            name, colon, value = word.partition(":")
            value = value.strip()
            if not colon or _PLACEHOLDER.fullmatch(value) or value == REDACTED:
                return self.plain(word)
            masked = self.plain(redact_headers({name: value})[name])
            return word if masked == value else f"{name}: {masked}"
        if previous in _BODY_OPTIONS:
            return self.body(word) or ""
        if _URL.match(word):
            return self.url(word)
        return self.plain(word)

    def result(self, result: TestResult) -> TestResult:
        return result.model_copy(
            update={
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
                "request": self.exchange(outage.request),
                "curl": self.curl(outage.curl),
                "logs": [self.log(excerpt) for excerpt in outage.logs],
            }
        )

    def change(self, change: SuiteChange) -> SuiteChange:
        return change.model_copy(
            update={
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
                        broke.model_copy(update={"detail": self.prose(broke.detail)})
                        for broke in item.breaks
                    ],
                }
            )

        return report.model_copy(update={"canaries": [probe(item) for item in report.canaries]})

    def code(self, coverage: CodeCoverage) -> CodeCoverage:
        return coverage.model_copy(
            update={
                "source": self.locator(coverage.source),
                "error": self.optional_prose(coverage.error),
            }
        )

    def group(self, group: CauseGroup) -> CauseGroup:
        return group.model_copy(update={"signature": self.optional_prose(group.signature)})


def _quote(word: str) -> str:
    """A word of a rebuilt curl command. A header whose value is a placeholder keeps the form
    the CLI writes, so the shell still expands it."""
    found = _HEADER_PLACEHOLDER.fullmatch(word)
    if found:
        return f'{shlex.quote(found[1])}"{found[2]}"'
    return shlex.quote(word)


def mask_record(record: RunRecord) -> RunRecord:
    """The record with credentials masked, or `Unmaskable`. Statuses and ids are as they were."""
    try:
        masker = _Masker(_learn(record))
        return record.model_copy(
            update={
                "target": masker.url(record.target),
                "service_version": masker.optional(record.service_version),
                "prompt_version": masker.optional(record.prompt_version),
                "tool_version": masker.plain(record.tool_version),
                "doc_hashes": {k: masker.plain(v) for k, v in record.doc_hashes.items()},
                "results": [masker.result(r) for r in record.results],
                "outages": [masker.outage(o) for o in record.outages],
                "changes": [masker.change(c) for c in record.changes],
                "auth": [masker.auth(a) for a in record.auth],
                "cause_groups": [masker.group(g) for g in record.cause_groups],
                "canary": None if record.canary is None else masker.canary(record.canary),
                "code_coverage": None
                if record.code_coverage is None
                else masker.code(record.code_coverage),
            }
        )
    except Unmaskable:
        raise
    except Exception:  # whatever the record held: it is refused, and the text names nothing of it
        raise Unmaskable("the record could not be masked") from None


__all__ = ["CURL_OMITTED", "MAX_SECRETS", "TOKEN_PATTERN", "Unmaskable", "mask_record"]
