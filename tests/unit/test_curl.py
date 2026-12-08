from __future__ import annotations

import os
import shlex
import subprocess

import pytest

from hermetic.contract.record import Exchange
from hermetic.redact import REDACTED
from hermetic.report.curl import build_curl


def _exchange(**overrides: object) -> Exchange:
    fields: dict[str, object] = {
        "method": "POST",
        "url": "http://svc/pets",
        "request_headers": {"content-type": "application/json", "host": "svc"},
        "request_body": '{"name": "it\'s"}',
        "status_code": 500,
        "response_headers": {},
        "response_body": None,
        "duration_ms": 1.0,
    }
    fields.update(overrides)
    return Exchange.model_validate(fields)


def test_curl_has_method_headers_body_and_url() -> None:
    command = build_curl(_exchange())
    argv = shlex.split(command)
    assert argv[:2] == ["curl", "-sS"]
    assert argv[argv.index("-X") + 1] == "POST"
    assert "content-type: application/json" in argv
    assert argv[argv.index("--data-raw") + 1] == '{"name": "it\'s"}'
    assert argv[-1] == "http://svc/pets"
    assert not any(part.lower().startswith("host:") for part in argv)


def test_redacted_header_becomes_an_expandable_placeholder() -> None:
    command = build_curl(
        _exchange(request_headers={"Authorization": REDACTED}, request_body=None, method="GET")
    )
    assert "-H 'Authorization: '\"$AUTHORIZATION\"" in command
    assert "--data-raw" not in command


def test_headers_whose_names_read_as_one_variable_get_one_each() -> None:
    headers = {"api_key_2": REDACTED, "api_key": REDACTED, "api-key": REDACTED, "API.KEY": REDACTED}
    command = build_curl(_exchange(request_headers=headers, request_body=None, method="GET"))
    environ = {"API_KEY_2": "two", "API_KEY": "under", "API_KEY_3": "dash", "API_KEY_4": "dot"}
    argv = _argv(command, **environ)
    assert [argv[i + 1] for i, part in enumerate(argv) if part == "-H"] == [
        "api_key_2: two",
        "api_key: under",
        "api-key: dash",
        "API.KEY: dot",
    ]


def _argv(command: str, **environ: str) -> list[str]:
    """The arguments a POSIX shell gives curl for `command`, with `environ` set."""
    show = 'for a in "$@"; do printf "%s\\0" "$a"; done'
    result = subprocess.run(
        ["sh", "-c", f"set -- {command}; {show}"],
        env={"PATH": os.environ["PATH"], **environ},
        capture_output=True,
        check=True,
        text=True,
    )
    return result.stdout.split("\0")[:-1]


@pytest.mark.parametrize(
    ("name", "variable"),
    [
        ("api_key", "API_KEY"),  # Swagger Petstore's, which api-key would not reach
        ('X-A"b$(x)', "X_A_B_X"),  # cannot break out of the quotes
        ("x'`|$!#&*^~%+.", "X"),  # every RFC 9110 token character a shell reads
        ("$$$", "SECRET"),  # unnameable: the placeholder falls back
    ],
)
def test_a_redacted_header_keeps_its_name_and_reads_its_value_from_a_variable(
    name: str, variable: str
) -> None:
    command = build_curl(_exchange(request_headers={name: REDACTED}, request_body=None))
    argv = _argv(command, **{variable: "the-credential"})
    assert argv[argv.index("-H") + 1] == f"{name}: the-credential"


def test_an_incomplete_body_is_not_replayed() -> None:
    command = build_curl(
        _exchange(request_body="<9 bytes of binary data>", request_body_complete=False)
    )
    assert "--data-raw" not in command
    assert command.endswith("not reproduced here")


def test_placeholders_never_start_with_a_digit() -> None:
    command = build_curl(_exchange(request_headers={"1-Token": REDACTED}, request_body=None))
    assert "'1-Token: '\"$H_1_TOKEN\"" in command


def test_names_that_read_alike_are_numbered_and_a_repeated_name_keeps_its_variable() -> None:
    names = ["api_key", "api-key", "API-KEY", "api.key", "api-key-2"]
    command = build_curl(_exchange(request_headers=dict.fromkeys(names, "[REDACTED]")))
    found = [part.split('"')[0].lstrip("$") for part in command.split('"$')[1:]]
    assert found == ["API_KEY", "API_KEY_2", "API_KEY_2", "API_KEY_3", "API_KEY_2_2"]
