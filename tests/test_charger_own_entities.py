"""SpotNav's own entities are never a charger's control or reading.

Its charge current number ("Charge current") as the charger's current limit would be written to itself and never
reach the charger; its own energy sensor ("Energy of the last charge") as the energy register says what SpotNav
counted, not what the charger measured. The setup flow, the options flow and the card's editor all refuse them.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er

from custom_components.spotnav.api.entity_fields import ERR_OWN_ENTITY, own_entity_errors, validate_charger_entities
from custom_components.spotnav.const import (
    CONF_CHARGE_CONTROL,
    CONF_CURRENT_LIMIT,
    CONF_ENERGY_REGISTER_ENTITY,
    CONF_ENTRY_TYPE,
    CONF_MODE,
    CONF_POWER_ENTITY,
    DOMAIN,
    ENTRY_TYPE_CHARGER,
    MODE_DETECTED,
    MODE_GENERIC,
)

from .charger_shapes import register_shape, SHAPES
from .messages import register, update_entity_config_message
from .world import admin, setup_charger_and_site, ws_call

pytestmark = pytest.mark.usefixtures("offline_relay")

TRANSLATIONS = Path(__file__).parent.parent / "custom_components" / "spotnav" / "translations"


def _own(hass: HomeAssistant, domain: str, device_class: str | None = None) -> str:
    """One of SpotNav's own entities of `domain` (and device class), as its first charger registered it."""
    for entry in er.async_get(hass).entities.values():
        if entry.platform != DOMAIN or entry.domain != domain:
            continue
        if device_class is None or device_class in (entry.device_class, entry.original_device_class):
            return entry.entity_id
    raise AssertionError(f"SpotNav registered no {domain} ({device_class})")


async def _first_charger(hass: HomeAssistant):
    charger, _ = await setup_charger_and_site(hass, site=False)
    await hass.async_block_till_done()
    return charger


async def test_every_field_given_one_of_spotnavs_own_entities_is_refused(hass: HomeAssistant) -> None:
    await _first_charger(hass)
    number = _own(hass, "number")
    energy = _own(hass, "sensor", "energy")
    switch = _own(hass, "switch")
    theirs = register(hass, "switch", "their_switch")
    their_number = register(hass, "number", "their_number")

    assert validate_charger_entities(hass, charge_control=theirs, current_limit=number) == {
        CONF_CURRENT_LIMIT: ERR_OWN_ENTITY
    }
    assert validate_charger_entities(hass, charge_control=switch, current_limit=None) == {
        CONF_CHARGE_CONTROL: ERR_OWN_ENTITY
    }
    assert validate_charger_entities(
        hass,
        charge_control=theirs,
        current_limit=their_number,
        other_entities={CONF_ENERGY_REGISTER_ENTITY: energy, CONF_POWER_ENTITY: energy, "charging_state_entity": None},
    ) == {CONF_ENERGY_REGISTER_ENTITY: ERR_OWN_ENTITY, CONF_POWER_ENTITY: ERR_OWN_ENTITY}
    # Another integration's entities, one not in the registry and an empty field are no one's to refuse.
    assert validate_charger_entities(
        hass,
        charge_control=theirs,
        current_limit=their_number,
        other_entities={CONF_ENERGY_REGISTER_ENTITY: "sensor.not_registered", CONF_POWER_ENTITY: ""},
    ) == {}
    assert own_entity_errors(hass, {"a": theirs, "b": None, "c": number}) == {"c": ERR_OWN_ENTITY}


async def test_the_generic_setup_refuses_spotnavs_own_number_and_energy_sensor(hass: HomeAssistant) -> None:
    await _first_charger(hass)
    theirs = register(hass, "switch", "their_switch")
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ENTRY_TYPE: ENTRY_TYPE_CHARGER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_MODE: MODE_GENERIC})
    assert result["step_id"] == "generic"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_CHARGE_CONTROL: theirs,
            CONF_CURRENT_LIMIT: _own(hass, "number"),
            CONF_ENERGY_REGISTER_ENTITY: _own(hass, "sensor", "energy"),
        },
    )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_CURRENT_LIMIT: ERR_OWN_ENTITY, CONF_ENERGY_REGISTER_ENTITY: ERR_OWN_ENTITY}
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_the_detected_setup_refuses_spotnavs_own_number_and_energy_sensor(hass: HomeAssistant) -> None:
    await _first_charger(hass)
    ids = register_shape(hass, SHAPES["zaptec"])
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_ENTRY_TYPE: ENTRY_TYPE_CHARGER})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {CONF_MODE: MODE_DETECTED})
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"device": ids["device_id"]})
    assert result["step_id"] == "detected_entities"

    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {
            CONF_CHARGE_CONTROL: "switch.zaptec_charger_operation_mode",
            CONF_CURRENT_LIMIT: _own(hass, "number"),
            CONF_ENERGY_REGISTER_ENTITY: _own(hass, "sensor", "energy"),
        },
    )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_CURRENT_LIMIT: ERR_OWN_ENTITY, CONF_ENERGY_REGISTER_ENTITY: ERR_OWN_ENTITY}
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_the_options_flow_refuses_them_and_stores_nothing(hass: HomeAssistant) -> None:
    charger = await _first_charger(hass)
    before = dict(charger.data)
    result = await hass.config_entries.options.async_init(charger.entry_id)
    assert result["step_id"] == "init"

    result = await hass.config_entries.options.async_configure(
        result["flow_id"],
        {
            CONF_CHARGE_CONTROL: charger.data[CONF_CHARGE_CONTROL],
            CONF_CURRENT_LIMIT: _own(hass, "number"),
            CONF_ENERGY_REGISTER_ENTITY: _own(hass, "sensor", "energy"),
        },
    )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {CONF_CURRENT_LIMIT: ERR_OWN_ENTITY, CONF_ENERGY_REGISTER_ENTITY: ERR_OWN_ENTITY}
    assert dict(hass.config_entries.async_get_entry(charger.entry_id).data) == before


async def test_the_cards_editor_refuses_them_per_field_and_stores_nothing(hass: HomeAssistant, hass_ws_client) -> None:
    charger = await _first_charger(hass)
    before = dict(charger.data)
    client = await admin(hass, hass_ws_client)

    result = (
        await ws_call(
            client,
            update_entity_config_message(
                charger.entry_id,
                scope="charger",
                changes={
                    "current_limit": _own(hass, "number"),
                    "energy_register_entity": _own(hass, "sensor", "energy"),
                },
            ),
        )
    )["result"]

    assert result["ok"] is False and result["error"] == "spotnav_invalid_value"
    assert {(e["field"], e["code"]) for e in result["field_errors"]} == {
        ("current_limit", ERR_OWN_ENTITY),
        ("energy_register_entity", ERR_OWN_ENTITY),
    }
    assert dict(hass.config_entries.async_get_entry(charger.entry_id).data) == before


@pytest.mark.parametrize("language", sorted(path.stem for path in TRANSLATIONS.glob("*.json")))
def test_both_flows_say_it_in_every_language(language: str) -> None:
    texts = json.loads((TRANSLATIONS / f"{language}.json").read_text(encoding="utf-8"))

    assert "SpotNav" in texts["config"]["error"][ERR_OWN_ENTITY]
    assert texts["options"]["error"][ERR_OWN_ENTITY] == texts["config"]["error"][ERR_OWN_ENTITY]
