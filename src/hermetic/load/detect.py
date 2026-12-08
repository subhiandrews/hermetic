"""Judging a step against the limits, and turning the steps of a run into findings.

Every finding is a rule over the figures, with the figures as its evidence.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from dataclasses import dataclass

from hermetic.contract.load import LoadFinding, LoadSLO
from hermetic.contract.record import NoResponse
from hermetic.load.profile import CONFIRM, RAMP, RECOVERY, Step
from hermetic.load.series import STALLED, StepStats

SKIPPED_LIMIT = 0.1  # of what a step should have sent
LATE_SHARE = 0.01  # unsent by a late generator, past which its latency is in doubt
SHED_SHARE = 0.8  # of the errors: 429 and 503 are the service turning work away
_SHED = ("429", "503")
_GONE: tuple[NoResponse, ...] = ("dropped", "unreachable")
_CLASSES_SHOWN = 5  # in one line of evidence, which the record bounds

LATENCY, ERRORS, SATURATION = "latency", "errors", "saturation"
_KINDS = {LATENCY: "latency_knee", ERRORS: "error_spike", SATURATION: "saturation"}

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


def _classes(errors: dict[str, int]) -> list[str]:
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
        classes = ", ".join(_classes(stats.errors))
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


def findings(results: Sequence[StepResult], repro: Repro) -> list[LoadFinding]:
    """What a run found, the most serious first."""
    found: list[LoadFinding] = []
    gone = next((r for r in results if r.verdict.outage), None)
    if gone is not None:
        found.append(
            LoadFinding(
                kind="outage",
                title=f"stopped answering at {_rate(gone.step.rps)}",
                detail="Every request of the step was dropped or refused a connection.",
                at_second=gone.started_second,
                evidence=_classes(gone.stats.errors),
                repro=repro(gone.step.rps),
            )
        )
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
