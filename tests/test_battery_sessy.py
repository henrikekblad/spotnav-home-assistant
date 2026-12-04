"""Sessy, read only, through `sessy` (PimDoos/ha-sessy `d9d908d`, 1.0.6): unique ids `sessy-<dongle serial>-sensor-<name>`.

The registry is the fixture `sessy` in `tests/fixtures/battery/brands.json`.
"""

from __future__ import annotations

import pytest

from custom_components.spotnav.battery import commands
from custom_components.spotnav.battery.adapters import SESSY, adapter_for
from custom_components.spotnav.battery.coexist import coexistence_for

from tests.test_battery_facts import _facts
from tests.test_site_detection import Registry

SERIAL = "ab12cd34"


def test_sessy_is_read_only() -> None:
    assert adapter_for("sessy", "Sessy") is SESSY
    assert all(control.brand != "sessy" for control in commands.CONTROLS)
    assert SESSY.hold is None and SESSY.grid_charge is None


def test_the_level_the_floor_and_the_counters_are_read_and_the_size_and_ratings_learnt() -> None:
    facts = _facts("sessy")

    assert facts.brand == "sessy"
    assert facts.soc_pct == 64.0 and facts.sources["soc"] == "sensor.sessy_battery_ab12_state_of_charge"
    assert facts.reserve_soc_pct == 10.0
    assert facts.charged_total_kwh == pytest.approx(1250.0) and facts.discharged_total_kwh == pytest.approx(1100.0)
    # The maximum and minimum power numbers are the person's settings, not the unit's rating.
    assert facts.capacity_kwh is None and facts.rated_charge_kw is None and facts.rated_discharge_kw is None


def test_only_null_on_the_meter_leaves_the_battery_free() -> None:
    assert _facts("sessy").management.state == "free"
    for strategy in ("roi", "eco", "sessy_connect", "api", "idle"):
        facts = _facts("sessy", **{"select.sessy_battery_ab12_power_strategy": {"state": strategy}})
        assert facts.management.state == "self_managed", strategy
        assert facts.management.reason == f"power strategy:{strategy}"


def test_without_the_strategy_the_mode_is_unknown() -> None:
    facts = _facts("sessy", **{"select.sessy_battery_ab12_power_strategy": {"state": "unavailable"}})

    assert facts.management.state == "unknown"


def test_the_battery_power_is_discharge_positive_and_the_meters_powers_are_not_it() -> None:
    r = Registry()
    r.device("sb", model="Sessy Battery", manufacturer="Sessy", entry="es")
    for key in ("sensor-power", "sensor-chargepower", "sensor-dischargepower", "sensor-p1power", "sensor-modbustotalpower"):
        r.add("sessy", f"sessy_{key}", f"sessy-{SERIAL}-{key}", device_class="power", unit="W", device="sb", entry="es")

    [battery] = r.detect().batteries

    assert battery.entity_id == "sensor.sessy_sensor-power"
    assert battery.inverted is True and battery.discharge_entity_id is None


def test_the_coexistence_row_names_sessys_own_schedule() -> None:
    row = coexistence_for(brand="sessy")
    assert row is not None and coexistence_for(platform="sessy") is row
    assert "Dynamic" in row.own_optimiser and row.watch_only
