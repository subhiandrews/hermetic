"""Concurrency: the same write sent many times at the same moment, and what it leaves behind.

`hermetic load --profile concurrency` is the one load profile that writes, and naming it is the
consent: the records it makes are left in the service. A burst is `--max-concurrency` requests
(10 by default) sent at once. Three checks, chosen from the spec:

- A create (a `POST` with a JSON body and no path parameter) is sent as a burst of one body, its
  free-text fields given new values for that burst, then once more on its own. A service that
  refuses the lone repeat as a duplicate (400, 409 or 422) but accepted more than one of the
  burst let a race through (`duplicate_create`).
- A `POST` whose spec declares an idempotency key is sent as a burst with one key, then once more
  with it. Every success must give the same answer, the lone repeat's too (`key_not_honoured`).
  A refusal of a request that came while another with its key ran (a 409) is allowed.
- A `PUT` to `/things/{id}` whose collection has a create that is raced, and whose record has a
  `GET`, is raced on a record made for it: each request of the burst gives every free-text field
  a value of its own, and a record read back afterwards must hold the values of one request only
  (`torn_update`). One update is sent first, alone: a field whose value then names the record
  (a slug made from a title) is left as it is in the race, or the first update to land would
  move the record from under the others.

In each, an answer of 5xx (or 401, 403, 408, 429) or none at all is a `burst_error`, counted
apart when it is the lone repeat's. Writes are
judged by their names, as the canary's reads are: one whose name suggests an effect beyond its
record is left out, by the canary's words (a login, a reset) and by `WRITE_EFFECT_WORDS` (a
credential, a payment, a message sent to someone), plurals included (`POST /api-keys`).
"""

from __future__ import annotations

import asyncio
import copy
import hashlib
import json
import re
import secrets
import uuid
from collections import Counter
from collections.abc import Callable, Iterator, Sequence
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote

from hermetic.contract.load import MAX_EXEMPLARS, MAX_TEXT, MAX_TITLE, LoadFinding
from hermetic.contract.record import MAX_CANARY_TEXT
from hermetic.execute.canary import CanaryOperation, looks_like_it_has_an_effect, name_words
from hermetic.idempotency_checks import key_header
from hermetic.ingest import ServiceModel
from hermetic.ingest.models import Operation
from hermetic.input_checks import (
    Field,
    is_json_media,
    secret_fields,
    unique_fields,
    valid_body,
    valid_request,
    walk_schema,
)
from hermetic.load.engine import Clock, Kept
from hermetic.load.pages import Fetch, Reader
from hermetic.load.sender import Fetched
from hermetic.load.series import Recorder
from hermetic.provision.compose import ProvisionError
from hermetic.provision.stubs import sample
from hermetic.security.auth import for_request, text_value, without_examples
from hermetic.text import printable

CONCURRENCY = "concurrency"  # the profile's shape, and the kind of its record
DEFAULT_BURST = 10
MAX_ANSWER_BYTES = 64 * 1024  # of one answer held, to compare it or find an id in it
DUPLICATE = frozenset({400, 409, 422})  # a lone repeat refused so: the body is taken as unique
READ_BACK = 3  # records read back after a burst of updates, at most
_NOTED = 20  # writes left out that are named one by one
_DEPTH = 6  # how far into an answer its values are looked for
_KEY_DEPTH = 2  # and an id: `{"article": {"slug": ...}}`
_KEPT_FAILURES = MAX_EXEMPLARS // 2  # the rest of the exemplars show the findings
_HEADERS_LEFT_OUT = frozenset({"content-type", "content-length", "host"})
_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")
# A write whose id or path holds one of these (or its plural) mints a credential, moves money,
# reaches someone outside the service or sets off work: it is not raced.
WRITE_EFFECT_WORDS = frozenset(
    {
        "token", "key", "apikey", "secret", "credential", "password", "session", "otp",
        "verify", "verification", "confirm", "confirmation",
        "payment", "pay", "charge", "refund", "payout", "transfer", "checkout", "purchase",
        "invoice", "subscription", "subscribe", "unsubscribe",
        "email", "mail", "sms", "message", "notification", "notify", "invite", "invitation",
        "send", "webhook", "publish", "broadcast",
        "trigger", "execute", "deploy", "job", "import", "export", "sync",
    }
)  # fmt: skip
_WORD = re.compile(r"[^a-z0-9]")

CREATE = "create"
KEYED = "keyed"
UPDATE = "update"


@dataclass(frozen=True)
class Write:
    """One write the spec lets be raced, and what its requests are made of."""

    check: str
    name: str  # `POST /users`, for the notes
    base: CanaryOperation  # the request without its body: for an update, its path unfilled
    body: Any  # the smallest valid body
    fields: tuple[tuple[Field, str], ...]  # given new values: once a burst, or once a request
    key: str | None = None  # the header an idempotency key goes in
    creator: Write | None = None  # an update's: the create that makes its record
    read: CanaryOperation | None = None  # an update's: the GET of its record, path unfilled
    id_name: str = ""  # an update's: the path parameter that names the record
    secret: frozenset[Field] = frozenset()  # fields the spec declares a password: masked


@dataclass
class Result:
    """What one write's burst showed. Only the burst and the lone repeat are counted: not the
    record made for an update, nor the reads back."""

    write: Write
    sent: int = 0
    accepted: int = 0  # answered 2xx
    failed: Counter[str] = field(default_factory=Counter)  # by error class
    refused: Counter[int] = field(default_factory=Counter)  # other answers, by status
    lone: int | None = None  # the repeat on its own: its status
    answers: int = 0  # keyed: different successful answers, the lone repeat's included
    unheld: int = 0  # keyed: answers, update: read-backs, too large or compressed to compare
    in_burst: Counter[str] = field(default_factory=Counter)  # the failures of the burst alone
    mixed: int = 0  # update: requests whose values one record read back holds, at most
    at_second: int = 0
    shown: Kept | None = None  # the request that shows its finding
    why_not: str | None = None  # it could not be tried: why
    fixed: tuple[str, ...] = ()  # update: the fields left as they are, as they name the record
    single: bool = False  # update: one field was varied, which cannot be torn: not read back
    done: bool = False


@dataclass
class Outcome:
    results: list[Result] = field(default_factory=list)
    recorder: Recorder = field(default_factory=Recorder)
    kept: list[Kept] = field(default_factory=list)
    shown: dict[int, int] = field(default_factory=dict)  # result -> its exemplar
    stopped_because: str = "completed"
    partial: bool = False
    elapsed_s: float = 0


def _fresh() -> str:
    return secrets.token_hex(6)  # 12 characters: what `unique_fields` checks a length against


def _put(body: Any, path: Field, value: str) -> None:
    """Set a field of `body`. `valid_body` made every object on the way: `unique_fields` names
    only the fields of the objects it enters."""
    for key in path[:-1]:
        body = body[key]
    body[path[-1]] = value


def body_of(write: Write, token: str) -> tuple[bytes, dict[Field, str]]:
    """The body with each varied field given a value of its own made from `token`, and those
    values. Each is as long as `token`, which is what `unique_fields` checked a length against."""
    body = copy.deepcopy(write.body)
    values: dict[Field, str] = {}
    for index, (path, template) in enumerate(write.fields):
        values[path] = template.format(f"{token[:-2]}{index % 256:02x}")
        _put(body, path, values[path])
    return json.dumps(body).encode(), values


def request_of(
    write: Write, base: CanaryOperation, token: str, **more: Any
) -> tuple[CanaryOperation, dict[Field, str]]:
    """`base` with the body `body_of` makes, its passwords named so the sender masks them."""
    body, values = body_of(write, token)
    secrets = frozenset(value for path, value in values.items() if path in write.secret)
    return replace(base, body=body, secrets=secrets, **more), values


def _fill(template: str, ids: dict[str, str]) -> str:
    return _PLACEHOLDER.sub(lambda found: quote(ids.get(found[1], ""), safe=""), template)


def _request(
    operation: Operation, carriers: frozenset[str], *, write: bool
) -> CanaryOperation | None:
    """The request the spec gives `operation`, its path ids still to fill; None when a query
    value is a list, which a load request does not carry."""
    given = valid_request(operation, list(operation.parameters), carriers)
    query: dict[str, str] = {}
    for name, value in given.params.items():
        if isinstance(value, list):
            return None
        query[name] = text_value(value)
    headers = {k: v for k, v in given.headers.items() if k.lower() not in _HEADERS_LEFT_OUT}
    if write:
        headers["Content-Type"] = "application/json"
    codes = [r.status.upper() for r in operation.responses]
    return CanaryOperation(
        method=operation.method.upper(),
        template=printable(operation.path)[:MAX_CANARY_TEXT],
        path=operation.path,
        query=query,
        headers=headers,
        statuses=frozenset(int(c) for c in codes if c.isdigit() and c.startswith("2")),
        any_2xx="2XX" in codes,
        needs_credential=bool(operation.required_security()),
    )


def _schema(operation: Operation) -> dict[str, Any] | None:
    content = operation.request_body.content if operation.request_body else {}
    found = next((s for media, s in content.items() if is_json_media(media)), None)
    return found if isinstance(found, dict) else None


def has_effect(operation: Operation) -> bool:
    """Whether the write's id or path names an effect beyond its record: a word of
    `WRITE_EFFECT_WORDS` (or its plural), or one of the canary's."""
    words = name_words(operation.operation_id) | name_words(operation.path)
    words |= {word[:-1] for word in words if word.endswith("s")}
    return bool(words & WRITE_EFFECT_WORDS) or looks_like_it_has_an_effect(operation)


def _unfit(operation: Operation, *, has_credential: bool) -> str | None:
    if has_effect(operation):
        return "its name suggests an effect beyond its record"
    if _schema(operation) is None:
        return "it takes no JSON body"
    if operation.required_security() and not has_credential:
        return "it needs a credential and the run has none"
    return None


def _body(schema: dict[str, Any]) -> Any:
    fields = walk_schema(schema).fields
    return valid_body(fields) if fields else sample(without_examples(for_request(schema)))


def plan(model: ServiceModel, *, has_credential: bool) -> tuple[list[Write], list[str]]:
    """The writes to race, the creates first, and why the others were left out."""
    carriers = frozenset(s.name.lower() for s in model.security_schemes.values() if s.name)
    carriers |= {"authorization"}
    reads = {o.path: o for o in model.operations if o.method.upper() == "GET"}
    writes: list[Write] = []
    left_out: list[str] = []
    creates: dict[str, Write] = {}
    updates: list[tuple[Operation, str]] = []
    for operation in model.operations:
        method = operation.method.upper()
        if method not in ("POST", "PUT") or operation.deprecated:
            continue
        name = printable(f"{method} {operation.path}")[:MAX_CANARY_TEXT]
        why = _unfit(operation, has_credential=has_credential)
        if why is None and method == "PUT":
            updates.append((operation, name))
            continue
        if why is None and "{" in operation.path:
            why = "a create under another record needs that record"
        built = why or _write(operation, name, carriers)
        if isinstance(built, str):
            left_out.append(f"{name}: {built}")
            continue
        writes.append(built)
        if built.check == CREATE:
            creates[operation.path] = built
    for operation, name in updates:
        made = _update(operation, name, carriers, creates, reads)
        if isinstance(made, str):
            left_out.append(f"{name}: {made}")
        else:
            writes.append(made)
    return writes, left_out


def _write(operation: Operation, name: str, carriers: frozenset[str]) -> Write | str:
    schema = _schema(operation)
    assert schema is not None  # `_unfit` saw it
    try:
        base = _request(operation, carriers, write=True)
        body = _body(schema)
    except ProvisionError:
        return "its request could not be built from the spec"
    if base is None:
        return "a required query parameter is a list"
    key = key_header(operation)
    check = KEYED if key else CREATE
    secret = frozenset(secret_fields(schema))
    return Write(check, name, base, body, tuple(unique_fields(schema)), key=key, secret=secret)


def _update(
    operation: Operation,
    name: str,
    carriers: frozenset[str],
    creates: dict[str, Write],
    reads: dict[str, Operation],
) -> Write | str:
    ids = _PLACEHOLDER.findall(operation.path)
    parent, _, last = operation.path.rpartition("/")
    if len(ids) != 1 or last != "{" + ids[0] + "}":
        return "only a PUT to /things/{id} is raced"
    creator = creates.get(parent)
    if creator is None:
        return f"no create that is raced makes its record (a POST to {printable(parent)})"
    read = reads.get(operation.path)
    if read is None:
        return "no GET reads its record back"
    schema = _schema(operation)
    assert schema is not None
    fields = tuple(unique_fields(schema, optional=True))
    if not fields:
        return "no free-text field tells one update from another"
    try:
        base = _request(operation, carriers, write=True)
        back = _request(read, carriers, write=False)
        body = _body(schema)
    except ProvisionError:
        return "its request could not be built from the spec"
    if base is None or back is None:
        return "a required query parameter is a list"
    secret = frozenset(secret_fields(schema))
    return Write(
        UPDATE, name, base, body, fields, creator=creator, read=back, id_name=ids[0], secret=secret
    )


def _json(content: bytes | None) -> object:
    try:
        return json.loads(content) if content else None
    except (ValueError, RecursionError):
        return None


def _normal(name: str) -> str:
    return _WORD.sub("", name.lower())


def record_id(content: bytes | None, name: str) -> str | None:
    """The id an answer gives its record: the field named as the path parameter is, or `id` for
    a parameter whose name ends in id. It is looked for in the answer, then in an object that is
    the only field of the answer (`{"article": {...}}`), at most two such wrappers deep: never in
    an object beside the record's fields, whose id (its author's) names another record."""
    wanted = _normal(name)
    names = [wanted, "id"] if wanted.endswith("id") else [wanted]
    found = _json(content)
    for _ in range(_KEY_DEPTH + 1):
        if not isinstance(found, dict):
            return None
        fields = {
            _normal(str(key)): str(item)
            for key, item in reversed(found.items())  # reversed, so the first of a name is kept
            if isinstance(item, (str, int))
            and not isinstance(item, bool)
            and str(item).strip(".")  # `.` or `..` would leave the record's path
        }
        if hit := next((fields[n] for n in names if n in fields), None):
            return hit
        (found,) = found.values() if len(found) == 1 else [None]
    return None


def _strings(value: object, depth: int = _DEPTH) -> Iterator[str]:
    """The text a record's fields hold. Not what a list holds: a history or a set of tags can keep
    the values of several whole updates."""
    if isinstance(value, str):
        yield value
    elif depth and isinstance(value, dict):
        for item in value.values():
            yield from _strings(item, depth - 1)


def _status(fetched: Fetched | None) -> int | None:
    return fetched.reply.status if fetched else None


def _ok(fetched: Fetched | None) -> bool:
    status = _status(fetched)
    return status is not None and 200 <= status < 300


def _accepted(answers: Sequence[Answer]) -> list[tuple[Fetched, int]]:
    return [(fetched, second) for fetched, second in answers if fetched and _ok(fetched)]


def _digest(content: bytes | None) -> bytes:
    return hashlib.sha256(content or b"").digest()


Answer = tuple[Fetched | None, int]  # what came back, and the second it was sent in


class _Race:
    """Sends the bursts of a run and notes what each answered."""

    def __init__(self, reader: Reader, burst: int) -> None:
        self._reader = reader
        self._size = burst
        self._index = 0  # of the write, in the series

    async def one(self, operation: CanaryOperation, result: Result | None = None) -> Answer:
        """Send it once; counted in `result` when it is part of the race."""
        fetched, error, second, _ = await self._reader.send(self._index, operation)
        if result is not None:
            result.sent += 1
            status = _status(fetched)
            if error is not None or status is None:
                result.failed[error or "other"] += 1
            elif 200 <= status < 300:
                result.accepted += 1
            else:
                result.refused[status] += 1
        return fetched, second

    async def run(self, write: Write, index: int) -> Result:
        self._index = index
        result = Result(write)
        if write.check == UPDATE:
            await self._update(result)
        else:
            await self._create(result)
        result.done = True
        return result

    async def _burst(self, result: Result, operations: Sequence[CanaryOperation]) -> list[Answer]:
        answers = list(await asyncio.gather(*(self.one(o, result) for o in operations)))
        result.at_second = min(second for _, second in answers)
        result.in_burst = Counter(result.failed)
        return answers

    async def _create(self, result: Result) -> None:
        write = result.write
        headers = dict(write.base.headers)
        if write.key:
            headers[write.key] = str(uuid.uuid4())
        operation, _ = request_of(write, write.base, _fresh(), headers=headers)
        accepted = _accepted(await self._burst(result, [operation] * self._size))
        alone = await self.one(operation, result)
        result.lone = _status(alone[0])
        if write.check == CREATE:
            if len(accepted) > 1 and result.lone in DUPLICATE:
                result.shown = _kept("a duplicate accepted", accepted[1])
            return
        seen: dict[bytes, tuple[Fetched, int]] = {}
        for fetched, second in [*accepted, *_accepted([alone])]:
            if fetched.content is None:  # not held: unknown, not the same as another answer
                result.unheld += 1
            else:
                seen.setdefault(_digest(fetched.content), (fetched, second))
        result.answers = len(seen)
        if len(seen) > 1:
            result.shown = _kept("a different answer to one key", list(seen.values())[1])

    async def _update(self, result: Result) -> None:
        write = result.write
        creator, read = write.creator, write.read
        assert creator is not None and read is not None  # `plan` gives an update both
        made, _ = await self.one(request_of(creator, creator.base, _fresh())[0])
        if made is None or not _ok(made):
            status = _status(made)
            result.why_not = f"the record to update was not made: {creator.name} answered {status}"
            return
        record = record_id(made.content, write.id_name)
        if record is None:
            result.why_not = f"the answer of {creator.name} gives no {write.id_name} for it"
            return
        path = _fill(write.base.path, {write.id_name: record})
        sent, values = request_of(write, write.base, _fresh(), path=path)
        alone, _ = await self.one(sent)
        if alone is None or not _ok(alone):
            result.why_not = f"one update alone was answered {_status(alone)}"
            return
        record = record_id(alone.content, write.id_name) or record
        path = _fill(write.base.path, {write.id_name: record})
        naming = [f for f in write.fields if values[f[0]] in record]
        if len(naming) == len(write.fields):
            result.why_not = f"every free-text field it takes names the record ({write.id_name})"
            return
        if naming:
            result.fixed = tuple(".".join(path) for path, _ in naming)
            write = replace(write, fields=tuple(f for f in write.fields if f not in naming))
        requests, marks = [], []
        for _ in range(self._size):
            sent, values = request_of(write, write.base, _fresh(), path=path)
            requests.append(sent)
            marks.append(set(values.values()))
        answers = await self._burst(result, requests)
        if len(write.fields) < 2:
            result.single = True
            return
        # A record renamed by its update (a slug made from a title) is read where it went.
        named = [record_id(fetched.content, write.id_name) for fetched, _ in _accepted(answers)]
        read_back: list[tuple[int, Answer]] = []
        for where in list(dict.fromkeys([n for n in named if n] or [record]))[:READ_BACK]:
            back = await self.one(replace(read, path=_fill(read.path, {write.id_name: where})))
            result.unheld += sum(1 for f, _ in _accepted([back]) if f.content is None)
            held = {s for f, _ in _accepted([back]) for s in _strings(_json(f.content))}
            read_back.append((sum(1 for values in marks if values & held), back))
        result.mixed, back = max(read_back, key=lambda pair: pair[0])
        if result.mixed > 1:
            result.shown = _kept("a record with the values of several updates", back)


def _kept(reason: str, answer: Answer) -> Kept:
    fetched, second = answer
    assert fetched is not None  # only an answer that came is shown
    return Kept(reason, second, fetched.reply)


async def run(
    writes: Sequence[Write],
    fetch: Fetch,
    *,
    burst: int,
    budget_s: float,
    clock: Clock,
    say: Callable[[str], None],
) -> Outcome:
    """Race every write in turn inside `budget_s`. Cut short or interrupted, the outcome is
    `partial`, and the writes not tried say so."""
    outcome = Outcome(results=[Result(write) for write in writes])
    origin = clock.now()

    def elapsed() -> float:
        return clock.now() - origin

    reader = Reader(fetch, outcome.recorder, elapsed, keep=MAX_ANSWER_BYTES)
    race = _Race(reader, burst)

    async def go() -> None:
        for index, write in enumerate(writes):
            outcome.results[index] = await race.run(write, index)
            say(line(outcome.results[index]))

    try:
        async with asyncio.timeout(max(0.0, budget_s)):
            await go()
    except TimeoutError:
        outcome.stopped_because = "budget"  # a burst that outlasted the time box is not judged
    except asyncio.CancelledError:  # Ctrl-C: asyncio cancels the run, which keeps what it saw
        task = asyncio.current_task()
        assert task is not None
        task.uncancel()
        outcome.stopped_because = "interrupted"
    outcome.partial = outcome.stopped_because != "completed"
    outcome.kept = reader.kept()[:_KEPT_FAILURES]
    for index, result in enumerate(outcome.results):
        if result.shown is not None and len(outcome.kept) < MAX_EXEMPLARS:
            outcome.shown[index] = len(outcome.kept)
            outcome.kept.append(result.shown)
    outcome.elapsed_s = elapsed()
    return outcome


def _statuses(result: Result) -> str:
    parts = [f"{result.accepted} accepted"] if result.accepted else []
    parts += [f"{n} answered {status}" for status, n in sorted(result.refused.items())]
    parts += [f"{n} answered {kind}" for kind, n in sorted(result.failed.items())]
    return ", ".join(parts)


def line(result: Result) -> str:
    """One line of progress, and of the record's notes."""
    write = result.write
    if not result.done:
        said = "not tried: the time ran out"
    elif result.why_not:
        said = f"not raced: {result.why_not}"
    elif write.check == UPDATE:
        said = f"{result.sent} updates sent at once: {_statuses(result)}"
        if result.fixed:
            said += f"; {', '.join(result.fixed)} left as it was, as it names the record"
        if result.single:
            said += "; one free-text field was varied, which cannot be torn: not read back"
        if result.unheld:
            said += f"; {result.unheld} read-back(s) too large or compressed to compare"
    else:
        burst = result.sent - 1
        said = f"{burst} sent at once, then 1 alone: {_statuses(result)}; alone: {result.lone}"
        if result.unheld:
            said += f"; {result.unheld} answer(s) too large or compressed to compare"
    return printable(f"{write.name}: {said}")[:MAX_TEXT]


def findings(outcome: Outcome, repro: str | None) -> list[LoadFinding]:
    """What the bursts show, the failures first."""
    found: list[tuple[int, LoadFinding]] = []
    failures = {kept.reason: n for n, kept in enumerate(outcome.kept[:_KEPT_FAILURES])}
    for index, result in enumerate(outcome.results):
        if not result.done or result.why_not:
            continue
        write, shown = result.write, outcome.shown.get(index)

        def add(rank: int, kind: str, title: str, at: int, **more: Any) -> None:
            text = printable(f"{write.name}: {title}")[:MAX_TITLE]  # noqa: B023 (used at once)
            finding = LoadFinding(kind=kind, title=text, repro=repro, at_second=at, **more)
            found.append((rank, finding))

        evidence = [_statuses(result)]
        if write.check != UPDATE:
            evidence.append(f"the same request alone after them was answered {result.lone}")
        if failed := result.in_burst:
            size = result.sent if write.check == UPDATE else result.sent - 1  # not the lone one
            title = (
                f"{sum(failed.values())} of {size} requests sent at once failed "
                f"({', '.join(sorted(failed))})"
            )
        else:  # only the lone repeat, if any, failed
            failed = result.failed
            title = f"the same request sent alone after a burst failed ({', '.join(failed)})"
        if failed:
            add(
                0,
                "burst_error",
                title,
                result.at_second,
                exemplar=failures.get(f"first {sorted(failed)[0]}"),
                evidence=evidence,
                probable_causes=[
                    "a unique constraint the code does not catch when two inserts race",
                    "a lock or a transaction that times out or deadlocks under contention",
                ],
            )
        if write.check == CREATE and result.accepted > 1 and result.lone in DUPLICATE:
            add(
                1,
                "duplicate_create",
                f"{result.accepted} identical requests sent at once were accepted, but the same "
                f"request alone is refused with {result.lone}",
                result.at_second,
                exemplar=shown,
                evidence=evidence,
                detail="whether it is a duplicate is checked, then it is written, and another "
                "request gets in between (the lone refusal is read as a duplicate: a quota or "
                "another rule that refuses it alike would read the same)",
                probable_causes=[
                    "uniqueness checked in code, with no unique index behind it",
                    "a check-then-insert outside a transaction or a lock",
                ],
            )
        if write.check == KEYED and result.answers > 1:
            add(
                2,
                "key_not_honoured",
                f"one idempotency key got {result.answers} different successful answers",
                result.at_second,
                exemplar=shown,
                evidence=[*evidence, f"the key was sent in {write.key}"],
                probable_causes=[
                    "the key is stored only once the first request is done",
                    "the key is not looked up for a request that comes while another runs",
                ],
            )
        if write.check == UPDATE and result.mixed > 1:
            add(
                3,
                "torn_update",
                f"a record read back holds the values of {result.mixed} different updates sent "
                "at once",
                result.at_second,
                exemplar=shown,
                evidence=evidence,
                detail="the updates were written field by field, not each as a whole",
                probable_causes=[
                    "fields written by separate statements outside one transaction",
                    "a read-modify-write of the record with no lock or version check",
                ],
            )
    return [finding for _, finding in sorted(found, key=lambda pair: pair[0])]


def notes(outcome: Outcome, left_out: Sequence[str]) -> list[str]:
    said = [line(result) for result in outcome.results]
    said += [f"not raced: {why}"[:MAX_TEXT] for why in left_out[:_NOTED]]
    if len(left_out) > _NOTED:
        said.append(f"{len(left_out) - _NOTED} more writes were not raced")
    return said
