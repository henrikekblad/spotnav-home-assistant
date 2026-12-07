"""The top-off's decisions (the shell: `execution/controller/topping_off.py`; the rules of the car drawing and the
deadline: `execution/top_off.py`): whether the last window's end calls for one, what the core's verdict on it leaves, a
stored one going on after a restart, one look at a running one, whether its end still holds under the lock, and the
completion it is told with."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from ... import top_off
from ..const import TOP_OFF_DEADLINE, TOP_OFF_FULL, TOP_OFF_OFF, TOP_OFF_UNPLUGGED


@dataclass(frozen=True, slots=True)
class TopOffFacts:
    """What the top-off reads of the charge now: the charge control on, load balancing pausing it, something else
    owning the charger (a pause, solar), the charge not the plan's (`window_end_spared`), the car connected (`None`:
    nothing says) and drawing current (`None`: nothing can tell), and whether a car drawing nothing has done so for
    `top_off.IDLE_S` in a row (`idle_long_enough`)."""

    control_on: bool
    balancing_paused: bool
    hold_blocked: bool
    spared: bool
    connected: bool | None
    drawing: bool | None
    idle_long_enough: bool = True


def top_off_wanted(
    facts: TopOffFacts,
    *,
    to_vehicle_limit: bool,
    last_window_end: datetime | None,
    departure: datetime | None,
    now: datetime,
) -> datetime | None:
    """The deadline of the top-off the plan's last window ending calls for, else `None`: only for a plan that charges
    to the car's own limit, with its charge still on and the plan's, nothing else owning the charger, load balancing
    not pausing it, a car not known gone and still drawing by what the charger measures (a control merely on is no
    evidence), or drawing nothing for less than `top_off.IDLE_S` in a row: a pause that short is no full car, and the
    top-off watches it, ending as full once it has lasted that long. Never past the departure: a deadline already
    reached is none."""
    if not to_vehicle_limit or last_window_end is None:
        return None
    if not facts.control_on or facts.balancing_paused or facts.hold_blocked:
        return None
    if facts.spared:
        return None
    if facts.connected is False or facts.drawing is None:
        return None
    if facts.drawing is False and facts.idle_long_enough:
        return None
    until = top_off.deadline(last_window_end, departure)
    if until <= now:
        return None
    return until


BeginAction = Literal["top_off", "spare", "stop"]


@dataclass(frozen=True, slots=True)
class TopOffBegin:
    """What the last window's end does once the core decided (`stop`: its verdict is the last window's stop): a
    top-off, a charge that is not the plan's left running with the plan ended (`spare`), or the stop; `plan_done`: the
    plan is told done first."""

    action: BeginAction
    plan_done: bool = False


def begin_top_off(*, wanted: bool, stop: bool, control_on: bool, car_ended_waits: bool) -> TopOffBegin:
    """The core's verdict on the last window's end (`stop`) over the top-off wanted: a stop wins; no top-off ends the
    plan, told done while its charge still runs (not when the car ended it short of the target)."""
    if wanted and not stop:
        return TopOffBegin("top_off")
    plan_done = control_on and not car_ended_waits
    return TopOffBegin("stop" if stop else "spare", plan_done=plan_done)


ResumeTopOff = Literal["none", "clear", "resume"]


def resume_top_off(*, until: datetime | None, plan: bool, now: datetime, hold_blocked: bool) -> ResumeTopOff:
    """At a re-arm with every window past: a stored top-off whose deadline is still ahead goes on; one that is over
    (or whose plan is gone, or that something else owns) is forgotten; none stored, nothing."""
    if until is None:
        return "none"
    if not plan or now >= until or hold_blocked:
        return "clear"
    return "resume"


@dataclass(frozen=True, slots=True)
class TopOffTick:
    """One look at a running top-off: the end it calls for (`end`, a `TOP_OFF_*` reason) or none, and since when the
    car draws nothing (`idle_since`, as the look leaves it)."""

    end: str | None
    idle_since: datetime | None


def top_off_tick(
    *,
    now: datetime,
    until: datetime,
    connected: bool | None,
    balancing_paused: bool,
    control_observation: bool | None,
    drawing: bool | None,
    idle_since: datetime | None,
    idle_s: float,
) -> TopOffTick:
    """Past its deadline, the car gone, the charge off by other means, or the car drawing nothing for `idle_s` in a row
    ends it. A charge load balancing paused is not the car's choice, and a car whose drawing cannot be read is not
    counted idle."""
    if now >= until:
        return TopOffTick(TOP_OFF_DEADLINE, idle_since)
    if connected is False:
        return TopOffTick(TOP_OFF_UNPLUGGED, idle_since)
    if balancing_paused:
        return TopOffTick(None, None)
    if control_observation is False:
        return TopOffTick(TOP_OFF_OFF, idle_since)
    if drawing is not False:
        return TopOffTick(None, None)
    if idle_since is None:
        return TopOffTick(None, now)
    if (now - idle_since).total_seconds() >= idle_s:
        return TopOffTick(TOP_OFF_FULL, idle_since)
    return TopOffTick(None, idle_since)


def top_off_end_holds(
    reason: str,
    *,
    now: datetime,
    until: datetime,
    connected: bool | None,
    control_observation: bool | None,
    balancing_paused: bool,
    idle_since: datetime | None,
    drawing: bool | None,
    idle_s: float,
) -> bool:
    """Whether a top-off's end still holds under the lock, for its `reason`: the deadline reached, the car gone, the
    charge off (not load balancing's pause), or the car idle for `idle_s` and drawing nothing still."""
    if reason == TOP_OFF_DEADLINE:
        return now >= until
    if reason == TOP_OFF_UNPLUGGED:
        return connected is False
    if reason == TOP_OFF_OFF:
        return control_observation is False and not balancing_paused
    return (
        not balancing_paused
        and idle_since is not None
        and (now - idle_since).total_seconds() >= idle_s
        and drawing is False
    )


def top_off_completion(reason: str, *, control_on: bool) -> str | None:
    """The completion a top-off's end is told with: the car stopping by itself is the car full; the deadline is the
    plan's ordinary end while the charge is on; the car gone or the charge already off tells nothing."""
    if reason == TOP_OFF_FULL:
        return "vehicle_full"
    if reason == TOP_OFF_DEADLINE and control_on:
        return "plan_done"
    return None
