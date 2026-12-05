"""Response field checks: what a service sends back, held against what its spec declares.

Every response a run's tests receive is matched to an operation by method and path, and its JSON
body is walked beside the schema the spec declares for that status. A body with no
`Content-Type` counts as JSON when that is all the spec declares for the status, and an empty
body, which holds no field, counts as checked. A body labelled JSON that does not parse is not
checked, and the result says so in a warning that quotes none of it. A field marked `writeOnly`
that comes back, and a field a closed schema (`additionalProperties: false`) does not allow, are
failures. Any other field the schema does not list is a warning, because OpenAPI allows it. Each
operation gets one result of its own, so a functional test's result means what it did before.

No request is made and no model is called. Only field names leave this module, never a value; a
name that does not look like an identifier is not shown, and the keys of a map are never named,
because a key can be data (an e-mail address used as a key, say). The run masks the
credentials it knows in what is left. A key that is data and looks like an identifier is shown.

Where the schema leaves room, the check is lenient. The parts of `allOf`, `oneOf` and `anyOf`
together declare the union of their properties. A field is `writeOnly`, or refused, only when
no alternative would allow it, and an alternative whose `type` cannot be an object (`null`, say)
has no say. An object is free-form, and nothing in it is flagged as unlisted, when
`additionalProperties` is `true` or a schema, when it has `patternProperties` (whose patterns
are not evaluated, closed or not), or when it lists no `properties` and is not closed. Where
the schema cannot be followed (a recursive reference, which the service model does not expand,
or a limit reached), nothing is refused or flagged.
"""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

from hermetic.contract.record import RESPONSE_CHECK_PREFIX, TestResult, TestStatus
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation
from hermetic.routes import Routes, declared_response

PREFIX = RESPONSE_CHECK_PREFIX
HIDDEN_NAME = "(a name not shown)"
MAX_NODES = 20_000  # values of one body that are walked
MAX_DEPTH = 32
MAX_SCHEMA_DEPTH = 8  # compositions within compositions that are followed for one value
MAX_FIELDS = 20  # fields of one kind named for an operation
_NAME = re.compile(r"[A-Za-z_$][A-Za-z0-9_$.-]{0,63}")
# A media type of RFC 9110 token characters, less % ' * | ~ and the backtick, which could quote
# or mark up the reports it is repeated in; any other `Content-Type` is shown as "JSON".
_MEDIA_TYPE = re.compile(r"[a-z0-9!#$&^_.+-]{1,64}/[a-z0-9!#$&^_.+-]{1,64}")


@dataclass
class _Found:
    """What the responses of one operation have shown so far."""

    checked: int = 0
    empty: int = 0  # of those checked, the ones with an empty body
    unread: int = 0  # responses that could not be read
    pending: int = 0  # responses registered whose body has not been observed yet
    # Ordered set of the statuses whose unlabelled body was read as JSON.
    untyped: dict[int, None] = field(default_factory=dict)
    # By status, the first body labelled JSON that did not parse: its media type, and why.
    invalid: dict[int, tuple[str, str]] = field(default_factory=dict)
    # Ordered sets of "field (status)" lines.
    write_only: dict[str, None] = field(default_factory=dict)
    refused: dict[str, None] = field(default_factory=dict)
    unlisted: dict[str, None] = field(default_factory=dict)


def shown(path: str, name: str) -> str:
    """`path` extended by `name`, which is hidden unless it looks like an identifier."""
    safe = name if _NAME.fullmatch(name) else HIDDEN_NAME
    return f"{path}.{safe}" if path else safe


class _Rule(IntEnum):
    """What a schema says about a property it does not list, from least to most telling."""

    SILENT = 0  # nothing: no `properties`, and nothing about others
    LISTED = 1  # it lists properties; another is allowed, and worth a warning
    CLOSED = 2  # it allows no other
    FREE = 3  # it allows any: a map, `patternProperties`
    UNKNOWN = 4  # it cannot be followed, so nothing may be said


_COMBINERS = ("oneOf", "anyOf")
# Stands for an alternative that takes a value without saying what it is. Like any reference it
# cannot be followed, so beside it nothing is refused, flagged or write-only.
_UNSAID = {"$ref": "#/unsaid"}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _can_be(schema: Any, kind: str) -> bool:
    """False only when `type` says a value of `kind` ("object" or "array") cannot match."""
    declared = schema.get("type") if isinstance(schema, dict) else None
    if isinstance(declared, str):
        return declared == kind
    return not isinstance(declared, list) or kind in declared


def _rule(schema: Any, depth: int = 0) -> _Rule:
    """What `schema`, applied to an object, says about a property it does not list."""
    if not isinstance(schema, dict):
        return _Rule.FREE  # `true` allows anything
    if "$ref" in schema or depth > MAX_SCHEMA_DEPTH:
        return _Rule.UNKNOWN
    others = schema.get("additionalProperties")
    if "patternProperties" in schema:
        own = _Rule.FREE
    elif others is False:
        own = _Rule.CLOSED
    elif others is not None:
        own = _Rule.FREE
    elif isinstance(schema.get("properties"), dict):
        own = _Rule.LISTED
    else:
        own = _Rule.SILENT
    # Every part of `allOf` applies: a closed one refuses what none of its siblings lists.
    rules = [own, *(_rule(part, depth + 1) for part in _list(schema.get("allOf")))]
    for key in _COMBINERS:
        options = [
            _rule(part, depth + 1) for part in _list(schema.get(key)) if _can_be(part, "object")
        ]
        if options:
            rules.append(_either(options))
    if _Rule.UNKNOWN in rules:
        return _Rule.UNKNOWN
    if _Rule.CLOSED in rules:
        return _Rule.CLOSED
    return max(rules)


def _either(options: list[_Rule]) -> _Rule:
    """What alternatives say together: only what none of them would let pass."""
    if _Rule.UNKNOWN in options:
        return _Rule.UNKNOWN
    if all(o is _Rule.SILENT for o in options):  # constraints only, such as `required`
        return _Rule.SILENT
    if _Rule.FREE in options or _Rule.SILENT in options:  # one alternative takes anything
        return _Rule.FREE
    return _Rule.CLOSED if all(o is _Rule.CLOSED for o in options) else _Rule.LISTED


def _child(schema: Any, name: str | None, depth: int = 0) -> Any:
    """The schema `schema` gives its property `name` (its items, for None), or None.

    The result keeps the shape it was found in: what `allOf` parts say all applies, and what
    alternatives say stays alternatives. Nothing is copied once per combination of alternatives.
    """
    if not isinstance(schema, dict) or "$ref" in schema or depth > MAX_SCHEMA_DEPTH:
        return None
    found: list[Any] = []
    if name is None:
        if "items" in schema:
            found.append(schema["items"])
    elif isinstance(schema.get("properties"), dict) and name in schema["properties"]:
        found.append(schema["properties"][name])
    for part in _list(schema.get("allOf")):
        inner = _child(part, name, depth + 1)
        if inner is not None:
            found.append(inner)
    for key in _COMBINERS:
        options = []
        silent = False  # an alternative takes the value without saying what it is
        for part in _list(schema.get(key)):
            inner = _child(part, name, depth + 1)
            if inner is not None:
                options.append(inner)
            elif _accepts(part, name, depth + 1):
                silent = True
        if options:
            if silent:  # so what the others say of it need not hold
                options.append(_UNSAID)
            found.append(options[0] if len(options) == 1 else {"anyOf": options})
    if not found:
        return None
    return found[0] if len(found) == 1 else {"allOf": found}


def _accepts(schema: Any, name: str | None, depth: int) -> bool:
    """Whether `schema`, which does not declare `name` (the items, for None), would take it."""
    if schema is False:  # nothing matches it
        return False
    if name is None:
        return _can_be(schema, "array")
    return _can_be(schema, "object") and _rule(schema, depth) is not _Rule.CLOSED


def _maps(schema: Any, depth: int = 0) -> list[Any]:
    """The schemas `additionalProperties` gives the values of a map, anywhere in `schema`."""
    if not isinstance(schema, dict) or depth > MAX_SCHEMA_DEPTH:
        return []
    others = schema.get("additionalProperties")
    found = [others] if isinstance(others, dict) else []
    for key in ("allOf", *_COMBINERS):
        for part in _list(schema.get(key)):
            found.extend(_maps(part, depth + 1))
    return found


def _write_only(schema: Any, depth: int = 0) -> bool:
    """Whether a value `schema` describes may only ever be written, whichever way it matches."""
    if not isinstance(schema, dict) or depth > MAX_SCHEMA_DEPTH:
        return False
    if schema.get("writeOnly") is True:
        return True
    if any(_write_only(part, depth + 1) for part in _list(schema.get("allOf"))):
        return True
    for key in _COMBINERS:
        options = [p for p in _list(schema.get(key)) if not _is_null(p)]
        if options and all(_write_only(part, depth + 1) for part in options):
            return True
    return False


def _is_null(schema: Any) -> bool:
    return isinstance(schema, dict) and schema.get("type") == "null"


class _Walk:
    """One body walked beside its schema; findings go to `found` under `status`."""

    def __init__(self, found: _Found, status: int) -> None:
        self._found = found
        self._status = status
        self._left = MAX_NODES

    def value(self, value: Any, schema: Any, path: str, depth: int = 0) -> None:
        """Check `value` against the `schema` that describes it."""
        self._left -= 1
        if self._left < 0 or depth > MAX_DEPTH:
            return
        if isinstance(value, list):
            items = _child(schema, None)
            if items is not None:
                for item in value:
                    if self._left < 0:
                        break
                    self.value(item, items, f"{path}[]", depth + 1)
        elif isinstance(value, dict):
            self._object(value, schema, path, depth)

    def _object(self, value: dict[str, Any], schema: Any, path: str, depth: int) -> None:
        rule = _rule(schema)
        maps = _maps(schema)
        for name, inner in value.items():
            if self._left < 0:
                return
            declared = _child(schema, name)
            if declared is not None:
                self._left -= 1  # looking a field up is work too, whatever its value is
                where = shown(path, name)
                if inner is not None and _write_only(declared):
                    self._note(self._found.write_only, where)
                self.value(inner, declared, where, depth + 1)
            elif rule is _Rule.FREE:  # a map: its keys are data, so they are never named
                if maps:
                    values = maps[0] if len(maps) == 1 else {"anyOf": maps}
                    self.value(inner, values, f"{path}.*" if path else "*", depth + 1)
            elif rule is _Rule.CLOSED:
                self._note(self._found.refused, shown(path, name))
            elif rule is _Rule.LISTED:
                self._note(self._found.unlisted, shown(path, name))

    def _note(self, into: dict[str, None], where: str) -> None:
        line = f"{where} (status {self._status})"
        if line in into or len(into) < MAX_FIELDS:
            into[line] = None


def is_json(media_type: str) -> bool:
    kind = media_type.split(";")[0].strip().lower()
    return kind == "application/json" or kind.endswith("+json")


def _why_not_json(error: ValueError | RecursionError) -> str:
    """What became of a body that was not read as JSON, in words that quote none of it."""
    if isinstance(error, json.JSONDecodeError):  # its `msg` is the parser's own fixed text
        return f"did not parse as JSON ({error.msg} at line {error.lineno} column {error.colno})"
    if isinstance(error, UnicodeDecodeError):
        return "did not parse as JSON (not UTF-8, UTF-16 or UTF-32 text)"
    # Python's own limits (nesting, or an integer of more than 4300 digits): the body may well
    # be valid JSON, so it is not said to have failed to parse.
    return (
        "went past what Hermetic reads (nesting depth or integer size), "
        "which does not make it invalid JSON"
    )


def _may_be_json(media_type: str) -> bool:
    """A declared media type that a JSON reply can fall under, a wildcard included."""
    return is_json(media_type) or media_type.split(";")[0].strip() in ("*/*", "application/*")


def json_media_types(operation: Operation, status: int) -> list[str]:
    """The media types the spec declares for `status` that a JSON reply can fall under, with or
    without a schema."""
    declared = declared_response(operation, status)
    if declared is None:
        return []
    return [media_type for media_type in declared.content if _may_be_json(media_type)]


def json_schemas(operation: Operation, status: int) -> list[dict[str, Any]]:
    declared = declared_response(operation, status)
    if declared is None:
        return []
    schemas = (declared.content[media_type] for media_type in json_media_types(operation, status))
    return [schema for schema in schemas if isinstance(schema, dict) and schema]


def only_json(operation: Operation, status: int) -> bool:
    """Whether every media type the spec declares for `status` is JSON (wildcards are not)."""
    declared = declared_response(operation, status)
    return declared is not None and all(is_json(kind) for kind in declared.content)


class ResponseCheck:
    """Collects, over one run, what each operation's responses showed.

    `base_url` is the run's target: a request path is matched below the target's own path.
    """

    def __init__(self, model: ServiceModel, base_url: str) -> None:
        self._lock = threading.Lock()  # a test may share its client across threads
        self._found: dict[str, _Found] = {}
        self._operations = {op.operation_id: op for op in model.operations}
        self._routes = Routes(model, base_url)

    def operation_for(self, method: str, path: str) -> Operation | None:
        return self._routes.operation_for(method, path)

    def wants(self, method: str, path: str, status: int) -> Operation | None:
        """The operation a response belongs to, if the spec declares a JSON schema for it."""
        operation = self.operation_for(method, path)
        if operation is None or method.upper() == "HEAD":
            return None
        return operation if json_schemas(operation, status) else None

    def register(self, operation: Operation) -> None:
        """Note that `operation` had a response whose body is still to be observed.

        Until `observe(..., registered=True)` settles it, the response counts as unread.
        """
        with self._lock:
            self._found.setdefault(operation.operation_id, _Found()).pending += 1

    def observe(
        self,
        operation: Operation,
        status: int,
        content_type: str,
        body: bytes | None,
        *,
        registered: bool = False,
    ) -> None:
        """Check one response `wants` accepted. `body` is None when it could not be read.

        `registered` settles a response `register` noted earlier.

        An empty body holds no field, so it counts as checked whatever its type, though empty
        bodies alone do not make an operation with unreadable ones pass. A body with no
        `Content-Type` is read as JSON when JSON is all the spec declares for `status`, which
        HTTP leaves to the recipient; the result then says so in a warning.

        A body is given only when it was read whole: one cut short, or past the bound Hermetic
        reads, comes as None. So a body labelled JSON that does not parse is the service's own,
        and it is unread with a warning; an unlabelled one never claimed to be JSON and is
        unread without one.
        """
        value: Any = None
        empty = body is not None and not body.strip()
        untyped = not content_type.strip() and only_json(operation, status)
        readable = body is not None and not empty and (untyped or is_json(content_type))
        invalid: str | None = None
        if body is not None and readable:
            try:
                value = json.loads(body)
            except (ValueError, RecursionError) as error:
                readable = False
                if not untyped:
                    invalid = _why_not_json(error)
        with self._lock:
            found = self._found.setdefault(operation.operation_id, _Found())
            if registered:
                found.pending -= 1
            if empty:
                found.checked += 1
                found.empty += 1
            elif readable:
                found.checked += 1
                if untyped:
                    found.untyped[status] = None
                schemas = json_schemas(operation, status)
                schema = schemas[0] if len(schemas) == 1 else {"anyOf": schemas}
                _Walk(found, status).value(value, schema, "")
            else:
                found.unread += 1
                if invalid is not None and len(found.invalid) < MAX_FIELDS:
                    kind = content_type.split(";")[0].strip().lower()
                    shown = kind if _MEDIA_TYPE.fullmatch(kind) else "JSON"
                    found.invalid.setdefault(status, (shown, invalid))

    def results(self) -> list[TestResult]:
        """One result for each operation that had a response to check, in spec order."""
        with self._lock:  # a thread a test left behind may still be observing
            return list(self._results())

    def _results(self) -> Iterator[TestResult]:
        for operation_id, operation in self._operations.items():
            found = self._found.get(operation_id)
            if found is None:
                continue
            where = f"{operation.method.upper()} {operation.path}"
            problems = [
                *(f"writeOnly field returned: {line}" for line in found.write_only),
                *(
                    f"field not allowed by additionalProperties: false: {line}"
                    for line in found.refused
                ),
            ]
            status: TestStatus = "passed"
            message: str | None = None
            if problems:
                status, message = "failed", "\n".join([where, *problems])
            elif found.checked == found.empty and (found.unread or found.pending):
                # Empty bodies alone say nothing of the ones that could not be read, nor of a
                # stream a test never closed (still pending).
                status = "skipped"
                message = (
                    f"{where}: no response with a body could be checked. A body is read only "
                    "when it is "
                    "JSON that parses (or has no Content-Type and the spec declares only JSON), "
                    "uncompressed, at most 64 KiB and, without a Content-Length, read to its "
                    "end by the test."
                )
            elif found.empty == found.checked:
                message = f"{where}: every response checked had an empty body: no field seen."
            yield TestResult(
                test_id=PREFIX + operation_id,
                operation_id=operation_id,
                status=status,
                duration_ms=0.0,
                message=message,
                exchanges=[],  # a body would put the values this check keeps out
                curl=None,
                warnings=[
                    *(
                        f"response with no Content-Type read as JSON, the only type the spec "
                        f"declares (status {code})"
                        for code in found.untyped
                    ),
                    *(
                        f"response labelled {kind} {why}, so its fields were not checked "
                        f"(status {code})"
                        for code, (kind, why) in found.invalid.items()
                    ),
                    *(f"field the spec does not list: {line}" for line in found.unlisted),
                ],
            )
