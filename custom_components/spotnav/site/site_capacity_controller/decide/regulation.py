"""The regulator's inputs and the lost measurement, as pure functions: a charger's floor and minimum, what it asks for,
its tightest margin, a still phase's kept proposal, what load balancing holds it to and why, and whether a charger in a
lost measurement's spell draws above its minimum (`regulation.py` and `measurement_lost.py`, the mixins, read the
chargers and the settings and call these)."""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from ....const import DEFAULT_MIN_CURRENT_A
from ...site_capacity import PhaseName, PhaseValue


def _number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def charger_floor_a(running_floor: object, start_floor: object) -> float:
    """A charger's own floor: its running minimum where it reports one (`running_min_current_a`), else its start floor
    (`min_current_a`), each taken only below the 6 A of an AC charger and above nothing; else 6 A. A running minimum
    outside that range is no floor of its own and leaves the start floor below 6 A as it is."""
    for floor in (running_floor, start_floor):
        if _number(floor) and 0.0 < floor < DEFAULT_MIN_CURRENT_A:  # type: ignore[operator]
            return float(floor)  # type: ignore[arg-type]
    return DEFAULT_MIN_CURRENT_A


def minimum_setpoint(minimum_a: float, floor_a: float) -> int | float:
    """A charger's minimum in whole amps, never below the floor below which a write is a pause; a DC charger's floor
    (below 6 A) as it is, not a whole ampere."""
    if floor_a < DEFAULT_MIN_CURRENT_A:
        return floor_a if minimum_a <= floor_a + 1e-9 else math.ceil(minimum_a - 1e-9)
    return max(math.ceil(minimum_a - 1e-9), int(DEFAULT_MIN_CURRENT_A))


def requested_current_a(*, loaded: bool, charging: bool, start_pending: bool, balancing_a: float | None) -> float | None:
    """How much a charger asks to draw: nothing while it is not loaded, or off with no start of ours on its way; else
    its balancing current (`None` only where the charger cannot say)."""
    if not loaded or (not charging and not start_pending):
        return 0.0
    return None if balancing_a is None else float(balancing_a)


def tightest_margin_a(phases: Iterable[PhaseName], margins_a: Mapping[PhaseName, float | None]) -> float | None:
    """The least remaining margin over a charger's phases, `None` where none is known (the damper then holds)."""
    usable = [value for value in (margins_a.get(phase) for phase in phases) if value is not None]
    return min(usable) if usable else None


def held_still_proposal(*, written_a: object, min_current_a: float, proposed: float | None) -> float | None:
    """A raise refused on a still phase keeps what the charger was last written (`written_a`) where that is at or
    above its minimum and not below the proposal; else the proposal where it is at or above the minimum; else no
    proposal at all (nothing written, nothing paused)."""
    if _number(written_a) and written_a >= min_current_a and (proposed is None or written_a >= proposed):  # type: ignore[operator]
        return float(written_a)  # type: ignore[arg-type]
    if proposed is not None and proposed >= min_current_a:
        return proposed
    return None


@dataclass(frozen=True, slots=True)
class TargetHold:
    """What the import target held a charger to this hour, for `limit_cause`: whether the target lowered it, and the
    cap of a held share (`None`: not held, or no cap)."""

    lowered: bool
    held_cap_a: float | None


def limit_cause(
    *,
    assigned_a: float | None,
    minimum_a: float,
    target: TargetHold,
    requested_a: float | None,
    margins_a: Sequence[float | None],
    battery_charging: bool,
    at_fuse_margin_a: float,
    causes: tuple[str, str, str],
) -> tuple[float | None, str | None]:
    """`(limit_a, cause)` while load balancing holds a governed charger below what it asked for (its measurement not
    lost), else `(None, None)`: the import target where its held share's cap holds what was written, else the fuse,
    from the battery sharing it or the house, while the tightest margin is within `at_fuse_margin_a`; a hold
    further from the fuse has no known cause. `causes` is `(import target, battery, house)`."""
    target_cause, battery_cause, house_cause = causes
    if (
        target.lowered
        and target.held_cap_a is not None
        and assigned_a is not None
        and minimum_a - 1e-9 <= assigned_a <= target.held_cap_a + 0.5
    ):
        return assigned_a, target_cause
    if assigned_a is None or requested_a is None or assigned_a >= requested_a - 0.5:
        return None, None
    usable = [margin for margin in margins_a if margin is not None]
    if not usable or min(usable) > at_fuse_margin_a:
        return assigned_a, None
    return assigned_a, battery_cause if battery_charging else house_cause


def battery_charging(battery: PhaseValue | None, charging_w: float) -> bool:
    """Whether the battery reads a charge of at least `charging_w` (any age, no problem)."""
    return battery is not None and battery.value is not None and battery.problem is None and battery.value >= charging_w


def lost_long_enough(since: float | None, now: float, grace_s: float) -> bool:
    """Whether a lost measurement noted at `since` has lasted its grace."""
    return since is not None and now - since >= grace_s


def unhealthy_since(*, unhealthy: bool, since: float | None, now: float) -> float | None:
    """Since when the site's measurement has been unhealthy, `None` once it is healthy."""
    if not unhealthy:
        return None
    return now if since is None else since


def lost_hold_notice(
    *, held: bool, warned_at: float | None, now: float, repeat_s: float
) -> Literal["none", "mark", "warn"]:
    """What a charger held at its minimum on a lost measurement is told on this pass: nothing while it is not held
    (`none`), the first warning's time noted (`mark`: the step to the minimum warned of it), or the warning repeated
    once `repeat_s` has passed since the last (`warn`), so a hold that lasts is noticed, at most that often."""
    if not held:
        return "none"
    if warned_at is None:
        return "mark"
    return "warn" if now - warned_at >= repeat_s else "none"


def above_minimum_by_state(
    *,
    charging: bool,
    start_pending: bool,
    paused_by_balancing: bool,
    stop_settling: bool,
    minimum_a: float,
    written_a: float | None,
) -> bool | None:
    """Whether a charger draws above its minimum by what the site knows of it: never one that is off, paused or whose
    stop settles; by what the site last gave it; `None` where it gave it nothing it knows of (its reading decides,
    `fresh_readings_above_minimum`)."""
    if not (charging or start_pending):
        return False
    if paused_by_balancing or stop_settling:
        return False
    if written_a is not None:
        return written_a > minimum_a
    return None


def fresh_readings_above_minimum(
    readings: Iterable[PhaseValue | None], *, max_age_s: float, minimum_a: float, above_a: float
) -> bool:
    """Whether a charger's own fresh readings show it drawing more than `above_a` over its minimum; with no fresh
    reading it is taken as above (a charge at an unknown current)."""
    values = [
        value.value
        for value in readings
        if value is not None
        and value.value is not None
        and value.problem is None
        and value.age_s is not None
        and value.age_s <= max_age_s
    ]
    if not values:
        return True
    return max(values) > minimum_a + above_a
