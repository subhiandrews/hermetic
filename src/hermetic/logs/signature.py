"""The error a service logged while a test ran, reduced to a line that many failures can share.

A hundred tests that each got a 500 are rarely a hundred faults: the service's own log says which
error it hit. This picks one line from a failing test's log excerpts and strips what differs from
one request to the next (quoted values, paths, ids, numbers), so failures that hit the same error
read the same. It knows no framework; it looks for three shapes, in this order, and the first
line of the first shape found wins:

1. an exception line: one that starts with a class name ending in `Exception` or `Error` (a
   capitalized name, or exactly one of those two words), dotted or not, followed by `:` or the
   line's end (Java's `org.x.FooException: ...`, Python's last traceback
   line `ValueError: ...`). The signature is the name alone, without its package or message.
2. a line logged at error level or worse: a JSON object whose `level` (or `severity`) is one of
   them, read as its `msg` (or `message`) and its `error`; or a plain line with the level as a
   word (`ERROR`, `level=error`), read from after the level.
3. the same at warning level.

Lines that carry another test's trace id are passed over: they belong to that test.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable

from hermetic.contract.record import LogExcerpt
from hermetic.text import printable

MAX_SIGNATURE_CHARS = 120
MAX_LINE_CHARS = 4096  # longer lines are not parsed: a signature comes from a line, not a dump

_ERROR_LEVELS = frozenset({"error", "err", "fatal", "panic", "critical", "crit", "severe", "alert"})
_WARN_LEVELS = frozenset({"warn", "warning"})

_EXCEPTION = re.compile(r"^\s*(?:[A-Za-z_$][\w$]*\.)*((?:[A-Z][\w$]*)?(?:Exception|Error))(?::|$)")
# An upper-case level word anywhere (`ERROR Foo - ...`, `[WARN] ...`), or any case after `level=`:
# a lower-case `error` in running text is not a level.
_PLAIN_LEVEL = re.compile(
    r"(?:\blevel=\"?([A-Za-z]+)\"?|\b(ERROR|FATAL|PANIC|CRITICAL|SEVERE|WARN|WARNING)\b)"
    r"[:\]]?\s*(.*)"
)
_LOGFMT_MSG = re.compile(r"\bmsg=(?:\"((?:[^\"\\]|\\.)*)\"|(\S+))")

_QUOTED = re.compile(r"'[^']*'|\"[^\"]*\"|`[^`]*`")
_URL = re.compile(r"\b[a-z][a-z0-9+.-]*://\S+")
_PATH = re.compile(r"(?<![\w.])/[^\s,;:)\]]+")
_UUID = re.compile(r"\b[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}\b")
# Hex of six or more digits that mixes digits and letters (an all-digit run is a number), or 0x.
_HEX = re.compile(
    r"\b(?=[0-9a-fA-F]*\d)(?=[0-9a-fA-F]*[a-fA-F])[0-9a-fA-F]{6,}\b|\b0x[0-9a-fA-F]+\b"
)
_NUMBER = re.compile(r"\d+")
_SPACE = re.compile(r"\s+")


def error_signature(excerpts: Iterable[LogExcerpt], test_id: str) -> str | None:
    """The normalized error line of `test_id`'s excerpts, or None when none has one."""
    lines = [line for excerpt in excerpts for line in _own_lines(excerpt, test_id)]
    for read in (_exception, _at_error_level, _at_warning_level):
        for line in lines:
            # A line that normalizes to nothing (`ERROR ...`) names no error: keep looking.
            # printable again: a JSON line's escapes decode back to the control characters
            # the excerpt had made harmless, and the signature is shown on terminals too.
            signature = normalize(printable(found)) if (found := read(line)) else ""
            if signature:
                return signature
    return None


def normalize(text: str) -> str:
    """`text` with what differs between requests replaced, on one line of bounded length."""
    text = _QUOTED.sub('"…"', text)
    text = _URL.sub("<url>", text)
    text = _PATH.sub("<path>", text)
    text = _UUID.sub("<id>", text)
    text = _HEX.sub("<id>", text)
    text = _NUMBER.sub("<n>", text)
    text = _SPACE.sub(" ", text).strip().rstrip(".")
    if len(text) > MAX_SIGNATURE_CHARS:
        text = text[: MAX_SIGNATURE_CHARS - 1].rstrip() + "…"
    return text


def _own_lines(excerpt: LogExcerpt, test_id: str) -> list[str]:
    others = {mark.line for mark in excerpt.marks if mark.test_id != test_id}
    return [
        line
        for index, line in enumerate(excerpt.text.split("\n"))
        if index not in others and len(line) <= MAX_LINE_CHARS
    ]


def _exception(line: str) -> str | None:
    # The name alone: its message names the parameter or value at fault, which would split one
    # fault (a type mismatch on every id parameter) into one group per parameter.
    match = _EXCEPTION.match(line)
    return None if match is None else match.group(1)


def _at_error_level(line: str) -> str | None:
    return _at_level(line, _ERROR_LEVELS)


def _at_warning_level(line: str) -> str | None:
    return _at_level(line, _WARN_LEVELS)


def _at_level(line: str, levels: frozenset[str]) -> str | None:
    stripped = line.strip()
    if stripped.startswith("{"):
        return _json_line(stripped, levels)
    match = _PLAIN_LEVEL.search(line)
    if match is None or (match.group(1) or match.group(2)).lower() not in levels:
        return None
    rest = match.group(3)
    logfmt = _LOGFMT_MSG.search(rest)
    if logfmt is not None:
        return logfmt.group(1) or logfmt.group(2)
    return rest.strip() or None


def _json_line(line: str, levels: frozenset[str]) -> str | None:
    """`line` starts with `{`, so when it parses at all it is an object."""
    try:
        entry: dict[str, object] = json.loads(line)
    except (ValueError, RecursionError):  # the service writes the line: nesting is not bounded
        return None
    level = entry.get("level", entry.get("severity"))
    if not isinstance(level, str) or level.lower() not in levels:
        return None
    parts = [
        value
        for value in (entry.get("msg", entry.get("message")), entry.get("error"))
        if isinstance(value, str) and value
    ]
    return ": ".join(parts) or None
