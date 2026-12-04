"""The import target's decisions in the site controller, as pure functions: the most it leaves a charger now and what a
resume or a probe may give it, the level a plan counts on in an hour and the power it plans with, the house's typical
load, what the hour's mark shows, and when a set-aside or a "Later departure" ends (`target.py` and
`target_release.py`, the mixins, read the shares, the chargers and the plans and call these). The hold itself is
`site/import_target_hold.py`'s."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime
from typing import Final

from .reasons import (
    RELEASE_END_CHARGE_ENDED,
    RELEASE_END_DEPARTURE_CHANGED,
    RELEASE_END_DEPARTURE_PASSED,
    RELEASE_END_NOON,
    RELEASE_END_UNPLUGGED,
)

#: A share's actions (`site/import_target.py`'s `ACTION_*`, the same strings; `tests/test_site_decide_target.py`
#: holds them equal).
ACTION_HELD: Final = "held"
ACTION_PAUSED: Final = "paused"
ACTION_UNHELD: Final = "unheld"

_HOUR_S: Final = 3600.0


def target_ceiling_a(action: str | None, room_a: float | None, raise_lock_a: float | None) -> float | None:
    """The most the import target leaves a charger now: `None` where it holds nothing back (no share, or unheld),
    `0.0` while it pauses it, else the share's room, no more than the hour's end keeps it at (`raise_lock_a`)."""
    if action is None or action == ACTION_UNHELD:
        return None
    if action == ACTION_PAUSED:
        return 0.0
    if raise_lock_a is None or room_a is None:
        return room_a
    return min(room_a, raise_lock_a)


def target_start_cap(action: str | None, cap_a: float | None, raise_lock_a: float | None) -> float | None:
    """The most a resume or a probe may give a charger for the import target: `None` without a share, `0.0` while it
    pauses it, the held share's cap, and no more than a positive raise lock (an unheld share's lock is not read)."""
    if action is None:
        return None
    if action == ACTION_PAUSED:
        return 0.0
    cap = cap_a if action == ACTION_HELD else None
    locked = None if action == ACTION_UNHELD else raise_lock_a
    if locked is not None and locked > 0:
        cap = locked if cap is None else min(cap, locked)
    return cap


def plan_hold_kw(target_kw: float | None, level_kw: float | None) -> float | None:
    """The level a plan counts on the hold keeping an hour under: the import target, no more than the power level
    where it holds in that hour (`level_kw`, `None` where it does not); the level alone without a target."""
    if target_kw is None:
        return level_kw
    return target_kw if level_kw is None else min(target_kw, level_kw)


def planned_kw(held_kw: float, minimum_kw: float, house_kw: float) -> float:
    """The power a plan counts on under the target: the held level less the house's load, never below the charger's
    minimum (all the hold ever gives a charge it runs)."""
    return max(minimum_kw, held_kw - house_kw)


def typical_house_kw(
    hour_kws: Iterable[float], *, hours_kept: int, running_wh: float | None, running_covered_s: float
) -> float | None:
    """The house's mean load (kW) over its last `hours_kept` measured hours and the running hour so far, each by the
    time it was measured (the running hour's `running_wh` over `running_covered_s`); `None` before any is."""
    recent = list(hour_kws)[-hours_kept:]
    energy_kwh, span_h = sum(recent), float(len(recent))
    if running_wh is not None and running_covered_s > 0:
        energy_kwh += running_wh / 1000.0
        span_h += running_covered_s / _HOUR_S
    return None if span_h <= 0 else energy_kwh / span_h


def target_mark(*, held: bool, paused_hours: Iterable[datetime], hour_start: datetime) -> tuple[bool, bool] | None:
    """`(held, paused)` for the hour's mark: whether the target held a charger's current down and whether it paused one
    this hour (`paused_hours`, each charger's paused hour); `None` while it does neither."""
    paused = any(hour == hour_start for hour in paused_hours)
    if not (held or paused):
        return None
    return held, paused


def release_end(
    *,
    unplugged: bool,
    unplug_since: datetime | None,
    car_ended_at: object,
    unplug_latest: datetime | None,
    departure_at: datetime | None,
    plan_departure_is_this: bool,
    now: datetime,
) -> str | None:
    """Why a set-aside has ended, else `None`. Any ends at the unplug. One until the unplug (given at `unplug_since`)
    ends once the car ended the charge by itself after it was given, or at `unplug_latest` (the next local noon).
    One until a departure ends once it passed (or cannot be read) or the plan is for another departure."""
    if unplugged:
        return RELEASE_END_UNPLUGGED
    if unplug_since is not None:
        if isinstance(car_ended_at, datetime) and car_ended_at > unplug_since:
            return RELEASE_END_CHARGE_ENDED
        return RELEASE_END_NOON if unplug_latest is not None and now >= unplug_latest else None
    if departure_at is None or departure_at <= now:
        return RELEASE_END_DEPARTURE_PASSED
    if not plan_departure_is_this:
        return RELEASE_END_DEPARTURE_CHANGED
    return None


def later_end(
    *, unplugged: bool, moved: datetime, to: datetime, plan_departure: datetime | None, now: datetime
) -> str | None:
    """Why a "Later departure" has ended, else `None`: the car unplugged, the later departure passed, or the plan is for
    neither the departure moved nor the later one."""
    if unplugged:
        return RELEASE_END_UNPLUGGED
    if to <= now:
        return RELEASE_END_DEPARTURE_PASSED
    if plan_departure is None or plan_departure not in (moved, to):
        return RELEASE_END_DEPARTURE_CHANGED
    return None
