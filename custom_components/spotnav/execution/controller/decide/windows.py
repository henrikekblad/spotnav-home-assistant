"""The plan's windows as time (the shell: `execution/controller/windows.py`): the window open now, the next one, where
a re-arm stands among them, the timers it arms, and what the last window's end does with the charge."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

Window = tuple[datetime, datetime]


def window_open(windows: Sequence[Window], now: datetime) -> bool:
    """Whether a window covers `now` (its start inclusive, its end exclusive)."""
    return any(start <= now < end for start, end in windows)


def open_window_start(windows: Sequence[Window], now: datetime) -> datetime | None:
    """The start of the window open now, or `None`."""
    return next((start for start, end in windows if start <= now < end), None)


def open_window_end(windows: Sequence[Window], now: datetime) -> datetime | None:
    """The end of the window open now, or `None`."""
    return next((end for start, end in windows if start <= now < end), None)


def next_window_start(windows: Sequence[Window], now: datetime) -> datetime | None:
    """The start of the next window while `now` is outside every window, else `None` (one open now, or all past)."""
    if window_open(windows, now):
        return None
    return min((start for start, _ in windows if start > now), default=None)


RearmPhase = Literal["past_last", "open", "between"]


def rearm_phase(windows: Sequence[Window], now: datetime) -> RearmPhase:
    """Where a re-arm stands: every window past (`past_last`, the last one's end reached), one open now, or between
    windows (before the first among them). `windows` is never empty (a plan has at least one)."""
    if now >= windows[-1][1]:
        return "past_last"
    return "open" if window_open(windows, now) else "between"


TimerKind = Literal["start", "end", "final_end"]


def window_timers(windows: Sequence[Window], now: datetime) -> list[tuple[TimerKind, datetime]]:
    """The timers a re-arm arms, in order: each window's start still ahead, and each end still ahead (the last
    window's is the final end, which ends the plan)."""
    timers: list[tuple[TimerKind, datetime]] = []
    last = len(windows) - 1
    for index, (start, end) in enumerate(windows):
        if start > now:
            timers.append(("start", start))
        if end > now:
            timers.append(("final_end" if index == last else "end", end))
    return timers


FinalEndAction = Literal["spare", "top_off", "stop"]


@dataclass(frozen=True, slots=True)
class FinalWindowEnd:
    """What the last window's end does: leave a charge that is not the plan's running (`spare`), let the car finish
    in a top-off (`top_off`), or stop the plan's charge; `plan_done`: the plan is told done first."""

    action: FinalEndAction
    plan_done: bool = False


def final_window_end(
    *, spared: bool, top_off_wanted: bool, plan: bool, control_on: bool, car_ended_waits: bool
) -> FinalWindowEnd:
    """The last window's end: not the plan's charge (a person's, a Charge-now start's, the sun's) goes on and the plan
    ends; a car still drawing on a charge to its own limit finishes it; else the plan's charge is stopped, told done
    while it still runs (not when the car ended it short of the target: that end was told then)."""
    if spared:
        return FinalWindowEnd("spare")
    if top_off_wanted:
        return FinalWindowEnd("top_off")
    return FinalWindowEnd("stop", plan_done=plan and control_on and not car_ended_waits)
