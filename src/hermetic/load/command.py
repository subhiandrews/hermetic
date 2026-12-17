"""What `hermetic load` does once its options are read: check the operations, run the plan and
write down what happened as a `LoadRun`."""

from __future__ import annotations

import asyncio
import contextlib
import math
import os
import re
import shlex
import time
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from urllib.parse import urlsplit

import httpx

from hermetic import __version__
from hermetic.contract.load import (
    MAX_FINDINGS,
    MAX_ITEMS,
    MAX_SAMPLES,
    MAX_SERIES,
    MAX_TEXT,
    MAX_TITLE,
    LoadBucket,
    LoadExemplar,
    LoadFinding,
    LoadProfile,
    LoadRun,
    LoadSLO,
    ResourceSample,
)
from hermetic.execute import ExecuteError
from hermetic.execute.auth import Auth
from hermetic.execute.canary import CanaryOperation, safe_reads
from hermetic.ingest import ServiceModel
from hermetic.load import detect, engine, pages, races
from hermetic.load.chaos import ACT_TIMEOUT_S, Chaos, load_chaos_target
from hermetic.load.metrics import MEMORY, MetricSource, MetricSourceError, load_metric_source
from hermetic.load.pages import VOLUME
from hermetic.load.profile import (
    GENERATOR_LIMIT,
    RECOVERED,
    RECOVERY,
    RESTART,
    Plan,
    least_step_budget,
    plan,
)
from hermetic.load.races import CONCURRENCY
from hermetic.load.sender import PREFLIGHT_S, LeftOut, Sender
from hermetic.load.workers import (
    MAX_WORKERS,
    STARTUP_S,
    Launch,
    Workers,
    jobs_for,
    launch_process,
    workers_for,
)
from hermetic.net import LOOPBACK_NAMES
from hermetic.redact import redact_url
from hermetic.report.curl import build_curl
from hermetic.runner import new_run_id
from hermetic.text import printable

KIND = "stress"
KINDS = {
    "soak": "soak",
    RESTART: "recovery",
    VOLUME: VOLUME,
    CONCURRENCY: CONCURRENCY,
}  # of a run, by the shape of its profile
CHAOS_S = 2 * ACT_TIMEOUT_S  # of the budget, set aside for the kill and the start at their slowest
MAX_BUDGET_S = float(MAX_SERIES)  # the record holds a bucket a second
MAX_RPS = 5000.0
MAX_CONCURRENCY = 1000
PREFLIGHT_SHARE = 0.1  # of the budget, at most, for checking the operations first
_NOTED = 20  # operations left out that are named one by one
DEFAULT_ERROR_RATE = 0.01
SAMPLE_S = 10.0  # between readings of the metrics

_DURATION = re.compile(r"(\d+(?:\.\d+)?)(s|m|h)?")
_SECONDS = {"s": 1, "m": 60, "h": 3600}
_SLO_PART = re.compile(r"(p99)=(\d+(?:\.\d+)?)(?:ms)?|(errors)=(\d+(?:\.\d+)?)%")


@dataclass(frozen=True)
class Settings:
    """The options of one load run, as the command line gives them."""

    spec: str
    target: str  # resolved: with the base path of the spec's servers
    shape: str = "ramp"
    start_rps: float = 5
    max_rps: float = 50
    step_seconds: float = 20
    hold_seconds: float = 0
    budget_s: float = 300
    max_concurrency: int = 50
    workers: int | None = None  # processes that send; None: as many as the top rate needs
    metrics: str | None = None  # `KIND=WHERE`, read while the load runs
    chaos: str | None = None  # `KIND=WHERE`, what a restart kills and starts again
    down_seconds: float = 10  # how long it stays down
    slo: str = "p99=1000ms,errors=1%"
    auth: tuple[str, ...] = ()
    no_auth: bool = False
    scopes: tuple[str, ...] = ()
    token_origin: str | None = None
    allow_remote: str | None = None
    service: str | None = None
    limits: LoadSLO = field(default_factory=LoadSLO)  # `slo`, read


def parse_duration(text: str) -> float:
    """`90`, `90s`, `5m` or `1h` as seconds, no longer than the longest run."""
    found = _DURATION.fullmatch(text.strip())
    if found is None:
        raise ValueError("--budget is a time such as 90s, 5m or 1h")
    seconds = float(found[1]) * _SECONDS[found[2] or "s"]
    if not 0 < seconds <= MAX_BUDGET_S:
        raise ValueError(f"--budget must be more than 0 and at most {MAX_BUDGET_S:.0f} seconds")
    return seconds


def parse_slo(text: str) -> LoadSLO:
    """`p99=500ms,errors=1%`. Latency is checked only when named; errors are always checked, at
    1% when not named, so a service that fails fast cannot pass."""
    values: dict[str, float] = {"error_rate": DEFAULT_ERROR_RATE}
    for part in text.split(","):
        found = _SLO_PART.fullmatch(part.strip())
        if found is None:
            raise ValueError("--slo is written as p99=500ms,errors=1% (one part is enough)")
        if found[1]:
            values["p99_ms"] = float(found[2])
        else:
            values["error_rate"] = float(found[4]) / 100
    if values.get("p99_ms") == 0 or values.get("error_rate", 0) >= 1:
        raise ValueError("--slo needs a latency above 0 and an error share below 100%")
    return LoadSLO(**values)


def check_ceilings(max_rps: float, max_concurrency: int, workers: int | None = None) -> None:
    if max_rps > MAX_RPS:
        raise ValueError(f"--max-rps is at most {MAX_RPS:.0f}")
    if not 1 <= max_concurrency <= MAX_CONCURRENCY:
        raise ValueError(f"--max-concurrency is between 1 and {MAX_CONCURRENCY}")
    if workers is not None and not 1 <= workers <= min(MAX_WORKERS, max_concurrency):
        raise ValueError(
            f"--workers is between 1 and {MAX_WORKERS}, and no more than --max-concurrency"
        )


def worker_count(settings: Settings) -> int:
    return settings.workers or workers_for(
        settings.max_rps, settings.max_concurrency, os.cpu_count() or 1
    )


def _startup_s(settings: Settings) -> float:
    return STARTUP_S if worker_count(settings) > 1 else 0


def check_remote(target: str, allowed: str | None) -> None:
    """Load goes to this machine, unless the run names the other host it means to load."""
    host = (urlsplit(target).hostname or "").lower()
    if host and (host in LOOPBACK_NAMES or (allowed or "").lower().strip("[]") == host):
        return
    raise ExecuteError(
        f"the target is on {host}, not this machine. Load testing can take a service down: to "
        f"load it anyway, and only if you may, pass --allow-remote-load {host}"
    )


def make_plan(settings: Settings) -> Plan:
    """The plan inside what the budget leaves once the operations are checked."""
    restart = settings.shape == RESTART
    if restart != (settings.chaos is not None):
        raise ValueError(
            "--profile restart needs --chaos docker=NAME, and --chaos is for that profile only"
        )
    return plan(
        settings.shape,
        start_rps=settings.start_rps,
        max_rps=settings.max_rps,
        step_seconds=settings.step_seconds,
        hold_seconds=settings.hold_seconds,
        budget_s=settings.budget_s
        - _preflight_s(settings.budget_s)
        - _startup_s(settings)
        - (CHAOS_S if restart else 0),
        stall_s=engine.stall_after(settings.limits),
        down_seconds=settings.down_seconds,
    )


UNPACED = {
    VOLUME: "--profile volume reads one page at a time",
    CONCURRENCY: "--profile concurrency sends bursts of writes",
}  # the profiles that send at no rate, and what they do instead


def check(settings: Settings) -> None:
    """Refuse what cannot be run, before any request: `ValueError` says why."""
    if settings.shape not in UNPACED:
        make_plan(settings)
    elif settings.metrics or settings.chaos or settings.workers:
        raise ValueError(f"{UNPACED[settings.shape]}: it takes no --metrics, --chaos or --workers")


def _preflight_s(budget_s: float) -> float:
    return min(PREFLIGHT_S, budget_s * PREFLIGHT_SHARE)


def command_line(settings: Settings) -> str:
    """The command that runs this again. Credentials are the variable names `--auth` takes."""
    words = ["hermetic", "load", "--spec", settings.spec, "--target", redact_url(settings.target)]
    if settings.service:
        words += ["--service", settings.service]
    words += ["--profile", settings.shape]
    paced = settings.shape not in UNPACED
    if paced:
        words += ["--start-rps", f"{settings.start_rps:g}", "--max-rps", f"{settings.max_rps:g}"]
        words += ["--step-seconds", f"{settings.step_seconds:g}"]
    if paced and settings.hold_seconds:
        words += ["--hold-seconds", f"{settings.hold_seconds:g}"]
    words += ["--budget", f"{settings.budget_s:g}s", "--slo", settings.slo]
    if paced or settings.shape == CONCURRENCY:  # a concurrency run's burst
        words += ["--max-concurrency", str(settings.max_concurrency)]
    if settings.workers:
        words += ["--workers", str(settings.workers)]
    if settings.metrics:
        words += ["--metrics", settings.metrics]
    if settings.chaos:
        words += ["--chaos", settings.chaos, "--down-seconds", f"{settings.down_seconds:g}"]
    for value in settings.auth:
        words += ["--auth", value]
    for scope in settings.scopes:
        words += ["--scope", scope]
    if settings.token_origin:
        words += ["--token-origin", settings.token_origin]
    if settings.allow_remote:
        words += ["--allow-remote-load", settings.allow_remote]
    if settings.no_auth:  # last: a reader that takes the next word as its value finds none
        words.append("--no-auth")
    return shlex.join(words)


def _bounded(line: str) -> str | None:
    """A command line the record can hold, or none: a cut one would not run, nor mask."""
    return line if len(line) <= MAX_TEXT else None


def repro_for(settings: Settings, rps: float) -> str | None:
    """The command that goes from the starting rate straight to `rps` and back: a step profile,
    with the budget raised when its three levels need more. None when that cannot be run. A soak
    or a restart is seen again only by running it again."""
    if settings.shape in ("soak", RESTART):
        return _bounded(command_line(settings))
    climb = least_step_budget(settings.step_seconds)
    needed = min(climb / (1 - PREFLIGHT_SHARE), climb + PREFLIGHT_S)  # `_preflight_s`, undone
    again = replace(
        settings,
        shape="step",
        max_rps=rps,
        hold_seconds=0,
        budget_s=max(settings.budget_s, float(math.floor(needed + _startup_s(settings)) + 1)),
    )
    if again.budget_s > MAX_BUDGET_S:
        return None
    return _bounded(command_line(again))


def step_line(result: detect.StepResult) -> str:
    """One line of progress."""
    stats = result.stats
    p99 = "-" if stats.p99_ms is None else f"{stats.p99_ms:.0f} ms"
    verdict = "; ".join(result.verdict.evidence) or "within limits"
    return (
        f"{result.step.phase:<8} {result.step.rps:g} rps: {stats.sent} sent, p99 {p99}, "
        f"{stats.error_rate:.1%} errors: {verdict}"
    )


async def _sample(
    source: MetricSource,
    label: str,
    samples: list[ResourceSample],
    failures: list[str],
    elapsed: Callable[[], float],
    every: float,
) -> None:
    """Read the source every `every` seconds until cancelled."""
    while True:
        at = elapsed()
        try:
            values = await asyncio.to_thread(source.sample)
            read = [
                ResourceSample(second=int(at), name=name, value=value, source=label)
                for name, value in values.items()
                if math.isfinite(value)
            ]
        except Exception as fault:  # a source can fail or answer anything: the load goes on
            why = str(fault) if isinstance(fault, MetricSourceError) else type(fault).__name__
            failures.append(printable(why)[:300])  # a plugin's text, shown in a note
        else:
            samples.extend(read)
        await asyncio.sleep(max(0.0, every - (elapsed() - at)))


def _memory(samples: list[ResourceSample]) -> list[tuple[float, float]]:
    return [(s.second, s.value) for s in samples if s.name == MEMORY]


def _latency(results: Sequence[detect.StepResult]) -> list[tuple[float, float]]:
    return [
        (r.started_second + r.step.seconds / 2, r.stats.p95_ms)
        for r in results
        if r.stats.p95_ms is not None
    ]


def _soak_notes(
    elapsed_s: float, found: list[LoadFinding], watched: bool, failures: list[str]
) -> list[str]:
    notes = []
    if not any(f.kind == "drift" for f in found):
        notes.append(
            f"no drift seen in {elapsed_s / 60:.1f} min; this does not rule out a slower leak"
        )
    if not watched:
        notes.append("memory was not watched: give --metrics docker=NAME to see it")
    if failures:
        notes.append(f"{len(failures)} readings of the metrics failed: {failures[-1]}"[:MAX_TEXT])
    return notes


def _restart_notes(
    label: str,
    chaos: Chaos,
    series: Sequence[LoadBucket],
    results: Sequence[detect.StepResult],
    recovered: bool,
    restored: bool = True,
) -> list[str]:
    """What happened to the container and to the requests sent from its kill on. `restored`: a
    container the run left down was started again once the load was over."""
    again = "it was started again afterwards" if restored else "it could not be started again"
    if chaos.killed_at is None and chaos.kill_asked:  # the kill was cut short: done or not
        return [f"{label} may have been killed as the run stopped; {again}"]
    if chaos.killed_at is None:
        why = "; ".join(results[0].verdict.evidence) if results else ""
        return [f"{label} was not killed: the run stopped first" + (f" ({why})" if why else "")]
    killed = int(chaos.killed_at)
    started = chaos.started_at
    notes = [
        f"{label} was killed {killed}s into the run and started again at {started:.0f}s"
        if started is not None
        else f"{label} was killed {killed}s into the run, which ended while it was down; {again}"
    ]
    failed: Counter[str] = Counter()
    bad = []
    for bucket in series:
        if bucket.second >= killed and bucket.errors:
            failed.update(bucket.errors)
            bad.append(bucket.second)
    if not bad:
        notes.append(
            f"no request failed while {label} was down: the target does not depend on it, or "
            "something else answered for it"
        )
        return notes
    classes = ", ".join(detect.error_classes(failed))
    notes.append(f"requests failed from {bad[0]}s to {bad[-1]}s of the run ({classes})"[:MAX_TEXT])
    if recovered and started is not None:
        late = bad[-1] + 1 - started
        notes.append(
            f"requests stopped failing {late:.0f}s after the restart"
            if late > 0
            else "requests stopped failing before the restart"
        )
    return notes


async def _stop(sampling: asyncio.Task[None] | None) -> None:
    """End the reading of the metrics, if there is one."""
    if sampling is not None:
        sampling.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await sampling


async def _restored(chaos: Chaos | None) -> str | None:
    """Start what the run killed and left down. When that fails, what went wrong: the load was
    measured, so it is kept and says so, where an error would lose it. A Ctrl-C while it starts
    does not lose the record either: the start is short, and is seen through."""
    if chaos is None:
        return None
    starting = asyncio.ensure_future(chaos.restore())
    try:
        await asyncio.wait([starting])
    except asyncio.CancelledError:
        task = asyncio.current_task()
        assert task is not None
        task.uncancel()
        await asyncio.wait([starting])
    fault = starting.exception()
    return None if fault is None else str(fault)


def _operation_name(operation: CanaryOperation) -> str:
    return f"{operation.method} {operation.template}"[:MAX_TITLE]


def _notes(left_out: list[LeftOut], login_problem: str | None, loaded: int) -> list[str]:
    notes = [f"not loaded: {o.operation} ({o.why})"[:MAX_TEXT] for o in left_out[:_NOTED]]
    if len(left_out) > _NOTED:
        notes.append(f"not loaded: {len(left_out) - _NOTED} more operations")
    if loaded > MAX_ITEMS:
        notes.append(f"{loaded} operations were loaded; the profile lists the first {MAX_ITEMS}")
    if login_problem:
        notes.append(
            f"the token could not be replaced, so later failures may be its: {login_problem}"[
                :MAX_TEXT
            ]
        )
    return notes


def _behind_note(results: list[detect.StepResult]) -> str:
    """What the rate the generator could not offer was, and what it did send."""
    last = next(r for r in reversed(results) if r.verdict.limited and r.step.phase != RECOVERY)
    return (
        f"the load generator could not keep up at {last.step.rps:g} rps (it sent about "
        f"{last.stats.sent / last.step.seconds:.0f} a second), so the run stopped climbing: the "
        "service's limit is not known above that"
    )


def _exemplars(kept: list[engine.Kept], sender: Sender) -> list[LoadExemplar]:
    exemplars = []
    for item in kept:
        exchange = sender.remask(item.reply.exchange())
        curl = build_curl(exchange)
        exemplars.append(
            LoadExemplar(
                reason=item.reason,
                exchange=exchange,
                trace_id=item.reply.trace_id,
                curl=curl if len(curl) <= MAX_TEXT else None,
                at_second=item.at_second,
            )
        )
    return exemplars


def _pointed(finding: LoadFinding, exemplars: list[LoadExemplar]) -> LoadFinding:
    """The finding with the first failed request kept from where it began, if there is one."""
    for index, exemplar in enumerate(exemplars):
        seen, began = exemplar.at_second, finding.at_second
        failed = exemplar.reason.startswith("first ")
        if failed and seen is not None and began is not None and seen >= began:
            return finding.model_copy(update={"exemplar": index})
    return finding


async def _run_volume(
    settings: Settings,
    model: ServiceModel,
    service: str,
    operations: list[CanaryOperation],
    credentials: Auth | None,
    say: Callable[[str], None],
    clock: engine.Clock | None,
    transport: httpx.AsyncBaseTransport | None,
) -> LoadRun:
    """Page through what the service holds (`pages.py`) and return the record."""
    started_at = datetime.now(UTC)
    started = time.monotonic()
    async with Sender(
        operations,
        settings.target,
        credentials or Auth({}, {}, frozenset(), ()),
        max_concurrency=1,
        transport=transport,
    ) as sender:
        left_out = await sender.preflight(_preflight_s(settings.budget_s))
        for item in left_out:
            say(f"not read: {item.operation} ({item.why})")
        read = [_operation_name(o) for o in sender.operations]
        say(
            f"reading {len(read)} operation(s), up to {settings.budget_s:.0f}s "
            "(Ctrl-C stops and keeps the results)"
        )
        outcome = await pages.run(
            sender.operations,
            model,
            sender.fetch,
            budget_s=settings.budget_s - (time.monotonic() - started),
            clock=clock or engine.MonotonicClock(),
            say=say,
        )
        exemplars = _exemplars(outcome.kept, sender)
        login_problem = sender.login_problem
    again = _bounded(command_line(settings))
    found = pages.findings(outcome.walks, settings.limits, again)
    series, series_omitted = outcome.recorder.buckets()
    return LoadRun(
        load_id=new_run_id(started_at),
        service=service,
        kind=VOLUME,
        target=redact_url(settings.target),
        started_at=started_at.isoformat(),
        finished_at=datetime.now(UTC).isoformat(),
        tool_version=__version__,
        budget_s=settings.budget_s,
        elapsed_s=time.monotonic() - started if clock is None else outcome.elapsed_s,
        partial=outcome.partial,
        stopped_because=outcome.stopped_because,
        profile=LoadProfile(
            shape=VOLUME,
            max_concurrency=1,
            slo=settings.limits,
            operations=read[:MAX_ITEMS],
            command=again,
        ),
        series=series,
        findings=[_pointed(f, exemplars) for f in found[:MAX_FINDINGS]],
        exemplars=exemplars,
        notes=[*_notes(left_out, login_problem, len(read)), *pages.notes(outcome.walks)],
        series_omitted=series_omitted,
        findings_omitted=max(0, len(found) - MAX_FINDINGS),
    )


async def _run_concurrency(
    settings: Settings,
    model: ServiceModel,
    service: str,
    credentials: Auth | None,
    say: Callable[[str], None],
    clock: engine.Clock | None,
    transport: httpx.AsyncBaseTransport | None,
) -> LoadRun:
    """Race the spec's writes (`races.py`) and return the record."""
    writes, left_out = races.plan(model, has_credential=credentials is not None)
    if not writes:
        named = "; ".join(left_out[:_NOTED]) or "it has no POST or PUT with a JSON body"
        raise ValueError(f"the spec has no write that can be raced: {named}"[:MAX_TEXT])
    started_at = datetime.now(UTC)
    started = time.monotonic()
    async with Sender(
        [write.base for write in writes],
        settings.target,
        credentials or Auth({}, {}, frozenset(), ()),
        max_concurrency=settings.max_concurrency,
        transport=transport,
    ) as sender:
        say(
            f"racing {len(writes)} write(s), {settings.max_concurrency} requests at once, up to "
            f"{settings.budget_s:.0f}s; the records made are left in the service (Ctrl-C stops "
            "and keeps the results)"
        )
        outcome = await races.run(
            writes,
            sender.fetch,
            burst=settings.max_concurrency,
            budget_s=settings.budget_s - (time.monotonic() - started),
            clock=clock or engine.MonotonicClock(),
            say=say,
        )
        exemplars = _exemplars(outcome.kept, sender)
        login_problem = sender.login_problem
    again = _bounded(command_line(settings))
    found = races.findings(outcome, again)
    series, series_omitted = outcome.recorder.buckets()
    return LoadRun(
        load_id=new_run_id(started_at),
        service=service,
        kind=CONCURRENCY,
        target=redact_url(settings.target),
        started_at=started_at.isoformat(),
        finished_at=datetime.now(UTC).isoformat(),
        tool_version=__version__,
        budget_s=settings.budget_s,
        elapsed_s=time.monotonic() - started if clock is None else outcome.elapsed_s,
        partial=outcome.partial,
        stopped_because=outcome.stopped_because,
        profile=LoadProfile(
            shape=CONCURRENCY,
            max_concurrency=settings.max_concurrency,
            slo=settings.limits,
            operations=[write.name[:MAX_TITLE] for write in writes][:MAX_ITEMS],
            command=again,
        ),
        series=series,
        findings=found[:MAX_FINDINGS],
        exemplars=exemplars,
        notes=[*_notes([], login_problem, len(writes)), *races.notes(outcome, left_out)],
        series_omitted=series_omitted,
        findings_omitted=max(0, len(found) - MAX_FINDINGS),
    )


async def run_load(
    settings: Settings,
    model: ServiceModel,
    service: str,
    credentials: Auth | None,
    say: Callable[[str], None],
    *,
    clock: engine.Clock | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    launch: Launch | None = None,
    sample_s: float = SAMPLE_S,
) -> LoadRun:
    """Load the target and return the record. `ValueError` when there is nothing to load, and
    `AuthError` when the login fails."""
    if settings.shape == CONCURRENCY:  # writes, not the safe reads
        check(settings)
        return await _run_concurrency(settings, model, service, credentials, say, clock, transport)
    operations = safe_reads(model, has_credential=credentials is not None)
    if not operations:
        raise ValueError(
            "the spec has no operation that is safe to load: a GET whose parameters it gives "
            "values for"
        )
    if len(redact_url(settings.target)) > MAX_TEXT:  # found out before the load, not after
        raise ValueError(f"--target is longer than the {MAX_TEXT} characters a record holds")
    if settings.shape == VOLUME:
        check(settings)
        return await _run_volume(
            settings, model, service, operations, credentials, say, clock, transport
        )
    planned = make_plan(settings)
    source = None  # built on a thread: finding the container takes `docker` a few seconds
    if settings.metrics is not None:
        source = await asyncio.to_thread(load_metric_source, settings.metrics)
    chaos = None  # the container is looked at before the load, so a wrong name costs nothing
    label = (settings.chaos or "").replace("=", ":", 1)
    if settings.chaos is not None:
        chaos = Chaos(await asyncio.to_thread(load_chaos_target, settings.chaos), label, say)
    before = engine.nothing if chaos is None else chaos.before
    auth = credentials or Auth({}, {}, frozenset(), ())
    started_at = datetime.now(UTC)
    started = time.monotonic()
    async with Sender(
        operations,
        settings.target,
        auth,
        max_concurrency=settings.max_concurrency,
        transport=transport,
    ) as sender:
        left_out = await sender.preflight(_preflight_s(settings.budget_s))
        for item in left_out:
            say(f"not loaded: {item.operation} ({item.why})")
        loaded = [_operation_name(o) for o in sender.operations]
        say(
            f"loading {len(loaded)} operation(s), up to {planned.longest_s:.0f}s "
            "(Ctrl-C stops and keeps the results)"
        )
        workers = worker_count(settings)

        def report(result: detect.StepResult) -> None:
            say(step_line(result))

        samples: list[ResourceSample] = []
        failed_samples: list[str] = []
        sampling: asyncio.Task[None] | None = None
        soak = settings.shape == "soak"

        def drifted(results: Sequence[detect.StepResult]) -> bool:
            return soak and detect.conclusive(_memory(samples), _latency(results))

        def watch() -> None:
            """Start reading the metrics, timed from now, as the series is."""
            nonlocal sampling
            if source is None:
                return
            began = time.monotonic()
            sampling = asyncio.create_task(
                _sample(
                    source,
                    str(settings.metrics).replace("=", ":", 1),
                    samples,
                    failed_samples,
                    lambda: time.monotonic() - began,
                    sample_s,
                )
            )

        try:
            if workers == 1:
                watch()
                outcome = await engine.run(
                    planned,
                    sender,
                    slo=settings.limits,
                    max_concurrency=settings.max_concurrency,
                    budget_s=settings.budget_s - (time.monotonic() - started),
                    clock=clock,
                    on_step=report,
                    drifted=drifted,
                    before=before,
                )
            else:
                fleet = Workers(launch or launch_process)
                await fleet.open(
                    jobs_for(
                        sender.operations,
                        settings.target,
                        auth,
                        settings.limits,
                        settings.max_concurrency,
                        workers,
                    ),
                    settings.budget_s - (time.monotonic() - started),
                )
                ticking = engine.MonotonicClock()  # the one every worker reads
                try:  # until `run_fleet`, which closes them, has them
                    say(f"sending from {workers} processes")
                    fleet.go(ticking.now())
                    watch()
                except BaseException:
                    await fleet.close()
                    raise
                outcome = await engine.run_fleet(
                    planned,
                    fleet,
                    slo=settings.limits,
                    budget_s=settings.budget_s - (time.monotonic() - started),
                    clock=ticking,
                    on_step=report,
                    drifted=drifted,
                    before=before,
                )
        except BaseException:  # the load failed: what it killed still runs again
            await _stop(sampling)
            if chaos is not None:
                await chaos.restore()
            raise
        await _stop(sampling)
        still_down = await _restored(chaos)
        exemplars = _exemplars(outcome.kept, sender)
        login_problem = sender.login_problem or outcome.login_problem
    series, series_omitted = outcome.recorder.buckets()
    found = detect.findings(outcome.results, lambda rps: repro_for(settings, rps))
    if soak:
        again = repro_for(settings, settings.max_rps)
        found += detect.drift_findings(_memory(samples), _latency(outcome.results), again)
    notes = _notes(left_out, login_problem, len(loaded))
    if workers > 1:
        notes.append(f"the load was sent from {workers} processes")
    if soak:
        used = time.monotonic() - started if clock is None else outcome.elapsed_s
        notes += _soak_notes(used, found, source is not None, failed_samples)
    if chaos is not None:
        recovered = outcome.stopped_because == RECOVERED
        notes += _restart_notes(
            label, chaos, series, outcome.results, recovered, restored=still_down is None
        )
    if still_down is not None:
        say(f"error: {still_down}")
        found.insert(
            0,
            LoadFinding(
                kind="still_down",
                title=f"{label} is still down"[:MAX_TITLE],
                detail=still_down[:MAX_TEXT],
            ),
        )
    if outcome.stopped_because == GENERATOR_LIMIT:
        notes.insert(0, _behind_note(outcome.results))
    return LoadRun(
        load_id=new_run_id(started_at),
        service=service,
        kind=KINDS.get(settings.shape, KIND),
        target=redact_url(settings.target),
        started_at=started_at.isoformat(),
        finished_at=datetime.now(UTC).isoformat(),
        tool_version=__version__,
        budget_s=settings.budget_s,
        elapsed_s=time.monotonic() - started if clock is None else outcome.elapsed_s,
        partial=outcome.partial,
        stopped_because=outcome.stopped_because,
        profile=LoadProfile(
            shape=settings.shape,
            start_rps=settings.start_rps,
            max_rps=settings.max_rps,
            step_seconds=settings.step_seconds,
            hold_seconds=settings.hold_seconds,
            max_concurrency=settings.max_concurrency,
            slo=settings.limits,
            operations=loaded[:MAX_ITEMS],
            command=_bounded(command_line(settings)),
        ),
        series=series,
        samples=samples[:MAX_SAMPLES],
        samples_omitted=max(0, len(samples) - MAX_SAMPLES),
        findings=[_pointed(f, exemplars) for f in found[:MAX_FINDINGS]],
        exemplars=exemplars,
        notes=notes,
        series_omitted=series_omitted,
        findings_omitted=max(0, len(found) - MAX_FINDINGS),
    )


def load(
    settings: Settings,
    model: ServiceModel,
    service: str,
    credentials: Auth | None,
    say: Callable[[str], None],
    *,
    clock: engine.Clock | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    launch: Launch | None = None,
    sample_s: float = SAMPLE_S,
) -> LoadRun:
    return asyncio.run(
        run_load(
            settings,
            model,
            service,
            credentials,
            say,
            clock=clock,
            transport=transport,
            launch=launch,
            sample_s=sample_s,
        )
    )
