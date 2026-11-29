"""A write to the battery that lands after SpotNav gave it up (`ExecState.late`): the value found is written back, once,
before anything new is taken over and with control off too, so SpotNav's value never becomes the plant's own. Every
write goes to a fake plant; nothing reaches a device."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.battery.commands import ACTION_CURTAIL_EXPORT, SIGENERGY_EXPORT_CONTROL
from custom_components.spotnav.battery.executor import CALL_TIMEOUT_BLOCK_S, ExecState, Executor
from custom_components.spotnav.battery.executor.const import LATE_S
from custom_components.spotnav.battery.ledger import READBACK_DEADLINE_S
from tests import battery_patch
from tests.battery_control_fakes import SIGENERGY_STATES, T0, TICK, FakeBattery, events, inputs, run, written
from tests.test_battery_control import CHARGE, _hold, _options, _site, _started
from tests.test_battery_executor import _sigenergy

GIVE_UP = int(READBACK_DEADLINE_S / TICK.total_seconds()) + 6
LIMIT = "discharge_limit"


def _given_up() -> tuple[Executor, FakeBattery, Any]:
    """A hold whose first write (the discharge limit at 0) never read back: handed back, blocked, still 23.04."""
    executor, battery = _sigenergy(drops={LIMIT})
    now, results = run(executor, battery, T0, GIVE_UP, "hold")
    assert written(results) == [(LIMIT, 0.0)] and executor.state.phase == "blocked"
    assert battery.states[LIMIT] == "23.04" and not executor.state.holds_snapshot
    battery.drops = set()
    return executor, battery, now


def _again(executor: Executor) -> Executor:
    """The executor after a restart, from what was stored."""
    again = Executor(executor.control, state=ExecState.from_dict(executor.state.as_dict()))
    again.restart(T0)
    return again


def test_a_limit_that_lands_late_is_set_back_and_never_found_as_the_plants_own() -> None:
    executor, battery, now = _given_up()
    battery.states[LIMIT] = "0"
    now, results = run(executor, battery, now, 10, "hold")
    assert written(results) == [(LIMIT, 23.04)] and battery.states[LIMIT] == "23.04"
    assert events(results, "late_write")[0]["reason"] == LIMIT
    assert executor.state.phase == "blocked" and executor.state.blocked.startswith("write_not_taken"), "still blocked"
    executor.reset()
    now, _results = run(executor, battery, now, 40, "hold")
    assert executor.state.phase == "active" and executor.state.restore_values[LIMIT] == 23.04
    run(executor, battery, now, 40, None)
    assert battery.states[LIMIT] == "23.04"


def test_a_call_given_up_on_that_lands_is_set_back_before_the_block_clears() -> None:
    executor, battery = _sigenergy(times_out={LIMIT})
    now, _results = run(executor, battery, T0, 6, "hold")
    assert executor.state.blocked == f"call_timeout:{LIMIT}"
    battery.times_out = set()
    battery.states[LIMIT] = "0"
    now, _results = run(executor, battery, now, 2 * int(CALL_TIMEOUT_BLOCK_S / TICK.total_seconds()), "hold")
    assert executor.state.phase == "active" and executor.state.restore_values[LIMIT] == 23.04
    run(executor, battery, now, 40, None)
    assert battery.states[LIMIT] == "23.04"


def test_a_write_that_lands_as_the_block_clears_is_set_back_before_the_next_start() -> None:
    executor, battery, now = _given_up()
    executor.reset()
    battery.states[LIMIT] = "0"
    result = executor.step(inputs(battery, now, "hold"))
    assert [(op.role, op.value, op.restore) for op in result.ops] == [(LIMIT, 23.04, True)]


@pytest.mark.parametrize("when", ["during", "after"])
def test_a_write_that_lands_during_or_after_the_next_action_is_set_back(when: str) -> None:
    """During it the value reads as someone else's change, and the role is given up: it is SpotNav's own all the same."""
    executor, battery, now = _given_up()
    executor.reset()
    now, _results = run(executor, battery, now, 40, "grid_charge", 2.0)
    assert executor.state.phase == "active" and LIMIT in executor.state.late
    if when == "during":
        battery.states[LIMIT] = "0"
        now, _results = run(executor, battery, now, 40, "grid_charge", 2.0)
    now, _results = run(executor, battery, now, 40, None)
    if when == "after":
        assert executor.state.phase == "idle" and LIMIT in executor.state.late, "watched through the action"
        battery.states[LIMIT] = "0"
        now, _results = run(executor, battery, now, 10, None)
    assert battery.states[LIMIT] == "23.04" and executor.state.phase == "idle" and executor.state.given_up == ()


@pytest.mark.parametrize("at", ["pending", "given_up"])
def test_a_restart_remembers_what_may_land(at: str) -> None:
    if at == "pending":
        executor, battery = _sigenergy(drops={LIMIT})
        result = executor.step(inputs(battery, T0, "hold"))
        assert result.persist_first and executor.state.unshown == (LIMIT,)
        now = T0 + TICK
    else:
        executor, battery, now = _given_up()
    again = _again(executor)
    now, results = run(again, battery, now, 6, None)
    assert LIMIT in again.state.late
    battery.drops = set()
    battery.states[LIMIT] = "0"
    run(again, battery, now, 10, None)
    assert battery.states[LIMIT] == "23.04"


def test_what_landed_while_home_assistant_was_down_is_judged_at_the_first_look() -> None:
    executor, battery, now = _given_up()
    again = _again(executor)
    battery.states[LIMIT] = "0"
    run(again, battery, now + timedelta(seconds=LATE_S * 5), 10, None)
    assert battery.states[LIMIT] == "23.04"


def test_set_back_once_and_never_over_someone_elses_value() -> None:
    executor, battery, now = _given_up()
    battery.states[LIMIT] = "0"
    now, _results = run(executor, battery, now, 10, None)
    battery.states[LIMIT] = "0"  # chosen again by someone: theirs
    now, results = run(executor, battery, now, 20, None)
    assert written(results) == [] and battery.states[LIMIT] == "0"
    executor, battery, now = _given_up()
    battery.states[LIMIT] = "5"
    now, _results = run(executor, battery, now, 2, None)
    assert executor.state.late == {}
    battery.states[LIMIT] = "0"
    _now, results = run(executor, battery, now, 20, None)
    assert written(results) == []


def test_the_watch_ends_after_its_time_but_not_while_the_role_cannot_be_read() -> None:
    executor, battery, now = _given_up()
    ended = now + timedelta(seconds=LATE_S + 60)
    now, _results = run(executor, battery, ended, 2, None)
    assert executor.state.late == {} and executor.state.late_until is None
    executor, battery, now = _given_up()
    battery.states[LIMIT] = "unavailable"
    now, _results = run(executor, battery, now + timedelta(seconds=LATE_S + 60), 2, None)
    assert LIMIT in executor.state.late
    battery.states[LIMIT] = "0"
    run(executor, battery, now, 10, None)
    assert battery.states[LIMIT] == "23.04"


def test_remote_ems_that_turns_on_late_is_turned_off() -> None:
    """A role handed back to the brand's normal value (not one found): the switch that takes the plant over."""
    executor, battery = _sigenergy(drops={"remote_ems"})
    now, _results = run(executor, battery, T0, 3 * GIVE_UP, "hold")
    assert executor.state.phase == "blocked" and battery.states[LIMIT] == "23.04" and "remote_ems" in executor.state.late
    battery.drops = set()
    battery.states["remote_ems"] = "on"
    battery.states["control_mode"] = "Maximum Self Consumption"
    run(executor, battery, now, 10, None)
    assert battery.states["remote_ems"] == "off"


def test_the_facts_read_the_value_found_while_a_late_write_stands() -> None:
    executor, battery, _now = _given_up()
    assert executor.found_states()[executor.state.late[LIMIT][3]] == "23.04"


def test_writes_that_read_back_leave_nothing_to_watch_nor_anything_new_in_the_store() -> None:
    executor, battery = _sigenergy()
    now, _results = run(executor, battery, T0, 10, "hold")
    assert executor.state.phase == "active" and executor.state.unshown == ()
    run(executor, battery, now, 20, None)
    assert executor.state.phase == "idle" and executor.state.late == {}
    assert not {"unshown", "late", "late_until"} & set(executor.state.as_dict())


@pytest.mark.parametrize("stored", [{"late": {LIMIT: ["23.04", 23.04, 0.0, "number.x"]}}, {"late": [], "late_until": "never"}, {"unshown": 3}])
def test_a_broken_record_is_left_out(stored: dict[str, Any]) -> None:
    state = ExecState.from_dict({"phase": "idle", **stored})
    assert state.late == {} and state.late_until is None and state.unshown == ()


def test_an_export_limit_of_0_that_lands_late_is_set_back() -> None:
    control = SIGENERGY_EXPORT_CONTROL
    role = control.roles[0].name
    battery = FakeBattery(control, {**SIGENERGY_STATES, role: "13.2"}, drops={role})
    executor = Executor(control)
    now, _results = run(executor, battery, T0, GIVE_UP, ACTION_CURTAIL_EXPORT)
    assert executor.state.phase == "blocked" and role in executor.state.late
    battery.drops = set()
    battery.states[role] = "0"
    run(executor, battery, now, 10, None)
    assert battery.states[role] == "13.2"


# --- the whole control in Home Assistant ----------------------------------------------------------------------------


async def test_a_call_given_up_on_that_lands_with_control_turned_off_is_set_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    """Both the hold's write and its hand-back were given up on; then control is turned off and the write lands."""
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    battery_patch.patch(monkeypatch, "CALL_TIMEOUT_S", 0.05)
    plant.hangs = True
    control = await _started(hass, site, controller, plan_source=_hold)
    found = hass.states.get(CHARGE).state
    now = dt_util.now()
    for index in range(4):
        await control.async_look(now + timedelta(seconds=10 * index))
    assert control.executor.state.blocked == "call_timeout:charge_limit"
    plant.hangs = False
    _options(hass, site, enabled=False, shadow_only=False)
    for index in range(4, 40):
        await control.async_look(now + timedelta(seconds=10 * index))
    assert not control.executor.state.holds_snapshot and "charge_limit" in control.executor.state.late
    old = hass.states.get(CHARGE)
    hass.states.async_set(CHARGE, "0", dict(old.attributes))
    for index in range(40, 50):
        await control.async_look(now + timedelta(seconds=10 * index))
    back = hass.states.get(CHARGE).state
    assert float(back) == (20.6 if found == "unknown" else float(found))
    assert any(row["kind"] == "late_write" for row in control.log)


