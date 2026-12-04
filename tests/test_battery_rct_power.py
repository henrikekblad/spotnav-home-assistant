"""RCT Power, read only, through `rct_power` (weltenwort/home-assistant-rct-power-integration `da9724f`, 0.14.2): unique
ids `<config entry id>-<rctclient object id in decimal>`.

The registry is the fixture `rct_power` in `tests/fixtures/battery/brands.json`.
"""

from __future__ import annotations

import pytest

from custom_components.spotnav.battery import commands
from custom_components.spotnav.battery.adapters import RCT_POWER, adapter_for
from custom_components.spotnav.battery.coexist import coexistence_for

from tests.test_battery_facts import _facts
from tests.test_site_detection import Registry

ENTRY = "01JDX4K7M2N3P4Q5R6S7T8V9W0"


def test_rct_power_is_read_only() -> None:
    assert adapter_for("rct_power", "RCT Power") is RCT_POWER
    assert all(control.brand != "rct_power" for control in commands.CONTROLS)
    assert RCT_POWER.hold is None and RCT_POWER.grid_charge is None and RCT_POWER.modes == ()


def test_the_level_the_floor_and_the_counters_are_read_by_object_id() -> None:
    facts = _facts("rct_power")

    assert facts.soc_pct == 64.0 and facts.sources["soc"] == "sensor.rct_power_storage_battery_state_of_charge"
    # `power_mng.soc_min`, not the island floor beside it.
    assert facts.reserve_soc_pct == 7.0
    assert facts.charged_total_kwh == pytest.approx(4200.0) and facts.discharged_total_kwh == pytest.approx(3900.0)


def test_the_amp_hours_are_no_size_and_nothing_is_a_rating() -> None:
    facts = _facts("rct_power")

    assert facts.capacity_kwh is None and facts.rated_charge_kw is None and facts.rated_discharge_kw is None


def test_no_mode_is_readable_so_nothing_says_someone_else_runs_it() -> None:
    assert _facts("rct_power").management.state == "free"


def test_the_battery_power_is_discharge_positive_and_found_by_its_object_id() -> None:
    r = Registry()
    r.device("inv", model="RCT Power Storage", manufacturer="RCT Power", entry="er")
    for name, object_id in (("battery_power", 0x400F015B), ("grid_power", 0x91617C58), ("consumer_power", 0x1AC87AA0)):
        r.add("rct_power", f"rct_{name}", f"{ENTRY}-{object_id}", device_class="power", unit="W", device="inv", entry="er")

    [battery] = r.detect().batteries

    assert battery.entity_id == "sensor.rct_battery_power"
    assert battery.inverted is True


def test_the_coexistence_row_names_the_integration() -> None:
    row = coexistence_for(brand="rct_power")
    assert row is not None and coexistence_for(platform="rct_power") is row and row.watch_only
