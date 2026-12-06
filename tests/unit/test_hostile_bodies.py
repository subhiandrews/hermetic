"""Every route that reads a JSON body answers a hostile one with 413 or 422, never a 500."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any, get_origin

import pytest
from fastapi.routing import APIRoute
from pydantic import ValidationError

from hermetic.web.auth.models import REQUEST_MODELS
from hermetic.web.body import MAX_JSON_BYTES, MAX_PROBLEMS
from tests.accounts_support import Env, make_env

MARK = "SECRETMARK"
PREFIXES = (
    "/api/auth",
    "/api/account",
    "/api/members",
    "/api/invitations",
    "/api/tokens",
    "/api/settings",
)


def chunks() -> Iterator[bytes]:
    for _ in range(MAX_JSON_BYTES // 1000 + 5):
        yield b" " * 1000


HOSTILE: dict[str, tuple[dict[str, Any], int]] = {
    "oversized": ({"content": b"x" * (MAX_JSON_BYTES + 1)}, 413),
    "oversized with no declared length": ({"content": chunks()}, 413),
    "100k nested brackets": ({"content": b"[" * 100_000}, 413),
    "deeply nested within the limit": ({"content": b"[" * 30_000}, 422),
    "deeply nested objects": ({"content": b'{"a":' * 12_000}, 422),
    "deep value in a field": ({"content": b'{"email": ' + b"[" * 30_000 + b"}"}, 422),
    "huge integer": ({"content": b'{"email": ' + b"9" * 5_000 + b"}"}, 422),
    "huge exponent": ({"content": b'{"email": 1e999999, "token": 1e999999}'}, 422),
    "wrong types": ({"json": {"email": 5, "password": [], "token": {}, "workspace": None}}, 422),
    "a list": ({"json": []}, 422),
    "a string": ({"json": "text"}, 422),
    "null": ({"content": b"null"}, 422),
    "a number": ({"content": b"123"}, 422),
    "not UTF-8": ({"content": b"\xff\xfe\x00{"}, 422),
    "empty": ({"content": b""}, 422),
    "not JSON": ({"content": b"email=a@b.c&password=x"}, 422),
    "an unknown field": ({"json": {MARK: 1}}, 422),
    "thousands of unknown fields": ({"json": {f"k{i}": 1 for i in range(3_000)}}, 422),
}


def body_routes(app: Any) -> list[tuple[str, str]]:
    """The routes of ours that read a JSON body: every non-GET route under /api/auth,
    /api/account, /api/members, /api/invitations, /api/tokens and /api/settings that documents a
    request body."""
    found = []
    for route in app.routes:
        if isinstance(route, APIRoute) and route.path.startswith(PREFIXES):
            for method in sorted((route.methods or set()) - {"HEAD", "OPTIONS"}):
                if method != "GET" and "requestBody" in (route.openapi_extra or {}):
                    found.append((method, route.path))
    return found


def concrete(path: str) -> str:
    """The path with an id in place of its parameters (the body is read before the id is used)."""
    return path.replace("{user_id}", "1").replace("{invitation_id}", "1")


@pytest.fixture
def env(tmp_path: Path) -> Env:
    env = make_env(tmp_path)
    env.register_and_verify()
    assert env.sign_in().status_code == 200  # the authenticated route is reached too
    return env


def test_the_walk_finds_every_account_route_with_a_body(env: Env) -> None:
    assert body_routes(env.app) == [
        ("POST", "/api/auth/register"),
        ("POST", "/api/auth/verify-email"),
        ("POST", "/api/auth/resend-verification"),
        ("POST", "/api/auth/sign-in"),
        ("POST", "/api/auth/password-reset"),
        ("POST", "/api/auth/password-reset/confirm"),
        ("POST", "/api/account/password"),
        ("PATCH", "/api/members/{user_id}"),
        ("POST", "/api/members/leave"),
        ("POST", "/api/members/transfer-ownership"),
        ("POST", "/api/invitations"),
        ("POST", "/api/invitations/preview"),
        ("POST", "/api/invitations/accept"),
        ("POST", "/api/tokens"),
        ("PUT", "/api/settings/legacy-token"),
    ]


@pytest.mark.parametrize("name", list(HOSTILE))
def test_a_hostile_body_is_refused_by_every_route_with_413_or_422(env: Env, name: str) -> None:
    for method, path in body_routes(env.app):
        kwargs, expected = HOSTILE[name]
        kwargs = {**kwargs}
        if "content" in kwargs and hasattr(kwargs["content"], "__next__"):
            kwargs["content"] = chunks()  # a generator is used up by one request
        csrf = {"x-csrf-token": env.client.cookies.get("hermetic_csrf") or ""}
        reply = env.client.request(method, concrete(path), headers=csrf, **kwargs)
        assert reply.status_code == expected, f"{name}: {method} {path} -> {reply.status_code}"
        assert MARK not in reply.text  # the input is never echoed back


def test_a_body_of_thousands_of_unknown_fields_gets_a_bounded_answer(env: Env) -> None:
    kwargs, _ = HOSTILE["thousands of unknown fields"]
    reply = env.client.post(
        "/api/auth/sign-in",
        headers={"x-csrf-token": env.client.cookies.get("hermetic_csrf") or ""},
        **kwargs,
    )
    assert len(reply.json()["detail"]) == MAX_PROBLEMS
    assert {p["loc"][0] for p in reply.json()["detail"]} <= {"*", "email", "password"}  # no key


def test_routes_that_read_no_body_do_not_fail_on_one(env: Env) -> None:
    csrf = {"x-csrf-token": env.client.cookies.get("hermetic_csrf") or ""}
    reply = env.client.post("/api/auth/sign-out", content=b"[" * 100_000, headers=csrf)
    assert reply.status_code == 200
    # Reading routes that take no body are not affected either.
    assert env.client.request("GET", "/api/auth/status", content=b"x" * 1000).status_code == 200


# A valid body for each route: the control-character cases change one field of it at a time, so
# the 422 can only come from that field.
VALID: dict[str, dict[str, Any]] = {
    "/api/auth/register": {
        "email": "a@b.test",
        "password": "correct horse battery",
        "workspace": "Team",
        "setup_code": "code",
    },
    "/api/auth/verify-email": {"token": "tok"},
    "/api/auth/resend-verification": {"email": "a@b.test"},
    "/api/auth/sign-in": {"email": "a@b.test", "password": "correct horse battery"},
    "/api/auth/password-reset": {"email": "a@b.test"},
    "/api/auth/password-reset/confirm": {"token": "tok", "password": "correct horse battery"},
    "/api/account/password": {
        "current_password": "correct horse battery",
        "new_password": "another horse battery",
    },
    "/api/members/{user_id}": {"role": "viewer"},
    "/api/members/leave": {"password": "correct horse battery"},
    "/api/members/transfer-ownership": {"user_id": 7, "password": "correct horse battery"},
    "/api/invitations": {"emails": ["a@b.test", "c@d.test"], "role": "viewer"},
    "/api/invitations/preview": {"token": "tok"},
    "/api/invitations/accept": {
        "token": "tok",
        "name": "Nia New",
        "password": "correct horse battery",
    },
    "/api/tokens": {"name": "ci laptop"},
    "/api/settings/legacy-token": {"enabled": False},
}
CONTROLS = ["\x00", "\x07", "\n", "\x1f", "\x7f", "\ud800", "\udfff"]


def test_every_route_has_a_valid_body_listed_here(env: Env) -> None:
    assert {path for _, path in body_routes(env.app)} == set(VALID)


@pytest.mark.parametrize("control", CONTROLS)
def test_a_control_character_in_any_field_of_any_route_is_a_422(env: Env, control: str) -> None:
    csrf = {"x-csrf-token": env.client.cookies.get("hermetic_csrf") or ""}
    for method, path in body_routes(env.app):
        for field, value in VALID[path].items():
            if isinstance(value, int):  # a number or a flag has no text to put one in
                continue
            if isinstance(value, list):  # a list of strings: it goes in every item
                tainted: Any = [f"{v[:2]}{control}{v[2:]}" for v in value]
            else:
                tainted = f"{value[:2]}{control}{value[2:]}"
            body = {**VALID[path], field: tainted}
            # json.dumps escapes a lone surrogate as "\\ud800", as a browser's JSON.stringify does.
            raw = json.dumps(body)
            reply = env.client.request(
                method,
                concrete(path),
                headers={**csrf, "content-type": "application/json"},
                content=raw,
            )
            assert reply.status_code == 422, f"{method} {path} {field} -> {reply.status_code}"


def test_every_string_field_of_every_request_model_refuses_control_characters() -> None:
    """Fails for a new string field that skips the shared check (or has no valid sample)."""
    samples = {field: value for body in VALID.values() for field, value in body.items()}
    for model in REQUEST_MODELS:
        valid = {name: samples[name] for name in model.model_fields}  # a new field needs a sample
        model.model_validate(valid)
        for name, field in model.model_fields.items():
            sample = valid[name]
            if isinstance(sample, bool):  # a strict flag: nothing but true or false
                assert field.annotation is bool, f"{model.__name__}.{name}"
                for wrong in ("true", 1, 0, "yes", None):
                    with pytest.raises(ValidationError):
                        model.model_validate({**valid, name: wrong})
                continue
            if isinstance(sample, int):  # a bounded number (an id): no text
                assert field.annotation is int, f"{model.__name__}.{name}"
                continue
            if isinstance(sample, list):  # a list of plain strings: every item is checked
                assert get_origin(field.annotation) is list, f"{model.__name__}.{name}"
                for index in range(len(sample)):
                    items = [*sample]
                    items[index] = items[index][:2] + "\x00" + items[index][2:]
                    with pytest.raises(ValidationError):
                        model.model_validate({**valid, name: items})
                continue
            if name == "role":  # a closed set of words, never free text
                assert "Literal" in str(field.annotation)
                with pytest.raises(ValidationError):
                    model.model_validate({**valid, name: "viewer\x00"})
                continue
            assert field.annotation is str, f"{model.__name__}.{name} is not a plain string"
            with pytest.raises(ValidationError):
                model.model_validate({**valid, name: sample[:2] + "\x00" + sample[2:]})
