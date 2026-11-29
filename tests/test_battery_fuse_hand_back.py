"""A near fuse against a hand-back. One already running, for whatever reason: a stop that was lost is sent again at once,
a few times, and then left to the restore's own retries. One whose stop is the write still awaited: it goes out first,
over that write, and nothing that could raise the power is written before it; the write it replaced may still land,
and is then stopped again. Every write goes to a fake plant; nothing reaches a device."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.battery.commands import (
    FERROAMP_CONTROL,
    HUAWEI_CONTROL,
    SIGENERGY_CONTROL,
    SOLAREDGE_CONTROL,
    SOLIS_CONTROL,
    SOLIS_RC_STOP,
    BrandControl,
)
from custom_components.spotnav.battery.control import BatteryControl
from custom_components.spotnav.battery.executor import (
    BLOCKED_RESTORE_S,
    DAILY_WRITE_CAP,
    RESTORE_RETRY_S,
    ExecState,
    Executor,
)
from custom_components.spotnav.battery.executor.const import FUSE_AWAIT_S, FUSE_SEND_GAP_S, FUSE_SENDS, FUSE_SLOW_S
from custom_components.spotnav.battery.executor.values import restore_order
from custom_components.spotnav.battery.ledger import READBACK_DEADLINE_S, Ledger
from custom_components.spotnav.battery.monitor import Monitor
from custom_components.spotnav.battery.shadow import MIN_DIVERGENCE_S
from tests import test_battery_fuse_watch as watch, test_battery_solis_control as solis
from tests.battery_control_fakes import (
    FERROAMP_STATES,
    HUAWEI_STATES,
    SIGENERGY_STATES,
    SOLAREDGE_STATES,
    T0,
    TICK,
    FakeBattery,
    events,
    inputs,
    run,
    written,
)
from tests.test_battery_control import SWITCH
from tests.test_battery_executor import _held, _sigenergy
from tests.test_battery_golden_traces import RIGS, Rig, Session
from tests.test_battery_solax_control import _presses, _solax_charging

STOP = ("forcible", "stop")
NEAR = {"headroom_a": 0.5}
SELF_USE = "Maximize Self Consumption"
CHARGE_MODE = "Charge from Solar Power and Grid"


def _looks(seconds: float) -> int:
    return int(seconds / TICK.total_seconds())


def _charging(control: BrandControl, states: dict[str, str], rate_kw: float = 2.0, **kwargs: Any) -> tuple[Executor, FakeBattery, Any]:
    """A grid charge that runs, every write read back."""
    battery = FakeBattery(control, dict(states), **kwargs)
    executor = Executor(control)
    now, _results = run(executor, battery, T0, 20, "grid_charge", rate_kw)
    assert executor.state.phase == "active" and executor.state.pending is None
    return executor, battery, now


def _stop_lost(headroom_a: float | None = 20.0) -> tuple[Executor, FakeBattery, Any]:
    """Huawei's grid charge handed back by the plan, its one stop dropped and now waiting for its retry."""
    executor, battery, now = _charging(HUAWEI_CONTROL, HUAWEI_STATES)
    battery.drops = {"forcible"}
    now, results = run(executor, battery, now, _looks(READBACK_DEADLINE_S) + 2, None, headroom_a=headroom_a)
    assert written(results) == [STOP] and executor.state.phase == "restoring" and "forcible" in executor.state.retries
    assert battery.states["forcible"].startswith("Charging")
    return executor, battery, now


def _times(results: list[Any]) -> list[int]:
    """The seconds, from the first look given, of the looks that wrote."""
    return [int(index * TICK.total_seconds()) for index, result in enumerate(results) if result.ops]


# --- a near fuse against a hand-back already running ---------------------------------------------------------------


def test_a_stop_that_was_lost_is_sent_again_at_the_next_look_once_the_fuse_is_near() -> None:
    executor, battery, now = _stop_lost()
    battery.drops = set()
    now, results = run(executor, battery, now, 1, None, **NEAR)
    assert written(results) == [STOP], "the headroom is gone: the stop does not wait for its normal retry"
    assert [event["reason"] for event in events(results, "fuse_near")] == ["forcible"]
    _now, results = run(executor, battery, now, 3, None, **NEAR)
    assert written(results) == [] and executor.state.phase == "idle" and battery.states["forcible"] == "Stopped"


def test_with_room_a_lost_stop_waits_for_its_retry_as_before() -> None:
    executor, battery, now = _stop_lost()
    _now, results = run(executor, battery, now, _looks(sum(RESTORE_RETRY_S[:2])), None)
    # Not read back by 60 s, then 30 s: the first look given is 80 s after the stop.
    assert _times(results) == [10], "the retry 90 s after the write, and its own read-back wait after it"
    assert not events(results, "fuse_near")


@pytest.mark.parametrize("unknown", [{"headroom_a": None}, {"headroom_a": 0.5, "measurement_ok": False}])
def test_a_headroom_that_is_not_known_sends_nothing_again(unknown: dict[str, Any]) -> None:
    executor, battery, now = _stop_lost()
    twin, twin_battery, twin_now = _stop_lost()
    looks = _looks(2 * sum(RESTORE_RETRY_S))
    _now, results = run(executor, battery, now, looks, None, **unknown)
    _now, expected = run(twin, twin_battery, twin_now, looks, None)
    assert _times(results) == _times(expected) and written(results) == written(expected)
    assert not events(results, "fuse_near")


def test_a_stop_still_awaited_is_sent_again_once_it_has_not_shown_for_two_looks() -> None:
    executor, battery, now = _charging(HUAWEI_CONTROL, HUAWEI_STATES)
    battery.drops = {"forcible"}
    now, results = run(executor, battery, now, 1, None, **NEAR)
    assert written(results) == [STOP]
    # One look without it: a poll may be that slow. Two: taken as lost.
    now, results = run(executor, battery, now, 1, None, **NEAR)
    assert written(results) == []
    battery.drops = set()
    now, results = run(executor, battery, now, 1, None, **NEAR)
    assert written(results) == [STOP] and FUSE_AWAIT_S == 2 * TICK.total_seconds()
    _now, results = run(executor, battery, now, 3, None, **NEAR)
    assert written(results) == [] and executor.state.phase == "idle"


def test_a_holds_lift_dropped_in_a_fuse_hand_back_is_sent_again_while_the_fuse_stays_near() -> None:
    executor, battery = _sigenergy()
    now = _held(executor, battery)
    battery.drops = {"discharge_limit"}
    now, results = run(executor, battery, now, 1, "hold", **NEAR)
    assert written(results) == [("discharge_limit", 23.04), ("remote_ems", False)]
    battery.drops = set()
    _now, results = run(executor, battery, now, 4, "hold", **NEAR)
    assert written(results) == [("discharge_limit", 23.04)] and _times(results) == [10], "20 s after it was written"
    assert battery.states["discharge_limit"] == "23.04" and executor.state.phase == "idle"


def test_a_stop_that_is_never_taken_is_sent_a_few_times_near_the_fuse_and_then_at_a_slow_pace() -> None:
    executor, battery, now = _charging(HUAWEI_CONTROL, HUAWEI_STATES)
    battery.drops = {"forcible"}
    now, results = run(executor, battery, now, 1, None, **NEAR)
    assert written(results) == [STOP]
    _now, results = run(executor, battery, now, _looks(1800.0), None, **NEAR)
    times = [seconds + 10 for seconds in _times(results)]
    hurried = [int(FUSE_AWAIT_S) * count for count in range(1, FUSE_SENDS + 1)]
    assert times[:FUSE_SENDS] == hurried, "each once it has not shown for two looks"
    # After them once per read-back time while the fuse stays near (`test_battery_fuse_pace.py`), never more often.
    later = times[FUSE_SENDS:]
    assert {b - a for a, b in zip([hurried[-1], *later], later)} == {int(FUSE_SLOW_S)}
    assert len(events(results, "fuse_near")) == len(times)


def test_a_fuse_hand_back_whose_first_write_fails_is_sent_again_at_the_next_look() -> None:
    executor, battery, now = _charging(HUAWEI_CONTROL, HUAWEI_STATES)
    battery.raises = {"forcible"}
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results) == [STOP] and events(results, "hand_back")[0]["reason"] == "fuse_headroom"
    battery.raises = set()
    assert executor.fuse_send_due(inputs(battery, now, "grid_charge", 2.0, failed=battery.failed, **NEAR))
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, failed=battery.failed, **NEAR)
    assert written(results) == [STOP], "a call that failed is known lost: sent at once, not after 30 s"
    assert battery.states["forcible"] == "Stopped"


def test_a_fuse_hand_back_whose_write_keeps_failing_is_sent_a_few_times_and_then_at_a_slow_pace() -> None:
    executor, battery, now = _charging(HUAWEI_CONTROL, HUAWEI_STATES)
    battery.raises = {"forcible"}
    _now, results = run(executor, battery, now, _looks(1800.0), "grid_charge", 2.0, **NEAR)
    times = _times(results)
    assert times[:FUSE_SENDS] == [int(TICK.total_seconds()) * count for count in range(FUSE_SENDS)]
    assert FUSE_SEND_GAP_S <= TICK.total_seconds()
    # Then once a minute for the fuse, with the restore's own first retry (30 s after a call that failed) between.
    slow = [
        index * 10 for index, result in enumerate(results)
        if any(event["sends"] > FUSE_SENDS for event in events([result], "fuse_near"))
    ]
    assert slow[0] == times[FUSE_SENDS - 1] + 60 and {b - a for a, b in zip(slow, slow[1:])} == {int(FUSE_SLOW_S)}
    waits = [b - a for a, b in zip(times[FUSE_SENDS - 1:], times[FUSE_SENDS:])]
    assert set(waits) <= {20, 40} and len(times) <= FUSE_SENDS + 2 * 1800 // int(FUSE_SLOW_S)


def test_a_restore_given_up_is_tried_again_at_once_when_the_fuse_gets_near() -> None:
    executor, battery = _sigenergy()
    now = _held(executor, battery)
    battery.raises = {"discharge_limit"}
    while executor.state.phase != "blocked":
        now, _results = run(executor, battery, now, 1, "self_consume")
    assert executor.state.blocked == "restore_failed:discharge_limit" and battery.states["discharge_limit"] == "0"
    now, results = run(executor, battery, now, 3, "self_consume")
    assert written(results) == []
    battery.raises = set()
    now, results = run(executor, battery, now, 1, "self_consume", **NEAR)
    assert written(results) == [("discharge_limit", 23.04)], f"not {BLOCKED_RESTORE_S:.0f} s later"
    _now, results = run(executor, battery, now, 2, "self_consume", **NEAR)
    assert written(results) == [] and executor.state.phase == "idle" and not executor.state.holds_snapshot


def test_a_restore_given_up_that_keeps_failing_near_the_fuse_is_tried_a_few_times_and_then_at_a_slow_pace() -> None:
    executor, battery = _sigenergy()
    now = _held(executor, battery)
    battery.raises = {"discharge_limit"}
    while executor.state.phase != "blocked":
        now, _results = run(executor, battery, now, 1, "self_consume")
    now, results = run(executor, battery, now, FUSE_SENDS + 2, "self_consume", **NEAR)
    assert len(written(results)) == FUSE_SENDS and len(events(results, "fuse_near")) == FUSE_SENDS
    _now, results = run(executor, battery, now, _looks(1800.0), "self_consume", **NEAR)
    assert 20 <= len(events(results, "fuse_near")) <= 1800 // int(FUSE_SLOW_S)
    assert len(written(results)) <= 2 * 1800 // int(FUSE_SLOW_S)


def test_after_a_restart_a_lost_stop_is_sent_again_when_the_fuse_is_near() -> None:
    executor, battery, now = _charging(HUAWEI_CONTROL, HUAWEI_STATES)
    stored = executor.as_dict()
    again = Executor(
        HUAWEI_CONTROL, Ledger.from_dict(stored["ledger"]), Monitor.from_dict(stored["monitor"]),
        ExecState.from_dict(stored["state"]),
    )
    assert again.restart(now)[0]["reason"] == "restart"
    battery.drops = {"forcible"}
    now, results = run(again, battery, now, _looks(READBACK_DEADLINE_S) + 2, None, stopping="restart")
    assert written(results) == [STOP] and "forcible" in again.state.retries
    battery.drops = set()
    _now, results = run(again, battery, now, 3, None, stopping="restart", **NEAR)
    assert _times(results) == [0] and written(results) == [STOP] and again.state.phase == "idle"


def test_after_a_restart_a_near_fuse_does_not_wait_for_the_command_to_read_while_a_hold_may_still_stand() -> None:
    """Solis after a restart waits for a first reading before it writes anything (it may be another system's force).
    Not with the fuse near while the battery does not discharge: the hold may still stand
    (`test_battery_fuse_first_reading.py`)."""
    executor, plant = solis._plant()
    now, _results = solis._run(executor, plant, T0, 8, "hold")
    stored = executor.as_dict()
    again = Executor(
        SOLIS_CONTROL, Ledger.from_dict(stored["ledger"]), Monitor.from_dict(stored["monitor"]),
        state=ExecState.from_dict(stored["state"]),
    )
    again.restart(now)
    plant.unread = True
    now, results = solis._run(again, plant, now, 2, None, stopping="restart")
    assert written(results) == []
    _now, results = solis._run(again, plant, now, 1, None, stopping="restart", **NEAR)
    assert written(results)[0] == ("rc_force", SOLIS_RC_STOP) and plant.reg[43135] == 0


def test_a_hand_back_with_nothing_lost_writes_each_role_once_under_a_near_fuse() -> None:
    executor, battery, now = _charging(SOLAREDGE_CONTROL, SOLAREDGE_STATES)
    _now, results = run(executor, battery, now, 12, None, **NEAR)
    assert written(results) == [("command_mode", SELF_USE), ("charge_limit", 5000.0), ("command_timeout", 3600.0)]
    assert _times(results) == [0, 10], "the stop in the first look, the limit and the timeout once it has read back"
    assert executor.state.phase == "idle" and events(results, "handed_back")[0]["reason"] == "no_plan_now"
    assert not events(results, "fuse_near")


def test_a_hand_back_with_room_is_one_write_a_look_and_no_more() -> None:
    executor, battery, now = _charging(SOLAREDGE_CONTROL, SOLAREDGE_STATES)
    _now, results = run(executor, battery, now, 12, None)
    assert written(results) == [("command_mode", SELF_USE), ("charge_limit", 5000.0), ("command_timeout", 3600.0)]
    assert all(len(result.ops) <= 1 for result in results) and executor.state.in_flight == ()


def test_a_role_someone_else_changed_is_not_written_when_the_fuse_hurries_the_hand_back() -> None:
    executor, battery = _sigenergy()
    now = _held(executor, battery)
    battery.states["discharge_limit"] = "5.0"
    battery.drops = {"remote_ems"}
    now, results = run(executor, battery, now, _looks(MIN_DIVERGENCE_S) + 3, "hold")
    assert "discharge_limit" in executor.state.given_up and executor.state.phase == "restoring"
    assert written(results) == [("remote_ems", False)]
    now, results = run(executor, battery, now, _looks(600.0), "hold", **NEAR)
    assert {role for role, _value in written(results)} == {"remote_ems"}
    assert len(events(results, "fuse_near")) >= FUSE_SENDS and battery.states["discharge_limit"] == "5.0"
    battery.drops = set()
    _now, _results = run(executor, battery, now, _looks(sum(RESTORE_RETRY_S)), "hold", **NEAR)
    assert battery.states["remote_ems"] == "off" and battery.states["discharge_limit"] == "5.0"
    assert executor.state.blocked == "changed_outside_spotnav:discharge_limit"


def test_what_is_sent_again_for_the_fuse_is_not_counted_and_the_days_cap_still_blocks() -> None:
    executor, battery, now = _charging(HUAWEI_CONTROL, HUAWEI_STATES)
    executor.state = replace(executor.state, writes_today=DAILY_WRITE_CAP)
    battery.drops = {"forcible"}
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0)
    assert events(results, "hand_back")[0]["reason"] == "daily_write_cap" and written(results) == [STOP]
    now, results = run(executor, battery, now, 8, "grid_charge", 2.0, **NEAR)
    assert len(written(results)) > 1 and executor.state.writes_today == DAILY_WRITE_CAP
    battery.drops = set()
    _now, _results = run(executor, battery, now, _looks(READBACK_DEADLINE_S + RESTORE_RETRY_S[0]) + 2, "grid_charge", 2.0, **NEAR)
    assert battery.states["forcible"] == "Stopped"
    assert executor.state.phase == "blocked" and executor.state.blocked == "daily_write_cap"
    assert executor.state.writes_today == DAILY_WRITE_CAP


def test_the_fuse_watch_is_told_when_a_hand_back_has_something_to_send_again() -> None:
    executor, battery, now = _stop_lost()

    def due(at: Any, **overrides: Any) -> bool:
        return executor.fuse_send_due(inputs(battery, at, None, **overrides))

    assert due(now, **NEAR)
    assert not due(now) and not due(now, headroom_a=None) and not due(now, headroom_a=0.5, measurement_ok=False)
    now, results = run(executor, battery, now, 1, None, **NEAR)
    assert written(results) == [STOP]
    assert not due(now - TICK + timedelta(seconds=1), **NEAR), "nothing is lost yet, and never within the gap"
    # The six spent: the watch asks for nothing more until the slow pace allows the next.
    now, results = run(executor, battery, now, _looks(FUSE_AWAIT_S) * (FUSE_SENDS - 1), None, **NEAR)
    assert len(events(results, "fuse_near")) == FUSE_SENDS - 1
    assert not due(now, **NEAR) and not due(now + timedelta(seconds=FUSE_SLOW_S - 20), **NEAR)
    # (The restore's own retry may come first; the fuse's next send follows once that one has not shown either.)
    _now, results = run(executor, battery, now, _looks(FUSE_SLOW_S + FUSE_AWAIT_S), None, **NEAR)
    assert [event["sends"] for event in events(results, "fuse_near")] == [FUSE_SENDS + 1]
    # A charge that runs is the other rule's (`fuse_look_needed`); nothing held, nothing to send.
    running, charged, at = _charging(HUAWEI_CONTROL, HUAWEI_STATES)
    assert not running.fuse_send_due(inputs(charged, at, "grid_charge", 2.0, **NEAR))
    assert not Executor(HUAWEI_CONTROL).fuse_send_due(inputs(charged, at, None, **NEAR))


async def test_a_reading_near_the_fuse_starts_a_look_for_a_hand_back_whose_stop_was_lost(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], freezer: Any
) -> None:
    control, _controller, plant, headroom = await watch._charging(hass, monkeypatch, hass_storage)
    executor = control.executor
    # The plant refuses every write as the plan's charge is handed back for the fuse.
    start = dt_util.now() + timedelta(hours=2)
    freezer.move_to(start)
    plant.raises = True
    headroom["a"] = 0.0
    assert control._fuse_check() == "hand_back"
    await control._look_task
    assert executor.state.phase == "restoring"
    calls = len(plant.calls)
    # Within the gap nothing is asked, however many readings come.
    freezer.move_to(start + timedelta(seconds=2))
    assert control._fuse_check() is None
    # After it the watch starts the look that sends the lost writes again.
    plant.raises = False
    freezer.move_to(start + timedelta(seconds=FUSE_SEND_GAP_S + 1))
    assert control._fuse_check() == "hand_back"
    await control._look_task
    assert len(plant.calls) > calls and hass.states.get(SWITCH).state == "off"
    assert control.fuse_looks == {"hand_back": 2}
    # With room nothing is asked of a hand-back.
    headroom["a"] = 20.0
    freezer.move_to(start + timedelta(seconds=60))
    assert control._fuse_check() is None
    control._stop_fuse_watch()


async def test_the_fuse_watch_reads_nothing_for_a_hand_back_that_may_send_nothing_now(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], freezer: Any
) -> None:
    """Within the gap after a send (and once the sends are spent) a reading costs the watch no look at the site."""
    control, _controller, plant, headroom = await watch._charging(hass, monkeypatch, hass_storage)
    start = dt_util.now() + timedelta(hours=2)
    freezer.move_to(start)
    plant.raises = True
    headroom["a"] = 0.0
    assert control._fuse_check() == "hand_back"
    await control._look_task
    assert control.executor.state.phase == "restoring"
    built: list[int] = []
    inner = BatteryControl.inputs

    def counted(self: BatteryControl, *args: Any, **kwargs: Any) -> Any:
        built.append(1)
        return inner(self, *args, **kwargs)

    monkeypatch.setattr(BatteryControl, "inputs", counted)
    freezer.move_to(start + timedelta(seconds=2))
    assert control._fuse_check() is None and built == []
    freezer.move_to(start + timedelta(seconds=FUSE_SEND_GAP_S + 1))
    assert control._fuse_check() == "hand_back" and built
    await control._look_task
    control._stop_fuse_watch()


# --- the stop goes out first, also over a write still awaited ----------------------------------------------------------


def _awaiting(control: BrandControl, states: dict[str, str], role: str, **kwargs: Any) -> tuple[Executor, FakeBattery, Any]:
    """A grid charge started as far as the write of `role`, which is not shown yet."""
    battery = FakeBattery(control, dict(states), **kwargs)
    executor = Executor(control)
    now = T0
    for _ in range(12):
        now, _results = run(executor, battery, now, 1, "grid_charge", 2.0, takeover=True)
        if executor.state.pending == role:
            return executor, battery, now
    raise AssertionError(f"{role} was never awaited")


@pytest.mark.parametrize("how", ["drops", "shows_late"])
def test_solaredge_sends_the_mode_that_stops_the_charge_before_it_raises_the_charge_limit(how: str) -> None:
    executor, battery, now = _awaiting(SOLAREDGE_CONTROL, SOLAREDGE_STATES, "command_mode", **{how: {"command_mode"}})
    assert battery.states["charge_limit"] == "2000" and battery.states["command_mode"] == SELF_USE
    assert executor.state.restore_values["charge_limit"] == 5000.0
    late = how == "shows_late"
    assert battery.took()["command_mode"] == (CHARGE_MODE if late else SELF_USE)
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert events(results, "hand_back")[0]["reason"] == "fuse_headroom"
    assert written(results) == [("command_mode", SELF_USE)]
    assert battery.took()["command_mode"] == SELF_USE and battery.took()["charge_limit"] == "2000"
    # The limit goes up only once the mode has read back (`test_battery_fuse_raise_waits.py`).
    now, results = run(executor, battery, now, 4, "self_consume")
    assert written(results) == [("charge_limit", 5000.0), ("command_timeout", 3600.0)] and executor.state.phase == "idle"
    assert battery.states["command_mode"] == SELF_USE and battery.states["charge_limit"] == "5000"
    # The write for the charge never read back as SpotNav's own: it may land yet, so it is watched.
    assert [event["clean"] for event in events(results, "handed_back")] == [False]
    assert executor.state.late["command_mode"].wrote == CHARGE_MODE


@pytest.mark.parametrize("how", ["drops", "shows_late"])
def test_huawei_sends_the_stop_though_the_start_is_still_awaited(how: str) -> None:
    executor, battery, now = _awaiting(HUAWEI_CONTROL, HUAWEI_STATES, "forcible", **{how: {"forcible"}})
    assert battery.states["forcible"] == "Stopped"
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results) == [STOP] and battery.took()["forcible"] == "Stopped"
    _now, results = run(executor, battery, now, 4, "self_consume")
    assert written(results) == [] and executor.state.phase == "idle" and battery.states["forcible"] == "Stopped"


@pytest.mark.parametrize("near", [True, False])
def test_a_stop_sent_over_an_awaited_start_whose_own_call_fails_is_sent_again(near: bool) -> None:
    """The role reads stopped all along (the start has not shown), so only the failed call tells that the stop is
    still owed."""
    executor, battery, now = _awaiting(HUAWEI_CONTROL, HUAWEI_STATES, "forcible", shows_late={"forcible"})
    battery.raises = {"forcible"}
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results) == [STOP] and battery.took()["forcible"].startswith("Charging")
    battery.raises = set()
    after = NEAR if near else {}
    _now, results = run(executor, battery, now, 6, "self_consume", failed=battery.failed, **after)
    # Near the fuse at the next look; with room at the restore's own retry.
    assert written(results) == [STOP] and _times(results) == [0 if near else int(RESTORE_RETRY_S[0])]
    assert battery.took()["forcible"] == "Stopped" and executor.state.phase == "idle"


def test_sigenergys_mode_is_sent_over_the_awaited_one_and_once_idle_is_not_sent_again() -> None:
    """Remote EMS off makes the mode select unavailable: the plant is out of its command modes, and the mode's
    write never reads back. It is not owed again."""
    executor, battery, now = _awaiting(SIGENERGY_CONTROL, SIGENERGY_STATES, "control_mode", drops={"control_mode"})
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results) == [("control_mode", "Maximum Self Consumption"), ("remote_ems", False)]
    assert battery.states["remote_ems"] == "off"
    _now, results = run(executor, battery, now, _looks(READBACK_DEADLINE_S + sum(RESTORE_RETRY_S[:2])), "grid_charge", 2.0, **NEAR)
    assert {role for role, _value in written(results)} <= {"charge_limit", "discharge_limit"}
    assert executor.state.phase == "idle" and not executor.state.holds_snapshot and not events(results, "fuse_near")


def test_an_awaited_write_the_hand_back_no_longer_waits_for_cannot_read_back_as_the_restores_own() -> None:
    """Sigenergy raises a charge's limit; the write shows a look late. A fuse hand-back begins meanwhile: the limit
    waits for the mode, and what then shows is the charge's value, not a restore read back."""
    battery = FakeBattery(SIGENERGY_CONTROL, dict(SIGENERGY_STATES), shows_late={"charge_limit"})
    executor = Executor(SIGENERGY_CONTROL)
    now, _results = run(executor, battery, T0, 20, "grid_charge", 2.0)
    now, results = run(executor, battery, now, 1, "grid_charge", 3.0)
    assert written(results) == [("charge_limit", 3.0)] and executor.state.pending == "charge_limit"
    now, results = run(executor, battery, now, 1, "grid_charge", 3.0, **NEAR)
    assert [role for role, _value in written(results)] == ["control_mode", "remote_ems"]
    now, results = run(executor, battery, now, 1, "grid_charge", 3.0, **NEAR)
    assert battery.states["charge_limit"] == "3" or "charge_limit" in [role for role, _value in written(results)]
    assert not [event for event in events(results, "confirmed") if event["reason"] == "charge_limit"]
    assert "charge_limit" not in executor.state.confirmed
    _now, results = run(executor, battery, now, 6, "self_consume")
    assert battery.states["charge_limit"] == "10" and executor.state.phase == "idle"


def test_ferroamp_sends_auto_though_the_charge_request_is_still_awaited() -> None:
    executor, battery, now = _awaiting(FERROAMP_CONTROL, FERROAMP_STATES, "command", drops={"command"})
    _now, results = run(executor, battery, now, 1, "grid_charge", 2.0, takeover=True, **NEAR)
    assert written(results) == [("command", "auto")]


def _grid_chargers() -> list[Rig]:
    return [rig for rig in RIGS if rig.control.kind == "battery" and rig.control.supports("grid_charge")]


def _fuse_look_after_write(rig: Rig, index: int) -> tuple[Session, list[str], dict[str, Any]] | None:
    """A grid charge started on the recipe's own fake as far as its look `index` that writes, those writes taken by
    the plant but not shown yet, and then one look with the fuse near: the session, the roles awaited and the
    values the charge wrote to them. `None` when the start has no such look."""
    seen: dict[str, Any] = {}

    def look(executor: Executor, plant: Any, now: Any, action: str | None, rate: float, more: dict[str, Any]) -> Any:
        given = rig.look(executor, plant, now, action, rate, more)
        seen["reads"] = dict(given.reads)
        return given

    session = Session(replace(rig, look=look))
    more: dict[str, Any] = {"phase_caps_kw": (1.5, 1.5, 1.5)} if rig.phased else {}
    count = 0
    for _ in range(40):
        session.run(1, "grid_charge", 3.0, **more)
        ops = [op for op in session.looks[-1]["ops"] if op[1] != "button"]
        if session.executor.state.phase != "active":
            return None
        if not ops:
            continue
        if count < index:
            count += 1
            continue
        awaited = [op[0] for op in ops]
        session.mask = {name: seen["reads"][name].state for name in awaited}
        session.run(1, "grid_charge", 3.0, headroom_a=0.5, phase_headroom_a=(0.5, 10.0, 10.0), **more)
        #: What every role showed in the fuse look (the awaited ones: their value before the write).
        session.shown = {name: read.state for name, read in seen["reads"].items()} | session.mask  # type: ignore[attr-defined]
        return session, awaited, {op[0]: op[3] for op in ops}
    return None


@pytest.mark.parametrize("rig", _grid_chargers(), ids=lambda rig: rig.name)
def test_every_recipe_s_fuse_hand_back_sends_the_stop_first_whichever_write_of_the_start_is_awaited(rig: Rig) -> None:
    control = rig.control
    tried = 0
    for index in range(12):
        found = _fuse_look_after_write(rig, index)
        if found is None:
            break
        session, awaited, wrote = found
        state = session.executor.state
        where = f"{rig.name}, the start's write look {index} ({awaited})"
        assert state.phase == "restoring" and state.reason == "fuse_headroom", where
        tried += 1
        roles = [op[0] for op in session.looks[-1]["ops"]]
        order = list(restore_order(session.executor.control, "grid_charge"))
        if not state.retake:
            assert roles == [name for name in order if name in roles], f"{where}: written as {roles}"
        stops = session.executor.control.peak_first.get("grid_charge", ())
        for name in awaited:
            if name not in state.target or state.target[name] == wrote[name] or name in state.given_up:
                continue
            assert name not in state.in_flight or name in roles, f"{where}: {name} is left awaited with the charge's value"
            if name in stops:
                assert name in roles, f"{where}: the stop {name} is not sent; written {roles}"
                assert all(before in stops for before in roles[:roles.index(name)]), f"{where}: {roles}"
            elif name not in control.mode_limits:
                assert name in roles, f"{where}: {name} is not written back; written {roles}"
    assert tried, f"{rig.name}: no write of the start was tried"


def test_a_start_that_lands_after_the_stop_sent_over_it_is_stopped_again() -> None:
    executor, battery, now = _awaiting(HUAWEI_CONTROL, HUAWEI_STATES, "forcible", drops={"forcible"})
    start = next(op for op in battery.writes if op.role == "forcible")
    battery.drops = set()
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results) == [STOP]
    now, results = run(executor, battery, now, 3, None)
    assert executor.state.phase == "idle" and [event["clean"] for event in events(results, "handed_back")] == [False]
    assert executor.state.late["forcible"].wrote == start.value
    battery.apply(start)  # the older write takes effect after the newer
    assert battery.states["forcible"].startswith("Charging")
    _now, results = run(executor, battery, now, 6, None)
    assert events(results, "late_write") and written(results) == [STOP] and battery.states["forcible"] == "Stopped"


def test_a_start_that_lands_after_its_stop_read_back_while_the_hand_back_still_runs_is_stopped_again() -> None:
    executor, battery, now = _awaiting(SOLAREDGE_CONTROL, SOLAREDGE_STATES, "command_mode", drops={"command_mode"})
    battery.drops = set()
    battery.raises = {"charge_limit"}  # keeps the hand-back from ending
    now, results = run(executor, battery, now, 1, "grid_charge", 2.0, **NEAR)
    assert written(results)[0] == ("command_mode", SELF_USE)
    now, results = run(executor, battery, now, 2, "self_consume")
    assert "command_mode" in executor.state.confirmed and executor.state.phase == "restoring"
    battery.states["command_mode"] = CHARGE_MODE  # the older write lands
    now, results = run(executor, battery, now, 2, "self_consume")
    assert ("command_mode", SELF_USE) in written(results), "SpotNav's own write, landed late: not someone else's change"
    assert battery.states["command_mode"] == SELF_USE and "command_mode" not in executor.state.given_up
    assert [event["reason"] for event in events(results, "late_write")] == ["command_mode"]


# --- SolaX's trigger near the fuse (its own tests: `test_battery_solax_control.py`) -----------------------------------------


def test_a_trigger_that_fails_in_a_fuse_hand_back_is_pressed_again_at_the_next_look() -> None:
    executor, battery, now = _solax_charging()
    battery.raises = {"trigger"}
    now, results = run(executor, battery, now, 2, "grid_charge", 5.0, **NEAR)
    # Disabled and the values at 0 in the first look; the press once they have read back, in the next.
    assert [[op.role for op in result.ops] for result in results] == [
        ["power_control", "active_power", "autorepeat"], ["trigger"],
    ]
    battery.raises = set()
    now, results = run(executor, battery, now, 1, "grid_charge", 5.0, failed=battery.failed, **NEAR)
    assert written(results) == [("trigger", True)] and battery.sent["power_control"] == "Disabled"
    _now, results = run(executor, battery, now, 3, "self_consume")
    assert written(results) == [] and executor.state.phase == "idle"


def test_a_trigger_that_keeps_failing_near_the_fuse_is_pressed_a_few_times_and_then_as_any_restore() -> None:
    executor, battery, now = _solax_charging()
    battery.raises = {"trigger"}
    _now, results = run(executor, battery, now, FUSE_SENDS + 2, "grid_charge", 5.0, **NEAR)
    assert _presses(results) == FUSE_SENDS and not events(results, "handed_back")
