"""The sun handed to the charger's own solar regulation (a zappi's Eco+). There is no setting for it: the charger's
profile names the mode, and a charger added with it, whose status is read, on a site with a solar source and no home
battery, is handed the sun.

Under Solar and Hybrid the sun's start selects the charger's own mode and the charger follows the surplus by itself:
SpotNav asks for no surplus first, stops nothing for want of it and writes no current. A plan window's start still
selects the start option (Fast), also when the charger already charges on its own regulation, and the sun puts the
charger back on it afterwards. Anywhere else a charger is switched whole between its start and stop options, as
before.

The pure rules are `site/solar_surplus.py`'s; the charger's words for the three roles are its profile's alone
(`execution/charger_profiles.py`); the whole stack is `tests/world.py`'s charger, site and coordinator.
"""

from __future__ import annotations

from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.data_entry_flow import FlowResultType

from custom_components.spotnav.const import (
    CONF_CHARGING_STATE,
    CONF_ENTRY_TYPE,
    CONF_MODE,
    DOMAIN,
    ENTRY_TYPE_CHARGER,
    MODE_DETECTED,
)
from custom_components.spotnav.execution.charger_profiles import _PROFILES
from custom_components.spotnav.execution.chargers.base import MODE_OTHER
from custom_components.spotnav.execution.controller import ChargingController
from custom_components.spotnav.flows.charger_detection import detect_charger

from .charger_helpers import detected_config
from .charger_shapes import register_shape, SHAPES

pytestmark = pytest.mark.usefixtures("offline_relay")

PHASES = ("L1", "L2", "L3")
CHARGER = "solar_charger"

SELECT = "select.myenergi_charge_mode"
PLUG = "sensor.myenergi_plug_status"
STATUS = "sensor.myenergi_status"
POWER = "sensor.myenergi_power_ct_internal_load"
PHASE_SETTING = "select.myenergi_phase_setting"
OPTIONS = {"options": ["Fast", "Eco", "Eco+", "Stopped"]}
PHASE_OPTIONS = {"options": ["1", "3", "auto"]}
WATTS = {"unit_of_measurement": "W", "device_class": "power"}
GREEN_LEVEL = "number.myenergi_minimum_green_level"
PERCENT = {"unit_of_measurement": "%", "min": 1, "max": 100, "step": 1}
#: A zappi whose status is not read (one added before its plug status was): never handed the sun.
NO_STATUS: dict[str, Any] = {CONF_CHARGING_STATE: None}


def _obedient_select(hass: HomeAssistant, options: dict[str, Any]) -> list[str]:
    """A select that takes what it is told; returns the options selected, in order."""
    selected: list[str] = []

    async def select_option(call: ServiceCall) -> None:
        selected.append(call.data["option"])
        hass.states.async_set(call.data["entity_id"], call.data["option"], options)

    hass.services.async_register("select", "select_option", select_option)
    return selected


async def _zappi(hass: HomeAssistant, **config: Any) -> tuple[ChargingController, list[str]]:
    """A bare controller of a detected zappi with a car plugged in, and what was selected on it."""
    ids = register_shape(hass, SHAPES["myenergi"])
    found = detect_charger(hass, ids["device_id"])
    selected = _obedient_select(hass, OPTIONS)
    hass.states.async_set(PLUG, "EV Connected")
    controller = ChargingController(hass, "entry_zappi", detected_config(found) | config)
    await controller.async_initialize()
    return controller, selected


# --- the profiles: only they name a charger's words (`execution/charger_profiles.py`)


async def test_a_mode_of_the_zappi_that_is_none_of_the_three_roles_reads_as_another(hass: HomeAssistant) -> None:
    controller, _selected = await _zappi(hass)

    hass.states.async_set(SELECT, "Eco", OPTIONS)

    assert controller.adapter.path.mode() == MODE_OTHER
    await controller.async_shutdown()


def test_every_profile_that_names_an_own_solar_mode_says_what_waiting_for_surplus_reads() -> None:
    """Without it a car the charger holds back for want of surplus would be taken for one that stopped drawing."""
    named = [profile for profile in _PROFILES if profile.start_stop and profile.start_stop.own_solar_options]

    # The zappi alone: an SMA EV Charger's Optimised charging has the shape, and is left out until it is tried.
    assert sorted(profile.platform for profile in named) == ["myenergi"]
    for profile in named:
        assert profile.own_solar_waiting_values and profile.status_keys, profile.platform


# --- no setting: who is handed the sun (`ChargingController.own_solar_regulation`), and the app's status line


async def _added(hass: HomeAssistant, shape: str, **changed: Any) -> dict[str, Any]:
    """The config-entry data the flow stores for a charger added from its device, with what detection suggested
    unless `changed` says otherwise (an empty value: the field left empty)."""
    ids = register_shape(hass, SHAPES[shape])
    flow = hass.config_entries.flow
    result = await flow.async_init(DOMAIN, context={"source": "user"})
    result = await flow.async_configure(result["flow_id"], {CONF_ENTRY_TYPE: ENTRY_TYPE_CHARGER})
    result = await flow.async_configure(result["flow_id"], {CONF_MODE: MODE_DETECTED})
    result = await flow.async_configure(result["flow_id"], {"device": ids["device_id"]})
    assert result["step_id"] == "detected_entities"
    suggested = {str(key): (key.description or {}).get("suggested_value") for key in result["data_schema"].schema}
    answers = {key: value for key, value in (suggested | changed).items() if value not in (None, "")}
    result = await flow.async_configure(result["flow_id"], answers)
    assert result["type"] == FlowResultType.CREATE_ENTRY
    return dict(result["data"])


async def test_a_zappi_is_added_with_its_own_solar_mode_in_its_path_and_no_setting(hass: HomeAssistant) -> None:
    data = await _added(hass, "myenergi")

    assert data["control_path"]["own_solar_option"] == "Eco+"
    assert "own_solar_regulation" not in data


async def test_an_sma_ev_charger_is_added_without_one(hass: HomeAssistant) -> None:
    """Its Optimised charging needs a Sunny Home Manager and is untried on hardware."""
    data = await _added(hass, "smaev")

    assert "own_solar_option" not in data["control_path"]
