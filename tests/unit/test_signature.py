"""The error a service logged, reduced to a line that failures hitting the same error share."""

from __future__ import annotations

import json

import pytest

from hermetic.contract.record import LineMark, LogExcerpt
from hermetic.logs.signature import (
    MAX_LINE_CHARS,
    MAX_SIGNATURE_CHARS,
    error_signature,
    normalize,
)


def excerpt(*lines: str, marks: list[LineMark] | None = None) -> LogExcerpt:
    return LogExcerpt(source="docker:api", text="\n".join(lines), marks=marks or [])


def sig(*lines: str) -> str | None:
    return error_signature([excerpt(*lines)], "t.py::t")


JAVA = [
    "ERROR ExceptionControllerAdvice - Unexpected error at POST /api/owners",
    "org.springframework.http.converter.HttpMessageNotReadableException: JSON parse error: "
    "Cannot deserialize value of type `java.lang.String` from Array value",
    "\tat org.springframework.http.converter.Reader.read(Reader.java:363)",
    "Caused by: com.fasterxml.jackson.databind.exc.MismatchedInputException: x",
]

PYTHON = [
    "ERROR:    Exception in ASGI application",
    "Traceback (most recent call last):",
    '  File "/app/h.py", line 498, in send',
    '    raise RuntimeError("Invalid HTTP header name.")',
    "    ^^^^^^^^^^^^^^^^",
    "RuntimeError: Invalid HTTP header name.",
]


def test_an_exception_line_gives_its_name_without_package_or_message() -> None:
    assert sig(*JAVA) == "HttpMessageNotReadableException"
    assert sig(*PYTHON) == "RuntimeError"
    assert sig("java.lang.NullPointerException") == "NullPointerException"
    assert sig("Outer$InnerError: boom") == "Outer$InnerError"
    assert sig("ERROR handled", "Exception: boom") == "Exception"  # `raise Exception(...)`
    assert sig("builtins.Error") == "Error"


def test_control_characters_a_json_line_decodes_stay_escaped() -> None:
    line = json.dumps({"level": "error", "msg": "\x1b]0;owned\x07 \x1b[2J failed"})
    found = sig(line)
    assert found is not None and found.isprintable() and found.endswith("failed")


def test_a_line_that_only_mentions_an_exception_is_not_one() -> None:
    assert sig("    raise ValueError('x')", "INFO handled IOException: retrying") is None


def test_a_json_line_at_error_level_gives_its_message_and_error() -> None:
    line = json.dumps(
        {
            "level": "error",
            "msg": "writing file failed",
            "error": "open /data/ad220853c67b1da1828d47b76d02c709f52b042d: no such file",
        }
    )
    assert sig(line) == "writing file failed: open <path>: no such file"
    assert sig(json.dumps({"severity": "CRITICAL", "message": "disk 92% full"})) == (
        "disk <n>% full"
    )


@pytest.mark.parametrize(
    "line",
    [
        json.dumps({"level": "info", "msg": "fine"}),
        json.dumps({"level": 50, "msg": "numeric level"}),
        json.dumps({"level": "error"}),
        json.dumps(["level", "error"]),
        "{not json",
    ],
)
def test_a_json_line_without_an_error_message_gives_nothing(line: str) -> None:
    assert sig(line) is None


def test_a_plain_line_at_error_level_is_read_from_after_the_level() -> None:
    assert sig("2026-12-02 10:00:00 [main] ERROR Db - pool exhausted after 30s") == (
        "Db - pool exhausted after <n>s"
    )
    assert sig("[FATAL] out of memory") == "out of memory"
    assert sig('ts=1 level=error msg="cache miss for user 42" key=a') == "cache miss for user <n>"
    assert sig("ts=1 level=error msg=timeout key=a") == "timeout"
    assert sig("ts=1 level=error caller=x.go") == "caller=x.go"


def test_a_lower_case_level_word_in_running_text_is_not_a_level() -> None:
    assert sig("INFO counted 3 error responses", "level=info msg=ok", "ERROR") is None


def test_error_level_wins_over_warning_and_an_exception_over_both() -> None:
    warn = json.dumps({"level": "warn", "msg": "slow"})
    error = "ERROR store failed"
    assert sig(warn) == "slow"
    assert sig("WARNING: retrying") == "retrying"
    assert sig(warn, error) == "store failed"
    assert sig(warn, error, "x.y.TimeoutError") == "TimeoutError"


def test_lines_of_another_tests_trace_are_passed_over_and_its_own_kept() -> None:
    lines = ["ERROR the other fault", "ERROR its own fault"]
    marks = [LineMark(line=0, test_id="t.py::other"), LineMark(line=1, test_id="t.py::t")]
    assert error_signature([excerpt(*lines, marks=marks)], "t.py::t") == "its own fault"


def test_a_long_line_is_not_parsed_and_no_line_gives_none() -> None:
    assert sig("ERROR " + "x" * MAX_LINE_CHARS) is None
    assert error_signature([], "t") is None
    assert sig("INFO all good", "") is None


def test_a_line_that_normalizes_to_nothing_is_passed_over() -> None:
    assert sig("ERROR ...") is None
    assert sig("ERROR ...", "ERROR store failed") == "store failed"


def test_a_json_line_too_deep_to_parse_gives_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    def deep(_: str) -> object:
        raise RecursionError

    monkeypatch.setattr("hermetic.logs.signature.json.loads", deep)
    assert sig(json.dumps({"level": "error", "msg": "x"})) is None


def test_normalizing_strips_what_differs_between_requests() -> None:
    assert normalize("bad 'abc' and \"x\" and `y` at https://h/p?q=1 on /api/owners/7") == (
        'bad "…" and "…" and "…" at <url> on <path>'
    )
    assert normalize("user 3fa85f64-5717-4562-b3fc-2c963f66afa6 row 0x1F hash ab12cd34") == (
        "user <id> row <id> hash <id>"
    )
    assert normalize("  many   spaces.  ") == "many spaces"
    assert normalize("deadbeef cafe 123456") == "deadbeef cafe <n>"


def test_a_signature_is_bounded() -> None:
    long = normalize("word " * 100)
    assert len(long) == MAX_SIGNATURE_CHARS and long.endswith("…")
