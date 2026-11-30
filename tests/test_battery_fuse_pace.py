"""How often a near fuse sends a hand-back's lost stop again: six times in the first minutes, then about once a minute
while the fuse stays near, up to the recipe's own writes a day, and for a slow (cloud) recipe the six only. Every write
goes to a fake plant; nothing reaches a device."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from custom_components.spotnav.battery.commands import HUAWEI_CONTROL, BrandControl
from custom_components.spotnav.battery.executor import DAILY_WRITE_CAP, Executor
from custom_components.spotnav.battery.ledger import READBACK_DEADLINE_S
from tests.battery_control_fakes import HUAWEI_STATES, T0, TICK, FakeBattery, events, run, written

STOP = ("forcible", "stop")
NEAR = {"headroom_a": 0.5}
#: The fast sends of one hand-back, and the pace after them (s).
FAST = 6
PACE_S = 60


def _looks(seconds: float) -> int:
    return int(seconds / TICK.total_seconds())


def _stop_never_taken(control: BrandControl = HUAWEI_CONTROL) -> tuple[Executor, FakeBattery, Any]:
    """A grid charge handed back by the plan under a near fuse; no stop is ever taken."""
    battery = FakeBattery(control, dict(HUAWEI_STATES))
    executor = Executor(control)
    now, _results = run(executor, battery, T0, 20, "grid_charge", 2.0)
    assert executor.state.phase == "active"
    battery.drops = {"forcible"}
    now, results = run(executor, battery, now, 1, None, **NEAR)
    assert written(results) == [STOP]
    return executor, battery, now


def _times(results: list[Any]) -> list[int]:
    return [int((index + 1) * TICK.total_seconds()) for index, result in enumerate(results) if result.ops]


def test_after_the_six_a_lost_stop_is_sent_again_about_once_a_minute_while_the_fuse_stays_near() -> None:
    executor, battery, now = _stop_never_taken()
    _now, results = run(executor, battery, now, _looks(1800.0), None, **NEAR)
    times = _times(results)
    assert times[:FAST] == [20 * count for count in range(1, FAST + 1)]
    later = times[FAST:]
    assert len(later) >= 25, f"{len(later)} more sends in half an hour"
    assert {b - a for a, b in zip([times[FAST - 1], *later], later)} == {PACE_S}
    assert len(events(results, "fuse_near")) == len(times)


def test_the_sends_for_the_fuse_end_at_the_days_writes_and_the_restores_own_retries_go_on() -> None:
    executor, battery, now = _stop_never_taken()
    _now, results = run(executor, battery, now, _looks(3 * 3600.0), None, **NEAR)
    assert len(events(results, "fuse_near")) == DAILY_WRITE_CAP
    times = _times(results)
    # After them the restore's own tries: its read-back time and then 30 s and more between two.
    after = times[DAILY_WRITE_CAP:]
    assert after and min(b - a for a, b in zip(times[DAILY_WRITE_CAP - 1:], after)) >= READBACK_DEADLINE_S + 30


def test_a_recipe_with_fewer_writes_a_day_is_sent_no_more_than_those() -> None:
    capped = replace(HUAWEI_CONTROL, write_caps={"setting": 24})
    executor, battery, now = _stop_never_taken(capped)
    _now, results = run(executor, battery, now, _looks(3600.0), None, **NEAR)
    assert len(events(results, "fuse_near")) == 24


def test_a_slow_recipe_is_sent_the_six_and_no_more() -> None:
    """A cloud (Tesla): each write is a command that may be billed or capped, and shows minutes late."""
    executor, battery, now = _stop_never_taken(replace(HUAWEI_CONTROL, slow=True))
    _now, results = run(executor, battery, now, _looks(3600.0), None, **NEAR)
    assert len(events(results, "fuse_near")) == FAST


def test_a_headroom_that_flaps_around_the_mark_never_sends_more_often() -> None:
    executor, battery, now = _stop_never_taken()
    results: list[Any] = []
    for index in range(_looks(1800.0)):
        now, more = run(executor, battery, now, 1, None, headroom_a=0.5 if index % 2 else 1.5)
        results += more
    near = len(events(results, "fuse_near"))
    assert FAST <= near <= FAST + 1800 // PACE_S


def test_sending_a_stop_again_does_not_move_its_read_back_time() -> None:
    """The first stop's read-back time runs out a minute after it, however often the stop was sent again meanwhile:
    a plant that shows a write a minute late is then told apart from one that took none."""
    executor, battery, now = _stop_never_taken()
    _now, results = run(executor, battery, now, _looks(READBACK_DEADLINE_S) + 1, None, **NEAR)
    assert len(written(results)) >= 2
    rows = [event for event in events(results, "not_taken") if event["reason"] == "forcible"]
    assert rows and rows[0]["why"] == "no_read_back"
    first = next(index for index, result in enumerate(results) if any(e["kind"] == "not_taken" for e in result.events))
    assert (first + 1) * TICK.total_seconds() == READBACK_DEADLINE_S
