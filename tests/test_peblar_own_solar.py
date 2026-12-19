"""The sun handed to a Peblar's own Pure solar, as a zappi's is to its Eco+ (`tests/test_own_solar_regulation.py`).

A Peblar whose smart charging select offers Pure solar (the core integration offers the solar modes only where the
charger has a power meter configured) is added with that select in its path. Under Solar and Hybrid, on a site with
a solar source and no home battery, the sun's start selects Pure solar and turns the charge switch on, and the
Peblar follows the surplus by itself. A start that is not the sun's selects Default again; a stop turns the switch
off and leaves the select. Pure solar is no own-mode conflict while it is SpotNav's mode for the charger; Smart solar,
Fast solar and Scheduled still are.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.spotnav.execution.chargers.base import MODE_OWN_SOLAR, MODE_START, MODE_STOP
from custom_components.spotnav.execution.controller import ChargingController, ChargingPlan
from custom_components.spotnav.execution.hybrid_execution import charge_power_limits
from custom_components.spotnav.flows.charger_detection import detect_charger
from custom_components.spotnav.planning.auto_settings import STRATEGY_HYBRID, STRATEGY_SOLAR
from custom_components.spotnav.runtime import domain_data

from .charger_helpers import detected_config
from .charger_shapes import _e, register_shape, SHAPES
from .world import controller_of, set_site_power_w, solar_setup, tick_site

pytestmark = pytest.mark.usefixtures("offline_relay")

CHARGER = "solar_charger"
SWITCH = "switch.peblar_charge"
SELECT = "select.peblar_smart_charging"
STATUS = "sensor.peblar_cp_state"
LIMIT = "number.peblar_charge_current_limit"
SINGLE_PHASE = "switch.peblar_force_single_phase"
SOLAR_OPTIONS = {"options": ["default", "fast_solar", "pure_solar", "smart_solar"]}
#: The Peblar with its force single phase switch, which the core integration creates where phases may be forced.
PEBLAR = replace(
    SHAPES["peblar"],
    entities=(
        *(
            replace(entity, attrs=SOLAR_OPTIONS) if entity.key == "smart_charging" else entity
            for entity in SHAPES["peblar"].entities
        ),
        _e("switch", "PB777_force_single_phase", "force_single_phase", "off", translation_key=True),
    ),
)


def _obedient(hass: HomeAssistant) -> list[tuple[str, str]]:
    """A select, switches and a number that take what they are told; returns what was written, in order."""
    written: list[tuple[str, str]] = []

    async def select_option(call: ServiceCall) -> None:
        written.append((call.data["entity_id"], call.data["option"]))
        hass.states.async_set(call.data["entity_id"], call.data["option"], SOLAR_OPTIONS)

    async def turn_on(call: ServiceCall) -> None:
        for entity_id in _ids(call):
            written.append((entity_id, "on"))
            hass.states.async_set(entity_id, "on")

    async def turn_off(call: ServiceCall) -> None:
        for entity_id in _ids(call):
            written.append((entity_id, "off"))
            hass.states.async_set(entity_id, "off")

    async def set_value(call: ServiceCall) -> None:
        hass.states.async_set(call.data["entity_id"], str(call.data["value"]), {"unit_of_measurement": "A"})

    hass.services.async_register("select", "select_option", select_option)
    hass.services.async_register("switch", "turn_on", turn_on)
    hass.services.async_register("switch", "turn_off", turn_off)
    hass.services.async_register("number", "set_value", set_value)
    return written


def _ids(call: ServiceCall) -> list[str]:
    entity_id = call.data["entity_id"]
    return [entity_id] if isinstance(entity_id, str) else list(entity_id)


def _selected(written: list[tuple[str, str]]) -> list[str]:
    return [value for entity_id, value in written if entity_id == SELECT]


async def _peblar(hass: HomeAssistant, *, handed: bool = True) -> tuple[ChargingController, list[tuple[str, str]]]:
    """A bare controller of a detected Peblar with a car plugged in, stopped, on Default; `handed`: the site hands it
    the sun."""
    ids = register_shape(hass, PEBLAR)
    found = detect_charger(hass, ids["device_id"])
    written = _obedient(hass)
    hass.states.async_set(SWITCH, "off")
    hass.states.async_set(STATUS, "suspended")
    controller = ChargingController(hass, "entry_peblar", detected_config(found))
    controller.set_own_solar_gate(lambda: handed)
    await controller.async_initialize()
    return controller, written


async def _stack(
    hass: HomeAssistant, strategy: str, *, option: str = "default"
) -> tuple[Any, Any, Any, Any, list[tuple[str, str]]]:
    """A Peblar on a site that imports 2 kW on each phase, its smart charging on `option`: `(controller, site,
    coordinator, clock, written)`."""
    ids = register_shape(hass, PEBLAR)
    found = detect_charger(hass, ids["device_id"])
    hass.states.async_set(STATUS, "suspended")
    hass.states.async_set(SELECT, option, SOLAR_OPTIONS)
    _charger, site_entry, controller, coordinator, clock, _on, _off = await solar_setup(
        hass, strategy=strategy, charger_config=detected_config(found)
    )
    hass.states.async_set(SWITCH, "off")
    written = _obedient(hass)
    set_site_power_w(hass, "solar_site", 2000.0)
    clock.value = 130.0
    return controller, controller_of(hass, site_entry.entry_id), coordinator, clock, written


def _window(minutes_left: float) -> ChargingPlan:
    now = dt_util.utcnow()
    return ChargingPlan(
        start=(now - timedelta(minutes=1)).isoformat(),
        end=(now + timedelta(minutes=minutes_left)).isoformat(),
        amps=16,
        phases=3,
        auto_identity="peblar-own-solar-test",
    )


# --- found when it is added (`flows/charger_detection.py`)


async def test_a_peblar_with_solar_modes_is_added_with_pure_solar_and_its_phase_switch_in_its_path(
    hass: HomeAssistant,
) -> None:
    found = detect_charger(hass, register_shape(hass, PEBLAR)["device_id"])

    assert found.control_path == {
        "kind": "switch_budget",
        "entity_id": SWITCH,
        "inverted": False,
        "own_solar_select": SELECT,
        "own_solar_option": "pure_solar",
        "own_solar_off_option": "default",
        "own_solar_phase_entity": SINGLE_PHASE,
    }


async def test_a_peblar_without_a_power_meter_offers_no_solar_mode_and_is_added_without_one(
    hass: HomeAssistant,
) -> None:
    shape = replace(
        PEBLAR,
        entities=tuple(
            replace(entity, attrs={"options": ["default", "scheduled"]}) if entity.key == "smart_charging" else entity
            for entity in PEBLAR.entities
        ),
    )
    found = detect_charger(hass, register_shape(hass, shape)["device_id"])
    assert found.control_path is not None
    assert "own_solar_option" not in found.control_path

    controller = ChargingController(hass, "entry_peblar", detected_config(found))
    await controller.async_initialize()
    assert controller.own_solar_regulation is False and controller.adapter.path.mode() is None
    await controller.async_shutdown()


async def test_a_peblar_found_on_pure_solar_is_no_conflict_at_the_add(hass: HomeAssistant) -> None:
    shape = replace(
        PEBLAR,
        entities=tuple(
            replace(entity, state="pure_solar") if entity.key == "smart_charging" else entity
            for entity in PEBLAR.entities
        ),
    )
    found = detect_charger(hass, register_shape(hass, shape)["device_id"])

    assert found.conflicts == []


# --- the path (`execution/chargers/peblar.py`)


async def test_the_suns_start_selects_pure_solar_and_turns_the_charge_on(hass: HomeAssistant) -> None:
    controller, written = await _peblar(hass)
    assert controller.own_solar_regulation is True

    assert await controller.async_start(cause="solar") is True

    assert _selected(written) == ["pure_solar"]
    assert written.index((SELECT, "pure_solar")) < written.index((SWITCH, "on")), "the mode before the switch"
    assert controller.adapter.path.mode() == MODE_OWN_SOLAR and controller.on_own_solar is True
    assert controller.charge_control_on is True and controller.charging is False
    await controller.async_shutdown()


async def test_a_start_that_is_not_the_suns_selects_default_again(hass: HomeAssistant) -> None:
    """A plan window's charge is the grid's too: Pure solar would hold it to the surplus."""
    controller, written = await _peblar(hass)
    await controller.async_start(cause="solar")
    hass.states.async_set(STATUS, "charging")

    assert await controller.async_start() is True

    assert _selected(written) == ["pure_solar", "default"]
    assert controller.adapter.path.mode() == MODE_START
    await controller.async_shutdown()


async def test_the_suns_start_puts_a_peblar_left_on_default_back_on_pure_solar(hass: HomeAssistant) -> None:
    controller, written = await _peblar(hass)
    await controller.async_start()
    hass.states.async_set(STATUS, "charging")

    assert await controller.async_start(cause="solar") is True

    assert _selected(written) == ["pure_solar"]
    assert controller.adapter.path.mode() == MODE_OWN_SOLAR
    await controller.async_shutdown()


async def test_a_start_already_in_effect_in_the_mode_asked_for_is_not_sent_again(hass: HomeAssistant) -> None:
    controller, written = await _peblar(hass)
    await controller.async_start(cause="solar")
    count = len(written)

    assert await controller.async_start(cause="solar") is True

    assert len(written) == count
    await controller.async_shutdown()


async def test_a_stop_turns_the_charge_off_and_leaves_pure_solar(hass: HomeAssistant) -> None:
    controller, written = await _peblar(hass)
    await controller.async_start(cause="solar")

    await controller.async_stop()

    assert written[-1] == (SWITCH, "off")
    assert hass.states.get(SELECT).state == "pure_solar"
    assert controller.adapter.path.mode() == MODE_STOP
    await controller.async_shutdown()


async def test_waiting_for_surplus_on_pure_solar_the_peblar_holds_the_car_back_itself(hass: HomeAssistant) -> None:
    controller, _written = await _peblar(hass)
    assert controller.waits_in_own_solar is False  # stopped: nothing is held back

    await controller.async_start(cause="solar")
    assert controller.waits_in_own_solar is True

    hass.states.async_set(STATUS, "charging")
    assert controller.waits_in_own_solar is False
    await controller.async_shutdown()


async def test_a_peblar_never_learns_to_rest(hass: HomeAssistant) -> None:
    """Its stop is a pause of the switch, which ends no session that only somebody at the charger begins again."""
    controller, _written = await _peblar(hass)

    assert controller.adapter.path.learns_rest is False
    controller.adapter.path.learn_rest()
    assert controller.adapter.rests is False
    await controller.async_shutdown()


async def test_force_single_phase_says_a_charge_on_pure_solar_starts_on_one_phase(hass: HomeAssistant) -> None:
    controller, _written = await _peblar(hass)

    assert controller.own_solar_start_phases() is None
    hass.states.async_set(SINGLE_PHASE, "on")
    assert controller.own_solar_start_phases() == 1
    hass.states.async_set(SINGLE_PHASE, "unavailable")
    assert controller.own_solar_start_phases() is None, "unreadable: the charger's phases, the higher start power"
    await controller.async_shutdown()


async def test_spotnav_switches_no_phases_while_the_sun_is_handed_to_the_peblar(hass: HomeAssistant) -> None:
    """Pure solar sets its phases itself, and the force single phase switch is the person's then."""
    controller, _written = await _peblar(hass)

    assert controller.phase_switch_allowed() is False
    await controller.async_shutdown()


async def test_what_spotnav_selected_is_kept_over_a_restart(hass: HomeAssistant) -> None:
    controller, _written = await _peblar(hass)
    await controller.async_start(cause="solar")

    assert controller.adapter.memory() == {"own_solar_selected": True}
    controller.adapter.restore_memory({"own_solar_selected": "yes"})
    assert controller.adapter.memory() == {}, "storage is untrusted: a wrong kind reads as absent"
    await controller.async_shutdown()


# --- not handed the sun: Pure solar is the person's


async def test_where_the_sun_is_not_handed_a_pure_solar_the_person_chose_is_left_by_a_start(
    hass: HomeAssistant,
) -> None:
    controller, written = await _peblar(hass, handed=False)
    hass.states.async_set(SELECT, "pure_solar", SOLAR_OPTIONS)

    assert await controller.async_start() is True

    assert _selected(written) == []
    assert [found.state for found in controller.charger_conflicts] == ["pure_solar"]
    await controller.async_shutdown()


# --- own modes (`execution/charger_entities.py`)


@pytest.mark.parametrize(
    ("option", "conflict"),
    [("default", False), ("pure_solar", False), ("smart_solar", True), ("fast_solar", True)],
)
async def test_pure_solar_is_no_own_mode_while_the_sun_is_handed_and_the_other_solar_modes_are(
    hass: HomeAssistant, option: str, conflict: bool
) -> None:
    """Smart and Fast solar take part of the charge from the grid: the person's, said, with Default as the fix."""
    controller, _written = await _peblar(hass)
    hass.states.async_set(SELECT, option, SOLAR_OPTIONS)

    found = controller.charger_conflicts

    assert [(item.entity_id, item.value) for item in found] == ([(SELECT, "default")] if conflict else [])
    await controller.async_shutdown()


# --- the whole stack: Solar and Hybrid


async def test_under_solar_the_peblar_is_put_on_pure_solar_with_no_surplus_and_left_there(hass: HomeAssistant) -> None:
    controller, site, coordinator, clock, written = await _stack(hass, STRATEGY_SOLAR)

    await tick_site(hass, site)
    assert _selected(written) == ["pure_solar"] and hass.states.get(SWITCH).state == "on"
    assert coordinator.state is not None and coordinator.state.state == "on"
    count = len(written)

    # No surplus for an hour, the Peblar waiting: nothing is stopped and nothing is sent again, so none of its three
    # pauses in ten minutes is spent.
    for now in range(190, 3730, 60):
        clock.value = float(now)
        await tick_site(hass, site)
    assert (SWITCH, "off") not in written[count:]
    assert _selected(written) == ["pure_solar"]
    assert coordinator.state.state == "on" and coordinator.state.reason == "own_regulation"
    assert controller.charger_conflicts == []


async def test_under_hybrid_a_plan_window_has_default_and_its_end_gives_pure_solar_back(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, site, coordinator, clock, written = await _stack(hass, STRATEGY_HYBRID)
    await tick_site(hass, site)
    assert _selected(written) == ["pure_solar"]

    plan = _window(1)
    await controller.async_install(plan)
    await hass.async_block_till_done()
    assert _selected(written) == ["pure_solar", "default"], "the window's start changes the mode of a start in effect"
    hass.states.async_set(STATUS, "charging")

    after_window = plan.end_time + timedelta(seconds=1)
    async_fire_time_changed(hass, after_window)
    await hass.async_block_till_done()
    monkeypatch.setattr(dt_util, "utcnow", lambda: after_window)
    clock.value = 330.0
    await tick_site(hass, site)

    assert _selected(written) == ["pure_solar", "default", "pure_solar"]
    assert controller.charge_origin == "solar"


async def test_hybrid_counts_on_sun_from_one_phases_minimum_for_a_peblar_forced_to_one_phase(
    hass: HomeAssistant,
) -> None:
    await _stack(hass, STRATEGY_HYBRID)
    settings = domain_data(hass).auto_store.settings(CHARGER)
    _kw, bounds_w = charge_power_limits(hass, CHARGER, settings)
    assert charge_power_limits(hass, CHARGER, settings, sun=True)[1] == bounds_w

    hass.states.async_set(SINGLE_PHASE, "on")

    assert charge_power_limits(hass, CHARGER, settings, sun=True)[1] == 6 * 230.0


@pytest.mark.parametrize("how", ["removed", "disabled"])
async def test_a_peblar_left_on_pure_solar_goes_back_to_default_when_its_charger_is_removed_or_disabled(
    hass: HomeAssistant, how: str
) -> None:
    _controller, site, _coordinator, _clock, written = await _stack(hass, STRATEGY_SOLAR)
    await tick_site(hass, site)
    assert _selected(written) == ["pure_solar"]

    if how == "removed":
        assert await hass.config_entries.async_remove(CHARGER)
    else:
        assert await hass.config_entries.async_set_disabled_by(CHARGER, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()

    assert _selected(written) == ["pure_solar", "default"]


async def test_a_pure_solar_the_person_chose_before_spotnav_is_left_at_the_hand_back(hass: HomeAssistant) -> None:
    _controller, site, _coordinator, _clock, written = await _stack(hass, STRATEGY_SOLAR, option="pure_solar")
    await tick_site(hass, site)
    assert _selected(written) == [], "already on Pure solar: only the switch"

    assert await hass.config_entries.async_remove(CHARGER)
    await hass.async_block_till_done()

    assert _selected(written) == []
