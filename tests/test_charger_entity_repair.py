"""A charger stored with a measured current that is no reading, or without a status sensor, is repaired at setup.

A Zaptec charger detected before its Installation device was told apart could be stored reading the installation's
available current per phase (a constant setting) as its measured current, and with no status sensor. A setting read as
the charger's draw skips the start's room check under the fuse, so it is never read again: moved to the charger's own
sensors where exactly one of each is certain, otherwise dropped, with a Repairs issue where the person can choose
(`execution/connector_currents.py`, `repairs._setup_issue_fields`).
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav.const import (
    CONF_CHARGE_CONTROL,
    CONF_CHARGER_CURRENT_ENTITIES,
    CONF_CHARGER_ENTRY_IDS,
    CONF_CHARGING_STATE,
    CONF_CURRENT_LIMIT,
    CONF_ENTRY_TYPE,
    CONF_MEASURED_CURRENT_SOURCE,
    CONF_PHASE_WIRING,
    DOMAIN,
    ENTRY_TYPE_CHARGER,
    ENTRY_TYPE_SITE,
)
from custom_components.spotnav.execution.connector_currents import (
    async_repair_charger_entities,
    CONF_DROPPED_CURRENT_ENTITIES,
    dropped_current_issue_wanted,
    own_entities,
    status_to_enable,
    wrong_device,
)
from custom_components.spotnav.flows.charger_detection import detect_charger
from custom_components.spotnav.repairs import async_sync_resolution_repairs

from .charger_helpers import detected_config
from .charger_shapes import register_shape, SHAPES

INSTALLATION_CURRENTS = [
    "sensor.zaptec_available_current_phase1",
    "sensor.zaptec_available_current_phase2",
    "sensor.zaptec_available_current_phase3",
]
OWN_CURRENTS = ["sensor.zaptec_current_phase1", "sensor.zaptec_current_phase2", "sensor.zaptec_current_phase3"]
STATUS = "sensor.zaptec_charger_operation_mode"


def _shape(*, own_currents: str = "enabled", status: str = "enabled"):  # noqa: ANN202 - Shape
    """The Zaptec shape with its own current sensors and status sensor enabled, disabled or `absent`."""
    shape = SHAPES["zaptec"]
    entities = []
    for entity in shape.entities:
        kind = (
            own_currents
            if entity.key.startswith("current_phase")
            else status
            if entity.domain == "sensor" and entity.key == "charger_operation_mode"
            else "enabled"
        )
        if kind == "absent":
            continue
        entities.append(replace(entity, disabled=kind == "disabled"))
    return replace(shape, entities=tuple(entities))


async def _stored_on_the_installation(
    hass: HomeAssistant, *, own_currents: str = "enabled", status: str = "enabled"
) -> tuple[MockConfigEntry, MockConfigEntry]:
    """A Zaptec charger stored as before the fix: its entry and its site read the installation's available current,
    and it has no status sensor."""
    register_shape(hass, _shape(own_currents=own_currents, status=status))
    registry = er.async_get(hass)
    assert all(registry.async_get(entity_id) is not None for entity_id in INSTALLATION_CURRENTS)
    control = registry.async_get("switch.zaptec_charger_operation_mode")
    assert control is not None and control.device_id is not None
    found = detect_charger(hass, control.device_id)
    assert found is not None
    data: dict[str, Any] = {CONF_ENTRY_TYPE: ENTRY_TYPE_CHARGER, "webhook_id": "hook", **detected_config(found)}
    data[CONF_CHARGER_CURRENT_ENTITIES] = list(INSTALLATION_CURRENTS)
    data[CONF_CHARGING_STATE] = None
    charger = MockConfigEntry(domain=DOMAIN, entry_id="go", title="Go", data=data)
    charger.add_to_hass(hass)
    site = MockConfigEntry(
        domain=DOMAIN,
        entry_id="site",
        title="Site",
        data={
            CONF_ENTRY_TYPE: ENTRY_TYPE_SITE,
            CONF_CHARGER_ENTRY_IDS: ["go"],
            CONF_PHASE_WIRING: {
                "go": {
                    "phases": 3,
                    "phase": None,
                    CONF_MEASURED_CURRENT_SOURCE: {
                        "kind": "separate_entities",
                        "entity_ids": dict(zip(("L1", "L2", "L3"), INSTALLATION_CURRENTS)),
                    },
                }
            },
        },
    )
    site.add_to_hass(hass)
    return charger, site


def _source(site: MockConfigEntry) -> Any:
    return site.data[CONF_PHASE_WIRING]["go"].get(CONF_MEASURED_CURRENT_SOURCE)


def _issues(hass: HomeAssistant) -> set[str]:
    return {issue_id for (domain, issue_id) in ir.async_get(hass).issues if domain == DOMAIN}


async def test_the_installations_available_current_moves_to_the_chargers_own_sensors(hass: HomeAssistant) -> None:
    charger, site = await _stored_on_the_installation(hass)
    assert async_repair_charger_entities(hass, charger) is True
    assert charger.data[CONF_CHARGER_CURRENT_ENTITIES] == OWN_CURRENTS
    assert _source(site)["entity_ids"] == dict(zip(("L1", "L2", "L3"), OWN_CURRENTS))
    assert site.data[CONF_PHASE_WIRING]["go"]["phases"] == 3
    # The missing status sensor is the charger's one, filled in with the profile's charging values.
    assert charger.data[CONF_CHARGING_STATE] == {"entity_id": STATUS, "charging_values": ["connected_charging"]}
    assert CONF_DROPPED_CURRENT_ENTITIES not in charger.data
    # Once repaired, nothing more to do, and nothing for the person.
    assert async_repair_charger_entities(hass, charger) is False
    await async_sync_resolution_repairs(hass)
    assert not {issue for issue in _issues(hass) if issue.endswith("_go")}


async def test_only_the_site_reading_the_installation_moves_by_the_phase_of_its_key(hass: HomeAssistant) -> None:
    charger, site = await _stored_on_the_installation(hass)
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CHARGER_CURRENT_ENTITIES: OWN_CURRENTS})
    assert async_repair_charger_entities(hass, charger) is True
    assert charger.data[CONF_CHARGER_CURRENT_ENTITIES] == OWN_CURRENTS
    assert _source(site)["entity_ids"] == dict(zip(("L1", "L2", "L3"), OWN_CURRENTS))


async def test_without_sensors_of_its_own_the_setting_is_no_longer_read_and_nothing_is_asked(
    hass: HomeAssistant,
) -> None:
    charger, site = await _stored_on_the_installation(hass, own_currents="absent")
    assert async_repair_charger_entities(hass, charger) is True
    # Never a measured current again: the site counts the charger unmeasured and checks the room before a start.
    assert charger.data[CONF_CHARGER_CURRENT_ENTITIES] == []
    assert _source(site) is None
    # Nothing on the charger's own device to choose: no issue.
    assert CONF_DROPPED_CURRENT_ENTITIES not in charger.data
    assert dropped_current_issue_wanted(hass, charger) is False


async def test_disabled_sensors_of_its_own_are_asked_for_until_a_current_is_chosen(hass: HomeAssistant) -> None:
    charger, site = await _stored_on_the_installation(hass, own_currents="disabled")
    assert async_repair_charger_entities(hass, charger) is True
    assert charger.data[CONF_CHARGER_CURRENT_ENTITIES] == []
    assert _source(site) is None
    assert charger.data[CONF_DROPPED_CURRENT_ENTITIES] == INSTALLATION_CURRENTS
    assert dropped_current_issue_wanted(hass, charger) is True
    await async_sync_resolution_repairs(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "charger_current_not_reading_go")
    assert issue is not None and issue.translation_placeholders == {
        "charger": "Go",
        "sensors": ", ".join(INSTALLATION_CURRENTS),
    }
    # The person chooses a measured current in the site's settings: the issue goes, and the record at the next setup.
    chosen = {"kind": "separate_entities", "entity_ids": dict(zip(("L1", "L2", "L3"), OWN_CURRENTS))}
    hass.config_entries.async_update_entry(
        site, data={**site.data, CONF_PHASE_WIRING: {"go": {"phases": 3, CONF_MEASURED_CURRENT_SOURCE: chosen}}}
    )
    assert dropped_current_issue_wanted(hass, charger) is False
    await async_sync_resolution_repairs(hass)
    assert "charger_current_not_reading_go" not in _issues(hass)
    assert async_repair_charger_entities(hass, charger) is True
    assert CONF_DROPPED_CURRENT_ENTITIES not in charger.data
    assert _source(site) == chosen


async def test_a_persons_own_clamp_is_left_alone(hass: HomeAssistant) -> None:
    charger, site = await _stored_on_the_installation(hass)
    clamps = ["sensor.my_clamp_l1", "sensor.my_clamp_l2", "sensor.my_clamp_l3"]
    chosen = {"kind": "separate_entities", "entity_ids": dict(zip(("L1", "L2", "L3"), clamps))}
    hass.config_entries.async_update_entry(
        charger,
        data={**charger.data, CONF_CHARGER_CURRENT_ENTITIES: OWN_CURRENTS, CONF_CHARGING_STATE: {"entity_id": STATUS}},
    )
    hass.config_entries.async_update_entry(
        site, data={**site.data, CONF_PHASE_WIRING: {"go": {"phases": 3, CONF_MEASURED_CURRENT_SOURCE: chosen}}}
    )
    assert async_repair_charger_entities(hass, charger) is False
    assert _source(site) == chosen


async def test_a_disabled_status_sensor_of_its_own_is_asked_to_be_enabled(hass: HomeAssistant) -> None:
    charger, _site = await _stored_on_the_installation(hass, status="disabled")
    async_repair_charger_entities(hass, charger)
    assert charger.data[CONF_CHARGING_STATE] is None
    assert status_to_enable(hass, dict(charger.data)) == STATUS
    await async_sync_resolution_repairs(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "charger_status_missing_go")
    assert issue is not None and issue.translation_placeholders == {"charger": "Go", "sensor": STATUS}
    # Enabled: filled in at the next setup, and the issue goes.
    er.async_get(hass).async_update_entity(STATUS, disabled_by=None)
    assert status_to_enable(hass, dict(charger.data)) is None
    assert async_repair_charger_entities(hass, charger) is True
    assert charger.data[CONF_CHARGING_STATE]["entity_id"] == STATUS
    await async_sync_resolution_repairs(hass)
    assert "charger_status_missing_go" not in _issues(hass)


async def test_a_charger_without_any_status_sensor_is_not_asked_for_one(hass: HomeAssistant) -> None:
    charger, _site = await _stored_on_the_installation(hass, status="absent")
    async_repair_charger_entities(hass, charger)
    assert charger.data[CONF_CHARGING_STATE] is None
    assert status_to_enable(hass, dict(charger.data)) is None


async def test_spotnavs_own_entities_are_told(hass: HomeAssistant) -> None:
    charger, _site = await _stored_on_the_installation(hass)
    registry = er.async_get(hass)
    own = registry.async_get_or_create("number", DOMAIN, "go_charge_current", suggested_object_id="go_charge_current")
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CURRENT_LIMIT: own.entity_id})
    assert own_entities(hass, dict(charger.data)) == [own.entity_id]
    await async_sync_resolution_repairs(hass)
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "charger_own_entity_go")
    assert issue is not None and issue.translation_placeholders == {"charger": "Go", "entities": own.entity_id}
    # One of SpotNav's own as a measured current is never read as one either.
    hass.config_entries.async_update_entry(
        charger, data={**charger.data, CONF_CHARGER_CURRENT_ENTITIES: [own.entity_id]}
    )
    async_repair_charger_entities(hass, charger)
    assert charger.data[CONF_CHARGER_CURRENT_ENTITIES] == OWN_CURRENTS


async def test_a_charge_control_on_the_installation_is_told(hass: HomeAssistant) -> None:
    charger, _site = await _stored_on_the_installation(hass)
    assert wrong_device(hass, dict(charger.data)) is False
    registry = er.async_get(hass)
    installation = registry.async_get(INSTALLATION_CURRENTS[0])
    assert installation is not None
    switch = registry.async_get_or_create(
        "switch",
        "zaptec",
        "INST_authorization_required",
        suggested_object_id="zaptec_authorization_required",
        device_id=installation.device_id,
    )
    hass.config_entries.async_update_entry(charger, data={**charger.data, CONF_CHARGE_CONTROL: switch.entity_id})
    assert wrong_device(hass, dict(charger.data)) is True
    await async_sync_resolution_repairs(hass)
    assert "charger_wrong_device_go" in _issues(hass)



async def test_a_device_above_a_charger_of_an_integration_without_other_devices_is_not_an_installation(
    hass: HomeAssistant,
) -> None:
    """Only an integration whose other devices are no chargers (`PlatformProfile.device_keys`: Zaptec's Installation)
    has a device above its charger that is none; elsewhere a device above holds the charger's own readings."""
    from homeassistant.helpers import device_registry as dr  # noqa: PLC0415

    from custom_components.spotnav.const import CONF_CHARGER_PLATFORM, CONF_MODE, MODE_DETECTED  # noqa: PLC0415
    from custom_components.spotnav.execution.charger_profiles import PROFILES  # noqa: PLC0415
    from custom_components.spotnav.execution.connector_currents import _no_reading  # noqa: PLC0415

    key, profile = next(
        (key, profile) for key, profile in PROFILES.items()
        if not profile.device_keys and len(profile.current_sensor_keys) == 3 and key == profile.platform
    )
    owner = MockConfigEntry(domain=profile.platform)
    owner.add_to_hass(hass)
    devices, registry = dr.async_get(hass), er.async_get(hass)
    above = devices.async_get_or_create(config_entry_id=owner.entry_id, identifiers={(profile.platform, "a")}, name="a")
    charger = devices.async_get_or_create(
        config_entry_id=owner.entry_id, identifiers={(profile.platform, "c")}, name="c", via_device_id=above.id
    )
    control = registry.async_get_or_create("switch", profile.platform, "c_control", config_entry=owner, device_id=charger.id)
    current = registry.async_get_or_create(
        "sensor", profile.platform, f"a_{profile.current_sensor_keys[0]}", config_entry=owner, device_id=above.id
    )
    data = {
        CONF_MODE: MODE_DETECTED,
        CONF_CHARGER_PLATFORM: key,
        CONF_CHARGE_CONTROL: control.entity_id,
        CONF_CHARGER_CURRENT_ENTITIES: [current.entity_id],
    }
    assert not _no_reading(hass, data, current.entity_id)
    # The same device above for Zaptec is its Installation, never the charger's reading.
    zaptec = MockConfigEntry(domain="zaptec")
    zaptec.add_to_hass(hass)
    inst = devices.async_get_or_create(config_entry_id=zaptec.entry_id, identifiers={("zaptec", "i")}, name="i")
    zc = devices.async_get_or_create(
        config_entry_id=zaptec.entry_id, identifiers={("zaptec", "z")}, name="z", via_device_id=inst.id
    )
    zcontrol = registry.async_get_or_create("switch", "zaptec", "z_charging", config_entry=zaptec, device_id=zc.id)
    zcurrent = registry.async_get_or_create("sensor", "zaptec", "i_current_phase1", config_entry=zaptec, device_id=inst.id)
    zdata = {**data, CONF_CHARGER_PLATFORM: "zaptec", CONF_CHARGE_CONTROL: zcontrol.entity_id}
    assert _no_reading(hass, zdata, zcurrent.entity_id)
