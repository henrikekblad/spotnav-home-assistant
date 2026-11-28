"""Emaldo, read only, through its cloud integration `emaldo` (wertigpar/ha-emaldo `dfb7d88`, 1.0.0-beta54): unique ids
`<uid base>_<key>`.

The registry is the fixture `emaldo` in `tests/fixtures/battery/brands.json`.
"""

from __future__ import annotations

import pytest

from custom_components.spotnav.battery import commands
from custom_components.spotnav.battery.adapters import EMALDO, adapter_for
from custom_components.spotnav.battery.coexist import coexistence_for
from custom_components.spotnav.battery.facts import battery_facts

from tests.test_battery_facts import BRANDS, _entities, _facts
from tests.test_site_detection import Registry

UID = "HMvSUfAafuYCokvv"


def test_emaldo_is_read_only() -> None:
    assert adapter_for("emaldo", "Emaldo") is EMALDO
    assert all(control.brand != "emaldo" for control in commands.CONTROLS)
    assert EMALDO.hold is None and EMALDO.grid_charge is None and EMALDO.reserves == ()


def test_the_cloud_integration_reads_the_level_and_learns_size_ratings_and_round_trip() -> None:
    facts = _facts("emaldo")

    assert facts.brand == "emaldo"
    assert facts.soc_pct == 64.0 and facts.sources["soc"] == "sensor.emaldo_battery_battery_soc"
    # `total_energy` is what is stored now and a module's capacity is one module's: the size is learnt.
    assert facts.capacity_kwh is None
    assert facts.rated_charge_kw is None and facts.rated_discharge_kw is None
    # The day's counters reset at midnight: no lifetime counter, so the round trip is learnt from the power.
    assert facts.charged_total_kwh is None and facts.discharged_total_kwh is None
    # The AI's emergency reserve binds only while the range override is on: no floor is read.
    assert facts.reserve_soc_pct is None


def test_a_modules_level_is_not_the_batterys() -> None:
    brand = BRANDS["emaldo"]
    entities = [item for item in _entities(brand) if item.entity_id != "sensor.emaldo_battery_battery_soc"]
    battery = next(item for item in entities if item.entity_id == brand["battery"])

    assert battery_facts(battery, entities, manufacturer="Emaldo").soc_pct is None


@pytest.mark.parametrize("override", ["off", "on"])
def test_emaldos_own_ai_runs_the_battery_whatever_its_range_override(override: str) -> None:
    facts = _facts("emaldo", **{"switch.emaldo_battery_ai_battery_range_override": {"state": override}})

    assert facts.management.state == "self_managed"
    assert facts.management.reason == f"AI battery range override:{override}"


def test_a_manual_sale_or_an_emergency_charge_is_named_beside_the_ai() -> None:
    facts = _facts(
        "emaldo",
        **{"switch.emaldo_battery_manual_selling": {"state": "on"}, "switch.emaldo_battery_emergency_charge": {"state": "on"}},
    )

    assert facts.management.state == "self_managed"
    assert facts.management.reason == "AI battery range override:off, manual selling:on, emergency charge:on"


def test_the_plan_source_and_the_grid_services_are_no_mode() -> None:
    # They follow the 15-minute slots and each activation; read as modes they would look like someone changing settings.
    facts = _facts(
        "emaldo",
        **{"sensor.emaldo_battery_plan_source": {"state": "Override"}, "sensor.emaldo_battery_balancing_state": {"state": "fcr_n"}},
    )

    assert set(facts.management.settings) == {"AI battery range override", "manual selling", "emergency charge"}


def test_without_the_override_switch_the_mode_is_unknown() -> None:
    facts = _facts("emaldo", **{"switch.emaldo_battery_ai_battery_range_override": {"state": "unavailable"}})

    assert facts.management.state == "unknown"


def test_the_cloud_battery_power_is_discharge_positive() -> None:
    r = Registry()
    r.device("em", model="PC1-BAK15-HS10", manufacturer="Emaldo", entry="ec")
    for key in ("battery_power", "grid_power", "solar_power", "car_charge_power", "dual_power"):
        r.add("emaldo", f"emaldo_battery_{key}", f"{UID}_{key}", device_class="power", unit="W", device="em", entry="ec")

    [battery] = r.detect().batteries

    assert battery.entity_id == "sensor.emaldo_battery_battery_power"
    assert battery.inverted is True and battery.discharge_entity_id is None


def test_the_coexistence_row_names_emaldos_ai_and_its_grid_services() -> None:
    row = coexistence_for(brand="emaldo")
    assert row is not None and coexistence_for(platform="emaldo") is row
    assert "AI" in row.own_optimiser and "FCR" in row.own_optimiser
    assert any("Grid Rewards" in name for name in row.aggregators)
