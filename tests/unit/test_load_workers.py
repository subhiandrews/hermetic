"""Sending a load from several workers (`load/workers.py`).

The worker code runs in threads here, over a real pipe, so it is measured and a mock service can
answer it; one test starts real processes."""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import signal
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner, Result

from hermetic import cli
from hermetic.contract.load import LoadSLO
from hermetic.execute.auth import Auth, AuthError, Login
from hermetic.history import open_load_store
from hermetic.load import command, workers
from hermetic.load.engine import Collected, MonotonicClock, Outcome, run_fleet
from hermetic.load.profile import RAMP, RECOVERY, Plan, Step
from hermetic.load.sender import Sender
from hermetic.load.series import Tally
from tests.unit.test_load_command import SPEC
from tests.unit.test_load_engine import _operation

SLO = LoadSLO(p99_ms=2000, error_rate=0.5)
PLAN = Plan((Step(RAMP, 40, 0.5),), 0.5, Step(RECOVERY, 40, 0.5))


def _auth(**fields: Any) -> Auth:
    return Auth(**{"headers": {}, "params": {}, "secrets": frozenset(), "uses": (), **fields})


def _jobs(count: int = 2, auth: Auth | None = None, target: str = "http://localhost") -> Any:
    return workers.jobs_for([_operation()], target, auth or _auth(), SLO, 10, count)


def _ok(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200)


class _Thread(threading.Thread):
    """A thread as a worker process, with what ending one needs."""

    terminated = False

    def terminate(self) -> None:
        self.terminated = True


def _ended() -> _Thread:
    thread = _Thread(target=lambda: None)
    thread.start()
    return thread


def _threads(handler: Any = _ok) -> workers.Launch:
    transport = httpx.MockTransport(handler)

    def launch(job: workers.Job) -> workers.Link:
        here, there = multiprocessing.Pipe()
        thread = _Thread(target=workers.work, args=(there, job, transport), daemon=True)
        thread.start()
        return workers.Link(here, thread)

    return launch


def _drive(fleet: workers.Workers, jobs: Any, plan: Plan = PLAN, budget_s: float = 30) -> Outcome:
    async def main() -> Outcome:
        await fleet.open(jobs)
        clock = MonotonicClock()
        fleet.go(clock.now())
        return await run_fleet(plan, fleet, slo=SLO, budget_s=budget_s, clock=clock)

    return asyncio.run(main())


def test_one_worker_until_the_top_rate_needs_more_and_a_cpu_is_left() -> None:
    assert workers.workers_for(50, 50, 10) == 1
    assert workers.workers_for(3000, 200, 10) == 4
    assert workers.workers_for(5000, 200, 4) == 3
    assert workers.workers_for(5000, 2, 10) == 2
    assert workers.workers_for(100_000, 200, 64) == workers.AUTO_MAX
    assert workers.workers_for(3000, 200, 1) == 1


def test_the_concurrency_is_shared_out_exactly() -> None:
    jobs = _jobs(3)
    assert [(j.max_concurrency, j.part, j.shares) for j in jobs] == [
        (4, 0, 3),
        (3, 1, 3),
        (3, 2, 3),
    ]


def test_what_the_workers_saw_is_added_up() -> None:
    seen: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(1)
        return httpx.Response(503 if len(seen) % 10 == 0 else 200, text="busy")

    outcome = _drive(workers.Workers(_threads(answer)), _jobs())
    ramp, _ = outcome.results
    assert ramp.stats.sent + ramp.stats.skipped == 20  # 40 a second for half a second, in two
    buckets, _ = outcome.recorder.buckets()
    assert sum(b.sent for b in buckets) == len(seen)
    assert {b.target_rps for b in buckets if b.sent} == {40}
    assert [kept.reason for kept in outcome.kept] == ["first 503", "slowest"]
    assert outcome.kept[0].reply.exchange().status_code == 503
    assert not outcome.partial and outcome.login_problem is None


def test_a_run_cut_by_its_budget_keeps_what_the_workers_saw() -> None:
    plan = Plan((Step(RAMP, 40, 20),), 20, Step(RECOVERY, 40, 1))
    outcome = _drive(workers.Workers(_threads()), _jobs(), plan, budget_s=0.5)
    assert (outcome.stopped_because, outcome.partial) == ("budget", True)
    assert sum(b.sent for b in outcome.recorder.buckets()[0]) > 0 and outcome.kept


@pytest.mark.parametrize(
    ("fault", "said"),
    [
        (AuthError("refused with status 401"), "refused with status 401"),
        (RuntimeError("a secret in the message"), "RuntimeError"),
    ],
)
def test_a_worker_that_cannot_start_says_why_without_quoting_a_fault_of_its_own(
    fault: Exception, said: str
) -> None:
    class Failing(Auth):
        def ensure(self) -> None:
            raise fault

    fleet = workers.Workers(_threads())
    with pytest.raises(workers.WorkerError) as raised:
        asyncio.run(fleet.open(_jobs(auth=Failing({}, {}, frozenset(), ()))))
    assert str(raised.value) == f"a load worker failed: {said}"
    assert asyncio.run(fleet.close()) == []


def _silent(job: workers.Job) -> workers.Link:
    """A worker whose end of the pipe is already closed."""
    here, there = multiprocessing.Pipe()
    there.close()
    return workers.Link(here, _ended())


def test_a_worker_that_has_gone_stops_the_run_with_an_error() -> None:
    fleet = workers.Workers(_silent)
    with pytest.raises(workers.WorkerError, match="stopped answering"):
        asyncio.run(fleet.open(_jobs(1)))
    here, _there = multiprocessing.Pipe()
    here.close()
    fleet._links = [workers.Link(here, _ended())]
    with pytest.raises(workers.WorkerError, match="stopped unexpectedly"):
        fleet.go(0)


@pytest.mark.parametrize("told", [None, ("stop", None)])
def test_a_worker_whose_parent_goes_or_changes_its_mind_just_ends(
    told: tuple[str, None] | None,
) -> None:
    link = _threads()(_jobs(1)[0])
    assert link.pipe.recv() == ("ready", None)
    if told:
        link.pipe.send(told)
    else:
        link.pipe.close()
    thread: Any = link.process
    thread.join(5)
    assert not thread.is_alive()


def test_a_worker_run_as_a_process_leaves_ctrl_c_to_its_parent() -> None:
    before = signal.getsignal(signal.SIGINT)
    here, there = multiprocessing.Pipe()
    here.close()  # its parent has already gone
    try:
        workers.work(there, _jobs(1)[0], httpx.MockTransport(_ok))
        assert signal.getsignal(signal.SIGINT) is signal.SIG_IGN
    finally:
        signal.signal(signal.SIGINT, before)


def test_an_answer_that_came_too_late_is_passed_over_when_closing() -> None:
    here, there = multiprocessing.Pipe()
    seen = Collected({}, [], None)
    there.send(("step", Tally()))
    there.send(("closed", seen))
    fleet = workers.Workers()
    fleet._links = [workers.Link(here, _ended())]
    assert asyncio.run(fleet.close()) == [seen]


def test_workers_that_will_not_answer_or_end_are_ended_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(workers, "GRACE_S", 0.2)
    monkeypatch.setattr(workers, "EXIT_S", 0.05)
    stuck = threading.Event()
    threads = [_Thread(target=stuck.wait, daemon=True) for _ in range(5)]
    ends = []
    fleet = workers.Workers()
    for thread in threads:
        thread.start()
        here, there = multiprocessing.Pipe()
        ends.append(there)  # open, and silent
        fleet._links.append(workers.Link(here, thread))
    started = time.monotonic()
    assert asyncio.run(fleet.close()) == []
    stuck.set()
    assert time.monotonic() - started < 5 * 0.2  # not one after another
    assert all(thread.terminated for thread in threads)


def test_workers_not_ready_in_the_time_left_are_an_error() -> None:
    def never(job: workers.Job) -> workers.Link:
        here, there = multiprocessing.Pipe()
        held.append(there)
        return workers.Link(here, _ended())

    held: list[Any] = []
    fleet = workers.Workers(never)

    async def main() -> None:
        loop = asyncio.get_running_loop()
        loop.call_later(0.3, lambda: [end.close() for end in held])  # lets close() finish
        await fleet.open(_jobs(), limit_s=0.05)

    with pytest.raises(workers.WorkerError, match="stopped answering"):
        asyncio.run(main())


def test_workers_are_told_to_stop_when_they_cannot_be_told_to_start(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    closed: list[bool] = []

    class Failing(workers.Workers):
        def go(self, origin: float) -> None:
            raise workers.WorkerError("a load worker stopped unexpectedly")

        async def close(self) -> list[Collected]:
            closed.append(True)
            return await super().close()

    monkeypatch.setattr(command, "Workers", Failing)
    result = _command(monkeypatch, tmp_path)
    assert result.exit_code == 2 and "stopped unexpectedly" in result.output
    assert closed == [True]


def test_after_a_refusal_each_sender_waits_for_all_of_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Refused(Auth):
        def ensure(self) -> None:
            raise AssertionError("not due")  # pragma: no cover

    sender = Sender(
        [_operation()],
        "http://localhost",
        Refused({}, {}, frozenset(), (), login=Login("http://localhost", {}, None, 1, frozenset())),
        max_concurrency=1,
        transport=httpx.MockTransport(_ok),
        logins_beside=3,
    )
    sender._login_wait = 2  # one refusal
    sender._login_checked = time.monotonic() - 7  # 1s x 2 x 4 senders is 8
    sender._keep_fresh()
    assert sender._refreshing is None


class _Healthy(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *args: object) -> None:
        pass


@pytest.fixture
def service() -> Iterator[str]:
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _Healthy)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_address[1]}"
    httpd.shutdown()
    httpd.server_close()


def test_real_processes_send_the_load(service: str) -> None:
    auth = _auth(headers={"X-Key": "k-123456789"}, secrets=frozenset({"k-123456789"}))
    outcome = _drive(workers.Workers(), _jobs(auth=auth, target=service))
    assert sum(b.sent for b in outcome.recorder.buckets()[0]) > 0
    kept = outcome.kept[-1].reply.exchange()
    assert kept.status_code == 200 and "k-123456789" not in kept.model_dump_json()


def _command(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Result:
    monkeypatch.setattr(command, "launch_process", _threads())
    mocked = httpx.MockTransport(_ok)
    monkeypatch.setattr(command, "Sender", lambda *a, **k: Sender(*a, **{**k, "transport": mocked}))
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(SPEC))
    arguments = ["load", "--spec", str(spec), "--target", "http://localhost", "--workers", "2"]
    arguments += ["--step-seconds", "2", "--budget", "30s", "--max-rps", "10"]
    return CliRunner().invoke(cli.app, [*arguments, "--history-dir", str(tmp_path / "runs")])


def test_the_command_sends_from_the_workers_asked_for(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    result = _command(monkeypatch, tmp_path)
    assert result.exit_code == 0, result.output
    assert "sending from 2 processes" in result.output
    store = open_load_store(tmp_path / "runs")
    saved = store.get_load("pets", store.list_loads(limit=1)[0].load_id)
    assert "the load was sent from 2 processes" in saved.notes
    assert "--workers 2" in str(saved.profile.command)
    assert sum(b.sent for b in saved.series) > 0


@pytest.mark.parametrize("value", ["0", "33", "11"])
def test_a_number_of_workers_that_cannot_be_is_refused(tmp_path: Path, value: str) -> None:
    spec = tmp_path / "openapi.json"
    spec.write_text(json.dumps(SPEC))
    arguments = ["load", "--spec", str(spec), "--target", "http://localhost", "--workers", value]
    result = CliRunner().invoke(cli.app, [*arguments, "--max-concurrency", "10"])
    assert result.exit_code == 2 and "--workers is between 1 and 32" in result.output
