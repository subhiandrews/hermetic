"""Render a recorded request as a curl command."""

from __future__ import annotations

import re
import shlex

from hermetic.history.models import Exchange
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
    for name, value in exchange.request_headers.items():
        if name.lower() in _SKIPPED_HEADERS:
            continue
        if value == REDACTED:
            parts += ["-H", f'{shlex.quote(f"{name}: ")}"${_placeholder(name)}"']
        else:
            parts += ["-H", shlex.quote(f"{name}: {value}")]
    if exchange.request_body is not None and exchange.request_body_complete:
        parts += ["--data-raw", shlex.quote(exchange.request_body)]
    parts.append(shlex.quote(exchange.url))
    command = " ".join(parts)
    if exchange.request_body is not None and not exchange.request_body_complete:
        command += "  # the request had a binary or oversized body that is not reproduced here"
    return command
