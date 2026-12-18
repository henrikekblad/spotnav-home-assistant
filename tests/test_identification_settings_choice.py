"""A car chosen in the settings while a car is plugged in and nothing is being identified is a person's choice.

The card's Car row and the plan dialog's Vehicle select write the settings' target vehicle. With a plug-in being
identified that write is the answer (`manual`). With none (a decision kept across a restart, identification off, a
car chosen just before the plug-in) the write was only noted as the time of a choice, and what was decided before
went on saying how the car was decided.

Field case: the car identified by its plug sensor, Home Assistant restarted with it plugged in, the other car chosen
in the card two hours later, and the car line still read "identified by the car's charging cable".

* Such a choice is the plug-in's decision from then on: `manual` for the card, the session record, the other
  chargers and the next restart, and a correction in the history.
* It is listened to after a short unplug as a choice in **Change car** is.
* A guest car kept across the restart ends with the household car chosen.
* With identification off it says the car was chosen, where the plug-in itself names no method.
* With no car plugged in nothing is claimed, and writing the car that already stands changes nothing.
"""

from __future__ import annotations

from dataclasses import replace

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.const import GUEST_VEHICLE_ID
from custom_components.spotnav.planning.auto_settings import TargetSocIntent
from custom_components.spotnav.runtime import charger_data, domain_data
from custom_components.spotnav.vehicles.guest import is_guest
from custom_components.spotnav.vehicles.identification import (
    METHOD_ASSUMED,
    METHOD_MANUAL,
    METHOD_PLUG_SENSOR,
    RECENT_CHOICE_S,
    UNPLUG_DEBOUNCE_S,
)

from .test_identification_choice_time import choose_in_the_card
from .test_identification_hand_choice import history
from .test_identification_restart_states import _restart
from .test_vehicle_identification import World
from .test_vehicle_identification import world as world  # noqa: F401 - the fixture

pytestmark = pytest.mark.usefixtures("offline_relay")


async def choose_in_the_plan_dialog(world: World, hass: HomeAssistant, car: str) -> None:
    """A person picks the car in the plan dialog: the charger's own settings write, with that car's target."""
    vehicle = world.cars[car]
    await charger_data(hass, world.entry.entry_id).preview.async_apply_settings(
        mutate=lambda settings: replace(settings, target=TargetSocIntent(vehicle_id=vehicle, target_percent=60.0))
    )
    await hass.async_block_till_done()


CHOICES = {"the-car-row": choose_in_the_card, "the-plan-dialog": choose_in_the_plan_dialog}


async def identified_by_its_plug_sensor_then_a_restart(world: World) -> None:
    """The Kia is identified by its plug sensor, and Home Assistant restarts with it plugged in: the decision is
    kept and nothing is being identified."""
    await world.start()
    await world.plug_in()
    world.car_says("Kia", "plug", "on")
    await world.later(30)
    assert world.settings.target.vehicle_id == world.cars["Kia"]
    assert world.identifier.method == METHOD_PLUG_SENSOR
    await world.later(3600)
    await _restart(world)
    assert world.identifier.diagnostics()["state"] is None, "nothing is being identified after the restart"
    assert world.identifier.dashboard()["method"] == METHOD_PLUG_SENSOR, "what was decided is kept"
    await world.later(7200)


# --------------------------------------------------------------------------------- after a restart


@pytest.mark.parametrize("choose", list(CHOICES.values()), ids=list(CHOICES))
async def test_a_car_chosen_in_the_settings_after_a_restart_is_selected_manually_and_stays_so(
    world: World, hass: HomeAssistant, choose
) -> None:
    await identified_by_its_plug_sensor_then_a_restart(world)
    await choose(world, hass, "Tesla")
    tesla, kia = world.cars["Tesla"], world.cars["Kia"]
    assert world.settings.target.vehicle_id == tesla
    assert world.identifier.method == METHOD_MANUAL, "the session records a person's choice"
    block = world.identifier.dashboard()
    assert (block["state"], block["method"], block["vehicle_id"]) == ("decided", METHOD_MANUAL, tesla), (
        "the car line says selected manually, not identified by the charging cable"
    )
    assert world.identifier.claims(tesla) and world.identifier.confirms(tesla)
    assert not world.identifier.claims(kia)
    entry = history(world)[-1]
    assert (entry["trigger"], entry["vehicle_id"], entry["method"]) == ("correction", tesla, METHOD_MANUAL)
    assert entry["answered_at"] is not None and entry["corrections"] == []
    assert world.identifier.last_plug_in()["method"] == METHOD_MANUAL
    assert world.sent() == [], "nothing is asked"
    await world.later(3600)
    await _restart(world)
    assert world.identifier.method == METHOD_MANUAL, "the next restart restores the person's choice"
    assert world.identifier.dashboard()["method"] == METHOD_MANUAL


async def test_a_car_chosen_in_the_settings_after_a_restart_is_corrected_by_its_own_report_after_a_short_unplug(
    world: World, hass: HomeAssistant
) -> None:
    await identified_by_its_plug_sensor_then_a_restart(world)
    world.car_says("Kia", "plug", "off")
    world.car_says("Tesla", "plug", "on")
    await world.later(120)
    await choose_in_the_card(world, hass, "Tesla")
    assert world.identifier.method == METHOD_MANUAL
    await world.later(5400)
    await world.unplug()
    await world.later(34)
    world.car_says("Kia", "plug", "on")
    await world.later(66)
    world.connected = True
    await world.observe()
    assert world.settings.target.vehicle_id == world.cars["Tesla"], "another car's plug sensor is no word against a person"
    assert world.identifier.method == METHOD_MANUAL
    await world.later(318)
    world.car_says("Tesla", "plug", "off")
    await hass.async_block_till_done()
    assert world.settings.target.vehicle_id == world.cars["Kia"], "the Tesla said it left"
    assert world.identifier.method == METHOD_PLUG_SENSOR
    assert history(world)[-1]["trigger"] == "replug"


async def test_a_car_chosen_in_the_settings_after_a_restart_is_forgotten_at_the_unplug(
    world: World, hass: HomeAssistant
) -> None:
    await identified_by_its_plug_sensor_then_a_restart(world)
    await choose_in_the_card(world, hass, "Tesla")
    await world.later(3600)
    await world.unplug()
    await world.later(UNPLUG_DEBOUNCE_S + 1)
    assert world.identifier.diagnostics()["state"] is None and world.identifier.dashboard() is None
    await world.later(RECENT_CHOICE_S)
    await world.plug_in()
    assert world.identifier.dashboard()["state"] == "waiting", "the next plug-in is identified as any other"
    assert world.identifier.method == METHOD_ASSUMED


async def test_the_car_that_stands_written_again_after_a_restart_keeps_how_it_was_decided(
    world: World, hass: HomeAssistant
) -> None:
    await identified_by_its_plug_sensor_then_a_restart(world)
    before = history(world)
    await choose_in_the_card(world, hass, "Kia")
    await choose_in_the_plan_dialog(world, hass, "Kia")
    assert world.settings.target.target_percent == 60.0, "the settings were written"
    assert world.identifier.method == METHOD_PLUG_SENSOR, "the same car is no choice"
    assert world.identifier.dashboard()["method"] == METHOD_PLUG_SENSOR
    assert world.identifier.diagnostics()["state"] is None and history(world) == before
    assert world.identifier.diagnostics()["chosen_at"] is None


async def test_a_household_car_chosen_in_the_settings_after_a_restart_ends_a_guest_kept_across_it(
    world: World, hass: HomeAssistant
) -> None:
    await world.start()
    before = world.settings
    await world.plug_in()
    assert await world.identifier.async_answer(GUEST_VEHICLE_ID)
    await hass.async_block_till_done()
    await world.later(3600)
    await _restart(world)
    assert is_guest(world.settings) and world.identifier.guest, "still plugged in: still the guest"
    assert world.identifier.diagnostics()["state"] is None
    tesla = world.cars["Tesla"]
    await domain_data(hass).auto_store.async_update(
        world.entry.entry_id, mutate=lambda s: replace(s, target=TargetSocIntent(vehicle_id=tesla, target_percent=70.0))
    )
    await hass.async_block_till_done()
    settings = world.settings
    assert settings.target == TargetSocIntent(vehicle_id=tesla, target_percent=70.0)
    assert settings.driver == before.driver and not is_guest(settings), "the guest's plan is gone, the car chosen stays"
    assert not world.identifier.guest and world.identifier.method == METHOD_MANUAL
    assert world.identifier.dashboard()["method"] == METHOD_MANUAL
    await world.later(60)
    await _restart(world)
    assert not world.identifier.guest and world.identifier.method == METHOD_MANUAL


# --------------------------------------------------------------------------------- identification off


@pytest.mark.parametrize("choose", list(CHOICES.values()), ids=list(CHOICES))
async def test_with_identification_off_a_car_chosen_in_the_settings_while_plugged_in_says_it_was_chosen(
    world: World, hass: HomeAssistant, choose
) -> None:
    await world.start(mode="off")
    await world.plug_in()
    tesla, kia = world.cars["Tesla"], world.cars["Kia"]
    assert world.identifier.dashboard()["method"] is None, "nothing chose the car at this plug-in"
    assert not world.identifier.confirms(kia), "two cars and nothing identifying them is a guess"
    await world.later(600)
    await choose(world, hass, "Tesla")
    assert world.identifier.method == METHOD_MANUAL
    block = world.identifier.dashboard()
    assert (block["state"], block["method"], block["vehicle_id"]) == ("decided", METHOD_MANUAL, tesla)
    assert world.identifier.confirms(tesla), "a person said which car is plugged in"
    entries = history(world)
    assert len(entries) == 1, "the plug-in's own entry"
    assert entries[0]["skipped"]["reason"] == "off" and entries[0]["method"] is None
    assert [(item["vehicle_id"], item["method"]) for item in entries[0]["corrections"]] == [(tesla, METHOD_MANUAL)]
    assert world.sent() == []
    await world.unplug()
    await world.later(UNPLUG_DEBOUNCE_S + 1)
    await world.later(RECENT_CHOICE_S)
    await world.plug_in()
    assert world.identifier.dashboard()["method"] is None, "the next plug-in names no method again"
    assert not world.identifier.confirms(tesla)


# --------------------------------------------------------------------------------- no car plugged in


@pytest.mark.parametrize("choose", list(CHOICES.values()), ids=list(CHOICES))
async def test_a_car_chosen_in_the_settings_with_no_car_plugged_in_claims_nothing(
    world: World, hass: HomeAssistant, choose
) -> None:
    await world.start()
    await _restart(world)
    await world.later(600)
    await choose(world, hass, "Tesla")
    tesla = world.cars["Tesla"]
    assert world.settings.target.vehicle_id == tesla
    assert world.identifier.method is None and world.identifier.dashboard() is None
    assert world.identifier.diagnostics()["state"] is None and history(world) == []
    assert not world.identifier.claims(tesla)
    assert world.identifier.diagnostics()["chosen_at"] is not None, "when it was chosen is still kept for a plug-in"
    await world.later(RECENT_CHOICE_S + 1)
    await world.plug_in()
    assert world.identifier.dashboard()["state"] == "waiting", "identified as any plug-in"
    assert world.identifier.method == METHOD_ASSUMED


async def test_a_car_chosen_in_the_settings_while_it_is_not_known_whether_a_car_is_plugged_in_claims_nothing(
    world: World, hass: HomeAssistant
) -> None:
    """After the restart the charger has not said yet whether a car is plugged in: what was decided holds until it
    does, and a choice made meanwhile is the choice just before a plug-in at most."""
    await world.start()
    await world.plug_in()
    world.car_says("Kia", "plug", "on")
    await world.later(30)
    assert world.identifier.method == METHOD_PLUG_SENSOR
    world.connected = None
    await _restart(world)
    await choose_in_the_card(world, hass, "Tesla")
    assert world.identifier.method == METHOD_PLUG_SENSOR and world.identifier.dashboard() is None
    assert world.identifier.diagnostics()["state"] is None
    assert not world.identifier.claims(world.cars["Tesla"])


async def test_one_car_at_the_charger_written_in_the_settings_makes_no_plug_in_of_it(
    world: World, hass: HomeAssistant
) -> None:
    await world.start(mode="off")
    kia = world.cars["Kia"]
    await domain_data(hass).auto_store.async_update(
        world.entry.entry_id,
        mutate=lambda settings: replace(settings, vehicle_ids=(kia,), target=TargetSocIntent(vehicle_id=None, target_percent=80.0)),
    )
    await world.plug_in()
    await world.later(600)
    await choose_in_the_plan_dialog(world, hass, "Kia")
    assert world.settings.target.vehicle_id == kia
    assert world.identifier.diagnostics()["state"] is None and world.identifier.dashboard() is None
