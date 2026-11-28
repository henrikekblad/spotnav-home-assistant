"""The plan's windows and the top-off as pure decisions (`execution/controller/decide/windows.py`, `topping_off.py`),
table by table: the window open now and the next one, a re-arm's place and its timers, the last window's end, and the
top-off from the end that calls for it to the completion it is told with."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.spotnav.execution.controller.const import (
    TOP_OFF_DEADLINE,
    TOP_OFF_FULL,
    TOP_OFF_OFF,
    TOP_OFF_UNPLUGGED,
)
from custom_components.spotnav.execution.controller.decide import topping_off
from custom_components.spotnav.execution.controller.decide import windows as decide

T0 = datetime(2026, 11, 20, 9, 0, tzinfo=UTC)
H = timedelta(hours=1)
#: Two windows: 10-11 and 13-14.
WINDOWS = [(T0 + H, T0 + 2 * H), (T0 + 4 * H, T0 + 5 * H)]


@pytest.mark.parametrize(
    ("now", "open_", "start", "end", "next_", "phase"),
    [
        (T0, False, None, None, T0 + H, "between"),
        (T0 + H, True, T0 + H, T0 + 2 * H, None, "open"),
        (T0 + 2 * H, False, None, None, T0 + 4 * H, "between"),
        (T0 + 4.5 * H, True, T0 + 4 * H, T0 + 5 * H, None, "open"),
        (T0 + 5 * H, False, None, None, None, "past_last"),
        (T0 + 9 * H, False, None, None, None, "past_last"),
    ],
)
def test_the_windows_at_an_instant(
    now: datetime,
    open_: bool,
    start: datetime | None,
    end: datetime | None,
    next_: datetime | None,
    phase: str,
) -> None:
    assert decide.window_open(WINDOWS, now) is open_
    assert decide.open_window_start(WINDOWS, now) == start
    assert decide.open_window_end(WINDOWS, now) == end
    assert decide.next_window_start(WINDOWS, now) == next_
    assert decide.rearm_phase(WINDOWS, now) == phase


@pytest.mark.parametrize(
    ("now", "timers"),
    [
        (
            T0,
            [("start", T0 + H), ("end", T0 + 2 * H), ("start", T0 + 4 * H), ("final_end", T0 + 5 * H)],
        ),
        (T0 + 1.5 * H, [("end", T0 + 2 * H), ("start", T0 + 4 * H), ("final_end", T0 + 5 * H)]),
        # A start exactly now is open already: only its end is armed.
        (T0 + 4 * H, [("final_end", T0 + 5 * H)]),
        (T0 + 5 * H, []),
    ],
)
def test_window_timers(now: datetime, timers: list[tuple[str, datetime]]) -> None:
    assert decide.window_timers(WINDOWS, now) == timers


def test_a_single_windows_end_is_the_final_end() -> None:
    assert decide.window_timers([(T0 + H, T0 + 2 * H)], T0) == [("start", T0 + H), ("final_end", T0 + 2 * H)]


@pytest.mark.parametrize(
    ("spared", "top_off", "plan", "on", "waits", "expected"),
    [
        (True, True, True, True, False, decide.FinalWindowEnd("spare")),
        (False, True, True, True, False, decide.FinalWindowEnd("top_off")),
        (False, False, True, True, False, decide.FinalWindowEnd("stop", plan_done=True)),
        (False, False, True, False, False, decide.FinalWindowEnd("stop")),
        (False, False, True, True, True, decide.FinalWindowEnd("stop")),
        (False, False, False, True, False, decide.FinalWindowEnd("stop")),
    ],
)
def test_final_window_end(
    spared: bool, top_off: bool, plan: bool, on: bool, waits: bool, expected: decide.FinalWindowEnd
) -> None:
    assert (
        decide.final_window_end(
            spared=spared, top_off_wanted=top_off, plan=plan, control_on=on, car_ended_waits=waits
        )
        == expected
    )


FACTS = topping_off.TopOffFacts(
    control_on=True, balancing_paused=False, hold_blocked=False, spared=False, connected=True, drawing=True
)
END = T0 + 2 * H


@pytest.mark.parametrize(
    ("facts", "to_limit", "end", "departure", "now", "until"),
    [
        (FACTS, True, END, None, END, END + timedelta(hours=4)),
        # Never past the departure; a deadline already reached is none.
        (FACTS, True, END, END + H, END, END + H),
        (FACTS, True, END, END, END, None),
        (FACTS, False, END, None, END, None),
        (FACTS, True, None, None, END, None),
        (replace(FACTS, control_on=False), True, END, None, END, None),
        (replace(FACTS, balancing_paused=True), True, END, None, END, None),
        (replace(FACTS, hold_blocked=True), True, END, None, END, None),
        (replace(FACTS, spared=True), True, END, None, END, None),
        (replace(FACTS, connected=False), True, END, None, END, None),
        (replace(FACTS, connected=None), True, END, None, END, END + timedelta(hours=4)),
        # A control merely on is no evidence: the car must be seen drawing.
        (replace(FACTS, drawing=None), True, END, None, END, None),
        (replace(FACTS, drawing=False), True, END, None, END, None),
    ],
)
def test_top_off_wanted(
    facts: topping_off.TopOffFacts,
    to_limit: bool,
    end: datetime | None,
    departure: datetime | None,
    now: datetime,
    until: datetime | None,
) -> None:
    got = topping_off.top_off_wanted(
        facts, to_vehicle_limit=to_limit, last_window_end=end, departure=departure, now=now
    )
    if until is None:
        assert got is None
    else:
        assert got is not None and got <= until


@pytest.mark.parametrize(
    ("wanted", "stop", "on", "waits", "expected"),
    [
        (True, False, True, False, topping_off.TopOffBegin("top_off")),
        (True, True, True, False, topping_off.TopOffBegin("stop", plan_done=True)),
        (False, True, False, False, topping_off.TopOffBegin("stop")),
        (False, False, True, False, topping_off.TopOffBegin("spare", plan_done=True)),
        (False, False, True, True, topping_off.TopOffBegin("spare")),
    ],
)
def test_begin_top_off(wanted: bool, stop: bool, on: bool, waits: bool, expected: topping_off.TopOffBegin) -> None:
    assert topping_off.begin_top_off(wanted=wanted, stop=stop, control_on=on, car_ended_waits=waits) == expected


@pytest.mark.parametrize(
    ("until", "plan", "blocked", "resume"),
    [
        (None, True, False, "none"),
        (T0 + H, True, False, "resume"),
        (T0 + H, False, False, "clear"),
        (T0, True, False, "clear"),
        (T0 + H, True, True, "clear"),
    ],
)
def test_resume_top_off(until: datetime | None, plan: bool, blocked: bool, resume: str) -> None:
    assert topping_off.resume_top_off(until=until, plan=plan, now=T0, hold_blocked=blocked) == resume


IDLE = 600.0


@pytest.mark.parametrize(
    ("now", "connected", "paused", "observed", "drawing", "since", "expected"),
    [
        (T0 + H, True, False, True, True, T0, topping_off.TopOffTick(TOP_OFF_DEADLINE, T0)),
        (T0, False, False, True, True, T0, topping_off.TopOffTick(TOP_OFF_UNPLUGGED, T0)),
        (T0, True, True, False, False, T0, topping_off.TopOffTick(None, None)),
        (T0, True, False, False, False, T0, topping_off.TopOffTick(TOP_OFF_OFF, T0)),
        (T0, True, False, True, True, T0, topping_off.TopOffTick(None, None)),
        # A car whose drawing cannot be read is not counted idle.
        (T0, None, False, None, None, T0, topping_off.TopOffTick(None, None)),
        (T0, True, False, True, False, None, topping_off.TopOffTick(None, T0)),
        (T0, True, False, True, False, T0 - timedelta(seconds=599), topping_off.TopOffTick(None, T0 - timedelta(seconds=599))),
        (T0, True, False, True, False, T0 - timedelta(seconds=600), topping_off.TopOffTick(TOP_OFF_FULL, T0 - timedelta(seconds=600))),
    ],
)
def test_top_off_tick(
    now: datetime,
    connected: bool | None,
    paused: bool,
    observed: bool | None,
    drawing: bool | None,
    since: datetime | None,
    expected: topping_off.TopOffTick,
) -> None:
    tick = topping_off.top_off_tick(
        now=now,
        until=T0 + H,
        connected=connected,
        balancing_paused=paused,
        control_observation=observed,
        drawing=drawing,
        idle_since=since,
        idle_s=IDLE,
    )
    assert tick == expected


@pytest.mark.parametrize(
    ("reason", "now", "connected", "observed", "paused", "since", "drawing", "holds"),
    [
        (TOP_OFF_DEADLINE, T0 + H, True, True, False, None, True, True),
        (TOP_OFF_DEADLINE, T0, True, True, False, None, True, False),
        (TOP_OFF_UNPLUGGED, T0, False, True, False, None, True, True),
        (TOP_OFF_UNPLUGGED, T0, None, True, False, None, True, False),
        (TOP_OFF_OFF, T0, True, False, False, None, True, True),
        (TOP_OFF_OFF, T0, True, False, True, None, True, False),
        (TOP_OFF_FULL, T0, True, True, False, T0 - timedelta(seconds=600), False, True),
        (TOP_OFF_FULL, T0, True, True, False, T0 - timedelta(seconds=600), None, False),
        (TOP_OFF_FULL, T0, True, True, True, T0 - timedelta(seconds=600), False, False),
        (TOP_OFF_FULL, T0, True, True, False, T0 - timedelta(seconds=10), False, False),
        (TOP_OFF_FULL, T0, True, True, False, None, False, False),
    ],
)
def test_top_off_end_holds(
    reason: str,
    now: datetime,
    connected: bool | None,
    observed: bool | None,
    paused: bool,
    since: datetime | None,
    drawing: bool | None,
    holds: bool,
) -> None:
    assert (
        topping_off.top_off_end_holds(
            reason,
            now=now,
            until=T0 + H,
            connected=connected,
            control_observation=observed,
            balancing_paused=paused,
            idle_since=since,
            drawing=drawing,
            idle_s=IDLE,
        )
        is holds
    )


@pytest.mark.parametrize(
    ("reason", "on", "completion"),
    [
        (TOP_OFF_FULL, False, "vehicle_full"),
        (TOP_OFF_DEADLINE, True, "plan_done"),
        (TOP_OFF_DEADLINE, False, None),
        (TOP_OFF_UNPLUGGED, True, None),
        (TOP_OFF_OFF, True, None),
    ],
)
def test_top_off_completion(reason: str, on: bool, completion: str | None) -> None:
    assert topping_off.top_off_completion(reason, control_on=on) == completion
