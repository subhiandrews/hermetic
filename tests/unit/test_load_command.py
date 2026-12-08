"""`hermetic load`: its options, the record it makes, the reports and the exit code."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner, Result

from hermetic import cli
from hermetic.contract.load import (
    LoadExemplar,
    LoadFinding,
    LoadProfile,
    LoadRun,
    LoadSLO,
)
from hermetic.execute import ExecuteError
from hermetic.history import open_load_store
from hermetic.load import command, engine, report
from hermetic.load.command import Settings
from hermetic.load.engine import Kept, Reply
from hermetic.load.sender import LeftOut
from hermetic.web.masking_load import mask_load
from tests.unit.test_load_engine import FakeClock, _exchange

runner = CliRunner()
SECRET = "zqLoadCommand9X7wLkP3mN"

SPEC = {
    "openapi": "3.1.0",
    "info": {"title": "Pets", "version": "1"},
    "paths": {
        path: {"get": {"responses": {"200": {"description": "ok"}}}}
        for path in ("/pets", "/missing")
    },
}


def _spec(tmp_path: Path, spec: dict[str, Any] = SPEC) -> Path:
    path = tmp_path / "spec.json"
    path.write_text(json.dumps(spec), encoding="utf-8")
    return path


def _healthy(request: httpx.Request) -> httpx.Response:
    return httpx.Response(404 if request.url.path.endswith("/missing") else 200)


def _breaking() -> Callable[[httpx.Request], httpx.Response]:
    """Answers the check and half of the first level, then fails."""
    seen: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/missing":
            return httpx.Response(404)
        seen.append(request.url.path)
        return httpx.Response(200 if len(seen) <= 6 else 503, text=f"{SECRET} busy")

    return answer


def _invoke(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *options: str,
    handler: Callable[[httpx.Request], httpx.Response] = _healthy,
    spec: dict[str, Any] = SPEC,
    clock: FakeClock | None = None,
) -> Result:
    monkeypatch.setattr(
        command,
        "load",
        partial(command.load, clock=clock or FakeClock(), transport=httpx.MockTransport(handler)),
    )
    arguments = [
        "load",
        "--spec",
        str(_spec(tmp_path, spec)),
        "--target",
        "http://localhost:8080",
        "--step-seconds",
        "2",
        "--budget",
        "20s",
        "--history-dir",
        str(tmp_path / "runs"),
        "--report-dir",
        str(tmp_path / "reports"),
    ]
    return runner.invoke(cli.app, [*arguments, *options])


def _saved(tmp_path: Path) -> LoadRun:
    store = open_load_store(tmp_path / "runs")
    (summary,) = store.list_loads(limit=10)
    return store.get_load("pets", summary.load_id)


def _record(**profile: Any) -> LoadRun:
    return LoadRun(
        load_id="a",
        service="pets",
        kind="stress",
        target="http://localhost",
        started_at="2026-01-01T00:00:00+00:00",
        budget_s=60,
        profile=LoadProfile(shape="ramp", **profile),
    )


def test_a_healthy_service_is_recorded_and_exits_0(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _invoke(monkeypatch, tmp_path, "--max-rps", "10")
    assert result.exit_code == 0, result.output
    assert "not loaded: GET /missing (404)" in result.output
    assert "no limit was broken" in result.output
    run = _saved(tmp_path)
    assert (run.kind, run.stopped_because, run.partial) == ("stress", "completed", False)
    assert run.profile.operations == ["GET /pets"]
    assert run.notes == ["not loaded: GET /missing (404)"]
    assert run.series and run.profile.command and run.profile.command.startswith("hermetic load")


def test_a_broken_limit_is_a_finding_with_a_repro_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LOAD_TOKEN", SECRET)
    formats = ["--report", "stdout", "--report", "markdown", "--report", "json"]
    result = _invoke(
        monkeypatch, tmp_path, "--auth", "bearer=LOAD_TOKEN", *formats, handler=_breaking()
    )
    assert result.exit_code == 1, result.output
    run = _saved(tmp_path)
    finding = run.findings[0]
    assert finding.kind == "error_spike"
    assert finding.repro and "--auth bearer=LOAD_TOKEN" in finding.repro
    assert "--profile step" in finding.repro
    assert finding.exemplar is not None
    kept = run.exemplars[finding.exemplar]
    assert kept.reason == "first 503" and kept.curl and "$AUTHORIZATION" in kept.curl
    written = sorted((tmp_path / "reports").iterdir())
    assert [p.suffix for p in written] == [".json", ".md"]
    for text in [result.output, *(p.read_text() for p in written), run.model_dump_json()]:
        assert SECRET not in text
    assert "## Requests kept" in written[1].read_text()
    assert mask_load(run).profile.command == run.profile.command  # a server keeps the names


def test_a_run_cut_short_with_nothing_found_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run = engine.run

    async def cut(*args: Any, **kwargs: Any) -> Any:
        outcome = await run(*args, **kwargs)
        outcome.partial, outcome.stopped_because = True, "interrupted"
        return outcome

    monkeypatch.setattr(engine, "run", cut)
    result = _invoke(monkeypatch, tmp_path)
    assert result.exit_code == 2
    assert "interrupted, partial" in result.output


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (("--report", "html"), "--report is one of"),
        (("--max-rps", "9000"), "--max-rps is at most"),
        (("--max-concurrency", "0"), "--max-concurrency is between"),
        (("--budget", "2h"), "--budget must be"),
        (("--budget", "soon"), "--budget is a time"),
        (("--slo", "fast"), "--slo is written"),
        (("--slo", "errors=100%"), "--slo needs"),
        (("--profile", "spiral"), "spiral"),
        (("--target", "http://example.com"), "--allow-remote-load example.com"),
        (("--target", "ftp://localhost"), "invalid --target"),
        (("--auth", "bearer=NOT_SET_ANYWHERE"), "NOT_SET_ANYWHERE"),
    ],
)
def test_what_cannot_be_run_is_refused_before_any_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, options: tuple[str, ...], message: str
) -> None:
    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("nothing may be sent")  # pragma: no cover

    result = _invoke(monkeypatch, tmp_path, *options, handler=never)
    assert result.exit_code == 2, result.output
    assert message in result.output
    assert not (tmp_path / "runs").exists()


def test_a_spec_with_nothing_safe_to_load_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    writes = {**SPEC, "paths": {"/pets": {"post": {"responses": {"201": {"description": "ok"}}}}}}
    result = _invoke(monkeypatch, tmp_path, spec=writes)
    assert result.exit_code == 2 and "no operation that is safe to load" in result.output


def test_an_interrupt_before_the_load_keeps_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    def interrupted(*args: Any, **kwargs: Any) -> Any:
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "resolve_auth", interrupted)
    result = _invoke(monkeypatch, tmp_path)
    assert result.exit_code == 2 and "nothing to keep" in result.output


def test_a_run_that_cannot_be_kept_or_written_is_still_shown(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class Broken:
        def save_load(self, run: LoadRun) -> None:
            raise OSError("disk full")

    monkeypatch.setattr(cli, "open_load_store", lambda where: Broken())
    (tmp_path / "reports").write_text("a file, not a directory", encoding="utf-8")
    result = _invoke(monkeypatch, tmp_path, "--report", "stdout", "--report", "json")
    assert result.exit_code == 2
    assert "was not saved: disk full" in result.output
    assert "load run " in result.output
    assert "the report was not written" in result.output


def test_a_base_path_of_the_spec_is_used_and_said(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _invoke(monkeypatch, tmp_path, spec={**SPEC, "servers": [{"url": "/v2"}]})
    assert result.exit_code == 0, result.output
    assert "base path /v2" in result.output
    assert _saved(tmp_path).target.endswith("/v2")


def test_durations_and_limits_are_read() -> None:
    assert [command.parse_duration(t) for t in ("90", "90s", "5m", "1h")] == [90, 90, 300, 3600]
    both = command.parse_slo("p99=500ms, errors=2%")
    assert (both.p99_ms, both.error_rate) == (500, 0.02)
    assert command.parse_slo("p99=200").error_rate == 0.01  # fast failures never pass
    assert command.parse_slo("errors=5%").p99_ms is None
    with pytest.raises(ValueError):
        command.parse_slo("p99=0")


def test_only_this_machine_or_a_named_host_is_loaded() -> None:
    for target in ("http://localhost:1", "http://127.0.0.1", "http://[::1]:8"):
        command.check_remote(target, None)
    command.check_remote("https://Staging.example", "staging.example")
    with pytest.raises(ExecuteError):
        command.check_remote("https://prod.example", "staging.example")
    with pytest.raises(ExecuteError):
        command.check_remote("not-a-url", None)  # no host: refused, not taken as this machine


def test_the_command_line_keeps_every_option_with_no_auth_last() -> None:
    settings = Settings(
        spec="api.yaml",
        target="http://someone:pass@localhost",
        service="pets",
        shape="step",
        hold_seconds=30,
        no_auth=True,
        scopes=("read",),
        token_origin="https://idp.example",
        allow_remote="staging.example",
    )
    line = command.command_line(settings)
    assert "someone" not in line
    for part in (
        "--service pets",
        "--hold-seconds 30",
        "--scope read",
        "--token-origin https://idp.example",
        "--allow-remote-load staging.example",
    ):
        assert part in line
    assert line.endswith("--no-auth")
    assert "--budget 300s" in (command.repro_for(settings, 40) or "")


def test_a_repro_gets_the_budget_it_needs_or_is_left_out() -> None:
    tight = Settings(
        spec="api.yaml",
        target="http://localhost",
        max_rps=5,  # one level, which fits a budget the repro's three do not
        budget_s=35,
        step_seconds=10,
        limits=LoadSLO(p99_ms=1000),
    )
    command.make_plan(tight)
    line = command.repro_for(tight, 40) or ""
    budget = float(line.split("--budget ")[1].split("s")[0])
    assert budget > 35
    command.make_plan(replace(tight, shape="step", max_rps=40, budget_s=budget))
    assert command.repro_for(replace(tight, step_seconds=1500), 40) is None
    long = replace(tight, spec="a" * 3000)
    assert command.repro_for(long, 40) is None


def test_a_command_too_long_for_the_record_does_not_lose_the_run(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    scopes = [word for n in range(30) for word in ("--scope", f"{n}" + "s" * 90)]
    monkeypatch.setattr(cli, "resolve_auth", lambda *args, **kwargs: None)
    result = _invoke(monkeypatch, tmp_path, *scopes, handler=_breaking())
    assert result.exit_code == 1, result.output
    run = _saved(tmp_path)
    assert run.profile.command is None and run.findings[0].repro is None


def test_a_target_too_long_for_the_record_is_refused_before_any_load(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _invoke(monkeypatch, tmp_path, "--target", "http://localhost/" + "a" * 2100)
    assert result.exit_code == 2 and "--target is longer" in result.output


@pytest.mark.parametrize(
    ("kind", "partial_run", "code"),
    [("unconfirmed_breach", False, 0), ("error_spike", True, 1)],
)
def test_the_exit_code_follows_what_was_found_first(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, kind: str, partial_run: bool, code: int
) -> None:
    found = [LoadFinding(kind=kind, title="seen")]
    monkeypatch.setattr(
        command,
        "load",
        lambda *args, **kwargs: _record().model_copy(
            update={"findings": found, "partial": partial_run}
        ),
    )
    arguments = ["load", "--spec", str(_spec(tmp_path)), "--target", "http://localhost"]
    result = runner.invoke(cli.app, [*arguments, "--history-dir", str(tmp_path / "runs")])
    assert result.exit_code == code, result.output


class _SlowClock(FakeClock):
    """Every sleep runs far over, as for a generator that cannot keep up."""

    async def sleep(self, seconds: float) -> None:
        await super().sleep(seconds + 5)


def test_a_generator_that_cannot_keep_up_is_not_a_finding_and_exits_2(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _invoke(
        monkeypatch, tmp_path, "--report", "stdout", "--report", "markdown", clock=_SlowClock()
    )
    assert result.exit_code == 2, result.output
    saved = _saved(tmp_path)
    assert saved.stopped_because == "generator_limit" and saved.findings == []
    assert saved.notes[0].startswith("the load generator could not keep up at 5 rps")
    assert "no limit was broken at the rates that were reached" in result.output
    (written,) = (tmp_path / "reports").glob("*.md")
    assert "No limit was broken at the rates that were reached." in written.read_text()


def test_many_operations_left_out_and_a_failed_login_are_noted() -> None:
    left = [LeftOut(f"GET /{n}", "404") for n in range(25)]
    notes = command._notes(left, "refused", 3)
    assert len(notes) == 22
    assert notes[-2] == "not loaded: 5 more operations"
    assert notes[-1].endswith("refused")
    assert command._notes([], None, 60) == [
        "60 operations were loaded; the profile lists the first 50"
    ]


def test_a_curl_too_long_for_the_record_is_left_out() -> None:
    class Same:
        def remask(self, exchange: Any) -> Any:
            return exchange

    def long() -> Any:
        return _exchange().model_copy(update={"url": "http://localhost/" + "a" * 3000})

    kept = [Kept("slowest", 1, Reply(200, None, None, long))]
    (exemplar,) = command._exemplars(kept, Same())  # type: ignore[arg-type]
    assert exemplar.curl is None


def test_a_report_of_a_run_with_little_in_it() -> None:
    text = report.render_markdown(_record())
    assert "No limit was broken" in text
    assert "## This run" not in text and "## Requests kept" not in text


def test_a_report_leaves_out_what_a_finding_and_a_request_do_not_have() -> None:
    run = _record().model_copy(
        update={
            "findings": [LoadFinding(kind="outage", title="gone", confidence="seen once")],
            "exemplars": [LoadExemplar(reason="slowest", exchange=_exchange())],
        }
    )
    text = report.render_markdown(run)
    assert "- Confidence: seen once" in text and "Run it again" not in text
    assert "Trace id: -" in text and "curl" not in text
    assert "outage: gone (seen once)" in report.summary(run)


@pytest.mark.parametrize(
    ("value", "kept"),
    [
        ("bearer=API_TOKEN", True),
        ("basic=USER_VAR:PASS_VAR", True),
        ("oauth2-client=ID_VAR:SECRET_VAR", True),
        ("oauth2-client@main=ID_VAR:SECRET_VAR", True),
        ("login=login.json", True),
        ("header:X.Trace.Auth=AUTH_VAR", True),
        ("query:app.token=TOKEN_VAR", True),
        ("header:X.Trace.Auth=abc123secretvalue", False),
        ("bearer=abc123secretvalue", False),
        ("login=abc123secretvalue", False),
        ("bearer=ABCD1234EFGH", True),  # reads as a variable name: a documented limit
    ],
)
def test_a_server_keeps_variable_names_of_auth_and_nothing_else(value: str, kept: bool) -> None:
    run = _record(command=f"hermetic load --auth {value}")
    assert (value in (mask_load(run).profile.command or "")) is kept


@pytest.mark.parametrize(
    "line",
    ["hermetic load --password login=zqmarker9X7wLk", "hermetic load --token bearer=ZQMARKER9X7"],
)
def test_only_the_value_of_auth_is_taken_as_names(line: str) -> None:
    masked = mask_load(_record(command=line)).profile.command or ""
    assert "zqmarker9X7wLk" not in masked and "ZQMARKER9X7" not in masked
