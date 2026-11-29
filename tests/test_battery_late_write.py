"""A write to the battery that lands after SpotNav gave it up (`ExecState.late`): the value found is written back, once,
before anything new is taken over and with control off too, so SpotNav's value never becomes the plant's own. Every
write goes to a fake plant; nothing reaches a device."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.battery.commands import (
    ACTION_CURTAIL_EXPORT,
    HUAWEI_CONTROL,
    SIGENERGY_EXPORT_CONTROL,
    VICTRON_CONTROL,
    service_call,
)
from custom_components.spotnav.battery.executor import CALL_TIMEOUT_BLOCK_S, ExecInputs, ExecState, Executor, RoleRead
from custom_components.spotnav.battery.executor.const import LATE_S, LATE_UNREAD_S
from custom_components.spotnav.battery.executor.state import LateRow
from custom_components.spotnav.battery.ledger import READBACK_DEADLINE_S
from custom_components.spotnav.battery.shadow import MIN_DIVERGENCE_S
from tests import battery_patch
from tests.battery_control_fakes import HUAWEI_STATES, SIGENERGY_STATES, T0, TICK, FakeBattery, events, inputs, run, written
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


def _again(executor: Executor, now: Any) -> Executor:
    """The executor after a restart at [now], from what was stored."""
    again = Executor(executor.control, state=ExecState.from_dict(executor.state.as_dict()))
    again.restart(now)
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
    assert battery.states[LIMIT] == "23.04" and LIMIT not in executor.state.late


@pytest.mark.parametrize("at", ["pending", "given_up"])
def test_a_restart_remembers_what_may_land(at: str) -> None:
    if at == "pending":
        executor, battery = _sigenergy(drops={LIMIT})
        result = executor.step(inputs(battery, T0, "hold"))
        assert result.persist_first and executor.state.unshown == (LIMIT,)
        now = T0 + TICK
    else:
        executor, battery, now = _given_up()
    again = _again(executor, now)
    now, results = run(again, battery, now, 6, None)
    assert LIMIT in again.state.late
    battery.drops = set()
    battery.states[LIMIT] = "0"
    run(again, battery, now, 10, None)
    assert battery.states[LIMIT] == "23.04"


def test_what_landed_while_home_assistant_was_down_is_judged_at_the_first_look() -> None:
    executor, battery, now = _given_up()
    later = now + timedelta(seconds=LATE_S * 5)
    again = _again(executor, later)
    battery.states[LIMIT] = "0"
    run(again, battery, later, 10, None)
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
    now, _results = run(executor, battery, now, int(MIN_DIVERGENCE_S / TICK.total_seconds()) + 3, None)
    assert executor.state.late == {}
    battery.states[LIMIT] = "0"
    _now, results = run(executor, battery, now, 20, None)
    assert written(results) == []


def test_one_odd_reading_does_not_end_the_watch() -> None:
    executor, battery, now = _given_up()
    battery.states[LIMIT] = "5"
    now, _results = run(executor, battery, now, 1, None)
    battery.states[LIMIT] = "23.04"
    now, _results = run(executor, battery, now, 60, None)
    battery.states[LIMIT] = "0"
    run(executor, battery, now, 10, None)
    assert battery.states[LIMIT] == "23.04"


def test_after_its_time_the_same_value_is_someones_choice_also_under_an_action() -> None:
    executor, battery, now = _given_up()
    later = now + timedelta(seconds=LATE_S + 60)
    battery.states[LIMIT] = "0"
    _now, results = run(executor, battery, later, 20, None)
    assert written(results) == [] and executor.state.late == {}
    executor, battery, now = _given_up()
    executor.reset()
    now, _results = run(executor, battery, now, 40, "grid_charge", 2.0)
    now, _results = run(executor, battery, now + timedelta(seconds=LATE_S), 2, "grid_charge", 2.0)
    battery.states[LIMIT] = "0"  # set by someone in the third hour
    now, _results = run(executor, battery, now, 3, "grid_charge", 2.0)
    run(executor, battery, now, 40, None)
    assert battery.states[LIMIT] == "0"


def test_what_landed_in_time_under_an_action_is_set_back_however_long_that_runs() -> None:
    executor, battery, now = _given_up()
    executor.reset()
    now, _results = run(executor, battery, now, 40, "grid_charge", 2.0)
    battery.states[LIMIT] = "0"
    now, _results = run(executor, battery, now, 1, "grid_charge", 2.0)
    assert executor.state.late[LIMIT].seen and ExecState.from_dict(executor.state.as_dict()).late[LIMIT].seen
    run(executor, battery, now + timedelta(seconds=3 * LATE_S), 40, None)
    assert battery.states[LIMIT] == "23.04"


def test_a_role_that_cannot_be_read_is_watched_a_day_at_most_and_not_stored_at_every_look() -> None:
    executor, battery, now = _given_up()
    battery.states[LIMIT] = "unavailable"
    stored = set()
    for _look in range(30):
        now, _results = run(executor, battery, now, 1, None)
        stored.add(str(executor.state.as_dict()["late"]))
    assert len(stored) == 1
    start = executor.state.late[LIMIT].since
    while now - start < timedelta(seconds=LATE_UNREAD_S - 600):
        now, _results = run(executor, battery, now + timedelta(minutes=20), 1, None)
    assert LIMIT in executor.state.late
    battery.states[LIMIT] = "0"
    again = _again(executor, now)
    run(again, battery, now, 10, None)
    assert battery.states[LIMIT] == "23.04", "it reads again with the write landed"
    battery.states[LIMIT] = "unavailable"
    run(executor, battery, start + timedelta(seconds=LATE_UNREAD_S + 2 * LATE_S), 1, None)
    assert executor.state.late == {}


def test_a_newer_write_that_reads_back_ends_the_watch_of_the_older() -> None:
    executor, battery, now = _given_up()
    executor.reset()
    now, _results = run(executor, battery, now, 40, "hold")
    assert executor.state.phase == "active" and executor.state.late == {} and executor.state.unshown == ()


def test_a_newer_write_of_another_value_leaves_the_older_watched() -> None:
    """The older may still land after it (a cloud that delivers out of order)."""
    executor, battery, now = _given_up()
    executor.reset()
    row = executor.state.late[LIMIT]
    executor.state = replace(executor.state, late={LIMIT: replace(row, wrote=5.0)})
    now, _results = run(executor, battery, now, 40, "hold")
    assert executor.state.phase == "active" and executor.state.late[LIMIT].wrote == 5.0
    now, _results = run(executor, battery, now, 40, None)
    battery.states[LIMIT] = "5"
    run(executor, battery, now, 10, None)
    assert battery.states[LIMIT] == "23.04" and executor.state.late == {}


def _seen_then_unavailable() -> tuple[Executor, FakeBattery, Any]:
    executor, battery, now = _given_up()
    executor.reset()
    now, _results = run(executor, battery, now, 40, "grid_charge", 2.0)
    battery.states[LIMIT] = "0"
    now, _results = run(executor, battery, now, 1, "grid_charge", 2.0)
    assert executor.state.late[LIMIT].seen
    battery.states[LIMIT] = "unavailable"
    now, _results = run(executor, battery, now, 40, None)
    assert executor.state.late[LIMIT].seen
    return executor, battery, now


def test_what_landed_under_an_action_and_then_cannot_be_read_is_watched_a_day_at_most() -> None:
    executor, battery, now = _seen_then_unavailable()
    run(executor, battery, now + timedelta(seconds=LATE_UNREAD_S + LATE_S), 1, None)
    assert executor.state.late == {}


def test_what_landed_under_a_long_action_outlasts_a_short_time_unread() -> None:
    """The day is counted from when the role was last read, not from when it was first watched."""
    executor, battery, now = _given_up()
    executor.reset()
    now, _results = run(executor, battery, now, 40, "grid_charge", 2.0)
    battery.states[LIMIT] = "0"
    now, _results = run(executor, battery, now, 1, "grid_charge", 2.0)
    now += timedelta(seconds=2 * LATE_UNREAD_S)
    battery.states[LIMIT] = "unavailable"
    now, _results = run(executor, battery, now, 3, "grid_charge", 2.0)
    battery.states[LIMIT] = "0"
    run(executor, battery, now, 60, None)
    assert battery.states[LIMIT] == "23.04"


def _victron_row(found: float, reads_w: str) -> tuple[Executor, ExecInputs]:
    """Victron's discharge limit (step 50 W, -1 is no limit and 0 none at all), 0 written and never shown."""
    executor = Executor(VICTRON_CONTROL)
    read = RoleRead(entity_id="number.victron", state=reads_w, found=True, enabled=True, step=50.0, device_id="DEVICE")
    row = LateRow(str(found), found, 0.0, "number.victron", T0, T0 + timedelta(seconds=LATE_S))
    executor.state = replace(executor.state, late={"discharge_power": row})
    _other, battery = _sigenergy()
    return executor, replace(inputs(battery, T0 + TICK, None), reads={"discharge_power": read})


def test_victrons_no_limit_is_not_a_late_0() -> None:
    executor, look = _victron_row(-1.0, "-1")
    assert executor._late(look) == [] and "discharge_power" in executor.state.late, "found, not landed: still watched"
    executor, look = _victron_row(5000.0, "-1")
    assert executor._late(look) == [] and not executor.state.holds_snapshot, "someone's -1 is not written over"
    executor, look = _victron_row(-1.0, "0")
    assert executor._late(look)[0]["kind"] == "late_write"


def test_what_landed_is_over_once_its_restore_reads_back() -> None:
    """Also for a role that reads only while an action or a hand-back runs (idle as its switch is off): it is never
    both free and readable, so nothing else would end the watch."""
    executor, battery, now = _given_up()
    executor.reset()
    row = replace(executor.state.late[LIMIT], wrote=5.0, seen=True)
    now, _results = run(executor, battery, now, 40, "hold")
    assert executor.state.phase == "active" and LIMIT in executor.state.written
    executor.state = replace(executor.state, late={LIMIT: row})
    _now, results = run(executor, battery, now, 40, None)
    assert events(results, "handed_back")[0]["clean"] is True and executor.state.late == {}


def test_a_block_for_a_change_outside_stays_for_the_person() -> None:
    executor, battery, now = _given_up()
    executor.state = replace(executor.state, blocked=f"changed_outside_spotnav:{LIMIT}", given_up=(LIMIT,))
    battery.states[LIMIT] = "0"
    run(executor, battery, now, 10, "hold")
    assert battery.states[LIMIT] == "23.04"
    assert executor.state.phase == "blocked" and executor.state.blocked == f"changed_outside_spotnav:{LIMIT}"


def test_a_hand_back_with_a_write_that_may_still_land_is_not_clean() -> None:
    executor, battery = _sigenergy(drops={LIMIT})
    now, _results = run(executor, battery, T0, 2, "hold")
    _now, results = run(executor, battery, now, GIVE_UP, None)
    assert LIMIT in executor.state.late and [event["clean"] for event in events(results, "handed_back")] == [False]


def test_a_forced_charge_through_a_device_service_that_starts_late_is_stopped() -> None:
    """Huawei: the stop is a service call for the battery's device, which the watch must know too."""
    battery = FakeBattery(HUAWEI_CONTROL, dict(HUAWEI_STATES), times_out={"forcible"})
    executor = Executor(HUAWEI_CONTROL)
    now, results = run(executor, battery, T0, 12, "grid_charge", 3.0)
    charge = next(op for result in results for op in result.ops if op.role == "forcible" and not op.restore)
    assert charge.device_id == "DEVICE" and "forcible" in executor.state.late
    battery.times_out = set()
    battery.apply(charge)  # the call given up on takes effect
    assert battery.states["forcible"].startswith("Charging")
    _now, results = run(executor, battery, now, 10, None)
    stop = next(op for result in results for op in result.ops if op.role == "forcible")
    assert stop.restore and stop.device_id == "DEVICE" and battery.states["forcible"] == "Stopped"
    role = HUAWEI_CONTROL.role("forcible")
    assert service_call(stop.method, stop.entity_id, stop.value, device_id=stop.device_id, services=role.services)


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
    assert executor.found_states()[executor.state.late[LIMIT].entity_id] == "23.04"


def test_writes_that_read_back_leave_nothing_to_watch_nor_anything_new_in_the_store() -> None:
    executor, battery = _sigenergy()
    now, _results = run(executor, battery, T0, 10, "hold")
    assert executor.state.phase == "active" and executor.state.unshown == ()
    run(executor, battery, now, 20, None)
    assert executor.state.phase == "idle" and executor.state.late == {}
    assert not {"unshown", "late"} & set(executor.state.as_dict())


@pytest.mark.parametrize("stored", [{"late": {LIMIT: ["23.04", 23.04, 0.0, "number.x"]}}, {"late": {LIMIT: ["23.04", 23.04, 0.0, "number.x", "never", "never", False]}}, {"unshown": 3}])
def test_a_broken_record_is_left_out(stored: dict[str, Any]) -> None:
    state = ExecState.from_dict({"phase": "idle", **stored})
    assert state.late == {} and state.unshown == ()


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




async def test_a_write_with_no_call_for_it_is_not_taken_and_the_look_goes_on(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, hass_storage: dict[str, Any]
) -> None:
    site, controller, plant = await _site(hass, monkeypatch, hass_storage)
    control = await _started(hass, site, controller, plan_source=_hold)

    def none(*_args: Any, **_kwargs: Any) -> Any:
        raise ValueError("no service call")

    battery_patch.patch(monkeypatch, "service_call", none)
    now = dt_util.now()
    for index in range(3):
        await control.async_look(now + timedelta(seconds=10 * index))
    assert plant.calls == [] and any(row["kind"] == "service_failed" for row in control.log)
    assert control._failed_looks == 0
