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
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.spotnav.api.webhook import _status_for_app, APP_READS_OWN_SOLAR
from custom_components.spotnav.const import (
    CONF_BATTERY_AGGREGATE_POWER_ENTITY,
    CONF_CHARGING_STATE,
    CONF_ENTRY_TYPE,
    CONF_GRID_POWER_SOURCE,
    CONF_IMPORT_TARGET_KW,
    CONF_MEASUREMENT_MODE,
    CONF_MODE,
    DOMAIN,
    ENTRY_TYPE_CHARGER,
    MEASUREMENT_MODE_DIRECT,
    MODE_DETECTED,
)
from custom_components.spotnav.execution.charger_profiles import _PROFILES
from custom_components.spotnav.execution.chargers.base import MODE_OTHER, MODE_OWN_SOLAR, MODE_START
from custom_components.spotnav.execution.controller import ChargingController, ChargingExecutionError, ChargingPlan
from custom_components.spotnav.execution.controller.const import OVERLOAD_STOPPED_STORE_KEY
from custom_components.spotnav.execution.controller.decide.missed_unplug import SETTLE_S, SIGNAL_SESSION_REGISTER
from custom_components.spotnav.execution.controller.records import store_key
from custom_components.spotnav.execution.hybrid_execution import charge_power_limits
from custom_components.spotnav.execution.solar_execution import sun_runs_charger
from custom_components.spotnav.flows.charger_detection import detect_charger
from custom_components.spotnav.planning.auto_settings import STRATEGY_HYBRID, STRATEGY_SOLAR
from custom_components.spotnav.runtime import charger_data, controller_for, domain_data
from custom_components.spotnav.sessions.inputs import pause_facts, solar_share_of
from custom_components.spotnav.site.solar_surplus import SolarConfig, SolarController, SolarObservation

from .charger_helpers import detected_config
from .charger_shapes import ENERGY_KWH, register_shape, SHAPES
from .messages import get_message
from .world import (
    admin,
    controller_of,
    PHASES as SITE_PHASES,
    set_charger_delivered_a,
    set_site_power_w,
    solar_setup,
    tick_site,
    ws_call,
)

pytestmark = pytest.mark.usefixtures("offline_relay")

PHASES = ("L1", "L2", "L3")
CHARGER = "solar_charger"

SELECT = "select.myenergi_charge_mode"
PLUG = "sensor.myenergi_plug_status"
STATUS = "sensor.myenergi_status"
REGISTER = "sensor.myenergi_charge_added"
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


async def _restarted(hass: HomeAssistant, controller: ChargingController) -> ChargingController:
    """The same zappi after a restart of Home Assistant: a new controller, restored from what the old one saved."""
    await hass.async_block_till_done()
    await controller.async_shutdown()
    device_id = er.async_get(hass).async_get(SELECT).device_id
    restarted = ChargingController(hass, controller.entry_id, detected_config(detect_charger(hass, device_id)))
    await restarted.async_initialize()
    return restarted


async def _stack(
    hass: HomeAssistant, strategy: str, *, status: bool = True, **setup: Any
) -> tuple[Any, Any, Any, Any, list[str]]:
    """A zappi on a site that imports 2 kW on each phase: `(controller, site, coordinator, clock, selected)`."""
    ids = register_shape(hass, SHAPES["myenergi"])
    found = detect_charger(hass, ids["device_id"])
    hass.states.async_set(PLUG, "EV Connected")
    config = detected_config(found) | ({} if status else NO_STATUS)
    _charger, site_entry, controller, coordinator, clock, _on, _off = await solar_setup(
        hass, strategy=strategy, charger_config=config, **setup
    )
    # The site's own setup evaluated once already, before the select below could answer: the start it sent then
    # changed nothing, so the sun sends it again once its retry has passed (as after any command the charger lost).
    selected = _obedient_select(hass, OPTIONS)
    set_site_power_w(hass, "solar_site", 2000.0)
    clock.value = 130.0
    return controller, controller_of(hass, site_entry.entry_id), coordinator, clock, selected


def _later_window() -> ChargingPlan:
    """An Auto-shaped plan whose one window opens in two hours: a new plan with no window open now."""
    start = dt_util.utcnow() + timedelta(hours=2)
    return ChargingPlan(
        start=start.isoformat(),
        end=(start + timedelta(hours=1)).isoformat(),
        amps=16,
        phases=3,
        auto_identity="own-solar-test-later",
    )


def _window(minutes_left: float) -> ChargingPlan:
    """An Auto-shaped plan whose one window opened a minute ago."""
    now = dt_util.utcnow()
    return ChargingPlan(
        start=(now - timedelta(minutes=1)).isoformat(),
        end=(now + timedelta(minutes=minutes_left)).isoformat(),
        amps=16,
        phases=3,
        auto_identity="own-solar-test",
    )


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


def test_a_new_plug_in_and_an_empty_charger_start_the_wait_for_the_chargers_own_mode_afresh() -> None:
    """Yesterday's refusals are not held against today's car: the first selection has its two minutes again."""
    for forget in ("new_plug_in", "car_absent"):
        solar = _solar()
        for now in range(0, 7000, 10):
            solar.observe(_obs(float(now), active=False))
        assert solar.observe(_obs(7000.0, active=False)).reason == "own_regulation_refused"

        if forget == "new_plug_in":
            solar.new_plug_in()
        else:
            solar.car_absent(_obs(7010.0, active=False))
        first = solar.observe(_obs(7020.0, active=False))
        soon = solar.observe(_obs(7050.0, active=False))
        again = solar.observe(_obs(7020.0 + 120.0, active=False))

        assert (first.action, first.reason) == ("start", "own_regulation_start"), forget
        assert (soon.action, soon.reason) == ("hold", "own_regulation"), forget
        assert again.action == "start", forget


def test_an_unreadable_mode_is_not_taken_for_a_charger_off_its_own_regulation() -> None:
    solar = _solar()
    solar.observe(_obs(0.0))
    solar.release_request()

    assert solar.observe(_obs(600.0, active=None)).action == "hold"


def test_while_load_balancing_holds_the_charge_back_the_chargers_own_mode_is_not_selected() -> None:
    """Fuse first. In its own mode the charger may draw its whole current (a boost timer, a share from the grid), and
    the sun's start asks room for the minimum only: stopped out of it by load balancing, the mode is the regulator's
    to give back. Neither the retry nor a first start selects it meanwhile, and no retry is counted."""
    solar = _solar()
    assert solar.observe(_obs(0.0)).action == "start"

    for now in (130.0, 400.0, 4000.0):
        held = solar.observe(replace(_obs(now, active=False), balancing_holds=True))
        assert (held.action, held.state, held.reason) == ("hold", "on", "own_regulation"), now

    assert solar.observe(_obs(4010.0, active=True)).action == "hold", "the regulator gave the mode back"
    assert solar.observe(_obs(4020.0, active=False)).action == "start", "found off it later: put back as ever"

    fresh = _solar()
    waiting = fresh.observe(replace(_obs(0.0), balancing_holds=True))
    assert (waiting.action, waiting.state) == ("hold", "off"), "a first start waits too (after a restart)"
    assert fresh.observe(_obs(10.0)).action == "start"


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


# --- the charger (`execution/controller/start.py`, `execution/chargers/`)


async def test_the_suns_start_selects_the_zappis_own_regulation(hass: HomeAssistant) -> None:
    controller, selected = await _zappi(hass)
    assert controller.own_solar_regulation is True

    assert await controller.async_start(cause="solar") is True

    assert selected == ["Eco+"]
    assert controller.adapter.path.mode() == MODE_OWN_SOLAR and controller.on_own_solar is True
    # A start is in effect while the zappi waits for surplus: nothing reads this as a charger that went off.
    assert controller.charge_control_on is True and controller.charging is False
    await controller.async_shutdown()


async def test_a_start_that_is_not_the_suns_selects_fast_also_while_the_zappi_charges_on_its_own_regulation(
    hass: HomeAssistant,
) -> None:
    """A plan window's start must change the mode: the charge runs already, but on the surplus alone."""
    controller, selected = await _zappi(hass)
    await controller.async_start(cause="solar")
    hass.states.async_set(PLUG, "Charging")
    assert controller.charging is True
    # What a window's start reads as a start in effect is one in the plan's own mode.
    assert controller._plan_start_in_effect is False  # noqa: SLF001

    assert await controller.async_start() is True

    assert selected == ["Eco+", "Fast"]
    assert controller.adapter.path.mode() == MODE_START and controller._plan_start_in_effect is True  # noqa: SLF001
    await controller.async_shutdown()


async def test_the_suns_start_puts_a_zappi_left_on_fast_back_on_its_own_regulation(hass: HomeAssistant) -> None:
    controller, selected = await _zappi(hass)
    await controller.async_start()
    hass.states.async_set(PLUG, "Charging")

    assert await controller.async_start(cause="solar") is True

    assert selected == ["Fast", "Eco+"]
    await controller.async_shutdown()


async def test_a_start_already_in_effect_in_the_mode_asked_for_is_not_sent_again(hass: HomeAssistant) -> None:
    controller, selected = await _zappi(hass)
    await controller.async_start(cause="solar")

    assert await controller.async_start(cause="solar") is True

    assert selected == ["Eco+"]
    await controller.async_shutdown()


async def test_nothing_is_sent_to_a_charging_zappi_whose_mode_cannot_be_read(hass: HomeAssistant) -> None:
    """Unreadable is not the other mode: a start in effect is left as it is."""
    controller, selected = await _zappi(hass)
    await controller.async_start(cause="solar")
    hass.states.async_set(PLUG, "Charging")
    hass.states.async_set(SELECT, "unavailable")

    assert await controller.async_start() is True

    assert selected == ["Eco+"]
    await controller.async_shutdown()


async def test_waiting_for_surplus_on_its_own_regulation_the_zappi_holds_the_car_back_itself(
    hass: HomeAssistant,
) -> None:
    """`EV Connected` in Eco+ is the zappi not offering a charge yet, not a car that stopped drawing. It is not the
    charger's own schedule or load balancing either, which the card would name."""
    controller, _selected = await _zappi(hass)
    assert controller.waits_in_own_solar is False  # Stopped: nothing is held back, nothing was asked for

    await controller.async_start(cause="solar")
    assert controller.waits_in_own_solar is True
    assert controller.held_by_charger is False

    hass.states.async_set(PLUG, "Waiting for EV")  # offered, and the car takes nothing: the car's own doing
    assert controller.waits_in_own_solar is False
    await controller.async_shutdown()


async def test_a_charge_that_begins_long_after_the_suns_start_is_still_the_suns(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The zappi begins it when the surplus comes, hours after Eco+ was selected: the session's start is the sun's."""
    controller, _selected = await _zappi(hass)
    await controller.async_start(cause="solar")

    freezer.tick(timedelta(hours=3))
    hass.states.async_set(PLUG, "Charging")

    assert controller.on_own_solar is True and controller.charge_origin == "solar"
    assert controller.consume_start_cause() == "solar"
    await controller.async_shutdown()


async def test_a_charge_the_zappis_boost_timer_begins_in_eco_plus_is_not_the_suns(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The timer charges from the grid at night: the session is the charger's own, outside what SpotNav planned."""
    controller, _selected = await _zappi(hass)
    await controller.async_start(cause="solar")

    freezer.tick(timedelta(hours=3))
    hass.states.async_set(STATUS, "Boosting")
    hass.states.async_set(PLUG, "Charging")

    assert controller.on_own_solar is True and controller.boosts_on_own_solar is True
    assert controller.consume_start_cause() == "charger_own"

    hass.states.async_set(STATUS, "Charging")  # the surplus came: the zappi's own regulation, the sun's charge
    assert controller.boosts_on_own_solar is False
    assert controller.consume_start_cause() == "solar"
    await controller.async_shutdown()


async def test_a_car_plugged_in_while_the_boost_timer_is_on_charges_by_the_timer_not_the_sun(
    hass: HomeAssistant,
) -> None:
    """The sun's start selects Eco+ and the zappi boosts at once: the start that was just sent does not name it."""
    controller, _selected = await _zappi(hass)
    await controller.async_start(cause="solar")
    hass.states.async_set(STATUS, "Boosting")
    hass.states.async_set(PLUG, "Charging")

    assert controller.consume_start_cause() == "charger_own"
    await controller.async_shutdown()


async def test_a_persons_start_is_theirs_whatever_the_zappis_status_reads(hass: HomeAssistant) -> None:
    controller, _selected = await _zappi(hass)
    await controller.async_start(manual=True)
    hass.states.async_set(STATUS, "Boosting")
    hass.states.async_set(PLUG, "Charging")

    assert controller.consume_start_cause() == "manual"
    await controller.async_shutdown()


async def test_the_switched_current_is_not_learnt_from_the_edges_of_the_zappis_own_regulation(
    hass: HomeAssistant,
) -> None:
    """The site's step at such a start or stop is the surplus the zappi took, never what it draws on Fast."""
    controller, _selected = await _zappi(hass)

    await controller.async_start(cause="solar")
    assert controller.last_switch_command[0] == "on" and controller.last_switch_own_solar is True
    await controller.async_stop()
    assert controller.last_switch_command[0] == "off" and controller.last_switch_own_solar is True

    await controller.async_start()
    assert controller.last_switch_own_solar is False
    await controller.async_shutdown()


async def test_a_zappi_whose_status_is_not_read_is_switched_whole_as_before(hass: HomeAssistant) -> None:
    """On its own regulation it would read as charging for as long as it waits for surplus."""
    controller, selected = await _zappi(hass, **NO_STATUS)
    assert controller.own_solar_regulation is False

    assert await controller.async_start(cause="solar") is True
    assert selected == ["Fast"]

    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    assert controller.adapter.enabled_state() is None  # a person's Eco+: not ours to call on or off
    assert controller.waits_in_own_solar is False and controller.own_solar_start_phases() is None
    await controller.async_shutdown()


async def test_the_zappis_phase_setting_is_found_by_its_unique_id_and_says_when_a_charge_starts_on_one_phase(
    hass: HomeAssistant,
) -> None:
    """ha-myenergi gives the charge mode select the phase setting's translation key (`tests/charger_shapes.py` has
    it so): each is still found as itself."""
    controller, _selected = await _zappi(hass)
    path = controller.adapter.path

    assert path.entity_id == SELECT and path.own_solar_phase_entity_id == PHASE_SETTING
    assert controller.own_solar_start_phases() == 1  # auto: one phase first, three by itself when the sun carries it
    hass.states.async_set(PHASE_SETTING, "1", PHASE_OPTIONS)
    assert controller.own_solar_start_phases() == 1
    hass.states.async_set(PHASE_SETTING, "3", PHASE_OPTIONS)
    assert controller.own_solar_start_phases() is None
    hass.states.async_set(PHASE_SETTING, "unavailable")
    assert controller.own_solar_start_phases() is None, "unreadable: the charger's phases, the higher start power"
    await controller.async_shutdown()


# --- the zappi's own boost (`execution/charger_entities.py`)


async def test_the_zappis_boost_on_its_own_regulation_is_one_of_its_own_modes_working_against_spotnav(
    hass: HomeAssistant,
) -> None:
    """A boost timer charges from the grid in Eco+: the status reads Boosting, where the surplus reads Charging."""
    controller, _selected = await _zappi(hass)
    await controller.async_start(cause="solar")
    hass.states.async_set(PLUG, "Charging")

    hass.states.async_set(STATUS, "Charging")
    assert controller.charger_conflicts == []

    hass.states.async_set(STATUS, "Boosting")
    conflicts = controller.charger_conflicts
    assert [(found.entity_id, found.label, found.state, found.value) for found in conflicts] == [
        (STATUS, "boost", "boosting", None)
    ], "named, with no write that ends it: the timer is set at the zappi or in its app"
    await controller.async_shutdown()


async def test_a_zappi_just_taken_from_fast_to_eco_plus_is_not_said_to_boost_on_its_stale_status(
    hass: HomeAssistant, freezer: Any
) -> None:
    """In Fast the zappi's status reads Boosting, and it reports once a minute: after the sun's Eco+ (a window's end,
    a rest) that word stands until the next report, and says nothing of Eco+ yet."""
    controller, _selected = await _zappi(hass)
    await controller.async_start()
    hass.states.async_set(PLUG, "Charging")
    hass.states.async_set(STATUS, "Boosting")
    freezer.tick(timedelta(seconds=30))

    await controller.async_start(cause="solar")
    assert controller.adapter.path.mode() == MODE_OWN_SOLAR
    assert controller.charger_conflicts == [] and controller.boosts_on_own_solar is False

    freezer.tick(timedelta(seconds=30))
    hass.states.async_set(STATUS, "Boosting", force_update=True)  # reported again, still boosting: its own timer
    assert [found.label for found in controller.charger_conflicts] == ["boost"]
    assert controller.boosts_on_own_solar is True
    await controller.async_shutdown()


async def test_boosting_in_fast_is_the_zappis_ordinary_work(hass: HomeAssistant) -> None:
    controller, _selected = await _zappi(hass)
    await controller.async_start()
    hass.states.async_set(PLUG, "Charging")
    hass.states.async_set(STATUS, "Boosting")

    assert controller.charger_conflicts == []
    await controller.async_shutdown()


async def test_a_boost_in_eco_plus_is_not_spotnavs_to_name_where_the_sun_is_not_handed_to_the_zappi(
    hass: HomeAssistant,
) -> None:
    controller, _selected = await _zappi(hass, **NO_STATUS)
    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    hass.states.async_set(STATUS, "Boosting")

    assert controller.charger_conflicts == []
    await controller.async_shutdown()


# --- a charger that has learnt to rest (`chargers/base.py` `StartStopPath.rests`)


async def test_a_zappi_that_has_learnt_to_rest_reads_eco_plus_as_a_start_in_effect_and_rests_there(
    hass: HomeAssistant,
) -> None:
    """Also where the sun is not handed to it (here: no status sensor): there is nowhere else to rest."""
    controller, selected = await _zappi(hass, **NO_STATUS)
    adapter = controller.adapter
    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    assert (adapter.rests, adapter.own_solar_in_effect, adapter.enabled_state(), adapter.on_own_solar()) == (
        False,
        False,
        None,
        False,
    )

    adapter.path.learn_rest()

    assert (adapter.rests, adapter.own_solar_in_effect, adapter.enabled_state(), adapter.on_own_solar()) == (
        True,
        True,
        True,
        True,
    )
    assert adapter.in_other_start_mode(own_solar=False) is True, "a window's start selects Fast out of the rest"
    hass.states.async_set(SELECT, "Fast", OPTIONS)
    assert await adapter.async_rest() is True
    assert selected == ["Eco+"] and adapter.path.mode() == MODE_OWN_SOLAR
    await controller.async_shutdown()


async def test_what_a_zappi_learnt_is_kept_over_a_restart_and_never_made_up(hass: HomeAssistant) -> None:
    controller, _selected = await _zappi(hass)
    path = controller.adapter.path
    assert controller.adapter.memory() == {}

    path.learn_rest()
    kept = controller.adapter.memory()
    assert kept == {"rests": True}

    for stored, expected in ((kept, True), ({}, False), ({"rests": "yes"}, False), ({"rests": 1}, False)):
        path.restore_memory(stored)
        assert path.rests is expected, stored
    await controller.async_shutdown()


async def test_a_charger_with_no_solar_mode_of_its_own_has_nowhere_to_rest_and_learns_nothing(
    hass: HomeAssistant,
) -> None:
    ids = register_shape(hass, SHAPES["smaev"])
    found = detect_charger(hass, ids["device_id"])
    controller = ChargingController(hass, "entry_sma", detected_config(found))
    await controller.async_initialize()
    adapter = controller.adapter

    adapter.path.learn_rest()

    assert adapter.rests is False and adapter.memory() == {}
    assert await adapter.async_rest() is False
    await controller.async_shutdown()


async def test_a_stop_of_a_zappi_that_has_learnt_to_rest_selects_eco_plus_and_the_charger_rests(
    hass: HomeAssistant,
) -> None:
    """Stopped would end the zappi's own session. A window's or a person's start leaves the rest for Fast, and the
    stop for an overload still selects Stopped: the fuse comes before the session."""
    controller, selected = await _zappi(hass)
    controller.adapter.path.learn_rest()
    hass.states.async_set(SELECT, "Eco+", OPTIONS)  # at rest: a start it took out of Stopped would unlearn it
    await controller.async_start()
    hass.states.async_set(PLUG, "Charging")
    assert selected == ["Fast"] and controller.resting is False

    await controller.async_stop(urgent=False)
    hass.states.async_set(PLUG, "EV Connected")
    await hass.async_block_till_done()
    assert selected == ["Fast", "Eco+"], "never Stopped"
    assert controller.resting is True and controller.in_rest_mode is True
    assert controller.charge_control_on is True and controller.charge_origin is None

    await controller.async_stop(urgent=False)
    assert selected == ["Fast", "Eco+"], "resting already: nothing more is sent"
    assert controller.resting is True

    hass.states.async_set(PLUG, "Charging")  # the surplus came: the zappi charges by itself, at rest
    await hass.async_block_till_done()
    assert controller.resting is True and controller.self_started_charge() is False
    assert controller.charge_expected_now is False

    await controller.async_start()
    assert selected == ["Fast", "Eco+", "Fast"] and controller.resting is False

    await controller.async_stop(hard=True)
    assert selected[-1] == "Stopped" and controller.resting is False
    await controller.async_shutdown()


async def test_a_zappi_that_has_not_learnt_to_rest_is_stopped_as_ever(hass: HomeAssistant) -> None:
    controller, selected = await _zappi(hass)
    await controller.async_start()
    hass.states.async_set(PLUG, "Charging")

    await controller.async_stop(urgent=False)

    assert selected == ["Fast", "Stopped"] and controller.resting is False
    await controller.async_shutdown()


async def test_a_plan_windows_end_rests_a_zappi_that_has_learnt_to(hass: HomeAssistant) -> None:
    """Where the sun is not handed to the zappi too (no status sensor here): Fast for the window, Eco+ after it."""
    controller, selected = await _zappi(hass, **NO_STATUS)
    controller.adapter.path.learn_rest()
    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    await hass.async_block_till_done()
    assert controller.resting is True

    plan = _window(1)
    await controller.async_install(plan)
    await hass.async_block_till_done()
    assert selected == ["Fast"], "the window's start leaves the rest"
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()

    async_fire_time_changed(hass, plan.end_time + timedelta(seconds=1))
    await hass.async_block_till_done()

    assert selected == ["Fast", "Eco+"], "never Stopped"
    assert controller.resting is True
    await controller.async_shutdown()


@pytest.mark.parametrize(("must_lower", "selected_mode"), [(True, "Stopped"), (False, "Eco+")])
async def test_load_balancing_stops_a_zappi_that_rests_only_for_an_overload(
    hass: HomeAssistant, must_lower: bool, selected_mode: str
) -> None:
    """The fuse comes before the session: in Eco+ a zappi may still import (a Minimum Green Level below 100 %). Any
    other pause of load balancing's (the import target's) rests it."""
    controller, selected = await _zappi(hass)
    controller.adapter.path.learn_rest()
    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    await controller.async_start()
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()

    await controller.async_apply_regulated_current(0, must_lower=must_lower)

    assert selected == ["Fast", selected_mode]
    assert controller.resting is (not must_lower)
    await controller.async_shutdown()


# --- learning to rest (`execution/controller/decide/stop_exit.py`)


async def _refused_start(hass: HomeAssistant, controller: ChargingController, freezer: Any, **start: Any) -> None:
    """A start the zappi does not take: the select shows what was asked, and Stopped again at the next poll."""
    await controller.async_start(**start)
    freezer.tick(timedelta(seconds=60))
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()


async def _taken_start(hass: HomeAssistant, controller: ChargingController, freezer: Any, taken_by: str) -> None:
    """A start out of Stopped the zappi takes: it charges, or the mode asked for still shows minutes later."""
    await controller.async_start()
    if taken_by == "charging":
        hass.states.async_set(PLUG, "Charging")
    else:
        freezer.tick(timedelta(seconds=200))
        hass.states.async_set(PLUG, "EV Connected", force_update=True)  # its next report: still Fast
    await hass.async_block_till_done()


async def test_a_zappi_that_refuses_two_starts_out_of_stopped_in_a_row_has_learnt_to_rest(
    hass: HomeAssistant, freezer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """One whose operator authorises each session leaves Stopped for no command. From then on SpotNav's stops rest
    it in Eco+, and the lesson is kept with the charger's own memory. It is said as a warning: every stop of this
    charger is another from now on."""
    controller, selected = await _zappi(hass)
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()

    await _refused_start(hass, controller, freezer, cause="solar")
    assert controller.adapter.rests is False, "one refusal may be a command that was lost"
    assert not [record for record in caplog.records if "rests in its own solar mode" in record.getMessage()]

    await _refused_start(hass, controller, freezer)
    assert selected == ["Eco+", "Fast"], "whichever start it was: the sun's Eco+ or a window's Fast"
    assert controller.adapter.rests is True
    told = [record for record in caplog.records if "rests in its own solar mode" in record.getMessage()]
    assert [record.levelname for record in told] == ["WARNING"]
    assert controller.adapter.memory() == {"rests": True}
    assert controller.adapter.diagnostics(None)["start_stop_state"] == {"mode": "stop", "rests": True}, (
        "and told in the debug information"
    )

    # A person enters the PIN: the zappi goes to Eco+ by itself, and rests there.
    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    await hass.async_block_till_done()
    assert controller.resting is True
    await controller.async_shutdown()


@pytest.mark.parametrize("taken_by", ["charging", "staying"])
async def test_a_zappi_that_takes_a_later_start_out_of_stopped_unlearns_the_rest(
    hass: HomeAssistant, freezer: Any, taken_by: str
) -> None:
    """Two refusals may have been Stopped chosen twice in the zappi's own app, or its cloud dropping two commands. Two
    starts out of Stopped in a row that the zappi then takes (it charges, or the mode asked for still shows minutes
    later) say its stop ends no session: the lesson is forgotten, its memory with it, and the next stop selects
    Stopped. One alone is not enough: a PIN typed at the charger within its report interval reads the same."""
    controller, selected = await _zappi(hass)
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()
    await _refused_start(hass, controller, freezer)
    await _refused_start(hass, controller, freezer)
    assert controller.adapter.rests is True and controller.adapter.memory() == {"rests": True}

    await _taken_start(hass, controller, freezer, taken_by)
    assert controller.adapter.rests is True, "one start taken may be the person's release at the charger"
    hass.states.async_set(PLUG, "EV Connected")
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()
    await _taken_start(hass, controller, freezer, taken_by)

    assert controller.adapter.rests is False and controller.adapter.memory() == {}
    assert controller.resting is False
    await controller.async_stop(urgent=False)
    assert selected[-2:] == ["Fast", "Stopped"], "stopped as any charger again"
    await controller.async_shutdown()


async def test_a_refusal_between_two_taken_starts_keeps_the_lesson(hass: HomeAssistant, freezer: Any) -> None:
    """Two taken starts unlearn only in a row: a refusal between them says the charger still takes no command out of
    its stop, and the one taken before it was something else."""
    controller, _selected = await _zappi(hass)
    controller.adapter.path.learn_rest()
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()

    await _taken_start(hass, controller, freezer, "charging")
    hass.states.async_set(PLUG, "EV Connected")
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()
    await _refused_start(hass, controller, freezer)
    await _taken_start(hass, controller, freezer, "charging")

    assert controller.adapter.rests is True and controller.adapter.memory() == {"rests": True}
    await controller.async_shutdown()


async def test_starts_taken_just_after_a_plug_in_do_not_unlearn_the_rest(hass: HomeAssistant, freezer: Any) -> None:
    """At a plug-in the person stands at the charger and releases it there (the PIN, a charge card). A zappi that
    leaves Stopped then says nothing about the command SpotNav sent in the same minute, however often it happens:
    only a start sent a quarter of an hour or more after the plug-in counts."""
    controller, _selected = await _zappi(hass)
    controller.adapter.path.learn_rest()
    for _plug_in in range(3):
        hass.states.async_set(PLUG, "EV Disconnected")
        await hass.async_block_till_done()
        freezer.tick(timedelta(minutes=5))
        hass.states.async_set(SELECT, "Stopped", OPTIONS)
        hass.states.async_set(PLUG, "EV Connected")
        await hass.async_block_till_done()
        assert controller.plugged_in_at is not None
        await _taken_start(hass, controller, freezer, "charging")
    assert controller.adapter.rests is True, "three plug-ins released at the charger"

    hass.states.async_set(PLUG, "EV Connected")
    for _late in range(2):
        freezer.tick(timedelta(minutes=20))
        hass.states.async_set(SELECT, "Stopped", OPTIONS)
        await hass.async_block_till_done()
        await _taken_start(hass, controller, freezer, "charging")
        hass.states.async_set(PLUG, "EV Connected")
        await hass.async_block_till_done()
    assert controller.adapter.rests is False, "two starts taken long after the plug-in"
    await controller.async_shutdown()


async def test_a_zappi_that_has_learnt_to_rest_and_refuses_a_later_start_keeps_the_lesson(
    hass: HomeAssistant, freezer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """After load balancing's Stopped for an overload, the regulator's Eco+ is refused as every start out of Stopped
    is: still learnt, and nothing is said again."""
    controller, selected = await _zappi(hass)
    controller.adapter.path.learn_rest()
    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()
    await controller.async_apply_regulated_current(0, must_lower=True)
    hass.states.async_set(PLUG, "EV Connected")
    await hass.async_block_till_done()
    assert selected == ["Stopped"]

    for _attempt in range(3):
        freezer.tick(timedelta(seconds=60))
        await controller.async_start()
        freezer.tick(timedelta(seconds=60))
        hass.states.async_set(SELECT, "Stopped", OPTIONS)
        await hass.async_block_till_done()

    assert controller.adapter.rests is True and controller.adapter.memory() == {"rests": True}
    assert not [record for record in caplog.records if "rests in its own solar mode" in record.getMessage()]
    await controller.async_shutdown()


async def test_a_start_the_zappi_takes_between_two_refusals_starts_the_count_afresh(
    hass: HomeAssistant, freezer: Any
) -> None:
    controller, _selected = await _zappi(hass)
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()
    await _refused_start(hass, controller, freezer)

    await controller.async_start()
    hass.states.async_set(PLUG, "Charging")  # taken: it charges
    await hass.async_block_till_done()
    hass.states.async_set(PLUG, "EV Connected")
    hass.states.async_set(SELECT, "Stopped", OPTIONS)  # stopped at the charger later
    await hass.async_block_till_done()
    await _refused_start(hass, controller, freezer)

    assert controller.adapter.rests is False
    await controller.async_shutdown()


async def test_spotnavs_own_stop_after_a_start_is_no_refusal(hass: HomeAssistant, freezer: Any) -> None:
    controller, selected = await _zappi(hass)
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()

    for _attempt in range(3):
        await controller.async_start()
        freezer.tick(timedelta(seconds=30))
        await controller.async_stop()
        await hass.async_block_till_done()

    assert selected == ["Fast", "Stopped"] * 3
    assert controller.adapter.rests is False
    await controller.async_shutdown()


async def test_a_control_that_cannot_be_read_is_no_refusal(hass: HomeAssistant, freezer: Any) -> None:
    controller, _selected = await _zappi(hass)
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()

    for _attempt in range(3):
        await controller.async_start()
        freezer.tick(timedelta(seconds=60))
        hass.states.async_set(SELECT, "unavailable")
        await hass.async_block_till_done()
        freezer.tick(timedelta(minutes=15))
        hass.states.async_set(SELECT, "Stopped", OPTIONS)  # back long after: somebody else's doing by now
        await hass.async_block_till_done()

    assert controller.adapter.rests is False
    await controller.async_shutdown()


async def test_two_refusals_far_apart_are_no_row(hass: HomeAssistant, freezer: Any) -> None:
    """A stop somebody chose in the zappi's own app right after a start, on two different days, teaches nothing."""
    controller, _selected = await _zappi(hass)
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()

    await _refused_start(hass, controller, freezer)
    freezer.tick(timedelta(hours=20))
    await _refused_start(hass, controller, freezer)
    assert controller.adapter.rests is False

    await _refused_start(hass, controller, freezer)
    assert controller.adapter.rests is True, "the retry right after it is the second of a row"
    await controller.async_shutdown()


async def test_a_select_that_shows_a_mode_only_at_its_poll_teaches_nothing(hass: HomeAssistant, freezer: Any) -> None:
    """Such a select reads Stopped after a start the zappi took as well, until the poll: no refusal is read from it."""
    controller, _selected = await _zappi(hass)
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()
    sent: list[str] = []

    async def select_option(call: ServiceCall) -> None:
        sent.append(call.data["option"])

    hass.services.async_register("select", "select_option", select_option)

    for _attempt in range(3):
        await controller.async_start()
        freezer.tick(timedelta(seconds=60))
        hass.states.async_set(SELECT, "Stopped", OPTIONS, force_update=True)
        await hass.async_block_till_done()

    assert sent == ["Fast"] * 3
    assert controller.adapter.rests is False
    await controller.async_shutdown()


async def test_a_pause_that_rests_the_zappi_still_holds_the_charge_back_while_it_charges_on_the_surplus(
    hass: HomeAssistant,
) -> None:
    """The import target's pause rests a zappi that has learnt to. In Eco+ it may charge on the sun, and the plan's
    charge load balancing held back still waits for room: the regulator's resume must still find it paused."""
    controller, selected = await _zappi(hass)
    controller.adapter.path.learn_rest()
    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    await controller.async_start()
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()

    await controller.async_apply_regulated_current(0, must_lower=False)
    hass.states.async_set(PLUG, "EV Connected")
    await hass.async_block_till_done()
    assert selected == ["Fast", "Eco+"] and controller.resting is True
    assert controller.paused_by_balancing is True

    hass.states.async_set(PLUG, "Charging")  # the surplus came
    await hass.async_block_till_done()
    assert controller.resting is True and controller.paused_by_balancing is True
    await controller.async_shutdown()


async def test_an_overload_stop_of_a_resting_zappi_is_held_back_and_only_the_regulators_resume_gives_eco_plus_back(
    hass: HomeAssistant,
) -> None:
    """At rest in Eco+ the zappi's boost draws its whole current. Load balancing selects Stopped for the overload and
    holds the charger back, though nobody ran a charge there: nothing else puts Eco+ back. The regulator's resume
    does, with room for the whole switched current, and it selects Eco+ (the rest), never Fast."""
    controller, selected = await _zappi(hass)
    controller.adapter.path.learn_rest()
    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    hass.states.async_set(PLUG, "Charging")  # its own boost
    await hass.async_block_till_done()
    assert controller.resting is True
    whole = controller.switched_current().amps

    await controller.async_apply_regulated_current(0, must_lower=True)
    hass.states.async_set(PLUG, "EV Connected")
    await hass.async_block_till_done()
    assert selected == ["Stopped"]
    assert controller.paused_by_balancing is True and controller.paused_charge_origin is None

    controller.set_start_cap(lambda: whole - 1.0)
    assert await controller.async_battery_probe_start(int(whole), capped=True) is False
    assert selected == ["Stopped"] and controller.paused_by_balancing is True, "room for less than all of it"

    controller.set_start_cap(lambda: whole)
    assert await controller.async_battery_probe_start(int(whole), capped=True) is True
    await hass.async_block_till_done()
    assert selected == ["Stopped", "Eco+"], "the rest it was stopped out of, never Fast"
    assert controller.resting is True and controller.paused_by_balancing is False
    assert controller.charge_origin is None, "no charge of anybody's was started"
    await controller.async_shutdown()


async def test_after_an_overload_stop_eco_plus_needs_room_for_the_whole_current_whoever_selects_it(
    hass: HomeAssistant,
) -> None:
    """Also where the charge is held back no more (a new plan ended the hold, a restart of the sun's controller): the
    sun's start out of an overload stop is held back for want of room as a start of the whole switched current is,
    so the regulator gives it back. Once a start went out, the sun's start asks room for the minimum again."""
    controller, selected = await _zappi(hass)
    assert await controller.async_start(cause="solar") is True
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()
    whole = controller.switched_current().amps
    await controller.async_apply_regulated_current(0, must_lower=True)
    hass.states.async_set(PLUG, "EV Connected")
    await hass.async_block_till_done()
    controller.forget_balancing_pause()
    assert selected == ["Eco+", "Stopped"] and controller.paused_by_balancing is False

    controller.set_start_cap(lambda: controller.min_current_a + 1.0)
    assert await controller.async_start(cause="solar") is False
    assert selected == ["Eco+", "Stopped"] and controller.start_held_by_balancing is True

    controller.set_start_cap(lambda: whole)
    assert await controller.async_start(cause="solar") is True
    assert selected == ["Eco+", "Stopped", "Eco+"]

    hass.states.async_set(SELECT, "Stopped", OPTIONS)  # stopped at the charger, by no overload
    await hass.async_block_till_done()
    controller.set_start_cap(lambda: controller.min_current_a + 1.0)
    assert await controller.async_start(cause="solar") is True
    assert selected == ["Eco+", "Stopped", "Eco+", "Eco+"]
    await controller.async_shutdown()


async def _stopped_for_an_overload(hass: HomeAssistant) -> tuple[ChargingController, list[str], float]:
    """A zappi the sun put in Eco+, drawing its whole current there, that load balancing stopped for an overload:
    `(controller, selected, the whole switched current)`."""
    controller, selected = await _zappi(hass)
    assert await controller.async_start(cause="solar") is True
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()
    whole = controller.switched_current().amps
    await controller.async_apply_regulated_current(0, must_lower=True)
    hass.states.async_set(PLUG, "EV Connected")
    await hass.async_block_till_done()
    assert selected == ["Eco+", "Stopped"] and controller.paused_by_balancing is True
    return controller, selected, whole


async def test_an_overload_stop_is_kept_over_a_restart_and_a_new_plan_so_eco_plus_still_needs_room_for_the_whole_current(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """Between load balancing's stop for an overload and its resume, Home Assistant restarts and a new plan with no
    window open ends what load balancing held back. The stop for an overload was kept in memory only, so the sun's
    start then selected Eco+ with room for the minimum, on a fuse that had just been full. It is in the charger's
    record now: Eco+ still waits for room for the whole switched current, and the start that goes out ends it."""
    controller, selected, whole = await _stopped_for_an_overload(hass)

    restarted = await _restarted(hass, controller)
    assert hass_storage[store_key(restarted.entry_id)]["data"][OVERLOAD_STOPPED_STORE_KEY] is True
    await restarted.async_install(_later_window())
    await hass.async_block_till_done()
    assert restarted.paused_by_balancing is False, "the new plan ended what load balancing held back"

    restarted.set_start_cap(lambda: restarted.min_current_a + 1.0)
    assert await restarted.async_start(cause="solar") is False
    assert selected == ["Eco+", "Stopped"] and restarted.start_held_by_balancing is True

    restarted.set_start_cap(lambda: whole)
    assert await restarted.async_start(cause="solar") is True
    assert selected == ["Eco+", "Stopped", "Eco+"]

    again = await _restarted(hass, restarted)
    assert OVERLOAD_STOPPED_STORE_KEY not in hass_storage[store_key(again.entry_id)]["data"], "a start went out"
    hass.states.async_set(SELECT, "Stopped", OPTIONS)  # stopped at the charger, by no overload
    await hass.async_block_till_done()
    again.set_start_cap(lambda: again.min_current_a + 1.0)
    assert await again.async_start(cause="solar") is True
    assert selected == ["Eco+", "Stopped", "Eco+", "Eco+"]
    await again.async_shutdown()


async def test_an_overload_stop_kept_over_a_restart_ends_with_the_car_that_drew_then(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """As without a restart: the stop was for the car that drew then. A car that left, also while Home Assistant was
    down, ends it at the first connection the zappi states, and the next car's Eco+ asks room for the minimum."""
    controller, selected, _whole = await _stopped_for_an_overload(hass)

    hass.states.async_set(PLUG, "EV Disconnected")  # read by nobody: Home Assistant is down
    restarted = await _restarted(hass, controller)
    await hass.async_block_till_done()
    assert OVERLOAD_STOPPED_STORE_KEY not in hass_storage[store_key(restarted.entry_id)]["data"]

    hass.states.async_set(PLUG, "EV Connected")
    await hass.async_block_till_done()
    restarted.set_start_cap(lambda: restarted.min_current_a + 1.0)
    assert await restarted.async_start(cause="solar") is True
    assert selected == ["Eco+", "Stopped", "Eco+"]
    await restarted.async_shutdown()


async def test_an_overload_stop_is_kept_over_an_unplug_the_zappi_never_reported(
    hass: HomeAssistant, hass_storage: dict[str, Any], freezer: Any
) -> None:
    """An unplug made up from the session register falling back to zero (issue #14) is a reading, not the zappi's own
    word. Ending the overload stop with it would, were the reading false, let Eco+ back with room for the minimum on
    a fuse that was just full. So the stop is kept over it, though what load balancing held back ends with the car:
    the car that came needs room for the whole switched current once, and the start that goes out ends it."""
    controller, selected, whole = await _stopped_for_an_overload(hass)
    hass.states.async_set(REGISTER, "9.91", ENERGY_KWH)
    await hass.async_block_till_done()
    generation = controller._session_generation  # noqa: SLF001

    hass.states.async_set(REGISTER, "0", ENERGY_KWH)  # the plug went to another car between two reports
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=SETTLE_S + 0.5))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert controller._session_generation == generation + 2, "an unplug and a plug-in were told"  # noqa: SLF001
    assert controller.missed_unplug_facts()["last"]["signal"] == SIGNAL_SESSION_REGISTER
    assert controller.paused_by_balancing is False, "what load balancing held back was the car's that left"

    controller.set_start_cap(lambda: controller.min_current_a + 1.0)
    assert await controller.async_start(cause="solar") is False
    assert selected == ["Eco+", "Stopped"] and controller.start_held_by_balancing is True
    restarted = await _restarted(hass, controller)
    assert hass_storage[store_key(restarted.entry_id)]["data"][OVERLOAD_STOPPED_STORE_KEY] is True

    restarted.set_start_cap(lambda: whole)
    assert await restarted.async_start(cause="solar") is True
    assert selected == ["Eco+", "Stopped", "Eco+"]
    await restarted.async_shutdown()


async def test_a_record_from_before_the_overload_stop_was_kept_reads_none(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    """A zappi never stopped for an overload keeps the record it had before the key existed, and a record without
    the key (or with anything but `true` in it) restores as no such stop."""
    controller, selected = await _zappi(hass)
    assert await controller.async_start(cause="solar") is True
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await hass.async_block_till_done()
    minimum = controller.min_current_a + 1.0

    for stored in (None, "yes", 1):
        controller = await _restarted(hass, controller)
        record = hass_storage[store_key(controller.entry_id)]["data"]
        assert OVERLOAD_STOPPED_STORE_KEY not in record
        if stored is not None:
            record[OVERLOAD_STOPPED_STORE_KEY] = stored
            controller = await _restarted(hass, controller)
            assert hass_storage[store_key(controller.entry_id)]["data"][OVERLOAD_STOPPED_STORE_KEY] == stored

        controller.set_start_cap(lambda: minimum)
        assert await controller.async_start(cause="solar") is True, stored
        hass.states.async_set(SELECT, "Stopped", OPTIONS)
        await hass.async_block_till_done()
    assert selected == ["Eco+"] * 4
    await controller.async_shutdown()


def _boost_stop(hass: HomeAssistant, *, fails: bool = False) -> list[dict[str, Any]]:
    """ha-myenergi's stop-boost service, which ends the boost and leaves the mode; returns what it was called with."""
    calls: list[dict[str, Any]] = []

    async def stop_boost(call: ServiceCall) -> None:
        calls.append(dict(call.data))
        if fails:
            raise HomeAssistantError("the hub did not answer")
        hass.states.async_set(STATUS, "Paused")
        hass.states.async_set(PLUG, "EV Connected")

    hass.services.async_register("myenergi", "myenergi_stop_boost", stop_boost)
    return calls


async def _resting_and_boosting(hass: HomeAssistant) -> tuple[ChargingController, list[str]]:
    """A zappi that has learnt to rest, in Eco+, with its own boost charging the car from the grid."""
    controller, selected = await _zappi(hass)
    controller.adapter.path.learn_rest()
    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    hass.states.async_set(STATUS, "Boosting")
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()
    assert controller.resting is True and controller.boosts_on_own_solar is True
    return controller, selected


@pytest.mark.parametrize("stop", [{"by_person": True}, {"urgent": False, "clear_schedule": True}])
async def test_a_stop_of_a_zappi_at_rest_ends_its_boost_and_leaves_it_in_eco_plus(
    hass: HomeAssistant, freezer: Any, stop: dict[str, Any]
) -> None:
    """A person's Stop, or the stop at a reached target: at rest already, nothing used to be sent, and the boost
    charged on to the car's own limit. The service the profile names ends the boost; the mode stays Eco+, and with
    it the zappi's own session."""
    controller, selected = await _resting_and_boosting(hass)
    calls = _boost_stop(hass)

    await controller.async_stop(**stop)
    await hass.async_block_till_done()

    assert calls == [{"entity_id": SELECT}]
    assert selected == [], "the mode is left alone: never Stopped"
    assert controller.resting is True and controller.charging is False

    await controller.async_stop(**stop)
    assert len(calls) == 1, "no boost runs any more: nothing is sent"
    await controller.async_shutdown()


async def test_a_boost_just_ended_is_not_ended_again_on_a_status_the_zappi_has_not_renewed(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The zappi reports about once a minute: a stop decided again meanwhile still reads Boosting."""
    controller, _selected = await _resting_and_boosting(hass)
    calls = _boost_stop(hass)
    await controller.async_stop(urgent=False)
    hass.states.async_set(STATUS, "Boosting")  # as the zappi's last report still had it
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()

    freezer.tick(timedelta(seconds=30))
    await controller.async_stop(urgent=False)
    assert len(calls) == 1

    freezer.tick(timedelta(seconds=120))
    await controller.async_stop(urgent=False)
    assert len(calls) == 2, "still boosting two minutes on: ended again"
    await controller.async_shutdown()


async def test_a_boost_that_could_not_be_ended_is_a_stop_that_was_not_executed(hass: HomeAssistant) -> None:
    """Told to the person who asked, and tried again for an automatic decision, as any stop that did not go out."""
    controller, _selected = await _resting_and_boosting(hass)
    _boost_stop(hass, fails=True)

    with pytest.raises(ChargingExecutionError) as refused:
        await controller.async_stop(by_person=True)

    assert refused.value.code == "stop_not_executed"
    await controller.async_shutdown()


def _told_missing_boost_stop(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelname == "WARNING" and "has no service myenergi.myenergi_stop_boost" in record.getMessage()
    ]


async def test_an_integration_without_the_stop_boost_service_is_not_called_and_the_log_says_so_once(
    hass: HomeAssistant, freezer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """An ha-myenergi from before its stop-boost service. The call failed, so the stop at a reached target was not
    executed and was tried again every 30 s with a warning, while the car charged past its target. Now the service is
    looked for first: without it nothing is called, the stop finds the zappi at rest as before the service was used,
    and the log says once that a boost cannot be ended, also over a reload of the charger."""
    controller, selected = await _resting_and_boosting(hass)
    assert controller.adapter.ends_boost is False
    assert controller.adapter.missing_boost_stop == "myenergi.myenergi_stop_boost"

    for _tick in range(40):
        freezer.tick(timedelta(seconds=30))
        await controller.async_stop(urgent=False, clear_schedule=True)  # a call would raise: no such service
        await hass.async_block_till_done()
    await controller.async_stop(by_person=True)

    assert selected == [] and controller.resting is True, "at rest, the mode left alone"
    told = _told_missing_boost_stop(caplog)
    assert len(told) == 1 and "entry_zappi" in told[0] and "past its target" in told[0]

    reloaded = await _restarted(hass, controller)
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()
    assert reloaded.resting is True and reloaded.boosts_on_own_solar is True
    await reloaded.async_stop(urgent=False)
    assert len(_told_missing_boost_stop(caplog)) == 1, "once for each run of Home Assistant"

    calls = _boost_stop(hass)  # the integration updated: looked for at each stop, so it is used from now on
    assert reloaded.adapter.ends_boost is True and reloaded.adapter.missing_boost_stop is None
    await reloaded.async_stop(urgent=False)
    assert calls == [{"entity_id": SELECT}] and len(_told_missing_boost_stop(caplog)) == 1
    await reloaded.async_shutdown()


async def test_an_integration_with_the_stop_boost_service_is_called_and_nothing_is_said(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture
) -> None:
    controller, selected = await _resting_and_boosting(hass)
    calls = _boost_stop(hass)
    assert controller.adapter.ends_boost is True and controller.adapter.missing_boost_stop is None

    await controller.async_stop(urgent=False, clear_schedule=True)

    assert calls == [{"entity_id": SELECT}] and selected == []
    assert _told_missing_boost_stop(caplog) == []
    await controller.async_shutdown()


async def test_a_charger_whose_profile_names_no_boost_stop_misses_none(hass: HomeAssistant) -> None:
    ids = register_shape(hass, SHAPES["smaev"])
    controller = ChargingController(hass, "entry_sma", detected_config(detect_charger(hass, ids["device_id"])))
    await controller.async_initialize()

    assert controller.adapter.ends_boost is False and controller.adapter.missing_boost_stop is None
    await controller.async_shutdown()


# --- a boost that begins under a person's Stop (`execution/controller/person_hold.py`)


async def _resting_under_the_sun(hass: HomeAssistant) -> tuple[Any, Any, Any, list[str]]:
    """A zappi that has learnt to rest, in Eco+ under Solar: `(controller, site, clock, selected)`."""
    controller, site, _coordinator, clock, selected = await _stack(hass, STRATEGY_SOLAR)
    await tick_site(hass, site)
    controller.adapter.path.learn_rest()
    assert selected == ["Eco+"] and controller.in_rest_mode is True
    return controller, site, clock, selected


async def _press_stop(hass: HomeAssistant, controller: Any) -> None:
    """The person presses Stop in the card: it holds for the plug-in."""
    await charger_data(hass, CHARGER).executor.async_manual_stop()
    await hass.async_block_till_done()
    assert controller.held_off_by_person is True


async def _a_boost_begins(hass: HomeAssistant) -> None:
    """The zappi's next report: a boost (at the charger, in the app or by its timer) charges the car."""
    hass.states.async_set(STATUS, "Boosting")
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()


async def _minutes_pass(hass: HomeAssistant, site: Any, clock: Any, freezer: Any, minutes: int) -> None:
    """The site's passes and the zappi's reports of the power it charges at, one a minute."""
    for minute in range(minutes):
        clock.value += 60.0
        freezer.tick(timedelta(seconds=60))
        if hass.states.get(PLUG).state == "Charging":
            hass.states.async_set(POWER, str(11000 + minute), WATTS)
        await tick_site(hass, site)


async def test_a_boost_that_begins_under_a_persons_stop_is_ended_once_and_the_next_one_stays(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Your Stop rests such a zappi in Eco+, and a boost that began there afterwards charged the car from the grid
    against the Stop. It is ended when it is first seen, once: a boost started at the charger after that is the
    person's own, and stays. A new plug-in with a new Stop has its own one ending."""
    controller, site, clock, selected = await _resting_under_the_sun(hass)
    calls = _boost_stop(hass)
    await _press_stop(hass, controller)
    assert calls == [] and controller.resting is True

    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)
    assert calls == [{"entity_id": SELECT}], "ended when first seen"
    assert selected == ["Eco+"] and controller.resting is True, "the mode is left alone: never Stopped"
    assert controller.charging is False and controller.held_off_by_person is True

    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)  # the person boosts again at the charger: theirs
    await _minutes_pass(hass, site, clock, freezer, 30)
    assert len(calls) == 1 and hass.states.get(STATUS).state == "Boosting", "the second boost stays"
    assert selected == ["Eco+"] and controller.held_off_by_person is True

    hass.states.async_set(STATUS, "Paused")
    hass.states.async_set(PLUG, "EV Disconnected")  # the unplug ends the Stop, and the plug-in
    await hass.async_block_till_done()
    assert controller.held_off_by_person is False
    hass.states.async_set(PLUG, "EV Connected")
    await hass.async_block_till_done()
    await _press_stop(hass, controller)

    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)
    assert len(calls) == 2, "a new plug-in with a new Stop: ended once again"
    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)
    await _minutes_pass(hass, site, clock, freezer, 10)
    assert len(calls) == 2 and hass.states.get(STATUS).state == "Boosting"


async def test_a_boost_that_runs_at_a_persons_stop_is_ended_by_the_stop_and_one_that_begins_later_still_once(
    hass: HomeAssistant, freezer: Any
) -> None:
    """With no person's Stop a boost at rest is left alone, as before. The Stop ends the boost that runs then, as
    before, and that is not the plug-in's one ending: the zappi reads Boosting until its next report, which is that
    boost still, and a boost that begins under the Stop later is ended once."""
    controller, site, clock, selected = await _resting_under_the_sun(hass)
    calls = _boost_stop(hass)
    await _a_boost_begins(hass)
    await _minutes_pass(hass, site, clock, freezer, 10)
    assert calls == [], "no Stop holds: the boost is the charger's own, named on the card and left alone"

    await _press_stop(hass, controller)
    assert len(calls) == 1
    hass.states.async_set(STATUS, "Boosting")  # as the zappi's last report still had it
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()
    freezer.tick(timedelta(seconds=30))
    hass.states.async_set(POWER, "11001", WATTS)
    await hass.async_block_till_done()
    assert len(calls) == 1, "the boost the Stop just ended, not one that began under it"
    hass.states.async_set(STATUS, "Paused")
    hass.states.async_set(PLUG, "EV Connected")
    await hass.async_block_till_done()

    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)
    assert len(calls) == 2, "the one that began under the Stop"
    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)
    await _minutes_pass(hass, site, clock, freezer, 10)
    assert len(calls) == 2 and selected == ["Eco+"]


async def test_after_a_restart_a_boost_seen_under_a_persons_stop_is_ended_once_more(
    hass: HomeAssistant, freezer: Any
) -> None:
    """That a boost was ended in this plug-in is kept in memory only, as the stops under a person's Stop are. After a
    restart of Home Assistant nothing says whether the boost that runs is the one the person began again, or whether
    the plug-in is the same one at all: the Stop still holds, so the boost is ended, once more."""
    controller, site, clock, selected = await _resting_under_the_sun(hass)
    calls = _boost_stop(hass)
    await _press_stop(hass, controller)
    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)
    assert len(calls) == 1

    assert await hass.config_entries.async_reload(CHARGER)
    await hass.async_block_till_done()
    restarted = controller_of(hass, CHARGER)
    assert restarted is not controller and restarted.adapter.rests is True
    assert restarted.held_off_by_person is True, "the Stop holds over the restart"

    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)
    assert len(calls) == 2
    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)
    await hass.async_block_till_done()
    assert len(calls) == 2 and selected == ["Eco+"]


async def test_a_boost_under_a_persons_stop_that_could_not_be_ended_is_tried_again_and_only_then_the_one_ending(
    hass: HomeAssistant, freezer: Any
) -> None:
    """The hub did not answer: nothing ended the boost, so it is tried again as any automatic stop that was not
    executed, and the ending that goes out is the plug-in's one."""
    controller, _site, _clock, selected = await _resting_under_the_sun(hass)
    failed = _boost_stop(hass, fails=True)
    await _press_stop(hass, controller)
    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)
    assert len(failed) == 1 and hass.states.get(STATUS).state == "Boosting"

    calls = _boost_stop(hass)  # the hub answers again
    freezer.tick(timedelta(seconds=31))
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert calls == [{"entity_id": SELECT}] and hass.states.get(STATUS).state == "Paused"

    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)
    assert len(calls) == 1 and selected == ["Eco+"], "the next boost is the person's"


async def test_under_a_persons_stop_an_integration_without_the_stop_boost_service_is_not_called_and_said_once(
    hass: HomeAssistant, freezer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    controller, site, clock, selected = await _resting_under_the_sun(hass)
    await _press_stop(hass, controller)
    freezer.tick(timedelta(minutes=10))

    await _a_boost_begins(hass)
    await _minutes_pass(hass, site, clock, freezer, 30)

    assert selected == ["Eco+"] and hass.states.get(STATUS).state == "Boosting"
    assert len(_told_missing_boost_stop(caplog)) == 1


async def test_a_zappi_at_rest_that_charges_on_the_surplus_is_sent_nothing_by_a_stop(hass: HomeAssistant) -> None:
    """Charging in Eco+ with no boost is the surplus: the rest stands, and the stop-boost service is not called."""
    controller, selected = await _zappi(hass)
    controller.adapter.path.learn_rest()
    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    hass.states.async_set(STATUS, "Charging")
    hass.states.async_set(PLUG, "Charging")
    await hass.async_block_till_done()
    calls = _boost_stop(hass)

    await controller.async_stop(by_person=True)

    assert calls == [] and selected == [] and controller.resting is True
    await controller.async_shutdown()


@pytest.mark.parametrize(("learnt", "handed_back"), [(True, ["Stopped"]), (False, [])])
@pytest.mark.parametrize("how", ["removed", "disabled"])
async def test_a_zappi_at_rest_is_stopped_when_its_charger_is_removed_or_disabled(
    hass: HomeAssistant, learnt: bool, handed_back: list[str], how: str
) -> None:
    """The rest stood for a stop. With SpotNav gone nothing decides what the zappi charges in Eco+, so Stopped is
    selected, once. A zappi that never learnt it is left in the mode it reads, as before."""
    controller, site, _coordinator, _clock, selected = await _stack(hass, STRATEGY_SOLAR)
    await tick_site(hass, site)
    assert selected == ["Eco+"]
    if learnt:
        controller.adapter.path.learn_rest()
    selected.clear()

    if how == "removed":
        assert await hass.config_entries.async_remove(CHARGER)
    else:
        assert await hass.config_entries.async_set_disabled_by(CHARGER, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()

    assert selected == handed_back


async def test_a_zappi_at_rest_stays_at_rest_over_a_reload_as_over_a_restart(hass: HomeAssistant) -> None:
    controller, site, _coordinator, _clock, selected = await _stack(hass, STRATEGY_SOLAR)
    await tick_site(hass, site)
    controller.adapter.path.learn_rest()
    selected.clear()

    assert await hass.config_entries.async_unload(CHARGER)
    await hass.async_block_till_done()

    assert selected == [] and hass.states.get(SELECT).state == "Eco+"


async def test_a_zappi_at_rest_where_the_sun_is_not_handed_to_it_still_names_its_boost(hass: HomeAssistant) -> None:
    """Beside a home battery the sun is SpotNav's, and a zappi that has learnt to rest sits in Eco+ all the same."""
    controller, _selected = await _zappi(hass)
    controller.set_own_solar_gate(lambda: False)
    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    hass.states.async_set(STATUS, "Boosting")
    assert controller.own_solar_regulation is False and controller.charger_conflicts == []

    controller.adapter.path.learn_rest()

    assert controller.own_solar_in_effect is True
    assert [found.label for found in controller.charger_conflicts] == ["boost"]
    assert controller.boosts_on_own_solar is True
    await controller.async_shutdown()


# --- the profiles: only they name a charger's words (`execution/charger_profiles.py`)


async def test_a_mode_of_the_zappi_that_is_none_of_the_three_roles_reads_as_another(hass: HomeAssistant) -> None:
    controller, _selected = await _zappi(hass)

    hass.states.async_set(SELECT, "Eco", OPTIONS)

    assert controller.adapter.path.mode() == MODE_OTHER
    await controller.async_shutdown()


def test_every_profile_that_names_an_own_solar_mode_says_what_waiting_for_surplus_reads() -> None:
    """Without it a car the charger holds back for want of surplus would be taken for one that stopped drawing."""
    named = [profile for profile in _PROFILES if profile.start_stop and profile.start_stop.own_solar_options]

    # The zappi and the Peblar: an SMA EV Charger's Optimised charging has the shape, and is left out until it is tried.
    assert sorted(profile.platform for profile in named) == ["myenergi", "peblar"]
    for profile in named:
        assert profile.own_solar_waiting_values and profile.status_keys, profile.platform


def test_only_the_zappis_profile_names_a_service_that_ends_a_boost() -> None:
    named = {
        profile.platform: profile.start_stop.boost_stop_service
        for profile in _PROFILES
        if profile.start_stop and profile.start_stop.boost_stop_service
    }

    assert named == {"myenergi": "myenergi.myenergi_stop_boost"}


# --- the whole stack: the charger, its site, the sun's coordinator and the ownership core (`tests/world.py`)


async def test_under_solar_the_zappi_is_put_on_its_own_regulation_with_no_surplus_and_left_there(
    hass: HomeAssistant,
) -> None:
    controller, site, coordinator, clock, selected = await _stack(hass, STRATEGY_SOLAR)

    await tick_site(hass, site)
    assert selected == ["Eco+"]
    assert coordinator.state is not None and coordinator.state.state == "on"
    assert controller.charge_origin == "solar"

    # No surplus for an hour, the zappi waiting: nothing is stopped, nothing is sent again, no car "ended" anything.
    for now in range(190, 3730, 60):
        clock.value = float(now)
        await tick_site(hass, site)
    assert selected == ["Eco+"]
    assert coordinator.state.state == "on" and coordinator.state.reason == "own_regulation"
    # The zappi's own pause for want of surplus is the sun waiting: the session it interrupts stays open.
    settings = domain_data(hass).auto_store.settings(CHARGER)
    assert pause_facts(controller, settings, coordinator.state).solar_waiting is True

    # The surplus comes and the zappi charges by itself: still nothing of SpotNav's.
    hass.states.async_set(PLUG, "Charging")
    clock.value = 3790.0
    await tick_site(hass, site)
    assert selected == ["Eco+"]
    assert controller.charging is True and controller.charge_origin == "solar"


async def test_under_hybrid_a_plan_window_has_fast_and_its_end_hands_the_zappi_back_to_its_own_regulation(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, site, coordinator, clock, selected = await _stack(hass, STRATEGY_HYBRID)
    await tick_site(hass, site)
    assert selected == ["Eco+"]

    plan = _window(1)
    await controller.async_install(plan)
    await hass.async_block_till_done()
    assert selected == ["Eco+", "Fast"], "the window's start changes the mode of a start already in effect"
    hass.states.async_set(PLUG, "Charging")

    clock.value = 160.0
    await tick_site(hass, site)
    assert selected == ["Eco+", "Fast"], "the sun sends nothing while the plan has the charger"
    assert coordinator.state is not None and coordinator.state.held_by_plan is True
    assert sun_runs_charger(coordinator.state) is False, "held by the plan it is the plan's charger, not the sun's"

    after_window = plan.end_time + timedelta(seconds=1)
    async_fire_time_changed(hass, after_window)
    await hass.async_block_till_done()
    assert selected == ["Eco+", "Fast"], "the window's end stops nothing: the sun carries the charge on"
    # The timer fired without moving Home Assistant's clock (as in `test_hybrid_wiring.py`): the window is past.
    monkeypatch.setattr(dt_util, "utcnow", lambda: after_window)
    clock.value = 330.0
    await tick_site(hass, site)

    assert selected == ["Eco+", "Fast", "Eco+"], "no stop at the window's end: straight back to the zappi's own"
    assert controller.charge_origin == "solar"


@pytest.mark.parametrize(("learnt", "after_the_window"), [(False, "Stopped"), (True, "Eco+")])
async def test_under_hybrid_the_last_windows_end_stops_the_zappi_once_the_need_is_met(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, learnt: bool, after_the_window: str
) -> None:
    """The sun's state is `on` whatever the surplus, so it carries the charge past a window only while hybrid still
    wants the sun. With the need met the window's end stops the charge, and a zappi that has learnt to rest takes that
    stop as a rest in Eco+. The need is said met here by the coordinator's own reading of it, set by hand."""
    controller, site, coordinator, clock, selected = await _stack(hass, STRATEGY_HYBRID)
    await tick_site(hass, site)
    plan = _window(1)
    await controller.async_install(plan)
    await hass.async_block_till_done()
    hass.states.async_set(PLUG, "Charging")
    clock.value = 160.0
    await tick_site(hass, site)
    assert selected == ["Eco+", "Fast"] and coordinator.carries_past_window() is True
    if learnt:
        # Learnt on an earlier day, as far as this charge goes: one it took out of Stopped would unlearn it.
        controller.adapter.path.learn_rest()

    monkeypatch.setattr(coordinator, "_hybrid_satisfied", lambda: True)
    assert coordinator.carries_past_window() is False
    async_fire_time_changed(hass, plan.end_time + timedelta(seconds=1))
    await hass.async_block_till_done()

    assert selected == ["Eco+", "Fast", after_the_window], "not left charging on Fast past the plan"
    assert controller.resting is learnt


@pytest.mark.parametrize(("learnt", "selected_after"), [(False, ["Eco+", "Stopped"]), (True, ["Eco+"])])
async def test_under_hybrid_with_the_need_met_the_sun_stands_down_and_a_zappi_that_has_learnt_to_rests(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, learnt: bool, selected_after: list[str]
) -> None:
    controller, site, coordinator, clock, selected = await _stack(hass, STRATEGY_HYBRID)
    if learnt:
        controller.adapter.path.learn_rest()
    await tick_site(hass, site)
    clock.value += 20.0
    await tick_site(hass, site)
    assert selected == ["Eco+"]

    monkeypatch.setattr(coordinator, "_hybrid_satisfied", lambda: True)
    for _step in range(6):
        clock.value += 60.0
        await tick_site(hass, site)

    assert selected == selected_after
    assert controller.resting is learnt


async def test_a_car_plugged_in_inside_a_plan_window_gets_fast_though_the_zappi_chose_its_own_mode(
    hass: HomeAssistant,
) -> None:
    """A zappi sets a mode of its own at each plug-in (its PIN's preset): Eco+ reads as a start in effect, and the
    window's start is still to be sent."""
    controller, site, coordinator, clock, selected = await _stack(hass, STRATEGY_HYBRID)
    hass.states.async_set(PLUG, "EV Disconnected")
    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    await tick_site(hass, site)
    await controller.async_install(_window(30))
    await hass.async_block_till_done()
    selected.clear()

    hass.states.async_set(SELECT, "Eco+", OPTIONS)
    hass.states.async_set(PLUG, "EV Connected")
    await hass.async_block_till_done()
    assert await controller.async_start_on_plug_in() is True
    clock.value = 200.0
    await tick_site(hass, site)

    assert selected == ["Fast"]
    assert controller.adapter.path.mode() == MODE_START and controller.charge_origin == "plan_window"


async def test_a_mode_chosen_at_the_zappi_is_put_back_on_its_own_regulation(hass: HomeAssistant) -> None:
    """Fast or Eco chosen at the charger while the sun has it: the sun selects Eco+ again."""
    controller, site, _coordinator, clock, selected = await _stack(hass, STRATEGY_SOLAR)
    await tick_site(hass, site)
    hass.states.async_set(PLUG, "Charging")
    assert selected == ["Eco+"]
    clock.value += 20.0
    await tick_site(hass, site)  # the mode reads Eco+: the selection was taken

    for chosen in ("Fast", "Eco"):
        hass.states.async_set(SELECT, chosen, OPTIONS)
        clock.value += 200.0
        await tick_site(hass, site)
        assert selected[-1] == "Eco+" and controller.adapter.path.mode() == MODE_OWN_SOLAR, chosen
        assert controller.charge_origin == "solar"
        clock.value += 20.0
        await tick_site(hass, site)  # the mode reads Eco+ again: nothing is owed, and the next wait starts short
    assert selected == ["Eco+", "Eco+", "Eco+"], "one select each, and no stop between"


@pytest.mark.parametrize(("learnt", "selected_after"), [(False, ["Eco+", "Stopped"]), (True, ["Eco+"])])
async def test_a_car_that_takes_nothing_ends_the_suns_charge_and_a_zappi_that_has_learnt_to_rests(
    hass: HomeAssistant, learnt: bool, selected_after: list[str]
) -> None:
    """`Waiting for EV` in Eco+: the car ended the charge, and the sun's stop follows as on any charger. A zappi that
    has learnt to rest takes it as a rest: Eco+ stays, and with it the zappi's own session."""
    controller, site, coordinator, clock, selected = await _stack(hass, STRATEGY_SOLAR)
    if learnt:
        controller.adapter.path.learn_rest()
    await tick_site(hass, site)
    hass.states.async_set(PLUG, "Waiting for EV")
    for _step in range(12):
        clock.value += 60.0
        await tick_site(hass, site)

    assert selected == selected_after
    assert coordinator.state is not None
    assert (coordinator.state.state, coordinator.state.reason) == ("off", "car_stopped")
    assert controller.resting is learnt
    await controller.async_shutdown()


@pytest.mark.parametrize(("learnt", "selected_after"), [(False, ["Eco+", "Stopped"]), (True, ["Eco+"])])
async def test_a_zappi_that_says_completed_has_a_full_car_though_its_plug_status_reads_as_waiting(
    hass: HomeAssistant, learnt: bool, selected_after: list[str]
) -> None:
    """`EV Connected` in Eco+ reads as the zappi waiting for surplus. With its status `Completed` it is a full car:
    the sun's charge has ended, said as a full car, and a zappi that has learnt to rest stays in Eco+."""
    controller, site, coordinator, clock, selected = await _stack(hass, STRATEGY_SOLAR)
    if learnt:
        controller.adapter.path.learn_rest()
    await tick_site(hass, site)
    hass.states.async_set(STATUS, "Paused")
    for _step in range(12):
        clock.value += 60.0
        await tick_site(hass, site)
    assert selected == ["Eco+"] and coordinator.state is not None
    assert (coordinator.state.state, coordinator.state.reason) == ("on", "own_regulation"), "waiting for surplus"

    hass.states.async_set(STATUS, "Completed")
    for _step in range(12):
        clock.value += 60.0
        await tick_site(hass, site)

    assert selected == selected_after
    assert (coordinator.state.state, coordinator.state.reason) == ("off", "vehicle_full")
    assert controller.resting is learnt
    await controller.async_shutdown()


async def test_a_zappi_found_stopped_while_the_sun_has_it_is_put_back_and_no_car_ended_anything(
    hass: HomeAssistant,
) -> None:
    """The mode reads `Stopped` again after the sun's Eco+ was seen (a command the zappi dropped, a stop at the
    charger), the car waiting as before: the sun selects Eco+ again at its retry, with no stop of its own and no
    wait for a car that stopped."""
    controller, site, coordinator, clock, selected = await _stack(hass, STRATEGY_SOLAR)
    await tick_site(hass, site)
    clock.value += 20.0
    await tick_site(hass, site)
    assert selected == ["Eco+"] and coordinator.state is not None and coordinator.state.reason == "own_regulation"

    hass.states.async_set(SELECT, "Stopped", OPTIONS)
    clock.value += 40.0
    await tick_site(hass, site)
    assert selected == ["Eco+"], "inside the retry nothing is sent"
    assert coordinator.state is not None and coordinator.state.state == "on"

    clock.value += 140.0
    await tick_site(hass, site)
    assert selected == ["Eco+", "Eco+"]
    assert coordinator.state.reason in ("own_regulation_start", "own_regulation")
    assert controller.adapter.path.mode() == MODE_OWN_SOLAR and controller.charge_origin == "solar"


async def test_after_an_overload_stop_the_sun_sends_nothing_and_only_the_regulators_resume_brings_eco_plus_back(
    hass: HomeAssistant,
) -> None:
    """Fuse first. The loop this closes: in Eco+ the zappi drew its whole current (its boost timer, a Minimum Green
    Level below 100 %), load balancing selected Stopped for the overload, and the sun, still `on` and finding the
    zappi off its mode, selected Eco+ again at its 120 s retry. That start asks room for the minimum only and ended
    what load balancing held back, so the zappi drew its whole current again: overload, Stopped, Eco+, overload.
    Now the sun sends nothing while load balancing holds the charge back, and the regulator's resume alone selects
    Eco+ again, with room for the whole switched current."""
    controller, site, coordinator, clock, selected = await _stack(hass, STRATEGY_SOLAR)
    await tick_site(hass, site)
    hass.states.async_set(PLUG, "Charging")  # the boost timer: 16 A from the grid, in Eco+
    clock.value += 20.0
    await tick_site(hass, site)
    assert selected == ["Eco+"] and controller.charge_origin == "solar"
    whole = controller.switched_current().amps

    await controller.async_apply_regulated_current(0, must_lower=True)  # the regulator's pause for the overload
    hass.states.async_set(PLUG, "EV Connected")
    await hass.async_block_till_done()
    assert selected == ["Eco+", "Stopped"]
    assert controller.paused_by_balancing is True and controller.paused_charge_origin == "solar"

    # The sun's retry comes and goes, many times over: nothing is sent, and the charge stays held back.
    for _retry in range(45):
        clock.value += 60.0
        await tick_site(hass, site)
        assert selected == ["Eco+", "Stopped"], clock.value
    assert coordinator.state is not None
    assert (coordinator.state.state, coordinator.state.reason) == ("on", "own_regulation"), "nor said refused"
    assert controller.paused_by_balancing is True and controller.paused_charge_origin == "solar"

    # The regulator's resume, as the site sends it: not with room for the minimum, only for the whole current.
    controller.set_start_cap(lambda: controller.min_current_a + 1.0)
    assert await controller.async_battery_probe_start(int(whole), capped=True) is False
    await hass.async_block_till_done()
    assert selected == ["Eco+", "Stopped"] and controller.paused_by_balancing is True
    controller.set_start_cap(lambda: whole)
    assert await controller.async_battery_probe_start(int(whole), capped=True) is True
    await hass.async_block_till_done()
    assert selected == ["Eco+", "Stopped", "Eco+"]
    assert controller.charge_origin == "solar" and controller.paused_by_balancing is False

    for _minute in range(8):
        clock.value += 60.0
        await tick_site(hass, site)
    assert selected == ["Eco+", "Stopped", "Eco+"], "back on its own regulation: nothing more to send"
    assert (coordinator.state.state, coordinator.state.reason) == ("on", "own_regulation")


async def test_what_the_zappi_draws_on_its_own_regulation_does_not_teach_its_switched_current(
    hass: HomeAssistant,
) -> None:
    """The site reads the charger's own current: 7 A on the surplus is not what it draws switched on whole."""
    controller, site, _coordinator, clock, _selected = await _stack(hass, STRATEGY_SOLAR)
    await tick_site(hass, site)
    hass.states.async_set(PLUG, "Charging")
    before = controller.switched_current().amps

    set_charger_delivered_a(hass, CHARGER, 7.0)
    for now in range(200, 2000, 60):
        clock.value = float(now)
        await tick_site(hass, site)

    assert controller.on_own_solar is True
    assert controller.switched_current().amps == before


async def test_the_solar_share_of_a_zappi_on_its_own_regulation_is_reckoned_from_its_own_power(
    hass: HomeAssistant,
) -> None:
    """The site reads no current for a zappi: its CT power is what the car draws, as the house figures read it."""
    controller, site, coordinator, clock, selected = await _stack(hass, STRATEGY_SOLAR)
    controller.own_power_entity_id = POWER
    for phase in SITE_PHASES:
        hass.states.async_set(f"sensor.{CHARGER}_{phase.lower()}", "unavailable")
    hass.states.async_set(POWER, "0", WATTS)
    await tick_site(hass, site)
    assert selected == ["Eco+"]
    assert solar_share_of(hass, CHARGER, STRATEGY_SOLAR) is None, "waiting for surplus: no car power, no share"

    # The zappi charges at 1.4 kW with the site still exporting 600 W on each phase: all of it is the sun's.
    hass.states.async_set(PLUG, "Charging")
    hass.states.async_set(POWER, "1400", WATTS)
    set_site_power_w(hass, "solar_site", -600.0)
    clock.value = 200.0
    await tick_site(hass, site)
    assert coordinator.state.car_w == 1400.0
    assert solar_share_of(hass, CHARGER, STRATEGY_SOLAR) == 1.0

    # At 1.4 kW with the site importing 700 W over its three phases (the zappi's boost timer, say): half is the sun's.
    set_site_power_w(hass, "solar_site", 700.0 / 3)
    clock.value = 260.0
    await tick_site(hass, site)
    assert round(solar_share_of(hass, CHARGER, STRATEGY_SOLAR), 3) == 0.5
    assert selected == ["Eco+"], "and nothing is sent for it"


async def test_hybrid_counts_on_sun_from_one_phases_minimum_for_a_zappi_that_starts_on_one_phase(
    hass: HomeAssistant,
) -> None:
    """1.4 kW in place of 4.1 kW: a forecast hour of 3 kW surplus is sun the zappi takes, and the plan buys less."""
    await _stack(hass, STRATEGY_HYBRID)
    settings = domain_data(hass).auto_store.settings(CHARGER)

    _kw, one_phase_w = charge_power_limits(hass, CHARGER, settings, sun=True)
    _kw, bounds_w = charge_power_limits(hass, CHARGER, settings)
    assert one_phase_w == 6 * 230.0
    assert round(bounds_w) == 4157, "what bounds a learned power or a car's limit stays the charger's three phases"

    hass.states.async_set(PHASE_SETTING, "3", PHASE_OPTIONS)
    assert charge_power_limits(hass, CHARGER, settings, sun=True)[1] == bounds_w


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


async def _control(hass: HomeAssistant, hass_ws_client: Any, charger_id: str = CHARGER) -> dict[str, Any]:
    """`get_entity_config`'s answer for the charger."""
    client = await admin(hass, hass_ws_client)
    return (await ws_call(client, get_message(charger_id)))["result"]["config"]


async def test_a_zappi_is_added_with_its_own_solar_mode_in_its_path_and_no_setting(hass: HomeAssistant) -> None:
    data = await _added(hass, "myenergi")

    assert data["control_path"]["own_solar_option"] == "Eco+"
    assert "own_solar_regulation" not in data


async def test_an_sma_ev_charger_is_added_without_one(hass: HomeAssistant) -> None:
    """Its Optimised charging needs a Sunny Home Manager and is untried on hardware."""
    data = await _added(hass, "smaev")

    assert "own_solar_option" not in data["control_path"]


async def test_there_is_no_field_for_it_among_the_chargers_settings(hass: HomeAssistant, hass_ws_client) -> None:
    controller, *_ = await _stack(hass, STRATEGY_SOLAR)
    assert controller.own_solar_regulation is True

    config = await _control(hass, hass_ws_client)

    assert "own_solar_regulation" not in [item["field"] for item in config["fields"]]


async def test_a_charger_without_a_solar_regulation_of_its_own_is_not_handed_the_sun(hass: HomeAssistant) -> None:
    _charger, _site, controller, *_ = await solar_setup(hass)

    assert controller.own_solar_regulation is False


async def test_a_zappi_whose_status_is_not_read_is_not_handed_the_sun_on_its_site(hass: HomeAssistant) -> None:
    """A zappi added before its plug status was read has no status sensor: it is handed the sun once it is added
    again."""
    controller, site, _coordinator, _clock, selected = await _stack(hass, STRATEGY_SOLAR, status=False)

    await tick_site(hass, site)

    assert controller.own_solar_regulation is False
    assert "Eco+" not in selected


async def test_beside_a_home_battery_the_sun_is_spotnavs_again(hass: HomeAssistant) -> None:
    """A battery added later: the charger and the battery would take the same surplus, each by its own reckoning."""
    controller, _site, _coordinator, _clock, _selected = await _stack(hass, STRATEGY_SOLAR)
    assert controller.own_solar_regulation is True

    site_entry = hass.config_entries.async_get_entry("solar_site")
    hass.states.async_set("sensor.home_battery_power", "0", WATTS)
    hass.config_entries.async_update_entry(
        site_entry, data={**site_entry.data, CONF_BATTERY_AGGREGATE_POWER_ENTITY: "sensor.home_battery_power"}
    )
    await hass.async_block_till_done()

    assert controller_for(hass, CHARGER).own_solar_regulation is False


async def test_on_a_site_that_cannot_run_solar_the_zappi_is_not_handed_the_sun(hass: HomeAssistant) -> None:
    """A site that measures its total directly and has no grid power: Solar and Hybrid cannot run there."""
    controller, _site, coordinator, _clock, _selected = await _stack(hass, STRATEGY_SOLAR)
    site_entry = hass.config_entries.async_get_entry("solar_site")
    data = {key: value for key, value in site_entry.data.items() if key != CONF_GRID_POWER_SOURCE}

    hass.config_entries.async_update_entry(site_entry, data={**data, CONF_MEASUREMENT_MODE: MEASUREMENT_MODE_DIRECT})

    assert coordinator.own_solar_allowed() is False and controller.own_solar_regulation is False


# --- the zappi's Minimum Green Level beside an import target (`api/entity_fields.charger_control_descriptor`)


def _grid_share(config: dict[str, Any]) -> list[dict[str, str]]:
    return [found for found in config["control"]["conflicts"] if found["kind"] == "own_solar_grid_share"]


def _import_target(hass: HomeAssistant, target_kw: float | None) -> None:
    site_entry = hass.config_entries.async_get_entry("solar_site")
    data = {key: value for key, value in site_entry.data.items() if key != CONF_IMPORT_TARGET_KW}
    hass.config_entries.async_update_entry(
        site_entry, data=data if target_kw is None else {**data, CONF_IMPORT_TARGET_KW: target_kw}
    )


async def test_a_green_level_below_100_is_said_in_the_zappis_settings_on_a_site_with_an_import_target(
    hass: HomeAssistant, hass_ws_client
) -> None:
    """Below 100 % the zappi starts in Eco+ on less surplus than its minimum and takes the rest from the grid."""
    await _stack(hass, STRATEGY_SOLAR)
    _import_target(hass, 4.0)
    hass.states.async_set(GREEN_LEVEL, "50", PERCENT)

    found = _grid_share(await _control(hass, hass_ws_client))

    assert found == [
        {"kind": "own_solar_grid_share", "entity_id": GREEN_LEVEL, "label": "Minimum Green Level", "state": "50"}
    ]


async def test_a_green_level_of_100_or_one_that_cannot_be_read_says_nothing(
    hass: HomeAssistant, hass_ws_client
) -> None:
    await _stack(hass, STRATEGY_SOLAR)
    _import_target(hass, 4.0)

    for state in ("100", "unavailable"):
        hass.states.async_set(GREEN_LEVEL, state, PERCENT)
        assert _grid_share(await _control(hass, hass_ws_client)) == [], state


async def test_without_an_import_target_the_green_level_is_the_persons_own(hass: HomeAssistant, hass_ws_client) -> None:
    await _stack(hass, STRATEGY_SOLAR)
    _import_target(hass, None)
    hass.states.async_set(GREEN_LEVEL, "50", PERCENT)

    assert _grid_share(await _control(hass, hass_ws_client)) == []


async def test_the_green_level_is_not_said_where_the_sun_is_not_handed_to_the_zappi(
    hass: HomeAssistant, hass_ws_client
) -> None:
    await _stack(hass, STRATEGY_SOLAR, status=False)
    _import_target(hass, 4.0)
    hass.states.async_set(GREEN_LEVEL, "50", PERCENT)

    assert _grid_share(await _control(hass, hass_ws_client)) == []


async def test_the_green_level_is_never_a_status_line(hass: HomeAssistant) -> None:
    """A line in the charger's settings only: nothing for the card's status or a notification."""
    controller, *_ = await _stack(hass, STRATEGY_SOLAR)
    _import_target(hass, 4.0)
    hass.states.async_set(GREEN_LEVEL, "50", PERCENT)

    assert controller.charger_conflicts == []


def test_an_app_that_does_not_read_the_line_gets_waiting_for_sun_in_its_place() -> None:
    line = {"code": "solar_own_regulation", "params": {}}

    assert _status_for_app(line, set()) == {"code": "solar_waiting_for_sun", "params": {}}
    assert _status_for_app(line, {APP_READS_OWN_SOLAR}) == line


async def test_a_boost_under_a_persons_stop_that_could_not_be_ended_keeps_being_tried_but_says_so_once(
    hass: HomeAssistant, freezer: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """The hub does not answer the stop-boost service: the ending is tried again with the automatic stop's retry,
    and the log says it is ending the boost once for the plug-in, not at every try."""
    controller, site, clock, _selected = await _resting_under_the_sun(hass)
    calls = _boost_stop(hass, fails=True)
    await _press_stop(hass, controller)
    caplog.set_level("INFO", logger="custom_components.spotnav")

    freezer.tick(timedelta(minutes=10))
    await _a_boost_begins(hass)
    await _minutes_pass(hass, site, clock, freezer, 6)
    assert len(calls) >= 3, "still tried: the boost charges against the person's Stop"
    said = [
        record
        for record in caplog.records
        if record.levelname == "INFO" and "boost began while a person's Stop" in record.getMessage()
    ]
    assert len(said) == 1
    await controller.async_shutdown()


async def test_a_start_that_ends_an_overload_stop_saves_that_at_once(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The kept overload stop is cleared by the start that went out, and saved then, not only at the next save for
    another reason: a restart in between would hold the car to the whole current once more."""
    controller, _selected, whole = await _stopped_for_an_overload(hass)
    saved: list[bool] = []
    monkeypatch.setattr(controller, "_save_memory_soon", lambda: saved.append(controller._overload_stopped))
    controller.set_start_cap(lambda: whole)
    assert await controller.async_start(cause="solar") is True
    assert controller._overload_stopped is False and False in saved
    await controller.async_shutdown()
