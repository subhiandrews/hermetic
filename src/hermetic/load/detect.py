"""Judging a step against the limits, and turning the steps of a run into findings.

Every finding is a rule over the figures, with the figures as its evidence.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from hermetic.contract.load import LoadFinding, LoadSLO
from hermetic.contract.record import NoResponse
from hermetic.load.profile import AFTER, BEFORE, CONFIRM, MIN_AFTER, RAMP, RECOVERY, SOAK, Step
from hermetic.load.series import STALLED, StepStats

SKIPPED_LIMIT = 0.1  # of what a step should have sent
LATE_SHARE = 0.01  # unsent by a late generator, past which its latency is in doubt
SHED_SHARE = 0.8  # of the errors: 429 and 503 are the service turning work away
_SHED = ("429", "503")
_GONE: tuple[NoResponse, ...] = ("dropped", "unreachable")
_CLASSES_SHOWN = 5  # in one line of evidence, which the record bounds

LATENCY, ERRORS, SATURATION = "latency", "errors", "saturation"
_KINDS = {LATENCY: "latency_knee", ERRORS: "error_spike", SATURATION: "saturation"}

# Drift: a rise over a soak, read from a straight line fitted to what follows the warm-up.
WARMUP_SHARE = 0.2  # of the readings, left out: caches and pools are still filling
MIN_POINTS = 6  # after the warm-up
CONCLUSIVE_POINTS = 12  # and this fit, and a soak need not go on
CONCLUSIVE_FIT = 0.9
Points = Sequence[tuple[float, float]]  # (second of the run, value)

Repro = Callable[[float], str | None]  # the command from the start to that rate


@dataclass(frozen=True)
class Verdict:
    broke: tuple[str, ...] = ()  # which of latency, errors and saturation
    evidence: tuple[str, ...] = ()
    outage: bool = False
    limited: bool = False  # the generator could not offer the rate: no fault of the service


@dataclass(frozen=True)
class StepResult:
    step: Step
    started_second: int
    stats: StepStats
    verdict: Verdict


def error_classes(errors: dict[str, int]) -> list[str]:
    """`class: count`, the commonest first, the rest added up."""
    ranked = sorted(errors.items(), key=lambda item: (-item[1], item[0]))
    shown = [f"{name}: {count}" for name, count in ranked[:_CLASSES_SHOWN]]
    rest = sum(count for _, count in ranked[_CLASSES_SHOWN:])
    return [*shown, f"others: {rest}"] if rest else shown


def judge(stats: StepStats, slo: LoadSLO) -> Verdict:
    broke: list[str] = []
    evidence: list[str] = []
    if slo.p99_ms is not None and stats.p99_ms is not None and stats.p99_ms > slo.p99_ms:
        broke.append(LATENCY)
        evidence.append(f"p99 {stats.p99_ms:.0f} ms, over {slo.p99_ms:.0f} ms")
    if slo.error_rate is not None and stats.error_rate > slo.error_rate:
        broke.append(ERRORS)
        classes = ", ".join(error_classes(stats.errors))
        evidence.append(f"{stats.error_rate:.1%} errors, over {slo.error_rate:.1%} ({classes})")
    planned = stats.sent + stats.skipped
    limited = False
    if planned and stats.skipped / planned > SKIPPED_LIMIT:
        missed = f"{stats.skipped} of {planned} requests due were not sent"
        full = stats.skipped - stats.behind
        # Blamed on whichever caused most of them; on the service when they are equal.
        if stats.behind > full:
            limited = True
            evidence.append(f"{missed}: the load generator fell behind for {stats.behind}")
        else:
            broke.append(SATURATION)
            evidence.append(f"{missed}: too many were already waiting for {full}")
    gone = sum(stats.errors.get(name, 0) for name in _GONE)
    outage = stats.completed > 0 and gone == stats.completed
    return Verdict(tuple(broke), tuple(evidence), outage, limited)


def _rate(rps: float) -> str:
    return f"{rps:g} rps"


def _nature(result: StepResult) -> str:
    """How the service failed: by slowing, by turning work away, or by failing at it."""
    stats = result.stats
    total = sum(count for name, count in stats.errors.items() if name != STALLED)
    if ERRORS not in result.verdict.broke or not total:  # a request still waiting is slow
        if LATENCY in result.verdict.broke or stats.errors.get(STALLED):
            return "Requests slowed down past the latency limit."
        return "Requests piled up faster than they were answered."
    shed = sum(stats.errors.get(name, 0) for name in _SHED)
    if shed / total >= SHED_SHARE:
        return "The service turned work away (429 or 503), which is a graceful limit."
    return "Requests failed outright, so the service does not shed load cleanly."


@dataclass(frozen=True)
class Trend:
    start: float  # of the fitted line, where the warm-up ends
    end: float
    seconds: float  # between the two
    fit: float  # R squared: how much of the movement the line explains
    points: int

    @property
    def per_minute(self) -> float:
        return (self.end - self.start) * 60 / self.seconds


def trend(points: Points) -> Trend | None:
    """The line through what follows the warm-up, or None when there is too little to say."""
    used = points[int(len(points) * WARMUP_SHARE) :]
    if len(used) < MIN_POINTS or used[-1][0] <= used[0][0]:
        return None
    mean_x = sum(x for x, _ in used) / len(used)
    mean_y = sum(y for _, y in used) / len(used)
    spread = sum((x - mean_x) ** 2 for x, _ in used)
    slope = sum((x - mean_x) * (y - mean_y) for x, y in used) / spread
    total = sum((y - mean_y) ** 2 for _, y in used)
    left = sum((y - (mean_y + slope * (x - mean_x))) ** 2 for x, y in used)
    first, last = used[0][0], used[-1][0]
    return Trend(
        start=mean_y + slope * (first - mean_x),
        end=mean_y + slope * (last - mean_x),
        seconds=last - first,
        fit=1 - left / total if total else 0.0,
        points=len(used),
    )


@dataclass(frozen=True)
class _Rule:
    what: str
    unit: str
    scale: float  # of the value, to the unit shown
    growth: float  # the least rise, as a share of where it started
    floor: float  # and the least in itself
    fit: float
    causes: tuple[str, ...]


_MEMORY = _Rule(
    "memory",
    "MiB",
    1024**2,
    0.2,
    10 * 1024**2,
    0.8,
    ("a memory leak", "a cache or pool that grows without a bound"),
)
_LATENCY_DRIFT = _Rule(
    "p95 latency",
    "ms",
    1,
    0.5,
    20,
    0.7,
    ("a queue or backlog that grows", "data that accumulates and slows each request"),
)


def _drift(points: Points, rule: _Rule) -> Trend | None:
    """The trend, if it is a drift by `rule`."""
    line = trend(points)
    if line is None or line.fit < rule.fit:
        return None
    return line if line.end - line.start >= max(rule.floor, rule.growth * line.start) else None


def conclusive(memory: Points, latency: Points) -> bool:
    """Whether a soak has seen enough: a steady drift over many readings."""
    lines = (_drift(memory, _MEMORY), _drift(latency, _LATENCY_DRIFT))
    return any(
        line is not None and line.points >= CONCLUSIVE_POINTS and line.fit >= CONCLUSIVE_FIT
        for line in lines
    )


def drift_findings(memory: Points, latency: Points, repro: str | None) -> list[LoadFinding]:
    found = []
    for points, rule in ((memory, _MEMORY), (latency, _LATENCY_DRIFT)):
        line = _drift(points, rule)
        if line is None:
            continue
        start, end = line.start / rule.scale, line.end / rule.scale
        found.append(
            LoadFinding(
                kind="drift",
                title=f"{rule.what} kept rising: {start:.0f} to {end:.0f} {rule.unit}",
                detail=f"About {line.per_minute / rule.scale:.1f} {rule.unit} a minute over "
                f"{line.seconds / 60:.1f} minutes at a steady rate.",
                at_second=int(points[int(len(points) * WARMUP_SHARE)][0]),
                evidence=[f"fit {line.fit:.2f} over {line.points} readings"],
                probable_causes=list(rule.causes),
                repro=repro,
            )
        )
    return found


def _soak_findings(results: Sequence[StepResult], repro: Repro) -> list[LoadFinding]:
    """The windows that broke a limit: two in a row are the service not holding the rate."""
    found: list[LoadFinding] = []
    gone = next((r for r in results if r.verdict.outage), None)
    if gone is not None:
        found.append(_outage(gone, repro))
    broke = [bool(r.verdict.broke) and not r.verdict.outage for r in results]
    # Two in a row, wherever they are, count over a lone bad window before them.
    pair = next((i for i in range(len(broke) - 1) if broke[i] and broke[i + 1]), None)
    index = pair if pair is not None else next((i for i, bad in enumerate(broke) if bad), None)
    if index is None:
        return found
    result, again = results[index], pair is not None
    minutes = result.started_second / 60
    found.append(
        LoadFinding(
            kind=_KINDS[result.verdict.broke[0]] if again else "unconfirmed_breach",
            title=f"stopped holding {_rate(result.step.rps)} after {minutes:.1f} min"
            if again
            else f"one bad window after {minutes:.1f} min, not repeated",
            detail=_nature(result) if again else "",
            at_second=result.started_second,
            evidence=list(result.verdict.evidence),
            repro=repro(result.step.rps),
            confidence=None if again else "seen once",
        )
    )
    return found


def _restart_findings(results: Sequence[StepResult], repro: Repro) -> list[LoadFinding]:
    """A service still over its limits in the last window after its container came back. What
    failed while the container was down is expected, and is not a finding; nor is a run cut short
    in the first window after the restart, which usually holds the start-up itself."""
    after = [r for r in results if r.step.phase == AFTER]
    if len(after) < MIN_AFTER or not (after[-1].verdict.broke or after[-1].verdict.outage):
        return []
    last = after[-1]
    waited = last.started_second + last.step.seconds - after[0].started_second
    return [
        LoadFinding(
            kind="no_recovery",
            title=f"not back within its limits {waited:.0f}s after the restart",
            detail="The container was killed and started again, and the last window of the run "
            "was still over the limits.",
            at_second=after[0].started_second,
            evidence=list(last.verdict.evidence),
            probable_causes=[
                "the service does not connect again to a dependency that went away",
                "a slow start: a warm-up, migrations or a cache to fill",
                "state the service needs was lost with the process",
            ],
            repro=repro(last.step.rps),
        )
    ]


def _outage(gone: StepResult, repro: Repro) -> LoadFinding:
    return LoadFinding(
        kind="outage",
        title=f"stopped answering at {_rate(gone.step.rps)}",
        detail="Every request of the step was dropped or refused a connection.",
        at_second=gone.started_second,
        evidence=error_classes(gone.stats.errors),
        repro=repro(gone.step.rps),
    )


def findings(results: Sequence[StepResult], repro: Repro) -> list[LoadFinding]:
    """What a run found, the most serious first."""
    if results and results[0].step.phase == SOAK:
        return _soak_findings(results, repro)
    if results and results[0].step.phase == BEFORE:
        return _restart_findings(results, repro)
    found: list[LoadFinding] = []
    gone = next((r for r in results if r.verdict.outage), None)
    if gone is not None:
        found.append(_outage(gone, repro))
    unconfirmed: list[StepResult] = []
    for index, result in enumerate(results):
        if result.step.phase != RAMP or not result.verdict.broke or result.verdict.outage:
            continue
        following = results[index + 1] if index + 1 < len(results) else None
        if following is not None and following.step.phase == CONFIRM:
            if following.verdict.broke or following.verdict.outage:
                confidence = None
            elif following.verdict.limited:  # neither seen again nor cleared
                confidence = "not confirmed: the load generator could not send that rate again"
            else:
                unconfirmed.append(result)
                continue
        elif following is not None and following.step.phase == RECOVERY:
            confidence = "not run again: the second level to break"
        else:
            confidence = "not confirmed: the run ended first"
        found.append(_breakpoint(result, results[:index], repro, confidence))
        break
    recovery = next((r for r in results if r.step.phase == RECOVERY), None)
    # An outage that began in the recovery is already told, as the outage.
    if recovery and recovery is not gone and (recovery.verdict.broke or recovery.verdict.outage):
        found.append(
            LoadFinding(
                kind="no_recovery",
                title=f"did not recover at {_rate(recovery.step.rps)}",
                detail="The load went back to the starting rate and the service was over its "
                "limits there.",
                at_second=recovery.started_second,
                evidence=list(recovery.verdict.evidence),
            )
        )
    for result in unconfirmed:
        found.append(
            LoadFinding(
                kind="unconfirmed_breach",
                title=f"one bad step at {_rate(result.step.rps)}, not repeated",
                at_second=result.started_second,
                evidence=list(result.verdict.evidence),
                repro=repro(result.step.rps),
                confidence="seen once",
            )
        )
    return found


def _breakpoint(
    result: StepResult, before: Sequence[StepResult], repro: Repro, confidence: str | None
) -> LoadFinding:
    healthy = [
        r.step.rps
        for r in before
        if r.step.phase == RAMP and not r.verdict.broke and not r.verdict.limited
    ]
    last = f"healthy at {_rate(max(healthy))}" if healthy else "no healthy level seen"
    due = result.stats.sent + result.stats.skipped
    late = LATENCY in result.verdict.broke and result.stats.behind > due * LATE_SHARE
    if late:
        doubt = "the load generator was running late here: some of the latency may be its own"
        confidence = f"{confidence}; {doubt}" if confidence else doubt
    # Latency usually moves before errors do, so a step that broke both is called by latency.
    return LoadFinding(
        kind=_KINDS[result.verdict.broke[0]],
        title=f"breaks at {_rate(result.step.rps)} ({last})",
        detail=_nature(result),
        at_second=result.started_second,
        evidence=list(result.verdict.evidence),
        repro=repro(result.step.rps),
        confidence=confidence,
    )
