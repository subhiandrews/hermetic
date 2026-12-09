"""`--setup`: the request that makes a run's test user when its login is refused."""

from __future__ import annotations

import json
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.execute.auth import Auth, AuthError, parse_setups, resolve_auth
from hermetic.history import AuthUse, FileRunStore
from hermetic.ingest import ingest
from tests.unit.test_login import password, write_spec

runner = CliRunner()
USER, PASS = "u1@example.com", "hunter2-pass-1234"
ENV = {"SETUP_USER": USER, "SETUP_PASS": PASS}
TOKEN = "jwt-setup-0001-abcd"


class _Service(BaseHTTPRequestHandler):
    users: ClassVar[set[str]] = set()
    calls: ClassVar[list[tuple[str, str]]] = []
    login_status: ClassVar[int | None] = None  # forces every login to answer this
    signup_status: ClassVar[int | None] = None  # forces the signup to answer this
    signup_says: ClassVar[str] = ""
    signup_adds_user: ClassVar[bool] = True  # False: it answers but makes nobody
    login_refusals: ClassVar[int] = 0  # the first logins to refuse, user or not

    def _send(self, status: int, body: Any) -> None:
        said = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(said)))
        self.end_headers()
        self.wfile.write(said)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        _Service.calls.append((self.path, raw.decode()))
        if self.path == "/users":  # the signup
            if _Service.signup_status is not None:
                self._send(_Service.signup_status, _Service.signup_says.encode())
                return
            if _Service.signup_adds_user:
                _Service.users.add(json.loads(raw)["user"]["email"])
            self._send(201, {"user": {"email": USER}})
        elif self.path == "/users/login":
            email = json.loads(raw)["user"]["email"]
            if _Service.login_refusals > 0:
                _Service.login_refusals -= 1
                self._send(403, {"errors": "try again"})
            elif _Service.login_status is not None:
                self._send(_Service.login_status, {"errors": "forced"})
            elif email in _Service.users:
                self._send(200, {"user": {"token": TOKEN}})
            else:
                self._send(403, {"errors": {"email or password": ["is invalid"]}})
        elif self.path == "/token":  # an OAuth2 password login
            form = parse_qs(raw.decode())
            if form["username"][0] in _Service.users:
                self._send(200, {"access_token": TOKEN, "token_type": "bearer"})
            else:
                self._send(400, {"error": "invalid_grant"})
        else:
            self._send(404, {})

    def do_GET(self) -> None:
        self._send(200, {"authorization": self.headers.get("Authorization")})

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def service() -> Iterator[str]:
    _Service.users, _Service.calls = set(), []
    _Service.login_status = _Service.signup_status = None
    _Service.signup_says = ""
    _Service.signup_adds_user = True
    _Service.login_refusals = 0
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Service)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


def write_json(tmp_path: Path, name: str, data: dict[str, Any]) -> str:
    path = tmp_path / name
    path.write_text(json.dumps(data))
    return str(path)


def login_file(tmp_path: Path) -> str:
    return write_json(
        tmp_path,
        "login.json",
        {
            "request": "POST /users/login",
            "body": {"user": {"email": "${SETUP_USER}", "password": "${SETUP_PASS}"}},
            "token": "/user/token",
            "header": "Authorization: Token {token}",
        },
    )


def setup_file(tmp_path: Path, **changes: Any) -> str:
    data = {
        "request": "POST /users",
        "body": {
            "user": {"username": "u1", "email": "${SETUP_USER}", "password": "${SETUP_PASS}"},
            "terms": 2,  # a number goes through as it is
            "tags": ["new"],  # and so does a list
        },
        **changes,
    }
    return write_json(tmp_path, "setup.json", {k: v for k, v in data.items() if v is not None})


def resolve(tmp_path: Path, target: str | None, setups: list[str], **extra: Any) -> Auth:
    auth = resolve_auth(
        extra.pop("values", [f"login={login_file(tmp_path)}"]),
        no_auth=extra.pop("no_auth", False),
        model=extra.pop("model", None),
        environ=extra.pop("environ", ENV),
        target=target,
        timeout=5.0,
        setups=setups,
        **extra,
    )
    assert auth is not None
    return auth


def run_args(tmp_path: Path, target: str, *more: str) -> list[str]:
    suite = tmp_path / "suite"
    suite.mkdir(exist_ok=True)
    (suite / "test_a.py").write_text(
        "def test_a(hermetic_client):\n    assert hermetic_client.get('/whoami').is_success\n"
    )
    return ["run", str(suite), "--target", target, "--service", "svc", *more]


# --- when the setup request is sent ------------------------------------------------------------


def test_a_user_that_exists_is_logged_in_with_no_setup_request(
    service: str, tmp_path: Path
) -> None:
    _Service.users.add(USER)
    auth = resolve(tmp_path, service, [setup_file(tmp_path)])
    assert [path for path, _ in _Service.calls] == ["/users/login"]
    assert auth.request_headers() == {"Authorization": f"Token {TOKEN}"}
    (use,) = auth.recorded_uses()
    assert use.provisioned is False


def test_a_refused_login_makes_the_user_and_logs_in_again(service: str, tmp_path: Path) -> None:
    auth = resolve(tmp_path, service, [setup_file(tmp_path)])
    assert [path for path, _ in _Service.calls] == ["/users/login", "/users", "/users/login"]
    assert json.loads(_Service.calls[1][1]) == {
        "user": {"username": "u1", "email": USER, "password": PASS},
        "terms": 2,
        "tags": ["new"],
    }
    assert auth.request_headers() == {"Authorization": f"Token {TOKEN}"}
    (use,) = auth.recorded_uses()
    # the variables the setup body names are recorded with the run, never their values
    assert use == AuthUse(scheme="login", variables=["SETUP_USER", "SETUP_PASS"], provisioned=True)
    assert {USER, PASS, TOKEN} <= auth.all_secrets()


def test_an_oauth2_password_login_is_set_up_too(service: str, tmp_path: Path) -> None:
    model = ingest(write_spec(tmp_path, {"pw": password()}))
    auth = resolve(
        tmp_path,
        service,
        [setup_file(tmp_path)],
        values=["oauth2-password=A_USER:A_PASS"],
        model=model,
        environ={"A_USER": USER, "A_PASS": PASS, **ENV},
    )
    assert [path for path, _ in _Service.calls] == ["/token", "/users", "/token"]
    (use,) = auth.recorded_uses()
    assert use.provisioned is True
    assert use.variables == ["A_USER", "A_PASS", "SETUP_USER", "SETUP_PASS"]


def test_a_named_identity_has_its_own_setup(service: str, tmp_path: Path) -> None:
    auth = resolve(
        tmp_path,
        service,
        [f"user={setup_file(tmp_path)}"],
        values=["header:X-Key=SETUP_PASS"],
        identities=[f"user=login={login_file(tmp_path)}"],
    )
    default, named = auth.recorded_uses()
    assert (default.provisioned, named.provisioned, named.identity) == (False, True, "user")


@pytest.mark.parametrize("status", [500, 429, 408])
def test_a_refusal_that_says_nothing_of_the_user_sends_no_setup_request(
    service: str, tmp_path: Path, status: int
) -> None:
    _Service.login_status = status
    with pytest.raises(AuthError, match=f"refused with status {status}"):
        resolve(tmp_path, service, [setup_file(tmp_path)])
    assert [path for path, _ in _Service.calls] == ["/users/login"]


def test_without_a_setup_file_a_refused_login_stops_the_run_as_before(
    service: str, tmp_path: Path
) -> None:
    with pytest.raises(AuthError, match="refused with status 403"):
        resolve(tmp_path, service, [])
    assert [path for path, _ in _Service.calls] == ["/users/login"]


# --- when it does not help ---------------------------------------------------------------------


def test_a_setup_the_service_refuses_is_said_with_what_the_service_answered(
    service: str, tmp_path: Path
) -> None:
    _Service.signup_status = 422
    _Service.signup_says = f"username has been taken, {PASS} was sent\n\x00"
    with pytest.raises(AuthError) as caught:
        resolve(tmp_path, service, [setup_file(tmp_path)])
    message = str(caught.value)
    assert "refused with status 403; the --setup request answered 422" in message
    assert "username has been taken" in message and "refused again with status 403" in message
    assert PASS not in message and "\x00" not in message  # masked, and printable


def test_a_value_with_a_character_that_does_not_print_is_masked_in_a_quoted_reply(
    service: str, tmp_path: Path
) -> None:
    odd = "hunter2" + chr(0xA0) + "pass-1234"  # a no-break space: ASCII rules let it through
    _Service.signup_status = 422
    _Service.signup_says = f"bad value {odd} sent"
    with pytest.raises(AuthError) as caught:
        resolve(tmp_path, service, [setup_file(tmp_path)], environ={**ENV, "SETUP_PASS": odd})
    assert "bad value" in str(caught.value)
    assert "hunter2" not in str(caught.value) and "pass-1234" not in str(caught.value)


def test_a_setup_is_never_printed_with_the_environment_it_holds(
    service: str, tmp_path: Path
) -> None:
    from hermetic.execute.auth import _prepare_setup

    setup = _prepare_setup(
        setup_file(tmp_path), {"A_LONG_SECRET": "marker-value-1234"}, service, 5.0
    )
    assert "marker-value-1234" not in repr(setup)


def test_a_reply_to_a_setup_that_worked_is_never_quoted(service: str, tmp_path: Path) -> None:
    # the signup answers 201 with a session token, makes nobody the login accepts, and the
    # second login is refused: the message says a user may exist and holds no token
    secret_token = "jwt-new-user-session-token"
    _Service.signup_status = 201
    _Service.signup_says = json.dumps({"user": {"token": secret_token}})
    with pytest.raises(AuthError) as caught:
        resolve(tmp_path, service, [setup_file(tmp_path)])
    message = str(caught.value)
    assert "answered 201, so the service may now hold a new user" in message
    assert secret_token not in message and "token" not in message.split("answered 201")[1]


def test_a_setup_the_service_refused_is_not_recorded_as_a_user_made(
    service: str, tmp_path: Path
) -> None:
    # the first login was refused for another reason, the signup says the user is taken, and
    # the second login works: nothing was made
    _Service.users.add(USER)
    _Service.login_refusals = 1
    _Service.signup_status = 409
    _Service.signup_says = "has already been taken"
    auth = resolve(tmp_path, service, [setup_file(tmp_path)])
    (use,) = auth.recorded_uses()
    assert use.provisioned is False
    assert [path for path, _ in _Service.calls] == ["/users/login", "/users", "/users/login"]


def test_what_the_service_said_is_cut_short_and_may_be_empty(service: str, tmp_path: Path) -> None:
    _Service.signup_status = 422
    _Service.signup_says = "x" * 500
    with pytest.raises(AuthError) as caught:
        resolve(tmp_path, service, [setup_file(tmp_path)])
    assert "..." in str(caught.value) and "x" * 201 not in str(caught.value)
    _Service.signup_says = ""
    with pytest.raises(AuthError, match=r"answered 422; the login"):
        resolve(tmp_path, service, [setup_file(tmp_path)])


def test_a_service_that_cannot_be_reached_is_an_error_not_a_traceback(tmp_path: Path) -> None:
    with pytest.raises(AuthError, match="login request failed"):
        resolve(tmp_path, "http://127.0.0.1:1", [setup_file(tmp_path)])


# --- the file ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("changes", "said"),
    [
        ({"request": "GET /users"}, "setup file's request is not POST"),
        ({"request": "POST //evil.test/x"}, "setup file's request is not POST"),
        ({"request": 5}, "request is a string"),
        ({"body": {"user": {"password": "literal-pass"}}}, "setup file's body holds a literal"),
        ({"body": {"email": "${not a name}"}}, "does not name a variable"),
        ({"body": {"tags": ["x", "${not a name}"]}}, "does not name a variable"),
        ({"body": {"${not a name}": 1}}, "does not name a variable"),
        ({"extra": 1}, "exactly the keys"),
        ({"body": None}, "exactly the keys"),
    ],
)
def test_a_setup_file_is_checked_as_a_login_file_is(
    service: str, tmp_path: Path, changes: dict[str, Any], said: str
) -> None:
    with pytest.raises(AuthError, match=said):
        resolve(tmp_path, service, [setup_file(tmp_path, **changes)])
    assert _Service.calls == []  # a bad file stops the run before any request


def test_a_setup_file_must_be_a_small_json_object_that_can_be_read(
    service: str, tmp_path: Path
) -> None:
    def refused(name: str, text: str, said: str) -> None:
        path = tmp_path / name
        path.write_text(text)
        with pytest.raises(AuthError, match=said):
            resolve(tmp_path, service, [str(path)])

    refused("array.json", "[1]", "the setup file is not a JSON object")
    refused("huge.json", " " * (16 * 1024 + 1), "the setup file is larger")
    refused("nan.json", '{"request": "POST /u", "body": NaN}', "the setup file holds NaN")
    refused("big.json", '{"request": "POST /u", "body": 1e999}', "number too large")
    refused("text.json", "{", "the setup file is not UTF-8 JSON")
    refused(
        "deep.json",
        '{"request": "POST /u", "body": ' + "[" * 30 + "]" * 30 + "}",
        "the setup file nests deeper",
    )
    with pytest.raises(AuthError, match="the setup file cannot be read"):
        resolve(tmp_path, service, [str(tmp_path / "missing.json")])
    link = tmp_path / "link.json"
    link.symlink_to(setup_file(tmp_path))
    with pytest.raises(AuthError, match="the setup file cannot be read"):
        resolve(tmp_path, service, [str(link)])


def named_setup(tmp_path: Path) -> str:
    """A setup file that names a variable only it uses, SETUP_NAME."""
    user = {"username": "${SETUP_NAME}", "email": "${SETUP_USER}", "password": "${SETUP_PASS}"}
    return setup_file(tmp_path, body={"user": user})


def test_a_variable_only_the_setup_names_is_needed_only_when_it_is_sent(
    service: str, tmp_path: Path
) -> None:
    # the user exists: no request, so the variable is not asked for
    _Service.users.add(USER)
    resolve(tmp_path, service, [named_setup(tmp_path)])
    assert [path for path, _ in _Service.calls] == ["/users/login"]
    # the user does not: the missing variable is named, and no signup was sent
    _Service.users.clear()
    _Service.calls.clear()
    with pytest.raises(AuthError, match="SETUP_NAME"):
        resolve(tmp_path, service, [named_setup(tmp_path)])
    assert [path for path, _ in _Service.calls] == ["/users/login"]


def test_a_variable_the_login_does_not_have_is_refused_by_name(
    service: str, tmp_path: Path
) -> None:
    with pytest.raises(AuthError, match="SETUP_PASS"):
        resolve(tmp_path, service, [setup_file(tmp_path)], environ={"SETUP_USER": USER})
    assert _Service.calls == []


def test_a_body_that_cannot_be_sent_as_json_is_refused(service: str, tmp_path: Path) -> None:
    path = tmp_path / "surrogate.json"
    path.write_text('{"request": "POST /users", "body": {"name": "\\ud800"}}')
    with pytest.raises(AuthError, match="the setup body cannot be sent as JSON"):
        resolve(tmp_path, service, [str(path)])


# --- what --setup may be given with ------------------------------------------------------------


def test_the_forms_of_setup_and_the_identity_they_name() -> None:
    assert parse_setups(["a.json"]) == {"default": "a.json"}
    assert parse_setups(["default=a.json", "user=b.json"]) == {
        "default": "a.json",
        "user": "b.json",
    }
    assert parse_setups(["/tmp/x=y.json"]) == {"default": "/tmp/x=y.json"}  # = inside a path
    with pytest.raises(AuthError, match="twice"):
        parse_setups(["a.json", "default=b.json"])
    with pytest.raises(AuthError, match="takes"):
        parse_setups(["user="])


def test_setup_needs_something_to_set_up(service: str, tmp_path: Path) -> None:
    files = [setup_file(tmp_path)]
    with pytest.raises(AuthError, match="--setup and --no-auth"):
        resolve_auth([], no_auth=True, model=None, environ=ENV, target=service, setups=files)
    with pytest.raises(AuthError, match="identity user, which the run was not given"):
        resolve(tmp_path, service, [f"user={files[0]}"])
    with pytest.raises(AuthError, match="default identity needs --auth"):
        resolve(
            tmp_path, service, files, values=[], identities=[f"user=login={login_file(tmp_path)}"]
        )
    with pytest.raises(AuthError, match="needs a login"):
        resolve(tmp_path, service, files, values=["header:X-Key=SETUP_PASS"])
    with pytest.raises(AuthError, match="--setup needs --target"):
        resolve(tmp_path, None, files)


# --- in a run ----------------------------------------------------------------------------------


def test_a_run_makes_its_user_says_so_and_records_it(
    service: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    args = run_args(tmp_path, service, "--no-canary", "--no-service-checks")
    args += ["--auth", f"login={login_file(tmp_path)}", "--setup", setup_file(tmp_path)]
    result = runner.invoke(app, [*args, "--history-dir", str(tmp_path / "h")])
    assert result.exit_code == 0, result.output
    assert "auth: --setup made the test user of the --auth identity" in result.output
    store = FileRunStore(tmp_path / "h")
    record = store.get("svc", store.list()[0].run_id)
    assert [u.provisioned for u in record.auth] == [True]
    kept = record.model_dump_json()
    assert PASS not in kept and USER not in kept
    assert [path for path, _ in _Service.calls].count("/users") == 1


def test_a_named_identitys_user_is_named_in_the_line(
    service: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    args = run_args(tmp_path, service, "--no-canary", "--no-service-checks")
    args += [
        "--auth",
        "header:X-Key=SETUP_PASS",
        "--identity",
        f"user=login={login_file(tmp_path)}",
    ]
    args += ["--setup", f"user={setup_file(tmp_path)}", "--history-dir", str(tmp_path / "h")]
    result = runner.invoke(app, args)
    assert result.exit_code == 0, result.output
    assert "made the test user of identity user" in result.output


def test_a_run_whose_setup_fails_stops_before_any_test(
    service: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, value in ENV.items():
        monkeypatch.setenv(name, value)
    _Service.signup_status = 409
    args = run_args(tmp_path, service, "--auth", f"login={login_file(tmp_path)}")
    args += ["--setup", setup_file(tmp_path), "--history-dir", str(tmp_path / "h")]
    result = runner.invoke(app, args)
    assert result.exit_code == 2 and "the --setup request answered 409" in result.output
    assert not (tmp_path / "h").exists() or not list((tmp_path / "h").iterdir())
