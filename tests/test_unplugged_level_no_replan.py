"""A car that is away does not have a plan made for every level it reports.

Field report of 27 November (a Peblar and a Tesla on "Fill"): unplugged from 14:36 to 21:08, the car reported a level
two points lower every few minutes as it drove, and every report planned again and installed the plan (some 50
`plan_installed` and `rearm` in six hours, the core's event record full of them). The car's level moving while the
charger says it is unplugged no longer plans again; the plug-in plans from the latest level, as it always did.
"""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.runtime import charger_data

from .world import charger_and_car, controller_of

pytestmark = pytest.mark.usefixtures("offline_relay")


async def _counting(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> tuple[str, list[int], object]:
    charger, _ev6, soc = await charger_and_car(hass, soc_percent="80")
    preview = charger_data(hass, charger.entry_id).preview
    calls: list[int] = []
    real = preview.async_recalculate

    async def counted():
        calls.append(1)
        return await real()

    monkeypatch.setattr(preview, "async_recalculate", counted)
    return soc, calls, controller_of(hass, charger.entry_id)


async def test_a_level_that_moves_while_the_car_is_unplugged_does_not_plan_again(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    soc, calls, controller = await _counting(hass, monkeypatch)
    monkeypatch.setattr(type(controller), "known_connected", property(lambda self: False))
    for percent in ("76", "72", "68", "64"):
        hass.states.async_set(soc, percent, {"device_class": "battery", "unit_of_measurement": "%"})
        await hass.async_block_till_done()
    assert calls == [], "no plan for each level a car on the road reports"


async def test_a_level_that_moves_while_plugged_in_or_unknown_plans_again(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    soc, calls, controller = await _counting(hass, monkeypatch)
    assert controller.known_connected is not False
    hass.states.async_set(soc, "70", {"device_class": "battery", "unit_of_measurement": "%"})
    await hass.async_block_till_done()
    assert len(calls) == 1
    monkeypatch.setattr(type(controller), "known_connected", property(lambda self: True))
    hass.states.async_set(soc, "60", {"device_class": "battery", "unit_of_measurement": "%"})
    await hass.async_block_till_done()
    assert len(calls) == 2
