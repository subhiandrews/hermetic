"""The shape of a load run, fitted into its time box, and which step comes next.

Pure code: no clock and no network. A `ramp` climbs from `start_rps` to `max_rps` in equal
levels; a `step` holds `start_rps` and then jumps to `max_rps`. Both end by going back to
`start_rps`, to see whether the service recovers (judged on the second half of that step).
A `soak` holds `max_rps` for the whole budget, as windows of `step_seconds` judged one by one, to
see what changes with time; it ends early on drift that is conclusive. A `restart` holds `max_rps`
too: one window before a container is killed, the time it stays down, then windows until one is
back within the limits (`chaos.py` does the killing, between the steps).

The first level that breaks the limits is run once more before it is believed. A run has that
one confirmation only, so that it stays inside its time box: if it passes, the climb goes on,
and the next level that breaks ends it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

DEFAULT_BUDGET_S = 300.0
MAX_LEVELS = 10
DEFAULT_RECOVERY_S = 30.0
RECOVERY_SHARE = 0.2  # of the budget, at most
SLACK_S = 1.0  # left unplanned, so steps that run late do not cost the last one

RAMP, CONFIRM, RECOVERY, SOAK = "ramp", "confirm", "recovery", "soak"
BEFORE, DOWN, AFTER = "before", "down", "after"  # the steps of a `restart`
RESTART = "restart"  # the shape
MIN_AFTER = 2  # windows after the restart: the first usually holds the start-up itself
# The fewest a soak can see a latency trend in: one is warm-up, and `detect.MIN_POINTS` remain.
MIN_WINDOWS = 7
BROKEN_WINDOWS = 2  # in a row, and the soak stops: the service is not holding the rate
GENERATOR_LIMIT = "generator_limit"  # why a run stopped: it could not send as fast as asked
RECOVERED = "recovered"  # a window after the restart was within the limits
UNHEALTHY = "unhealthy"  # over its limits before anything was killed, so nothing was


@dataclass(frozen=True)
class Step:
    phase: str  # `ramp`, `confirm`, `recovery`, `soak`, or `before`, `down`, `after`
    rps: float
    seconds: float


@dataclass(frozen=True)
class Plan:
    levels: tuple[Step, ...]  # the climb, in order; the windows of a soak or a restart
    confirm_seconds: float
    recovery: Step | None  # a soak and a restart have none: they never leave their rate

    @property
    def longest_s(self) -> float:
        """The longest the steps can take: every level, one confirmation and the recovery."""
        recovery_s = 0 if self.recovery is None else self.recovery.seconds
        return sum(s.seconds for s in self.levels) + self.confirm_seconds + recovery_s


def plan(
    shape: str,
    *,
    start_rps: float,
    max_rps: float,
    step_seconds: float,
    budget_s: float,
    hold_seconds: float = 0,
    stall_s: float = 0,
    down_seconds: float = 0,
) -> Plan:
    """The plan, or `ValueError` when it cannot be run inside `budget_s`. A confirmation and the
    recovery are set aside first, so a long climb cannot starve them."""
    numbers = (start_rps, max_rps, step_seconds, budget_s, hold_seconds, down_seconds)
    if not all(math.isfinite(n) for n in numbers) or hold_seconds < 0:
        raise ValueError("rates and times must be finite numbers, and a hold cannot be negative")
    if not 0 < start_rps <= max_rps:
        raise ValueError("the rates must be positive, with the start no higher than the maximum")
    if step_seconds < 1:
        raise ValueError("a step must last at least a second")
    if shape == "soak":
        return _soak(max_rps, step_seconds, budget_s, stall_s)
    if shape == RESTART:
        return _restart(max_rps, step_seconds, down_seconds, budget_s, stall_s)
    recovery_s = min(DEFAULT_RECOVERY_S, budget_s * RECOVERY_SHARE)
    # A request counts as hung once it has waited `stall_s`: a shorter level would never see one.
    if min(step_seconds, (shape == "step" and hold_seconds) or step_seconds) <= stall_s:
        raise ValueError(f"a level must last longer than {stall_s:g}s, the wait for an answer")
    if recovery_s / 2 <= stall_s:
        raise ValueError("the budget is too short for the recovery to see requests that hang")
    recovery = Step(RECOVERY, start_rps, recovery_s)
    if start_rps * recovery_s < 2:  # its second half, which is judged, must send something
        raise ValueError("the start rate is too low for the recovery to send anything to judge")
    climb_s = budget_s - recovery_s - step_seconds - SLACK_S
    if shape == "ramp":
        wanted = 1 if start_rps == max_rps else 2  # the fewest levels that make this ramp
        count = min(1 if wanted == 1 else MAX_LEVELS, int(climb_s // step_seconds))
        if count < wanted:
            raise ValueError("the budget is too short for its steps, a confirmation and a recovery")
        rise = (max_rps - start_rps) / (count - 1) if count > 1 else 0.0
        levels = tuple(
            Step(RAMP, round(start_rps + rise * n, 2), step_seconds) for n in range(count)
        )
    elif shape == "step":
        hold = hold_seconds or step_seconds
        if step_seconds + hold > climb_s:
            raise ValueError("the budget is too short for the two levels of this step profile")
        levels = (Step(RAMP, start_rps, step_seconds), Step(RAMP, max_rps, hold))
    else:
        raise ValueError(f"unknown profile shape: {shape!r}")
    return Plan(levels, step_seconds, recovery)


def _soak(rps: float, window_s: float, budget_s: float, stall_s: float) -> Plan:
    if window_s <= stall_s:
        raise ValueError(f"a level must last longer than {stall_s:g}s, the wait for an answer")
    count = int((budget_s - SLACK_S) // window_s)
    if count < MIN_WINDOWS:
        raise ValueError(
            f"a soak needs at least {MIN_WINDOWS} windows of --step-seconds inside its budget"
        )
    if rps * window_s < 2:
        raise ValueError("the rate is too low for a window to send anything to judge")
    return Plan(tuple(Step(SOAK, rps, window_s) for _ in range(count)), 0, None)


def _restart(rps: float, window_s: float, down_s: float, budget_s: float, stall_s: float) -> Plan:
    if window_s <= stall_s:
        raise ValueError(f"a level must last longer than {stall_s:g}s, the wait for an answer")
    if down_s < 1:
        raise ValueError("the container must stay down for at least a second")
    if rps * min(window_s, down_s) < 2:
        raise ValueError("the rate is too low for a window to send anything to judge")
    count = int((budget_s - SLACK_S - window_s - down_s) // window_s)
    if count < MIN_AFTER:
        raise ValueError(
            f"the budget is too short for a window before the kill, the time down and "
            f"{MIN_AFTER} windows of --step-seconds after the restart"
        )
    after = tuple(Step(AFTER, rps, window_s) for _ in range(count))
    return Plan((Step(BEFORE, rps, window_s), Step(DOWN, rps, down_s), *after), 0, None)


def least_step_budget(step_seconds: float) -> float:
    """The smallest budget a `step` profile with no hold fits, the waits for hung requests
    aside."""
    climb_s = 3 * step_seconds + SLACK_S  # two levels and a confirmation
    return min(climb_s / (1 - RECOVERY_SHARE), climb_s + DEFAULT_RECOVERY_S)


class Controller:
    """Hands out the steps of a plan, one at a time, given how the last one went."""

    def __init__(self, plan: Plan) -> None:
        self._plan = plan
        self._level = 0
        self._last: Step | None = None
        self._confirmed_once = False
        self._broken_in_a_row = 0
        self.stopped_because = "completed"

    def next(
        self,
        *,
        broke: bool = False,
        outage: bool = False,
        limited: bool = False,
        drifted: bool = False,
    ) -> Step | None:
        """The step to run now, or None when the run is over. `broke`, `outage` and `limited` (the
        generator could not offer the rate) describe the step handed out before; `drifted` says
        the run so far shows drift beyond doubt."""
        last = self._last
        if last is None:
            return self._give(self._plan.levels[0])
        if last.phase == SOAK:
            return self._next_window(broke, outage, limited, drifted)
        if last.phase in (BEFORE, DOWN, AFTER):
            return self._next_of_restart(last.phase, broke or outage, limited)
        if last.phase == RECOVERY:
            return None
        if outage:  # nothing to confirm: only whether it comes back
            self.stopped_because = "outage"
            return self._recover()
        if broke and last.phase == RAMP and not self._confirmed_once:
            self._confirmed_once = True
            return self._give(Step(CONFIRM, last.rps, self._plan.confirm_seconds))
        if broke:
            self.stopped_because = "breakpoint_found"
            return self._recover()
        if limited:  # a higher rate cannot be offered either
            self.stopped_because = GENERATOR_LIMIT
            return self._recover()
        self._level += 1
        if self._level < len(self._plan.levels):
            return self._give(self._plan.levels[self._level])
        return self._recover()

    def _next_window(self, broke: bool, outage: bool, limited: bool, drifted: bool) -> Step | None:
        self._broken_in_a_row = self._broken_in_a_row + 1 if broke else 0
        reasons = (
            (outage, "outage"),
            (self._broken_in_a_row >= BROKEN_WINDOWS, "breakpoint_found"),
            (limited, GENERATOR_LIMIT),
            (drifted, "drift_confirmed"),
        )
        return self._following(reasons)

    def _next_of_restart(self, phase: str, bad: bool, limited: bool) -> Step | None:
        """What was seen while the container was down decides nothing. A run whose windows after
        the restart are all bad ends as `completed`: it never came back."""
        reasons = (
            (phase == BEFORE and bad, UNHEALTHY),
            (phase != DOWN and limited and not bad, GENERATOR_LIMIT),
            (phase == AFTER and not bad, RECOVERED),
        )
        return self._following(reasons)

    def _following(self, reasons: tuple[tuple[bool, str], ...]) -> Step | None:
        """The next window, unless one of `reasons` to stop is met or none is left."""
        for met, why in reasons:
            if met:
                self.stopped_because = why
                return None
        self._level += 1
        if self._level < len(self._plan.levels):
            return self._give(self._plan.levels[self._level])
        return None

    def _recover(self) -> Step:
        assert self._plan.recovery is not None  # a soak and a restart do not come here
        return self._give(self._plan.recovery)

    def _give(self, step: Step) -> Step:
        self._last = step
        return step
