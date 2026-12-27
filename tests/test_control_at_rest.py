"""A charge control that is unavailable while the charger's own status says there is nothing to start or stop.

Zaptec's charge switch is unavailable by design whenever no command is valid: with no car plugged in, and after a
charge the car ended. That is no lost charger: the card says no fault and the notifier no offline charger. The
fault stays for a status that says a car is there to charge, and for one that is missing or cannot be read.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import patch

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav.api import dashboard as dashboard_api
from custom_components.spotnav.const import CONF_ENTRY_TYPE, DOMAIN, ENTRY_TYPE_CHARGER
from custom_components.spotnav.execution.charger_entities import (
    charge_control_problem,
    CONTROL_UNAVAILABLE,
    CONTROL_UNAVAILABLE_S,
)
from custom_components.spotnav.flows.charger_detection import detect_charger
from custom_components.spotnav.runtime import charger_data, controller_for

from .charger_helpers import detected_config
from .charger_shapes import register_shape, SHAPES
from .world import setup_charger

pytestmark = pytest.mark.usefixtures("offline_relay")

SWITCH = "switch.zaptec_charger_operation_mode"
STATUS = "sensor.zaptec_charger_operation_mode"
UTCNOW = "custom_components.spotnav.execution.charger_entities.dt_util.utcnow"


async def _zaptec(hass: HomeAssistant) -> MockConfigEntry:
    ids = register_shape(hass, SHAPES["zaptec"])
    found = detect_charger(hass, ids["device_id"])
    entry = MockConfigEntry(
        domain=DOMAIN,
        entry_id="det_zaptec",
        title="Zaptec",
        data={CONF_ENTRY_TYPE: ENTRY_TYPE_CHARGER, "webhook_id": "hook-zaptec", **detected_config(found)},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _status_codes(hass: HomeAssistant, entry: MockConfigEntry) -> list[str]:
    status = dashboard_api.serialize_status(dashboard_api.capture_dashboard(hass, entry))
    return [line["code"] for line in status["lines"]]


@pytest.mark.parametrize("status", ["disconnected", "connected_finished", "Disconnected"])
async def test_no_fault_and_no_offline_charger_while_the_status_says_nothing_is_to_start(
    hass: HomeAssistant, status: str
) -> None:
    entry = await _zaptec(hass)
    hass.states.async_set(STATUS, status)
    hass.states.async_set(SWITCH, "unavailable")
    later = hass.states.get(SWITCH).last_changed + timedelta(seconds=CONTROL_UNAVAILABLE_S + 60)

    with patch(UTCNOW, return_value=later):
        captured = dashboard_api.capture_charger(hass, entry)
        codes = _status_codes(hass, entry)
        facts = charger_data(hass, entry.entry_id).notifier._expectation(dt_util.utcnow())

    assert (captured.available, captured.problem, captured.problem_entity) == (True, None, None)
    assert "charger_unavailable" not in codes
    assert (facts.available, facts.offline) == (True, False)


@pytest.mark.parametrize(
    "status", ["connected_charging", "connected_requesting", "unavailable", "unknown", None, "something_new"]
)
async def test_the_fault_stays_while_a_car_is_there_to_charge_or_the_status_says_nothing(
    hass: HomeAssistant, status: str | None
) -> None:
    entry = await _zaptec(hass)
    if status is None:
        hass.states.async_remove(STATUS)
    else:
        hass.states.async_set(STATUS, status)
    hass.states.async_set(SWITCH, "unavailable")
    later = hass.states.get(SWITCH).last_changed + timedelta(seconds=CONTROL_UNAVAILABLE_S + 60)

    with patch(UTCNOW, return_value=later):
        captured = dashboard_api.capture_charger(hass, entry)
        codes = _status_codes(hass, entry)
        facts = charger_data(hass, entry.entry_id).notifier._expectation(dt_util.utcnow())

    assert (captured.available, captured.problem, captured.problem_entity) == (False, CONTROL_UNAVAILABLE, SWITCH)
    assert "charger_unavailable" in codes
    assert (facts.available, facts.offline) == (False, True)


async def test_the_fault_comes_at_once_when_a_car_is_plugged_in_at_a_control_long_unavailable(
    hass: HomeAssistant,
) -> None:
    entry = await _zaptec(hass)
    hass.states.async_set(STATUS, "disconnected")
    hass.states.async_set(SWITCH, "unavailable")
    later = hass.states.get(SWITCH).last_changed + timedelta(seconds=CONTROL_UNAVAILABLE_S + 60)

    with patch(UTCNOW, return_value=later):
        assert dashboard_api.capture_charger(hass, entry).problem is None
        hass.states.async_set(STATUS, "connected_requesting")
        assert dashboard_api.capture_charger(hass, entry).problem == CONTROL_UNAVAILABLE


async def test_a_charger_without_a_status_sensor_is_never_at_rest(hass: HomeAssistant) -> None:
    hass.states.async_set("switch.garage", "off")
    entry = await setup_charger(hass, charge_control="switch.garage")
    hass.states.async_set("switch.garage", "unavailable")
    later = hass.states.get("switch.garage").last_changed + timedelta(seconds=CONTROL_UNAVAILABLE_S)

    assert controller_for(hass, entry.entry_id).adapter.control_at_rest() is False
    with patch(UTCNOW, return_value=later):
        assert dashboard_api.capture_charger(hass, entry).problem == CONTROL_UNAVAILABLE
        # A disabled or missing control is a fault whatever the status says.
        assert charge_control_problem(hass, "switch.never_there", at_rest=True) == "control_missing"
