"""The pure logic of a load run: its plan, its figures and its findings."""

from __future__ import annotations

from collections import Counter
from dataclasses import replace

import pytest

from hermetic.contract.load import MAX_ITEMS, MAX_SERIES, LoadSLO
from hermetic.load.detect import StepResult, Verdict, findings, judge
from hermetic.load.profile import CONFIRM, RAMP, RECOVERY, Controller, Step, plan
from hermetic.load.series import STALLED, Recorder, StepStats, _capped, error_class, percentile

SLO = LoadSLO(p99_ms=500, error_rate=0.01)


def _ramp(**overrides: float) -> list[float]:
    fields: dict[str, float] = {
        "start_rps": 10,
        "max_rps": 100,
        "step_seconds": 20,
        "budget_s": 300,
        **overrides,
    }
    return [s.rps for s in plan("ramp", **fields).levels]


def test_a_ramp_climbs_in_equal_levels_and_fits_its_budget() -> None:
    built = plan("ramp", start_rps=10, max_rps=100, step_seconds=20, budget_s=300)
    assert [s.rps for s in built.levels] == [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
    assert built.recovery == Step(RECOVERY, 10, 30)
    assert built.longest_s <= 300


def test_a_short_budget_gives_fewer_levels_and_one_rate_gives_one() -> None:
    assert _ramp(budget_s=105) == [10, 55, 100]
    assert _ramp(max_rps=10) == [10]


def test_a_hold_a_ramp_does_not_use_does_not_refuse_it() -> None:
    assert plan(
        "ramp", start_rps=10, max_rps=30, step_seconds=20, budget_s=300, hold_seconds=2, stall_s=5
    )


def test_a_step_profile_jumps_and_holds() -> None:
    built = plan("step", start_rps=5, max_rps=50, step_seconds=10, hold_seconds=60, budget_s=300)
    assert built.levels == (Step(RAMP, 5, 10), Step(RAMP, 50, 60))
    assert (
        plan("step", start_rps=5, max_rps=50, step_seconds=10, budget_s=300).levels[1].seconds == 10
    )


@pytest.mark.parametrize(
    ("shape", "fields"),
    [
        ("ramp", {"start_rps": 0}),
        ("ramp", {"start_rps": 200}),
        ("ramp", {"step_seconds": 0.5}),
        ("ramp", {"budget_s": 40}),
        ("ramp", {"budget_s": 20, "max_rps": 10}),
        ("step", {"budget_s": 40}),
        ("spiral", {}),
        ("ramp", {"stall_s": 20}),  # a level no longer than the wait for an answer
        ("step", {"stall_s": 5, "hold_seconds": 4}),
        ("ramp", {"stall_s": 16}),  # a recovery whose judged half is no longer than it
        ("ramp", {"start_rps": 0.05, "budget_s": 100}),  # a recovery that sends nothing
        ("step", {"hold_seconds": -5}),
        ("ramp", {"max_rps": float("inf")}),
        ("step", {"budget_s": float("nan")}),
    ],
)
def test_a_plan_that_cannot_be_run_is_refused(shape: str, fields: dict[str, float]) -> None:
    arguments: dict[str, float] = {
        "start_rps": 10,
        "max_rps": 100,
        "step_seconds": 20,
        "budget_s": 300,
        **fields,
    }
    with pytest.raises(ValueError):
        plan(shape, **arguments)


def _controller() -> Controller:
    return Controller(plan("ramp", start_rps=10, max_rps=30, step_seconds=20, budget_s=95))


def test_a_healthy_run_climbs_then_recovers_and_ends() -> None:
    controller = _controller()
    steps = [controller.next(), controller.next(), controller.next()]
    assert [(s.phase, s.rps) for s in steps if s] == [(RAMP, 10), (RAMP, 30), (RECOVERY, 10)]
    assert controller.next() is None
    assert controller.stopped_because == "completed"


def test_a_breach_is_confirmed_before_the_climb_stops() -> None:
    controller = _controller()
    controller.next()
    confirm = controller.next(broke=True)
    assert confirm == Step(CONFIRM, 10, 20)
    recovery = controller.next(broke=True)
    assert recovery is not None and recovery.phase == RECOVERY
    assert controller.stopped_because == "breakpoint_found"


def test_a_breach_that_does_not_repeat_lets_the_climb_go_on() -> None:
    controller = _controller()
    controller.next()
    controller.next(broke=True)
    following = controller.next()
    assert following is not None and (following.phase, following.rps) == (RAMP, 30)


def test_a_run_has_one_confirmation_and_stays_inside_its_budget() -> None:
    built = plan("ramp", start_rps=10, max_rps=30, step_seconds=20, budget_s=95)
    controller = Controller(built)
    steps = [controller.next()]
    outcomes = [True, False, True]  # the first level breaks once, the second breaks too
    for broke in outcomes:
        steps.append(controller.next(broke=broke))
    assert [s.phase for s in steps if s] == [RAMP, CONFIRM, RAMP, RECOVERY]
    assert sum(s.seconds for s in steps if s) <= built.longest_s <= 95
    assert controller.stopped_because == "breakpoint_found"


def test_an_outage_goes_straight_to_recovery() -> None:
    controller = _controller()
    controller.next()
    recovery = controller.next(broke=True, outage=True)
    assert recovery is not None and recovery.phase == RECOVERY
    assert controller.stopped_because == "outage"
    assert controller.next(outage=True) is None


def test_which_answers_count_as_errors() -> None:
    assert [error_class(s) for s in (200, 404, 408, 429, 500)] == [None, None, "408", "429", "500"]
    assert [error_class(s) for s in (401, 403)] == ["401", "403"]
    assert error_class(None, "timeout") == "timeout"
    assert error_class(None) is None


def test_percentiles_are_by_nearest_rank() -> None:
    values = [float(n) for n in range(1, 101)]
    assert (percentile(values, 0.5), percentile(values, 0.99)) == (50, 99)
    assert percentile([7.0], 0.99) == 7
    assert percentile([], 0.5) is None


def test_requests_are_counted_by_second_and_by_step() -> None:
    recorder = Recorder()
    first = recorder.sent(0, 0.1, target_rps=2)
    second = recorder.sent(0, 0.6, target_rps=2)
    recorder.skipped(0, 0.7, target_rps=2)
    recorder.done(first, 0.3)
    recorder.done(second, 2.6, "503")
    stats = recorder.step_stats(0, 3.0, stall_s=1)
    assert (stats.sent, stats.skipped, stats.completed) == (2, 1, 2)
    assert stats.errors == {"503": 1} and stats.error_rate == 0.5
    assert stats.p50_ms == pytest.approx(200) and stats.p99_ms == pytest.approx(2000)
    buckets, omitted = recorder.buckets()
    assert omitted == 0
    assert [(b.second, b.sent, b.completed) for b in buckets] == [(0, 2, 1), (1, 0, 0), (2, 0, 1)]
    assert buckets[0].in_flight == 2 and buckets[0].target_rps == 2
    assert buckets[1].p99_ms is None and buckets[2].errors == {"503": 1}


def test_a_request_that_hangs_counts_against_its_step() -> None:
    recorder = Recorder()
    recorder.sent(0, 0.0, target_rps=1)
    recorder.sent(1, 0.0, target_rps=1)
    recorder.sent(0, 9.5, target_rps=1)  # too fresh to call
    stats = recorder.step_stats(0, 10.0, stall_s=5)
    assert stats.errors == {STALLED: 1} and stats.completed == 1
    assert stats.p99_ms == pytest.approx(10000)


def test_an_empty_run_has_no_buckets_and_no_error_rate() -> None:
    recorder = Recorder()
    assert recorder.buckets() == ([], 0)
    assert recorder.step_stats(0, 0, stall_s=1).error_rate == 0


def test_the_series_and_its_error_classes_stay_within_the_record_caps() -> None:
    recorder = Recorder()
    recorder.sent(0, MAX_SERIES + 4.0, target_rps=1)
    buckets, omitted = recorder.buckets()
    assert len(buckets) == MAX_SERIES and omitted == 5
    many = Counter({str(500 + n): 100 - n for n in range(MAX_ITEMS + 5)})
    capped = _capped(many)
    assert len(capped) == MAX_ITEMS and sum(capped.values()) == sum(many.values())


def _stats(**overrides: object) -> StepStats:
    fields: dict[str, object] = {
        "sent": 100,
        "skipped": 0,
        "completed": 100,
        "errors": {},
        "p50_ms": 20.0,
        "p95_ms": 50.0,
        "p99_ms": 80.0,
        **overrides,
    }
    return StepStats(**fields)  # type: ignore[arg-type]


def test_a_step_within_its_limits_breaks_nothing() -> None:
    assert judge(_stats(), SLO) == Verdict()
    assert judge(_stats(p99_ms=9000.0, errors={"500": 50}), LoadSLO()) == Verdict()


def test_each_limit_is_judged_with_its_evidence() -> None:
    verdict = judge(_stats(p99_ms=900.0, errors={"500": 5}, skipped=50), SLO)
    assert verdict.broke == ("latency", "errors", "saturation") and len(verdict.evidence) == 3
    assert not verdict.outage
    assert judge(_stats(errors={"dropped": 60, "unreachable": 40}), SLO).outage


def _result(
    phase: str, rps: float, broke: tuple[str, ...] = (), outage: bool = False, **stats: object
) -> StepResult:
    return StepResult(
        Step(phase, rps, 10), int(rps), _stats(**stats), Verdict(broke, ("seen",), outage)
    )


def _repro(rps: float) -> str:
    return f"hermetic load --max-rps {rps:g}"


def test_a_confirmed_breach_names_the_level_and_the_last_healthy_one() -> None:
    results = [
        _result(RAMP, 10),
        _result(RAMP, 20, ("latency",)),
        _result(CONFIRM, 20, ("latency",)),
        _result(RECOVERY, 10),
    ]
    (found,) = findings(results, _repro)
    assert found.kind == "latency_knee"
    assert found.title == "breaks at 20 rps (healthy at 10 rps)"
    assert found.repro == "hermetic load --max-rps 20" and found.confidence is None
    assert "slowed down" in found.detail


def test_shed_load_and_hard_failures_are_told_apart() -> None:
    shed = [_result(RAMP, 10, ("errors",), errors={"429": 9, "500": 1})]
    hard = [_result(RAMP, 10, ("saturation",), errors={"500": 9})]
    (first,) = findings(shed, _repro)
    (second,) = findings(hard, _repro)
    assert first.kind == "error_spike" and "graceful" in first.detail
    assert second.kind == "saturation" and "piled up" in second.detail
    (third,) = findings([_result(RAMP, 10, ("errors",), errors={"500": 9})], _repro)
    (fourth,) = findings([_result(RAMP, 10, ("latency",), errors={"429": 1})], _repro)
    assert "outright" in third.detail and "slowed down" in fourth.detail
    assert "no healthy level" in first.title and first.confidence is not None


def test_a_service_that_does_not_come_back_is_a_finding_of_its_own() -> None:
    results = [
        _result(RAMP, 20, ("errors",)),
        _result(CONFIRM, 20, ("errors",)),
        _result(RECOVERY, 10, ("latency",)),
    ]
    assert [f.kind for f in findings(results, _repro)] == ["error_spike", "no_recovery"]


def test_an_outage_leads_and_is_not_also_a_breakpoint() -> None:
    results = [_result(RAMP, 20, ("errors",), outage=True), _result(RECOVERY, 10, outage=True)]
    assert [f.kind for f in findings(results, _repro)] == ["outage", "no_recovery"]


def test_a_bad_step_that_does_not_repeat_is_reported_as_seen_once() -> None:
    results = [_result(RAMP, 20, ("latency",)), _result(CONFIRM, 20), _result(RAMP, 30)]
    (found,) = findings(results, _repro)
    assert found.kind == "unconfirmed_breach" and found.confidence == "seen once"


def test_a_healthy_run_has_no_findings() -> None:
    assert findings([_result(RAMP, 10), _result(RECOVERY, 10)], _repro) == []


def test_a_recovery_that_fails_is_told_even_when_the_climb_was_clean() -> None:
    results = [_result(RAMP, 20), _result(RECOVERY, 10, ("latency",))]
    assert [f.kind for f in findings(results, _repro)] == ["no_recovery"]


def test_an_outage_that_begins_in_the_recovery_is_told_once() -> None:
    results = [_result(RAMP, 20), _result(RECOVERY, 10, outage=True, errors={"dropped": 4})]
    (found,) = findings(results, _repro)
    assert found.kind == "outage" and found.evidence == ["dropped: 4"]


def test_a_second_level_to_break_is_believed_without_running_it_again() -> None:
    results = [
        _result(RAMP, 10, ("latency",)),
        _result(CONFIRM, 10),
        _result(RAMP, 20, ("latency",)),
        _result(RECOVERY, 10),
    ]
    broke, once = findings(results, _repro)
    assert broke.title.startswith("breaks at 20 rps") and "second level" in str(broke.confidence)
    assert once.kind == "unconfirmed_breach"


def test_evidence_stays_one_short_line_however_many_error_classes_there_are() -> None:
    errors = {str(500 + n): n + 1 for n in range(60)}
    verdict = judge(_stats(completed=2000, errors=errors), SLO)
    (line,) = verdict.evidence
    assert len(line) <= 300 and "559: 60" in line and "others:" in line


def test_a_quiet_second_keeps_the_rate_asked_for_and_what_is_waiting() -> None:
    recorder = Recorder()
    token = recorder.sent(0, 0.5, target_rps=0.5)
    recorder.done(token, 3.5)
    recorder.skipped(0, 4.0, target_rps=2)
    buckets, _ = recorder.buckets()
    assert [b.target_rps for b in buckets] == [0.5, 0.5, 0.5, 0.5, 2]
    assert [b.in_flight for b in buckets] == [1, 1, 1, 1, 0]


def test_requests_only_left_waiting_are_slow_not_failed() -> None:
    results = [_result(RAMP, 10, ("latency", "errors"), errors={"stalled": 24})]
    (found,) = findings(results, _repro)
    assert "slowed down" in found.detail


def test_requests_the_generator_did_not_send_are_not_held_against_the_service() -> None:
    behind = judge(_stats(skipped=50, behind=50), SLO)
    assert behind.broke == () and behind.limited and "fell behind" in behind.evidence[0]
    mostly_behind = judge(_stats(skipped=50, behind=30), SLO)
    assert mostly_behind.broke == () and mostly_behind.limited
    mostly_full = judge(_stats(skipped=50, behind=10), SLO)
    assert mostly_full.broke == ("saturation",) and not mostly_full.limited
    assert "50 of 150" in mostly_full.evidence[0] and mostly_full.evidence[0].endswith("for 40")
    tied = judge(_stats(skipped=50, behind=25), SLO)
    assert tied.broke == ("saturation",) and not tied.limited
    # Over a tenth only together, and most of them the service's.
    together = judge(_stats(sent=890, skipped=110, behind=40), SLO)
    assert together.broke == ("saturation",) and not together.limited
    assert judge(_stats(skipped=5, behind=5), SLO) == Verdict()


def test_a_level_the_generator_could_not_offer_is_not_called_healthy() -> None:
    limited = _result(RAMP, 20)
    limited = replace(limited, verdict=Verdict(limited=True))
    results = [_result(RAMP, 10), limited, _result(RAMP, 30, ("latency",))]
    (found,) = findings(results, _repro)
    assert found.title == "breaks at 30 rps (healthy at 10 rps)"


def test_a_breach_the_generator_could_not_repeat_stays_a_finding() -> None:
    again = replace(_result(CONFIRM, 20), verdict=Verdict(limited=True))
    results = [_result(RAMP, 10), _result(RAMP, 20, ("latency",)), again, _result(RECOVERY, 10)]
    (found,) = findings(results, _repro)
    assert found.kind == "latency_knee" and "could not send" in str(found.confidence)


def test_latency_seen_while_the_generator_ran_late_is_in_doubt() -> None:
    late = _result(RAMP, 20, ("latency",), skipped=5, behind=5)
    (found,) = findings([late, _result(RECOVERY, 10)], _repro)
    assert str(found.confidence).startswith("not run again")
    assert str(found.confidence).endswith("some of the latency may be its own")
    again = _result(CONFIRM, 20, ("latency",))
    (found,) = findings([late, again, _result(RECOVERY, 10)], _repro)
    assert "some of the latency may be its own" in str(found.confidence)
    errors = _result(RAMP, 20, ("errors",), skipped=5, behind=5)
    (found,) = findings([errors, _result(CONFIRM, 20, ("errors",))], _repro)
    assert found.confidence is None
