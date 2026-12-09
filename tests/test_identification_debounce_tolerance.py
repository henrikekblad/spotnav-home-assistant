"""The unplug debounce on a charger that reports once a minute (`vehicles/identification.py`).

Seen on a zappi: the plug was out for about three minutes, and the charger's reports put the unplug and the plug-in
119.997 s apart, on its one-minute grid. That is 3 ms short of `UNPLUG_DEBOUNCE_S`, so it was taken for a reseated
cable and the car that was decided stayed. A plug-in within `UNPLUG_DEBOUNCE_TOLERANCE_S` of the debounce's end now
counts as past it. The debounce itself does not follow the charger's report interval: that would lengthen it, and
hide more real unplugs.
"""

from __future__ import annotations

from typing import Any

import pytest

from custom_components.spotnav.debug_day import REPLUG_S, REPLUG_TOLERANCE_S
from custom_components.spotnav.vehicles.identification import (
    ASK_AFTER_S,
    METHOD_ASSUMED,
    METHOD_PLUG_SENSOR,
    unplug_outlasted_debounce,
    UNPLUG_DEBOUNCE_S,
    UNPLUG_DEBOUNCE_TOLERANCE_S,
)

from .test_vehicle_identification import World, world

__all__ = ["world"]

pytestmark = pytest.mark.usefixtures("offline_relay")

#: What the zappi's reports made of an unplug of about three minutes.
SEEN_S = 119.997


def history(world: World) -> list[dict[str, Any]]:
    return world.identifier.diagnostics()["history"]


@pytest.mark.parametrize(
    ("unplugged_for_s", "outlasted"),
    [
        (0.0, False),
        (15.0, False),  # a reseated cable
        (95.0, False),
        (UNPLUG_DEBOUNCE_S - UNPLUG_DEBOUNCE_TOLERANCE_S - 0.001, False),
        (UNPLUG_DEBOUNCE_S - UNPLUG_DEBOUNCE_TOLERANCE_S, True),
        (SEEN_S, True),  # two reports of a charger that reports once a minute
        (UNPLUG_DEBOUNCE_S, True),
        (UNPLUG_DEBOUNCE_S + 60.0, True),
    ],
)
def test_a_plug_in_a_moment_before_the_debounces_end_counts_as_past_it(unplugged_for_s: float, outlasted: bool) -> None:
    assert unplug_outlasted_debounce(unplugged_for_s) is outlasted


def test_the_tolerance_is_a_few_seconds_and_the_debounce_is_not_lengthened() -> None:
    assert UNPLUG_DEBOUNCE_S == 120.0, "not tied to the charger's report interval"
    assert 0 < UNPLUG_DEBOUNCE_TOLERANCE_S <= 10.0


def test_the_debug_days_replug_window_has_the_same_tolerance() -> None:
    assert (REPLUG_S, REPLUG_TOLERANCE_S) == (UNPLUG_DEBOUNCE_S, UNPLUG_DEBOUNCE_TOLERANCE_S)


async def test_an_unplug_two_reports_long_on_a_one_minute_grid_ends_the_plug_in(world: World) -> None:
    """The case as seen: the car decided before stays only for a shorter unplug; this one is a new plug-in, identified
    afresh, though no car has reported anything since the unplug."""
    await world.start()
    await world.plug_in()
    world.car_says("Tesla", "plug", "on")
    await world.later(5)
    assert world.identifier.method == METHOD_PLUG_SENSOR
    await world.later(600)
    await world.unplug()
    await world.later(SEEN_S)
    await world.plug_in()
    first, second = history(world)
    assert first["vehicle_id"] == world.cars["Tesla"] and first["method"] == "plug_sensor"
    assert second["trigger"] == "plug_in", "a plug-in of its own, not the one before it looked at again"
    assert second["plugged_in_at"] != first["plugged_in_at"]
    assert world.identifier.method == METHOD_ASSUMED, "nothing is decided for the new plug-in yet"
    assert world.identifier.dashboard()["state"] == "waiting"
    world.car_says("Tesla", "plug", "off")
    world.car_says("Kia", "plug", "on")
    await world.later(5)
    assert world.settings.target.vehicle_id == world.cars["Kia"], "the car that came is identified by its own sensor"


async def test_an_open_question_is_cleared_by_such_an_unplug_as_by_the_debounces_end(world: World) -> None:
    await world.start()
    await world.plug_in()
    await world.later(ASK_AFTER_S + 5)
    tag = world.sent()[0]["data"]["tag"]
    await world.unplug()
    await world.later(SEEN_S)
    await world.plug_in()
    assert {"message": "clear_notification", "data": {"tag": tag}} in world.sent()
    first, second = history(world)
    assert first["method"] == "assumed" and first["assumed"] == "unplugged"
    assert second["trigger"] == "plug_in"
    await world.later(UNPLUG_DEBOUNCE_S)
    assert len(history(world)) == 2, "the debounce's own timer was cancelled: nothing ends the new plug-in"
    assert world.identifier.dashboard() is not None


async def test_a_shorter_unplug_is_still_the_same_plug_in(world: World) -> None:
    await world.start()
    await world.plug_in()
    world.car_says("Tesla", "plug", "on")
    await world.later(5)
    await world.later(600)
    await world.unplug()
    await world.later(UNPLUG_DEBOUNCE_S - UNPLUG_DEBOUNCE_TOLERANCE_S - 1)
    await world.plug_in()
    [entry] = history(world)
    assert entry["vehicle_id"] == world.cars["Tesla"]
    assert world.identifier.method == METHOD_PLUG_SENSOR, "what was decided holds"
    assert world.settings.target.vehicle_id == world.cars["Tesla"]
