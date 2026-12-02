"""Credentials for a run: how --auth is read, applied, hidden and recorded."""

from __future__ import annotations

import base64
import json
import re
import shlex
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.execute import execute_suite
from hermetic.execute.auth import FORMS, AuthError, parse_auth, protected_operations, resolve_auth
from hermetic.history import AuthUse, FileRunStore
from hermetic.ingest import ingest
from hermetic.logs import LogLine, LogRead
from hermetic.redact import REDACTED
from tests.fakes import FakeAuthor

runner = CliRunner()
PETSTORE = Path(__file__).parent.parent / "fixtures" / "petstore" / "openapi.json"
TOKEN = "tok-3f9a1c77"
KEY_ONE = "key-one-1111"
KEY_TWO = "key-two-2222"
ENV = {"A_TOKEN": TOKEN, "A_USER": "admin@example.com", "A_PASS": "pa55word"}
KEYS = {"K1": KEY_ONE}


def spec_with(tmp_path: Path, security: Any = None, top: Any = None) -> Path:
    operation: dict[str, Any] = {
        "operationId": "getThing",
        "responses": {"200": {"description": "ok"}},
    }
    if security is not None:
        operation["security"] = security
    spec: dict[str, Any] = {
        "openapi": "3.0.3",
        "info": {"title": "Thing", "version": "1"},
        "paths": {"/thing": {"get": operation}},
    }
    if top is not None:
        spec["security"] = top
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec))
    return path


def write_suite(tmp_path: Path, source: str) -> Path:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(source)
    return suite


# --- reading --auth -------------------------------------------------------------------------


def test_bearer_adds_an_authorization_header() -> None:
    auth = parse_auth(["bearer=A_TOKEN"], ENV)
    assert auth.headers == {"Authorization": f"Bearer {TOKEN}"}
    assert auth.params == {} and auth.secrets == {TOKEN}
    assert auth.uses == (AuthUse(scheme="bearer", variables=["A_TOKEN"]),)


def test_basic_encodes_the_pair_and_hides_the_password_and_the_encoding() -> None:
    auth = parse_auth(["basic=A_USER:A_PASS"], ENV)
    blob = base64.b64encode(b"admin@example.com:pa55word").decode()
    assert auth.headers == {"Authorization": f"Basic {blob}"}
    assert auth.secrets == {"admin@example.com", "pa55word", blob}
    assert auth.uses[0].variables == ["A_USER", "A_PASS"]


def test_an_api_key_travels_in_a_named_header_or_query_parameter() -> None:
    env = {"K1": KEY_ONE, "K2": KEY_TWO}
    auth = parse_auth(["header:X-Custom-Key=K1", "query:app_id=K2"], env)
    assert auth.headers == {"X-Custom-Key": KEY_ONE} and auth.params == {"app_id": KEY_TWO}
    assert [(u.scheme, u.name) for u in auth.uses] == [
        ("header", "X-Custom-Key"),
        ("query", "app_id"),
    ]
    assert auth.secrets == {KEY_ONE, KEY_TWO}


@pytest.mark.parametrize(
    "name",
    [
        "api_key",  # Swagger Petstore's
        "X-API-Key",
        "!#$%&'*+-.^_`|~",  # every RFC 9110 tchar that is not a letter or digit
        "a" * 100,
    ],
)
def test_a_header_name_is_any_rfc_9110_token(name: str) -> None:
    auth = parse_auth([f"header:{name}=A_TOKEN"], ENV)
    assert auth.headers == {name: TOKEN}
    assert auth.uses == (AuthUse(scheme="header", variables=["A_TOKEN"], name=name),)


@pytest.mark.parametrize("name", ["app_id", "api-key", "v1.key", "~key", "Z" * 100])
def test_a_query_parameter_name_is_any_unreserved_url_text(name: str) -> None:
    auth = parse_auth([f"query:{name}=A_TOKEN"], ENV)
    assert auth.params == {name: TOKEN}


VARIABLE_PART = "environment variable that is not one"


@pytest.mark.parametrize(
    ("value", "part"),
    [
        ("bearer", "no variable after its ="),
        ("bearer=", "no variable after its ="),
        ("bearer:", "no variable after its ="),
        ("=A_TOKEN", "kind of credential"),
        ("token=A_TOKEN", "kind of credential"),
        ("bearer:x=A_TOKEN", "kind of credential"),
        ("basic:x=A_USER:A_PASS", "kind of credential"),
        ("header=A_TOKEN", "kind of credential"),
        ("query=A_TOKEN", "kind of credential"),
        ("bearer=lower", VARIABLE_PART),
        ("bearer=eyJhbGciOi.payload.signature", VARIABLE_PART),  # a token pasted in place
        ("bearer=A_TOKEN:A_PASS", "bearer reads VAR after its =, 1 variable"),
        ("basic=ONLY", "basic reads USER_VAR:PASS_VAR after its =, 2 variable"),
        ("basic=A:B:C", "basic reads USER_VAR:PASS_VAR"),
        ("basic=A_USER:lower", VARIABLE_PART),
        ("header:X-Key=secret-value-1", VARIABLE_PART),
        ("header:=A_TOKEN", "NAME that is not a header name"),
        ("header:Bad Name=A_TOKEN", "NAME that is not a header name"),
        ("header:x(y)=A_TOKEN", "NAME that is not a header name"),
        ("header:näme=A_TOKEN", "NAME that is not a header name"),
        (f"header:{'a' * 101}=A_TOKEN", "NAME that is not a header name"),
        ("query:=A_TOKEN", "NAME that is not a query parameter name"),
        ("query:bad name=A_TOKEN", "NAME that is not a query parameter name"),
        ("query:a&b=A_TOKEN", "NAME that is not a query parameter name"),
        ("query:a%20b=A_TOKEN", "NAME that is not a query parameter name"),
        ("query:a+b=A_TOKEN", "NAME that is not a query parameter name"),
        ("query:a#b=A_TOKEN", "NAME that is not a query parameter name"),
        ("query:api_key[0]=A_TOKEN", "NAME that is not a query parameter name"),
    ],
)
def test_a_malformed_value_names_the_bad_part_without_printing_it_back(
    value: str, part: str
) -> None:
    with pytest.raises(AuthError) as caught:
        parse_auth([value], ENV)
    text = str(caught.value)
    assert text.startswith("--auth ") and part in text
    assert (FORMS in text) == (part in ("no variable after its =", "kind of credential"))
    kind, _, variables = value.partition("=")
    typed = [kind.partition(":")[2], variables]  # what was typed: either may be a secret
    assert not any(len(t) >= 4 and t in text for t in typed)


@pytest.mark.parametrize(
    ("env", "message"),
    [
        ({}, "is not set or is empty"),
        ({"A_TOKEN": ""}, "is not set or is empty"),
        ({"A_TOKEN": " padded-secret-value"}, "line break or spaces"),
        ({"A_TOKEN": "secret-with-newline\n"}, "line break or spaces"),
        ({"A_TOKEN": "secret\x01inside"}, "line break or spaces"),
        ({"A_TOKEN": "abc"}, "shorter than 4"),
    ],
)
def test_a_bad_variable_is_named_but_its_value_is_never_shown(
    env: dict[str, str], message: str
) -> None:
    with pytest.raises(AuthError, match=message) as caught:
        parse_auth(["bearer=A_TOKEN"], env)
    text = str(caught.value)
    assert "A_TOKEN" in text
    assert not any(value.strip() and value.strip() in text for value in env.values())


CURLY = chr(0x2019)  # a smart quote, as a pasted secret may carry


@pytest.mark.parametrize("value", ["bearer=A_TOKEN", "header:X-Key=A_TOKEN"])
def test_a_non_ascii_header_value_is_refused_without_quoting_it(value: str) -> None:
    with pytest.raises(AuthError, match="outside ASCII") as caught:
        parse_auth([value], {"A_TOKEN": f"tok{CURLY}en-value"})
    assert CURLY not in str(caught.value) and "A_TOKEN" in str(caught.value)


def test_non_ascii_is_accepted_where_the_value_is_encoded_not_sent_as_is() -> None:
    env = {
        "K": f"k{CURLY}ey-value",
        "U": "us" + chr(0xE9) + "r-name",
        "P": "p" + chr(0xE4) + "ssword",
    }
    auth = parse_auth(["query:app_id=K", "basic=U:P"], env)
    assert auth.params == {"app_id": env["K"]}
    assert auth.headers["Authorization"].startswith("Basic ")


def test_the_client_owns_accept_encoding() -> None:
    with pytest.raises(AuthError, match="cannot set Accept-Encoding"):
        parse_auth(["header:accept-encoding=A_TOKEN"], ENV)


def test_a_basic_user_name_with_a_colon_is_refused() -> None:
    with pytest.raises(AuthError, match="holds a colon"):
        parse_auth(["basic=A_USER:A_PASS"], {**ENV, "A_USER": "ad:min"})


@pytest.mark.parametrize(
    "values",
    [
        ["bearer=A_TOKEN", "basic=A_USER:A_PASS"],
        ["bearer=A_TOKEN", "header:authorization=A_TOKEN"],
        ["query:id=A_TOKEN", "query:id=A_PASS"],
        ["header:X-Key=A_TOKEN", "header:x-key=A_PASS"],
    ],
)
def test_the_same_header_or_parameter_twice_is_refused(values: list[str]) -> None:
    with pytest.raises(AuthError, match="twice"):
        parse_auth(values, ENV)


# --- choosing: credentials, none on purpose, or a refusal ------------------------------------


@pytest.mark.parametrize(
    ("security", "top", "expected"),
    [
        (None, None, []),
        ([{"key": []}], None, ["getThing"]),
        ([{"key": []}, {}], None, []),  # an empty requirement makes the others optional
        (None, [{"key": []}], ["getThing"]),  # inherited from the document
        ([], [{"key": []}], []),  # the operation opts out
    ],
)
def test_an_operation_is_protected_only_when_the_spec_requires_a_credential(
    tmp_path: Path, security: Any, top: Any, expected: list[str]
) -> None:
    assert protected_operations(ingest(spec_with(tmp_path, security, top))) == expected


def test_auth_and_no_auth_together_are_refused() -> None:
    with pytest.raises(AuthError, match="cannot be used together"):
        resolve_auth(["bearer=A_TOKEN"], no_auth=True, model=None, environ=ENV)


def test_no_auth_runs_without_credentials_even_on_a_protected_spec() -> None:
    assert resolve_auth([], no_auth=True, model=ingest(PETSTORE)) is None


def test_a_protected_spec_with_no_choice_is_refused_naming_the_way_out() -> None:
    with pytest.raises(AuthError, match="declare security") as caught:
        resolve_auth([], no_auth=False, model=ingest(PETSTORE))
    assert "--no-auth" in str(caught.value) and "bearer=VAR" in str(caught.value)


def test_without_a_spec_or_with_nothing_protected_no_choice_is_needed(tmp_path: Path) -> None:
    assert resolve_auth([], no_auth=False, model=None) is None
    assert resolve_auth([], no_auth=False, model=ingest(spec_with(tmp_path))) is None


def test_credentials_come_from_the_process_environment_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HERMETIC_TEST_TOKEN", TOKEN)
    auth = resolve_auth(["bearer=HERMETIC_TEST_TOKEN"], no_auth=False, model=None)
    assert auth is not None and auth.headers == {"Authorization": f"Bearer {TOKEN}"}


# --- sending and hiding them --------------------------------------------------------------------


def test_the_bearer_token_is_sent_and_hidden_in_what_is_recorded(
    server: str, tmp_path: Path
) -> None:
    suite = write_suite(
        tmp_path,
        f"""
def test_sends_it(hermetic_client):
    body = hermetic_client.get("/whoami").json()
    assert body["authorization"] == "Bearer {TOKEN}"
""",
    )
    (result,) = execute_suite(suite, server, auth=parse_auth(["bearer=A_TOKEN"], ENV))
    assert result.status == "passed", result.message
    (exchange,) = result.exchanges
    assert exchange.request_headers["authorization"] == REDACTED
    body = exchange.response_body or ""
    assert TOKEN not in body and REDACTED in body


def test_a_key_in_a_header_or_query_is_hidden_in_urls_bodies_failures_and_curl(
    server: str, tmp_path: Path
) -> None:
    suite = write_suite(
        tmp_path,
        """
def test_fails_showing_what_it_got(hermetic_client):
    assert False, hermetic_client.get("/whoami").text
""",
    )
    keys = {"K1": KEY_ONE, "K2": KEY_TWO}
    auth = parse_auth(["header:X-Custom-Key=K1", "query:app_id=K2"], keys)
    (result,) = execute_suite(suite, server, auth=auth)
    assert result.status == "failed"
    (exchange,) = result.exchanges
    assert exchange.request_headers["x-custom-key"] == REDACTED
    assert exchange.url == f"{server}/whoami?app_id={REDACTED}"
    assert REDACTED in (result.message or "") and REDACTED in (exchange.response_body or "")
    everything = result.model_dump_json()
    assert KEY_ONE not in everything and KEY_TWO not in everything


@pytest.mark.parametrize(
    "name",
    [
        "api_key",  # Swagger Petstore's, which looks secret by its name
        "X~Plain.Name!",  # a token that does not: the value is masked as a known credential
    ],
)
def test_a_header_named_with_any_token_is_sent_as_named_and_hidden_everywhere(
    server: str, tmp_path: Path, name: str
) -> None:
    suite = write_suite(
        tmp_path,
        """
def test_fails_showing_what_it_got(hermetic_client):
    assert False, hermetic_client.get("/headers").text
""",
    )
    (result,) = execute_suite(suite, server, auth=parse_auth([f"header:{name}=K1"], KEYS))
    assert result.status == "failed"
    (exchange,) = result.exchanges
    assert json.loads(exchange.response_body or "{}")[name] == REDACTED  # it arrived as named
    sent = {k.lower(): v for k, v in exchange.request_headers.items()}
    assert sent[name.lower()] == REDACTED
    assert REDACTED in (result.message or "")
    assert KEY_ONE not in result.model_dump_json()
    assert result.curl is not None
    argv = shlex.split(result.curl)
    header = next(a for a in argv if a.lower().startswith(name.lower() + ":"))
    assert header.endswith(": $" + re.sub(r"[^A-Z0-9]+", "_", name.upper()).strip("_"))


def test_a_query_key_is_hidden_in_the_form_the_url_carries_it(server: str, tmp_path: Path) -> None:
    key = "ab+cd/ef=gh"  # base64-like: httpx sends it as ab%2Bcd%2Fef%3Dgh
    suite = write_suite(
        tmp_path,
        """
def test_fails_showing_what_it_got(hermetic_client):
    assert False, hermetic_client.get("/whoami").text
""",
    )
    (result,) = execute_suite(suite, server, auth=parse_auth(["query:app_id=K"], {"K": key}))
    (exchange,) = result.exchanges
    assert exchange.url == f"{server}/whoami?app_id={REDACTED}"
    everything = result.model_dump_json()
    assert key not in everything and "ab%2Bcd" not in everything and "ab+cd" not in everything
    assert result.curl is not None and "ab%2B" not in result.curl


class _Printed:
    """A log source that printed `lines` (no times, so they are kept for any window)."""

    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    def read(self, since: Any, until: Any) -> LogRead:
        return LogRead([LogLine(None, line) for line in self.lines])


def test_a_configured_credential_however_short_appears_nowhere_a_run_keeps(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    short = "k9Zq"  # the shortest value --auth accepts
    monkeypatch.setenv("SHORT_KEY", short)
    suite = write_suite(
        tmp_path,
        """
import json
import os

import pytest

KEY = os.environ["SHORT_KEY"]


@pytest.mark.parametrize("value", [KEY, "x" + KEY + "y"])
def test_leaks(hermetic_client, value):
    hermetic_client.post("/pets", json={"note": "a" + value + "b", "phone": value})
    hermetic_client.get("/whoami", params={"q": "pre" + value + "post"})
    raise RuntimeError("quoting " + value + " in " + json.dumps({"k": value}))
""",
    )
    logs = {"fake:api": _Printed([f"GET /whoami?q=pre{short}post", f"key={short}", short])}
    auth = parse_auth(["header:X-Custom-Key=SHORT_KEY"], {"SHORT_KEY": short})
    whole, inside = execute_suite(suite, server, auth=auth, logs=logs)
    assert whole.test_id == f"test_api.py::test_leaks[{REDACTED}#0]"
    assert inside.test_id == f"test_api.py::test_leaks[x{REDACTED}y#1]"
    for result in (whole, inside):
        assert result.status == "failed" and result.curl is not None and result.logs
        assert short not in result.model_dump_json()
        assert REDACTED in (result.message or "") and REDACTED in result.logs[0].text


def test_a_short_target_query_secret_appears_nowhere_a_run_keeps(
    server: str, tmp_path: Path
) -> None:
    # A --target query secret is the run's own credential, so it is masked as a substring
    # from 4 characters, not as a learned value only from 8.
    short = "Tq5zK"
    suite = write_suite(
        tmp_path,
        f"""
import json


def test_leaks(hermetic_client):
    hermetic_client.post("/pets", json={{"note": "a{short}b", "phone": "{short}"}})
    raise RuntimeError("quoting x{short}y in " + json.dumps({{"k": "{short}"}}))
""",
    )
    (result,) = execute_suite(suite, f"{server}?api_token={short}")
    assert result.status == "failed" and result.exchanges and result.curl is not None
    assert short not in result.model_dump_json()
    assert REDACTED in (result.message or "")


def test_a_basic_credential_appears_nowhere_a_run_keeps(server: str, tmp_path: Path) -> None:
    suite = write_suite(
        tmp_path,
        """
def test_echoed(hermetic_client):
    assert False, hermetic_client.get("/echo-auth").text
""",
    )
    (result,) = execute_suite(suite, server, auth=parse_auth(["basic=A_USER:A_PASS"], ENV))
    blob = base64.b64encode(b"admin@example.com:pa55word").decode()
    everything = result.model_dump_json()
    assert result.status == "failed" and result.curl is not None
    assert all(value not in everything for value in ("admin@example.com", "pa55word", blob))


@pytest.mark.parametrize("from_target", [False, True])
def test_proxy_variables_are_ignored_while_a_credential_is_in_use(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, from_target: bool
) -> None:
    # A secret in the --target URL is the run's credential as much as one from --auth.
    for name in (
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "all_proxy",
    ):
        monkeypatch.setenv(name, "http://127.0.0.1:9")  # nothing listens there
    suite = write_suite(
        tmp_path,
        """
def test_reaches_the_target(hermetic_client, hermetic_anonymous):
    assert hermetic_client.get("/whoami").status_code == 200
    assert hermetic_anonymous.get("/whoami").status_code == 200
""",
    )
    if from_target:
        (result,) = execute_suite(suite, f"{server}?api_token=Tq5zK")
    else:
        (result,) = execute_suite(suite, server, auth=parse_auth(["bearer=A_TOKEN"], ENV))
    assert result.status == "passed", result.message


def test_a_failure_in_a_test_that_never_used_the_client_is_masked_too(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("A_TOKEN", TOKEN)
    suite = write_suite(
        tmp_path, "import os\n\n\ndef test_leaks():\n    assert False, os.environ['A_TOKEN']\n"
    )
    (result,) = execute_suite(suite, server, auth=parse_auth(["bearer=A_TOKEN"], ENV))
    assert result.status == "failed"
    assert TOKEN not in (result.message or "") and REDACTED in (result.message or "")


def test_the_anonymous_client_sends_no_credential_beside_the_credentialed_one(
    server: str, tmp_path: Path
) -> None:
    suite = write_suite(
        tmp_path,
        """
def test_both(hermetic_client, hermetic_anonymous):
    with_it = hermetic_client.get("/whoami").json()
    without = hermetic_anonymous.get("/whoami").json()
    assert with_it["authorization"].startswith("Bearer ")
    assert with_it["query"] == "app_id=key-two-2222"
    assert without["authorization"] is None and without["query"] == ""
""",
    )
    auth = parse_auth(["bearer=A_TOKEN", "query:app_id=K"], {**ENV, "K": KEY_TWO})
    (result,) = execute_suite(suite, server, auth=auth)
    assert result.status == "passed", result.message
    with_it, without = result.exchanges
    assert with_it.url == f"{server}/whoami?app_id={REDACTED}"
    assert without.url == f"{server}/whoami" and "authorization" not in without.request_headers
    assert (with_it.anonymous, without.anonymous) == (False, True)  # for the report's notice
    assert TOKEN not in result.model_dump_json() and KEY_TWO not in result.model_dump_json()


def test_the_anonymous_client_does_not_send_a_target_urls_user_info(
    server: str, tmp_path: Path
) -> None:
    suite = write_suite(
        tmp_path,
        """
def test_both(hermetic_client, hermetic_anonymous):
    assert hermetic_client.get("/whoami").json()["authorization"].startswith("Basic ")
    assert hermetic_anonymous.get("/whoami").json()["authorization"] is None
""",
    )
    target = server.replace("http://", "http://urluser:urlpass99@")
    (result,) = execute_suite(suite, target)
    assert result.status == "passed", result.message
    assert "urlpass99" not in result.model_dump_json()


def test_the_anonymous_client_still_cannot_leave_the_target(server: str, tmp_path: Path) -> None:
    suite = write_suite(
        tmp_path,
        """
def test_elsewhere(hermetic_anonymous):
    hermetic_anonymous.get("http://elsewhere.invalid/")
""",
    )
    (result,) = execute_suite(suite, server)
    assert result.status == "failed" and "tests may only call the target" in (result.message or "")


def test_a_redirect_is_not_followed_so_the_credential_stays_with_the_target(
    server: str, tmp_path: Path
) -> None:
    suite = write_suite(
        tmp_path,
        """
def test_redirect(hermetic_client):
    assert hermetic_client.get("/redirect").status_code == 302
""",
    )
    (result,) = execute_suite(suite, server, auth=parse_auth(["bearer=A_TOKEN"], ENV))
    assert result.status == "passed" and len(result.exchanges) == 1


# --- the run command --------------------------------------------------------------------------


def whoami_suite(tmp_path: Path, expected: str) -> Path:
    return write_suite(
        tmp_path,
        f"""
def test_whoami(hermetic_client):
    assert hermetic_client.get("/whoami").json()["authorization"] == {expected!r}
""",
    )


def run_args(server: str, tmp_path: Path, suite: Path, *extra: str) -> list[str]:
    return [
        "run", str(suite), "--target", server, "--service", "svc",
        "--history-dir", str(tmp_path / "h"), *extra,
    ]  # fmt: skip


def test_run_with_auth_sends_the_credential_and_records_names_not_values(
    server: str, tmp_path: Path
) -> None:
    suite = whoami_suite(tmp_path, f"Bearer {TOKEN}")
    # the bare `/`: the test server is at the root, not under the spec's /api/v3
    args = run_args(
        f"{server}/", tmp_path, suite, "--spec", str(PETSTORE), "--auth", "bearer=HERMETIC_TOKEN"
    )
    result = runner.invoke(app, args, env={"HERMETIC_TOKEN": TOKEN})
    assert result.exit_code == 0, result.output
    (summary,) = FileRunStore(tmp_path / "h").list()
    record = FileRunStore(tmp_path / "h").get(summary.service, summary.run_id)
    assert record.auth == [AuthUse(scheme="bearer", variables=["HERMETIC_TOKEN"])]
    assert record.unauthenticated is False
    kept = "".join(p.read_text() for p in (tmp_path / "h").rglob("*.json"))
    assert TOKEN not in kept and TOKEN not in result.output


def test_run_with_no_auth_goes_without_and_says_so_in_the_record(
    server: str, tmp_path: Path
) -> None:
    suite = write_suite(
        tmp_path,
        """
def test_whoami(hermetic_client):
    assert hermetic_client.get("/whoami").json()["authorization"] is None
""",
    )
    args = run_args(f"{server}/", tmp_path, suite, "--spec", str(PETSTORE), "--no-auth")
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    (summary,) = FileRunStore(tmp_path / "h").list()
    record = FileRunStore(tmp_path / "h").get(summary.service, summary.run_id)
    assert record.unauthenticated is True and record.auth == []


def test_run_of_a_protected_spec_with_no_choice_stops_before_anything_is_paid_for(
    server: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    author = FakeAuthor()
    monkeypatch.setattr("hermetic.cli.make_author", lambda model=None: author)
    suite = whoami_suite(tmp_path, "unused")
    args = run_args(server, tmp_path, suite, "--spec", str(PETSTORE), "--generate")
    result = runner.invoke(app, args)
    assert result.exit_code == 2
    assert "declare security" in result.output and "--no-auth" in result.output
    assert author.requests == [] and not any((tmp_path / "h").rglob("*.json"))


def test_run_with_a_missing_variable_exits_2_naming_it(server: str, tmp_path: Path) -> None:
    suite = whoami_suite(tmp_path, "unused")
    args = run_args(server, tmp_path, suite, "--auth", "bearer=HERMETIC_MISSING")
    result = runner.invoke(app, args)
    assert result.exit_code == 2
    assert "HERMETIC_MISSING is not set or is empty" in result.output
    assert not any((tmp_path / "h").rglob("*.json"))


def test_run_refuses_auth_together_with_no_auth(server: str, tmp_path: Path) -> None:
    suite = whoami_suite(tmp_path, "unused")
    args = run_args(server, tmp_path, suite, "--auth", "bearer=HERMETIC_TOKEN", "--no-auth")
    result = runner.invoke(app, args, env={"HERMETIC_TOKEN": TOKEN})
    assert result.exit_code == 2 and "cannot be used together" in result.output
