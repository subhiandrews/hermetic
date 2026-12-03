"""Response mutation operators, driven by the spec, and the seeded choice of mutants.

An operator changes what the service answered to one request, never the request. It cannot know
the true response ahead of time, so it works on the response the service really sent: `applicable`
says whether this response is one the operator can change, `apply` returns the changed one. A
mutant that no response ever suited did not fire, and the runner reports it as not exercised.
"""

from __future__ import annotations

import copy
import hashlib
import json
import random
import re
from dataclasses import dataclass
from typing import Any, Protocol

from hermetic.ingest.models import Operation, Response, ServiceModel
from hermetic.provision.stubs import sample

ALL_500 = "all_500"
# A status no spec is likely to declare, for the flip to an undocumented one.
_UNDOCUMENTED = (418, 599, 598)
_SUCCESS = re.compile(r"2\d\d")


class MutationError(Exception):
    """A plan, mutant or argument that is not valid; reported in one line."""


@dataclass(frozen=True)
class Observed:
    """The response the service really sent."""

    status: int
    content_type: str
    body: bytes


@dataclass(frozen=True)
class Replacement:
    """The response sent instead. `content_type` None keeps the service's, "" removes it."""

    status: int
    content_type: str | None
    body: bytes


@dataclass(frozen=True)
class Mutant:
    id: str
    operation_id: str | None  # None: every request (all_500)
    operator: str
    params: dict[str, Any]

    def to_json(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "operation_id": self.operation_id,
            "operator": self.operator,
            "params": self.params,
        }

    @staticmethod
    def from_json(raw: object) -> Mutant:
        if not isinstance(raw, dict):
            raise MutationError("a mutant must be a JSON object")
        mutant_id, operation_id = raw.get("id"), raw.get("operation_id")
        operator, params = raw.get("operator"), raw.get("params", {})
        if not isinstance(mutant_id, str) or not mutant_id:
            raise MutationError("a mutant needs a non-empty string `id`")
        if operation_id is not None and not isinstance(operation_id, str):
            raise MutationError(f"mutant {mutant_id!r}: `operation_id` must be a string or null")
        if not isinstance(operator, str) or operator not in OPERATORS:
            raise MutationError(f"mutant {mutant_id!r}: unknown operator {operator!r}")
        if not isinstance(params, dict):
            raise MutationError(f"mutant {mutant_id!r}: `params` must be an object")
        if (operator == ALL_500) != (operation_id is None):
            raise MutationError(f"mutant {mutant_id!r}: only all_500 may have no operation")
        _check_params(mutant_id, operator, params)
        return Mutant(mutant_id, operation_id, operator, params)


_NEEDS: dict[str, tuple[str, type, range | None]] = {
    "flip_status": ("status", int, range(100, 600)),
    "remove_auth_check": ("status", int, range(200, 300)),
    "drop_field": ("field", str, None),
    "retype_field": ("field", str, None),
}


def _check_params(mutant_id: str, operator: str, params: dict[str, Any]) -> None:
    """The parameter the operator reads must be there, of the right type and in range."""
    if operator not in _NEEDS:
        return
    key, kind, allowed = _NEEDS[operator]
    value = params.get(key)
    if not isinstance(value, kind) or isinstance(value, bool):
        raise MutationError(f"mutant {mutant_id!r}: {operator} needs `{key}` ({kind.__name__})")
    if allowed is not None and value not in allowed:
        raise MutationError(f"mutant {mutant_id!r}: `{key}` {value} is out of range")


class Operator(Protocol):
    name: str

    def candidates(self, operation: Operation) -> list[dict[str, Any]]:
        """The parameter sets this operator offers for `operation`, from the spec alone."""
        ...

    def applicable(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> bool:
        """Whether `seen` is a response this mutant can change."""
        ...

    def apply(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> Replacement:
        """The response to send instead; only called when `applicable` was true."""
        ...


def is_json_type(content_type: str) -> bool:
    media = content_type.split(";", 1)[0].strip().lower()
    return media == "application/json" or (
        media.startswith("application/") and media.endswith("+json")
    )


def _is_success(status: int) -> bool:
    return 200 <= status < 300


def _parse(seen: Observed) -> Any:
    """The JSON body, or None when the response is not JSON or does not parse."""
    if not is_json_type(seen.content_type) or not seen.body:
        return None
    try:
        return json.loads(seen.body)
    except ValueError:
        return None


def _dump(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), sort_keys=True).encode()


def _json_schema(response: Response) -> dict[str, Any] | None:
    for media_type, schema in sorted(response.content.items()):
        if is_json_type(media_type) and isinstance(schema, dict):
            return schema
    return None


def success_responses(operation: Operation) -> list[Response]:
    """The documented 2xx responses, lowest status first."""
    return sorted(
        (r for r in operation.responses if _SUCCESS.fullmatch(r.status)), key=lambda r: r.status
    )


def _flatten(schema: dict[str, Any], depth: int = 0) -> tuple[dict[str, Any], list[str]]:
    """The properties and required names of an object schema, `allOf` parts merged."""
    properties: dict[str, Any] = {}
    required: list[str] = []
    parts = schema.get("allOf")
    if isinstance(parts, list) and depth < 4:
        for part in parts:
            if isinstance(part, dict):
                sub_props, sub_required = _flatten(part, depth + 1)
                properties.update(sub_props)
                required.extend(sub_required)
    own = schema.get("properties")
    if isinstance(own, dict):
        properties.update(own)
    names = schema.get("required")
    if isinstance(names, list):
        required.extend(n for n in names if isinstance(n, str))
    return properties, required


def _success_fields(operation: Operation) -> tuple[list[str], list[str]]:
    """Names of the required and of the other fields the first documented JSON 2xx declares,
    of the object, or of the items when it is an array."""
    for response in success_responses(operation):
        schema = _json_schema(response)
        if schema is None:
            continue
        if schema.get("type") == "array" and isinstance(schema.get("items"), dict):
            schema = schema["items"]
        properties, required = _flatten(schema)
        needed = sorted(n for n in set(required) if n in properties)
        others = sorted(
            n for n in properties if n not in needed and isinstance(properties[n], dict)
        )
        return needed, others
    return [], []


def _container(data: Any) -> dict[str, Any] | None:
    """The object whose fields a mutation changes: the body, or an array's first element."""
    if isinstance(data, dict):
        return data
    if isinstance(data, list) and data and isinstance(data[0], dict):
        return data[0]
    return None


def _edited(seen: Observed, field: str, change: Any) -> Replacement:
    data = copy.deepcopy(_parse(seen))
    holder = _container(data)
    assert holder is not None  # applicable() checked
    change(holder, field)
    return Replacement(seen.status, None, _dump(data))


def _has_field(seen: Observed, params: dict[str, Any]) -> bool:
    holder = _container(_parse(seen))
    return _is_success(seen.status) and holder is not None and params.get("field") in holder


class FlipStatus:
    name = "flip_status"

    def candidates(self, operation: Operation) -> list[dict[str, Any]]:
        documented = sorted(int(r.status) for r in operation.responses if r.status.isdigit())
        # The usual answer is the first documented success; flipping to it changes nothing.
        success = [s for s in documented if 200 <= s < 300]
        if success and len(documented) > 1:
            documented.remove(success[0])
        free = next((s for s in _UNDOCUMENTED if s not in documented), 418)
        return [{"status": s} for s in dict.fromkeys([*documented, free])]

    def applicable(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> bool:
        return seen.status != params.get("status")

    def apply(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> Replacement:
        return Replacement(int(params["status"]), None, seen.body)


class DropField:
    name = "drop_field"

    def candidates(self, operation: Operation) -> list[dict[str, Any]]:
        return [{"field": name} for name in _success_fields(operation)[0]]

    def applicable(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> bool:
        return _has_field(seen, params)

    def apply(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> Replacement:
        return _edited(seen, str(params["field"]), lambda holder, field: holder.pop(field))


class RetypeField:
    name = "retype_field"

    def candidates(self, operation: Operation) -> list[dict[str, Any]]:
        needed, others = _success_fields(operation)
        return [{"field": name} for name in [*needed, *others]]

    def applicable(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> bool:
        return _has_field(seen, params)

    def apply(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> Replacement:
        def change(holder: dict[str, Any], field: str) -> None:
            holder[field] = _retyped(holder[field])

        return _edited(seen, str(params["field"]), change)


def _retyped(value: Any) -> Any:
    """A value of another JSON type than `value`."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return str(value)
    if isinstance(value, str):
        return 12345
    if isinstance(value, list):
        return {}
    if isinstance(value, dict):
        return []
    return 0  # null


class RemoveAuthCheck:
    name = "remove_auth_check"

    def candidates(self, operation: Operation) -> list[dict[str, Any]]:
        success = success_responses(operation)
        if not operation.required_security() or not success:
            return []
        return [{"status": int(success[0].status)}] if success[0].status.isdigit() else []

    def applicable(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> bool:
        return (
            operation is not None
            and bool(operation.required_security())
            and seen.status in (401, 403)
        )

    def apply(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> Replacement:
        assert operation is not None
        status = int(params["status"])
        declared = next((r for r in success_responses(operation) if r.status == str(status)), None)
        schema = _json_schema(declared) if declared is not None else None
        if schema is None:
            return Replacement(status, "", b"")
        return Replacement(status, "application/json", _dump(sample(schema)))


class ServerError:
    name = "server_error"

    def candidates(self, operation: Operation) -> list[dict[str, Any]]:
        return [{}] if success_responses(operation) else []

    def applicable(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> bool:
        return _is_success(seen.status)

    def apply(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> Replacement:
        return Replacement(500, "application/json", b'{"error":"mutated"}')


class EmptyBody:
    name = "empty_body"

    def candidates(self, operation: Operation) -> list[dict[str, Any]]:
        return [{}] if any(r.content for r in success_responses(operation)) else []

    def applicable(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> bool:
        return _is_success(seen.status) and bool(seen.body)

    def apply(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> Replacement:
        return Replacement(seen.status, None, b"")


class WrongContentType:
    name = "wrong_content_type"

    def candidates(self, operation: Operation) -> list[dict[str, Any]]:
        return (
            [{}] if any(_json_schema(r) is not None for r in success_responses(operation)) else []
        )

    def applicable(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> bool:
        return _is_success(seen.status) and is_json_type(seen.content_type)

    def apply(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> Replacement:
        return Replacement(seen.status, "text/plain", seen.body)


class All500:
    """The sanity mutant: every response a 500, whatever the operation."""

    name = ALL_500

    def candidates(self, operation: Operation) -> list[dict[str, Any]]:
        return []  # never planned per operation

    def applicable(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> bool:
        return True

    def apply(
        self, operation: Operation | None, seen: Observed, params: dict[str, Any]
    ) -> Replacement:
        return Replacement(500, "application/json", b'{"error":"mutated"}')


OPERATORS: dict[str, Operator] = {
    op.name: op
    for op in (
        FlipStatus(),
        DropField(),
        RetypeField(),
        RemoveAuthCheck(),
        ServerError(),
        EmptyBody(),
        WrongContentType(),
        All500(),
    )
}
SPEC_OPERATORS = tuple(name for name in OPERATORS if name != ALL_500)


def all_500_mutant() -> Mutant:
    return Mutant(ALL_500, None, ALL_500, {})


def _mutant_id(operation_id: str, operator: str, params: dict[str, Any]) -> str:
    if not params:
        return f"{operation_id}:{operator}"
    digest = hashlib.sha256(json.dumps(params, sort_keys=True).encode()).hexdigest()[:6]
    return f"{operation_id}:{operator}:{digest}"


def plan_mutants(
    model: ServiceModel, *, seed: int, per_operation: int, max_mutants: int
) -> list[Mutant]:
    """The mutants to try: up to `per_operation` for each operation, up to `max_mutants` in all.

    The same spec and seed give the same list. Within an operation the operators take turns, so
    one with many fields does not crowd the others out. The sanity mutant is not in the list.
    """
    if per_operation < 1 or max_mutants < 1:
        raise MutationError("--per-operation and --max-mutants must be at least 1")
    planned: list[Mutant] = []
    for operation in sorted(model.operations, key=lambda o: o.operation_id):
        rng = random.Random(f"{seed}:{operation.operation_id}")
        queues: list[list[Mutant]] = []
        for name in SPEC_OPERATORS:
            options = [
                Mutant(_mutant_id(operation.operation_id, name, p), operation.operation_id, name, p)
                for p in OPERATORS[name].candidates(operation)
            ]
            options.sort(key=lambda m: m.id)
            rng.shuffle(options)
            queues.append(options)
        rng.shuffle(queues)  # which operator goes first differs by operation, not always the same
        chosen: list[Mutant] = []
        while len(chosen) < per_operation and any(queues):
            for queue in queues:
                if queue and len(chosen) < per_operation:
                    chosen.append(queue.pop())
        planned.extend(chosen)
    if len(planned) > max_mutants:
        planned = random.Random(f"{seed}:cap").sample(planned, max_mutants)
    return sorted(planned, key=lambda m: m.id)
