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
- the value of an option named like a credential (`--token VALUE`) rides as the credential of a
  request, so it is learned too, since curl's option table does not know such options;
- the log excerpts ride on one more result.

The keys of the per-second error classes are free text too and are masked the same way. The
identity fields (the service, the load id, the times) are left as they are, but probed: if
masking would change one of them, it holds a credential and the run is refused (`Unmaskable`),
as it is when the masked run no longer fits its model. What `mask_record` refuses it refuses
here, with its final check that no credential is left.
"""

from __future__ import annotations

import shlex
from typing import Any

from pydantic import ValidationError

from hermetic.contract.load import LoadRun
from hermetic.contract.record import Exchange, RunRecord, TestResult
from hermetic.redact import REDACTED, is_sensitive_header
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


_COMMANDS = frozenset({"command", "repro"})  # shell command lines: their option values are learned


def _shell_line(text: str) -> bool:
    try:
        shlex.split(text)
    except ValueError:
        return False
    return True


def _option_secrets(line: str) -> list[str]:
    """The values of the options of a command line whose names say they hold a credential
    (`--token VALUE`, `--password=VALUE`), which curl's own option table does not know. A
    placeholder (`$TOKEN`) or an already masked value is not one."""
    words = shlex.split(line)
    found: list[str] = []
    for index, word in enumerate(words):
        if not word.startswith("-"):
            continue
        name, equals, value = word.lstrip("-").partition("=")
        if not equals:
            value = words[index + 1] if index + 1 < len(words) else ""
        if is_sensitive_header(name) and value and not value.startswith(("$", "-")):
            found.append(value)
    return [v for v in found if REDACTED not in v]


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
