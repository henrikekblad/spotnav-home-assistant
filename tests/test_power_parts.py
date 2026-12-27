"""A zappi's power sum stands in by its CTs while ha-myenergi has not made it (`execution/power_parts.py`).

The field case, 2026-12-15 to 17: after a restart the CT names read "None", ha-myenergi made no
`power_ct_internal_load`, and a night's charge was never counted, while the CTs kept reporting.
"""

from __future__ import annotations

from datetime import timedelta

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.spotnav.execution.power_parts import FORGET_AFTER, LEARN_SAMPLES, PowerParts
from custom_components.spotnav.execution.solar_execution import site_car_w

from .charger_shapes import POWER_W
from .test_charger_own_power_draw import _world
from .world import controller_of

TOTAL = "sensor.myenergi_power_ct_internal_load"


def _ct(hass: HomeAssistant, key: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id("sensor", "myenergi", f"ENTRY-ZAPPI1-{key}.power")
    assert entity_id is not None
    return entity_id


def _read(hass: HomeAssistant, total: str, ct1: str, ct2: str = "-1200") -> None:
    hass.states.async_set(TOTAL, total, POWER_W)
    hass.states.async_set(_ct(hass, "ct1"), ct1, POWER_W)
    hass.states.async_set(_ct(hass, "ct2"), ct2, POWER_W)


async def _learnt(hass: HomeAssistant) -> PowerParts:
    charger, _site = await _world(hass, mode="Fast", power_w="7300")
    parts = charger.power_parts
    assert isinstance(parts, PowerParts)
    assert parts.parts == sorted([_ct(hass, "ct1"), _ct(hass, "ct2")])
    for step in range(LEARN_SAMPLES):
        watts = str(7000 + 100 * step)
        _read(hass, watts, watts)
        assert parts.power_w(dt_util.utcnow(), 660.0) == float(watts)
    await hass.async_block_till_done()
    return parts


async def test_the_ct_that_adds_up_to_the_sum_is_learnt(hass: HomeAssistant) -> None:
    parts = await _learnt(hass)

    # The grid CT reads an export (nothing drawn), so only CT1 is the charger's.
    assert parts.learnt == [_ct(hass, "ct1")]


async def test_the_learnt_ct_stands_in_while_the_sum_is_missing(hass: HomeAssistant) -> None:
    parts = await _learnt(hass)
    hass.states.async_set(TOTAL, "unavailable", POWER_W)
    hass.states.async_set(_ct(hass, "ct1"), "6900", POWER_W)

    assert parts.power_w(dt_util.utcnow(), 660.0) == 6900.0
    assert parts.stood_in


async def test_cts_that_stopped_changing_are_not_counted(hass: HomeAssistant) -> None:
    parts = await _learnt(hass)
    hass.states.async_set(TOTAL, "unavailable", POWER_W)

    # Still reported, never changed for longer than a poll of the slowest cloud: a hub that lost its link.
    assert parts.power_w(dt_util.utcnow() + timedelta(seconds=700), 3600.0) is None


async def test_the_learnt_parts_survive_a_restart(hass: HomeAssistant) -> None:
    parts = await _learnt(hass)
    again = PowerParts(hass, TOTAL, parts.parts)

    assert again.learnt == [_ct(hass, "ct1")]


async def test_parts_that_no_longer_add_up_are_forgotten(hass: HomeAssistant) -> None:
    parts = await _learnt(hass)
    for step in range(FORGET_AFTER):
        _read(hass, str(7000 + 10 * step), "3000")
        parts.power_w(dt_util.utcnow(), 660.0)
    await hass.async_block_till_done()

    assert parts.learnt is None
    assert PowerParts(hass, TOTAL, parts.parts).learnt is None


async def test_nothing_stands_in_before_anything_is_learnt(hass: HomeAssistant) -> None:
    charger, _site = await _world(hass, mode="Fast", power_w="7300")
    hass.states.async_set(TOTAL, "unavailable", POWER_W)

    assert charger.power_parts.power_w(dt_util.utcnow(), 660.0) is None


async def test_the_site_reads_the_zappi_through_its_parts(hass: HomeAssistant) -> None:
    await _learnt(hass)
    hass.states.async_set(TOTAL, "unavailable", POWER_W)
    hass.states.async_set(_ct(hass, "ct1"), "6900", POWER_W)

    assert site_car_w(hass, controller_of(hass, "hemma"), idle_unread_as_zero=True) == 6900.0
