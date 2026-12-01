"""Read past the slips a generated spec often has, before it is validated.

A spec written by a tool from code (a Go service's annotations, say) can be published with a
field left empty where the standard wants it absent or filled. Each slip handled here has one
reading that changes nothing a test relies on, so the spec is read that way and the run is told,
instead of the whole service being refused. Anything else is left for the validator to report.

This runs on a document nobody has checked yet, so every step looks at shapes before it trusts
them.
"""

from __future__ import annotations

from typing import Any

_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")
_MAX_NAMED = 5  # operations named in one note; the rest are counted


def repair(spec: dict[str, Any]) -> list[str]:
    """Change `spec` in place where it has a known slip, and say what was read differently."""
    notes: list[str] = []
    if "swagger" in spec:
        if spec.get("host") == "":
            # 2.0: without `host`, the host serving the document is meant. Empty says the same.
            del spec["host"]
            notes.append("the empty `host` is read as no host")
        _binary_file_responses(spec)
    undocumented = [where for where, operation in _operations(spec) if _no_responses(operation)]
    if undocumented:
        named = ", ".join(undocumented[:_MAX_NAMED])
        more = len(undocumented) - _MAX_NAMED
        notes.append(
            f"{len(undocumented)} operation(s) list no response ({named}"
            f"{f' and {more} more' if more > 0 else ''}): each is read as having one "
            "undocumented response"
        )
    return notes


def _operations(spec: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    paths = spec.get("paths")
    if not isinstance(paths, dict):
        return []
    found: list[tuple[str, dict[str, Any]]] = []
    for path, item in paths.items():
        if not isinstance(item, dict):
            continue
        for method in _METHODS:
            operation = item.get(method)
            if isinstance(operation, dict):
                found.append((f"{method.upper()} {path}", operation))
    return found


def _no_responses(operation: dict[str, Any]) -> bool:
    """Give an operation whose `responses` is empty the one entry that asserts nothing."""
    if operation.get("responses") != {}:
        return False
    operation["responses"] = {"default": {"description": "not documented"}}
    return True


def _binary_file_responses(spec: dict[str, Any]) -> None:
    """A 2.0 response may have `schema: {type: file}`: a download. That is valid 2.0, but the
    validator knows `file` only for a form field, so it is written the way 3.0 says it."""
    shared = spec.get("responses")
    groups: list[Any] = [shared] if isinstance(shared, dict) else []
    groups += [operation.get("responses") for _, operation in _operations(spec)]
    for responses in groups:
        if not isinstance(responses, dict):
            continue
        for response in responses.values():
            schema = response.get("schema") if isinstance(response, dict) else None
            if isinstance(schema, dict) and schema.get("type") == "file":
                schema["type"], schema["format"] = "string", "binary"
