from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from importlib.metadata import EntryPoint
from pathlib import Path

import pytest

import hermetic.logs
from hermetic.history import TestResult
from hermetic.logs import (
    BUILTIN_LOG_SOURCES,
    DockerLogs,
    LogLine,
    LogRead,
    LogSourceError,
    attach_logs,
    load_log_sources,
)
from hermetic.logs.attach import MAX_LOG_CHARS, MAX_LOG_LINES, MAX_TESTS_WITH_LOGS
from hermetic.logs.docker import MAX_READ_BYTES, Output, read_output
from hermetic.redact import REDACTED, Secrets

START = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
END = START + timedelta(seconds=2)


def result(status: str = "failed", *, name: str = "t", timed: bool = True) -> TestResult:
    return TestResult.model_validate(
        {
            "test_id": f"test_api.py::{name}",
            "operation_id": None,
            "status": status,
            "duration_ms": 2000.0,
            "message": None,
            "exchanges": [],
            "curl": None,
            "started_at": START.isoformat() if timed else None,
            "finished_at": END.isoformat() if timed else None,
        }
    )


class FakeSource:
    def __init__(
        self,
        lines: list[LogLine] | None = None,
        error: Exception | None = None,
        *,
        truncated: bool = False,
    ) -> None:
        self.lines = lines or []
        self.error = error
        self.truncated = truncated
        self.calls: list[tuple[datetime, datetime]] = []

    def read(self, since: datetime, until: datetime) -> LogRead:
        self.calls.append((since, until))
        if self.error is not None:
            raise self.error
        return LogRead(self.lines, truncated=self.truncated)


def at(seconds: float, text: str) -> LogLine:
    return LogLine(START + timedelta(seconds=seconds), text)


# --- putting logs on failing tests ---


def test_only_failed_and_errored_tests_with_times_get_logs() -> None:
    source = FakeSource([at(1, "boom")])
    results = [
        result("passed", name="ok"),
        result("failed", name="bad"),
        result("error", name="broken"),
        result("skipped", name="skip"),
        result("failed", name="check", timed=False),  # a response check: it has no times
    ]
    attached = attach_logs(results, {"docker:api": source}, set())
    assert [len(r.logs) for r in attached] == [0, 1, 1, 0, 0]
    (excerpt,) = attached[1].logs
    assert (excerpt.source, excerpt.text, excerpt.truncated, excerpt.error) == (
        "docker:api",
        "boom",
        False,
        None,
    )
    assert len(source.calls) == 2


def test_without_sources_results_are_unchanged() -> None:
    results = [result("failed")]
    assert attach_logs(results, {}, set()) == results


def test_the_window_is_the_test_plus_a_moment_and_lines_outside_it_are_dropped() -> None:
    source = FakeSource(
        [
            at(-0.5, "the test before"),
            at(0, "first"),
            LogLine(None, "  a line with no time is kept"),
            at(2.9, "just after the response"),
            at(3.5, "the test after"),
        ]
    )
    (attached,) = attach_logs([result()], {"docker:api": source}, set())
    assert source.calls == [(START, END + timedelta(seconds=1))]
    assert attached.logs[0].text == (
        "first\n  a line with no time is kept\njust after the response"
    )


def _at(result_: TestResult, start: float, end: float) -> TestResult:
    """The same result, run from `start` to `end` seconds after START."""
    times = {
        "started_at": (START + timedelta(seconds=start)).isoformat(),
        "finished_at": (START + timedelta(seconds=end)).isoformat(),
    }
    return result_.model_copy(update=times)


def test_the_moment_after_a_test_ends_when_the_next_test_starts() -> None:
    # In a suite whose tests take milliseconds, a whole second after one of them holds the
    # lines of the tests that ran next.
    source = FakeSource([at(0.01, "mine"), at(0.03, "traceback"), at(0.05, "the next test's")])
    results = [
        _at(result("passed", name="before"), -1.0, -0.5),
        _at(result("failed", name="quick"), 0.0, 0.02),
        _at(result("passed", name="next"), 0.04, 0.06),
        _at(result("failed", name="last"), 5.0, 5.5),
    ]
    attached = attach_logs(results, {"docker:api": source}, set())
    assert source.calls == [
        (START, START + timedelta(seconds=0.04)),  # up to the next test, not a second on
        (START + timedelta(seconds=5), START + timedelta(seconds=6.5)),  # nothing follows it
    ]
    assert attached[1].logs[0].text == "mine\ntraceback"


def test_a_test_that_starts_later_than_the_moment_does_not_shorten_it() -> None:
    source = FakeSource()
    results = [_at(result(name="slow suite"), 0.0, 2.0), _at(result("passed"), 10.0, 11.0)]
    attach_logs(results, {"docker:api": source}, set())
    assert source.calls == [(START, START + timedelta(seconds=3))]


def test_every_source_is_read_for_a_failing_test() -> None:
    sources = {"docker:api": FakeSource([at(1, "api")]), "docker:worker": FakeSource()}
    (attached,) = attach_logs([result()], sources, set())
    assert [(e.source, e.text) for e in attached.logs] == [
        ("docker:api", "api"),
        ("docker:worker", ""),
    ]


def test_known_secrets_are_masked_and_control_characters_escaped() -> None:
    source = FakeSource([at(1, "token=HUNTER2SECRET"), at(1, "\x1b[31mred\x1b[0m\ttab")])
    (attached,) = attach_logs([result()], {"docker:api": source}, {"HUNTER2SECRET"})
    # a tab is kept: a stack trace indents with it, and it cannot start a control sequence
    assert attached.logs[0].text == f"token={REDACTED}\n\\x1b[31mred\\x1b[0m\ttab"


def test_learned_values_are_masked_in_log_lines_short_ones_as_words() -> None:
    lines = [at(1, "login wrong for pw hunter2hunter2x"), at(1, "wrongly: 12345 phone 123456")]
    secrets = Secrets(credentials={"k9Zq"}, learned={"wrong", "hunter2hunter2", "12345"})
    (attached,) = attach_logs([result()], {"docker:api": FakeSource(lines)}, secrets)
    assert attached.logs[0].text == (
        f"login {REDACTED} for pw {REDACTED}x\nwrongly: {REDACTED} phone 123456"
    )


def test_a_stack_trace_keeps_its_indentation() -> None:
    trace = [
        at(1, "java.lang.IllegalStateException: boom"),
        at(1, "\tat com.example.Api.get(Api.java:42)"),
        at(1, "\t... 12 common frames omitted\x07"),
    ]
    (attached,) = attach_logs([result()], {"docker:api": FakeSource(trace)}, set())
    assert attached.logs[0].text == (
        "java.lang.IllegalStateException: boom\n"
        "\tat com.example.Api.get(Api.java:42)\n"
        "\t... 12 common frames omitted\\x07"
    )


def test_a_run_keeps_a_bounded_amount_of_log_text(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("hermetic.logs.attach.MAX_RUN_LOG_BYTES", 25)
    source = FakeSource([at(1, "0123456789")])
    results = [result(name=f"t{n}") for n in range(5)]
    attached = attach_logs(results, {"docker:api": source}, set())
    # ten characters a test: the third takes the total past the limit, the rest are not read
    assert len(source.calls) == 3
    assert [r.logs[0].text for r in attached] == ["0123456789"] * 3 + ["", ""]
    assert all("of logs a run keeps are used up" in (r.logs[0].error or "") for r in attached[3:])


def test_the_amount_a_run_keeps_is_counted_in_bytes(monkeypatch: pytest.MonkeyPatch) -> None:
    # ten characters, twenty bytes as UTF-8: the limit is on what the record holds
    monkeypatch.setattr("hermetic.logs.attach.MAX_RUN_LOG_BYTES", 25)
    source = FakeSource([at(1, "é" * 10)])
    attach_logs([result(name=f"t{n}") for n in range(5)], {"docker:api": source}, set())
    assert len(source.calls) == 2


def test_only_the_last_lines_are_kept() -> None:
    lines = [at(1, f"line {n}") for n in range(MAX_LOG_LINES + 5)]
    (attached,) = attach_logs([result()], {"docker:api": FakeSource(lines)}, set())
    (excerpt,) = attached.logs
    kept = excerpt.text.split("\n")
    assert excerpt.truncated
    assert (len(kept), kept[0], kept[-1]) == (MAX_LOG_LINES, "line 5", f"line {MAX_LOG_LINES + 4}")


def test_a_long_excerpt_is_cut_at_the_start_of_a_line() -> None:
    lines = [at(1, f"{n:03d} " + "x" * 996) for n in range(100)]
    (attached,) = attach_logs([result()], {"docker:api": FakeSource(lines)}, set())
    (excerpt,) = attached.logs
    assert excerpt.truncated and len(excerpt.text) <= MAX_LOG_CHARS
    assert excerpt.text.startswith("068 ") and excerpt.text.endswith("x")


def test_one_line_longer_than_the_limit_keeps_its_end() -> None:
    source = FakeSource([at(1, "a" * MAX_LOG_CHARS + "the end")])
    (attached,) = attach_logs([result()], {"docker:api": source}, set())
    (excerpt,) = attached.logs
    assert excerpt.truncated and len(excerpt.text) == MAX_LOG_CHARS
    assert excerpt.text.endswith("the end")


def test_a_secret_is_masked_before_the_cut_by_size() -> None:
    # the cut lands inside the secret: it must already be masked by then
    secret = "S" * 40
    source = FakeSource([at(1, secret + "y" * (MAX_LOG_CHARS - 20))])
    (attached,) = attach_logs([result()], {"docker:api": source}, {secret})
    assert "S" not in attached.logs[0].text.replace(REDACTED, "")


def test_logs_are_read_for_a_bounded_number_of_failing_tests() -> None:
    source = FakeSource([at(1, "x")])
    results = [result(name=f"t{n}") for n in range(MAX_TESTS_WITH_LOGS + 2)]
    attached = attach_logs(results, {"docker:api": source}, set())
    assert len(source.calls) == MAX_TESTS_WITH_LOGS
    assert attached[MAX_TESTS_WITH_LOGS - 1].logs[0].text == "x"
    for late in attached[MAX_TESTS_WITH_LOGS:]:
        (excerpt,) = late.logs
        assert excerpt.text == ""
        assert excerpt.error == f"logs are kept for the first {MAX_TESTS_WITH_LOGS} failing tests"


def test_a_source_that_fails_is_noted_and_does_not_fail_the_run() -> None:
    sources = {
        "docker:api": FakeSource(error=LogSourceError("no such container\x07 HUNTER2SECRET")),
        "docker:worker": FakeSource(error=RuntimeError()),
        "docker:db": FakeSource([at(1, "fine")]),
    }
    (attached,) = attach_logs([result()], sources, {"HUNTER2SECRET"})
    assert [(e.text, e.error) for e in attached.logs] == [
        ("", f"no such container\\x07 {REDACTED}"),
        ("", "RuntimeError"),
        ("fine", None),
    ]


def test_a_source_that_failed_is_not_asked_again_for_later_tests() -> None:
    # one that hangs would otherwise hold the run for its timeout once per failing test
    broken = FakeSource(error=LogSourceError("docker did not finish within 10 seconds"))
    fine = FakeSource([at(1, "fine")])
    results = [result(name="first"), result(name="second"), result(name="third")]
    attached = attach_logs(results, {"docker:api": broken, "docker:db": fine}, set())
    assert (len(broken.calls), len(fine.calls)) == (1, 3)
    assert [r.logs[0].error for r in attached] == [
        "docker did not finish within 10 seconds",
        "this source failed earlier in the run and was not asked again",
        "this source failed earlier in the run and was not asked again",
    ]
    assert [r.logs[1].text for r in attached] == ["fine", "fine", "fine"]


def test_an_error_that_quotes_the_service_is_masked_before_it_is_cut() -> None:
    # the cut lands inside the secret: it must already be masked by then
    secret = "S" * 40
    source = FakeSource(error=LogSourceError("e" * 290 + secret))
    (attached,) = attach_logs([result()], {"docker:api": source}, {secret})
    assert attached.logs[0].error == ("e" * 290 + REDACTED)[:300]


def test_a_cut_the_source_made_is_said_on_the_excerpt() -> None:
    source = FakeSource([at(1, "the end")], truncated=True)
    (attached,) = attach_logs([result()], {"docker:api": source}, set())
    assert (attached.logs[0].text, attached.logs[0].truncated) == ("the end", True)


def test_a_source_that_returns_a_time_without_a_zone_is_noted() -> None:
    source = FakeSource([LogLine(datetime(2026, 1, 1, 12, 0, 1), "naive")])
    (attached,) = attach_logs([result()], {"x:y": source}, set())
    assert attached.logs[0].text == "" and "offset-naive" in (attached.logs[0].error or "")


# --- naming sources ---


class Recorded:
    made: list[str] = []  # noqa: RUF012

    def __init__(self, where: str) -> None:
        Recorded.made.append(where)

    def read(self, since: datetime, until: datetime) -> LogRead:
        return LogRead([])


def broken_factory(where: str) -> Recorded:
    raise RuntimeError(f"cannot reach {where}\x1b[2J")


def _entry_points(*eps: EntryPoint) -> object:
    return lambda group: [ep for ep in eps if ep.group == group]


@pytest.fixture
def fake_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    """The `docker` kind without a daemon."""
    Recorded.made = []
    monkeypatch.setitem(BUILTIN_LOG_SOURCES, "docker", Recorded)


def test_builtin_kinds() -> None:
    assert set(BUILTIN_LOG_SOURCES) == {"docker"}
    assert hermetic.logs.BUILTIN_LOG_SOURCES["docker"] is DockerLogs


def test_sources_are_keyed_by_kind_and_place(fake_docker: None) -> None:
    sources = load_log_sources(["docker=api", "docker=worker.1"])
    assert list(sources) == ["docker:api", "docker:worker.1"]
    assert Recorded.made == ["api", "worker.1"]
    assert load_log_sources([]) == {}


@pytest.mark.parametrize("value", ["docker", "=api", "docker="])
def test_a_value_that_is_not_kind_and_place_is_refused(value: str, fake_docker: None) -> None:
    with pytest.raises(LogSourceError, match="expects KIND=WHERE"):
        load_log_sources([value])


@pytest.mark.parametrize("where", ["a\nb", "x" * 201])
def test_a_place_that_cannot_be_shown_is_refused(where: str, fake_docker: None) -> None:
    with pytest.raises(LogSourceError, match="printable and at most 200"):
        load_log_sources([f"docker={where}"])
    assert Recorded.made == []


def test_a_source_given_twice_is_refused(fake_docker: None) -> None:
    with pytest.raises(LogSourceError, match="docker=api was given twice"):
        load_log_sources(["docker=api", "docker=api"])


def test_an_unknown_kind_lists_the_available_ones(monkeypatch: pytest.MonkeyPatch) -> None:
    ep = EntryPoint("kube", f"{__name__}:Recorded", "hermetic.logs")
    monkeypatch.setattr("hermetic.logs.sources.entry_points", _entry_points(ep))
    with pytest.raises(LogSourceError, match=r"unknown log source 'nope' \(available: docker, k"):
        load_log_sources(["nope=x"])


def test_third_party_kinds_load_through_entry_points(monkeypatch: pytest.MonkeyPatch) -> None:
    Recorded.made = []
    ep = EntryPoint("kube", f"{__name__}:Recorded", "hermetic.logs")
    monkeypatch.setattr("hermetic.logs.sources.entry_points", _entry_points(ep))
    sources = load_log_sources(["kube=ns/pod"])
    assert list(sources) == ["kube:ns/pod"] and Recorded.made == ["ns/pod"]


def test_a_third_party_kind_cannot_replace_a_builtin(
    fake_docker: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    ep = EntryPoint("docker", f"{__name__}:broken_factory", "hermetic.logs")
    monkeypatch.setattr("hermetic.logs.sources.entry_points", _entry_points(ep))
    assert isinstance(load_log_sources(["docker=api"])["docker:api"], Recorded)


def test_a_kind_that_fails_to_import_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    ep = EntryPoint("kube", "no_such_module_xyz:Source", "hermetic.logs")
    monkeypatch.setattr("hermetic.logs.sources.entry_points", _entry_points(ep))
    with pytest.raises(LogSourceError, match="'kube' failed to load"):
        load_log_sources(["kube=x"])


def test_what_a_plugin_says_when_it_fails_is_escaped_and_kept_short(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Loud:
        name = "kube"

        def load(self) -> object:
            raise ImportError("\x1b[2J" + "x" * 400)

    monkeypatch.setattr("hermetic.logs.sources.entry_points", lambda group: [Loud()])
    with pytest.raises(LogSourceError) as raised:
        load_log_sources(["kube=x"])
    assert str(raised.value) == "log source 'kube' failed to load: \\x1b[2J" + "x" * 293


def test_a_factory_that_raises_is_an_error(monkeypatch: pytest.MonkeyPatch) -> None:
    ep = EntryPoint("kube", f"{__name__}:broken_factory", "hermetic.logs")
    monkeypatch.setattr("hermetic.logs.sources.entry_points", _entry_points(ep))
    # what the factory's tool said goes to a terminal: its control characters are escaped
    with pytest.raises(LogSourceError) as raised:
        load_log_sources(["kube=x"])
    assert str(raised.value) == ("log source 'kube' could not be created: cannot reach x\\x1b[2J")


# --- the docker source ---


class FakeReader:
    """Stands in for the Docker CLI: answers `inspect` and `logs` with canned output."""

    def __init__(self, logs: Output | None = None, *, exists: bool = True) -> None:
        self.logs = logs or Output(0, "", False)
        self.exists = exists
        self.calls: list[list[str]] = []

    def __call__(self, argv: Sequence[str], *, limit: int, timeout: float) -> Output:
        assert limit == MAX_READ_BYTES and timeout > 0
        self.calls.append(list(argv))
        if argv[1] == "container":
            if self.exists:
                return Output(0, "0123abcd\n", False)
            return Output(1, "Error response from daemon: No such container: api\x07\n", False)
        return self.logs


def test_the_container_is_looked_up_when_the_source_is_made() -> None:
    reader = FakeReader()
    DockerLogs("api", reader)
    assert reader.calls == [["docker", "container", "inspect", "--format", "{{.Id}}", "api"]]


def test_a_missing_container_stops_the_run_with_what_docker_said() -> None:
    with pytest.raises(LogSourceError, match=r"no container 'api': .*No such container: api\\x07"):
        DockerLogs("api", FakeReader(exists=False))


@pytest.mark.parametrize("name", ["", "-rm", "--help", "a b", "api;id", "a/b", "x" * 256])
def test_a_name_that_could_be_an_option_or_more_is_refused_before_docker_runs(name: str) -> None:
    reader = FakeReader()
    with pytest.raises(LogSourceError, match="letters, digits"):
        DockerLogs(name, reader)
    assert reader.calls == []


def test_logs_are_read_for_the_window_with_their_times() -> None:
    reader = FakeReader(
        Output(
            0,
            "2026-01-01T12:00:00.123456789Z GET /pets 500\n"
            "2026-01-01T12:00:00.200000000Z Traceback (most recent call last):\n"
            "2026-01-01T12:00:00.200000001Z \n"
            "not a time, so kept whole\n"
            "2026-01-01 a date with no zone is not a time either\n",
            False,
        )
    )
    window = DockerLogs("api", reader).read(START, END)
    lines = window.lines
    assert not window.truncated
    assert reader.calls[-1] == [
        "docker", "logs", "--timestamps",
        "--since", "2026-01-01T12:00:00.000000Z",
        "--until", "2026-01-01T12:00:02.000000Z",
        "api",
    ]  # fmt: skip
    assert lines == [
        LogLine(datetime(2026, 1, 1, 12, 0, 0, 123456, tzinfo=UTC), "GET /pets 500"),
        LogLine(
            datetime(2026, 1, 1, 12, 0, 0, 200000, tzinfo=UTC),
            "Traceback (most recent call last):",
        ),
        LogLine(datetime(2026, 1, 1, 12, 0, 0, 200000, tzinfo=UTC), ""),
        LogLine(None, "not a time, so kept whole"),
        LogLine(None, "2026-01-01 a date with no zone is not a time either"),
    ]


def test_a_line_is_only_ended_by_a_line_feed() -> None:
    # a progress bar's carriage return, or a form feed, is part of the line the container printed
    reader = FakeReader(
        Output(
            0, "2026-01-01T12:00:00Z 10%\r50%\x0c100%\x85done\n2026-01-01T12:00:01Z next\n", False
        )
    )
    assert DockerLogs("api", reader).read(START, END).lines == [
        LogLine(START, "10%\r50%\x0c100%\x85done"),
        LogLine(START + timedelta(seconds=1), "next"),
    ]
    assert DockerLogs("api", FakeReader(Output(0, "", False))).read(START, END).lines == []


def test_the_window_is_given_to_docker_in_utc() -> None:
    reader = FakeReader()
    paris = datetime.fromisoformat("2026-01-01T13:00:00.5+01:00")
    DockerLogs("api", reader).read(paris, paris)
    assert reader.calls[-1][4] == "2026-01-01T12:00:00.500000Z"


def test_a_failed_read_says_what_docker_said() -> None:
    source = DockerLogs("api", FakeReader(Output(1, "Error: cannot read logs\n", False)))
    with pytest.raises(LogSourceError, match="docker logs failed: Error: cannot read logs"):
        source.read(START, END)
    silent = DockerLogs("api", FakeReader(Output(125, "", False)))
    with pytest.raises(LogSourceError, match="docker logs failed: exit code 125"):
        silent.read(START, END)


def test_a_failed_read_hands_over_the_whole_last_line_for_masking() -> None:
    # After a failure the last line can be the container's own: it is not cut here, so a
    # credential in it still matches when the excerpt is masked.
    secret = "S" * 40
    printed = "2026-01-01T12:00:00Z started\n" + "x" * 290 + secret + "\n"
    source = DockerLogs("api", FakeReader(Output(1, printed, False)))
    with pytest.raises(LogSourceError) as raised:
        source.read(START, END)
    assert str(raised.value) == "docker logs failed: " + "x" * 290 + secret
    (attached,) = attach_logs([result()], {"docker:api": source}, {secret})
    assert "S" not in (attached.logs[0].error or "").replace(REDACTED, "")


def test_output_over_the_limit_keeps_the_end_and_says_lines_were_left_out() -> None:
    reader = FakeReader(
        Output(0, "d of a line cut in the middle\n2026-01-01T12:00:01Z the end\n", True)
    )
    assert DockerLogs("api", reader).read(START, END) == LogRead(
        [LogLine(START + timedelta(seconds=1), "the end")], truncated=True
    )


# --- the real reader ---


def test_read_output_keeps_both_streams_in_order() -> None:
    output = read_output(["sh", "-c", "echo out; echo err >&2; exit 3"], limit=100, timeout=10)
    assert output == Output(3, "out\nerr\n", False)


def test_read_output_keeps_the_end_of_more_than_the_limit() -> None:
    # more than one chunk is printed, so the end is kept across reads and not only within one
    script = "i=0; while [ $i -lt 20000 ]; do echo line-$i; i=$((i+1)); done; exit 4"
    output = read_output(["sh", "-c", script], limit=30, timeout=30)
    assert output == Output(4, "e-19997\nline-19998\nline-19999\n", True)


def test_read_output_of_exactly_the_limit_is_whole() -> None:
    output = read_output(["printf", "12345"], limit=5, timeout=10)
    assert output == Output(0, "12345", False)


def test_read_output_stops_a_command_that_prints_without_end() -> None:
    with pytest.raises(LogSourceError, match="did not finish"):
        read_output(["yes"], limit=10, timeout=0.2)


def test_read_output_replaces_bytes_that_are_not_text() -> None:
    output = read_output(["printf", r"\377ok"], limit=100, timeout=10)
    assert output.text == "�ok"


def test_read_output_times_out() -> None:
    with pytest.raises(LogSourceError, match="did not finish within 0 seconds"):
        read_output(["sleep", "5"], limit=100, timeout=0.1)


def test_read_output_without_docker() -> None:
    with pytest.raises(LogSourceError, match="not installed"):
        read_output(["hermetic-no-such-binary"], limit=100, timeout=10)


def test_read_output_with_something_that_cannot_run(tmp_path: Path) -> None:
    script = tmp_path / "docker"
    script.write_text("not a program")
    with pytest.raises(LogSourceError, match="cannot run docker"):
        read_output([str(script)], limit=100, timeout=10)


def test_read_output_never_uses_a_shell() -> None:
    output = read_output(["echo", "a; echo b"], limit=100, timeout=10)
    assert output.text == "a; echo b\n"
