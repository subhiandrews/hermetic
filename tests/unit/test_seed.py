"""Seeding the access file from the spec's OAuth2 scopes and the scopes each login was granted."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.execute.auth import Auth, Login, _granted_from, resolve_auth
from hermetic.generate.access import (
    ACCESS_NAME,
    MAX_ALLOWED,
    AccessError,
    AccessFile,
    load_access,
    save_access,
)
from hermetic.generate.author import IdentityAccess
from hermetic.generate.seed import seed_access
from hermetic.history import AuthUse
from hermetic.ingest import ingest
from tests.conftest import ADMIN_USER, GOOD_PASSWORD, GOOD_USER, SCOPED_PATH
from tests.fakes import FakeAuthor

runner = CliRunner()
ENV = {"U": GOOD_USER, "A": ADMIN_USER, "P": GOOD_PASSWORD}
Security = list[dict[str, list[str]]]


def spec_file(tmp_path: Path, operations: dict[str, Security]) -> Path:
    """A spec with two OAuth2 schemes, `oauth` and `other`, and an apiKey one, `key`."""
    paths: dict[str, Any] = {}
    for name, security in operations.items():
        operation: dict[str, Any] = {
            "operationId": name,
            "responses": {"200": {"description": "ok"}},
        }
        if security:
            operation["security"] = security
        paths[f"/{name}"] = {"get": operation}
    password = {"tokenUrl": SCOPED_PATH, "scopes": {"read": "read", "write": "write"}}
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "T", "version": "1"},
        "paths": paths,
        "components": {
            "securitySchemes": {
                "oauth": {"type": "oauth2", "flows": {"password": password}},
                "other": {
                    "type": "oauth2",
                    "flows": {"clientCredentials": {"tokenUrl": "/other", "scopes": {"x": "x"}}},
                },
                "key": {"type": "apiKey", "name": "X-Key", "in": "header"},
            }
        },
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return path


def logged_in(scopes: frozenset[str] | None, scheme: str = "oauth") -> Auth:
    login = Login("http://x/token", {}, None, 1.0, frozenset())
    login.granted = scopes
    use = AuthUse(scheme="oauth2-password", variables=["U", "P"], name=scheme)
    return Auth({}, {}, frozenset(), (use,), login)


def run_of(default: Auth, **others: Auth) -> Auth:
    return Auth(
        default.headers, default.params, default.secrets, default.uses, default.login, others
    )


def access_of(operations: dict[str, dict[str, Any]]) -> AccessFile:
    return AccessFile.model_validate({"version": 1, "operations": operations})


def scopes(*names: str) -> frozenset[str]:
    return frozenset(names)


# --- what a login was granted ------------------------------------------------------------------


def reply(**fields: object) -> bytes:
    return json.dumps({"access_token": "tok-1234-abcd", "token_type": "Bearer", **fields}).encode()


@pytest.mark.parametrize(
    ("body", "requested", "granted"),
    [
        (reply(scope="read write"), None, {"read", "write"}),
        (reply(scope="read"), "read write", {"read"}),  # what the server says wins
        (reply(scope="read admin"), "read", None),  # more than was asked for: not trusted
        (reply(), "read write", {"read", "write"}),  # left out: the same as asked (RFC 6749 5.1)
        (reply(), None, None),  # nobody said
        (reply(scope=""), "read", None),
        (reply(scope=5), "read", None),
        (reply(scope="read <b>"), None, None),
        (reply(scope=["read"]), None, None),
    ],
)
def test_the_scopes_a_login_was_granted_are_what_the_reply_says_else_what_it_asked(
    body: bytes, requested: str | None, granted: set[str] | None
) -> None:
    assert _granted_from(body, requested) == (None if granted is None else frozenset(granted))


def test_a_real_login_keeps_the_scopes_of_its_reply(server: str, tmp_path: Path) -> None:
    model = ingest(spec_file(tmp_path, {"a": [{"oauth": []}]}))
    user = resolve_auth(
        ["oauth2-password=U:P"], no_auth=False, model=model, environ=ENV, target=server
    )
    assert user is not None and user.known_scopes() == scopes("read")
    admin = resolve_auth(
        ["oauth2-password=A:P"], no_auth=False, model=model, environ=ENV, target=server
    )
    assert admin is not None and admin.known_scopes() == scopes("read", "write")


def test_only_a_login_alone_can_say_which_scopes_it_holds() -> None:
    fixed = Auth({"Authorization": "Bearer x"}, {}, frozenset(), ())
    assert fixed.known_scopes() is None
    plain = logged_in(scopes("read"))
    assert plain.known_scopes() == scopes("read")
    beside = Auth({"X-Key": "k"}, {}, frozenset(), plain.uses, plain.login)
    assert beside.known_scopes() is None  # a fixed credential beside it may carry more
    queried = Auth({}, {"k": "v"}, frozenset(), plain.uses, plain.login)
    assert queried.known_scopes() is None


# --- deciding who may call what ----------------------------------------------------------------


def test_an_operation_needing_a_scope_only_some_identities_hold_is_seeded(tmp_path: Path) -> None:
    model = ingest(
        spec_file(
            tmp_path,
            {
                "writeThing": [{"oauth": ["write"]}],
                "readThing": [{"oauth": ["read"]}],
                "openThing": [],
                "anyToken": [{"oauth": []}],
            },
        )
    )
    auth = run_of(logged_in(scopes("read")), admin=logged_in(scopes("read", "write")))
    seeded = seed_access(model, auth, AccessFile())
    assert {k: (v.allow, v.origin) for k, v in seeded.access.operations.items()} == {
        "writeThing": (["admin"], "found")
    }  # everyone may read, and the other two name no scope: nothing is refused for them
    assert (seeded.seeded, seeded.undecided, seeded.reason) == (1, 0, None)


def test_default_is_allowed_by_name_when_it_holds_the_scope(tmp_path: Path) -> None:
    model = ingest(spec_file(tmp_path, {"writeThing": [{"oauth": ["write"]}]}))
    auth = run_of(logged_in(scopes("write")), user=logged_in(scopes("read")))
    allowed = seed_access(model, auth, AccessFile()).access.operations["writeThing"].allow
    assert allowed == ["default"]


def test_any_one_alternative_is_enough(tmp_path: Path) -> None:
    model = ingest(spec_file(tmp_path, {"op": [{"oauth": ["write"]}, {"oauth": ["root"]}]}))
    auth = run_of(logged_in(scopes("read")), boss=logged_in(scopes("root")))
    assert seed_access(model, auth, AccessFile()).access.operations["op"].allow == ["boss"]


@pytest.mark.parametrize(
    "security",
    [
        [{"oauth": ["write"], "key": []}],  # two schemes at once: one token cannot meet both
        [{"other": ["x"], "oauth": []}],  # the same, both OAuth2
        [{"oauth": ["write"]}, {"key": []}],  # an alternative a login cannot judge
        [{"oauth": ["write"]}, {}],  # an alternative that asks for nothing
    ],
)
def test_what_a_login_cannot_judge_is_left_undecided(tmp_path: Path, security: Security) -> None:
    model = ingest(spec_file(tmp_path, {"op": security}))
    auth = run_of(logged_in(scopes("read")), admin=logged_in(scopes("write")))
    seeded = seed_access(model, auth, AccessFile())
    assert seeded.access.operations == {}
    assert (seeded.seeded, seeded.undecided) == (0, 1)


def test_a_scheme_the_identities_did_not_log_in_with_is_left_undecided(tmp_path: Path) -> None:
    model = ingest(spec_file(tmp_path, {"op": [{"other": ["x"]}]}))
    auth = run_of(logged_in(scopes("read")), admin=logged_in(scopes("write")))
    assert seed_access(model, auth, AccessFile()).undecided == 1


def test_an_operation_more_identities_may_call_than_an_entry_can_list_is_left_undecided(
    tmp_path: Path,
) -> None:
    model = ingest(spec_file(tmp_path, {"op": [{"oauth": ["write"]}]}))
    holders = {f"user{i}": logged_in(scopes("write")) for i in range(MAX_ALLOWED)}
    auth = run_of(logged_in(scopes("read")), **holders)  # 64 may call it, the default may not
    assert seed_access(model, auth, AccessFile()).access.operations["op"].allow == list(holders)
    holders["one-more"] = logged_in(scopes("write"))
    seeded = seed_access(model, run_of(logged_in(scopes("read")), **holders), AccessFile())
    assert seeded.access.operations == {} and seeded.undecided == 1


def test_an_operation_nobody_in_the_run_may_call_is_left_undecided(tmp_path: Path) -> None:
    model = ingest(spec_file(tmp_path, {"op": [{"oauth": ["root"]}]}))
    auth = run_of(logged_in(scopes("read")), admin=logged_in(scopes("write")))
    seeded = seed_access(model, auth, AccessFile())
    assert seeded.access.operations == {} and seeded.undecided == 1


@pytest.mark.parametrize(
    ("auth", "why"),
    [
        (None, "no identity besides the default"),
        (logged_in(scopes("read")), "no identity besides the default"),
        (
            run_of(logged_in(scopes("read")), admin=Auth({"X": "y"}, {}, frozenset(), ())),
            "identity admin are not known",
        ),
        (run_of(logged_in(None), admin=logged_in(scopes("read"))), "identity default are not"),
        (
            run_of(Auth({}, {}, frozenset(), ()), admin=logged_in(scopes("read"))),
            "identity default are not",
        ),
    ],
)
def test_nothing_is_seeded_unless_every_identity_logs_in_with_known_scopes(
    tmp_path: Path, auth: Auth | None, why: str
) -> None:
    model = ingest(spec_file(tmp_path, {"op": [{"oauth": ["write"]}]}))
    kept = access_of({"other": {"allow": ["admin"], "origin": "found"}, "mine": {"allow": []}})
    seeded = seed_access(model, auth, kept)
    assert why in (seeded.reason or "")
    assert set(seeded.access.operations) == {"mine"}  # a stale `found` entry is dropped
    assert seeded.dropped == 1


def test_what_was_written_by_hand_is_never_changed_and_found_entries_are_replaced(
    tmp_path: Path,
) -> None:
    model = ingest(spec_file(tmp_path, {"a": [{"oauth": ["write"]}], "b": [{"oauth": ["write"]}]}))
    auth = run_of(logged_in(scopes("read")), admin=logged_in(scopes("write")))
    before = access_of(
        {"a": {"allow": ["default"]}, "b": {"allow": ["default"], "origin": "found"}}
    )
    after = seed_access(model, auth, before).access
    assert after.operations["a"] == before.operations["a"]  # manual
    assert after.operations["b"].allow == ["admin"] and after.operations["b"].origin == "found"


def test_an_operation_with_an_entry_written_by_hand_is_not_counted_as_left_undecided(
    tmp_path: Path,
) -> None:
    model = ingest(spec_file(tmp_path, {"a": [{"oauth": ["root"]}]}))  # nobody holds `root`
    auth = run_of(logged_in(scopes("read")), admin=logged_in(scopes("write")))
    assert seed_access(model, auth, AccessFile()).undecided == 1
    seeded = seed_access(model, auth, access_of({"a": {"allow": []}}))
    assert seeded.undecided == 0 and seeded.access.operations["a"].allow == []


# --- writing the file --------------------------------------------------------------------------


def test_the_access_file_is_written_sorted_and_reads_back(tmp_path: Path) -> None:
    path = tmp_path / "s" / ACCESS_NAME
    access = access_of({"b": {"allow": ["x"], "origin": "found"}, "a": {"allow": []}})
    save_access(path, access)
    text = path.read_text()
    assert text.index('"a"') < text.index('"b"') and text.endswith("}\n")
    assert load_access(path) == access
    assert [p.name for p in path.parent.iterdir()] == ["access.json"]  # no temporary file left
    assert path.stat().st_mode & 0o777 == 0o644  # committed and shared, not mkstemp's 0600


def test_a_failed_write_leaves_the_old_file_and_no_temporary_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / ACCESS_NAME
    save_access(path, access_of({"a": {"allow": []}}))
    old = path.read_text()

    def boom(*_: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError, match="disk full"):
        save_access(path, access_of({"b": {"allow": []}}))
    assert path.read_text() == old and [p.name for p in path.parent.iterdir()] == ["access.json"]


def test_the_access_file_is_not_written_through_a_link_or_past_its_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "linked"
    link.symlink_to(real)
    with pytest.raises(AccessError, match="symlink"):
        save_access(link / "access.json", AccessFile())
    monkeypatch.setattr("hermetic.generate.access.MAX_ACCESS_BYTES", 5)
    with pytest.raises(AccessError, match="larger than"):
        save_access(tmp_path / "big" / "access.json", access_of({"a": {"allow": []}}))
    assert not (tmp_path / "big").exists()


# --- through the command ----------------------------------------------------------------------


def use_fake_author(monkeypatch: pytest.MonkeyPatch, author: FakeAuthor) -> None:
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: author)


def run_args(server: str, tmp_path: Path, spec: Path, *extra: str) -> list[str]:
    return [
        "run", str(tmp_path / "suite"), "--target", server, "--service", "svc", "--spec", str(spec),
        "--auth", "oauth2-password=U:P", "--identity", "admin=oauth2-password=A:P",
        "--generate", "--no-security", "--history-dir", str(tmp_path / "h"), *extra,
    ]  # fmt: skip


def test_run_seeds_the_access_file_and_tells_the_author(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    author = FakeAuthor()
    use_fake_author(monkeypatch, author)
    spec = spec_file(tmp_path, {"writeThing": [{"oauth": ["write"]}], "readThing": [{"oauth": []}]})
    result = runner.invoke(app, run_args(server, tmp_path, spec, "--seed-access"), env=ENV)
    assert result.exit_code == 0, result.output
    assert "access file: 1 operation(s) seeded from scopes, 0 with scopes left" in result.output
    written = json.loads((tmp_path / "suite" / ACCESS_NAME).read_text())
    assert written == {
        "version": 1,
        "operations": {"writeThing": {"allow": ["admin"], "origin": "found"}},
    }
    by_id = {r.operation.operation_id: r.identities for r in author.requests}
    assert by_id["writeThing"] == IdentityAccess(names=("admin",), allowed=("admin",))
    assert by_id["readThing"] == IdentityAccess(names=("admin",), allowed=None)


def test_run_without_the_option_never_writes_the_access_file(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_fake_author(monkeypatch, FakeAuthor())
    spec = spec_file(tmp_path, {"writeThing": [{"oauth": ["write"]}]})
    result = runner.invoke(app, run_args(server, tmp_path, spec), env=ENV)
    assert result.exit_code == 0, result.output
    assert not (tmp_path / "suite" / ACCESS_NAME).exists()


def test_run_says_why_nothing_was_seeded_and_changes_nothing(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_fake_author(monkeypatch, FakeAuthor())
    spec = spec_file(tmp_path, {"writeThing": [{"oauth": ["write"]}]})
    args = run_args(server, tmp_path, spec, "--seed-access")
    args[args.index("admin=oauth2-password=A:P")] = "admin=bearer=TOKEN"
    result = runner.invoke(app, args, env={**ENV, "TOKEN": "fixed-token-1"})
    assert result.exit_code == 0, result.output
    assert "nothing seeded, the scopes of identity admin are not known" in result.output
    assert not (tmp_path / "suite" / ACCESS_NAME).exists()  # nothing to write: no file made


def test_run_reports_the_found_entries_it_removes_when_it_can_decide_nothing(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_fake_author(monkeypatch, FakeAuthor())
    spec = spec_file(tmp_path, {"writeThing": [{"oauth": ["write"]}]})
    path = tmp_path / "suite" / ACCESS_NAME
    save_access(path, access_of({"writeThing": {"allow": ["admin"], "origin": "found"}}))
    args = run_args(server, tmp_path, spec, "--seed-access")
    args[args.index("admin=oauth2-password=A:P")] = "admin=bearer=TOKEN"
    result = runner.invoke(app, args, env={**ENV, "TOKEN": "fixed-token-1"})
    assert result.exit_code == 0, result.output
    assert "1 earlier `found` entry(ies) removed" in result.output
    assert load_access(path).operations == {}


def test_run_does_not_rewrite_an_access_file_that_seeding_leaves_as_it_is(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    use_fake_author(monkeypatch, FakeAuthor())
    spec = spec_file(tmp_path, {"writeThing": [{"oauth": ["write"]}]})
    path = tmp_path / "suite" / ACCESS_NAME
    path.parent.mkdir(parents=True)
    text = '{"version":1,"operations":{"writeThing":{"allow":["admin"],"origin":"found"}}}'
    path.write_text(text)
    result = runner.invoke(app, run_args(server, tmp_path, spec, "--seed-access"), env=ENV)
    assert result.exit_code == 0, result.output
    assert path.read_text() == text  # the same entries: the file was not touched


@pytest.mark.parametrize(
    "args",
    [
        ["run", "--target", "http://x", "--seed-access"],
        ["run", "--target", "http://x", "--seed-access", "--generate", "--spec", "s.json"],
    ],
)
def test_seed_access_needs_generate_and_an_identity(args: list[str]) -> None:
    result = runner.invoke(app, args)
    assert result.exit_code == 2
    assert "--seed-access needs --generate and --identity" in result.output
