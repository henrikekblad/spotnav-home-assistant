"""An inverter's own phase sensors picked as the site's grid meter (`site/inverter_meter.py`): never a measure of the
main fuse, since the house's loads and a charger fed straight from the grid never show in them. The site forms and the
card refuse them and pre-fill the grid meter's sensor of the same integration; a site already saved so is held as for a
lost meter with one self-clearing Repairs issue (`site/site_capacity_controller/inverter_meter.py`)."""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir

from custom_components.spotnav.api.entity_fields import ERR_INVERTER_SENSOR, FieldError, site_field_errors
from custom_components.spotnav.const import DOMAIN, MEASUREMENT_MODE_DERIVED, MEASUREMENT_MODE_DIRECT
from custom_components.spotnav.site.inverter_meter import (
    ERROR_INVERTER_SENSOR,
    is_inverter_sensor,
    site_details_inverter_errors,
    site_inverter_entities,
    source_inverter_entities,
)
from custom_components.spotnav.site.measurement_source import PhaseMeasurementSource, source_to_dict
from custom_components.spotnav.site.measurement_problem import UNHEALTHY_STATES, measurement_problem
from custom_components.spotnav.site.site_capacity import (
    REASON_INVERTER_METER,
    DirectPhaseMeasurement,
    PhaseValue,
    SiteCalculationConfig,
    calculate_site_capacity,
)
from custom_components.spotnav.site.site_capacity_controller.inverter_meter import inverter_meter_issue_id

from .helpers import make_site_entry
from .site_registry import materialize
from .test_site_detection import Registry
from .world import controller_of

PHASE_LETTERS = {"L1": "a", "L2": "b", "L3": "c"}


def sigen_site_registry() -> Registry:
    """A Sigenergy plant as SN-SEJ5's: the grid sensor's phase power and current enabled, the inverter's phase current
    and voltage, and the plant's (inverter side) phase power."""
    r = Registry()
    r.device("sg_plant", model="Plant", name="Sigen Plant", entry="sigen")
    r.device("sg_inv", model="Inverter", name="Sigen Inverter", entry="sigen")
    for ph in "abc":
        r.add("sigen", f"sigen_plant_grid_phase_{ph}_active_power", f"sigen_0_plant_grid_sensor_phase_{ph}_active_power", device_class="power", unit="kW", device="sg_plant", entry="sigen")
        r.add("sigen", f"sigen_plant_grid_phase_{ph}_current", f"sigen_0_plant_grid_sensor_phase_{ph}_current", device_class="current", unit="A", device="sg_plant", entry="sigen")
        r.add("sigen", f"sigen_plant_phase_{ph}_active_power", f"sigen_0_plant_phase_{ph}_active_power", device_class="power", unit="kW", device="sg_plant", entry="sigen")
        r.add("sigen", f"sigen_inverter_phase_{ph}_current", f"sigen_1_inverter_phase_{ph}_current", device_class="current", unit="A", device="sg_inv", entry="sigen")
        r.add("sigen", f"sigen_inverter_phase_{ph}_voltage", f"sigen_1_inverter_phase_{ph}_voltage", device_class="voltage", unit="V", device="sg_inv", entry="sigen")
    return r


def sej5_derived(made: dict[str, str]) -> dict[str, dict[str, str]]:
    """SN-SEJ5's site: the plant's phase power as the power, the grid sensor's as the export, the inverter's current."""
    return {
        phase: {
            "power": made[f"sigen_plant_phase_{ph}_active_power"],
            "power_export": made[f"sigen_plant_grid_phase_{ph}_active_power"],
            "voltage": made[f"sigen_inverter_phase_{ph}_voltage"],
            "current": made[f"sigen_inverter_phase_{ph}_current"],
        }
        for phase, ph in PHASE_LETTERS.items()
    }


def grid_derived(made: dict[str, str]) -> dict[str, dict[str, str]]:
    """The same site measured right: the grid sensor's power and current, the inverter's voltage."""
    return {
        phase: {
            "power": made[f"sigen_plant_grid_phase_{ph}_active_power"],
            "voltage": made[f"sigen_inverter_phase_{ph}_voltage"],
            "current": made[f"sigen_plant_grid_phase_{ph}_current"],
        }
        for phase, ph in PHASE_LETTERS.items()
    }


def details_of(derived: dict[str, dict[str, str]]) -> dict[str, Any]:
    return {f"derived_{phase}_{role}": entity_id for phase, roles in derived.items() for role, entity_id in roles.items()}


@pytest.mark.parametrize(
    ("platform", "unique_id", "manufacturer", "inverter"),
    [
        ("sigen", "sigen_1_inverter_phase_a_current", None, True),
        ("sigen", "sigen_0_plant_phase_c_active_power", None, True),
        # The grid sensor, the inverter's voltage and another integration's same key are not.
        ("sigen", "sigen_0_plant_grid_sensor_phase_a_active_power", None, False),
        ("sigen", "sigen_0_plant_grid_sensor_phase_a_current", None, False),
        ("sigen", "sigen_1_inverter_phase_a_voltage", None, False),
        ("mqtt", "sigen_1_inverter_phase_a_current", None, False),
        ("ferroamp", "home_ehub-pinv-l2", None, True),
        ("ferroamp", "home_ehub-iext-l2", None, False),
        ("foxess_modbus", "foxess_modbus_inv_current_s", None, True),
        ("foxess_modbus", "foxess_modbus_grid_ct_s", None, False),
        ("solax_modbus", "hub_grid_current_l1", "Growatt New Energy", True),
        ("solax_modbus", "hub_grid_current_l1", "Gabriel C.", True),
        # SolaX's own plugin: the key is not known to be the inverter's.
        ("solax_modbus", "hub_grid_current_l1", "SolaX Power", False),
        ("solaredge_modbus", "7e1234_ac_current_phase_a", None, True),
        ("solaredge_modbus", "7e1234_meter_1_ac_current_phase_a", None, False),
    ],
)
def test_the_known_inverter_sensors_by_unique_id(
    platform: str, unique_id: str, manufacturer: str | None, inverter: bool
) -> None:
    assert is_inverter_sensor(platform, unique_id, manufacturer) is inverter


def test_a_site_read_from_inverter_sensors_is_unusable() -> None:
    value = PhaseValue(10.0, 1.0, report_age_s=1.0)
    config = SiteCalculationConfig(
        main_fuse_a=25.0,
        safety_margin_a=1.0,
        measurement_mode="direct_phase_current",
        max_age_s=120.0,
        direct=DirectPhaseMeasurement(value, value, value),
        inverter_meter=True,
    )
    result = calculate_site_capacity(config, [])
    assert (result.state, result.reason) == ("invalid_measurements", REASON_INVERTER_METER)
    assert all(margin is None for margin in result.measured_margin_a.values())
    assert measurement_problem(result, {}) is None


async def test_the_form_refuses_inverter_sensors_and_fills_in_the_grid_meter(hass: HomeAssistant) -> None:
    made = materialize(hass, sigen_site_registry())
    errors, suggested = site_details_inverter_errors(hass, details_of(sej5_derived(made)), MEASUREMENT_MODE_DERIVED)
    for phase in PHASE_LETTERS:
        assert errors[f"derived_{phase}_power"] == ERROR_INVERTER_SENSOR
        assert errors[f"derived_{phase}_current"] == ERROR_INVERTER_SENSOR
        # The inverter's voltage and the grid sensor's power are fine where they are.
        assert f"derived_{phase}_voltage" not in errors and f"derived_{phase}_power_export" not in errors
    ph = "a"
    assert suggested["derived_L1_power"] == made[f"sigen_plant_grid_phase_{ph}_active_power"]
    assert suggested["derived_L1_current"] == made[f"sigen_plant_grid_phase_{ph}_current"]
    # The grid sensor was the export half: as both halves it would read 0 A, so the export is cleared.
    assert suggested["derived_L1_power_export"] is None
    assert suggested["derived_L1_voltage"] == made[f"sigen_inverter_phase_{ph}_voltage"]

    assert site_details_inverter_errors(hass, details_of(grid_derived(made)), MEASUREMENT_MODE_DERIVED)[0] == {}
    direct = {"direct_L1": made["sigen_inverter_phase_a_current"], "direct_L2": made["sigen_inverter_phase_b_current"]}
    errors, suggested = site_details_inverter_errors(hass, direct, MEASUREMENT_MODE_DIRECT)
    assert errors == {"direct_L1": ERROR_INVERTER_SENSOR, "direct_L2": ERROR_INVERTER_SENSOR}
    # A direct site's current is the grid sensor's current, where one is found.
    assert suggested["direct_L1"] == made["sigen_plant_grid_phase_a_current"]
    assert site_details_inverter_errors(hass, direct, MEASUREMENT_MODE_DIRECT, skip_direct_fields=True)[0] == {}


async def test_the_options_flow_refuses_an_inverter_sensor_on_submit(hass: HomeAssistant) -> None:
    made = materialize(hass, sigen_site_registry())
    entry = make_site_entry(hass, entry_id="sg", measurement_mode=MEASUREMENT_MODE_DERIVED, derived_entities=grid_derived(made))
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert result["step_id"] == "site_init"
    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            "main_fuse_a": 25.0,
            "safety_margin_a": 1.0,
            "measurement_mode": MEASUREMENT_MODE_DERIVED,
            "charger_entry_ids": [],
            "change_measurement": True,
        },
    )
    assert result["step_id"] == "site_details"
    result = await hass.config_entries.options.async_configure(result["flow_id"], details_of(sej5_derived(made)))
    assert result["type"] is FlowResultType.FORM and result["step_id"] == "site_details"
    assert result["errors"]["derived_L1_power"] == ERROR_INVERTER_SENSOR
    # Shown again with the grid meter's sensor suggested in the refused field.
    field = next(key for key in result["data_schema"].schema if str(key) == "derived_L2_power")
    assert field.description["suggested_value"] == made["sigen_plant_grid_phase_b_active_power"]


async def test_the_card_refuses_an_inverter_sensor(hass: HomeAssistant) -> None:
    made = materialize(hass, sigen_site_registry())
    entry = make_site_entry(hass, entry_id="sg", measurement_mode=MEASUREMENT_MODE_DERIVED, derived_entities=grid_derived(made))
    errors = site_field_errors(hass, entry=entry, changes={"derived_L2_current": made["sigen_inverter_phase_b_current"]})
    assert FieldError("derived_L2_current", ERR_INVERTER_SENSOR) in errors
    # The inverter's voltage is the grid's at the house: never refused.
    errors = site_field_errors(hass, entry=entry, changes={"derived_L2_voltage": made["sigen_inverter_phase_b_voltage"]})
    assert not any(error.code == ERR_INVERTER_SENSOR for error in errors)


async def test_a_saved_site_on_inverter_sensors_is_held_and_says_so_until_set_right(hass: HomeAssistant) -> None:
    made = materialize(hass, sigen_site_registry(), states={})
    entry = make_site_entry(
        hass, entry_id="sg", title="Garage", measurement_mode=MEASUREMENT_MODE_DERIVED, derived_entities=sej5_derived(made)
    )
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    site = controller_of(hass, entry.entry_id)
    site._recompute(schedule_apply=False)  # noqa: SLF001
    assert site.result.state in UNHEALTHY_STATES and site.result.reason == REASON_INVERTER_METER
    issue = ir.async_get(hass).async_get_issue(DOMAIN, inverter_meter_issue_id(entry.entry_id))
    assert issue is not None and issue.translation_key == "inverter_sensor_as_grid_meter_found"
    placeholders = issue.translation_placeholders
    assert placeholders["site"] == "Garage"
    assert made["sigen_plant_phase_a_active_power"] in placeholders["entities"]
    assert made["sigen_inverter_phase_c_current"] in placeholders["entities"]
    assert made["sigen_plant_grid_phase_a_active_power"] not in placeholders["entities"]
    assert made["sigen_plant_grid_phase_b_current"] in placeholders["grid"]

    # Set right (the saved settings reload the site): no hold, and the issue goes.
    hass.config_entries.async_update_entry(entry, data={**entry.data, "derived_entities": grid_derived(made)})
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    site = controller_of(hass, entry.entry_id)
    site._recompute(schedule_apply=False)  # noqa: SLF001
    assert site.result.reason != REASON_INVERTER_METER
    assert site_inverter_entities(hass, site.config) == ()
    assert ir.async_get(hass).async_get_issue(DOMAIN, inverter_meter_issue_id(entry.entry_id)) is None


async def test_a_site_current_source_on_inverter_sensors_is_refused(hass: HomeAssistant) -> None:
    made = materialize(hass, sigen_site_registry())
    inverter = PhaseMeasurementSource(
        kind="separate_entities",
        entity_ids={phase: made[f"sigen_inverter_phase_{ph}_current"] for phase, ph in PHASE_LETTERS.items()},
    )
    grid = PhaseMeasurementSource(
        kind="separate_entities",
        entity_ids={phase: made[f"sigen_plant_grid_phase_{ph}_current"] for phase, ph in PHASE_LETTERS.items()},
    )
    assert len(source_inverter_entities(hass, source_to_dict(inverter))) == 3
    assert source_inverter_entities(hass, source_to_dict(grid)) == ()
    assert source_inverter_entities(hass, None) == ()
