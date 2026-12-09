"""Which car is plugged in after an unplug the charger never reported (issue #14, `tests/test_missed_unplug.py`).

The made-up unplug and the plug-in after it reach the identification as any others do, a moment apart, so its rule
for a short unplug looks whether another car is here now (`VehicleIdentifier._recheck`). The plug had been moved some
time before the charger's report gave it away, so the rule looks at what the cars reported from the earliest the
unplug can have been (`ChargingController.missed_unplug_not_before`), not from when it was told.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from custom_components.spotnav.vehicles.identification import METHOD_ANSWERED, METHOD_PLUG_SENSOR

from .test_missed_unplug import MADE_UP, T_SWAP, Zappi, zappi

__all__ = ["zappi"]

pytestmark = pytest.mark.usefixtures("offline_relay")


# --------------------------------------------------------------------------------- the swap as it was seen


async def test_the_swap_of_the_issue_is_an_unplug_and_a_plug_in_and_the_second_car_is_identified(zappi: Zappi) -> None:
    """The table of the issue, on the charger's one-minute grid."""
    await zappi.start()
    assert zappi.car == zappi.cars["First"] and zappi.identifier.method == METHOD_PLUG_SENSOR
    zappi.freezer.move_to(T_SWAP - timedelta(seconds=120))
    await zappi.report("9.91")
    await zappi.later(60)
    await zappi.report("9.91")  # 08:38:51, the last report before the swap
    before = len(zappi.connections())

    await zappi.later(29)
    zappi.car_says("First", "off")  # 08:39:20
    await zappi.later(31)
    await zappi.report("0")  # 08:39:51: the register falls, the plug status still reads EV Connected
    assert zappi.car == zappi.cars["First"], "not before the report has settled"
    await zappi.settle()
    assert zappi.connections()[before:] == MADE_UP
    assert zappi.car == zappi.cars["Second"], "the first car said it was unplugged, so the other one is here"
    await zappi.later(3)
    zappi.car_says("Second", "on")  # 08:39:59
    await zappi.later(5)
    assert zappi.car == zappi.cars["Second"] and zappi.identifier.method == METHOD_PLUG_SENSOR
    first, second = zappi.history()
    assert first["vehicle_id"] == zappi.cars["First"]
    assert second["trigger"] == "replug" and second["vehicle_id"] == zappi.cars["Second"]
    assert second["plugged_in_at"] == zappi.controller.plugged_in_at.isoformat()


async def test_the_swap_after_a_restart_where_nothing_was_being_identified_begins_identification(
    zappi: Zappi,
) -> None:
    """As on the morning it was seen: Home Assistant had restarted with the first car plugged in, so its decision was
    remembered and nothing listened any more."""
    await zappi.start()
    zappi.freezer.move_to(T_SWAP - timedelta(minutes=11))
    assert await zappi.hass.config_entries.async_reload(zappi.entry.entry_id)
    await zappi.hass.async_block_till_done()
    assert zappi.identifier.dashboard()["since"] is None, "decided before the restart: nothing is identified again"
    assert zappi.controller.plugged_in_since is None, "the plug-in was not seen by this controller"
    zappi.freezer.move_to(T_SWAP - timedelta(seconds=60))
    await zappi.report("9.91")
    await zappi.later(29)
    zappi.car_says("First", "off")
    await zappi.later(31)
    await zappi.report("0")
    await zappi.later(8)
    zappi.car_says("Second", "on")
    await zappi.later(5)
    assert zappi.connections()[-2:] == MADE_UP
    assert zappi.car == zappi.cars["Second"] and zappi.identifier.method == METHOD_PLUG_SENSOR
    assert zappi.history()[-1]["trigger"] == "plug_in", "a plug-in of its own"


# --------------------------------------------------------------------------------- the identification after it


async def test_a_persons_answer_does_not_keep_the_car_that_said_it_left_before_the_unplug_was_told(
    zappi: Zappi,
) -> None:
    """The first car's "unplugged" comes before the charger's next report, so before the unplug is told: it still
    counts, since the unplug can have been any time after the charger's report before."""
    await zappi.start(identify="ask")
    assert await zappi.identifier.async_answer(zappi.cars["First"])
    await zappi.hass.async_block_till_done()
    assert zappi.identifier.method == METHOD_ANSWERED
    zappi.freezer.move_to(T_SWAP - timedelta(seconds=60))
    await zappi.report("9.91")
    await zappi.later(29)
    zappi.car_says("First", "off")
    await zappi.later(31)
    await zappi.report("0")
    await zappi.settle()
    assert zappi.connections()[-2:] == MADE_UP
    entries = zappi.history()
    assert entries[-1]["trigger"] == "replug", "identified anew: what was answered was for the car that left"
    assert zappi.identifier.dashboard()["state"] == "asking"


async def test_the_same_car_plugged_in_again_within_the_minute_stays_the_car(zappi: Zappi) -> None:
    """The register also falls when the same car is plugged in again: no car reports anything, so what was decided
    holds, as after any short unplug."""
    await zappi.start()
    await zappi.later(3600)
    await zappi.charged()
    await zappi.report("0")
    await zappi.settle()
    assert zappi.connections()[-2:] == MADE_UP
    await zappi.later(300)
    [entry] = zappi.history()
    assert entry["vehicle_id"] == zappi.cars["First"]
    assert zappi.car == zappi.cars["First"] and zappi.identifier.method == METHOD_PLUG_SENSOR


async def test_a_car_that_reported_long_before_the_fall_does_not_count_as_since_the_unplug(zappi: Zappi) -> None:
    """The second car's sensor went on an hour before (plugged in elsewhere): the unplug is taken to be no earlier
    than the charger's report before the fall."""
    await zappi.start()
    await zappi.later(3600)
    zappi.car_says("Second", "on")
    await zappi.later(3600)
    await zappi.charged()
    await zappi.report("0")
    await zappi.settle()
    assert zappi.connections()[-2:] == MADE_UP
    await zappi.later(300)
    assert len(zappi.history()) == 1 and zappi.car == zappi.cars["First"]
