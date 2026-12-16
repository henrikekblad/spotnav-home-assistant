"""Emaldo: read only through its cloud integration `emaldo` (wertigpar/ha-emaldo `dfb7d88`, 1.0.0-beta54), unique ids
`<uid base>_<key>`; through the community firmware Local control for Emaldo (formerly emaldo-local,
johanneswilm/local-control-for-emaldo) over MQTT discovery, unique ids `<prefix>:<device id>:<object id>`, read here
and controlled by `commands.EMALDO_LOCAL_CONTROL` (`test_battery_emaldo_control.py`).

The registries are the fixtures `emaldo` and `emaldo_local` in `tests/fixtures/battery/brands.json`.
"""

from __future__ import annotations

import pytest

from custom_components.spotnav.battery import commands
from custom_components.spotnav.battery.adapters import EMALDO, EMALDO_LOCAL, adapter_for
from custom_components.spotnav.battery.coexist import coexistence_for
from custom_components.spotnav.battery.facts import EntityFact, battery_facts

from tests.test_battery_facts import BRANDS, _entities, _facts
from tests.test_site_detection import Registry

UID = "HMvSUfAafuYCokvv"


def test_the_cloud_route_is_read_only_and_the_local_firmware_has_a_recipe() -> None:
    assert adapter_for("emaldo", "Emaldo") is EMALDO
    assert adapter_for("mqtt", "Emaldo (community Rust driver)") is EMALDO_LOCAL
    assert all(control.brand != "emaldo" for control in commands.CONTROLS)
    assert commands.control_for("emaldo_local") is commands.EMALDO_LOCAL_CONTROL
    for adapter in (EMALDO, EMALDO_LOCAL):
        assert adapter.hold is None and adapter.grid_charge is None and adapter.reserves == ()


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


def test_emaldo_local_reads_the_level_and_learns_the_rest() -> None:
    facts = _facts("emaldo_local")

    assert facts.brand == "emaldo_local"
    assert facts.soc_pct == 64.0 and facts.sources["soc"] == "sensor.emaldo_power_core_battery_soc"
    assert facts.capacity_kwh is None and facts.rated_charge_kw is None and facts.reserve_soc_pct is None
    assert facts.charged_total_kwh is None and facts.cell_temperature_c is None


@pytest.mark.parametrize(
    "state, expected",
    [
        ("auto", "free"),
        ("optimize", "self_managed"),
        ("idle", "self_managed"),
        ("charge", "self_managed"),
        ("discharge", "self_managed"),
        ("watchdog", "self_managed"),
        ("unavailable", "unknown"),
    ],
)
def test_only_the_drivers_hands_off_mode_is_free(state: str, expected: str) -> None:
    facts = _facts("emaldo_local", **{"sensor.emaldo_power_core_optimizer": {"state": state}})

    assert facts.management.state == expected


def test_its_own_planner_names_itself() -> None:
    assert _facts("emaldo_local").management.reason == "driver policy:optimize"


def _local(object_id: str, state: str, *, prefix: str = "emaldo-local", device: str = "pc") -> EntityFact:
    return EntityFact(
        entity_id=f"sensor.{device}_{object_id}", platform="mqtt", unique_id=f"{prefix}:{UID}:{object_id}",
        device_id=device, config_entry_id="mqtt", state=state,
    )


def test_a_bumped_prefix_is_read_and_another_devices_id_of_the_same_shape_is_not() -> None:
    bumped = [_local("battery_power", "0", prefix="emaldo-local2"), _local("battery_soc", "55", prefix="emaldo-local2")]
    assert battery_facts(bumped[0], bumped, manufacturer="Emaldo (community Rust driver)").soc_pct == 55.0

    # The driver's own optimizer is not published yet; another MQTT device's `auto` must not make the battery free.
    entities = [_local("battery_power", "0"), _local("battery_soc", "55"), _local("optimizer", "auto", prefix="other", device="x")]
    facts = battery_facts(entities[0], entities, manufacturer="Emaldo (community Rust driver)")
    assert facts.management.state == "unknown"


def test_emaldo_local_is_chosen_only_for_the_drivers_device() -> None:
    assert adapter_for("mqtt", "Shelly") is None and adapter_for("mqtt", None) is None
    assert adapter_for("mqtt", "GivEnergy") is not EMALDO_LOCAL


def test_emaldo_locals_battery_power_is_charge_positive_for_its_device_only() -> None:
    r = Registry()
    r.device("pc", model="Power Core", manufacturer="Emaldo (community Rust driver)", entry="mq")
    for key in ("battery_power", "grid_net_power", "pv_power", "inverter_0_power"):
        r.add("mqtt", f"emaldo_power_core_{key}", f"emaldo-local:{UID}:{key}", device_class="power", unit="W", device="pc", entry="mq")

    [battery] = r.detect().batteries

    assert battery.entity_id == "sensor.emaldo_power_core_battery_power"
    assert battery.inverted is False and battery.discharge_entity_id is None

    other = Registry()
    other.device("x", model="Something", manufacturer="Someone else", entry="mq")
    other.add("mqtt", "x_battery_power", f"emaldo-local:{UID}:battery_power", device_class="power", unit="W", device="x", entry="mq")
    assert other.detect().batteries == ()


def test_the_coexistence_rows_name_emaldos_ai_grid_services_and_the_drivers_planner() -> None:
    row = coexistence_for(brand="emaldo")
    assert row is not None and coexistence_for(platform="emaldo") is row
    assert "AI" in row.own_optimiser and "FCR" in row.own_optimiser
    assert any("Grid Rewards" in name for name in row.aggregators)

    local = coexistence_for(brand="emaldo_local")
    assert local is not None and local.platforms == () and "optimize" in local.own_optimiser
    assert coexistence_for(platform="mqtt") is None
