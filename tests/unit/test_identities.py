"""Acting as several named identities: `--identity` and the `hermetic_as` fixture."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.execute import execute_suite
from hermetic.execute.auth import Auth, AuthError, Login, parse_identities, resolve_auth
from hermetic.execute.identities import check_identities, literal_identities
from hermetic.history import AuthUse, Exchange, FileRunStore, TestResult
from hermetic.ingest import ingest
from hermetic.report.html_sink import render_html
from tests.conftest import TOKEN_CALLS
from tests.factories import make_record
from tests.unit.test_auth_notice import result as notice_result
from tests.unit.test_login import ENV, FIRST, password, write_spec

runner = CliRunner()
TOKENS = {
    "D_TOKEN": "default-token-1",
    "ADMIN_TOKEN": "admin-token-1",
    "USER_TOKEN": "user-token-22",
}
ENVX = {**ENV, **TOKENS, "KEY": "key-value-1"}
WHO = "def test_{name}(hermetic_client, hermetic_as):\n{body}\n"


def resolved(
    values: list[str], identities: list[str], *, environ: dict[str, str] | None = None
) -> Auth:
    auth = resolve_auth(
        values,
        no_auth=False,
        model=None,
        environ=ENVX if environ is None else environ,
        identities=identities,
    )
    assert auth is not None
    return auth


def write_suite(tmp_path: Path, body: str, name: str = "test_who.py") -> Path:
    suite = tmp_path / "suite"
    suite.mkdir(parents=True, exist_ok=True)
    (suite / name).write_text(WHO.format(name="who", body=body))
    return suite


# --- the option ---------------------------------------------------------------------------------


def test_identities_are_named_and_a_name_given_twice_adds_to_it() -> None:
    assert parse_identities(
        ["admin=bearer=ADMIN_TOKEN", "user=bearer=USER_TOKEN", "admin=header:X-Custom-Key=KEY"]
    ) == {
        "admin": ["bearer=ADMIN_TOKEN", "header:X-Custom-Key=KEY"],
        "user": ["bearer=USER_TOKEN"],
    }
    assert parse_identities([]) == {}


@pytest.mark.parametrize(
    "value",
    [
        "admin",
        "admin=",
        "=bearer=ADMIN_TOKEN",
        "Admin=bearer=ADMIN_TOKEN",
        "1admin=bearer=ADMIN_TOKEN",
        "ad min=bearer=ADMIN_TOKEN",
        "a" * 33 + "=bearer=ADMIN_TOKEN",
        "default=bearer=ADMIN_TOKEN",
    ],
)
def test_an_identity_must_be_a_name_and_a_credential(value: str) -> None:
    with pytest.raises(AuthError, match="--identity expects NAME="):
        parse_identities([value])


def test_each_identity_has_its_own_credentials_and_none_is_mixed_up() -> None:
    auth = resolved(
        ["bearer=D_TOKEN"],
        ["admin=bearer=ADMIN_TOKEN", "user=bearer=USER_TOKEN", "admin=header:X-Custom-Key=KEY"],
    )
    assert auth.request_headers() == {"Authorization": "Bearer default-token-1"}
    assert auth.identities["admin"].request_headers() == {
        "Authorization": "Bearer admin-token-1",
        "X-Custom-Key": "key-value-1",
    }
    assert auth.identities["user"].request_headers() == {"Authorization": "Bearer user-token-22"}
    assert set(TOKENS.values()) | {"key-value-1"} <= auth.all_secrets()
    assert not auth.is_empty()


def test_the_record_keeps_every_credential_by_variable_name_with_its_identity() -> None:
    auth = resolved(["bearer=D_TOKEN"], ["admin=bearer=ADMIN_TOKEN", "user=bearer=USER_TOKEN"])
    assert auth.recorded_uses() == [
        AuthUse(scheme="bearer", variables=["D_TOKEN"]),
        AuthUse(scheme="bearer", variables=["ADMIN_TOKEN"], identity="admin"),
        AuthUse(scheme="bearer", variables=["USER_TOKEN"], identity="user"),
    ]


def test_a_bad_credential_of_an_identity_names_the_identity() -> None:
    with pytest.raises(AuthError, match="identity admin: environment variable NOPE is not set"):
        resolved(["bearer=D_TOKEN"], ["admin=bearer=NOPE"])
    with pytest.raises(AuthError, match="identity admin: --auth names no variable after its ="):
        resolved(["bearer=D_TOKEN"], ["admin=nonsense"])


def test_identities_cannot_go_with_no_auth() -> None:
    with pytest.raises(AuthError, match="--identity and --no-auth cannot be used together"):
        resolve_auth([], no_auth=True, model=None, environ=ENVX, identities=["a=bearer=D_TOKEN"])


def test_identities_alone_are_enough_unless_the_spec_protects_something(tmp_path: Path) -> None:
    auth = resolved([], ["admin=bearer=ADMIN_TOKEN"])
    assert auth.request_headers() == {} and set(auth.identities) == {"admin"}
    model = ingest(write_spec(tmp_path, {"pw": password()}))
    with pytest.raises(AuthError, match="--auth gave the default identity no credential"):
        resolve_auth(
            [], no_auth=False, model=model, environ=ENVX, identities=["admin=bearer=ADMIN_TOKEN"]
        )
    with pytest.raises(AuthError, match="no credential was given"):
        resolve_auth([], no_auth=False, model=model, environ=ENVX)


def test_scope_needs_a_login_somewhere_and_then_applies_to_each(
    server: str, tmp_path: Path
) -> None:
    with pytest.raises(AuthError, match="--scope needs an --auth oauth2"):
        resolve_auth(
            ["bearer=D_TOKEN"],
            no_auth=False,
            model=None,
            environ=ENVX,
            scopes=["read"],
            identities=["admin=bearer=ADMIN_TOKEN"],
        )
    model = ingest(write_spec(tmp_path, {"pw": password()}))
    auth = resolve_auth(
        ["bearer=D_TOKEN"],
        no_auth=False,
        model=model,
        environ=ENVX,
        target=server,
        scopes=["read"],
        identities=["admin=oauth2-password=A_USER:A_PASS"],
    )
    assert auth is not None and TOKEN_CALLS[0]["form"]["scope"] == "read"


# --- logging in as an identity ------------------------------------------------------------------


def test_an_identity_logs_in_on_its_own_before_any_test(server: str, tmp_path: Path) -> None:
    model = ingest(write_spec(tmp_path, {"pw": password()}))
    auth = resolve_auth(
        ["bearer=D_TOKEN"],
        no_auth=False,
        model=model,
        environ=ENVX,
        target=server,
        timeout=5.0,
        identities=["admin=oauth2-password=A_USER:A_PASS", "user=bearer=USER_TOKEN"],
    )
    assert auth is not None
    assert auth.identities["admin"].request_headers() == {"Authorization": f"Bearer {FIRST}"}
    assert auth.request_headers() == {"Authorization": "Bearer default-token-1"}
    assert [use.identity for use in auth.recorded_uses()] == [None, "admin", "user"]
    assert FIRST in auth.all_secrets()  # the login's token is hidden like the rest


def test_a_refused_login_of_an_identity_stops_the_run_and_names_it(
    server: str, tmp_path: Path
) -> None:
    model = ingest(write_spec(tmp_path, {"pw": password()}))
    with pytest.raises(AuthError) as caught:
        resolve_auth(
            ["bearer=D_TOKEN"],
            no_auth=False,
            model=model,
            environ={**ENVX, "A_PASS": "not-the-password"},
            target=server,
            timeout=5.0,
            identities=["admin=oauth2-password=A_USER:A_PASS"],
        )
    assert str(caught.value) == (
        "identity admin: the login was refused with status 400 (invalid_grant)"
    )


def test_a_refused_login_of_the_default_identity_names_it_when_there_are_others(
    server: str, tmp_path: Path
) -> None:
    model = ingest(write_spec(tmp_path, {"pw": password()}))
    wrong = {**ENVX, "A_PASS": "not-the-password"}
    with pytest.raises(AuthError) as caught:
        resolve_auth(
            ["oauth2-password=A_USER:A_PASS"],
            no_auth=False,
            model=model,
            environ=wrong,
            target=server,
            timeout=5.0,
            identities=["user=bearer=USER_TOKEN"],
        )
    assert str(caught.value) == (
        "identity default: the login was refused with status 400 (invalid_grant)"
    )
    with pytest.raises(AuthError) as alone:  # a run with one identity needs no name
        resolve_auth(
            ["oauth2-password=A_USER:A_PASS"],
            no_auth=False,
            model=model,
            environ=wrong,
            target=server,
            timeout=5.0,
        )
    assert str(alone.value) == "the login was refused with status 400 (invalid_grant)"


# --- finding the names a suite uses -------------------------------------------------------------


def test_the_names_a_suite_passes_to_the_fixture_are_found_without_running_it(
    tmp_path: Path,
) -> None:
    suite = tmp_path / "suite"
    (suite / "deep").mkdir(parents=True)
    (suite / "test_a.py").write_text(
        "def test_a(hermetic_as):\n"
        "    hermetic_as('admin').get('/x')\n"
        '    hermetic_as("user")\n'
        "    hermetic_as(name)\n"
        "    hermetic_as()\n"
        "    hermetic_as(3)\n"
        "    other('nope')\n"
    )
    (suite / "deep" / "test_b.py").write_text("def test_b(hermetic_as):\n    hermetic_as('ops')\n")
    (suite / "test_broken.py").write_text("def test_(:\n")
    (suite / "test_binary.py").write_bytes(b"\xff\xfe\x00")
    (suite / "notes.txt").write_text("hermetic_as('ignored')")
    assert literal_identities(suite) == {"admin", "user", "ops"}
    assert literal_identities(suite / "test_a.py") == {"admin", "user"}


def test_a_suite_that_names_an_identity_the_run_lacks_stops_before_any_test(
    tmp_path: Path,
) -> None:
    suite = write_suite(tmp_path, "    hermetic_as('admin')\n    hermetic_as('ghost')")
    auth = resolved(["bearer=D_TOKEN"], ["admin=bearer=ADMIN_TOKEN"])
    with pytest.raises(AuthError) as caught:
        check_identities(suite, auth)
    assert str(caught.value) == (
        "the suite uses identities this run was not given: 'ghost'. "
        "Pass --identity NAME=<an --auth value> for each"
    )
    check_identities(suite, None)  # a run with no credentials skips those tests instead
    check_identities(tmp_path / "no-suite", auth)  # nothing to scan
    ok = write_suite(tmp_path / "ok", "    hermetic_as('admin')\n    hermetic_as('default')")
    check_identities(ok, auth)  # "default" is always there


# --- the fixture --------------------------------------------------------------------------------

SAME_CLIENT = (
    "    admin = hermetic_as('admin')\n"
    "    assert hermetic_client.get('/whoami').json()['authorization'] == "
    "'Bearer default-token-1'\n"
    "    assert admin.get('/whoami').json()['authorization'] == 'Bearer admin-token-1'\n"
    "    assert hermetic_as('admin') is admin\n"
    "    assert hermetic_as('default').get('/whoami').json()['authorization'] == "
    "'Bearer default-token-1'\n"
    "    assert hermetic_as('user').get('/whoami').json()['authorization'] == "
    "'Bearer user-token-22'"
)


def test_a_test_acts_as_each_identity_and_every_exchange_says_who_sent_it(
    server: str, tmp_path: Path
) -> None:
    auth = resolved(["bearer=D_TOKEN"], ["admin=bearer=ADMIN_TOKEN", "user=bearer=USER_TOKEN"])
    (only,) = execute_suite(write_suite(tmp_path, SAME_CLIENT), server, auth=auth)
    assert only.status == "passed", only.message
    assert [e.identity for e in only.exchanges] == [None, "admin", None, "user"]
    everything = only.model_dump_json()
    assert not any(token in everything for token in TOKENS.values())


def test_an_identity_that_is_not_there_fails_a_run_with_credentials(
    server: str, tmp_path: Path
) -> None:
    auth = resolved(["bearer=D_TOKEN"], [])
    (only,) = execute_suite(write_suite(tmp_path, "    hermetic_as('ghost')"), server, auth=auth)
    assert only.status == "failed"
    assert only.message is not None and "this run has no identity 'ghost'" in only.message


def test_an_identity_never_sends_the_user_info_of_the_target_url(
    server: str, tmp_path: Path
) -> None:
    target = server.replace("http://", "http://someone:pw-in-url-1@")
    auth = resolved(
        ["bearer=D_TOKEN"], ["admin=bearer=ADMIN_TOKEN", "keyed=header:X-Custom-Key=KEY"]
    )
    body = (
        "    admin = hermetic_as('admin').get('/whoami').json()\n"
        "    assert admin['authorization'] == 'Bearer admin-token-1'\n"
        "    keyed = hermetic_as('keyed').get('/whoami').json()\n"
        "    assert keyed['authorization'] is None and keyed['custom'] == 'key-value-1'"
    )
    (only,) = execute_suite(write_suite(tmp_path, body), target, auth=auth)
    assert only.status == "passed", only.message


def test_the_identity_is_given_by_position_so_the_check_before_the_run_reads_it(
    server: str, tmp_path: Path
) -> None:
    auth = resolved(["bearer=D_TOKEN"], ["admin=bearer=ADMIN_TOKEN"])
    suite = write_suite(tmp_path, "    hermetic_as(name='admin')")
    assert literal_identities(suite) == set()  # a form the scan does not read...
    (only,) = execute_suite(suite, server, auth=auth)
    assert only.status == "failed"  # ...is not accepted by the fixture either
    assert only.message is not None and "positional-only" in only.message


def test_a_token_fetched_for_an_identity_is_hidden_before_any_request_carries_it(
    server: str, tmp_path: Path
) -> None:
    model = ingest(write_spec(tmp_path, {"pw": password("/token-short")}))
    auth = resolve_auth(
        ["bearer=D_TOKEN"],
        no_auth=False,
        model=model,
        environ=ENVX,
        target=server,
        timeout=5.0,
        identities=["admin=oauth2-password=A_USER:A_PASS"],
    )
    assert auth is not None
    # `hermetic_client` makes the recording; the token below is fetched after it, and the
    # failing assertion quotes it before a request has been sent.
    body = "    assert hermetic_as('admin').headers['authorization'] == 'nothing'"
    (only,) = execute_suite(write_suite(tmp_path, body), server, auth=auth)
    assert only.status == "failed"
    assert only.message is not None and "tok-" not in only.message


def test_an_identity_that_is_not_there_is_skipped_by_a_run_without_credentials(
    server: str, tmp_path: Path
) -> None:
    (only,) = execute_suite(write_suite(tmp_path, "    hermetic_as('ghost')"), server)
    assert only.status == "skipped"
    assert only.message is not None and "a run without credentials has none" in only.message


def test_an_identity_with_a_short_lived_token_gets_a_fresh_one_each_test(
    server: str, tmp_path: Path
) -> None:
    model = ingest(write_spec(tmp_path, {"pw": password("/token-short")}))
    auth = resolve_auth(
        ["bearer=D_TOKEN"],
        no_auth=False,
        model=model,
        environ=ENVX,
        target=server,
        timeout=5.0,
        identities=["admin=oauth2-password=A_USER:A_PASS"],
    )
    assert auth is not None
    body = "    assert hermetic_as('admin').get('/whoami').json()['authorization']"
    suite = write_suite(tmp_path, body)
    (suite / "test_two.py").write_text(WHO.format(name="two", body=body))
    results = execute_suite(suite, server, auth=auth)
    assert [r.status for r in results] == ["passed", "passed"]
    assert len(TOKEN_CALLS) >= 3  # the first login, and a fresh token for each test
    assert "tok-" not in "".join(r.model_dump_json() for r in results)


# --- the command --------------------------------------------------------------------------------


def run_args(server: str, tmp_path: Path, suite: Path, *extra: str) -> list[str]:
    return [
        "run", str(suite), "--target", server, "--service", "svc",
        "--history-dir", str(tmp_path / "h"), "--no-service-checks", *extra,
    ]  # fmt: skip


def test_run_with_identities_records_each_credential_and_hides_every_token(
    server: str, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, SAME_CLIENT)
    args = run_args(
        server, tmp_path, suite, "--auth", "bearer=D_TOKEN",
        "--identity", "admin=bearer=ADMIN_TOKEN", "--identity", "user=bearer=USER_TOKEN",
    )  # fmt: skip
    result = runner.invoke(app, args, env=ENVX)
    assert result.exit_code == 0, result.output
    (summary,) = FileRunStore(tmp_path / "h").list()
    record = FileRunStore(tmp_path / "h").get(summary.service, summary.run_id)
    assert [(u.variables, u.identity) for u in record.auth] == [
        (["D_TOKEN"], None),
        (["ADMIN_TOKEN"], "admin"),
        (["USER_TOKEN"], "user"),
    ]
    kept = "".join(p.read_text() for p in (tmp_path / "h").rglob("*.json")) + result.output
    assert not any(token in kept for token in TOKENS.values())


def test_run_stops_before_anything_when_the_suite_names_an_identity_it_was_not_given(
    server: str, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, "    hermetic_as('ghost')")
    result = runner.invoke(
        app, run_args(server, tmp_path, suite, "--auth", "bearer=D_TOKEN"), env=ENVX
    )
    assert result.exit_code == 2
    assert "the suite uses identities this run was not given: 'ghost'" in result.output
    assert not any((tmp_path / "h").rglob("*.json"))


def test_run_with_no_auth_skips_the_tests_that_need_an_identity(
    server: str, tmp_path: Path
) -> None:
    suite = write_suite(tmp_path, "    hermetic_as('ghost')")
    result = runner.invoke(app, run_args(server, tmp_path, suite, "--no-auth"), env=ENVX)
    assert result.exit_code == 0, result.output
    (summary,) = FileRunStore(tmp_path / "h").list()
    record = FileRunStore(tmp_path / "h").get(summary.service, summary.run_id)
    assert [r.status for r in record.results] == ["skipped"] and record.unauthenticated


def test_run_refuses_identities_with_no_auth(server: str, tmp_path: Path) -> None:
    suite = write_suite(tmp_path, "    pass")
    args = run_args(server, tmp_path, suite, "--no-auth", "--identity", "a=bearer=ADMIN_TOKEN")
    result = runner.invoke(app, args, env=ENVX)
    assert result.exit_code == 2
    assert "--identity and --no-auth cannot be used together" in result.output


# --- what the reports say -----------------------------------------------------------------------


def test_the_report_says_who_sent_the_last_request_and_whose_credential_was_refused() -> None:
    refused = notice_result(1, 403)
    refused["exchanges"][0]["identity"] = "admin"
    auth = [
        {"scheme": "bearer", "variables": ["D_TOKEN"]},
        {"scheme": "bearer", "variables": ["ADMIN_TOKEN"], "identity": "admin"},
    ]
    rec = make_record("r1", results=[refused, notice_result(2, 403)], auth=auth)
    page = render_html(rec)
    assert "(as admin)" in page
    assert "bearer from ADMIN_TOKEN (identity admin)" in page


def test_a_record_written_before_identities_still_loads() -> None:
    old: dict[str, object] = {
        "method": "GET", "url": "http://x", "request_headers": {}, "request_body": None,
        "status_code": 200, "response_headers": {}, "response_body": None, "duration_ms": 1.0,
    }  # fmt: skip
    assert Exchange.model_validate(old).identity is None
    assert AuthUse.model_validate({"scheme": "bearer", "variables": ["X"]}).identity is None


# --- a token that cannot be replaced during the run ---------------------------------------------


class _Refuses(Login):
    """A login that is refused whenever a test starts and asks it for a token.

    The run's own logins happen before any test, so building an Auth around this one skips them
    and stands in for the server refusing a login later, as a token expires.
    """

    def ensure(self) -> None:
        raise AuthError("the login was refused with status 401")


def _refused() -> Login:
    return _Refuses("http://x.invalid/t", {}, None, 1.0, frozenset())


def _error_of(results: list[TestResult], name: str) -> str:
    (found,) = (r for r in results if r.test_id.endswith(name))
    assert found.status in ("error", "failed")  # a fixture error, or a call made in the body
    return found.message or ""


def test_a_login_refused_when_a_test_starts_names_the_identity(server: str, tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(
        "def test_default(hermetic_client):\n    hermetic_client.get('/whoami')\n\n"
        "def test_user(hermetic_as):\n    hermetic_as('user').get('/whoami')\n"
    )
    user = Auth({}, {}, frozenset(), (), _refused())
    auth = Auth({}, {}, frozenset(), (), _refused(), {"user": user})
    results = execute_suite(suite, server, auth=auth)
    assert "identity default: the login was refused with status 401" in _error_of(
        results, "test_default"
    )
    assert "identity user: the login was refused with status 401" in _error_of(results, "test_user")


def test_a_login_refused_when_a_test_starts_keeps_its_message_for_one_identity(
    server: str, tmp_path: Path
) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(
        "def test_default(hermetic_client):\n    hermetic_client.get('/whoami')\n"
    )
    results = execute_suite(suite, server, auth=Auth({}, {}, frozenset(), (), _refused()))
    message = _error_of(results, "test_default")
    assert "the login was refused with status 401" in message and "identity" not in message
