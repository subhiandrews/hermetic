"""Soak testing: the profile, drift, metrics sources and the command."""

from __future__ import annotations

import json
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner, Result

from hermetic import cli
from hermetic.contract.load import LoadRun
from hermetic.history import open_load_store
from hermetic.load import command, detect, metrics
from hermetic.load.detect import (
    StepResult,
    Verdict,
    conclusive,
    drift_findings,
    findings,
    trend,
)
from hermetic.load.profile import MIN_WINDOWS, SOAK, Controller, Step, plan
from hermetic.load.series import StepStats
from hermetic.logs.docker import Output
from hermetic.logs.sources import LogSourceError
from tests.unit.test_load_command import SPEC

MIB = 1024**2


def _soak(**overrides: Any) -> Any:
    fields = {"start_rps": 5, "max_rps": 100, "step_seconds": 20, "budget_s": 600, **overrides}
    return plan("soak", **fields)


def test_a_soak_holds_the_top_rate_in_windows_for_its_budget() -> None:
    built = _soak()
    assert [(s.phase, s.rps, s.seconds) for s in built.levels[:1]] == [(SOAK, 100, 20)]
    assert len(built.levels) == 29 and built.recovery is None
    assert built.longest_s == 580


@pytest.mark.parametrize(
    ("options", "said"),
    [
        ({"budget_s": 100}, "at least 7 windows"),
        ({"stall_s": 20}, "must last longer than 20s"),
        ({"max_rps": 0.05, "start_rps": 0.05}, "too low for a window"),
    ],
)
def test_a_soak_that_could_say_nothing_is_refused(options: dict[str, float], said: str) -> None:
    with pytest.raises(ValueError, match=said):
        _soak(**options)


@pytest.mark.parametrize(
    ("steps", "why"),
    [
        ([{"outage": True}], "outage"),
        ([{"broke": True}, {"broke": True}], "breakpoint_found"),
        ([{"limited": True}], "generator_limit"),
        ([{"drifted": True}], "drift_confirmed"),
        ([{"broke": True}, {}, {"broke": True}, {}, {}, {}, {}], "completed"),
    ],
)
def test_a_soak_ends_early_only_for_a_reason(steps: list[dict[str, bool]], why: str) -> None:
    controller = Controller(_soak(budget_s=141))
    last: Step | None = controller.next()
    for said in steps:
        last = controller.next(**said)
    assert last is None and controller.stopped_because == why


def _points(values: list[float], every: float = 10) -> list[tuple[float, float]]:
    return [(n * every, v) for n, v in enumerate(values)]


def test_a_steady_rise_after_the_warm_up_is_drift() -> None:
    rising = _points([100 * MIB + n * 5 * MIB for n in range(20)])
    (found,) = drift_findings(rising, [], "hermetic load")
    assert found.kind == "drift" and found.title == "memory kept rising: 120 to 195 MiB"
    assert "30.0 MiB a minute" in found.detail and found.at_second == 40
    assert found.probable_causes[0] == "a memory leak" and found.repro == "hermetic load"
    assert conclusive(rising, [])
    slower = _points([20.0 + n * 10 for n in range(20)])
    (latency,) = drift_findings([], slower, None)
    assert latency.title.startswith("p95 latency kept rising")


@pytest.mark.parametrize(
    "values",
    [
        [100 * MIB] * 20,  # flat
        [100 * MIB + (n % 2) * 60 * MIB for n in range(20)],  # up and down, no line
        [100 * MIB + n * MIB // 4 for n in range(20)],  # too small a rise in itself
        [1000 * MIB + n * MIB for n in range(20)],  # too small a share
        [200 * MIB - n * 5 * MIB for n in range(20)],  # falling
        [100 * MIB, 200 * MIB, 300 * MIB],  # too few to say
    ],
)
def test_what_is_not_a_steady_rise_is_not_drift(values: list[float]) -> None:
    assert drift_findings(_points(values), [], None) == [] and not conclusive(_points(values), [])


def test_the_shortest_soak_can_still_see_latency_drift() -> None:
    rising = _points([20.0 + n * 20 for n in range(MIN_WINDOWS)], every=20)
    assert drift_findings([], rising, None)
    assert trend(rising[:-1]) is None  # and one window fewer could not


def test_a_rise_seen_over_few_readings_is_drift_but_not_yet_conclusive() -> None:
    few = _points([100 * MIB + n * 20 * MIB for n in range(10)])
    assert drift_findings(few, [], None) and not conclusive(few, [])
    assert trend([(1.0, 1.0)] * 20) is None  # all at one instant


def _window(second: int, broke: tuple[str, ...] = (), outage: bool = False) -> StepResult:
    errors = {"503": 5} if broke else {}
    stats = StepStats(100, 0, 100, errors, 10, 20, 30)
    return StepResult(Step(SOAK, 100, 20), second, stats, Verdict(broke, ("seen",), outage))


def test_two_bad_windows_in_a_row_are_a_finding_and_one_is_only_seen_once() -> None:
    results = [_window(0), _window(60, ("errors",)), _window(80, ("errors",))]
    (found,) = findings(results, lambda rps: f"again at {rps:g}")
    assert (found.kind, found.title) == ("error_spike", "stopped holding 100 rps after 1.0 min")
    assert found.repro == "again at 100"
    (once,) = findings([_window(0, ("latency",)), _window(20)], lambda rps: None)
    assert once.kind == "unconfirmed_breach" and once.confidence == "seen once"
    gone = findings([_window(0, ("errors",), outage=True)], lambda rps: None)
    assert [f.kind for f in gone] == ["outage"]
    assert findings([_window(0)], lambda rps: None) == []


def _reader(text: str, code: int = 0) -> Any:
    def read(argv: Any, *, limit: int, timeout: float) -> Output:
        assert argv[:3] == ["docker", "stats", "--no-stream"] and argv[-1] == "api"
        return Output(code, text, False)

    return read


def test_docker_stats_are_read_as_bytes_a_percentage_and_a_count() -> None:
    source = metrics.DockerStats("api", _reader("21.3MiB / 7.6GiB|12.25%|14\n"))
    assert source.sample() == {
        "memory_bytes": pytest.approx(21.3 * MIB),
        "cpu_percent": 12.25,
        "processes": 14,
    }


@pytest.mark.parametrize(
    ("text", "code", "said"),
    [
        ("Error: No such container: api", 1, "docker stats failed: Error: No such container"),
        ("", 1, "docker stats failed: exit code 1"),
        ("nonsense", 0, "cannot be read"),
        ("-- / --|--|--", 0, "cannot be read"),
        ("5 parsecs / 1GiB|1%|1", 0, "cannot be read"),
        ("0B / 0B|0.00%|0", 0, "is not running"),
    ],
)
def test_what_docker_cannot_say_is_an_error(text: str, code: int, said: str) -> None:
    with pytest.raises(metrics.MetricSourceError, match=said):
        metrics.DockerStats("api", _reader(text, code))


def test_a_docker_that_is_missing_or_a_name_that_is_not_one_is_refused() -> None:
    def missing(argv: Any, *, limit: int, timeout: float) -> Output:
        raise LogSourceError("docker is not installed or not on PATH")

    with pytest.raises(metrics.MetricSourceError, match="not installed"):
        metrics.DockerStats("api", missing)
    with pytest.raises(metrics.MetricSourceError, match="a container name or id"):
        metrics.DockerStats("--all")


class _Entry:
    def __init__(self, name: str, factory: Any = None, broken: bool = False) -> None:
        self.name = name
        self.factory = factory or (lambda where: where)
        self.broken = broken

    def load(self) -> Any:
        if self.broken:
            raise ImportError("no module\nnamed that")
        return self.factory


def _refusing(where: str) -> None:
    raise metrics.MetricSourceError("not for you")


def _faulty(where: str) -> None:
    raise KeyError("odd")


def test_a_source_is_named_as_kind_and_place_and_may_be_a_plugin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entries = [
        _Entry("mine"),
        _Entry("docker"),  # a plugin cannot take a built-in's name
        _Entry("broken", broken=True),  # and one not asked for is not even loaded
        _Entry("refusing", _refusing),
        _Entry("faulty", _faulty),
    ]
    monkeypatch.setattr(metrics, "entry_points", lambda group: entries)
    made: Any = metrics.load_metric_source("mine=here")
    assert made == "here"
    for value, said in (
        ("docker", "KIND=WHERE"),
        ("other=x", "there are: broken, docker, faulty, mine, refusing"),
        ("mine=a\nb", "must be printable"),
        ("mine=" + "a" * 201, "at most 200"),
        ("broken=x", "'broken' failed to load: no module"),
        ("refusing=x", "^not for you$"),
        ("faulty=x", "'faulty' could not be created"),
        ("docker=--all", "a container name or id"),  # the built-in, refused before docker
    ):
        with pytest.raises(metrics.MetricSourceError, match=said):
            metrics.load_metric_source(value)


def test_a_pair_of_bad_windows_counts_over_a_lone_one_before_it() -> None:
    results = [
        _window(0, ("latency",)),
        _window(20),
        _window(40, ("errors",)),
        _window(60, ("errors",)),
    ]
    (found,) = findings(results, lambda rps: None)
    assert (found.kind, found.at_second) == ("error_spike", 40)


class _Odd:
    """Answers what is not a reading."""

    def sample(self) -> Any:
        return {"memory_bytes": "lots"}


def test_a_reading_that_is_not_a_number_is_counted_and_the_soak_is_kept(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _run(monkeypatch, tmp_path, _Odd(), "--metrics", "docker=api")
    assert result.exit_code == 0, result.output
    assert saved.samples == []
    assert any(note.endswith("TypeError") for note in saved.notes)


class _Growing:
    def __init__(self, fails_after: int | None = None) -> None:
        self.reads = 0
        self.fails_after = fails_after

    def sample(self) -> dict[str, float]:
        self.reads += 1
        if self.fails_after is not None and self.reads > self.fails_after:
            raise RuntimeError("secret detail")
        return {"memory_bytes": float(100 * MIB + self.reads * 5 * MIB), "odd": float("nan")}


def _run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, source: Any, *options: str
) -> tuple[Result, LoadRun]:
    monkeypatch.setattr(command, "load_metric_source", lambda value: source)
    # These soaks run on the real clock, and their service answers at once: a shared CI machine
    # that stalls must not read as a generator behind. Requests go unsent two ways (sent too
    # late, or due before a step ended), so no share of unsent ones counts here.
    monkeypatch.setattr(detect, "SKIPPED_LIMIT", 1.0)
    transport = httpx.MockTransport(lambda request: httpx.Response(200))
    monkeypatch.setattr(command, "load", partial(command.load, transport=transport, sample_s=0.05))
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(SPEC))
    arguments = ["load", "--spec", str(spec), "--target", "http://localhost", "--profile", "soak"]
    arguments += ["--step-seconds", "1", "--budget", "10s", "--max-rps", "10", "--slo", "p99=500ms"]
    arguments += ["--history-dir", str(tmp_path / "runs"), "--report-dir", str(tmp_path / "r")]
    result = CliRunner().invoke(cli.app, [*arguments, *options])
    store = open_load_store(tmp_path / "runs")
    saved = store.get_load("pets", store.list_loads(limit=1)[0].load_id)
    return result, saved


def test_a_soak_of_a_service_that_leaks_stops_early_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _run(
        monkeypatch, tmp_path, _Growing(), "--metrics", "docker=api", "--report", "markdown"
    )
    assert result.exit_code == 1, result.output
    assert (saved.kind, saved.stopped_because) == ("soak", "drift_confirmed")
    assert [f.kind for f in saved.findings] == ["drift"]
    assert {s.name for s in saved.samples} == {"memory_bytes"}  # what is not finite is left out
    assert saved.samples[0].source == "docker:api"
    assert "--profile soak" in str(saved.findings[0].repro)
    assert "--metrics docker=api" in str(saved.profile.command)
    assert not any("drift" in note for note in saved.notes)
    (written,) = (tmp_path / "r").glob("*.md")
    assert "## Resources" in written.read_text() and "memory \\(MiB\\)" in written.read_text()


def test_a_clean_soak_without_metrics_says_what_it_could_not_see(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _run(monkeypatch, tmp_path, None)
    assert result.exit_code == 0, result.output
    assert saved.stopped_because == "completed" and saved.findings == [] and saved.samples == []
    assert any("does not rule out a slower leak" in note for note in saved.notes)
    assert any("memory was not watched" in note for note in saved.notes)


def test_readings_that_fail_are_counted_and_do_not_end_the_soak(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result, saved = _run(monkeypatch, tmp_path, _Growing(fails_after=1), "--metrics", "docker=api")
    assert result.exit_code == 0, result.output
    (failed,) = [note for note in saved.notes if "readings of the metrics failed" in note]
    assert failed.endswith("RuntimeError") and "secret" not in failed


def test_a_soak_has_ten_minutes_unless_given_another_budget(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    planned: list[float] = []

    def stop(settings: command.Settings) -> None:
        planned.append(settings.budget_s)
        raise ValueError("enough")

    monkeypatch.setattr(command, "make_plan", stop)
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(SPEC))
    for profile in ("soak", "ramp"):
        arguments = ["load", "--spec", str(spec), "--target", "http://localhost"]
        CliRunner().invoke(cli.app, [*arguments, "--profile", profile])
    assert planned == [600, 300]
