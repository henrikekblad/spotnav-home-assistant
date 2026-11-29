"""SolaX Modbus's recipe against field reports: "Enabled No Discharge" in solax_modbus 2026.11.04 can import about the
sun's power from the grid while the battery charges (wills106/homeassistant-solax-modbus#2510, the loop targets the
house's load, not the grid's balance), so a hold seen charging from the grid is handed back. And the trigger: the integration holds the values and sends
them on a button press, which has no read-back, so a press whose call failed is pressed again before a hand-back may
end."""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.spotnav.battery.commands import SOLAX_CONTROL
from custom_components.spotnav.battery.executor import BLOCKED_RESTORE_S, RESTORE_ATTEMPTS, RESTORE_RETRY_S, Executor
from tests.battery_control_fakes import SOLAX_STATES, T0, TICK, FakeBattery, events, run, written


def _solax() -> tuple[Executor, FakeBattery]:
    return Executor(SOLAX_CONTROL), FakeBattery(SOLAX_CONTROL, dict(SOLAX_STATES))


def test_the_solax_recipe_guards_its_hold_against_a_grid_charge() -> None:
    assert SOLAX_CONTROL.hold_grid_guard
    # A changed write path: every SolaX plant checks the recipe again.
    assert SOLAX_CONTROL.recipe_rev >= 2


def test_a_solax_hold_that_charges_from_the_grid_is_handed_back() -> None:
    executor, battery = _solax()
    now, _ = run(executor, battery, T0, 8, "hold")
    assert executor.state.phase == "active"
    # No Discharge with the battery charging 3 kW while the site imports 3.5 kW: the grid charges it.
    _now, results = run(executor, battery, now, 12, "hold", power_kw=3.0, grid_import_kw=3.5)
    assert [e["reason"] for e in events(results, "hand_back")] == ["not_obeyed:hold:charging"]


def test_a_solax_hold_that_stores_the_sun_is_kept() -> None:
    executor, battery = _solax()
    now, _ = run(executor, battery, T0, 8, "hold")
    # The battery charges 3 kW while the site exports: the sun's surplus, as No Discharge allows.
    _now, results = run(executor, battery, now, 12, "hold", power_kw=3.0, grid_import_kw=-0.5)
    assert not events(results, "hand_back") and executor.state.phase == "active"


# --- the trigger ---------------------------------------------------------------------------------------------------


def _looks(seconds: float) -> int:
    return int(seconds / TICK.total_seconds())


def _solax_charging() -> tuple[Executor, FakeBattery, Any]:
    """A 5 kW grid charge that runs: the inverter got it on the trigger."""
    executor, battery = _solax()
    now, _results = run(executor, battery, T0, 20, "grid_charge", 5.0)
    assert executor.state.phase == "active" and executor.state.pending is None
    assert battery.sent["power_control"] == "Enabled Battery Control" and battery.sent["active_power"] == "5000"
    return executor, battery, now


def _presses(results: list[Any]) -> int:
    return sum(1 for role, _value in written(results) if role == "trigger")


@pytest.mark.parametrize("how", ["raises", "times_out"])
def test_a_trigger_press_that_fails_in_a_hand_back_is_pressed_again_before_the_hand_back_ends(how: str) -> None:
    executor, battery, now = _solax_charging()
    setattr(battery, how, {"trigger"})
    now, results = run(executor, battery, now, 5, None)
    assert written(results)[:2] == [("power_control", "Disabled"), ("trigger", True)] and _presses(results) == 1
    assert battery.sent["power_control"] == "Enabled Battery Control", "the inverter never got the stop"
    assert not events(results, "handed_back") and executor.state.phase == "restoring"
    assert [event["why"] for event in events(results, "not_taken")] == ["call_timeout" if how == "times_out" else "service_failed"]
    setattr(battery, how, set())
    _now, results = run(executor, battery, now, 3, None)
    assert written(results) == [("trigger", True)], f"{RESTORE_RETRY_S[0]:.0f} s after the press that failed"
    assert battery.sent["power_control"] == "Disabled" and battery.sent["active_power"] == "0"
    assert [event["clean"] for event in events(results, "handed_back")] == [True]


def test_a_trigger_that_keeps_failing_is_pressed_as_often_as_any_restore_and_the_hand_back_never_ends_clean() -> None:
    executor, battery, now = _solax_charging()
    battery.raises = {"trigger"}
    results: list[Any] = []
    while executor.state.phase != "blocked":
        now, more = run(executor, battery, now, 1, None, failed=battery.failed)
        results += more
    assert _presses(results) == RESTORE_ATTEMPTS + 1 and len(results) <= _looks(sum(RESTORE_RETRY_S)) + 12
    assert executor.state.blocked == "restore_failed:trigger" and battery.sent["power_control"] == "Enabled Battery Control"
    assert not events(results, "handed_back") and executor.state.holds_snapshot
    now, results = run(executor, battery, now, _looks(BLOCKED_RESTORE_S) - 3, None)
    assert written(results) == []
    battery.raises = set()
    _now, results = run(executor, battery, now, 6, None)
    assert written(results) == [("trigger", True)] and battery.sent["power_control"] == "Disabled"
    assert executor.state.phase == "idle" and not executor.state.holds_snapshot


@pytest.mark.parametrize(("how", "reason"), [
    ("raises", "write_not_taken:trigger:service_failed"), ("times_out", "call_timeout:trigger"),
])
def test_a_start_whose_trigger_press_fails_is_a_call_that_failed_not_a_plant_that_did_nothing(how: str, reason: str) -> None:
    battery = FakeBattery(SOLAX_CONTROL, dict(SOLAX_STATES), **{how: {"trigger"}})
    executor = Executor(SOLAX_CONTROL)
    now, results = run(executor, battery, T0, 6, "grid_charge", 5.0)
    assert [event["reason"] for event in events(results, "hand_back")] == [reason]
    starts = [op for result in results for op in result.ops if op.role == "trigger" and not op.restore]
    assert len(starts) == 1, "a start is never repeated"
    setattr(battery, how, set())
    _now, results = run(
        executor, battery, now, _looks(RESTORE_RETRY_S[0]) + 6, "grid_charge", 5.0, failed=battery.failed,
        timed_out=battery.timed_out,
    )
    assert battery.sent["power_control"] == "Disabled" and executor.state.blocked == reason
    assert not any(event["reason"].startswith("no_effect") for event in events(results, "hand_back"))


def test_a_solax_hand_back_whose_presses_are_taken_presses_once() -> None:
    executor, battery, now = _solax_charging()
    _now, results = run(executor, battery, now, 8, None)
    assert written(results) == [
        ("power_control", "Disabled"), ("trigger", True), ("active_power", 0.0), ("autorepeat", 0.0),
    ]
    assert [event["clean"] for event in events(results, "handed_back")] == [True]


# --- a renewal's press that fails ----------------------------------------------------------------------------------


def _at_the_renewal(how: str) -> tuple[Executor, FakeBattery, Any, list[Any]]:
    """A grid charge up to its first renewal (a quarter of an hour in), whose press fails: the look that pressed."""
    executor, battery, now = _solax_charging()
    setattr(battery, how, {"trigger"})
    for _ in range(_looks(900.0)):
        now, results = run(executor, battery, now, 1, "grid_charge", 5.0)
        if _presses(results):
            assert events(results, "renew") or executor.state.phase == "active"
            return executor, battery, now, results
    raise AssertionError("no renewal was pressed")


def _again(executor: Executor, battery: FakeBattery, now: Any, looks: int) -> tuple[Any, list[Any]]:
    """The next looks, each told of the last one's failed calls."""
    results: list[Any] = []
    for _ in range(looks):
        now, more = run(executor, battery, now, 1, "grid_charge", 5.0, failed=battery.failed, timed_out=battery.timed_out)
        results += more
    return now, results


@pytest.mark.parametrize("how", ["raises", "times_out"])
def test_a_renewals_press_that_fails_is_pressed_again_at_the_next_look_and_the_charge_goes_on(how: str) -> None:
    executor, battery, now, _results = _at_the_renewal(how)
    setattr(battery, how, set())
    _now, results = _again(executor, battery, now, 6)
    assert written(results) == [("trigger", True)] and bool(results[0].ops), "pressed again in the very next look"
    assert not events(results, "hand_back") and executor.state.phase == "active" and executor.state.blocked is None
    assert battery.sent["power_control"] == "Enabled Battery Control"


@pytest.mark.parametrize(("how", "reason"), [
    ("raises", "write_not_taken:trigger:service_failed"), ("times_out", "call_timeout:trigger"),
])
def test_a_renewals_press_that_fails_three_times_within_a_minute_is_handed_back_as_a_call_that_failed(
    how: str, reason: str
) -> None:
    executor, battery, now, first = _at_the_renewal(how)
    _now, results = _again(executor, battery, now, 6)
    tries = [op for result in [*first, *results] for op in result.ops if op.role == "trigger" and not op.restore]
    assert len(tries) == 3
    began = next(index for index, result in enumerate(results) if events([result], "hand_back"))
    assert [event["reason"] for event in events(results, "hand_back")] == [reason] and (began + 1) * 10 <= 60
    # A quarter of an hour of the half-hour lease is still left when it is handed back.
    assert executor.watchdog_s >= 1800


def test_after_the_trigger_was_given_up_the_later_tries_send_disabled_whatever_the_integration_then_holds() -> None:
    """The press sends what the integration holds. By the time it is tried again (a quarter of an hour later, or after
    a restart of Home Assistant) the select may hold another value: it is read, and written again, before the press."""
    executor, battery, now = _solax_charging()
    battery.raises = {"trigger"}
    while executor.state.phase != "blocked":
        now, _results = run(executor, battery, now, 1, None, failed=battery.failed)
    assert executor.state.blocked == "restore_failed:trigger"
    battery.states["power_control"] = "Enabled Battery Control"
    battery.raises = set()
    _now, results = run(executor, battery, now, _looks(BLOCKED_RESTORE_S) + 6, None)
    assert written(results) == [("power_control", "Disabled"), ("trigger", True)]
    assert battery.sent["power_control"] == "Disabled" and battery.sent["active_power"] == "0"
    assert executor.state.phase == "idle" and not executor.state.holds_snapshot


# --- the press and the values it sends -------------------------------------------------------------------------------

NEAR = {"headroom_a": 0.5}


@pytest.mark.xfail(strict=True, reason="moves the press in three recorded SolaX scenarios (fuse_charge, restart_not_taken, restart_unread): the owner decides")
def test_in_a_fuse_hand_back_the_trigger_is_not_pressed_with_the_write_of_disabled() -> None:
    """The press sends what the integration holds. Pressed in the look that writes Disabled, it would send the charge
    again, for another half hour, where that write's call failed."""
    executor, battery, now = _solax_charging()
    battery.raises = {"power_control"}
    _now, results = run(executor, battery, now, 1, "grid_charge", 5.0, **NEAR)
    assert events(results, "hand_back")[0]["reason"] == "fuse_headroom"
    assert ("power_control", "Disabled") in written(results) and _presses(results) == 0
    assert [op.role for op in battery.writes].count("trigger") == 1, "the start's own press only"


def test_disabled_written_again_after_its_call_failed_is_sent_by_a_new_press() -> None:
    executor, battery, now = _solax_charging()
    battery.raises = {"power_control"}
    now, _results = run(executor, battery, now, 1, "grid_charge", 5.0, **NEAR)
    battery.raises = set()
    _now, results = run(executor, battery, now, 8, "self_consume", failed=battery.failed, **NEAR)
    assert ("power_control", "Disabled") in written(results) and _presses(results) >= 1
    assert battery.sent["power_control"] == "Disabled", "the inverter got the stop"
    assert executor.state.phase == "idle" and not executor.state.holds_snapshot


@pytest.mark.xfail(strict=True, reason="moves the press in three recorded SolaX scenarios (fuse_charge, restart_not_taken, restart_unread): the owner decides")
def test_a_normal_hand_back_whose_disabled_fails_does_not_press_before_it_is_written_again() -> None:
    executor, battery, now = _solax_charging()
    battery.raises = {"power_control"}
    now, results = run(executor, battery, now, 3, None)
    assert _presses(results) == 0
    battery.raises = set()
    _now, results = run(executor, battery, now, _looks(RESTORE_RETRY_S[0]) + 6, None, failed=battery.failed)
    assert written(results) == [
        ("power_control", "Disabled"), ("trigger", True), ("active_power", 0.0), ("autorepeat", 0.0),
    ]
    assert battery.sent["power_control"] == "Disabled" and executor.state.phase == "idle"


def test_a_normal_hand_back_whose_disabled_failed_presses_again_once_it_is_written_again() -> None:
    executor, battery, now = _solax_charging()
    battery.raises = {"power_control"}
    now, _results = run(executor, battery, now, 1, None)
    battery.raises = set()
    _now, results = run(executor, battery, now, _looks(RESTORE_RETRY_S[0]) + 8, None, failed=battery.failed)
    roles = [role for role, _value in written(results)]
    assert roles.index("power_control") < len(roles) - 1 - roles[::-1].index("trigger"), "a press after Disabled"
    assert battery.sent["power_control"] == "Disabled" and executor.state.phase == "idle"
    assert [event["clean"] for event in events(results, "handed_back")] == [True]
