"""VARTA, read only, through `varta_storage` (Vip0r/varta_storage `acc0f7c`, 0.1.9): unique ids `<serial>-<key>`.

The registry is the fixture `varta` in `tests/fixtures/battery/brands.json`.
"""

from __future__ import annotations

import pytest

from custom_components.spotnav.battery import commands
from custom_components.spotnav.battery.adapters import VARTA, adapter_for
from custom_components.spotnav.battery.coexist import coexistence_for

from tests.test_battery_facts import _facts
from tests.test_site_detection import Registry


def test_varta_is_read_only() -> None:
    assert adapter_for("varta_storage", "VARTA") is VARTA
    assert all(control.brand != "varta" for control in commands.CONTROLS)
    assert VARTA.hold is None and VARTA.modes == () and VARTA.reserves == ()


def test_the_level_and_the_inverters_counters_are_read() -> None:
    facts = _facts("varta")

    assert facts.soc_pct == 64.0 and facts.sources["soc"] == "sensor.varta_state_of_charge"
    assert facts.charged_total_kwh == pytest.approx(5300.0) and facts.discharged_total_kwh == pytest.approx(4700.0)


def test_the_installed_capacity_in_a_power_unit_is_no_size() -> None:
    facts = _facts("varta")

    assert facts.capacity_kwh is None and facts.rated_charge_kw is None and facts.rated_discharge_kw is None


def test_without_the_web_pages_there_is_no_counter_and_the_modbus_charge_total_is_not_used() -> None:
    gone = {"sensor.varta_inverter_charged": {"state": "unavailable"}, "sensor.varta_inverter_discharged": {"state": "unavailable"}}

    facts = _facts("varta", **gone)

    assert facts.charged_total_kwh is None and facts.discharged_total_kwh is None


def test_the_active_power_is_charge_positive() -> None:
    r = Registry()
    r.device("va", model=None, manufacturer="VARTA", entry="ev")
    for key in ("powerActive", "powerCharge", "powerDischarge", "gridPower"):
        r.add("varta_storage", f"varta_{key.lower()}", f"2118123456-{key}", device_class="power", unit="W", device="va", entry="ev")

    [battery] = r.detect().batteries

    assert battery.entity_id == "sensor.varta_poweractive"
    assert battery.inverted is False and battery.discharge_entity_id is None


def test_the_coexistence_row_names_the_integration() -> None:
    row = coexistence_for(brand="varta")
    assert row is not None and coexistence_for(platform="varta_storage") is row
