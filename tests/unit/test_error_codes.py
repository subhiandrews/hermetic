"""Every error answer under /api carries a stable `code` beside `detail`, assigned in one place."""

from __future__ import annotations

from pathlib import Path
from typing import Any, get_args

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError
from starlette.exceptions import HTTPException as StarletteHTTPException

from hermetic.history import FileRunStore
from hermetic.history.accounts import MAX_TOKENS, MemberRule
from hermetic.web import create_app
from hermetic.web.auth.service import RULE_STATUS, _slow
from hermetic.web.errors import (
    RULE_CODES,
    ErrorCode,
    Refusal,
    error_body,
    error_code,
    status_code_of,
)
from tests.accounts_support import PASSWORD, Env, Person, join, make_env

OWNER = "owner@example.test"


def code_of(reply: Any) -> str:
    body = reply.json()
    assert set(body) == {"detail", "code"}, body
    assert body["code"] in {member.value for member in ErrorCode}
    return str(body["code"])


@pytest.fixture
def env(tmp_path: Path) -> Env:
    env = make_env(tmp_path)
    env.register_and_verify()
    return env


@pytest.fixture
def owner(env: Env) -> Person:
    return Person(env, OWNER)


def user_id(env: Env, email: str) -> int:
    return next(m.user_id for m in env.store.list_members(org_id=1)[0] if m.email == email)


def test_every_member_rule_has_a_code_and_a_status() -> None:
    rules = set(get_args(MemberRule))
    assert set(RULE_CODES) == rules == set(RULE_STATUS)
    assert all(isinstance(code, ErrorCode) for code in RULE_CODES.values())


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (401, "unauthenticated"),
        (403, "forbidden"),
        (404, "not_found"),
        (409, "conflict"),
        (413, "too_large"),
        (422, "validation"),
        (429, "throttled"),
        (503, "unavailable"),
        (400, "error"),
        (405, "error"),
        (500, "error"),
        (502, "error"),
    ],
)
def test_a_status_without_a_named_code_gets_its_generic_one(status: int, code: str) -> None:
    assert status_code_of(status) is ErrorCode(code)
    assert error_code(StarletteHTTPException(status)) is ErrorCode(code)


def test_a_refusal_names_its_code_and_keeps_its_headers() -> None:
    refusal = Refusal(429, "wait", ErrorCode.throttled, {"Retry-After": "3"})
    assert error_code(refusal) is ErrorCode.throttled
    assert refusal.headers == {"Retry-After": "3"}
    assert Refusal(403, "no", ErrorCode.csrf).headers is None
    assert error_body("x", ErrorCode.csrf) == {"detail": "x", "code": "csrf"}
    assert error_code(_slow(0.2)) is ErrorCode.throttled


def test_codes_are_snake_case_and_unique() -> None:
    values = [code.value for code in ErrorCode]
    # A repeated value would be an alias: in `__members__`, but not when iterating.
    assert len(ErrorCode.__members__) == len(values)
    assert all(v == v.lower() and " " not in v and "-" not in v for v in values)


def test_a_sign_in_that_fails_names_why(env: Env) -> None:
    assert code_of(env.sign_in(password="not the password")) == "wrong_credentials"
    assert code_of(env.sign_in("nobody@example.test")) == "wrong_credentials"
    env.add_member("unverified@example.test", "viewer")
    # A member whose address is not verified yet cannot get a session.
    from sqlalchemy import update
    from sqlalchemy.orm import Session

    from hermetic.history.sql_models import UserRow
    from hermetic.history.sql_store import make_engine

    with Session(make_engine(env.location)) as session, session.begin():
        session.execute(
            update(UserRow)
            .where(UserRow.email == "unverified@example.test")
            .values(verified_at=None)
        )
    assert code_of(env.sign_in("unverified@example.test")) == "unverified"


def test_registration_and_links_name_why(tmp_path: Path) -> None:
    fresh = make_env(tmp_path)
    fresh.client.get("/api/auth/status")
    register = {"email": OWNER, "password": PASSWORD, "workspace": "Acme", "setup_code": "guess"}
    assert code_of(fresh.post("/api/auth/register", register)) == "setup_code"
    assert code_of(fresh.post("/api/auth/verify-email", {"token": "x" * 20})) == "bad_link"
    fresh.register_and_verify()
    late = {**register, "email": "late@example.test", "setup_code": "whatever"}
    assert code_of(fresh.post("/api/auth/register", late)) == "registration_closed"


def test_a_server_that_cannot_send_mail_says_so(tmp_path: Path) -> None:
    env = make_env(tmp_path, public_url=None)
    env.client.get("/api/auth/status")
    reply = env.post("/api/auth/password-reset", {"email": OWNER})
    assert reply.status_code == 503 and code_of(reply) == "no_mail"


def test_a_server_with_every_hashing_slot_taken_is_busy(tmp_path: Path) -> None:
    env = make_env(tmp_path, hashing_slots=0)
    reply = env.sign_in()
    assert reply.status_code == 503 and reply.headers["retry-after"] == "1"
    assert code_of(reply) == "busy"


def test_throttling_names_itself(env: Env) -> None:
    replies = [env.sign_in(password="wrong") for _ in range(12)]
    slowed = next(r for r in replies if r.status_code == 429)
    assert code_of(slowed) == "throttled" and "retry-after" in slowed.headers


def test_session_and_csrf_refusals(env: Env, owner: Person) -> None:
    stranger = TestClient(env.app, base_url="http://localhost")
    assert code_of(stranger.get("/api/members")) == "unauthenticated"
    assert (
        code_of(owner.client.post("/api/tokens", json={"name": "x"}, headers={"x-csrf-token": ""}))
        == "csrf"
    )
    viewer = join(env, owner, "viewer@example.test", "viewer")
    assert code_of(viewer.call("GET", "/api/members")) == "forbidden"
    dev = join(env, owner, "dev@example.test", "developer")
    assert code_of(dev.call("GET", "/api/tokens?everyone=true")) == "forbidden"


def test_a_removed_member_is_told_so(env: Env, owner: Person) -> None:
    env.add_member("gone@example.test", "viewer")
    assert (
        owner.call("DELETE", f"/api/members/{user_id(env, 'gone@example.test')}").status_code == 200
    )
    assert code_of(env.sign_in("gone@example.test", PASSWORD)) == "removed"


def test_a_wrong_current_password_is_named(env: Env, owner: Person) -> None:
    reply = owner.call(
        "POST",
        "/api/account/password",
        {"current_password": "nope", "new_password": PASSWORD + "x"},
    )
    assert code_of(reply) == "wrong_password"


def test_the_owner_rules_are_named_by_the_rule_that_refused(env: Env, owner: Person) -> None:
    admin = join(env, owner, "admin@example.test", "admin")
    dev = join(env, owner, "dev@example.test", "developer")
    owner_id = user_id(env, OWNER)
    assert code_of(admin.call("DELETE", f"/api/members/{owner_id}")) == "owner_protected"
    assert code_of(owner.call("POST", "/api/members/leave", {"password": PASSWORD})) == (
        "owner_protected"
    )
    assert code_of(admin.call("POST", "/api/members/leave", {"password": "nope"})) == (
        "wrong_password"
    )
    assert (
        code_of(admin.call("PATCH", f"/api/members/{owner_id}", {"role": "viewer"}))
        == "owner_protected"
    )
    dev_id = user_id(env, "dev@example.test")
    refused = owner.call(
        "POST", "/api/members/transfer-ownership", {"user_id": dev_id, "password": PASSWORD}
    )
    assert refused.status_code == 409 and code_of(refused) == "not_an_admin"
    invited = admin.call("POST", "/api/invitations", {"emails": [dev.email], "role": "viewer"})
    assert invited.status_code == 409 and code_of(invited) == "already_member"
    assert code_of(admin.call("DELETE", "/api/members/99999")) == "not_found"
    assert code_of(admin.call("DELETE", "/api/invitations/99999")) == "not_found"


def test_the_token_limit_is_named(env: Env, owner: Person) -> None:
    for i in range(MAX_TOKENS):
        env.store.create_token(
            org_id=1,
            actor_user_id=user_id(env, OWNER),
            name=f"t{i}",
            token_hash=f"h{i}",
            now=env.clock(),
            source_ip=None,
            prefix=f"p{i}",
        )
    over = owner.call("POST", "/api/tokens", {"name": "one more"})
    assert over.status_code == 409 and code_of(over) == "limit"


def test_a_server_without_accounts_says_so_and_has_no_ingest_without_a_token(
    tmp_path: Path,
) -> None:
    client = TestClient(create_app(FileRunStore(tmp_path / "runs")), base_url="http://localhost")
    assert code_of(client.get("/api/members")) == "no_accounts"
    assert code_of(client.post("/api/auth/sign-in", json={})) == "no_accounts"
    off = client.post("/api/services/s/runs", content=b"{}")
    assert off.status_code == 403 and code_of(off) == "ingest_off"
    with_token = TestClient(
        create_app(FileRunStore(tmp_path / "runs"), ingest_token="t" * 40),
        base_url="http://localhost",
    )
    assert code_of(with_token.post("/api/services/s/runs", content=b"{}")) == "unauthenticated"


def test_the_accounts_ingest_off_state_has_its_code(tmp_path: Path) -> None:
    fresh = make_env(tmp_path)
    reply = fresh.client.post("/api/services/s/runs", content=b"{}")
    assert reply.status_code == 403 and code_of(reply) == "ingest_off"


def test_generic_errors_get_the_code_of_their_status(env: Env, owner: Person) -> None:
    assert code_of(owner.client.get("/api/no-such-route")) == "not_found"
    assert code_of(owner.client.get("/api/services/x/runs/nope")) == "not_found"
    wrong_method = owner.client.put("/api/services")
    assert wrong_method.status_code == 405 and code_of(wrong_method) == "error"
    assert code_of(owner.client.get("/api/services/x/runs?limit=abc")) == "validation"
    bad_body = owner.call("POST", "/api/tokens", {"name": ""})
    assert bad_body.status_code == 422 and code_of(bad_body) == "validation"
    huge = owner.client.post(
        "/api/auth/sign-in",
        content=b"x" * 70_000,
        headers={"x-csrf-token": owner.client.cookies.get("hermetic_csrf") or ""},
    )
    assert huge.status_code == 413 and code_of(huge) == "too_large"


def test_a_validation_failure_lists_where_and_what_never_the_input(env: Env, owner: Person) -> None:
    reply = owner.client.get("/api/services/x/runs?limit=secret-value")
    body = reply.json()
    assert reply.status_code == 422 and body["code"] == "validation"
    assert body["detail"] and all(set(problem) == {"loc", "msg"} for problem in body["detail"])
    assert "secret-value" not in reply.text


def test_an_unexpected_failure_is_a_500_with_the_generic_code(
    env: Env, owner: Person, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hermetic.history import sql_accounts

    def broken(*_: object, **__: object) -> None:
        raise SQLAlchemyError("quoted data")

    monkeypatch.setattr(sql_accounts, "_audit", broken)
    reply = owner.call("POST", "/api/tokens", {"name": "x"})
    assert reply.status_code == 500 and code_of(reply) == "error"
    assert "quoted data" not in reply.text


def test_every_error_response_the_openapi_document_declares_is_an_error_body() -> None:
    app = create_app(FileRunStore(Path("unused")), ingest_token="t" * 40)
    schema = app.openapi()
    errors = schema["components"]["schemas"]
    assert set(errors["ErrorBody"]["properties"]) == {"detail", "code"}
    assert errors["ErrorCode"]["enum"] == [code.value for code in ErrorCode]
    assert "HTTPValidationError" not in errors
    seen = 0
    for path, operations in schema["paths"].items():
        for method, operation in operations.items():
            for status, response in operation["responses"].items():
                if int(status) < 400 or status == "421":
                    continue
                seen += 1
                assert response["content"] == {
                    "application/json": {"schema": {"$ref": "#/components/schemas/ErrorBody"}}
                }, (method, path, status)
    assert seen > 20
