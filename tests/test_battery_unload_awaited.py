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

from custom_components.spotnav.battery.commands import (
    ACTION_CURTAIL_EXPORT,
    DEYE_CONTROL,
    HUAWEI_CONTROL,
    SIGENERGY_CONTROL,
    SIGENERGY_EXPORT_CONTROL,
    SOLIS_EXPORT_CONTROL,
    SOLIS_RC_STOP,
    SUNGROW_EXPORT_CONTROL,
)
from custom_components.spotnav.battery.control import BatteryControl
from custom_components.spotnav.battery.control.const import HAND_BACK_DEADLINE_S, HAND_BACK_LOOK_S
from custom_components.spotnav.battery.executor import ExecState, Executor, StepResult
from tests import battery_patch
from tests import test_battery_deye_control as deye, test_battery_export_brands as export, test_battery_solis_control as solis
from tests.battery_control_fakes import HUAWEI_STATES, SIGENERGY_STATES, T0, FakeBattery, events, inputs, run, written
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
    # The mode's own write cannot read back once Remote EMS is off: with everything else read back it is not waited
    # for, so the unload ends in a few looks, not its half minute. It is kept as unsure, never as read back.
    assert len(results) <= 4 and executor.state.phase == "idle" and not executor.state.holds_snapshot
    assert executor.state.unsure == ("control_mode",)
    # Not a clean hand-back either: the charge mode written over may still land, and is watched.
    assert [event["clean"] for event in events(results, "handed_back")] == [False] and executor.state.late


def test_an_unload_still_waits_for_the_mode_while_remote_ems_has_not_read_off() -> None:
    # A plant that answers nothing: the switch's off does not show, so nothing counts as handed back.
    executor, battery, now = _sigenergy_mode_awaited()
    battery.drops = {"control_mode", "remote_ems"}
    battery.states["control_mode"] = "unavailable"
    results = _unload(executor, battery, now)
    assert len(results) == int(HAND_BACK_DEADLINE_S / HAND_BACK_LOOK_S), "the whole half minute"
    assert executor.state.phase == "restoring" and executor.state.holds_snapshot


def test_a_fuse_hand_back_waits_for_an_idle_mode_as_before() -> None:
    executor, battery, now = _sigenergy_mode_awaited()
    _now, results = run(executor, battery, now + timedelta(seconds=8), 3, "grid_charge", 2.0, headroom_a=0.5)
    assert battery.states["remote_ems"] == "off" and executor.state.phase == "restoring"
    assert "control_mode" in executor.state.in_flight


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


# --- recipes that restore only their own values, a command role, and the export limit's instance --------------------


def _unload_plant(executor: Executor, plant: Any, now: Any, **overrides: Any) -> list[StepResult]:
    """`_unload` for a recipe's own fake plant: one whose state follows the time (`at`) is given it, with its power."""
    results: list[StepResult] = []
    stopping: str | None = "unload"
    failed: tuple[str, ...] = ()
    for _ in range(int(HAND_BACK_DEADLINE_S / HAND_BACK_LOOK_S)):
        timed = hasattr(plant, "at")
        extra = {"power_kw": plant.power_kw()} if timed else {}
        result = executor.step(inputs(
            plant.at(now) if timed else plant, now, None, stopping=stopping, failed=failed, **extra, **overrides
        ))
        results.append(result)
        failed = tuple(op.role for op in result.ops if plant.apply(op) is False)
        stopping = None if executor.state.phase == "restoring" else stopping
        if executor.state.phase in ("idle", "blocked"):
            break
        now += timedelta(seconds=HAND_BACK_LOOK_S)
    return results


def _solis_force_awaited(lose: str | None) -> tuple[Executor, Any, Any]:
    """Solis's grid charge with the power read back and the force's call made in the last look; `lose`: how much of
    that call the link dropped (`Hybrid.lose_next`)."""
    executor, plant = solis._plant(bms_kw=10.0)
    now, results = solis._run(executor, plant, T0, 1, "grid_charge", 2.0)
    assert written(results) == [("charge_power", 2000.0)]
    plant.lose_next = lose
    now, results = solis._run(executor, plant, now, 1, "grid_charge", 2.0)
    assert written(results) == [("rc_force", "charge:2000")] and executor.state.pending == "rc_force"
    return executor, plant, now - timedelta(seconds=8)


@pytest.mark.parametrize("lose", [None, "all", "after_first"])
def test_an_unload_stops_solis_force_whatever_became_of_its_call(lose: str | None) -> None:
    executor, plant, now = _solis_force_awaited(lose)
    results = _unload_plant(executor, plant, now)
    # The stop goes out however the force reads (taken, lost, or its register written and the rest not), and the
    # force powers go to 0 as in every hand-back of Solis's.
    assert ("rc_force", SOLIS_RC_STOP) in written(results[:2])
    assert set(written(results)) >= {("rc_force", SOLIS_RC_STOP), ("charge_power", 0.0), ("discharge_power", 0.0)}
    assert plant.reg[43135] == 0 and plant.reg[43136] == 0 and plant.reg[43129] == 0
    assert executor.state.phase == "idle" and not executor.state.holds_snapshot and max(plant.charged[-3:]) == 0.0


def test_an_unload_leaves_another_systems_force_that_took_the_place_of_solis_awaited_one() -> None:
    executor, plant, now = _solis_force_awaited("all")
    plant.reg[43135], plant.reg[43129] = 2, 300  # an outside EMS forces a discharge of 3 kW meanwhile
    results = _unload_plant(executor, plant, now)
    assert written(results) == [] and plant.reg[43135] == 2 and plant.reg[43129] == 300
    assert [event["reason"] for event in events(results, "left_alone")] == ["rc_force"]


@pytest.mark.parametrize("how", ["drops", "shows_late"])
def test_an_unload_writes_deyes_limit_back_at_once_though_its_0_has_not_read_back(how: str) -> None:
    executor, plant = deye._plant(**{how: {"discharge_current"}})
    now, results = run(executor, plant, T0, 1, "hold")
    assert written(results) == [("discharge_current", 0.0)] and executor.state.pending == "discharge_current"
    plant.drops = set()
    results = _unload_plant(executor, plant, now - timedelta(seconds=8))
    assert written(results[:1]) == [("discharge_current", 120.0)] and plant.took()["discharge_current"] == "120"
    assert executor.state.phase == "idle" and "discharge_current" in executor.state.late, "watched: it may still land"
    assert executor.state.writes_today == 2, "counted, as every write of Deye's"


def test_an_unload_leaves_a_limit_someone_else_set_while_deyes_write_was_awaited() -> None:
    executor, plant = deye._plant(drops={"discharge_current"})
    now, _results = run(executor, plant, T0, 1, "hold")
    plant.drops = set()
    plant.states["discharge_current"] = "80"  # set in the inverter's app; neither SpotNav's 0 nor the 120 found
    results = _unload_plant(executor, plant, now - timedelta(seconds=8))
    assert written(results) == [] and plant.states["discharge_current"] == "80"
    assert [event["reason"] for event in events(results, "external")] == ["discharge_current"]


def test_an_unload_writes_nothing_blind_to_a_deye_limit_that_cannot_be_read() -> None:
    # Unread, the value may be someone else's (`restore_own_only`): the unload's half minute ends with the snapshot
    # kept, and the next start hands it back once the limit reads.
    executor, plant = deye._plant(drops={"discharge_current"})
    now, _results = run(executor, plant, T0, 1, "hold")
    plant.drops = set()
    plant.states["discharge_current"] = "unavailable"
    results = _unload_plant(executor, plant, now - timedelta(seconds=8))
    assert written(results) == [] and executor.state.phase == "restoring" and executor.state.holds_snapshot
    again = Executor(DEYE_CONTROL, state=ExecState.from_dict(executor.state.as_dict()))
    again.restart(now + timedelta(minutes=5))
    plant.states["discharge_current"] = "0"  # it had landed
    _now, later = run(again, plant, now + timedelta(minutes=5), 4, None)
    assert written(later) == [("discharge_current", 120.0)] and again.state.phase == "idle"


EXPORTING = {"grid_import_kw": -2.0}
SUNGROW = {"export_limit": "5000", "export_enable": "off", "limit_min": "0"}


@pytest.mark.parametrize("how", ["drops", "shows_late"])
def test_an_unload_hands_the_export_limit_back_at_once_though_its_0_has_not_read_back(how: str) -> None:
    executor, plant = export._plant(SIGENERGY_EXPORT_CONTROL, {"export_limit": "10"}, **{how: {"export_limit"}})
    now, results = export._run(executor, plant, T0, 1, ACTION_CURTAIL_EXPORT, **EXPORTING)
    assert written(results) == [("export_limit", 0.0)] and executor.state.pending == "export_limit"
    plant.drops = set()
    results = _unload_plant(executor, plant, now - timedelta(seconds=8), **EXPORTING)
    assert written(results[:1]) == [("export_limit", 10.0)] and plant.took()["export_limit"] == "10"
    assert executor.state.phase == "idle" and "export_limit" in executor.state.late


def test_an_unload_turns_an_export_limits_switch_off_at_once_and_then_puts_the_value_back() -> None:
    executor, plant = export._plant(SUNGROW_EXPORT_CONTROL, SUNGROW, shows_late={"export_enable"})
    now, results = export._run(executor, plant, T0, 3, ACTION_CURTAIL_EXPORT, **EXPORTING)
    assert written(results) == [("export_limit", 0.0), ("export_enable", True)]
    assert executor.state.pending == "export_enable"
    results = _unload_plant(executor, plant, now - timedelta(seconds=8), **EXPORTING)
    # The switch first, as in every hand-back of the brand's; the value once the switch reads off.
    assert [written([result]) for result in results[:2]] == [[("export_enable", "off")], [("export_limit", 5000.0)]]
    assert plant.took() == SUNGROW and executor.state.phase == "idle"


def test_an_unload_leaves_an_export_limit_someone_else_set_while_the_write_was_awaited() -> None:
    executor, plant = export._plant(SUNGROW_EXPORT_CONTROL, SUNGROW, drops={"export_limit"})
    now, _results = export._run(executor, plant, T0, 1, ACTION_CURTAIL_EXPORT, **EXPORTING)
    plant.drops = set()
    plant.states["export_limit"] = "3000"
    results = _unload_plant(executor, plant, now - timedelta(seconds=8), **EXPORTING)
    assert written(results) == [] and plant.states["export_limit"] == "3000"


def test_an_unload_of_an_export_limit_that_has_read_back_is_one_write_as_before() -> None:
    executor, plant = export._plant(SOLIS_EXPORT_CONTROL, {"export_limit": "8000", "export_enable": "on"})
    now, _results = export._run(executor, plant, T0, 5, ACTION_CURTAIL_EXPORT, **EXPORTING)
    results = _unload_plant(executor, plant, now, **EXPORTING)
    assert written(results) == [("export_limit", 8000.0)] and not executor.state.fuse_near
    assert executor.state.phase == "idle" and not executor.state.late


# --- a person's hardware test at an unload ------------------------------------------------------------------------


async def _test_step_just_written(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]):
    """A person's hardware test whose hold has Remote EMS on and its mode written but not shown yet."""
    from tests.test_battery_control import _options  # noqa: PLC0415

    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = BatteryControl(hass, controller, plan_source=lambda _now: None)
    await control.async_start()
    _options(hass, site, enabled=True, shadow_only=True)
    control.facts = control._read_facts()
    original = plant._handler("select", "select_option")

    async def select(call: ServiceCall) -> None:
        if call.data.get("option", "").startswith("Command Charging"):
            plant.calls.append(("select", "select_option", dict(call.data)))
            return  # taken by the plant, not shown by the entity yet
        await original(call)

    hass.services.async_register("select", "select_option", select)
    assert await control.async_hardware_test_start() is None
    now = dt_util.now() + timedelta(seconds=10)
    for _ in range(8):
        await _looks(control, now, 1, step_s=1.0)
        now += timedelta(seconds=1)
        if control.executor.state.pending == "control_mode":
            break
    assert control.executor.state.pending == "control_mode" and hass.states.get(SWITCH).state == "on"
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", 0.4)
    battery_patch.patch(monkeypatch, "HAND_BACK_LOOK_S", 0.02)
    return site, controller, plant, control


@pytest.mark.parametrize(("reason", "at_once"), [("unload", True), ("hardware_test_stopped", False)])
async def test_a_hardware_test_ended_by_an_unload_is_handed_back_at_once_and_a_persons_stop_as_before(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any], reason: str, at_once: bool
) -> None:
    site, controller, plant, control = await _test_step_just_written(hass, monkeypatch, hass_storage)
    calls = len(plant.calls)
    async with asyncio.timeout(10):
        await control.async_hardware_test_stop(reason)
    assert (hass.states.get(SWITCH).state == "off") is at_once
    assert (len(plant.calls) > calls) is at_once, "a person's stop still waits for the write to show"
    await control.async_shutdown()
    assert hass.states.get(SWITCH).state == "off"


@pytest.mark.parametrize(("unloading", "reason"), [(True, "unload"), (False, "hardware_test_stopped")])
async def test_the_test_runner_names_an_unload_to_the_battery_and_a_persons_stop_as_before(
    unloading: bool, reason: str
) -> None:
    from types import SimpleNamespace  # noqa: PLC0415

    from custom_components.spotnav import hardware_test  # noqa: PLC0415

    seen: list[str] = []

    async def stop(why: str) -> None:
        seen.append(why)

    runner = object.__new__(hardware_test.HardwareTest)
    runner.site = SimpleNamespace(  # type: ignore[assignment]
        battery_control=SimpleNamespace(async_hardware_test_stop=stop),
        heat_control=SimpleNamespace(async_test_stop=lambda why: seen.append(f"heat:{why}")),
    )
    runner._unloading = unloading
    await runner._async_hand_back("stopped")
    assert seen == [reason, "heat:stopped"]


async def test_a_stop_with_a_test_step_just_written_and_the_export_limit_held_fits_well_inside_one_deadline(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    # Home Assistant's stop gives a site 45 s for the hardware test, the battery, the export limit and the heat, in
    # that order, and each of the first three may take up to its own 30 s. With a plant that answers, the three
    # together must take a small part of one such deadline, so the heat's hand-back keeps nearly all of the 45 s.
    from tests.test_battery_control import EXPORT, _export_limit  # noqa: PLC0415

    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    _export_limit(hass)
    control = await _started(hass, site, controller, plan_source=lambda _now: None, sell_source=lambda _now: -12.0)
    await _looks(control, dt_util.now(), 4)
    assert hass.states.get(EXPORT).state == "0", "the export limit is held before the test starts"
    original = plant._handler("select", "select_option")

    async def select(call: ServiceCall) -> None:
        if call.data.get("option", "").startswith("Command Charging"):
            plant.calls.append(("select", "select_option", dict(call.data)))
            return
        await original(call)

    hass.services.async_register("select", "select_option", select)
    assert await control.async_hardware_test_start() is None
    now = dt_util.now() + timedelta(seconds=10)
    for _ in range(8):
        await _looks(control, now, 1, step_s=1.0)
        now += timedelta(seconds=1)
        if control.executor.state.pending == "control_mode":
            break
    assert control.executor.state.pending == "control_mode" and hass.states.get(SWITCH).state == "on"
    export = control.export_executor
    held = export is not None and export.state.phase == "active" and hass.states.get(EXPORT).state == "0"
    deadline_s = 2.0
    battery_patch.patch(monkeypatch, "HAND_BACK_DEADLINE_S", deadline_s)
    battery_patch.patch(monkeypatch, "HAND_BACK_LOOK_S", 0.02)
    loop = asyncio.get_running_loop()
    began = loop.time()
    await control.async_hardware_test_stop("unload")  # the site's first step at a stop
    await control.async_shutdown()  # its second: the battery, then the export limit
    took = loop.time() - began
    assert hass.states.get(SWITCH).state == "off" and hass.states.get(CHARGE).state == "20.6"
    assert not held or hass.states.get(EXPORT).state == "11.5"
    assert took < deadline_s / 2, f"{took:.2f} s of a {deadline_s} s deadline: the test's step was waited for"
    assert held, "the export limit was not held in this setup: its part of the budget is not shown"
