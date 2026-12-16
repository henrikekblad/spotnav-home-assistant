"""A car chosen by hand where nothing was being identified is listened to as a plug-in's car is.

A person's choice in the card or the app (`VehicleIdentifier.async_answer`) with no plug-in being identified (a
decision kept across a restart, identification off, a car chosen just before the plug-in), or of a car that came
after the question did, makes the plug-in's session itself. That session heard nothing: a short unplug after it set
`recheck_until` half an hour ahead and looked once (`_recheck`), and the chosen car's report that it was unplugged,
minutes later, changed nothing.

Field case: the car chosen by hand, the plug moved to the other car in under two minutes, the chosen car's plug
sensor "off" five minutes after that, and the chosen car still planned for.

* Such a session listens as one a plug-in began: to the cars' entities and once a minute, so the recheck runs until
  `recheck_until` and no longer.
* Its listeners go where a plug-in's go: at the unplug that lasts and at the unload.
* A choice that answers an open plug-in keeps that plug-in's listeners, once.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.runtime import domain_data
from custom_components.spotnav.vehicles.identification import (
    ASK_AFTER_S,
    LISTEN_FOR_S,
    METHOD_ANSWERED,
    METHOD_ASSUMED,
    METHOD_PLUG_SENSOR,
    REEVALUATE_S,
    UNPLUG_DEBOUNCE_S,
)

from .test_identification_restart_states import _restart
from .test_vehicle_identification import World

pytestmark = pytest.mark.usefixtures("offline_relay")


@pytest.fixture
async def world(hass: HomeAssistant, freezer: Any) -> World:
    return World(hass, freezer)


def history(world: World) -> list[dict[str, Any]]:
    return world.identifier.diagnostics()["history"]


def looks(identifier: Any) -> list[None]:
    """Every time `identifier` looks at its plug-in again (`_evaluate`), from now on: once per listener that fires."""
    seen: list[None] = []
    evaluate = identifier._evaluate  # noqa: SLF001

    def counted() -> None:
        seen.append(None)
        evaluate()

    identifier._evaluate = counted  # noqa: SLF001
    return seen


async def chosen_by_hand_after_a_restart(world: World) -> None:
    """The Kia is identified by its plug sensor, and Home Assistant restarts with it plugged in: the decision is
    kept and nothing is being identified. Then a person chooses the Tesla, whose plug sensor says it is plugged in."""
    await world.start()
    await world.plug_in()
    world.car_says("Kia", "plug", "on")
    await world.later(30)
    assert world.settings.target.vehicle_id == world.cars["Kia"]
    await world.later(3600)
    await _restart(world)
    assert world.identifier.diagnostics()["state"] is None, "nothing is being identified after the restart"
    world.car_says("Kia", "plug", "off")
    world.car_says("Tesla", "plug", "on")
    await world.later(120)
    assert await world.identifier.async_answer(world.cars["Tesla"])
    await world.hass.async_block_till_done()
    assert world.settings.target.vehicle_id == world.cars["Tesla"]
    assert world.identifier.method == METHOD_ANSWERED


async def cable_moved_to_the_kia(world: World) -> None:
    """The plug goes from the Tesla to the Kia in 100 s, under the debounce: the Kia says so at once, the Tesla has
    not reported yet, so the chosen Tesla holds for now."""
    await world.unplug()
    await world.later(34)
    world.car_says("Kia", "plug", "on")
    await world.later(66)
    world.connected = True
    await world.observe()
    assert world.settings.target.vehicle_id == world.cars["Tesla"], "another car's plug sensor is no word against a person"
    assert world.identifier.method == METHOD_ANSWERED


# --------------------------------------------------------------------------------- the recheck runs


async def test_a_car_chosen_by_hand_with_nothing_identified_is_corrected_by_its_own_report_after_a_short_unplug(
    world: World,
) -> None:
    await chosen_by_hand_after_a_restart(world)
    await world.later(5400)
    await cable_moved_to_the_kia(world)
    replugged = dt_util.utcnow()
    await world.later(318)
    world.car_says("Tesla", "plug", "off")
    await world.hass.async_block_till_done()
    assert world.settings.target.vehicle_id == world.cars["Kia"], "the Tesla said it left, and is still planned for"
    assert world.identifier.method == METHOD_PLUG_SENSOR
    entry = history(world)[-1]
    assert entry["trigger"] == "replug" and entry["vehicle_id"] == world.cars["Kia"]
    assert entry["plugged_in_at"] == replugged.isoformat(), "the Kia's plug-in is the replug"


@pytest.mark.parametrize(
    ("after_s", "corrected"),
    [(LISTEN_FOR_S - 1, True), (LISTEN_FOR_S + 1, False)],
    ids=["a-second-before-the-end", "a-second-after-the-end"],
)
async def test_the_recheck_of_a_car_chosen_by_hand_ends_half_an_hour_after_the_replug(
    world: World, after_s: float, corrected: bool
) -> None:
    await chosen_by_hand_after_a_restart(world)
    await cable_moved_to_the_kia(world)
    await world.later(after_s)
    world.car_says("Tesla", "plug", "off")
    await world.hass.async_block_till_done()
    await world.later(REEVALUATE_S)
    if corrected:
        assert world.settings.target.vehicle_id == world.cars["Kia"]
        assert world.identifier.method == METHOD_PLUG_SENSOR
    else:
        assert world.settings.target.vehicle_id == world.cars["Tesla"], "a report after the recheck time changes nothing"
        assert world.identifier.method == METHOD_ANSWERED
        assert [entry["trigger"] for entry in history(world)] == ["plug_in", "correction"], "no car identified anew"


async def test_a_car_chosen_by_hand_that_came_after_the_question_is_listened_to_by_its_own_session_only(
    world: World,
) -> None:
    """The Volvo is added to the charger's cars while the question about the Kia and the Tesla is out, and a person
    chooses it: the question's plug-in is closed with its listeners, and the choice's own session listens, once."""
    await world.start(cars=3)
    store = domain_data(world.hass).auto_store
    kia, tesla, volvo = (world.cars[name] for name in ("Kia", "Tesla", "Volvo"))
    await store.async_update(world.entry.entry_id, mutate=lambda s: replace(s, vehicle_ids=(kia, tesla)))
    await world.plug_in()
    await world.later(ASK_AFTER_S + 5)
    assert world.identifier.dashboard()["state"] == "asking"
    world.car_says("Volvo", "plug", "on")
    await store.async_update(world.entry.entry_id, mutate=lambda s: replace(s, vehicle_ids=(kia, tesla, volvo)))
    assert await world.identifier.async_answer(volvo)
    await world.hass.async_block_till_done()
    assert world.settings.target.vehicle_id == volvo and world.identifier.method == METHOD_ANSWERED
    seen = looks(world.identifier)
    world.car_says("Kia", "location", "not_home")
    await world.hass.async_block_till_done()
    assert len(seen) == 1, "the choice's session hears a car, and the closed plug-in's listeners are gone"
    await world.later(3600)
    await world.unplug()
    await world.later(100)
    world.connected = True
    await world.observe()
    assert world.settings.target.vehicle_id == volvo
    await world.later(318)
    world.car_says("Volvo", "plug", "off")
    await world.hass.async_block_till_done()
    assert history(world)[-1]["trigger"] == "replug", "the Volvo said it left: the car here is identified anew"
    assert world.identifier.method == METHOD_ASSUMED
    assert world.identifier.dashboard()["state"] == "asking", "three minutes after the replug: asked about at once"


async def test_a_choice_that_answers_an_open_plug_in_keeps_its_listeners_once_and_is_rechecked(world: World) -> None:
    await world.start()
    await world.plug_in()
    await world.later(ASK_AFTER_S + 5)
    assert world.identifier.dashboard()["state"] == "asking"
    assert await world.identifier.async_answer(world.cars["Tesla"])
    await world.hass.async_block_till_done()
    assert world.settings.target.vehicle_id == world.cars["Tesla"]
    seen = looks(world.identifier)
    world.car_says("Tesla", "plug", "on")
    await world.hass.async_block_till_done()
    assert len(seen) == 1, "the plug-in's own listeners, and no second set"
    await world.later(3600)
    await cable_moved_to_the_kia(world)
    await world.later(318)
    world.car_says("Tesla", "plug", "off")
    await world.hass.async_block_till_done()
    assert world.settings.target.vehicle_id == world.cars["Kia"]
    assert world.identifier.method == METHOD_PLUG_SENSOR


# --------------------------------------------------------------------------------- the listeners go


async def test_the_listeners_of_a_car_chosen_by_hand_go_at_the_unplug_that_lasts(world: World) -> None:
    await chosen_by_hand_after_a_restart(world)
    seen = looks(world.identifier)
    world.car_says("Kia", "location", "not_home")
    await world.hass.async_block_till_done()
    assert len(seen) == 1, "a car's report is heard while the chosen car is plugged in"
    await world.later(REEVALUATE_S)
    assert len(seen) == 2, "and the plug-in is looked at again each minute"
    await world.unplug()
    await world.later(UNPLUG_DEBOUNCE_S + 1)
    assert world.identifier.diagnostics()["state"] is None, "the plug-in is over"
    seen.clear()
    world.car_says("Tesla", "plug", "off")
    world.car_says("Kia", "location", "home")
    await world.later(REEVALUATE_S)
    await world.later(REEVALUATE_S)
    assert seen == [], "nothing listens for an empty charger"
    assert world.settings.target.vehicle_id == world.cars["Tesla"]


async def test_the_listeners_of_a_car_chosen_by_hand_go_at_the_unload(world: World, hass: HomeAssistant) -> None:
    await chosen_by_hand_after_a_restart(world)
    identifier = world.identifier
    seen = looks(identifier)
    world.car_says("Kia", "location", "not_home")
    await hass.async_block_till_done()
    assert len(seen) == 1
    assert await hass.config_entries.async_unload(world.entry.entry_id)
    await hass.async_block_till_done()
    seen.clear()
    world.car_says("Tesla", "plug", "off")
    world.car_says("Kia", "location", "home")
    await world.later(REEVALUATE_S)
    await world.later(REEVALUATE_S)
    assert seen == [], "an unloaded charger's identification hears nothing"
