"""A concurrency run: which writes the spec lets be raced, the bursts, and what they show.

The fake services are async, so a racy one can look, let the other requests in, then write: a
race that happens every time, with no timing in it.
"""

from __future__ import annotations

import asyncio
import json
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import Result

from hermetic import cli
from hermetic.contract.load import MAX_EXEMPLARS, LoadRun
from hermetic.ingest import ingest
from hermetic.load import command, races
from hermetic.load.engine import Reply
from hermetic.load.races import MAX_ANSWER_BYTES, record_id
from hermetic.load.sender import Fetched
from hermetic.provision.compose import ProvisionError
from hermetic.redact import REDACTED
from tests.unit.test_load_command import _invoke, _saved, runner
from tests.unit.test_load_command import _spec as _written
from tests.unit.test_load_engine import FakeClock, _exchange

OK = {"200": {"description": "ok"}}
USER = {
    "type": "object",
    "required": ["user"],
    "properties": {
        "user": {
            "type": "object",
            "required": ["email", "password"],
            "properties": {
                "email": {"type": "string", "format": "email"},
                "password": {"type": "string"},
            },
        }
    },
}
NOTE = {"type": "object", "properties": {"title": {"type": "string"}, "text": {"type": "string"}}}
NUMBER = {"type": "object", "properties": {"n": {"type": "integer"}}}


def _json(schema: dict[str, Any]) -> dict[str, Any]:
    return {"required": True, "content": {"application/json": {"schema": schema}}}


def _id(name: str = "id") -> list[dict[str, Any]]:
    return [{"name": name, "in": "path", "required": True, "schema": {"type": "string"}}]


def _spec(paths: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {"openapi": "3.1.0", "info": {"title": "Pets", "version": "1"}, "paths": paths, **more}


USERS = _spec({"/users": {"post": {"requestBody": _json(USER), "responses": OK}}})
KEYED = _spec(
    {
        "/orders": {
            "post": {
                "parameters": [
                    {
                        "name": "Idempotency-Key",
                        "in": "header",
                        "required": True,
                        "schema": {"type": "string"},
                    }
                ],
                "requestBody": _json(NUMBER),
                "responses": OK,
            }
        }
    }
)
NOTES = _spec(
    {
        "/notes": {"post": {"requestBody": _json(NOTE), "responses": OK}},
        "/notes/{slug}": {
            "parameters": _id("slug"),
            "get": {"responses": OK},
            "put": {
                "requestBody": _json(
                    {"type": "object", "required": ["note"], "properties": {"note": NOTE}}
                ),
                "responses": OK,
            },
        },
    }
)


class Users:
    """Sign-up that refuses a taken email. Racy unless `atomic`: it looks, lets the other
    requests in, then writes."""

    def __init__(self, *, atomic: bool = False, duplicate: int = 422) -> None:
        self.atomic = atomic
        self.duplicate = duplicate
        self.emails: list[str] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        email = json.loads(request.content)["user"]["email"]
        taken = email in self.emails
        if not self.atomic:
            await asyncio.sleep(0)
        if taken:
            return httpx.Response(self.duplicate, json={"errors": {"email": ["taken"]}})
        self.emails.append(email)
        return httpx.Response(201, json={"user": {"email": email}})


class Orders:
    """Orders by idempotency key. Racy: the key is stored once the order is made. Else a request
    that comes while one with its key runs is refused with 409. `large`: each answer is too large
    to hold."""

    def __init__(self, *, racy: bool, large: bool = False) -> None:
        self.racy = racy
        self.large = large
        self.made = 0
        self.keys: dict[str, int] = {}
        self.running: set[str] = set()

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        key = request.headers["Idempotency-Key"]
        if key in self.keys:
            return self._answer(self.keys[key])
        if key in self.running and not self.racy:
            return httpx.Response(409, json={"error": "a request with this key is running"})
        self.running.add(key)
        await asyncio.sleep(0)
        self.made += 1
        made = self.made
        self.keys[key] = made
        return self._answer(made)

    def _answer(self, made: int) -> httpx.Response:
        return httpx.Response(200, json={"id": made, "pad": "x" * MAX_ANSWER_BYTES * self.large})


class Notes:
    """Notes named by a slug. `torn`: an update writes its title, waits longer the earlier it
    came, then writes its text, so the first one's text is written last. `renames`: the title
    becomes the slug, as a slug made from a title does."""

    def __init__(
        self,
        *,
        torn: bool = False,
        renames: bool = False,
        reads: int = 200,
        refuse: int = 0,
        history: bool = False,
        moves: bool = False,
        large: bool = False,
    ) -> None:
        self.torn = torn
        self.moves = moves
        self.large = large
        self.history = history
        self.titles: list[str] = []
        self.renames = renames
        self.reads = reads
        self.refuse = refuse
        self.notes: dict[str, dict[str, str]] = {}
        self.updates = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            self.notes["first"] = {"title": "t", "text": "x"}
            return httpx.Response(201, json={"note": {"slug": "first"}})
        slug = request.url.path.rsplit("/", 1)[1]
        note = self.notes.get(slug)
        if note is None:
            return httpx.Response(404)
        if request.method == "GET":
            kept = self.titles if self.history else ["a"]
            pad = "x" * MAX_ANSWER_BYTES * self.large
            return httpx.Response(
                self.reads,
                json={"note": {"slug": slug, "tags": kept, "views": 1, "pad": pad, **note}},
            )
        sent = json.loads(request.content)["note"]
        if self.refuse:
            return httpx.Response(self.refuse)
        self.updates += 1
        self.titles.append(sent.get("title", ""))
        note["title"] = sent.get("title", note["title"])
        for _ in range(10 - self.updates if self.torn else 0):
            await asyncio.sleep(0)
        note["text"] = sent.get("text", note["text"])
        if self.renames or (self.moves and self.updates == 1):
            slug = note["title"] if self.renames else f"{slug}-2"
            self.notes = {slug: note}
        return httpx.Response(200, json={"note": {"slug": slug, **note}})


def _race(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, spec: dict[str, Any], handler: Any, *more: str
) -> tuple[Result, LoadRun]:
    tmp_path.mkdir(exist_ok=True)
    options = ("--profile", "concurrency", *more)
    result = _invoke(monkeypatch, tmp_path, *options, handler=handler, spec=spec)
    return result, _saved(tmp_path)


def test_a_duplicate_that_gets_in_beside_another_is_a_finding_with_the_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    users = Users()
    result, saved = _race(monkeypatch, tmp_path, USERS, users, "--keep-bodies", "all")
    assert result.exit_code == 1, result.output
    assert len(users.emails) == 10 and len(set(users.emails)) == 1  # ten of one user
    (found,) = saved.findings
    assert found.kind == "duplicate_create"
    assert found.title == (
        "POST /users: 10 identical requests sent at once were accepted, but the same request "
        "alone is refused with 422"
    )
    assert found.evidence == [
        "10 accepted, 1 answered 422",
        "the same request alone after them was answered 422",
    ]
    shown = saved.exemplars[found.exemplar or 0]
    assert (shown.reason, shown.exchange.method) == ("a duplicate accepted", "POST")
    sent = json.loads(str(shown.exchange.request_body))["user"]
    assert sent["email"].endswith("@example.com") and sent["password"] == REDACTED
    assert (saved.kind, saved.profile.shape, saved.profile.max_concurrency) == (
        "concurrency",
        "concurrency",
        10,
    )
    again = str(saved.profile.command)
    assert "--profile concurrency --budget 20s" in again and "--max-concurrency 10" in again
    assert "rps" not in again and saved.profile.operations == ["POST /users"]
    assert saved.notes == [
        "POST /users: 10 sent at once, then 1 alone: 10 accepted, 1 answered 422; alone: 422"
    ]
    assert "racing 1 write(s), 10 requests at once" in result.output
    assert "left in the service" in result.output


def test_a_service_that_lets_one_in_has_no_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _race(monkeypatch, tmp_path, USERS, Users(atomic=True, duplicate=409))
    assert result.exit_code == 0, result.output
    assert saved.findings == [] and saved.partial is False
    assert [e.reason for e in saved.exemplars] == ["slowest"]
    assert saved.notes[0].endswith("1 accepted, 10 answered 409; alone: 409")
    assert "no race was found in the writes that were tried" in result.output


def test_a_password_is_new_for_each_burst_and_the_same_within_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    plain = json.dumps(USER)
    secret = json.loads(plain.replace('"password": {', '"password": {"format": "password", '))
    spec = _spec({"/users": {"post": {"requestBody": _json(secret), "responses": OK}}})
    sent: list[str] = []

    def sign_up(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content)["user"]["password"])
        return httpx.Response(201 if len(sent) == 1 else 409)

    for run in ("first", "second"):
        result, _ = _race(monkeypatch, tmp_path / run, spec, sign_up)
        assert result.exit_code == 0, result.output
    first, second = set(sent[:11]), set(sent[11:])
    assert len(sent) == 22 and len(first) == len(second) == 1  # the requests of a burst alike
    assert first != second and "string" not in first | second


def test_a_password_sent_in_any_write_is_masked_whatever_its_field_is_called(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pin = {"type": "string", "format": "password"}  # a password the redactor cannot name
    text = {"type": "string"}
    fields = {"title": text, "text": text, "pin": pin}
    note = {"type": "object", "required": ["pin"], "properties": fields}
    key = [
        {"name": "Idempotency-Key", "in": "header", "required": True, "schema": {"type": "string"}}
    ]
    spec = _spec(
        {
            "/notes": {"post": {"requestBody": _json(note), "responses": OK}},
            "/orders": {"post": {"parameters": key, "requestBody": _json(note), "responses": OK}},
            "/notes/{slug}": {
                "parameters": _id("slug"),
                "get": {"responses": OK},
                "put": {"requestBody": _json(note), "responses": OK},
            },
        }
    )
    made: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.content:
            made.append(json.loads(request.content)["pin"])
        return httpx.Response(201 if request.method == "POST" else 200, json={"slug": "a"})

    result, saved = _race(monkeypatch, tmp_path, spec, answer, "--keep-bodies", "all")
    assert result.exit_code == 0, result.output
    routes = {n.split(":")[0] for n in saved.notes}
    assert routes == {"POST /notes", "POST /orders", "PUT /notes/{slug}"}, saved.notes
    assert len(set(made)) > 3 and "string" not in made
    kept = saved.model_dump_json() + result.output
    assert not [value for value in set(made) if value in kept]
    bodies = [e.exchange.request_body for e in saved.exemplars if e.exchange.request_body]
    assert any('"pin"' in body for body in bodies)


def test_a_duplicate_that_fails_with_a_server_error_is_a_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    users = Users(atomic=True, duplicate=500)  # a unique index the code does not catch
    result, saved = _race(monkeypatch, tmp_path, USERS, users, "--max-concurrency", "4")
    assert result.exit_code == 1, result.output
    (found,) = saved.findings
    assert (found.kind, found.title) == (
        "burst_error",
        "POST /users: 3 of 4 requests sent at once failed (500)",
    )
    assert saved.exemplars[found.exemplar or 0].reason == "first 500"
    assert found.evidence[1] == "the same request alone after them was answered 500"


def test_a_lone_repeat_that_fails_is_said_apart_from_the_burst(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    users = Users(atomic=True, duplicate=500)
    result, saved = _race(monkeypatch, tmp_path, USERS, users, "--max-concurrency", "1")
    assert result.exit_code == 1, result.output
    (found,) = saved.findings
    assert (found.kind, found.title) == (
        "burst_error",
        "POST /users: the same request sent alone after a burst failed (500)",
    )


def test_a_body_with_nothing_unique_is_accepted_every_time_and_is_no_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    spec = _spec({"/notes": {"post": {"requestBody": _json(NOTE), "responses": OK}}})

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"id": 1})

    result, saved = _race(monkeypatch, tmp_path, spec, answer)
    assert result.exit_code == 0, result.output
    assert saved.notes[0] == "POST /notes: 10 sent at once, then 1 alone: 11 accepted; alone: 201"


def test_one_idempotency_key_with_different_answers_is_a_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _race(monkeypatch, tmp_path, KEYED, Orders(racy=True))
    assert result.exit_code == 1, result.output
    (found,) = saved.findings
    assert found.kind == "key_not_honoured"
    assert found.title == "POST /orders: one idempotency key got 10 different successful answers"
    assert found.evidence[-1] == "the key was sent in Idempotency-Key"
    shown = saved.exemplars[found.exemplar or 0]
    assert shown.reason == "a different answer to one key"
    assert shown.exchange.request_headers["idempotency-key"]


def test_a_key_that_holds_off_the_others_while_it_runs_is_no_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _race(monkeypatch, tmp_path, KEYED, Orders(racy=False))
    assert result.exit_code == 0, result.output
    assert saved.notes[0].endswith("2 accepted, 9 answered 409; alone: 200")


def test_answers_too_large_to_hold_are_not_compared(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _race(monkeypatch, tmp_path, KEYED, Orders(racy=True, large=True))
    assert result.exit_code == 0, result.output
    assert saved.findings == []
    assert saved.notes[0].endswith("; alone: 200; 11 answer(s) too large or compressed to compare")


def test_a_record_that_holds_two_updates_at_once_is_a_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _race(monkeypatch, tmp_path, NOTES, Notes(torn=True))
    assert result.exit_code == 1, result.output
    (found,) = saved.findings
    assert found.kind == "torn_update"
    assert found.title == (
        "PUT /notes/{slug}: a record read back holds the values of 2 different updates sent at once"
    )
    assert saved.exemplars[found.exemplar or 0].exchange.method == "GET"
    assert saved.notes == [
        "POST /notes: 10 sent at once, then 1 alone: 11 accepted; alone: 201",
        "PUT /notes/{slug}: 10 updates sent at once: 10 accepted",
    ]


def test_updates_written_whole_are_no_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _race(monkeypatch, tmp_path, NOTES, Notes())
    assert result.exit_code == 0, result.output
    assert saved.findings == []


def test_an_update_that_moves_its_record_is_raced_where_the_record_went(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _race(monkeypatch, tmp_path, NOTES, Notes(moves=True))
    assert result.exit_code == 0, result.output
    assert saved.notes[1] == "PUT /notes/{slug}: 10 updates sent at once: 10 accepted"


def test_a_record_too_large_to_read_back_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _race(monkeypatch, tmp_path, NOTES, Notes(torn=True, large=True))
    assert result.exit_code == 0, result.output
    assert saved.notes[1] == (
        "PUT /notes/{slug}: 10 updates sent at once: 10 accepted; 1 read-back(s) too large or "
        "compressed to compare"
    )


def test_values_a_record_keeps_in_a_list_are_not_a_mixed_update(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _race(monkeypatch, tmp_path, NOTES, Notes(history=True))
    assert result.exit_code == 0, result.output
    assert saved.findings == []


def test_an_update_with_one_free_text_field_is_not_read_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    titled = json.loads(json.dumps(NOTES))
    schema = titled["paths"]["/notes/{slug}"]["put"]["requestBody"]["content"]["application/json"]
    del schema["schema"]["properties"]["note"]["properties"]["text"]
    result, saved = _race(monkeypatch, tmp_path, titled, Notes(torn=True))
    assert result.exit_code == 0, result.output
    assert saved.notes[1] == (
        "PUT /notes/{slug}: 10 updates sent at once: 10 accepted; one free-text field was varied, "
        "which cannot be torn: not read back"
    )


def test_an_update_that_renames_its_record_is_read_back_where_it_went(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    notes = Notes(renames=True)
    result, saved = _race(monkeypatch, tmp_path, NOTES, notes, "--max-concurrency", "3")
    assert result.exit_code == 0, result.output
    assert saved.findings == []
    assert saved.notes[1] == (
        "PUT /notes/{slug}: 3 updates sent at once: 3 accepted; note.title left as it was, as it "
        "names the record; one free-text field was varied, which cannot be torn: not read back"
    )
    assert list(notes.notes) != ["first"] and notes.updates == 4


def test_an_update_that_cannot_be_raced_on_its_own_record_says_why(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _race(monkeypatch, tmp_path / "a", NOTES, Notes(refuse=400))
    assert result.exit_code == 0, result.output
    assert saved.notes[1] == "PUT /notes/{slug}: not raced: one update alone was answered 400"
    titled = json.loads(json.dumps(NOTES))
    schema = titled["paths"]["/notes/{slug}"]["put"]["requestBody"]["content"]["application/json"]
    del schema["schema"]["properties"]["note"]["properties"]["text"]
    result, saved = _race(monkeypatch, tmp_path / "b", titled, Notes(renames=True))
    assert saved.notes[1] == (
        "PUT /notes/{slug}: not raced: every free-text field it takes names the record (slug)"
    )


def test_a_record_that_cannot_be_read_back_is_no_finding(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _race(monkeypatch, tmp_path, NOTES, Notes(torn=True, reads=404))
    assert result.exit_code == 0, result.output
    assert saved.findings == []


def test_an_update_whose_record_is_not_made_or_named_is_not_raced(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def refused(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400 if request.method == "POST" else 200, json={})

    result, saved = _race(monkeypatch, tmp_path / "a", NOTES, refused)
    assert result.exit_code == 0, result.output
    assert saved.notes[1] == (
        "PUT /notes/{slug}: not raced: the record to update was not made: POST /notes answered 400"
    )

    def nameless(request: httpx.Request) -> httpx.Response:
        return httpx.Response(201, json={"note": {"title": "t"}})

    result, saved = _race(monkeypatch, tmp_path / "b", NOTES, nameless)
    assert result.exit_code == 0, result.output
    assert saved.notes[1] == (
        "PUT /notes/{slug}: not raced: the answer of POST /notes gives no slug for it"
    )


def _model(tmp_path: Path, spec: dict[str, Any]) -> Any:
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return ingest(path)


def test_what_the_spec_lets_be_raced(tmp_path: Path) -> None:
    body = _json(NOTE)
    listed = {"type": "array", "items": {"type": "string"}}
    tags = [{"name": "tag", "in": "query", "required": True, "schema": listed}]
    paths = {
        "/session/login": {"post": {"requestBody": body, "responses": OK}},
        "/tokens": {"post": {"requestBody": body, "responses": OK}},
        "/api-keys": {"post": {"requestBody": body, "responses": OK}},
        "/payments": {"post": {"requestBody": body, "responses": OK}},
        "/teams/invitations": {"post": {"requestBody": body, "responses": OK}},
        "/upload": {"post": {"requestBody": {"content": {"text/plain": {}}}, "responses": OK}},
        "/owners/{id}/pets": {"parameters": _id(), "post": {"requestBody": body, "responses": OK}},
        "/private": {"post": {"security": [{"key": []}], "requestBody": body, "responses": OK}},
        "/search": {"post": {"parameters": tags, "requestBody": body, "responses": OK}},
        "/tags": {
            "post": {"requestBody": body, "responses": OK},
            "put": {"requestBody": body, "responses": OK},
        },
        "/tags/{id}/{b}": {
            "parameters": [*_id(), *_id("b")],
            "put": {"requestBody": body, "responses": OK},
        },
        "/rooms/{id}": {"parameters": _id(), "put": {"requestBody": body, "responses": OK}},
        "/tags/{id}": {"parameters": _id(), "put": {"requestBody": body, "responses": OK}},
        "/pins": {
            "post": {
                "parameters": [
                    {"name": "v", "in": "query", "required": True, "schema": {"type": "integer"}}
                ],
                "requestBody": _json(NUMBER),
                "responses": {"2XX": {"description": "ok"}},
            }
        },
        "/pins/{id}": {
            "parameters": _id(),
            "get": {"responses": OK},
            "put": {"requestBody": _json(NUMBER), "responses": OK},
        },
        "/cups": {"post": {"requestBody": body, "responses": {"201": {"description": "made"}}}},
        "/cups/{id}": {
            "parameters": _id(),
            "get": {"parameters": tags, "responses": OK},
            "put": {"requestBody": body, "responses": OK},
        },
        "/lists": {"post": {"requestBody": _json({"type": "array", "items": {}}), "responses": OK}},
        "/old": {"post": {"deprecated": True, "requestBody": body, "responses": OK}},
        "/plain": {"get": {"responses": OK}},
    }
    schemes = {"key": {"type": "apiKey", "in": "header", "name": "X-Key"}}
    model = _model(tmp_path, _spec(paths, components={"securitySchemes": schemes}))
    writes, left_out = races.plan(model, has_credential=False)
    assert [(w.name, w.check) for w in writes] == [
        ("POST /tags", "create"),
        ("POST /pins", "create"),
        ("POST /cups", "create"),
        ("POST /lists", "create"),
    ]
    pins, cups = writes[1].base, writes[2].base
    assert (pins.query, pins.any_2xx, cups.statuses) == ({"v": "0"}, True, frozenset({201}))
    assert pins.headers == {"Content-Type": "application/json"}
    assert left_out == [
        "POST /session/login: its name suggests an effect beyond its record",
        "POST /tokens: its name suggests an effect beyond its record",
        "POST /api-keys: its name suggests an effect beyond its record",
        "POST /payments: its name suggests an effect beyond its record",
        "POST /teams/invitations: its name suggests an effect beyond its record",
        "POST /upload: it takes no JSON body",
        "POST /owners/{id}/pets: a create under another record needs that record",
        "POST /private: it needs a credential and the run has none",
        "POST /search: a required query parameter is a list",
        "PUT /tags: only a PUT to /things/{id} is raced",
        "PUT /tags/{id}/{b}: only a PUT to /things/{id} is raced",
        "PUT /rooms/{id}: no create that is raced makes its record (a POST to /rooms)",
        "PUT /tags/{id}: no GET reads its record back",
        "PUT /pins/{id}: no free-text field tells one update from another",
        "PUT /cups/{id}: a required query parameter is a list",
    ]
    assert races.plan(model, has_credential=True)[0][0].name == "POST /private"


@pytest.mark.parametrize("broken", ["title", "note"])
def test_a_body_that_cannot_be_built_is_left_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, broken: str
) -> None:
    real = races._body

    def body(schema: dict[str, Any]) -> Any:
        if broken in schema.get("properties", {}):
            raise ProvisionError("too large")
        return real(schema)

    monkeypatch.setattr(races, "_body", body)
    writes, left_out = races.plan(_model(tmp_path, NOTES), has_credential=False)
    assert any(why.endswith(": its request could not be built from the spec") for why in left_out)
    assert len(writes) == (0 if broken == "title" else 1)


def test_a_request_that_cannot_be_built_is_left_out(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def request(*_: Any, **__: Any) -> Any:
        raise ProvisionError("a bound in the spec is too large to sample")

    monkeypatch.setattr(races, "_request", request)
    writes, left_out = races.plan(_model(tmp_path, NOTES), has_credential=False)
    assert writes == []
    assert left_out == [
        "POST /notes: its request could not be built from the spec",
        "PUT /notes/{slug}: no create that is raced makes its record (a POST to /notes)",
    ]


def test_a_spec_with_nothing_to_race_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    upload: dict[str, Any] = {"/upload": {"post": {"requestBody": {"content": {"text/plain": {}}}}}}
    result = _invoke(monkeypatch, tmp_path, "--profile", "concurrency", spec=_spec(upload))
    assert result.exit_code == 2
    assert "no write that can be raced: POST /upload: it takes no JSON body" in result.output
    nothing = _spec({"/pets": {"get": {"responses": OK}}})
    result = _invoke(monkeypatch, tmp_path, "--profile", "concurrency", spec=nothing)
    assert result.exit_code == 2 and "it has no POST or PUT with a JSON body" in result.output


def test_a_concurrency_run_takes_nothing_that_belongs_to_a_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    options = ("--profile", "concurrency", "--workers", "2")
    result = _invoke(monkeypatch, tmp_path, *options, spec=USERS)
    assert result.exit_code == 2
    assert "--profile concurrency sends bursts of writes: it takes no" in result.output


def test_the_profile_has_its_own_burst_and_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    seen: list[tuple[int, float]] = []
    real = races.run

    async def run(writes: Any, fetch: Any, *, burst: int, budget_s: float, **more: Any) -> Any:
        seen.append((burst, round(budget_s)))
        return await real(writes, fetch, burst=burst, budget_s=budget_s, **more)

    monkeypatch.setattr(races, "run", run)
    transport = httpx.MockTransport(Users(atomic=True))
    monkeypatch.setattr(
        command, "load", partial(command.load, clock=FakeClock(), transport=transport)
    )
    arguments = ["load", "--spec", str(_written(tmp_path, USERS)), "--profile", "concurrency"]
    arguments += ["--target", "http://localhost:8080", "--history-dir", str(tmp_path / "runs")]
    result = runner.invoke(cli.app, arguments)
    assert result.exit_code == 0, result.output
    assert seen == [(10, 120)]


def _fetched(status: int, content: bytes = b"{}") -> Fetched:
    return Fetched(Reply(status, None, None, _exchange), content, len(content))


def _run(tmp_path: Path, fetch: Any, *, writes: int = 1, budget_s: float = 60) -> races.Outcome:
    (write,), _ = races.plan(_model(tmp_path, USERS), has_credential=False)
    return asyncio.run(
        races.run(
            [write] * writes,
            fetch,
            burst=2,
            budget_s=budget_s,
            clock=FakeClock(),
            say=lambda line: None,
        )
    )


def test_a_burst_that_outlasts_the_time_box_leaves_the_rest_untried(tmp_path: Path) -> None:
    async def fetch(operation: Any, *, keep: int) -> Fetched:
        await asyncio.sleep(5)
        raise AssertionError("not reached")

    outcome = _run(tmp_path, fetch, budget_s=0.01)
    assert (outcome.stopped_because, outcome.partial) == ("budget", True)
    assert races.notes(outcome, []) == ["POST /users: not tried: the time ran out"]
    assert races.findings(outcome, None) == []


def test_ctrl_c_keeps_what_was_raced(tmp_path: Path) -> None:
    async def fetch(operation: Any, *, keep: int) -> Fetched:
        task = asyncio.current_task()
        assert task is not None
        task.cancel()
        await asyncio.sleep(0)
        raise AssertionError("not reached")

    outcome = _run(tmp_path, fetch)
    assert (outcome.stopped_because, outcome.partial) == ("interrupted", True)


def test_a_fault_is_a_failure_of_the_burst(tmp_path: Path) -> None:
    sent: list[int] = []

    async def fetch(operation: Any, *, keep: int) -> Fetched:
        sent.append(1)
        if len(sent) == 1:
            raise RuntimeError("boom")
        return _fetched(201)

    (found,) = races.findings(_run(tmp_path, fetch), "again")
    assert found.title == "POST /users: 1 of 2 requests sent at once failed (other)"
    assert (found.repro, found.exemplar) == ("again", None)  # a fault has no request to show


def test_the_exemplars_keep_room_for_the_findings(tmp_path: Path) -> None:
    sent: list[int] = []

    async def fetch(operation: Any, *, keep: int) -> Fetched:
        sent.append(1)
        return _fetched(422 if len(sent) % 3 == 0 else 201)  # a burst of 2, then one alone

    outcome = _run(tmp_path, fetch, writes=MAX_EXEMPLARS + 2)
    assert len(outcome.kept) == MAX_EXEMPLARS  # the slowest, then a finding's each
    assert len(outcome.shown) == MAX_EXEMPLARS - 1
    assert len(races.findings(outcome, None)) == MAX_EXEMPLARS + 2


def test_only_the_first_writes_left_out_are_named() -> None:
    said = races.notes(races.Outcome(), [f"POST /p{n}: why" for n in range(23)])
    assert len(said) == 21 and said[-1] == "3 more writes were not raced"


def test_the_id_an_answer_gives_its_record() -> None:
    assert record_id(b'{"pet": {"petId": 7}}', "petId") == "7"
    assert record_id(b'{"pet": {"id": "a"}}', "pet_id") == "a"
    assert record_id(b'{"id": true, "name": "x"}', "id") is None
    assert record_id(b"[1]", "id") is None and record_id(b"{", "id") is None
    assert record_id(None, "id") is None
    assert record_id(b'{"a": {"b": {"c": {"id": 1}}}}', "id") is None  # too deep
    # The record's own id, not that of an object inside it, wherever it comes in the answer.
    assert record_id(b'{"author": {"id": 7}, "id": 42}', "id") == "42"
    assert record_id(b'{"note": {"author": {"slug": "a"}, "slug": "b"}}', "slug") == "b"
    assert record_id(b'{"a": {"id": 1}, "b": {"id": 2}}', "id") is None  # neither is the record
    assert record_id(b'{"data": {"note": {"id": 3}}}', "id") == "3"
    assert record_id(b'{"note": {"uuid": "u", "author": {"id": 7}}}', "noteId") is None
    assert record_id(b'{"id": ".."}', "id") is None  # it would leave the record's path
    assert record_id(b'{"note": {"id": ".."}}', "id") is None
    assert record_id(b'{"author": {"petId": 7}, "id": 42}', "petId") == "42"
