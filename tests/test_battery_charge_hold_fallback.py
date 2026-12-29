"""The plan's grid charge that cannot run at the least rate is held, not handed back (issue 39): handed back, a Solis
covers the house, and a car charging behind the meter, from the battery in the hour the plan charges it. The hold's own
fuse rules still judge it (`executor.hold_headroom_ok`, its peak cover), and the shell allows the fallback only for the
plan's own slot with a hold allowed (`ExecInputs.hold_fallback`)."""

from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.spotnav.battery.commands import SOLIS_RC_STOP
from custom_components.spotnav.battery.executor import HEADROOM_MARGIN_A, RATE_UP_DWELL_S
from custom_components.spotnav.battery.gate import MIN_RATE_KW, restricted
from tests.battery_control_fakes import T0, TICK, events, written
from tests.test_battery_solis_control import _plant, _run

#: A site whose charge keeps a reaction margin over the hold's (`ExecInputs.charge_margin_a`): at 3 A of headroom the
#: running 1 kW charge has no least rate left, while a hold still keeps its start margin (`HEADROOM_MARGIN_A`).
TIGHT = {"charge_margin_a": 4.5, "headroom_a": 3.0}


def _charging(**plant_kwargs):
    executor, plant = _plant(bms_kw=10.0, **plant_kwargs)
    now, _results = _run(executor, plant, T0, 8, "grid_charge", 1.0, hold_fallback=True)
    assert executor.state.phase == "active" and executor.state.action == "grid_charge"
    return executor, plant, now


def test_a_charge_the_fuse_leaves_too_little_for_is_held_not_handed_back() -> None:
    executor, plant, now = _charging()
    _now, results = _run(executor, plant, now, 6, "grid_charge", 1.0, **TIGHT, hold_fallback=True)
    assert events(results, "hand_back") == []
    assert events(results, "charge_held")[0]["reason"] == "hold"
    assert executor.state.phase == "active" and executor.state.action == "hold"
    assert executor.state.target["rc_force"] == "charge:0" and ("charge_power", 0.0) in written(results)


def test_without_the_fallback_the_charge_is_handed_back_as_before() -> None:
    executor, plant, now = _charging()
    _now, results = _run(executor, plant, now, 6, "grid_charge", 1.0, **TIGHT)
    assert events(results, "hand_back")[0]["reason"] == "fuse_headroom"
    assert executor.state.action != "hold"


def test_a_near_fuse_is_still_handed_back_for_the_battery_to_cover_the_peak() -> None:
    executor, plant, now = _charging()
    _now, results = _run(executor, plant, now, 4, "grid_charge", 1.0, headroom_a=0.5, hold_fallback=True)
    assert events(results, "hand_back")[0]["reason"] == "fuse_headroom"
    assert ("rc_force", SOLIS_RC_STOP) in written(results)
    assert events(results, "charge_held") == []


def test_a_charge_that_yields_to_a_held_car_is_held() -> None:
    """The issue's evening: the car charges at 11 kW and the battery yields its charge to it; at nothing left the
    battery is held, so the car takes the grid and not the battery."""
    executor, plant, now = _charging()
    held = {"car_first": True, "car_held": True, "grid_import_kw": 12.0, "hold_fallback": True}
    _now, results = _run(executor, plant, now, 20, "grid_charge", 0.55, **held)
    assert events(results, "hand_back") == []
    assert executor.state.action == "hold" and plant.power_kw() >= 0.0


def test_the_charge_comes_back_once_the_room_does_after_the_dwell() -> None:
    executor, plant, now = _charging()
    now, _results = _run(executor, plant, now, 3, "grid_charge", 1.0, **TIGHT, hold_fallback=True)
    assert executor.state.action == "hold"
    held_at = executor.state.rate_changed_at
    assert held_at is not None
    looks = int((held_at + timedelta(seconds=RATE_UP_DWELL_S) - now) / TICK) - 1
    assert looks > 0
    now, _results = _run(executor, plant, now, looks, "grid_charge", 1.0, hold_fallback=True)
    assert executor.state.action == "hold", "a room that wobbles round the least rate does not switch at every look"
    _now, results = _run(executor, plant, held_at + timedelta(seconds=RATE_UP_DWELL_S), 3, "grid_charge", 1.0,
                         hold_fallback=True)
    assert executor.state.action == "grid_charge" and events(results, "change")


def test_a_charge_that_cannot_start_starts_as_a_hold() -> None:
    """From idle, a charge that would yield all of itself to a held car starts as a hold (the hold's own start rule:
    the room left once the battery stops covering the house)."""
    executor, plant = _plant(bms_kw=10.0)
    held = {"car_first": True, "car_held": True, "grid_import_kw": 12.0, "hold_fallback": True}
    _now, results = _run(executor, plant, T0, 8, "grid_charge", 1.0, **held)
    assert events(results, "enter")[0]["reason"] == "hold"
    assert executor.state.phase == "active" and executor.state.action == "hold"


def test_the_fuse_margin_and_the_least_rate_agree() -> None:
    # Under the default margin a running charge loses its least rate only where a hold could not start either: near
    # the fuse the battery is handed back and covers the peak.
    assert HEADROOM_MARGIN_A >= 2.0


# --- the shell's slot ----------------------------------------------------------------------------------------------


def test_the_plans_charge_under_a_cap_with_no_least_rate_is_a_hold_where_one_is_allowed() -> None:
    slot = ("grid_charge", 3.0, None)
    both = {"grid_charge", "hold"}
    assert restricted(slot, both, 0.3) == (("hold", 0.0, None), "grid_charge_cap")
    assert restricted(slot, {"grid_charge"}, 0.3) == (("self_consume", 0.0, None), "grid_charge_cap")
    # A hold that itself charges at the plant's fixed rate (a Tesla without its switch) is no hold under the cap.
    assert restricted(slot, both, 0.3, hold_charges=True) == (("self_consume", 0.0, None), "grid_charge_cap")
    # A small plan under such a cap: held too (the executor would refuse it).
    assert restricted(("grid_charge", 0.2, None), both, 0.3) == (("hold", 0.0, None), "grid_charge_cap")
    # A cap with room is unchanged.
    assert restricted(slot, both, 2.0) == (("grid_charge", 2.0, None), "grid_charge_cap")
    assert restricted(("grid_charge", 0.2, None), both, 2.0) == (("grid_charge", MIN_RATE_KW, None), None)
    # A sale's cap still hands back.
    assert restricted(("export_discharge", 3.0, None), {"export_discharge", "hold"}, None, 0.3) == (
        ("self_consume", 0.0, None), "export_fuse_cap"
    )


@pytest.mark.parametrize(("hold_charges", "expected"), [(False, "hold"), (True, "self_consume")])
def test_a_fixed_rate_charge_over_the_cap_is_held_unless_the_hold_itself_charges(hold_charges: bool, expected: str) -> None:
    got, why = restricted(("grid_charge", 5.0, None), {"grid_charge", "hold"}, 4.0, None, 5.0, hold_charges=hold_charges)
    assert got == (expected, 0.0, None) and why == "grid_charge_cap_fixed"


def test_a_hold_the_plans_cap_made_waits_the_same_dwell_before_the_charge() -> None:
    """The shell held the plan's charge under its cap (`hold_fallback` with a hold): a cap that comes back over the
    least rate a look later does not start the charge at once, so a cap that wobbles does not switch the plant at
    every look and spend its writes."""
    executor, plant = _plant(bms_kw=10.0)
    now, results = _run(executor, plant, T0, 4, "hold", hold_fallback=True)
    assert executor.state.action == "hold" and events(results, "charge_held")
    held_at = executor.state.rate_changed_at
    assert held_at is not None
    looks = int((held_at + timedelta(seconds=RATE_UP_DWELL_S) - now) / TICK) - 1
    assert looks > 0
    now, _results = _run(executor, plant, now, looks, "grid_charge", 1.0, hold_fallback=True)
    assert executor.state.action == "hold"
    _now, _results = _run(executor, plant, held_at + timedelta(seconds=RATE_UP_DWELL_S), 3, "grid_charge", 1.0,
                          hold_fallback=True)
    assert executor.state.action == "grid_charge"


def test_a_planned_hold_is_no_held_charge() -> None:
    executor, plant = _plant(bms_kw=10.0)
    now, results = _run(executor, plant, T0, 4, "hold")
    assert events(results, "charge_held") == []
    _now, _results = _run(executor, plant, now, 3, "grid_charge", 1.0, hold_fallback=True)
    assert executor.state.action == "grid_charge", "the plan's own hold to its charge waits no dwell"
