"""Logging in with an OAuth2 flow the spec declares: password and client credentials."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.execute import execute_suite
from hermetic.execute.auth import FORMS, Auth, AuthError, Login, _token_from, resolve_auth
from hermetic.history import AuthUse, FileRunStore
from hermetic.ingest import ingest
from hermetic.redact import REDACTED
from tests.conftest import GOOD_CLIENT, GOOD_PASSWORD, GOOD_SECRET, GOOD_USER, TOKEN_CALLS
from tests.fakes import FakeAuthor

runner = CliRunner()
ENV = {"A_USER": GOOD_USER, "A_PASS": GOOD_PASSWORD, "C_ID": GOOD_CLIENT, "C_SECRET": GOOD_SECRET}
FIRST = "tok-0001-abcd"  # the first token the fake token endpoint gives a test
BEARER_TEST = (  # a test module that passes only when its requests carry a token
    "def test_{name}(hermetic_client):\n"
    "    body = hermetic_client.get('/whoami').json()\n"
    "    assert body['authorization'].startswith('Bearer tok-')\n"
)


def write_spec(tmp_path: Path, schemes: dict[str, Any]) -> Path:
    first = next(iter(schemes))
    operation = {
        "operationId": "getThing",
        "responses": {"200": {"description": "ok"}},
        "security": [{first: []}],
    }
    spec = {
        "openapi": "3.0.3",
        "info": {"title": "T", "version": "1"},
        "paths": {"/thing": {"get": operation}},
        "components": {"securitySchemes": schemes},
    }
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return path


def password(token_url: str = "/token") -> dict[str, Any]:
    return {"type": "oauth2", "flows": {"password": {"tokenUrl": token_url, "scopes": {}}}}


def client(token_url: str = "/token") -> dict[str, Any]:
    return {"type": "oauth2", "flows": {"clientCredentials": {"tokenUrl": token_url, "scopes": {}}}}


def login(
    values: list[str],
    tmp_path: Path,
    target: str,
    *,
    schemes: dict[str, Any] | None = None,
    scopes: tuple[str, ...] = (),
    environ: dict[str, str] | None = None,
    token_origin: str | None = None,
) -> Auth:
    model = ingest(write_spec(tmp_path, schemes or {"pw": password()}))
    auth = resolve_auth(
        values,
        no_auth=False,
        model=model,
        environ=ENV if environ is None else environ,
        target=target,
        timeout=5.0,
        scopes=scopes,
        token_origin=token_origin,
    )
    assert auth is not None
    return auth


# --- the login itself -------------------------------------------------------------------------


def test_a_password_login_fetches_a_token_before_any_test_and_hides_what_it_sent(
    server: str, tmp_path: Path
) -> None:
    auth = login(["oauth2-password=A_USER:A_PASS"], tmp_path, server)
    assert auth.request_headers() == {"Authorization": f"Bearer {FIRST}"}
    (call,) = TOKEN_CALLS
    assert call["path"] == "/token" and call["authorization"] is None
    assert call["form"] == {
        "grant_type": "password",
        "username": GOOD_USER,
        "password": GOOD_PASSWORD,
    }
    assert auth.uses == (
        AuthUse(scheme="oauth2-password", variables=["A_USER", "A_PASS"], name="pw"),
    )
    assert {GOOD_USER, GOOD_PASSWORD, FIRST} <= auth.all_secrets()


def test_a_client_credentials_login_authenticates_with_basic(server: str, tmp_path: Path) -> None:
    auth = login(["oauth2-client=C_ID:C_SECRET"], tmp_path, server, schemes={"machine": client()})
    (call,) = TOKEN_CALLS
    assert call["form"] == {"grant_type": "client_credentials"}
    assert (call["authorization"] or "").startswith("Basic ")
    assert auth.uses[0] == AuthUse(
        scheme="oauth2-client", variables=["C_ID", "C_SECRET"], name="machine"
    )
    assert {GOOD_CLIENT, GOOD_SECRET, FIRST} <= auth.all_secrets()


def test_scopes_are_asked_for_only_when_given(server: str, tmp_path: Path) -> None:
    login(["oauth2-password=A_USER:A_PASS"], tmp_path, server)
    assert "scope" not in TOKEN_CALLS[0]["form"]
    login(["oauth2-password=A_USER:A_PASS"], tmp_path, server, scopes=("read:pets", "write:pets"))
    assert TOKEN_CALLS[1]["form"]["scope"] == "read:pets write:pets"


def test_a_token_url_may_be_absolute_on_the_targets_origin(server: str, tmp_path: Path) -> None:
    auth = login(
        ["oauth2-password=A_USER:A_PASS"],
        tmp_path,
        server,
        schemes={"pw": password(f"{server}/token")},
    )
    assert auth.request_headers() == {"Authorization": f"Bearer {FIRST}"}


@pytest.mark.parametrize("url", ["http://idp.invalid/token", "http://127.0.0.1:1/token"])
def test_a_token_url_on_another_origin_is_refused_and_nothing_is_sent(
    server: str, tmp_path: Path, url: str
) -> None:
    with pytest.raises(AuthError, match="not on the target's origin"):
        login(["oauth2-password=A_USER:A_PASS"], tmp_path, server, schemes={"pw": password(url)})
    assert TOKEN_CALLS == []


@pytest.mark.parametrize("url", ["http://[bad/token", "http://127.0.0.1:99999/token"])
def test_a_token_url_that_is_not_a_url_is_one_clear_error(
    server: str, tmp_path: Path, url: str
) -> None:
    with pytest.raises(AuthError) as caught:
        login(["oauth2-password=A_USER:A_PASS"], tmp_path, server, schemes={"pw": password(url)})
    assert str(caught.value) == "the spec's token URL is not a valid URL"
    assert GOOD_PASSWORD not in str(caught.value)
    assert TOKEN_CALLS == []


def test_a_url_httpx_refuses_is_a_login_error_not_a_traceback() -> None:
    bad = Login("http://127.0.0.1/a\x00b", {}, None, 2.0, frozenset())
    with pytest.raises(AuthError, match=r"the login request failed \(InvalidURL\)"):
        bad.ensure()


def test_a_refused_origin_says_how_to_allow_another(server: str, tmp_path: Path) -> None:
    schemes = {"pw": password("https://idp.invalid/token")}
    with pytest.raises(AuthError, match="--token-origin"):
        login(["oauth2-password=A_USER:A_PASS"], tmp_path, server, schemes=schemes)


def test_a_named_origin_lets_the_login_go_there_and_is_recorded(
    server: str, idp: str, tmp_path: Path
) -> None:
    auth = login(
        ["oauth2-password=A_USER:A_PASS"],
        tmp_path,
        server,
        schemes={"pw": password(f"{idp}/token")},
        token_origin=idp.upper() + "/",  # case and a bare slash do not matter
    )
    assert auth.request_headers() == {"Authorization": f"Bearer {FIRST}"}
    assert auth.uses[0].token_origin == idp
    assert [call["path"] for call in TOKEN_CALLS] == ["/token"]


def test_a_named_origin_is_not_needed_for_the_target_but_may_be_given(
    server: str, tmp_path: Path
) -> None:
    auth = login(["oauth2-password=A_USER:A_PASS"], tmp_path, server, token_origin=server)
    assert auth.uses[0].token_origin == server


def test_a_named_origin_that_is_not_the_token_urls_is_refused_and_nothing_is_sent(
    server: str, idp: str, tmp_path: Path
) -> None:
    schemes = {"pw": password("http://127.0.0.1:1/token")}  # neither the target nor the named one
    with pytest.raises(AuthError, match="neither the target's origin nor --token-origin"):
        login(
            ["oauth2-password=A_USER:A_PASS"], tmp_path, server, schemes=schemes, token_origin=idp
        )
    assert TOKEN_CALLS == []


@pytest.mark.parametrize(
    "value",
    [
        "",
        "idp.example",
        "ftp://idp.example",
        "https://",
        "https://user:s3cr3t-pass@idp.example",
        "https://idp.example/path",
        "https://idp.example?x=1",
        "https://idp.example#frag",
        "https://idp.example:99999",
        "https://[bad",
    ],
)
def test_a_named_origin_must_be_an_origin_and_is_never_printed_back(
    server: str, tmp_path: Path, value: str
) -> None:
    with pytest.raises(AuthError) as caught:
        login(["oauth2-password=A_USER:A_PASS"], tmp_path, server, token_origin=value)
    assert str(caught.value).startswith("--token-origin expects an origin only")
    assert "s3cr3t-pass" not in str(caught.value) and "idp.example" not in str(caught.value)
    assert TOKEN_CALLS == []


def test_a_named_origin_over_plain_http_is_refused_unless_it_is_this_machine(
    server: str, tmp_path: Path
) -> None:
    with pytest.raises(AuthError, match="over plain http to a host that is not this machine") as e:
        login(
            ["oauth2-password=A_USER:A_PASS"], tmp_path, server, token_origin="http://idp.example"
        )
    assert "idp.example" not in str(e.value)
    assert TOKEN_CALLS == []


def test_a_login_can_go_with_a_fixed_query_credential(server: str, tmp_path: Path) -> None:
    env = {**ENV, "Q": "query-key-1"}
    auth = login(["query:app_id=Q", "oauth2-password=A_USER:A_PASS"], tmp_path, server, environ=env)
    assert auth.params == {"app_id": "query-key-1"}
    assert auth.request_headers() == {"Authorization": f"Bearer {FIRST}"}
    assert [u.scheme for u in auth.uses] == ["query", "oauth2-password"]


# --- choosing the scheme ------------------------------------------------------------------------


def test_with_several_schemes_of_the_flow_one_must_be_named(server: str, tmp_path: Path) -> None:
    schemes = {"alpha": password("/token"), "beta": password("/token-refused")}
    with pytest.raises(AuthError, match=r"several OAuth2 password schemes \('alpha', 'beta'\)"):
        login(["oauth2-password=A_USER:A_PASS"], tmp_path, server, schemes=schemes)
    auth = login(["oauth2-password@alpha=A_USER:A_PASS"], tmp_path, server, schemes=schemes)
    assert auth.uses[0].name == "alpha"
    with pytest.raises(AuthError, match="no OAuth2 password scheme with a token URL named nope"):
        login(["oauth2-password@nope=A_USER:A_PASS"], tmp_path, server, schemes=schemes)


@pytest.mark.parametrize(
    "schemes",
    [
        {"machine": client()},  # a flow, but not the one asked for
        {"key": {"type": "apiKey", "name": "k", "in": "header"}},
        {"pw": {"type": "oauth2", "flows": {"password": {"scopes": {}, "tokenUrl": ""}}}},
    ],
)
def test_a_spec_without_the_flow_has_nowhere_to_log_in(
    server: str, tmp_path: Path, schemes: dict[str, Any]
) -> None:
    with pytest.raises(AuthError, match="declares no OAuth2 password flow"):
        login(["oauth2-password=A_USER:A_PASS"], tmp_path, server, schemes=schemes)


def test_a_login_needs_the_spec_and_the_target(server: str, tmp_path: Path) -> None:
    model = ingest(write_spec(tmp_path, {"pw": password()}))
    for kwargs in ({"model": None, "target": server}, {"model": model, "target": None}):
        with pytest.raises(AuthError, match="needs --spec"):
            resolve_auth(["oauth2-password=A_USER:A_PASS"], no_auth=False, environ=ENV, **kwargs)


# --- what is refused before anything is sent ------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "no_auth"), [(["bearer=A_USER"], False), ([], True), ([], False)]
)
def test_scope_without_a_login_is_refused(values: list[str], no_auth: bool) -> None:
    with pytest.raises(AuthError, match="--scope needs an --auth oauth2"):
        resolve_auth(values, no_auth=no_auth, model=None, environ=ENV, scopes=("read:pets",))


@pytest.mark.parametrize(
    ("values", "no_auth"), [(["bearer=A_USER"], False), ([], True), ([], False)]
)
@pytest.mark.parametrize("origin", ["https://idp.example", ""])  # an empty one is given too
def test_a_token_origin_without_a_login_is_refused(
    values: list[str], no_auth: bool, origin: str
) -> None:
    with pytest.raises(AuthError, match="--token-origin needs an --auth oauth2"):
        resolve_auth(values, no_auth=no_auth, model=None, environ=ENV, token_origin=origin)


def test_a_scope_that_is_not_a_scope_name_is_refused_and_not_sent(
    server: str, tmp_path: Path
) -> None:
    with pytest.raises(AuthError, match="not a scope name"):
        login(["oauth2-password=A_USER:A_PASS"], tmp_path, server, scopes=("bad scope!",))
    assert TOKEN_CALLS == []


def test_two_logins_or_a_login_with_a_fixed_authorization_are_refused(
    server: str, tmp_path: Path
) -> None:
    both = ["oauth2-password=A_USER:A_PASS", "oauth2-client=C_ID:C_SECRET"]
    with pytest.raises(AuthError, match="login twice"):
        login(both, tmp_path, server)
    with pytest.raises(AuthError, match="Authorization twice"):
        login(["bearer=A_USER", "oauth2-password=A_USER:A_PASS"], tmp_path, server)
    assert TOKEN_CALLS == []


@pytest.mark.parametrize(
    ("value", "part"),
    [
        ("oauth2-password", f"no variable after its =. {FORMS}"),
        ("oauth2-password=", f"no variable after its =. {FORMS}"),
        ("oauth2-password=ONLY", "oauth2-password reads USER_VAR:PASS_VAR after its ="),
        ("oauth2-client=A:B:C", "oauth2-client reads ID_VAR:SECRET_VAR after its ="),
        ("oauth2-password=A_USER:lower", "an environment variable that is not one"),
        (
            "oauth2-other=A_USER:A_PASS",
            f"kind of credential (the part before =) it does not know. {FORMS}",
        ),
        ("oauth2-password:x=A_USER:A_PASS", "kind of credential"),
        (
            "oauth2-password@bad name=A_USER:A_PASS",
            "a scheme after @ that is not a security scheme",
        ),
    ],
)
def test_a_malformed_login_value_names_the_bad_part(
    server: str, tmp_path: Path, value: str, part: str
) -> None:
    with pytest.raises(AuthError) as caught:
        login([value], tmp_path, server)
    assert str(caught.value).startswith("--auth ") and part in str(caught.value)
    assert "lower" not in str(caught.value) and "bad name" not in str(caught.value)
    assert TOKEN_CALLS == []


def test_a_client_id_with_a_colon_is_refused(server: str, tmp_path: Path) -> None:
    env = {**ENV, "C_ID": "client:id-1"}
    with pytest.raises(AuthError, match="holds a colon"):
        login(
            ["oauth2-client=C_ID:C_SECRET"],
            tmp_path,
            server,
            schemes={"machine": client()},
            environ=env,
        )


# --- what the token endpoint can answer --------------------------------------------------------


@pytest.mark.parametrize(
    ("path", "message"),
    [
        ("/token-refused", "the login was refused with status 400"),
        ("/token-weird-error", "the login was refused with status 400"),  # no body is echoed
        ("/token-boom", "the login was refused with status 500"),
        ("/token-redirect", "the login was refused with status 302"),  # not followed
        ("/token-not-json", "the login reply is not JSON"),
        ("/token-deep", "the login reply is not JSON"),
        ("/token-not-object", "the login reply is not a JSON object"),
        ("/token-no-token", "the login reply has no access_token"),
        ("/token-bad-type", "the login reply is not a bearer token"),
        ("/token-bad-token", "the access token cannot be sent in a header or hidden in reports"),
        ("/token-short-token", "the access token cannot be sent in a header or hidden in reports"),
        ("/token-huge", "the login reply is larger than 64 KiB"),
        ("/token-gzip", "the login reply is compressed, and Hermetic asked for it not to be"),
    ],
)
def test_a_login_that_goes_wrong_is_one_clear_error_that_shows_no_body_or_secret(
    server: str, tmp_path: Path, path: str, message: str
) -> None:
    with pytest.raises(AuthError) as caught:
        login(["oauth2-password=A_USER:A_PASS"], tmp_path, server, schemes={"pw": password(path)})
    assert str(caught.value) == message
    assert GOOD_PASSWORD not in str(caught.value) and "script" not in str(caught.value)


def test_a_wrong_password_names_the_error_code_the_server_gave(server: str, tmp_path: Path) -> None:
    env = {**ENV, "A_PASS": "not-the-password"}
    with pytest.raises(AuthError) as caught:
        login(["oauth2-password=A_USER:A_PASS"], tmp_path, server, environ=env)
    assert str(caught.value) == "the login was refused with status 400 (invalid_grant)"
    assert "not-the-password" not in str(caught.value)


def test_a_login_to_a_server_that_is_down_is_a_clear_error(tmp_path: Path) -> None:
    model = ingest(write_spec(tmp_path, {"pw": password()}))
    with pytest.raises(AuthError, match=r"the login request failed \(ConnectError\)"):
        resolve_auth(
            ["oauth2-password=A_USER:A_PASS"],
            no_auth=False,
            model=model,
            environ=ENV,
            target="http://127.0.0.1:1",
            timeout=2.0,
        )


def reply(**fields: object) -> bytes:
    return json.dumps({"access_token": "tok-1234-abcd", "token_type": "Bearer", **fields}).encode()


@pytest.mark.parametrize(
    ("body", "lifetime"),
    [
        (reply(expires_in=100), 100.0),
        (reply(expires_in=12.5), 12.5),
        (reply(), None),
        (reply(expires_in=True), None),
        (reply(expires_in=0), None),
        (reply(expires_in=-5), None),
        (reply(expires_in="100"), None),
        (reply(expires_in=10**400), 10_000_000.0),  # no lifetime is longer than the cap
    ],
)
def test_how_long_a_token_lasts_is_read_from_expires_in(
    body: bytes, lifetime: float | None
) -> None:
    assert _token_from(body) == ("tok-1234-abcd", lifetime)


# --- keeping the token fresh -------------------------------------------------------------------


def test_a_token_about_to_expire_is_replaced_and_every_token_stays_hidden(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1000.0]
    monkeypatch.setattr("hermetic.execute.auth.time", SimpleNamespace(monotonic=lambda: now[0]))
    auth = login(["oauth2-password=A_USER:A_PASS"], tmp_path, server)  # lasts 3600 seconds
    auth.ensure()
    assert len(TOKEN_CALLS) == 1
    now[0] += 3600 - 31  # 31 seconds left: still fine
    auth.ensure()
    assert len(TOKEN_CALLS) == 1
    now[0] += 2  # 29 seconds left: replaced
    auth.ensure()
    assert len(TOKEN_CALLS) == 2
    assert auth.request_headers() == {"Authorization": "Bearer tok-0002-abcd"}
    assert {FIRST, "tok-0002-abcd"} <= auth.all_secrets()


def test_a_token_with_no_lifetime_is_never_replaced(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [0.0]
    monkeypatch.setattr("hermetic.execute.auth.time", SimpleNamespace(monotonic=lambda: now[0]))
    auth = login(
        ["oauth2-password=A_USER:A_PASS"],
        tmp_path,
        server,
        schemes={"pw": password("/token-no-expiry")},
    )
    now[0] += 10**9
    auth.ensure()
    assert len(TOKEN_CALLS) == 1


def test_a_token_that_lasts_less_than_the_margin_is_replaced_every_time(
    server: str, tmp_path: Path
) -> None:
    auth = login(
        ["oauth2-password=A_USER:A_PASS"],
        tmp_path,
        server,
        schemes={"pw": password("/token-short")},
    )
    auth.ensure()
    auth.ensure()
    assert len(TOKEN_CALLS) == 3


def test_nothing_is_sent_before_a_login_and_an_auth_without_one_does_nothing() -> None:
    assert Login("http://x.invalid/t", {}, None, 1.0, frozenset()).headers() == {}
    plain = Auth({"X-K": "v"}, {}, frozenset({"v"}), ())
    plain.ensure()
    assert plain.request_headers() == {"X-K": "v"} and plain.all_secrets() == {"v"}


# --- in a run ----------------------------------------------------------------------------------


def test_tests_carry_the_token_and_it_is_hidden_in_what_is_recorded(
    server: str, tmp_path: Path
) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(
        BEARER_TEST.format(name="a") + "\n\n" + BEARER_TEST.format(name="b")
    )
    auth = login(
        ["oauth2-password=A_USER:A_PASS"],
        tmp_path,
        server,
        schemes={"pw": password("/token-short")},
    )
    results = execute_suite(suite, server, auth=auth)
    assert [r.status for r in results] == ["passed", "passed"]
    assert len(TOKEN_CALLS) >= 3  # the first login, and a fresh token for each test
    assert results[0].exchanges[0].request_headers["authorization"] == REDACTED
    everything = "".join(r.model_dump_json() for r in results)
    assert "tok-" not in everything and GOOD_PASSWORD not in everything


def test_an_anonymous_test_never_starts_a_login(server: str, tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(
        "def test_a(hermetic_anonymous):\n"
        "    assert hermetic_anonymous.get('/whoami').status_code == 200\n"
    )
    auth = login(
        ["oauth2-password=A_USER:A_PASS"],
        tmp_path,
        server,
        schemes={"pw": password("/token-short")},  # always due, so a fixture would log in
    )
    assert len(TOKEN_CALLS) == 1
    results = execute_suite(suite, server, auth=auth)
    assert [r.status for r in results] == ["passed"]
    assert len(TOKEN_CALLS) == 1


@pytest.mark.parametrize("value", ["secret-" + chr(0xDCFF) * 3, chr(0xDCFF) + "ok-value-1"])
def test_a_credential_that_is_not_valid_text_is_refused_before_anything_is_sent(
    server: str, tmp_path: Path, value: str
) -> None:
    for values in (["oauth2-password=A_USER:A_PASS"], ["oauth2-client=C_ID:C_SECRET"]):
        env = {**ENV, "A_PASS": value, "C_SECRET": value}
        with pytest.raises(AuthError) as caught:
            login(
                values,
                tmp_path,
                server,
                schemes={"pw": password(), "machine": client()},
                environ=env,
            )
        assert str(caught.value).endswith("does not hold valid text")
    with pytest.raises(AuthError, match="does not hold valid text"):  # a fixed credential too
        resolve_auth(["query:k=A_PASS"], no_auth=False, model=None, environ={"A_PASS": value})
    assert TOKEN_CALLS == []


def run_args(server: str, tmp_path: Path, spec: Path, *extra: str) -> list[str]:
    suite = tmp_path / "suite"
    suite.mkdir(exist_ok=True)
    (suite / "test_api.py").write_text(BEARER_TEST.format(name="a"))
    return [
        "run", str(suite), "--target", server, "--service", "svc", "--spec", str(spec),
        "--history-dir", str(tmp_path / "h"), *extra,
    ]  # fmt: skip


def test_run_with_a_login_records_the_scheme_and_variables_never_the_token(
    server: str, tmp_path: Path
) -> None:
    spec = write_spec(tmp_path, {"pw": password()})
    args = run_args(
        server, tmp_path, spec, "--auth", "oauth2-password=A_USER:A_PASS", "--scope", "read:pets"
    )
    result = runner.invoke(app, args, env=ENV)
    assert result.exit_code == 0, result.output
    assert TOKEN_CALLS[0]["form"]["scope"] == "read:pets"
    (summary,) = FileRunStore(tmp_path / "h").list()
    record = FileRunStore(tmp_path / "h").get(summary.service, summary.run_id)
    assert record.auth == [
        AuthUse(scheme="oauth2-password", variables=["A_USER", "A_PASS"], name="pw")
    ]
    kept = "".join(p.read_text() for p in (tmp_path / "h").rglob("*.json")) + result.output
    assert "tok-" not in kept and GOOD_PASSWORD not in kept


def test_run_with_a_named_token_origin_logs_in_there_and_records_it(
    server: str, idp: str, tmp_path: Path
) -> None:
    spec = write_spec(tmp_path, {"pw": password(f"{idp}/token")})
    base = run_args(server, tmp_path, spec, "--auth", "oauth2-password=A_USER:A_PASS")
    refused = runner.invoke(app, base, env=ENV)  # without the option the login may not go there
    assert refused.exit_code == 2
    assert "--token-origin" in refused.output and TOKEN_CALLS == []
    result = runner.invoke(app, [*base, "--token-origin", idp], env=ENV)
    assert result.exit_code == 0, result.output
    (summary,) = FileRunStore(tmp_path / "h").list()
    record = FileRunStore(tmp_path / "h").get(summary.service, summary.run_id)
    assert record.auth == [
        AuthUse(
            scheme="oauth2-password", variables=["A_USER", "A_PASS"], name="pw", token_origin=idp
        )
    ]
    assert "tok-" not in "".join(p.read_text() for p in (tmp_path / "h").rglob("*.json"))


def test_run_with_a_refused_login_stops_before_any_test_and_before_anything_is_paid_for(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    author = FakeAuthor()
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: author)
    spec = write_spec(tmp_path, {"pw": password()})
    args = run_args(server, tmp_path, spec, "--auth", "oauth2-password=A_USER:A_PASS", "--generate")
    result = runner.invoke(app, args, env={**ENV, "A_PASS": "not-the-password"})
    assert result.exit_code == 2
    assert "the login was refused with status 400 (invalid_grant)" in result.output
    assert "not-the-password" not in result.output
    assert author.requests == [] and not any((tmp_path / "h").rglob("*.json"))
