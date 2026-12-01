"""A spec's servers can put the service under a path; a run keeps it unless told otherwise."""

from __future__ import annotations

from pathlib import Path

import pytest
from typer.testing import CliRunner

from hermetic.cli import app
from hermetic.execute import resolve_target
from hermetic.history import FileRunStore

PETSTORE = Path(__file__).parent.parent / "fixtures" / "petstore" / "openapi.json"  # /api/v3
runner = CliRunner()


def test_the_base_path_of_the_specs_server_is_kept() -> None:
    url, note = resolve_target("http://127.0.0.1:9966", ["http://localhost:9966/petclinic/api"])
    assert url == "http://127.0.0.1:9966/petclinic/api"
    assert note is not None and "base path /petclinic/api from the spec's servers" in note
    assert "bare `/`" in note  # how to say it is somewhere else


@pytest.mark.parametrize("server", ["/api/v3", "/api/v3/", "https://{env}.example.com/api/v3"])
def test_a_relative_or_templated_host_still_gives_its_path(server: str) -> None:
    assert resolve_target("http://svc:8080", [server])[0] == "http://svc:8080/api/v3"


def test_the_rest_of_the_target_is_kept() -> None:
    url, _ = resolve_target("https://user:secret@svc.example:8443", ["/v1"])
    assert url == "https://user:secret@svc.example:8443/v1"


@pytest.mark.parametrize("target", ["http://svc:8080/", "http://svc:8080/gateway", "http://svc/a/"])
def test_a_target_with_a_path_of_its_own_is_used_as_given(target: str) -> None:
    # a bare `/` is how a run says "at the root", for a service behind a gateway that strips
    # the prefix
    assert resolve_target(target, ["/api/v3"]) == (target, None)


@pytest.mark.parametrize(
    "servers",
    [
        [],
        ["http://localhost:8080"],
        ["http://localhost:8080/"],
        ["/{version}"],  # a path that is a template names no path
        ["/a b"],
        ["http://[not-a-host/api"],
        ["api"],  # relative to wherever the spec was served from: unknown
    ],
)
def test_servers_that_name_no_usable_path_change_nothing(servers: list[str]) -> None:
    assert resolve_target("http://svc:8080", servers) == ("http://svc:8080", None)


def test_only_the_path_of_a_server_counts() -> None:
    assert resolve_target("http://svc:8080", ["/api?x=1#frag"])[0] == "http://svc:8080/api"


@pytest.mark.parametrize(
    "servers",
    [
        ["https://a.example/v1", "https://b.example/v2"],
        ["https://a.example", "https://a.example/v2"],  # one at the root, one not
    ],
)
def test_servers_under_different_paths_decide_nothing_and_say_so(servers: list[str]) -> None:
    url, note = resolve_target("http://svc:8080", servers)
    assert url == "http://svc:8080"
    assert note is not None and "not all under one path" in note and "/v2" in note


@pytest.mark.parametrize("unknown", ["/{version}", "api", "http://[not-a-host/api", "/a b"])
def test_a_server_whose_path_cannot_be_told_keeps_the_others_from_deciding(unknown: str) -> None:
    # it may be under any path, so `/v1` is not "the path every server is under"
    url, note = resolve_target("http://svc:8080", ["https://a.example/v1", unknown])
    assert url == "http://svc:8080"
    assert note is not None and "not all under one path (/v1 among them)" in note


@pytest.mark.parametrize("server", ["http://x/../admin", "/api/./v1", "/..", "/v1/.."])
def test_a_path_with_dot_segments_is_not_a_base_path(server: str) -> None:
    # they would move the base somewhere the spec did not plainly name
    assert resolve_target("http://svc:8080", [server]) == ("http://svc:8080", None)


def test_a_segment_that_only_starts_with_a_dot_is_a_plain_one() -> None:
    assert resolve_target("http://svc:8080", ["/.well-known/api"])[0] == (
        "http://svc:8080/.well-known/api"
    )


def test_servers_that_agree_on_a_path_are_one_path() -> None:
    servers = ["https://a.example/v1", "https://b.example/v1/", "/v1"]
    assert resolve_target("http://svc:8080", servers)[0] == "http://svc:8080/v1"


def write_suite(tmp_path: Path) -> Path:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "test_api.py").write_text(
        "def test_a(hermetic_client):\n"
        "    assert hermetic_client.get('/pet/1').status_code == 200\n"
    )
    return suite


def run(tmp_path: Path, target: str) -> tuple[str, str, str]:
    """The run's output, the target it recorded and the URL its test called."""
    result = runner.invoke(
        app,
        [
            "run", str(write_suite(tmp_path)), "--target", target, "--service", "svc",
            "--spec", str(PETSTORE), "--no-auth", "--history-dir", str(tmp_path / "h"),
        ],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    store = FileRunStore(tmp_path / "h")
    (summary,) = store.list()
    record = store.get(summary.service, summary.run_id)
    return result.output, record.target, record.results[0].exchanges[0].url


def test_a_run_calls_the_service_under_the_specs_base_path_and_says_so(
    server: str, tmp_path: Path
) -> None:
    output, target, called = run(tmp_path, server)
    assert "target: using the base path /api/v3 from the spec's servers" in output
    assert target == f"{server}/api/v3"
    assert called == f"{server}/api/v3/pet/1"


def test_a_run_given_a_bare_slash_calls_the_root(server: str, tmp_path: Path) -> None:
    output, target, called = run(tmp_path, f"{server}/")
    assert "target:" not in output
    assert (target, called) == (f"{server}/", f"{server}/pet/1")
