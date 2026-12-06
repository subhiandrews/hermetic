"""The permission seam: every /api route declares its access, and the declarations hold."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi import APIRouter, FastAPI
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.orm import Session

from hermetic.history import FileRunStore
from hermetic.history.accounts import Role, UserRecord
from hermetic.history.sql_models import MembershipRow
from hermetic.history.sql_store import make_engine
from hermetic.web import create_app
from hermetic.web.auth import Accounts, Permission, declare, require
from hermetic.web.auth.permissions import AUTHENTICATED, DASHBOARD_READ, INGEST, PUBLIC
from tests.accounts_support import PASSWORD, Env, make_env
from tests.factories import make_record

# Routes under /api that are not API routes of ours: the OpenAPI document is public.
NOT_ROUTES = {"/api/openapi.json"}


def undeclared(app: FastAPI) -> list[str]:
    """The routes under /api that have no permission declaration. An included router (which
    hides its routes from `app.routes`) is reported too: declare routes on the app itself."""
    missing = []
    for route in app.routes:
        path = getattr(route, "path", None)
        if path is None:
            missing.append(f"{type(route).__name__} (an included router: its routes are hidden)")
        elif path.startswith("/api") and path not in NOT_ROUTES:
            if not isinstance(route, APIRoute):
                missing.append(f"{path} (not an API route)")
            elif not any(isinstance(d.call, Permission) for d in route.dependant.dependencies):
                missing.extend(f"{method} {path}" for method in sorted(route.methods or ()))
    return missing


def test_every_route_under_api_declares_its_access(tmp_path: Path) -> None:
    app = create_app(FileRunStore(tmp_path))
    assert undeclared(app) == []
    routes = [r for r in app.routes if isinstance(r, APIRoute) and r.path.startswith("/api")]
    assert len(routes) >= 20  # the checker really looked at the routes


def test_the_check_fails_for_a_route_without_a_declaration(tmp_path: Path) -> None:
    app = create_app(FileRunStore(tmp_path))

    @app.get("/api/forgotten")
    def forgotten() -> dict[str, str]:
        return {}

    app.mount("/api/mounted", FastAPI())
    router = APIRouter()
    router.add_api_route("/api/hidden", forgotten)
    app.include_router(router)
    assert undeclared(app) == [
        "GET /api/forgotten",
        "/api/mounted (not an API route)",
        "_IncludedRouter (an included router: its routes are hidden)",
    ]


def test_the_documented_access_is_each_routes_declaration(tmp_path: Path) -> None:
    spec = create_app(FileRunStore(tmp_path)).openapi()
    access = {
        f"{method.upper()} {path}": operation["x-access"]
        for path, item in spec["paths"].items()
        for method, operation in item.items()
    }
    assert access["GET /api/services"] == "viewer"
    assert access["POST /api/services/{service}/runs"] == "api-token"
    assert access["POST /api/auth/sign-in"] == "public"
    assert access["GET /api/auth/session"] == "authenticated"
    assert spec["components"]["securitySchemes"]["SessionCookie"]["in"] == "cookie"
    assert spec["paths"]["/api/auth/sign-in"]["post"]["requestBody"]["content"]["application/json"][
        "schema"
    ] == {"$ref": "#/components/schemas/SignInRequest"}
    assert "SignInRequest" in spec["components"]["schemas"]


# --- the matrix: every role against every minimum role ---


def client_for(env: Env, email: str) -> TestClient:
    client = TestClient(env.app, base_url="http://localhost")
    client.get("/api/auth/status")
    reply = client.post(
        "/api/auth/sign-in",
        json={"email": email, "password": PASSWORD},
        headers={"x-csrf-token": client.cookies.get("hermetic_csrf") or ""},
    )
    assert reply.status_code == 200, reply.text
    return client


@pytest.fixture
def env(tmp_path: Path) -> Env:
    env = make_env(tmp_path)
    env.register_and_verify()
    env.runs.save(make_record("r1"))

    for role in Role:

        @env.app.get(f"/api/needs/{role.value}", **declare(require(role)))
        def needs() -> dict[str, str]:
            return {"ok": "yes"}

    @env.app.post("/api/needs/signed-in", **declare(AUTHENTICATED))
    def signed_in() -> dict[str, str]:
        return {"ok": "yes"}

    @env.app.get("/api/needs/nothing", **declare(PUBLIC))
    def nothing() -> dict[str, str]:
        return {"ok": "yes"}

    return env


@pytest.mark.parametrize("person", list(Role))
@pytest.mark.parametrize("needed", list(Role))
def test_a_role_passes_exactly_the_routes_at_or_below_it(
    env: Env, person: Role, needed: Role
) -> None:
    email = f"{person.value}@example.test"
    if person is Role.owner:
        email = "owner@example.test"
    else:
        env.add_member(email, person.value)
    client = client_for(env, email)
    reply = client.get(f"/api/needs/{needed.value}")
    assert reply.status_code == (200 if person.at_least(needed) else 403), reply.text
    if reply.status_code == 403:
        assert needed.value in reply.json()["detail"]


def test_a_route_that_needs_a_session_refuses_a_stranger_with_401(env: Env) -> None:
    stranger = TestClient(env.app, base_url="http://localhost")
    for role in Role:
        assert stranger.get(f"/api/needs/{role.value}").status_code == 401
    assert stranger.get("/api/needs/nothing").status_code == 200
    forged = TestClient(env.app, base_url="http://localhost", cookies={"hermetic_session": "x"})
    assert forged.get("/api/needs/viewer").status_code == 401


def test_a_role_change_takes_effect_on_the_next_request(env: Env) -> None:
    env.add_member("dev@example.test", "developer")
    client = client_for(env, "dev@example.test")
    assert client.get("/api/needs/developer").status_code == 200
    with Session(make_engine(env.location)) as session, session.begin():
        session.execute(
            update(MembershipRow).where(MembershipRow.role == "developer").values(role="viewer")
        )
    assert client.get("/api/needs/developer").status_code == 403
    assert client.get("/api/needs/viewer").status_code == 200


def test_the_role_routes_need_the_csrf_token_to_change_state(env: Env) -> None:
    client = client_for(env, "owner@example.test")
    assert client.post("/api/needs/signed-in").status_code == 403
    csrf = client.cookies.get("hermetic_csrf") or ""
    assert client.post("/api/needs/signed-in", headers={"x-csrf-token": csrf}).status_code == 200


# --- reads and ingest before and after the first account ---


def test_reads_are_open_in_setup_mode_and_need_a_session_afterwards(tmp_path: Path) -> None:
    env = make_env(tmp_path, ingest_token="t" * 40)
    env.runs.save(make_record("r1"))
    anonymous = TestClient(env.app, base_url="http://localhost")
    assert anonymous.get("/api/services").status_code == 200  # setup mode: as before
    assert anonymous.get("/api/services/default/runs/r1").status_code == 200
    env.register_and_verify()
    for path in (
        "/api/runs",
        "/api/services",
        "/api/services/default/runs",
        "/api/services/default/runs/r1",
        "/api/services/default/runs/r1/results",
        "/api/services/default/runs/r1/results/t",
        "/api/services/default/runs/r1/curls",
        "/api/services/default/runs/r1/coverage",
        "/api/services/default/runs/r1/canary",
    ):
        assert anonymous.get(path).status_code == 401, path
    signed = client_for(env, "owner@example.test")
    assert signed.get("/api/services").status_code == 200
    env.add_member("viewer@example.test", "viewer")
    assert client_for(env, "viewer@example.test").get("/api/runs").status_code == 200


def test_ingest_keeps_the_shared_token_after_accounts_exist(tmp_path: Path) -> None:
    token = "t" * 40
    env = make_env(tmp_path, ingest_token=token)
    env.register_and_verify()
    anonymous = TestClient(env.app, base_url="http://localhost")
    body = make_record("posted").model_dump_json()
    url = "/api/services/default/runs"
    # No cookie and no CSRF header: the bearer token is the credential, as before.
    ok = anonymous.post(url, content=body, headers={"authorization": f"Bearer {token}"})
    assert ok.status_code == 201
    assert (
        anonymous.post(url, content=body, headers={"authorization": "Bearer wrong"}).status_code
        == 401
    )
    # A person's cookie is not a credential for ingest.
    signed = client_for(env, "owner@example.test")
    csrf = {"x-csrf-token": signed.cookies.get("hermetic_csrf") or ""}
    assert signed.post(url, content=body, headers=csrf).status_code == 401
    env.runs.get("default", "posted")  # it was stored


# --- an install that has no accounts behaves exactly as before ---


def test_a_server_without_accounts_behaves_as_it_did_before_they_existed(tmp_path: Path) -> None:
    store = FileRunStore(tmp_path)
    store.save(make_record("r1"))
    client = TestClient(create_app(store, ingest_token="t" * 40), base_url="http://localhost")
    assert client.get("/api/services").status_code == 200
    assert client.get("/api/runs").json()[0]["run_id"] == "r1"
    posted = client.post(
        "/api/services/default/runs",
        content=make_record("r2").model_dump_json(),
        headers={"authorization": "Bearer " + "t" * 40},
    )
    assert posted.status_code == 201
    assert client.get("/api/auth/status").json() == {
        "accounts": False,
        "setup": False,
        "registration_open": False,
        "email": False,
        "signed_in": False,
    }
    assert "set-cookie" not in client.get("/api/auth/status").headers
    for method, path in (
        ("POST", "/api/auth/sign-in"),
        ("POST", "/api/auth/register"),
        ("POST", "/api/auth/sign-out"),
        ("POST", "/api/auth/verify-email"),
        ("POST", "/api/auth/resend-verification"),
        ("POST", "/api/auth/password-reset"),
        ("POST", "/api/auth/password-reset/confirm"),
        ("GET", "/api/auth/session"),
        ("POST", "/api/account/password"),
    ):
        reply = client.request(method, path, json={})
        assert reply.status_code == 404, path
        assert "database history" in reply.json()["detail"]


# --- the provider seam ---


class FixedProvider:
    """A stand-in for single sign-on: it trusts a header-less shared phrase and nothing else."""

    name = "test-sso"

    def __init__(self, accounts: Accounts) -> None:
        self._accounts = accounts

    async def authenticate(self, credentials: Mapping[str, str]) -> UserRecord | None:
        if credentials["password"] != "open sesame please":
            return None
        return self._accounts.store.user_by_email(credentials["email"])


def test_another_provider_signs_people_in_and_the_permission_code_does_not_change(
    env: Env,
) -> None:
    env.add_member("sso@example.test", "admin")
    env.accounts.provider = FixedProvider(env.accounts)
    client = TestClient(env.app, base_url="http://localhost")
    client.get("/api/auth/status")
    headers = {"x-csrf-token": client.cookies.get("hermetic_csrf") or ""}
    signed = client.post(
        "/api/auth/sign-in",
        json={"email": "sso@example.test", "password": "open sesame please"},
        headers=headers,
    )
    assert signed.status_code == 200 and signed.json()["role"] == "admin"
    assert client.get("/api/needs/admin").status_code == 200
    assert client.get("/api/needs/owner").status_code == 403
    rejected: Any = client.post(
        "/api/auth/sign-in",
        json={"email": "sso@example.test", "password": PASSWORD},
        headers={"x-csrf-token": client.cookies.get("hermetic_csrf") or ""},  # rotated at sign-in
    )
    assert rejected.status_code == 401
    assert DASHBOARD_READ.label == "viewer" and INGEST.label == "api-token"


def test_the_openapi_document_is_built_once_and_served_again(env: Env) -> None:
    first = env.app.openapi()
    assert env.app.openapi() is first
    assert env.client.get("/api/openapi.json").json()["info"]["title"].startswith("Hermetic")


# --- the matrix for the members and invitations routes: every role against every route ---

# (method, path, body, the least role that is not refused for its role).
MEMBER_ROUTES: list[tuple[str, str, Any, Role | None]] = [
    ("GET", "/api/members", None, Role.admin),
    ("PATCH", "/api/members/999999", {"role": "viewer"}, Role.admin),
    ("DELETE", "/api/members/999999", None, Role.admin),
    ("POST", "/api/members/leave", {"password": PASSWORD}, Role.viewer),  # any signed-in member
    (
        "POST",
        "/api/members/transfer-ownership",
        {"user_id": 999999, "password": PASSWORD},
        Role.owner,
    ),
    ("POST", "/api/invitations", {"emails": ["nobody@example.test"]}, Role.admin),
    ("POST", "/api/invitations/999999/resend", None, Role.admin),
    ("DELETE", "/api/invitations/999999", None, Role.admin),
    ("POST", "/api/invitations/preview", {"token": "nope"}, None),  # public
    (
        "POST",
        "/api/invitations/accept",
        {"token": "nope", "name": "N", "password": PASSWORD},
        None,
    ),
]


def test_the_matrix_lists_every_members_and_invitations_route(env: Env) -> None:
    declared = {
        (method, route.path)
        for route in env.app.routes
        if isinstance(route, APIRoute)
        and route.path.startswith(("/api/members", "/api/invitations"))
        for method in route.methods or ()
        if method not in {"HEAD", "OPTIONS"}
    }
    listed = {
        (method, path.replace("999999", "{user_id}" if "members" in path else "{invitation_id}"))
        for method, path, _, _ in MEMBER_ROUTES
    }
    assert declared == listed


@pytest.mark.parametrize("person", list(Role))
@pytest.mark.parametrize("route", MEMBER_ROUTES, ids=lambda r: f"{r[0]} {r[1]}")
def test_each_role_gets_403_below_the_least_role_of_a_members_route_and_never_above(
    env: Env, person: Role, route: tuple[str, str, Any, Role | None]
) -> None:
    method, path, body, least = route
    email = f"{person.value}@example.test"
    if person is Role.owner:
        email = "owner@example.test"
    else:
        env.add_member(email, person.value)
    client = client_for(env, email)
    headers = {"x-csrf-token": client.cookies.get("hermetic_csrf") or ""}
    reply = client.request(method, path, json=body, headers=headers)
    if least is not None and not person.at_least(least):
        assert reply.status_code == 403, reply.text
        assert least.value in reply.json()["detail"]
    else:  # past the permission check: whatever the route says, it is not a role refusal
        assert reply.status_code != 401, reply.text
        assert "role or higher" not in reply.text


@pytest.mark.parametrize("route", MEMBER_ROUTES, ids=lambda r: f"{r[0]} {r[1]}")
def test_a_stranger_gets_401_from_every_members_route_that_is_not_public(
    env: Env, route: tuple[str, str, Any, Role | None]
) -> None:
    method, path, body, least = route
    stranger = TestClient(env.app, base_url="http://localhost")
    stranger.get("/api/auth/status")
    headers = {"x-csrf-token": stranger.cookies.get("hermetic_csrf") or ""}
    reply = stranger.request(method, path, json=body, headers=headers)
    assert reply.status_code == (401 if least else 400), reply.text


def test_the_documented_access_of_the_members_routes(env: Env) -> None:
    spec = env.app.openapi()["paths"]
    assert spec["/api/members"]["get"]["x-access"] == "admin"
    assert spec["/api/members/transfer-ownership"]["post"]["x-access"] == "owner"
    assert spec["/api/members/leave"]["post"]["x-access"] == "authenticated"
    assert spec["/api/invitations/accept"]["post"]["x-access"] == "public"
    assert spec["/api/invitations/preview"]["post"]["x-access"] == "public"
    assert spec["/api/invitations/{invitation_id}"]["delete"]["x-access"] == "admin"


# --- the matrix for the token, legacy-token and audit routes: every role against every route ---

TOKEN_ROUTES: list[tuple[str, str, Any, Role]] = [
    ("POST", "/api/tokens", {"name": "matrix"}, Role.developer),
    ("GET", "/api/tokens", None, Role.developer),
    ("DELETE", "/api/tokens/999999", None, Role.developer),
    ("GET", "/api/settings/legacy-token", None, Role.admin),
    ("PUT", "/api/settings/legacy-token", {"enabled": True}, Role.owner),
    ("GET", "/api/audit", None, Role.admin),
    ("GET", "/api/audit/export", None, Role.admin),
]


def test_the_matrix_lists_every_token_and_audit_route(env: Env) -> None:
    declared = {
        (method, route.path)
        for route in env.app.routes
        if isinstance(route, APIRoute)
        and route.path.startswith(("/api/tokens", "/api/settings", "/api/audit"))
        for method in route.methods or ()
        if method not in {"HEAD", "OPTIONS"}
    }
    listed = {(method, path.replace("999999", "{token_id}")) for method, path, _, _ in TOKEN_ROUTES}
    assert declared == listed


@pytest.mark.parametrize("person", list(Role))
@pytest.mark.parametrize("route", TOKEN_ROUTES, ids=lambda r: f"{r[0]} {r[1]}")
def test_each_role_gets_403_below_the_least_role_of_a_token_or_audit_route_and_never_above(
    env: Env, person: Role, route: tuple[str, str, Any, Role]
) -> None:
    method, path, body, least = route
    email = "owner@example.test" if person is Role.owner else f"{person.value}@example.test"
    if person is not Role.owner:
        env.add_member(email, person.value)
    client = client_for(env, email)
    headers = {"x-csrf-token": client.cookies.get("hermetic_csrf") or ""}
    reply = client.request(method, path, json=body, headers=headers)
    if not person.at_least(least):
        assert reply.status_code == 403, reply.text
        assert least.value in reply.json()["detail"]
    else:
        assert reply.status_code not in (401, 403), reply.text


@pytest.mark.parametrize("route", TOKEN_ROUTES, ids=lambda r: f"{r[0]} {r[1]}")
def test_a_stranger_gets_401_from_every_token_and_audit_route(
    env: Env, route: tuple[str, str, Any, Role]
) -> None:
    method, path, body, _ = route
    stranger = TestClient(env.app, base_url="http://localhost")
    stranger.get("/api/auth/status")
    headers = {"x-csrf-token": stranger.cookies.get("hermetic_csrf") or ""}
    assert stranger.request(method, path, json=body, headers=headers).status_code == 401


def test_the_documented_access_of_the_token_and_audit_routes(env: Env) -> None:
    spec = env.app.openapi()["paths"]
    assert spec["/api/tokens"]["post"]["x-access"] == "developer"
    assert spec["/api/tokens/{token_id}"]["delete"]["x-access"] == "developer"
    assert spec["/api/settings/legacy-token"]["get"]["x-access"] == "admin"
    assert spec["/api/settings/legacy-token"]["put"]["x-access"] == "owner"
    assert spec["/api/audit"]["get"]["x-access"] == "admin"
    assert spec["/api/audit/export"]["get"]["x-access"] == "admin"
