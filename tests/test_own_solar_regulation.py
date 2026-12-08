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

from dataclasses import replace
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
from custom_components.spotnav.site.solar_surplus import SolarConfig, SolarController, SolarObservation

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


def _obs(now: float, *, grid_w: float = 3000.0, active: bool | None = None) -> SolarObservation:
    """An observation with the site importing `grid_w` (no surplus at all unless negative)."""
    return SolarObservation(
        now=now,
        signed_grid_w={phase: grid_w / 3 for phase in PHASES},
        voltage_v={phase: 230.0 for phase in PHASES},
        car_delivered_a={phase: 0.0 for phase in PHASES},
        battery_w=None,
        car_phases=PHASES,
        own_regulation_active=active,
    )


def _solar() -> SolarController:
    return SolarController(SolarConfig(own_regulation=True))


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


# --- the pure rules (`site/solar_surplus.py`)


def test_the_chargers_own_regulation_is_selected_at_once_with_no_surplus_asked_for() -> None:
    solar = _solar()

    verdict = solar.observe(_obs(0.0))

    assert (verdict.action, verdict.reason, verdict.state) == ("start", "own_regulation_start", "on")
    assert verdict.requested_a == 16.0, "the ceiling: the charger regulates below it"
    assert solar.running


def test_no_surplus_stops_nothing_on_the_chargers_own_regulation() -> None:
    solar = _solar()
    solar.observe(_obs(0.0))

    verdicts = [solar.observe(_obs(float(now), active=True)) for now in range(10, 7200, 10)]

    assert {(v.action, v.reason, v.state) for v in verdicts} == {("hold", "own_regulation", "on")}
    assert solar.keeps_running(_obs(7200.0, active=True)) is True, "and a strategy change keeps the charge"


def test_a_missing_reading_changes_nothing_on_the_chargers_own_regulation() -> None:
    solar = _solar()
    solar.observe(_obs(0.0))
    blind = replace(_obs(10.0, active=True), signed_grid_w={phase: None for phase in PHASES})

    verdicts = [solar.observe(replace(blind, now=float(now))) for now in range(10, 3600, 10)]

    assert {(v.action, v.reason) for v in verdicts} == {("hold", "own_regulation")}


def test_a_charger_found_off_its_own_regulation_is_put_back_and_no_more_often_than_the_retry() -> None:
    """A plan window's end leaves the charger on the start option: the sun selects the charger's own mode again."""
    solar = _solar()
    solar.observe(_obs(0.0))
    # A plan window held the charge meanwhile: what the sun decided was never carried out.
    solar.release_request()

    back = solar.observe(_obs(600.0, active=False))
    soon = solar.observe(_obs(660.0, active=False))
    later = solar.observe(_obs(600.0 + 120.0, active=False))

    assert (back.action, back.reason) == ("start", "own_regulation_start")
    assert (soon.action, soon.reason) == ("hold", "own_regulation")
    assert (later.action, later.reason) == ("start", "own_regulation_start")


def test_a_charger_that_does_not_take_its_own_mode_is_asked_less_and_less_often_and_says_so() -> None:
    """A zappi that wants a PIN or a charge card before each session leaves Stopped for no command."""
    solar = _solar()
    first = solar.observe(_obs(0.0, active=False))
    sends = [0.0] if first.action == "start" else []
    reasons: dict[float, str] = {}
    for now in range(10, 7200, 10):
        verdict = solar.observe(_obs(float(now), active=False))
        if verdict.action == "start":
            sends.append(float(now))
        else:
            reasons[float(now)] = verdict.reason

    assert sends == [0.0, 120.0, 360.0, 840.0, 1800.0, 3600.0, 5400.0], "120 s, then doubled, at most each half hour"
    assert reasons[60.0] == "own_regulation", "the first selection has its time"
    assert reasons[130.0] == "own_regulation_refused" and reasons[7000.0] == "own_regulation_refused"

    taken = solar.observe(_obs(7300.0, active=True))
    assert (taken.action, taken.reason) == ("hold", "own_regulation")
    again = solar.observe(_obs(7310.0, active=False))
    soon = solar.observe(_obs(7320.0, active=False))
    assert (again.action, soon.reason) == ("start", "own_regulation"), "taken once, the count starts afresh"


def test_an_unreadable_mode_is_not_taken_for_a_charger_off_its_own_regulation() -> None:
    solar = _solar()
    solar.observe(_obs(0.0))
    solar.release_request()

    assert solar.observe(_obs(600.0, active=None)).action == "hold"


def test_after_a_stop_the_chargers_own_regulation_waits_the_minimum_off_time() -> None:
    solar = _solar()
    solar.observe(_obs(0.0))
    solar.charge_ended(100.0, "charger_stopped")

    waiting = solar.observe(_obs(200.0))
    again = solar.observe(_obs(100.0 + 300.0))

    assert (waiting.action, waiting.reason, waiting.state) == ("hold", "arming_min_off_wait", "off")
    assert (again.action, again.reason) == ("start", "own_regulation_start")


def test_a_car_at_its_own_limit_is_not_put_back_on_the_chargers_own_regulation() -> None:
    solar = _solar()
    solar.observe(_obs(0.0))
    solar.charge_ended(100.0, "vehicle_full")

    verdict = solar.observe(_obs(100.0 + 3600.0))

    assert (verdict.action, verdict.reason, verdict.state) == ("hold", "vehicle_full", "off")


def test_a_charge_the_charger_began_by_itself_is_kept_on_its_own_regulation_whatever_the_surplus() -> None:
    solar = _solar()

    verdict = solar.take_over(_obs(0.0, grid_w=5000.0))

    assert (verdict.action, verdict.reason, verdict.state) == ("start", "own_regulation_start", "on")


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
