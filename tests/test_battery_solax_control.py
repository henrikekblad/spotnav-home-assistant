"""SolaX Modbus's recipe against field reports: "Enabled No Discharge" in solax_modbus 2026.11.04 can import about the
sun's power from the grid while the battery charges (wills106/homeassistant-solax-modbus#2510, the loop targets the
house's load, not the grid's balance), so a hold seen charging from the grid is handed back."""

from __future__ import annotations

from custom_components.spotnav.battery.commands import SOLAX_CONTROL
from custom_components.spotnav.battery.executor import Executor
from tests.battery_control_fakes import SOLAX_STATES, T0, FakeBattery, events, run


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
