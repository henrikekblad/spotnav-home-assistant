"""LuxPower, read only, through `lxp_modbus` (ant0nkr/luxpower-ha-integration `66d1315`, 1.1.2): unique ids
`<prefix>_<register>_<name>`, the prefix empty by default.

The registry is the fixture `luxpower` in `tests/fixtures/battery/brands.json`.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

from custom_components.spotnav.battery import commands
from custom_components.spotnav.battery.adapters import LUXPOWER, adapter_for
from custom_components.spotnav.battery.coexist import coexistence_for
from custom_components.spotnav.battery.facts import battery_facts

from tests.test_battery_facts import BRANDS, _entities, _facts
from tests.test_site_detection import Registry


def test_luxpower_is_read_only() -> None:
    assert adapter_for("lxp_modbus", "LuxpowerTek") is LUXPOWER
    assert all(control.brand != "luxpower" for control in commands.CONTROLS)
    assert LUXPOWER.hold is None and LUXPOWER.grid_charge is None


def test_the_size_and_ratings_are_amp_hours_and_amperes_times_the_battery_voltage() -> None:
    facts = _facts("luxpower")

    assert facts.soc_pct == 64.0 and facts.sources["soc"] == "sensor.lux_battery_soc"
    assert facts.capacity_kwh == pytest.approx(10.4)
    assert facts.rated_charge_kw == pytest.approx(5.2) and facts.rated_discharge_kw == pytest.approx(5.2)
    assert facts.estimates == ("capacity_from_ah", "rated_from_current")
    # All energy into and out of the battery, not the grid-charged part alone.
    assert facts.charged_total_kwh == pytest.approx(2100.4) and facts.discharged_total_kwh == pytest.approx(1950.2)
    # The on-grid cut-off, not the off-grid one.
    assert facts.reserve_soc_pct == 20.0


def test_a_packs_level_is_not_the_batterys() -> None:
    brand = BRANDS["luxpower"]
    entities = [item for item in _entities(brand) if item.entity_id != "sensor.lux_battery_soc"]
    battery = next(item for item in entities if item.entity_id == brand["battery"])

    assert battery_facts(battery, entities, manufacturer="LuxpowerTek").soc_pct is None


def test_a_prefix_the_person_chose_is_read_too() -> None:
    brand = BRANDS["luxpower"]
    entities = [replace(item, unique_id="lux" + item.unique_id) for item in _entities(brand)]
    battery = next(item for item in entities if item.entity_id == brand["battery"])

    assert battery_facts(battery, entities, manufacturer="LuxpowerTek").soc_pct == 64.0


@pytest.mark.parametrize("switch", ["switch.lux_ac_charging", "switch.lux_forced_discharge"])
def test_ac_charging_or_a_forced_discharge_makes_the_battery_someone_elses(switch: str) -> None:
    assert _facts("luxpower").management.state == "free"

    facts = _facts("luxpower", **{switch: {"state": "on"}})

    assert facts.management.state == "self_managed"


def test_the_battery_flow_is_discharge_positive() -> None:
    r = Registry()
    r.device("lx", model="LXP-LB-EU 5K", manufacturer="LuxpowerTek", entry="el")
    for uid in ("_10_11_battery_flow", "_10_battery_charge_power", "_11_battery_discharge_power"):
        r.add("lxp_modbus", f"lux{uid}", uid, device_class="power", unit="W", device="lx", entry="el")

    [battery] = r.detect().batteries

    assert battery.entity_id == "sensor.lux_10_11_battery_flow"
    assert battery.inverted is True and battery.discharge_entity_id is None


def test_the_coexistence_row_names_the_lux_apps_windows() -> None:
    row = coexistence_for(brand="luxpower")
    assert row is not None and coexistence_for(platform="lxp_modbus") is row
    assert "AC charge" in row.own_optimiser
