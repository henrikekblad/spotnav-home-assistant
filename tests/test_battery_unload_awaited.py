"""Home Assistant stops, or the site's entry unloads, while a write of the action has not read back: the hand-back does
not wait for it. Nothing looks after an unload, so what stops the command is written at once, over the awaited write,
the stop first; a write that raises the power still waits for the stop to show. An unload with nothing awaited, and
every other stop, is handed back one write a look as before. Every write goes to a fake plant; nothing reaches a
device."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util

from custom_components.spotnav.battery.commands import HUAWEI_CONTROL, SIGENERGY_CONTROL
from custom_components.spotnav.battery.control import BatteryControl
from custom_components.spotnav.battery.control.const import HAND_BACK_DEADLINE_S, HAND_BACK_LOOK_S
from custom_components.spotnav.battery.executor import ExecState, Executor, StepResult
from tests import battery_patch
from tests.battery_control_fakes import HUAWEI_STATES, SIGENERGY_STATES, T0, FakeBattery, inputs, run, written
from tests.test_battery_control import CHARGE, SWITCH, _looks, _site, _started

pytestmark = pytest.mark.usefixtures("offline_relay")

MSC = "Maximum Self Consumption"


def _unload(executor: Executor, battery: FakeBattery, now: Any, reason: str = "unload") -> list[StepResult]:
    """The shell's hand-back at a stop: a look every `HAND_BACK_LOOK_S` for `HAND_BACK_DEADLINE_S`, the reason given
    until the hand-back runs (`WritePath._async_until_handed_back`)."""
    results: list[StepResult] = []
    stopping: str | None = reason
    failed: tuple[str, ...] = ()
    for _ in range(int(HAND_BACK_DEADLINE_S / HAND_BACK_LOOK_S)):
        result = executor.step(inputs(battery, now, None, stopping=stopping, failed=failed))
        results.append(result)
        battery.reveal()
        failed = tuple(op.role for op in result.ops if not battery.apply(op))
        stopping = None if executor.state.phase == "restoring" else stopping
        if executor.state.phase in ("idle", "blocked"):
            break
        now += timedelta(seconds=HAND_BACK_LOOK_S)
    return results


def _sigenergy_mode_awaited() -> tuple[Executor, FakeBattery, Any]:
    """Sigenergy's grid charge with the limit and Remote EMS read back and the mode written but not shown."""
    battery = FakeBattery(SIGENERGY_CONTROL, dict(SIGENERGY_STATES), drops={"control_mode"})
    executor = Executor(SIGENERGY_CONTROL)
    now, results = run(executor, battery, T0, 3, "grid_charge", 2.0)
    assert executor.state.pending == "control_mode" and battery.states["remote_ems"] == "on", written(results)
    return executor, battery, now - timedelta(seconds=8)


def _huawei_start_awaited(**kwargs: Any) -> tuple[Executor, FakeBattery, Any]:
    battery = FakeBattery(HUAWEI_CONTROL, dict(HUAWEI_STATES), **kwargs)
    executor = Executor(HUAWEI_CONTROL)
    now, results = run(executor, battery, T0, 1, "grid_charge", 2.0)
    assert written(results) == [("forcible", "charge:2000")] and executor.state.pending == "forcible"
    return executor, battery, now - timedelta(seconds=8)


def test_an_unload_writes_the_stop_at_once_over_a_mode_that_has_not_read_back() -> None:
    executor, battery, now = _sigenergy_mode_awaited()
    results = _unload(executor, battery, now)
    assert written(results[:1]) == [("control_mode", MSC), ("remote_ems", False)], "in the unload's first look"
    assert battery.states["remote_ems"] == "off"
    # The charge limit goes back up only once Remote EMS reads off: it never acts in a charge mode still set.
    assert written(results[1:]) == [("charge_limit", 10.0)] and battery.states["charge_limit"] == "10"
    # The mode's own write cannot read back once Remote EMS is off, and has its minute: the unload's half minute ends
    # with the hand-back's record still open. The next start finds everything as handed back and writes nothing.
    assert executor.state.phase == "restoring" and executor.state.reason == "unload"
    again = Executor(SIGENERGY_CONTROL, state=ExecState.from_dict(executor.state.as_dict()))
    again.restart(now + timedelta(minutes=5))
    _now, later = run(again, battery, now + timedelta(minutes=5), 4, None)
    assert written(later) == [] and again.state.phase == "idle" and not again.state.holds_snapshot


@pytest.mark.parametrize("how", ["drops", "shows_late"])
def test_an_unload_sends_huaweis_stop_though_the_start_is_still_awaited(how: str) -> None:
    # Dropped, the sensor still reads "Stopped": the stop is sent all the same, as the plant may have the charge.
    executor, battery, now = _huawei_start_awaited(**{how: {"forcible"}})
    results = _unload(executor, battery, now)
    assert written(results[:1]) == [("forcible", "stop")]
    assert battery.took()["forcible"] == "Stopped"


def test_a_start_that_lands_after_the_unloads_stop_is_stopped_at_the_next_start() -> None:
    executor, battery, now = _huawei_start_awaited(drops={"forcible"})
    battery.drops = set()
    _unload(executor, battery, now)
    assert executor.state.phase == "idle" and "forcible" in executor.state.late, "watched: it may still land"
    battery.states["forcible"] = "Charging at 2000W for 30 minutes"
    again = Executor(HUAWEI_CONTROL, state=ExecState.from_dict(executor.state.as_dict()))
    again.restart(now + timedelta(minutes=5))
    _now, results = run(again, battery, now + timedelta(minutes=5), 4, None)
    assert written(results) == [("forcible", "stop")] and battery.states["forcible"] == "Stopped"


def test_a_hand_back_already_running_with_the_actions_write_awaited_is_hurried_by_the_unload() -> None:
    executor, battery, now = _sigenergy_mode_awaited()
    _now, results = run(executor, battery, now, 1, None)
    assert written(results) == [] and executor.state.phase == "restoring" and executor.state.pending == "control_mode"
    results = _unload(executor, battery, now + timedelta(seconds=2))
    assert written(results[:1]) == [("control_mode", MSC), ("remote_ems", False)]
    assert battery.states["remote_ems"] == "off"


def test_an_unload_with_nothing_awaited_is_one_write_a_look_as_before() -> None:
    battery = FakeBattery(SIGENERGY_CONTROL, dict(SIGENERGY_STATES))
    executor = Executor(SIGENERGY_CONTROL)
    now, _results = run(executor, battery, T0, 8, "grid_charge", 2.0)
    assert executor.state.phase == "active" and executor.state.pending is None and executor.state.unshown == ()
    results = _unload(executor, battery, now)
    assert [written([result]) for result in results[:3]] == [
        [("control_mode", MSC)], [("remote_ems", False)], [("charge_limit", 10.0)]
    ]
    assert not executor.state.fuse_near and executor.state.phase == "idle"


@pytest.mark.parametrize("reason", ["disabled", "shadow_only", "stop"])
def test_another_stop_than_an_unload_still_waits_for_the_awaited_write(reason: str) -> None:
    # Control turned off: the looks go on, so the write has its time to show before anything is written over it.
    executor, battery, now = _sigenergy_mode_awaited()
    results = _unload(executor, battery, now, reason)
    assert written(results) == [] and executor.state.pending == "control_mode"


def test_the_unloads_writes_are_not_counted_against_the_day() -> None:
    executor, battery, now = _sigenergy_mode_awaited()
    before = executor.state.writes_today
    _unload(executor, battery, now)
    assert executor.state.writes_today == before


def test_a_role_someone_else_changed_is_not_written_by_the_unload() -> None:
    executor, battery, now = _sigenergy_mode_awaited()
    battery.states["charge_limit"] = "7"  # set in the plant's app after SpotNav's 2 kW had read back
    results = _unload(executor, battery, now)
    assert ("remote_ems", False) in written(results) and battery.states["charge_limit"] == "7"
    assert not any(role == "charge_limit" for role, _value in written(results))


async def test_home_assistants_stop_turns_remote_ems_off_though_the_charge_mode_has_not_read_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=lambda _now: ("grid_charge", 3.0, None))
    original = plant._handler("select", "select_option")

    async def select(call: ServiceCall) -> None:
        if call.data.get("option", "").startswith("Command Charging"):
            plant.calls.append(("select", "select_option", dict(call.data)))
            return  # taken by the plant, not shown by the entity yet
        await original(call)

    hass.services.async_register("select", "select_option", select)
    await _looks(control, dt_util.now(), 3, step_s=1.0)
    assert hass.states.get(SWITCH).state == "on" and control.executor.state.pending == "control_mode"
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.5)
    battery_patch.patch(monkeypatch, "HAND_BACK_LOOK_S", 0.02)
    async with asyncio.timeout(10):
        await control.async_shutdown()
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(CHARGE).state == "20.6"
    # The next start finds the plant handed back: nothing more is written, and nothing is held.
    calls = len(plant.calls)
    again = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await again.async_start()
    assert len(plant.calls) == calls and not again.executor.state.holds_snapshot
