"""Zonneplan Nexus, read only, through core `zonneplan` (home-assistant/core `4c39d6e`, pyzonneplan 0.3.2): unique ids
`<contract uuid>_<key>`. Zonneplan's prices through the same integration are the price provider's, not read here.

The registry is the fixture `zonneplan` in `tests/fixtures/battery/brands.json`.
"""

from __future__ import annotations

import pytest

from custom_components.spotnav.battery import commands
from custom_components.spotnav.battery.adapters import ZONNEPLAN, adapter_for
from custom_components.spotnav.battery.coexist import coexistence_for

from tests.test_battery_facts import _facts
from tests.test_site_detection import Registry

CONTRACT = "5f0c3e2a-9b1d-4c8e-a7f6-2d4b8e1c9a03"


def test_zonneplan_is_read_only() -> None:
    assert adapter_for("zonneplan", "Zonneplan") is ZONNEPLAN
    assert all(control.brand != "zonneplan" for control in commands.CONTROLS)
    assert ZONNEPLAN.hold is None and ZONNEPLAN.reserves == ()


def test_the_level_is_read_and_the_backup_capacity_and_the_days_counters_are_not() -> None:
    facts = _facts("zonneplan")

    assert facts.soc_pct == 64.0 and facts.sources["soc"] == "sensor.nexus_state_of_charge"
    assert facts.capacity_kwh is None and facts.rated_charge_kw is None and facts.rated_discharge_kw is None
    assert facts.charged_total_kwh is None and facts.discharged_total_kwh is None


@pytest.mark.parametrize("mode", ["self_consumption", "home_optimization", "dynamic_charging", "day_ahead_arbitrage"])
def test_zonneplan_runs_the_battery_in_every_control_mode(mode: str) -> None:
    facts = _facts("zonneplan", **{"select.nexus_control_mode": {"state": mode}})

    assert facts.management.state == "self_managed"
    assert facts.management.reason == f"control mode:{mode}"


def test_without_the_control_mode_the_mode_is_unknown() -> None:
    assert _facts("zonneplan", **{"select.nexus_control_mode": {"state": "unavailable"}}).management.state == "unknown"


def test_the_battery_power_is_discharge_positive_and_no_price_entity_is_it() -> None:
    r = Registry()
    r.device("nx", model="Nexus", manufacturer="Zonneplan", entry="ez")
    r.device("acct", entry="ez")
    r.add("zonneplan", "nexus_power", f"{CONTRACT}_power", device_class="power", unit="W", device="nx", entry="ez")
    r.add(
        "zonneplan", "zonneplan_price", "0a9e7d4c-1b2f-4e3a-8c5d-6f7a8b9c0d1e_current_electricity_price", unit="EUR/kWh",
        device="acct", entry="ez",
    )

    [battery] = r.detect().batteries

    assert battery.entity_id == "sensor.nexus_power"
    assert battery.inverted is True


def test_the_coexistence_row_names_zonneplans_own_modes() -> None:
    row = coexistence_for(brand="zonneplan")
    assert row is not None and coexistence_for(platform="zonneplan") is row
    assert "dynamic charging" in row.own_optimiser
