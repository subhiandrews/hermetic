"""Render a recorded request as a curl command."""

from __future__ import annotations

import re
import shlex

from hermetic.contract.record import Exchange
from hermetic.redact import REDACTED

# Headers curl or the server sets itself; replaying them only adds noise or breaks the repro.
_SKIPPED_HEADERS = frozenset(
    {"host", "content-length", "connection", "accept-encoding", "user-agent", "transfer-encoding"}
)


def _placeholder(name: str) -> str:
    cleaned = re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_") or "SECRET"
    # A shell reads `$1_X` as positional parameter 1 followed by `_X`.
    return f"H_{cleaned}" if cleaned[0].isdigit() else cleaned


def build_curl(exchange: Exchange) -> str:
    """A curl command for the exchange's request.

    Redacted header values become `$NAME` placeholders (double-quoted so a shell expands
    them), so a copied command works once the variable is set. The header name stays as sent,
    single-quoted before the placeholder: `api_key` is a different header from `api-key`, and
    a name may hold `$`, `'` or a backtick, which only single quotes keep literal.
    """
    parts = ["curl", "-sS", "-i", "-X", shlex.quote(exchange.method)]
    # Names such as `api_key` and `api-key` read as the same variable: the second gets a number,
    # so one variable never stands for two credentials.
    taken: set[str] = set()
    variables: dict[str, str] = {}  # header name (lower-cased) -> its placeholder
    # base -> the last number tried, so many names reading alike cost no more than any others.
    numbers: dict[str, int] = {}
    for name, value in exchange.request_headers.items():
        if name.lower() in _SKIPPED_HEADERS:
            continue
        if value == REDACTED:
            variable = variables.get(name.lower())
            if variable is None:
                base = variable = _placeholder(name)
                count = numbers.get(base, 1)
                while variable in taken:
                    count += 1
                    variable = f"{base}_{count}"
                numbers[base] = count
                taken.add(variable)
                variables[name.lower()] = variable
            parts += ["-H", f'{shlex.quote(f"{name}: ")}"${variable}"']
        else:
            parts += ["-H", shlex.quote(f"{name}: {value}")]
    if exchange.request_body is not None and exchange.request_body_complete:
        parts += ["--data-raw", shlex.quote(exchange.request_body)]
    parts.append(shlex.quote(exchange.url))
    command = " ".join(parts)
    if exchange.request_body_dropped:
        command += "  # the request body was not kept"
    elif exchange.request_body is not None and not exchange.request_body_complete:
        command += "  # the request had a binary or oversized body that is not reproduced here"
    return command
