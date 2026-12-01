"""Parse and validate an OpenAPI 3.x document into operations."""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import re
import stat
from collections.abc import Hashable
from itertools import islice
from pathlib import Path
from typing import Any, cast
from urllib.parse import unquote

import yaml
from openapi_spec_validator.exceptions import OpenAPISpecValidatorError
from openapi_spec_validator.shortcuts import get_validator_cls
from referencing.exceptions import Unresolvable
from yaml.nodes import MappingNode

from hermetic.ingest.errors import IngestError
from hermetic.ingest.models import (
    Json,
    OAuthFlow,
    Operation,
    Parameter,
    RequestBody,
    Response,
    SecurityScheme,
)
from hermetic.text import printable

HTTP_METHODS = ("get", "put", "post", "delete", "options", "head", "patch", "trace")

# Node caps. A few KB of YAML can expand into billions of nodes (alias bombs, or schemas that
# reference each other with fan-out), so every traversal that copies the document is bounded.
MAX_SPEC_BYTES = 25_000_000  # the spec file; the read itself is capped at this size + 1 byte
MAX_SPEC_PROBLEMS = 20  # validation errors listed for one document
MAX_SPEC_NODES = 1_000_000  # the whole document, after YAML aliases are expanded
MAX_EXPANDED_NODES = 500_000  # one path item, after its $refs are inlined
MAX_TOTAL_EXPANDED_NODES = 2_000_000  # all path items together: bounds total memory


class Budget:
    def __init__(self, limit: int, what: str, parent: Budget | None = None) -> None:
        self._limit = limit
        self._left = limit
        self._what = what
        self._parent = parent  # every node spent here is also spent against the parent

    def spend(self) -> None:
        if self._parent is not None:
            self._parent.spend()
        self._left -= 1
        if self._left < 0:
            raise IngestError(
                f"{self._what} is too large or has too much shared structure "
                f"(more than {self._limit} nodes)"
            )


def canonical_hash(value: Any) -> str:
    """SHA-256 of a JSON-serialisable value, independent of key order and formatting."""
    try:
        blob = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        # UnicodeEncodeError (a ValueError) comes from here: a JSON "\ud800" escape loads fine
        # but is not encodable.
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()
    except (TypeError, ValueError, RecursionError) as exc:
        raise IngestError(f"cannot hash document: {exc}") from exc


def _normalise(node: Any, budget: Budget) -> Any:
    """Turn what YAML can produce into plain JSON types: integer keys become strings (``200:``
    next to ``default:``), dates become ISO strings, anything else non-JSON is rejected.

    Other non-string keys are rejected rather than converted: YAML 1.1 reads ``on``, ``yes``
    and ``null`` as booleans and None, and ``str()`` would silently rename them."""
    budget.spend()
    if isinstance(node, dict):
        normalised: dict[str, Any] = {}
        for key, value in node.items():
            if isinstance(key, bool) or not isinstance(key, str | int):
                raise IngestError(f"unsupported key {key!r} in spec; quote it to use it as text")
            name = str(key)
            if name in normalised:  # e.g. `200:` and `"200":` in the same mapping
                raise IngestError(f"duplicate key {name!r} in spec")
            normalised[name] = _normalise(value, budget)
        return normalised
    if isinstance(node, list):
        return [_normalise(value, budget) for value in node]
    if isinstance(node, datetime.date):  # datetime.datetime is a subclass
        return node.isoformat()
    if isinstance(node, float) and not math.isfinite(node):
        # YAML `.nan` / `.inf` and JSON NaN / Infinity load as floats, but JSON cannot
        # represent them: the hash would emit invalid tokens and the printed model `null`.
        raise IngestError("unsupported number (NaN or infinity) in spec")
    if node is None or isinstance(node, str | int | float | bool):
        return node
    raise IngestError(f"unsupported value of type {type(node).__name__} in spec")


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """``object_pairs_hook`` that refuses a JSON object with the same key twice."""
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise IngestError(f"duplicate key {key!r} in spec")
        result[key] = value
    return result


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a mapping with the same key twice. The default keeps the
    last one silently, so two ``get:`` blocks under one path would lose the first."""

    def construct_mapping(self, node: MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        seen: set[Hashable] = set()
        for key_node, _ in node.value:
            if key_node.tag == "tag:yaml.org,2002:merge":  # `<<: *anchor` may repeat
                continue
            key = self.construct_object(key_node, deep=deep)
            if not isinstance(key, Hashable):
                continue  # the parent class reports unhashable keys
            if key in seen:
                raise IngestError(f"duplicate key {key!r} in spec")
            seen.add(key)
        return super().construct_mapping(node, deep=deep)


def load_spec_file(path: Path) -> Json:
    """Read a JSON or YAML OpenAPI file into a dict of plain JSON types. Does not validate it."""
    try:
        # stat() raises for a missing or unreadable path (reported as "cannot read"); a device
        # or FIFO reports size 0 and can be endless or block, so only regular files are read.
        if not stat.S_ISREG(path.stat().st_mode):
            raise IngestError(f"spec {path} is not a regular file")
        with path.open("rb") as handle:
            # The read is bounded, not just the size on disk: a file can grow after it is
            # checked, and a size is only a claim.
            raw = handle.read(MAX_SPEC_BYTES + 1)
        if len(raw) > MAX_SPEC_BYTES:
            raise IngestError(f"spec {path} is larger than {MAX_SPEC_BYTES} bytes")
        text = raw.decode("utf-8-sig")  # tolerate the BOM some editors add; json.loads rejects it
    except (OSError, UnicodeDecodeError) as exc:
        raise IngestError(f"cannot read spec {path}: {exc}") from exc
    try:
        if path.suffix.lower() == ".json":
            data = json.loads(text, object_pairs_hook=_no_duplicates)
        else:
            data = yaml.load(text, Loader=_UniqueKeyLoader)  # a SafeLoader subclass
        if not isinstance(data, dict):
            raise IngestError(f"spec {path} must be a JSON/YAML object at the top level")
        normalised: Json = _normalise(data, Budget(MAX_SPEC_NODES, "spec"))
    except (ValueError, yaml.YAMLError, RecursionError) as exc:
        # ValueError covers JSONDecodeError and also an integer literal over Python's
        # 4300-digit limit, which both parsers raise as a plain ValueError.
        raise IngestError(f"cannot parse spec {path}: {exc}") from exc
    return normalised


def _reject_external_refs(spec: Json) -> None:
    """Refuse any ``$ref`` that is not a local ``#/...`` pointer. This must run before the
    validator, whose resolver would otherwise fetch http(s) URLs or read local files."""
    stack: list[Any] = [spec]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and not ref.startswith("#/"):
                raise IngestError(
                    f"unsupported $ref {ref!r}: only local '#/...' references are supported"
                )
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)


def validate_spec(spec: Json) -> None:
    """Reject anything that is not a valid OpenAPI 3.x document."""
    version = spec.get("openapi")
    if not isinstance(version, str) or not version.startswith("3."):
        raise IngestError(
            f"only OpenAPI 3.x or Swagger 2.0 is supported (found openapi={version!r})"
            f"{_QUOTE_HINT if isinstance(version, float) else ''}"
        )
    _validate(spec)


def validate_swagger2(spec: Json) -> None:
    """Reject anything that is not a valid Swagger 2.0 document."""
    version = spec.get("swagger")
    if version != "2.0":
        raise IngestError(
            f"only Swagger 2.0 is supported (found swagger={version!r})"
            f"{_QUOTE_HINT if isinstance(version, float) else ''}"
        )
    _validate(spec)


# YAML reads an unquoted 2.0 or 3.0 as a number, which is not the string the format requires.
_QUOTE_HINT = "; put the version in quotes"


def _validate(spec: Json) -> None:
    _reject_external_refs(spec)
    foreign = _set_aside_foreign_patterns(spec)
    try:
        # Every problem, not the first: a spec with three slips should take one pass to fix.
        found = list(islice(get_validator_cls(spec)(spec).iter_errors(), MAX_SPEC_PROBLEMS + 1))
    except (OpenAPISpecValidatorError, Unresolvable, RecursionError) as exc:
        raise IngestError(f"invalid OpenAPI document: {exc}") from exc
    except Exception as exc:
        # The validator is third-party code reading untrusted input and can fail on unusual
        # documents (a scalar `x-` entry under `paths` raises a bare KeyError).
        raise IngestError(
            f"cannot validate OpenAPI document ({type(exc).__name__}: {exc})"
        ) from exc
    finally:
        for node, pattern in foreign:
            node["pattern"] = pattern
    if found:
        raise IngestError(_problems(found))


def _problems(found: list[Any]) -> str:
    """One line for each validation error: where it is, then what the validator said."""
    # Both parts quote the spec (a path holds its keys as typed), and this goes to a terminal.
    lines = [
        f"{printable(str(getattr(error, 'json_path', '$')))}: "
        f"{printable(str(getattr(error, 'message', error))[:300])}"
        for error in found[:MAX_SPEC_PROBLEMS]
    ]
    if len(lines) == 1:
        return f"invalid OpenAPI document: {lines[0]}"
    count = f"the first {MAX_SPEC_PROBLEMS}" if len(found) > MAX_SPEC_PROBLEMS else str(len(found))
    return f"invalid OpenAPI document, {count} problems:\n" + "\n".join(f"- {x}" for x in lines)


def _set_aside_foreign_patterns(spec: Json) -> list[tuple[dict[str, Any], str]]:
    """Swap each ``pattern`` that Python's ``re`` cannot compile for a placeholder, and return
    what to put back.

    OpenAPI patterns are ECMA 262 regular expressions, and specs written for Java or JavaScript
    use syntax Python rejects (``\\p{L}``), which the validator reports as an invalid document.
    The text is kept as written; only the validation pass does not look at it."""
    foreign: list[tuple[dict[str, Any], str]] = []
    stack: list[Any] = [spec]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            pattern = node.get("pattern")
            if isinstance(pattern, str) and _ecma_only(pattern) and not _compiles(pattern):
                foreign.append((node, pattern))
                node["pattern"] = ".*"
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return foreign


# Syntax that ECMA 262 (and Java) accept and Python's `re` does not: Unicode property escapes
# (`\p{L}`), code point escapes (`\u{1F600}`), and `(?<name>...)` / `\k<name>` named groups.
# A pattern that fails to compile without any of these is broken in ECMA too and stays an error.
_ECMA_ONLY = re.compile(r"\\[pP]\{|\\u\{|\(\?<[A-Za-z_$]|\\k<")


def _ecma_only(pattern: str) -> bool:
    return _ECMA_ONLY.search(pattern) is not None


def _compiles(pattern: str) -> bool:
    try:
        re.compile(pattern)
    except (re.error, RecursionError, OverflowError):
        return False
    return True


def _is_array_index(key: str) -> bool:
    """RFC 6901 array index: ASCII digits, no leading zeros (``-`` is not resolvable)."""
    return key.isascii() and key.isdigit() and (key == "0" or not key.startswith("0"))


def _resolve_pointer(root: Json, ref: str) -> Any:
    node: Any = root
    # A $ref is a URI fragment (RFC 6901 section 6): percent-decode it, then split.
    for part in unquote(ref[2:]).split("/"):
        key = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and key in node:
            node = node[key]
        elif (
            isinstance(node, list)
            and _is_array_index(key)
            and len(key) <= len(str(len(node)))  # also keeps int() clear of its 4300-digit limit
            and int(key) < len(node)
        ):
            node = node[int(key)]
        else:
            raise IngestError(f"unresolvable $ref {ref!r}")
    return node


def _keeps_ref_siblings(root: Json) -> bool:
    """OpenAPI 3.0 ignores keys next to ``$ref``; 3.1 (JSON Schema 2020-12) gives them
    meaning, for example a ``description`` or ``maxLength`` beside a referenced schema."""
    version = root.get("openapi")
    return isinstance(version, str) and not version.startswith("3.0")


def deref(
    node: Any,
    root: Json,
    _stack: tuple[str, ...] = (),
    _budget: Budget | None = None,
) -> Any:
    """Inline local ``$ref`` pointers. A reference to a schema already being expanded
    (a recursive schema) is left as ``{"$ref": ...}`` instead of looping forever, and the
    total size of the expansion is capped at ``MAX_EXPANDED_NODES``."""
    budget = _budget or Budget(MAX_EXPANDED_NODES, "operation after inlining references")
    budget.spend()
    if isinstance(node, dict):
        ref = node.get("$ref")
        if isinstance(ref, str):
            if not ref.startswith("#/"):
                raise IngestError(
                    f"unsupported $ref {ref!r}: only local '#/...' references are supported"
                )
            if ref in _stack:
                return {"$ref": ref}
            target = deref(_resolve_pointer(root, ref), root, (*_stack, ref), budget)
            if _keeps_ref_siblings(root) and isinstance(target, dict):
                siblings = {
                    k: deref(v, root, _stack, budget) for k, v in node.items() if k != "$ref"
                }
                return {**target, **siblings}
            return target
        return {key: deref(value, root, _stack, budget) for key, value in node.items()}
    if isinstance(node, list):
        return [deref(value, root, _stack, budget) for value in node]
    return node


def _synthesized_id(method: str, path: str) -> str:
    return f"{method}_{re.sub(r'[^a-zA-Z0-9]+', '_', path).strip('_')}"


def _parameter_schema(raw: Json) -> tuple[Json | bool, str | None]:
    """A parameter has either ``schema`` or a one-entry ``content`` map; return the schema
    and, for the ``content`` form, its media type."""
    if "schema" in raw:
        return raw["schema"], None
    content = raw.get("content", {})
    if content:
        media_type, body = next(iter(content.items()))
        return body.get("schema", {}), media_type
    return {}, None


def _parameters(path_level: list[Json], op_level: list[Json]) -> list[Parameter]:
    merged: dict[tuple[str, str], Json] = {}
    for raw in (*path_level, *op_level):  # operation-level overrides path-level
        merged[(raw["in"], raw["name"])] = raw
    parameters: list[Parameter] = []
    for raw in merged.values():
        schema, media_type = _parameter_schema(raw)
        parameters.append(
            Parameter(
                name=raw["name"],
                location=raw["in"],
                # path parameters are always required in OpenAPI
                required=bool(raw.get("required", False)) or raw["in"] == "path",
                json_schema=schema,
                media_type=media_type,
            )
        )
    return parameters


def _content(raw: Json) -> dict[str, Json | bool]:
    return {media: body.get("schema", {}) for media, body in raw.items()}


def _resolve_security_schemes(spec: Json, total: Budget) -> Json:
    """Resolve ``components.securitySchemes`` once, charged to the document-wide budget."""
    defined = spec.get("components", {}).get("securitySchemes", {})
    try:
        return cast(
            Json,
            deref(
                defined,
                spec,
                _budget=Budget(MAX_EXPANDED_NODES, "security schemes after inlining", total),
            ),
        )
    except RecursionError as exc:
        raise IngestError("security schemes: references are nested too deeply") from exc


def _security_schemes(digests: dict[str, str], security: list[dict[str, list[str]]]) -> Json:
    """Digests of the schemes an operation's requirements name. Only those: changing an
    unrelated scheme must not mark every operation. Digests, not definitions, because each
    scheme is hashed once instead of once per operation that names it."""
    names = sorted({name for requirement in security for name in requirement})
    return {name: digests[name] for name in names if name in digests}


def _text(value: object) -> str | None:
    """A string from the spec, or None: a malformed field is left out, not an error."""
    return value if isinstance(value, str) else None


def _flow(raw: Json) -> OAuthFlow:
    scopes = raw.get("scopes")
    return OAuthFlow(
        token_url=_text(raw.get("tokenUrl")),
        authorization_url=_text(raw.get("authorizationUrl")),
        refresh_url=_text(raw.get("refreshUrl")),
        scopes={
            key: value
            for key, value in (scopes.items() if isinstance(scopes, dict) else ())
            if isinstance(value, str)  # keys are strings: the loader converts them
        },
    )


def _scheme_models(resolved: Json) -> dict[str, SecurityScheme]:
    """The spec's security schemes by name, for a later stage that has to act on one.

    Only what the standard defines for each type, and not a scheme's own description. Tolerant: a
    scheme that is not an object with a string `type`, or a field of the wrong kind, is left
    out, because a spec that ingested before must still ingest.
    """
    found: dict[str, SecurityScheme] = {}
    for name, raw in resolved.items():
        kind = raw.get("type") if isinstance(raw, dict) else None
        if not isinstance(kind, str):
            continue
        flows = raw.get("flows")
        found[str(name)] = SecurityScheme(
            type=kind,
            name=_text(raw.get("name")),
            location=_text(raw.get("in")),
            scheme=_text(raw.get("scheme")),
            bearer_format=_text(raw.get("bearerFormat")),
            flows={
                str(flow): _flow(body)
                for flow, body in (flows.items() if isinstance(flows, dict) else ())
                if isinstance(body, dict)
            },
            open_id_connect_url=_text(raw.get("openIdConnectUrl")),
        )
    return found


def build_operations_and_schemes(spec: Json) -> tuple[list[Operation], dict[str, SecurityScheme]]:
    """The operations and the security schemes, the schemes resolved once under one budget."""
    total = Budget(MAX_TOTAL_EXPANDED_NODES, "document after inlining references")
    resolved = _resolve_security_schemes(spec, total)
    return _operations(spec, total, resolved), _scheme_models(resolved)


def _operations(spec: Json, total: Budget, schemes: Json) -> list[Operation]:
    """One Operation per path+method, in document order, with references resolved."""
    operations: list[Operation] = []
    seen_ids: set[str] = set()
    default_security = spec.get("security", [])
    scheme_digests = {name: canonical_hash(definition) for name, definition in schemes.items()}
    for path, raw_item in spec.get("paths", {}).items():
        if not path.startswith("/"):
            continue  # a specification extension (`x-...`), not a path item
        try:
            item = deref(
                raw_item,
                spec,
                _budget=Budget(MAX_EXPANDED_NODES, "operation after inlining references", total),
            )
        except RecursionError as exc:
            raise IngestError(f"{path}: references are nested too deeply") from exc
        if "$ref" in item:  # deref leaves a reference only where it would loop forever
            raise IngestError(f"{path}: path item references itself")
        for method in HTTP_METHODS:
            if method not in item:
                continue
            raw = item[method]
            op_id = raw.get("operationId") or _synthesized_id(method, path)
            if op_id in seen_ids:
                raise IngestError(f"duplicate operationId {op_id!r} ({method.upper()} {path})")
            seen_ids.add(op_id)
            security = raw.get("security", default_security)
            # most specific wins: operation, then path item, then document
            servers = raw.get("servers", item.get("servers", spec.get("servers", [])))
            body = raw.get("requestBody")
            operations.append(
                Operation(
                    operation_id=op_id,
                    method=method.upper(),
                    path=path,
                    summary=raw.get("summary"),
                    description=raw.get("description"),
                    tags=raw.get("tags", []),
                    deprecated=bool(raw.get("deprecated", False)),
                    parameters=_parameters(item.get("parameters", []), raw.get("parameters", [])),
                    request_body=(
                        RequestBody(
                            required=bool(body.get("required", False)),
                            content=_content(body.get("content", {})),
                        )
                        if body
                        else None
                    ),
                    responses=[
                        Response(
                            status=str(status),
                            description=resp.get("description", ""),
                            content=_content(resp.get("content", {})),
                        )
                        for status, resp in raw.get("responses", {}).items()
                        if not status.startswith("x-")  # specification extension
                    ],
                    security=security,
                    fragment_hash=canonical_hash(
                        {
                            "method": method,
                            "path": path,
                            "path_parameters": item.get("parameters", []),
                            "operation": raw,
                            # What the operation inherits also decides its behaviour: the
                            # document-level defaults and the schemes it uses.
                            "security": security,
                            "security_schemes": _security_schemes(scheme_digests, security),
                            "servers": servers,
                        }
                    ),
                )
            )
    return operations
