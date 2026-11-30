"""The executor's waits over a change of the local hour: a lost stop is sent again by real time, a command that
expires is renewed by real time and a write gets its real minute to read back, whatever the clock on the wall does.
The looks come ten real seconds apart and are given as Home Assistant gives them (a local time with a `ZoneInfo`).
Every write goes to a fake plant; nothing reaches a device."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.spotnav.battery.commands import HUAWEI_CONTROL, SOLAREDGE_CONTROL, WATCHDOG_RENEW_S
from custom_components.spotnav.battery.executor import RESTORE_RETRY_S, ExecState, Executor, StepResult
from custom_components.spotnav.battery.ledger import READBACK_DEADLINE_S
from custom_components.spotnav.core.clock import fixed_offset
from tests.battery_control_fakes import HUAWEI_STATES, SOLAREDGE_STATES, TICK, FakeBattery, events, inputs, written

STOCKHOLM = ZoneInfo("Europe/Stockholm")
#: The hour changes at 01:00 UTC on both days.
AUTUMN = datetime(2027, 10, 31, 1, 0, tzinfo=timezone.utc)
SPRING = datetime(2027, 3, 28, 1, 0, tzinfo=timezone.utc)
DAY = timedelta(days=1)


def _run(
    executor: Executor, battery: FakeBattery, start_utc: datetime, looks: int, action: str | None,
    rate_kw: float = 0.0,
) -> tuple[datetime, list[StepResult]]:
    """As the fakes' `run`, with real time kept in UTC and each look's time the local one."""
    at = start_utc
    results: list[StepResult] = []
    failed: tuple[str, ...] = ()
    for _ in range(looks):
        result = executor.step(inputs(battery, at.astimezone(STOCKHOLM), action, rate_kw, failed=failed))
        results.append(result)
        battery.reveal()
        failed = tuple(op.role for op in result.ops if not battery.apply(op))
        state = executor.state
        battery.action = state.action if state.phase == "active" else None
        battery.rate_kw = state.rate_kw
        at += TICK
    return at, results


def _seconds(results: list[StepResult]) -> list[int]:
    """The real seconds, from the first look given, of the looks that wrote."""
    return [int(index * TICK.total_seconds()) for index, result in enumerate(results) if result.ops]


def _charging(edge: datetime, before: timedelta) -> tuple[Executor, FakeBattery, datetime]:
    """Huawei's grid charge, running and read back, with the time at `before` ahead of `edge`."""
    battery = FakeBattery(HUAWEI_CONTROL, dict(HUAWEI_STATES))
    executor = Executor(HUAWEI_CONTROL)
    at, _results = _run(executor, battery, edge - before - 30 * TICK, 30, "grid_charge", 2.0)
    assert executor.state.phase == "active" and battery.states["forcible"].startswith("Charging")
    return executor, battery, at


@pytest.mark.parametrize("edge", [AUTUMN - DAY, AUTUMN, SPRING], ids=["an_ordinary_night", "autumn", "spring"])
def test_a_lost_stop_is_sent_again_a_minute_and_a_half_later_whatever_the_local_hour_does(edge: datetime) -> None:
    executor, battery, at = _charging(edge, timedelta(seconds=10))
    battery.drops = {"forcible"}
    at, first = _run(executor, battery, at, 1, None)
    battery.drops = set()
    _at, results = _run(executor, battery, at, 70 * 6, None)
    retry = int(READBACK_DEADLINE_S + RESTORE_RETRY_S[0])
    assert written(first) == [("forcible", "stop")]
    assert [second + 10 for second in _seconds(results)] == [retry], "the stop is sent again by real time, once"
    assert executor.state.phase == "idle" and battery.states["forcible"] == "Stopped"


@pytest.mark.parametrize("edge", [AUTUMN - DAY, AUTUMN, SPRING], ids=["an_ordinary_night", "autumn", "spring"])
def test_a_command_that_expires_is_renewed_every_quarter_of_a_real_hour(edge: datetime) -> None:
    battery = FakeBattery(SOLAREDGE_CONTROL, dict(SOLAREDGE_STATES))
    executor = Executor(SOLAREDGE_CONTROL)
    start = edge - timedelta(minutes=10)
    _at, results = _run(executor, battery, start, 95 * 6, "grid_charge", 2.0)
    renewed = [
        round((datetime.fromisoformat(event["at"]) - start).total_seconds() / 60) for event in events(results, "renew")
    ]
    quarter = int(WATCHDOG_RENEW_S / 60)
    assert renewed == list(range(quarter, 95, quarter)), "SolarEdge's 30-minute timeout is never left to run out"
    assert executor.state.phase == "active"


@pytest.mark.parametrize("edge", [SPRING - DAY, SPRING, AUTUMN], ids=["an_ordinary_night", "spring", "autumn"])
def test_a_write_just_before_the_hour_changes_has_its_real_minute_to_read_back(edge: datetime) -> None:
    battery = FakeBattery(HUAWEI_CONTROL, dict(HUAWEI_STATES), shows_late={"forcible"})
    executor = Executor(HUAWEI_CONTROL)
    _at, results = _run(executor, battery, edge - timedelta(seconds=10), 8, "grid_charge", 2.0)
    # Shown one poll late, 20 real seconds after the write: taken, never "not read back".
    assert written(results) == [("forcible", "charge:2000")] and not events(results, "not_taken")
    assert executor.state.phase == "active" and executor.state.blocked is None


def test_a_write_that_never_reads_back_is_given_up_after_its_real_minute_over_the_autumn_change() -> None:
    battery = FakeBattery(HUAWEI_CONTROL, dict(HUAWEI_STATES), drops={"forcible"})
    executor = Executor(HUAWEI_CONTROL)
    start = AUTUMN - timedelta(seconds=10)
    _at, results = _run(executor, battery, start, 12, "grid_charge", 2.0)
    given_up = [datetime.fromisoformat(event["at"]) - start for event in events(results, "not_taken")]
    assert given_up == [timedelta(seconds=READBACK_DEADLINE_S)], "not an hour and a minute later"


def test_the_days_writes_are_still_counted_by_the_local_day() -> None:
    """The local date decides the day, as before: the count starts over at local midnight, 22:00 UTC in summer."""
    midnight = datetime(2027, 6, 1, 22, 0, tzinfo=timezone.utc)
    executor, battery, at = _charging(midnight, timedelta(seconds=10))
    assert executor.state.day == "2027-06-01" and executor.state.writes_today == 1
    _run(executor, battery, at, 2, "grid_charge", 2.0)
    assert executor.state.day == "2027-06-02" and executor.state.writes_today == 0


def test_the_times_logged_and_stored_read_as_the_local_time_given() -> None:
    battery = FakeBattery(HUAWEI_CONTROL, dict(HUAWEI_STATES))
    executor = Executor(HUAWEI_CONTROL)
    start = datetime(2027, 6, 1, 10, 0, tzinfo=timezone.utc)
    _at, results = _run(executor, battery, start, 1, "grid_charge", 2.0)
    assert events(results, "enter")[0]["at"] == "2027-06-01T12:00:00+02:00"
    assert executor.state.as_dict()["entered_at"] == "2027-06-01T12:00:00+02:00"


def test_after_a_restart_over_the_change_a_stored_stop_is_sent_again_by_real_time() -> None:
    executor, battery, at = _charging(AUTUMN, timedelta(seconds=10))
    battery.drops = {"forcible"}
    at, _first = _run(executor, battery, at, 1, None)
    again = Executor(HUAWEI_CONTROL, state=ExecState.from_dict(executor.state.as_dict()))
    again.restart((at + timedelta(seconds=20)).astimezone(STOCKHOLM))
    battery.drops = set()
    _at, results = _run(again, battery, at + timedelta(seconds=20), 6, None)
    assert written(results) == [("forcible", "stop")] and _seconds(results) == [0], "the restart's own hand-back, at once"
    assert again.state.phase == "idle"


def test_a_time_with_a_fixed_offset_is_kept_as_it_is() -> None:
    fixed = datetime.fromisoformat("2026-11-14T02:00:00+01:00")
    assert fixed_offset(fixed) is fixed
    local = AUTUMN.astimezone(STOCKHOLM)
    assert fixed_offset(local).timestamp() == local.timestamp() and fixed_offset(local).isoformat() == local.isoformat()
    assert fixed_offset(local).date() == local.date()
    # Ten real seconds over the change are ten seconds, not an hour less.
    before = (AUTUMN - timedelta(seconds=5)).astimezone(STOCKHOLM)
    after = (AUTUMN + timedelta(seconds=5)).astimezone(STOCKHOLM)
    assert (after - before).total_seconds() == -3590.0, "what the local times give by themselves"
    assert (fixed_offset(after) - fixed_offset(before)).total_seconds() == 10.0
    naive: Any = datetime(2027, 1, 1)
    assert fixed_offset(naive) is naive
