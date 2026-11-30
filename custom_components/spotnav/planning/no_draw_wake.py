"""A planned window the car drew nothing in, on a level read before it: ask the car for a reading, with a wake.

A car already full by its own charge limit takes nothing in the plan's windows, and its charge never starts, so it
never ends: the wake at a charge's end (`vehicles/vehicle_refresh.py`) never comes, and a sleeping car's cloud copy
of its level stays where it was read (a Kia plugged in at 73 % read 73 % all night, full, and the plan kept buying
windows it could not use). This is the rule that asks for the car's level then, from the plan watch's look
(`plan_watch.PlanWatch`, once a minute while a window is open):

* the look judged the window open past its first `START_GRACE_S` with the charger not charging (`not_charging`), or
  judged the window at its end behind its plan (`window_end_replan`);
* the window delivered nothing (at most `NO_DRAW_KWH` by the count), and SpotNav held none of it back (load
  balancing, a phase switch, a lower current, the import target);
* the charger says a car is plugged in, and it is not charging;
* the car's level was read before the window opened (or no reading time is known).

The occasion is the plug-in (`no_draw:<plugged in at>`), never the window: a night of several windows asks once.
The caller asks once per occasion; the wake's own limits still hold (`vehicles/vehicle_wake.py`: turned on, a known
integration, one at a time, an occasion never woken twice, 30 minutes between wakes), and a reading that is fresh
after the cheap re-read wakes nothing.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final

from .plan_watch import BehindCheck, DECISION_END_REPLAN, DECISION_NOT_CHARGING, START_GRACE_S

#: What a window may have delivered (kWh) and still count as nothing drawn: a register's rounding.
NO_DRAW_KWH: Final = 0.05
#: The occasion's prefix, as the wake's diagnostics show it.
OCCASION_PREFIX: Final = "no_draw"


def no_draw_occasion(
    check: BehindCheck | None,
    now: datetime,
    *,
    connected: bool | None,
    charging: bool,
    plugged_in_at: datetime | None,
    level_read_at: datetime | None,
) -> str | None:
    """The occasion to ask the car for its level for, or `None`. `check` is the plan watch's look made at `now`,
    `level_read_at` when the car last reported the level the plan counts on (`None`: no time known)."""
    if check is None or check.at != now or check.held is not None:
        return None
    if check.decision == DECISION_NOT_CHARGING:
        if (now - check.window_start).total_seconds() < START_GRACE_S:
            return None
    elif check.decision != DECISION_END_REPLAN:
        return None
    if check.delivered_kwh is None or check.delivered_kwh > NO_DRAW_KWH:
        return None
    if connected is not True or charging:
        return None
    if level_read_at is not None and level_read_at >= check.window_start:
        return None
    return f"{OCCASION_PREFIX}:{'' if plugged_in_at is None else plugged_in_at.isoformat()}"
