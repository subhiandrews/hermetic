"""A restart run: the profile, the container that is killed and started, and the command."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Sequence
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner, Result

from hermetic import cli
from hermetic.contract.load import LoadBucket, LoadRun
from hermetic.history import open_load_store
from hermetic.load import chaos, command
from hermetic.load.chaos import Chaos, ChaosError, DockerContainer, load_chaos_target
from hermetic.load.command import Settings
from hermetic.load.detect import StepResult, Verdict, findings
from hermetic.load.profile import AFTER, BEFORE, DOWN, RAMP, Controller, Step, plan
from hermetic.load.series import StepStats
from hermetic.logs.docker import Output
from hermetic.logs.sources import LogSourceError
from tests.unit.test_load_command import SPEC
from tests.unit.test_load_engine import FakeClock

FIELDS = {"start_rps": 5, "max_rps": 20, "step_seconds": 20, "budget_s": 170, "down_seconds": 10}


def _restart(**overrides: float) -> Any:
    return plan("restart", **{**FIELDS, **overrides})


def test_a_restart_holds_one_rate_before_the_kill_through_it_and_after() -> None:
    built = _restart()
    assert [(s.phase, s.rps, s.seconds) for s in built.levels] == [
        (BEFORE, 20, 20),
        (DOWN, 20, 10),
        *[(AFTER, 20, 20)] * 6,
    ]
    assert built.recovery is None


@pytest.mark.parametrize(
    ("options", "said"),
    [
        ({"stall_s": 20}, "must last longer than 20s"),
        ({"down_seconds": 0.5}, "down for at least a second"),
        ({"max_rps": 0.05, "start_rps": 0.05}, "too low for a window"),
        ({"budget_s": 70}, "2 windows of --step-seconds after the restart"),
    ],
)
def test_a_restart_that_could_say_nothing_is_refused(options: dict[str, float], said: str) -> None:
    with pytest.raises(ValueError, match=said):
        _restart(**options)


@pytest.mark.parametrize(
    ("steps", "why", "phase"),
    [
        ([{"broke": True}], "unhealthy", BEFORE),  # nothing is killed
        ([{"limited": True}], "generator_limit", BEFORE),
        ([{}, {"outage": True}, {"broke": True}, {}], "recovered", AFTER),
        ([{}, {"limited": True}, {"limited": True}], "generator_limit", AFTER),
        ([{}, {}, {"broke": True, "limited": True}, {"outage": True}], "completed", AFTER),
    ],
)
def test_a_restart_ends_when_the_answer_is_known(
    steps: list[dict[str, bool]], why: str, phase: str
) -> None:
    controller = Controller(_restart(budget_s=71))  # two windows after the restart
    given = [controller.next()]
    for said in steps:
        given.append(controller.next(**said))
    assert given[-1] is None and controller.stopped_because == why
    assert given[-2] is not None and given[-2].phase == phase


def _window(phase: str, second: int, broke: tuple[str, ...] = ()) -> StepResult:
    stats = StepStats(sent=10, skipped=0, completed=10, errors={}, p50_ms=1, p95_ms=1, p99_ms=1)
    evidence = ("50.0% errors, over 1.0% (503: 5)",) if broke else ()
    return StepResult(Step(phase, 20, 20), second, stats, Verdict(broke, evidence))


def test_only_a_service_that_is_not_back_at_the_end_is_a_finding() -> None:
    down = [_window(BEFORE, 0), _window(DOWN, 20, ("errors",))]
    assert findings(down, lambda rps: "again") == []  # cut short before the restart
    back = [*down, _window(AFTER, 30, ("errors",)), _window(AFTER, 50)]
    assert findings(back, lambda rps: "again") == []
    starting = [*down, _window(AFTER, 30, ("errors",))]
    assert findings(starting, lambda rps: "again") == []  # cut short during the start-up
    gone = [*starting, _window(AFTER, 50, ("errors",))]
    (found,) = findings(gone, lambda rps: f"again at {rps:g}")
    assert found.kind == "no_recovery" and found.at_second == 30
    assert found.title == "not back within its limits 40s after the restart"
    assert found.evidence == ["50.0% errors, over 1.0% (503: 5)"]
    assert found.repro == "again at 20" and len(found.probable_causes) == 3


class _Docker:
    """Stands in for the `docker` command."""

    def __init__(self, *answers: Output | Exception) -> None:
        self.answers = list(answers)
        self.commands: list[list[str]] = []

    def __call__(self, argv: Sequence[str], *, limit: int, timeout: float) -> Output:
        self.commands.append(list(argv))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _said(text: str, code: int = 0) -> Output:
    return Output(code, text, False)


def test_a_running_container_is_killed_and_started_by_name() -> None:
    docker = _Docker(_said("true|false\n"), _said("api\n"), _said("api\n"))
    container = DockerContainer("api", docker)
    container.kill()
    container.start()
    assert [words[1] for words in docker.commands] == ["inspect", "kill", "start"]
    assert all(words[0] == "docker" and words[-1] == "api" for words in docker.commands)


@pytest.mark.parametrize(
    ("answer", "said"),
    [
        (_said("true|true\n"), "removed when it stops"),
        (_said("false|false\n"), "is not running"),
        (_said("Error: No such object: api\n", 1), "docker inspect failed: Error: No such object"),
        (_said("", 125), "docker inspect failed: exit code 125"),
        (LogSourceError("docker is not installed or not on PATH"), "docker is not installed"),
    ],
)
def test_a_container_that_cannot_be_brought_back_is_refused(
    answer: Output | Exception, said: str
) -> None:
    with pytest.raises(ChaosError, match=said):
        DockerContainer("api", _Docker(answer))


def test_what_is_killed_is_named_as_kind_and_place(monkeypatch: pytest.MonkeyPatch) -> None:
    made: list[str] = []

    def make(where: str) -> _Container:
        made.append(where)
        return _Container()

    monkeypatch.setitem(chaos.BUILTIN, "docker", make)
    load_chaos_target("docker=api")
    assert made == ["api"]
    for value, said in (
        ("docker", "KIND=WHERE"),
        ("docker=a\nb", "must be printable"),
        ("docker=" + "a" * 201, "at most 200"),
        ("pod=api", "'pod' is not known; there is: docker"),
    ):
        with pytest.raises(ChaosError, match=said):
            load_chaos_target(value)
    with pytest.raises(ChaosError, match="a container name or id"):
        DockerContainer("--all", _Docker())  # refused before docker is run


class _Container:
    """A service in a container: what it answers follows what was done to the container."""

    def __init__(
        self,
        *,
        comes_back: bool = True,
        slow_start: int = 0,
        sick: bool = False,
        depends: bool = True,
        fails: str | None = None,
    ) -> None:
        self.comes_back = comes_back
        self.slow_start = slow_start  # requests that still fail after the start
        self.sick = sick  # fails everything after the first request
        self.depends = depends
        self.fails = fails
        self.down = False
        self.calls: list[str] = []
        self.seen = 0

    def kill(self) -> None:
        self.calls.append("kill")
        if self.fails in ("cut", "cut and start"):  # Ctrl-C while docker runs
            raise asyncio.CancelledError
        if self.fails == "kill":
            raise ChaosError("docker kill failed: no")
        self.down = self.depends

    def start(self) -> None:
        self.calls.append("start")
        if self.fails in ("start", "cut and start"):
            raise ChaosError("docker start failed: no")
        self.down = self.down and not self.comes_back

    def answer(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/missing":
            return httpx.Response(404)
        self.seen += 1
        if self.down or (self.sick and self.seen > 1):
            return httpx.Response(503)
        if self.calls[-1:] == ["start"] and self.slow_start > 0:
            self.slow_start -= 1
            return httpx.Response(503)
        return httpx.Response(200)


def _run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, container: _Container, *options: str
) -> tuple[Result, LoadRun | None]:
    monkeypatch.setattr(command, "load_chaos_target", lambda value: container)
    transport = httpx.MockTransport(container.answer)
    monkeypatch.setattr(
        command, "load", partial(command.load, clock=FakeClock(), transport=transport)
    )
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(SPEC))
    arguments = ["load", "--spec", str(spec), "--target", "http://localhost"]
    arguments += ["--profile", "restart", "--chaos", "docker=api", "--down-seconds", "2"]
    arguments += ["--step-seconds", "2", "--budget", "60s", "--max-rps", "10"]
    arguments += ["--history-dir", str(tmp_path / "runs"), "--report-dir", str(tmp_path / "r")]
    result = CliRunner().invoke(cli.app, [*arguments, *options])
    store = open_load_store(tmp_path / "runs")
    listed = store.list_loads(limit=1)
    return result, store.get_load("pets", listed[0].load_id) if listed else None


def test_a_service_that_comes_back_is_recorded_with_how_long_it_took(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    container = _Container(slow_start=5)
    result, saved = _run(monkeypatch, tmp_path, container)
    assert result.exit_code == 0, result.output
    assert saved is not None and container.calls == ["kill", "start"]
    assert (saved.kind, saved.stopped_because, saved.partial) == ("recovery", "recovered", False)
    assert saved.findings == [] and saved.profile.shape == "restart"
    assert "--chaos docker=api --down-seconds 2" in str(saved.profile.command)
    assert "killed docker:api" in result.output and "started docker:api again" in result.output
    assert "the service came back within its limits" in result.output
    killed, failed, last = saved.notes[-3:]
    assert killed == "docker:api was killed 2s into the run and started again at 4s"
    assert failed.startswith("requests failed from 2s to 4s of the run (503: ")
    assert last == "requests stopped failing 1s after the restart"


def test_a_service_that_does_not_come_back_is_a_finding_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _run(monkeypatch, tmp_path, _Container(comes_back=False))
    assert result.exit_code == 1, result.output
    assert saved is not None and saved.stopped_because == "completed"
    (found,) = saved.findings
    assert found.kind == "no_recovery" and "--profile restart" in str(found.repro)
    assert not any("after the restart" in note for note in saved.notes)


def test_a_service_over_its_limits_is_not_killed_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    container = _Container(sick=True)
    result, saved = _run(monkeypatch, tmp_path, container)
    assert result.exit_code == 2, result.output
    assert saved is not None and container.calls == []
    assert (saved.stopped_because, saved.findings) == ("unhealthy", [])
    assert saved.notes[-1].startswith("docker:api was not killed: the run stopped first (100.0%")
    assert "the restart was not seen through" in result.output


def test_a_kill_nothing_notices_is_said(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    result, saved = _run(monkeypatch, tmp_path, _Container(depends=False))
    assert result.exit_code == 0, result.output
    assert saved is not None and saved.stopped_because == "recovered"
    assert saved.notes[-1].startswith("no request failed while docker:api was down")


@pytest.mark.parametrize(
    ("fails", "said", "calls"),
    [
        ("kill", "error: docker kill failed: no", ["kill", "start"]),  # started, in case it died
        ("start", "could not be started again, so it is still down", ["kill", "start", "start"]),
    ],
)
def test_a_container_that_cannot_be_killed_or_started_ends_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, fails: str, said: str, calls: list[str]
) -> None:
    container = _Container(fails=fails)
    result, saved = _run(monkeypatch, tmp_path, container)
    assert result.exit_code == 2 and said in result.output
    assert saved is None and container.calls == calls


def test_a_restart_and_what_it_kills_go_together(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for settings in (Settings("s", "t", shape="restart"), Settings("s", "t", chaos="docker=api")):
        with pytest.raises(ValueError, match="--profile restart needs --chaos docker=NAME"):
            command.make_plan(settings)
    again = command.repro_for(Settings("s", "t", shape="restart", chaos="docker=api"), 50)
    assert again is not None and "--profile restart" in again
    planned: list[float] = []

    def stop(settings: Settings) -> None:
        planned.append(settings.budget_s)
        raise ValueError("enough")

    monkeypatch.setattr(command, "make_plan", stop)
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(SPEC))
    arguments = ["load", "--spec", str(spec), "--target", "http://localhost"]
    CliRunner().invoke(cli.app, [*arguments, "--profile", "restart", "--chaos", "docker=api"])
    assert planned == [180]  # three minutes unless given another budget


def test_a_run_that_ends_while_the_container_is_down_starts_it_again() -> None:
    container = _Container()
    said: list[str] = []
    hook = Chaos(container, "docker:api", said.append)

    async def cut_short() -> None:
        await hook.restore()  # nothing was killed: nothing to do
        await hook.before(Step(RAMP, 1, 1), lambda: 0.0)  # not a step of a restart
        await hook.before(Step(DOWN, 1, 1), lambda: 7.5)
        await hook.restore()

    asyncio.run(cut_short())
    assert container.calls == ["kill", "start"] and said == ["killed docker:api"]
    assert (hook.killed_at, hook.started_at) == (7.5, None)
    buckets = [LoadBucket(second=8, errors={"unreachable": 3})]
    notes = command._restart_notes("docker:api", hook, buckets, [], recovered=False)
    assert notes == [
        "docker:api was killed 7s into the run, which ended while it was down; it was started "
        "again afterwards",
        "requests failed from 8s to 8s of the run (unreachable: 3)",
    ]
    untouched = Chaos(container, "docker:api", said.append)
    assert command._restart_notes("docker:api", untouched, [], [], recovered=False) == [
        "docker:api was not killed: the run stopped first"
    ]


def test_a_kill_cut_short_is_not_said_to_have_not_happened(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    container = _Container(fails="cut")
    result, saved = _run(monkeypatch, tmp_path, container)
    assert result.exit_code == 2, result.output
    assert saved is not None and container.calls == ["kill", "start"]
    assert (saved.stopped_because, saved.partial, saved.findings) == ("interrupted", True, [])
    assert saved.notes[-1] == (
        "docker:api may have been killed as the run stopped; it was started again afterwards"
    )


def test_a_measured_run_whose_container_stays_down_is_kept_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _run(monkeypatch, tmp_path, _Container(fails="cut and start"))
    assert result.exit_code == 1, result.output
    assert "error: docker:api was killed by this run and could not be started" in result.output
    assert saved is not None and saved.partial
    (found,) = saved.findings
    assert found.kind == "still_down" and found.title == "docker:api is still down"
    assert "docker start failed: no" in found.detail
    assert saved.notes[-1].endswith("as the run stopped; it could not be started again")


def test_failures_that_end_before_the_restart_are_not_timed_from_it() -> None:
    hook = Chaos(_Container(), "docker:api", lambda line: None)
    hook.killed_at, hook.started_at = 10.0, 21.0
    buckets = [LoadBucket(second=12, errors={"503": 2})]
    notes = command._restart_notes("docker:api", hook, buckets, [], recovered=True)
    assert notes[-1] == "requests stopped failing before the restart"


def test_an_interrupt_while_the_container_starts_again_waits_for_it() -> None:
    interrupt: list[Any] = []  # what a Ctrl-C does to the run, once it is known

    class Slow(_Container):
        def start(self) -> None:
            interrupt[0]()  # once the start is under way
            time.sleep(0.05)
            super().start()

    container = Slow()
    hook = Chaos(container, "docker:api", lambda line: None)

    async def interrupted() -> str | None:
        running = asyncio.current_task()
        assert running is not None
        loop = asyncio.get_running_loop()
        interrupt.append(lambda: loop.call_soon_threadsafe(running.cancel))
        await hook.before(Step(DOWN, 1, 1), lambda: 1.0)
        return await command._restored(hook)

    assert asyncio.run(interrupted()) is None  # not an error, and not an interrupt either
    assert container.calls == ["kill", "start"] and not container.down
    assert asyncio.run(command._restored(None)) is None
