"""A restore the plant never takes: once the writes of a role that were not taken reach the day's writes for a setting,
the role is tried once an hour only, for as long as it takes, and the control stays blocked with what to set by hand.
The fuse's own sends, a restart's hand-back and every restore that is taken are as before. Every write goes to a fake
plant; nothing reaches a device."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from typing import Any

import pytest

from custom_components.spotnav.battery.commands import DEYE_CONTROL, TESLA_CONTROL
from custom_components.spotnav.battery.executor import (
    BLOCKED_RESTORE_S,
    DAILY_WRITE_CAP,
    RESTORE_RETRY_S,
    ExecState,
    Executor,
    StepResult,
)
from custom_components.spotnav.battery.executor.const import RESTORE_PACED_S
from custom_components.spotnav.battery.ledger import Ledger
from tests import test_battery_deye_control as deye
from tests.battery_control_fakes import T0, TICK, FakeBattery, events, run, written
from tests.test_battery_executor import _held, _sigenergy
from tests.test_battery_goodwe_tesla import _tesla
from tests.test_battery_goodwe_tesla import run as tesla_run

LIMIT = "discharge_limit"
HOUR = int(3600 / TICK.total_seconds())
NEAR = {"headroom_a": 0.5}


def _count(results: list[StepResult], role: str = LIMIT) -> int:
    return Counter(name for name, _value in written(results))[role]


def _spent(fault: str = "raises") -> tuple[Executor, FakeBattery, datetime, list[StepResult]]:
    """A hold whose limit's restore is refused (or taken but never shown) until its misses reach the day's writes."""
    executor, battery = _sigenergy()
    now = _held(executor, battery)
    setattr(battery, fault, {LIMIT})
    results: list[StepResult] = []
    while executor.state.restore_misses.get(LIMIT, (0, now))[0] < DAILY_WRITE_CAP:
        now, more = run(executor, battery, now, 30, None)
        results += more
        assert len(results) < 24 * HOUR, "never reached"
    return executor, battery, now, results


@pytest.mark.parametrize("fault", ["raises", "drops"])
def test_a_restore_never_taken_is_tried_once_an_hour_after_the_days_writes(fault: str) -> None:
    executor, battery, now, results = _spent(fault)
    assert _count(results) == DAILY_WRITE_CAP, "up to there as before: rounds of six, a quarter of an hour apart"
    now, results = run(executor, battery, now, 12 * HOUR, None)
    hours = [index // HOUR for index, result in enumerate(results) if result.ops]
    assert 11 <= _count(results) <= 12 and len(set(hours)) == len(hours), "one write an hour, no rounds"
    # Still not handed back, and still said so with what to set by hand (`restore_failed`, the snapshot kept).
    assert executor.state.holds_snapshot and executor.state.restore_values[LIMIT] == 23.04
    assert executor.state.phase in ("blocked", "restoring") and (executor.state.blocked or "").startswith("restore_failed")
    # It never ends: once the plant takes writes again the next try hands it back, and nothing is held against it.
    setattr(battery, fault, set())
    _now, results = run(executor, battery, now, HOUR + 12, None)
    assert _count(results) == 1 and battery.states[LIMIT] == "23.04"
    assert executor.state.phase == "idle" and executor.state.restore_misses == {}


def test_a_day_of_a_refused_restore_is_the_days_writes_and_one_an_hour() -> None:
    executor, battery = _sigenergy()
    now = _held(executor, battery)
    battery.raises = {LIMIT}
    _now, results = run(executor, battery, now, 24 * HOUR, None)
    assert DAILY_WRITE_CAP <= _count(results) <= DAILY_WRITE_CAP + 24, "it was about 250"


def test_before_the_days_writes_a_refused_restore_is_retried_as_before() -> None:
    executor, battery = _sigenergy()
    now = _held(executor, battery)
    battery.raises = {LIMIT}
    _now, results = run(executor, battery, now, int((sum(RESTORE_RETRY_S) + BLOCKED_RESTORE_S) / 10) + 20, None)
    seconds = [index * 10 for index, result in enumerate(results) if any(op.role == LIMIT for op in result.ops)]
    gaps = [b - a for a, b in zip(seconds, seconds[1:])]
    assert gaps[:5] == [int(wait) + 10 for wait in RESTORE_RETRY_S], "each retry a look after its wait"
    assert gaps[5] == pytest.approx(BLOCKED_RESTORE_S, abs=20), "then the next round a quarter of an hour on"
    assert executor.state.restore_misses[LIMIT][0] == len(seconds)


def test_a_near_fuse_sends_a_paced_restore_again_at_once() -> None:
    # A hold may still stand (the limit at 0): the fuse's own sends are never held to the hour.
    executor, battery, now, _results = _spent()
    now, results = run(executor, battery, now, 6, None)
    assert _count(results) == 0, "with room, nothing more this hour"
    now, results = run(executor, battery, now, 3, None, power_kw=0.0, **NEAR)
    assert _count(results) >= 2 and events(results, "fuse_near")
    battery.raises = set()
    _now, results = run(executor, battery, now, 3, None, power_kw=0.0, **NEAR)
    assert battery.states[LIMIT] == "23.04"


def test_the_count_is_kept_over_a_restart_which_writes_once_and_then_hourly() -> None:
    executor, battery, now, _results = _spent()
    again = Executor(
        executor.control, Ledger.from_dict(executor.ledger.as_dict()),
        state=ExecState.from_dict(executor.state.as_dict()),
    )
    assert again.state.restore_misses[LIMIT][0] == DAILY_WRITE_CAP
    again.restart(now)
    now, results = run(again, battery, now, HOUR - 12, None)
    assert _count(results) == 1, "the restart's own hand-back, not a round of six"
    _now, results = run(again, battery, now, 2 * HOUR, None)
    assert _count(results) == 2


def test_midnight_brings_no_new_days_worth_of_writes_to_a_plant_that_takes_none() -> None:
    executor, battery, now, _results = _spent()
    midnight = (now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    now, _results = run(executor, battery, now, int((midnight - now).total_seconds() / 10) - 6, None)
    _now, results = run(executor, battery, now, 6 * HOUR, None)
    assert executor.state.day == midnight.date().isoformat() and 5 <= _count(results) <= 6


def test_a_role_that_is_taken_is_handed_back_while_another_is_down_to_once_an_hour() -> None:
    executor, battery, now, _results = _spent()
    assert battery.states["remote_ems"] == "off", "handed back at the first round"
    assert executor.state.entities.keys() == {LIMIT} and executor.state.unrestored == (LIMIT,)


@pytest.mark.parametrize("day", [1, 2])
def test_tesla_is_sent_its_days_commands_and_then_one_an_hour(day: int) -> None:
    cap = TESLA_CONTROL.write_cap("setting")
    executor, battery = _tesla(capacity_kwh=13.5, rated_kw=None)
    now, _results = tesla_run(executor, battery, T0, 8, "hold")
    battery.raises = {"reserve"}
    now, first = tesla_run(executor, battery, now, 22 * HOUR, "self_consume")  # to the next midnight
    assert cap <= _count(first, "reserve") <= cap + 22, "it was about 110"
    if day == 2:
        _now, second = tesla_run(executor, battery, now, 24 * HOUR, "self_consume")
        assert executor.state.day != T0.date().isoformat() and _count(second, "reserve") <= cap


def test_deyes_hand_back_goes_on_once_an_hour_and_every_write_is_counted() -> None:
    cap = DEYE_CONTROL.write_cap("setting")
    executor, plant = deye._plant()
    now, results = run(executor, plant, T0, 8, "hold")
    assert executor.state.phase == "active", events(results, "not_started")
    role = written(results)[0][0]
    plant.raises = {role}
    now, results = run(executor, plant, now, 12 * HOUR, None)
    assert cap <= _count(results, role) <= cap + 12
    counted = executor.state.writes_today
    now, results = run(executor, plant, now, 4 * HOUR, None)
    assert 3 <= _count(results, role) <= 4 and executor.state.writes_today == counted + _count(results, role)
    plant.raises = set()
    _now, results = run(executor, plant, now, HOUR + 12, None)
    assert executor.state.phase in ("idle", "blocked") and not executor.state.holds_snapshot


def test_a_restore_that_is_taken_keeps_no_count() -> None:
    executor, battery = _sigenergy()
    now = _held(executor, battery)
    battery.raises = {LIMIT}
    now, _results = run(executor, battery, now, 3, None)
    assert executor.state.restore_misses[LIMIT][0] == 1 and "restore_misses" in executor.state.as_dict()
    battery.raises = set()
    _now, _results = run(executor, battery, now, 12, None)
    assert executor.state.phase == "idle" and "restore_misses" not in executor.state.as_dict()


def test_a_broken_stored_count_is_dropped() -> None:
    state: Any = ExecState.from_dict({"restore_misses": {"a": [3, "2026-11-14T02:00:00+01:00"], "b": ["x", 1], "c": 5}})
    assert state.restore_misses == {"a": (3, datetime.fromisoformat("2026-11-14T02:00:00+01:00"))}
    assert RESTORE_PACED_S == 3600.0
