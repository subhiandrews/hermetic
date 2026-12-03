"""Whether a recorded answer's body is certainly not what the spec declares for its status.

Used by the `schema` cause (`execute/causes.py`). It is a conservative check over what was
recorded, not a JSON Schema validator: it returns the first violation that is certain, and
nothing where the schema leaves any doubt, because a false `schema` label is worse than the
`expectation` it replaces.

A violation is one of: an object's `required` property that is missing (one the schema marks
`writeOnly` is not required of an answer); a value whose JSON type cannot satisfy the schema's
`type` (a string or a list, `nullable` honoured); a string or number that is none of the plain
string and number members of an `enum`; an array item or an object property that breaks its own
schema. A node that holds `allOf`, `oneOf`, `anyOf`, `not`, `if`, `then`, `else`, `contains`,
`unevaluatedItems`, `unevaluatedProperties`, `dependentRequired`, `dependentSchemas`,
`dependencies`, or a reference that was not expanded (`$ref`, `$dynamicRef`), a schema that is
not an object (`true`, `false`), a node whose `type` it does not understand, and anything beyond
the depth and size bounds, say nothing. A required property whose own schema holds one of those
keywords is not said to be missing, since it may be `writeOnly` through it. A node with
`prefixItems` says nothing of its array items. A status with more than one media type that may
be JSON (one without a schema counts) is not judged. `additionalProperties` and
`patternProperties` are not evaluated, so a property the schema does not list is never a
violation.

No value is ever put in the result: it holds the names of fields the schema lists, shown the way
the response check shows them (`security.response.shown`), and fixed words.

A recorded body is masked at capture: a field whose name looks like a credential holds
`[REDACTED]` whatever it held, and a masked value may sit inside a string. So a value that is,
or holds, that mask is never held against its schema. A body that was cut short, or that is only
described (binary, nested too deeply) is not a body to read, and is not given a verdict.
"""

from __future__ import annotations

import json
import re
from typing import Any

from hermetic.ingest.models import Operation
from hermetic.redact import NESTED_BODY, REDACTED
from hermetic.security.response import (
    MAX_DEPTH,
    MAX_NODES,
    is_json,
    json_media_types,
    json_schemas,
    only_json,
    shown,
)

# Keywords whose effect on a node this check does not follow: a node holding one is not judged,
# and a property whose own schema holds one is not said to be missing (it may be writeOnly
# through it).
_UNCLEAR = (
    "allOf",
    "oneOf",
    "anyOf",
    "not",
    "if",
    "then",
    "else",
    "contains",
    "unevaluatedItems",
    "unevaluatedProperties",
    "dependentRequired",
    "dependentSchemas",
    "dependencies",
    "$ref",
    "$dynamicRef",
)
_BOM = chr(0xFEFF)  # a byte order mark; written so that no editor can lose it
_KINDS = frozenset({"object", "array", "string", "number", "integer", "boolean", "null"})
_NOT_WHOLE = re.compile(r"(<\d+ bytes of binary data>|\.\.\. \[truncated, \d+ characters\])\Z")
_WORDS = {
    "object": "an object",
    "array": "an array",
    "string": "a string",
    "number": "a number",
    "integer": "an integer",
    "boolean": "a boolean",
    "null": "null",
}


class _Budget:
    """How many more values may be visited."""

    def __init__(self) -> None:
        self.left = MAX_NODES


def _kind_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    return "object"


def _fits(kind: str, allowed: str) -> bool:
    return kind == allowed or (kind == "integer" and allowed == "number")


def _fits_float(value: Any, allowed: str) -> bool:
    """A number with no fraction (`1.0`) is an integer in JSON Schema."""
    return allowed == "integer" and isinstance(value, float) and value.is_integer()


def _masked(value: Any) -> bool:
    return isinstance(value, str) and REDACTED in value


def _types(schema: dict[str, Any]) -> list[str] | None:
    """The types the schema allows: None when it says nothing or something not understood."""
    declared = schema.get("type")
    names = [declared] if isinstance(declared, str) else declared
    if (
        not isinstance(names, list)
        or not names
        or not all(isinstance(n, str) and n in _KINDS for n in names)
    ):
        return None
    if schema.get("nullable") is True and "null" not in names:
        names = [*names, "null"]
    return names


def _enum_misses(value: Any, schema: dict[str, Any]) -> bool:
    members = schema.get("enum")
    if not isinstance(members, list) or not members or _masked(value):
        return False
    if isinstance(value, bool) or not isinstance(value, str | int | float):
        return False
    for member in members:
        if isinstance(member, bool) or not isinstance(member, str | int | float):
            continue  # a member that is not a plain scalar cannot equal this value
        if isinstance(member, str) == isinstance(value, str) and member == value:
            return False
    return True


def _walk(value: Any, schema: Any, path: str, depth: int, budget: _Budget) -> str | None:
    if not isinstance(schema, dict) or depth > MAX_DEPTH or budget.left <= 0:
        return None
    budget.left -= 1
    if _masked(value) or any(key in schema for key in _UNCLEAR):
        return None
    where = f'"{path}"' if path else "the body"
    types = _types(schema)
    if types is None and "type" in schema:
        return None  # a type that is not understood: nothing of the node is judged
    if types is not None:
        kind = _kind_of(value)
        if not any(_fits(kind, t) or _fits_float(value, t) for t in types):
            return f"{where} is not {' or '.join(_WORDS[t] for t in types)}"
    if _enum_misses(value, schema):
        return f"{where} is not one of the values the spec lists"
    if isinstance(value, dict):
        return _object(value, schema, path, depth, budget)
    # With `prefixItems` (3.1), `items` covers only the positions past those it lists.
    if (
        isinstance(value, list)
        and "prefixItems" not in schema
        and isinstance(schema.get("items"), dict)
    ):
        for item in value:
            found = _walk(item, schema["items"], f"{path}[]", depth + 1, budget)
            if found is not None:
                return found
    return None


def _object(
    value: dict[str, Any], schema: dict[str, Any], path: str, depth: int, budget: _Budget
) -> str | None:
    properties = schema.get("properties")
    properties = properties if isinstance(properties, dict) else {}
    required = schema.get("required")
    for name in required if isinstance(required, list) else []:
        if not isinstance(name, str) or name in value:
            continue
        own = properties.get(name)
        if isinstance(own, dict) and (
            own.get("writeOnly") is True or any(key in own for key in _UNCLEAR)
        ):
            continue  # a writeOnly property is never in an answer, and may be so through allOf
        return f'"{shown(path, name)}" is missing'
    for name, own in properties.items():
        if name in value:
            found = _walk(value[name], own, shown(path, name), depth + 1, budget)
            if found is not None:
                return found
    return None


def body_violation(
    operation: Operation, status: int, content_type: str, body: str | None
) -> str | None:
    """Why the recorded `body`, answered with `status`, is certainly not what the spec declares
    for it (names and fixed words only), or None.

    None when the body was not captured whole, when the spec declares no JSON schema for the
    status, when the body is JSON that was not labelled as such, and wherever the schema is not
    clear.
    """
    if body is None or body == NESTED_BODY or _NOT_WHOLE.search(body):
        return None
    text = body.removeprefix(_BOM)  # RFC 8259 section 8.1: a parser may ignore a BOM
    if not text.strip():
        return None  # blank: no body to judge, as the response field check reads it
    schemas = json_schemas(operation, status)
    if not schemas:
        return None
    labelled = is_json(content_type)
    try:
        value = json.loads(text)
    except json.JSONDecodeError:
        if only_json(operation, status):
            return "the body is not JSON, though the spec declares only JSON for it"
        return None
    except (ValueError, RecursionError):
        # Python's own limits (an integer of over 4300 digits, nesting too deep): the body may
        # well be valid JSON, so it is not called invalid.
        return None
    if not labelled and content_type.strip():
        return None  # JSON under another label: not read as the declared kind
    # Several media types that may be JSON (counted with those that carry no schema): which one
    # the answer is cannot be told from its label alone.
    if len(schemas) != 1 or len(json_media_types(operation, status)) != 1:
        return None
    return _walk(value, schemas[0], "", 0, _Budget())
