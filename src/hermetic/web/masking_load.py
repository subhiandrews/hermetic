"""Server-side masking of an ingested load run, by the masking of a run record.

A load run carries what a run record does (exchanges, curl lines, the service's log lines) and
free text a client wrote. Rather than a second masker that could drift from the first, the
load run is laid out as a run record, `mask_record` masks that, and the pieces are read back:

- every free-text string becomes the message of one result, so a credential learned anywhere
  (an exchange's headers, a log line) is masked in a finding's text too;
- each exemplar becomes a failed result carrying its exchange and curl;
- each command line (`profile.command`, a finding's `repro`) also rides as a result's `curl`, so
  the credentials in its option values (`-u user:secret`) are learned and then masked in the
  line's own text and everywhere else; one that cannot be read as a shell line is refused;
- the value of an option or variable named like a credential (`--token VALUE`, `API_TOKEN=VALUE`)
  rides as the credential of a request, so it is learned too, since curl's option table does not
  know such names. A tool's own short flags are not known: producers write secrets as variables;
- the log excerpts ride on one more result.

The keys of the per-second error classes are free text too and are masked the same way. The
identity fields (the service, the load id, the times) are left as they are, but probed: if
masking would change one of them, it holds a credential and the run is refused (`Unmaskable`),
as it is when the masked run no longer fits its model. What `mask_record` refuses it refuses
here, with its final check that no credential is left.
"""

from __future__ import annotations

import re
import shlex
from collections.abc import Iterator
from typing import Any

from pydantic import ValidationError

from hermetic.contract.load import LoadRun
from hermetic.contract.record import Exchange, RunRecord, TestResult
from hermetic.redact import REDACTED
from hermetic.web.masking import Unmaskable, mask_record

_IDENTITY = frozenset({"schema_version", "service", "load_id", "started_at", "finished_at"})
# Carried by results of their own, not as text.
_STRUCTURAL = frozenset({"exchange", "curl", "log_excerpts", "target", "tool_version"})


def _text_slots(node: Any, top: bool = True) -> list[tuple[Any, Any]]:
    """Where free text sits in the dumped run: (container, key) pairs, in a fixed order."""
    slots: list[tuple[Any, Any]] = []
    if isinstance(node, dict):
        for key, value in node.items():
            if (top and key in _IDENTITY) or key in _STRUCTURAL:
                continue
            if isinstance(value, str):
                slots.append((node, key))
            else:
                slots.extend(_text_slots(value, top=False))
    elif isinstance(node, list):
        for index, value in enumerate(node):
            if isinstance(value, str):
                slots.append((node, index))
            else:
                slots.extend(_text_slots(value, top=False))
    return slots


_CREDENTIAL_ENDINGS = (
    "token",
    "password",
    "passwd",
    "pwd",
    "secret",
    "apikey",
    "credential",
    "credentials",
    "auth",
    "cookie",
)
_KEY_KINDS = frozenset({"api", "secret", "access", "private", "subscription", "functions"})
_PLACEHOLDER = re.compile(r"\$\{?\w+\}?")
_COMMANDS = frozenset({"command", "repro"})  # shell command lines: their option values are learned


_VAR = r"[A-Z_][A-Z0-9_]*"
# The `--auth` values of `hermetic` itself: they name environment variables, or a login file.
_HEADER_NAME = r"[!#$%&'*+\-.^_`|~0-9A-Za-z]{1,100}"  # as `--auth header:` takes it
_HERMETIC_AUTH = re.compile(
    rf"bearer={_VAR}|(?:basic|(?:oauth2-password|oauth2-client)(?:@[\w.-]+)?)={_VAR}:{_VAR}"
    rf"|header:{_HEADER_NAME}={_VAR}|query:[\w.~-]{{1,100}}={_VAR}|login=[\w./-]+\.json"
)


def _shell_line(text: str) -> bool:
    try:
        shlex.split(text)
    except ValueError:
        return False
    return True


def _names_credential(name: str) -> bool:
    """Whether an option or variable name says its value is a credential: judged by its last
    word, so `--api-key` and `API_TOKEN` are, and `--max-tokens` and `--sort-key` are not."""
    words = re.split(r"[-_.]", name.lower())
    if words[-1] == "key":
        return len(words) == 1 or words[-2] in _KEY_KINDS
    return words[-1].endswith(_CREDENTIAL_ENDINGS)


def _assignments(words: list[str]) -> Iterator[tuple[str, str]]:
    """(name, value) of a command line's `--name value`, `--name=value` and `NAME=value`."""
    for index, word in enumerate(words):
        name, equals, value = word.partition("=")
        if word.startswith("-"):
            if not equals:
                following = words[index + 1] if index + 1 < len(words) else ""
                value = "" if following.startswith("-") else following  # another option
            yield name.lstrip("-"), value
        elif equals:
            yield name, value
        if equals and word.startswith("-") and "=" in value:  # `--env=API_TOKEN=value`
            inner, _, text = value.partition("=")
            yield inner, text


def _option_secrets(line: str) -> list[str]:
    """The credentials a command line names as such, which curl's own option table does not
    know. A placeholder (`$TOKEN`), a URL or an already masked value is not one.
    Of `user:password` the password is a credential by itself too. This is best-effort: free-form
    command lines cannot be read completely, so producers write secrets as variables."""
    found: list[str] = []
    words = shlex.split(line)
    if words[:1] == ["hermetic"]:  # its `--auth` takes variable names, which a repro needs
        words = [
            "$NAMED" if before == "--auth" and _HERMETIC_AUTH.fullmatch(w) else w
            for before, w in zip(["", *words], words, strict=False)
        ]
    for name, value in _assignments(words):
        if not _names_credential(name) or _PLACEHOLDER.fullmatch(value) or "://" in value:
            continue
        for part in (value, value.partition(":")[2]):
            if part and REDACTED not in part:
                found.append(part)
    return found


def _hint(value: str) -> TestResult:
    """A result whose request carries `value` as a credential, so that masking learns it."""
    exchange = Exchange(
        method="GET",
        url="http://hint.invalid/",
        request_headers={"Authorization": value},
        request_body=None,
        status_code=0,
        response_headers={},
        response_body=None,
        duration_ms=0.0,
    )
    return _result("hint", "failed", exchanges=[exchange])


def _result(test_id: str, status: str, **fields: Any) -> TestResult:
    return TestResult.model_validate(
        {
            "test_id": test_id,
            "operation_id": None,
            "status": status,
            "duration_ms": 0.0,
            "message": None,
            "exchanges": [],
            "curl": None,
            **fields,
        }
    )


def mask_load(run: LoadRun) -> LoadRun:
    """The load run with credentials masked, or `Unmaskable`. Ids and numbers are as they were."""
    data = run.model_dump(mode="python")
    slots = _text_slots(data)
    classes = [(n, c, v) for n, b in enumerate(data["series"]) for c, v in b["errors"].items()]
    probed = [str(data[k]) for k in sorted(_IDENTITY) if data.get(k) is not None]
    texts = [c[k] for c, k in slots] + [c for _, c, _ in classes] + probed
    results = [_result(f"text-{n}", "passed", message=t) for n, t in enumerate(texts)]
    results += [
        _result(f"exemplar-{n}", "failed", exchanges=[e.exchange], curl=e.curl)
        for n, e in enumerate(run.exemplars)
    ]
    commands = [(c, k) for c, k in slots if k in _COMMANDS]
    if not all(_shell_line(c[k]) for c, k in commands):  # its credentials could not be learned
        raise Unmaskable("a command line of the load run cannot be read to mask it")
    results += [_result(f"command-{n}", "failed", curl=c[k]) for n, (c, k) in enumerate(commands)]
    results += [_hint(v) for c, k in commands for v in _option_secrets(c[k])]
    results.append(_result("logs", "failed", logs=run.log_excerpts))
    masked = mask_record(
        RunRecord(
            run_id=run.load_id,
            started_at=run.started_at,
            finished_at=run.finished_at or run.started_at,
            target=run.target,
            spec_hash=None,
            doc_hashes={},
            prompt_version=None,
            tool_version=run.tool_version,
            results=results,
        )
    )
    out = [r.message for r in masked.results[: len(texts)]]
    if out[len(slots) + len(classes) :] != probed:
        raise Unmaskable("the load run's id or time holds a credential")
    for (container, key), text in zip(slots, out, strict=False):
        container[key] = text
    for bucket in data["series"]:
        bucket["errors"] = {}
    for (n, _, count), text in zip(classes, out[len(slots) :], strict=False):
        errors = data["series"][n]["errors"]  # two classes masked to one are added together
        errors[text] = errors.get(text, 0) + count
    exemplars = masked.results[len(texts) : len(texts) + len(run.exemplars)]
    for exemplar, result in zip(data["exemplars"], exemplars, strict=True):
        exemplar["exchange"] = result.exchanges[0].model_dump(mode="python")
        exemplar["curl"] = result.curl
    data["log_excerpts"] = [e.model_dump(mode="python") for e in masked.results[-1].logs]
    data["target"] = masked.target
    data["tool_version"] = masked.tool_version
    try:
        return LoadRun.model_validate(data)
    except ValidationError:  # e.g. masking made a field longer than its limit
        raise Unmaskable("the load run no longer fits its limits once masked") from None
