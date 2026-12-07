"""What a charger the site reads no current for draws, as what measures reads it (`solar_execution.charger_draw_w`).

The field case, 2026-12-04 to 2026-12-06: a myenergi zappi has power sensors only (its CTs in W) and no status sensor
was stored for it, so the site, with no current source for it, read its draw as unknown, and every hour it was a member
was kept without a house figure. Its own power sensor (`PlatformProfile.energy_power_keys`) now says what it draws for
the hour tracker, the house figures and the import target's house; load balancing keeps what it had.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_mock_service, MockConfigEntry

from custom_components.spotnav.const import (
    CONF_CHARGING_STATE,
    CONF_ENERGY_REGISTER_ENTITY,
    CONF_ENERGY_REGISTER_IS_SESSION,
    CONF_ENTRY_TYPE,
    DOMAIN,
    ENTRY_TYPE_CHARGER,
    MEASUREMENT_MODE_DERIVED,
)
from custom_components.spotnav.execution.solar_execution import site_car_w, site_net_grid_w
from custom_components.spotnav.flows.charger_detection import detect_charger
from custom_components.spotnav.site import import_target_hold

from .charger_helpers import detected_config
from .charger_shapes import POWER_W, register_shape, SHAPES
from .helpers import make_site_entry
from .world import controller_of, set_derived_site_entities

MODE = "select.myenergi_charge_mode"
OPTIONS = {"options": ["Fast", "Eco", "Eco+", "Stopped"]}
POWER = "sensor.myenergi_power_ct_internal_load"
PLUG = "sensor.myenergi_plug_status"


async def _world(hass: HomeAssistant, *, mode: str, power_w: str, status_stored: bool = False):
    """A derived site with a zappi whose measured source was skipped, stored as the field case's was: its per-session
    register taken in the flow and, unless `status_stored`, no status sensor."""
    ids = register_shape(hass, SHAPES["myenergi"])
    hass.states.async_set(MODE, mode, OPTIONS)
    hass.states.async_set(POWER, power_w, POWER_W)
    async_mock_service(hass, "select", "select_option")
    found = detect_charger(hass, ids["device_id"])
    data = {
        CONF_ENTRY_TYPE: ENTRY_TYPE_CHARGER,
        "webhook_id": "hook-zappi",
        **detected_config(found),
        CONF_ENERGY_REGISTER_ENTITY: found.session_energy_register,
        CONF_ENERGY_REGISTER_IS_SESSION: True,
    }
    if not status_stored:
        data[CONF_CHARGING_STATE] = None
    charger = MockConfigEntry(domain=DOMAIN, entry_id="zappi", title="Zappi", data=data)
    charger.add_to_hass(hass)
    assert await hass.config_entries.async_setup(charger.entry_id)
    await hass.async_block_till_done()
    site_entry = make_site_entry(
        hass,
        entry_id="hemma",
        charger_entry_ids=[charger.entry_id],
        measurement_mode=MEASUREMENT_MODE_DERIVED,
        derived_entities=set_derived_site_entities(hass, "hemma", 600.0),
        phase_wiring={charger.entry_id: {"phases": 3, "phase": None, "measured_source_declined": True}},
    )
    assert await hass.config_entries.async_setup(site_entry.entry_id)
    await hass.async_block_till_done()
    return controller_of(hass, charger.entry_id), controller_of(hass, site_entry.entry_id)


async def test_a_charging_zappi_is_read_by_its_own_power(hass: HomeAssistant) -> None:
    charger, site = await _world(hass, mode="Fast", power_w="10611")

    assert charger.own_power_entity_id == POWER
    assert site_car_w(hass, site, idle_unread_as_zero=True) == 10611.0
    # The import target reads it too; nothing else that steers does.
    assert site_car_w(hass, site, own_power=True) == 10611.0
    assert site_car_w(hass, site) is None


async def test_the_import_target_never_takes_an_unread_zappi_for_idle(hass: HomeAssistant) -> None:
    """Its power unreadable and no status: the measuring readers' idle rules do not reach the import target."""
    _charger, site = await _world(hass, mode="Stopped", power_w="unavailable")

    assert site_car_w(hass, site, own_power=True) is None


async def test_a_stopped_zappi_draws_what_its_power_reads(hass: HomeAssistant) -> None:
    _charger, site = await _world(hass, mode="Stopped", power_w="0")

    assert site_car_w(hass, site, idle_unread_as_zero=True) == 0.0


async def test_an_unreadable_power_leaves_a_charging_zappi_unknown(hass: HomeAssistant) -> None:
    _charger, site = await _world(hass, mode="Fast", power_w="unavailable")

    assert site_car_w(hass, site, idle_unread_as_zero=True) is None


async def test_with_its_plug_status_an_idle_zappi_with_no_power_reading_draws_nothing(hass: HomeAssistant) -> None:
    """The plug status alone says no car draws, as for any charger whose connection says so."""
    _charger, site = await _world(hass, mode="Fast", power_w="unavailable", status_stored=True)

    hass.states.async_set(PLUG, "Waiting for EV")
    assert site_car_w(hass, site, idle_unread_as_zero=True) == 0.0
    hass.states.async_set(PLUG, "Charging")
    assert site_car_w(hass, site, idle_unread_as_zero=True) is None


async def test_the_import_targets_house_is_known_with_a_charging_zappi(hass: HomeAssistant, monkeypatch) -> None:
    """The field case's site under an import target: the hour's budget is given a house figure, the grid less the
    zappi's own power, and none once that power cannot be read."""
    _charger, site = await _world(hass, mode="Fast", power_w="10611")
    monkeypatch.setattr(site, "_active_control_allowed", lambda: True)
    houses: list[float | None] = []

    def _budget(**kwargs):
        houses.append(kwargs["house_w"])
        return None, "captured"

    monkeypatch.setattr(import_target_hold, "hour_budget", _budget)
    site._import_target_hold._import_target_budget(5.0, dt_util.utcnow())
    hass.states.async_set(POWER, "unavailable", POWER_W)
    site._import_target_hold._import_target_budget(5.0, dt_util.utcnow())

    grid_w = site_net_grid_w(site)
    assert grid_w is not None
    assert houses == [grid_w - 10611.0, None]


async def test_the_import_target_reads_no_power_from_before_spotnavs_stop(hass: HomeAssistant, freezer: Any) -> None:
    """A zappi's CT power stays at the charge's until its cloud's next poll: after SpotNav stops it, that reading is
    not the car's draw for the import target (the house would read that much lower and the hour give chargers too much
    room), until a reading after the stop. What only measures keeps the 660 s rule."""
    charger, site = await _world(hass, mode="Fast", power_w="10611")
    assert site_car_w(hass, site, own_power=True) == 10611.0

    freezer.tick(timedelta(seconds=5))
    await charger.async_stop()
    await hass.async_block_till_done()
    assert charger.last_switch_command is not None and charger.last_switch_command[0] == "off"
    assert site_car_w(hass, site, own_power=True) is None
    assert site_car_w(hass, site, idle_unread_as_zero=True) == 10611.0

    freezer.tick(timedelta(seconds=60))
    hass.states.async_set(POWER, "0", POWER_W)
    assert site_car_w(hass, site, own_power=True) == 0.0
