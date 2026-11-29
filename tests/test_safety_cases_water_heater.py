"""What the water heater's rules cannot verify (`WaterHeaterControl.safety_cases`), for the safety notices: full heat
not seen for two days (legionella), the switch left off past the longest off stretch after its ons were not seen or
while it does not read, and an old switch that stays off after its owed ons. Never for one on that was lost. Every
write goes to a fake switch; nothing reaches a device."""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.heat.water_heater import MAX_OFF
from custom_components.spotnav.heat.water_heater_control import RETRY_ON, WaterHeaterControl
from custom_components.spotnav.notifications.safety import CASE_LEGIONELLA, CASE_WATER_HEATER_OFF

from .test_heat_water_heater_control import H, HEATER, MIN
from .test_heat_water_heater_left_off import Run, _restarted, _start
from .test_heat_water_heater_moved import NEW, _choose, _held_off

pytestmark = pytest.mark.usefixtures("offline_relay")


def _codes(heater: WaterHeaterControl, run: Run | None = None) -> list[str]:
    return [case.code for case in heater.safety_cases(heater.rules.kept.last_full if run is None else run.at)]  # type: ignore[arg-type]


async def _off(hass: HomeAssistant, freezer: Any) -> Run:
    """Held off by SpotNav and read back."""
    _site_entry, run = await _start(hass, freezer)
    await run.until_written()
    await run.go(2 * MIN)
    assert run.plug.real == "off" and run.heater.held_off
    return run


async def test_an_on_lost_once_at_the_longest_off_stretch_is_never_told(hass: HomeAssistant, freezer: Any) -> None:
    run = await _off(hass, freezer)
    plug = run.plug
    # Every window is gone: only the longest off stretch turns it on.
    run.heater.rules.kept.windows = []
    while plug.calls.count("on") == 0 and run.at < run.heater.off_lapse.since + 9 * H:  # type: ignore[union-attr]
        plug.lost = run.at >= run.heater.off_lapse.since + MAX_OFF - 10 * MIN  # type: ignore[union-attr]
        await run.go(30 * (MIN / 60))
        assert _codes(run.heater, run) == []
    # The first on was lost; its retry takes.
    plug.lost = False
    for _ in range(40):
        await run.go(30 * (MIN / 60))
        assert _codes(run.heater, run) == [], "one lost answer is no case"
    assert plug.real == "on" and not run.heater.held_off and run.heater.off_lapse is None


async def test_a_switch_off_past_the_longest_off_stretch_is_told_after_its_ons_failed_and_cleared_when_it_is_on(
    hass: HomeAssistant, freezer: Any
) -> None:
    run = await _off(hass, freezer)
    plug, heater = run.plug, run.heater
    since = heater.off_lapse.since  # type: ignore[union-attr]
    plug.lost = True
    while run.at < since + MAX_OFF - MIN:
        await run.go(MIN)
        assert _codes(heater, run) == [], "not before the longest off stretch, however many ons were lost"
    await run.go(RETRY_ON + 4 * MIN)
    assert plug.calls.count("on") >= 2
    (case,) = heater.safety_cases(run.at)
    assert case.code == CASE_WATER_HEATER_OFF and case.name == "varmvatten" and case.key == HEATER
    await run.go(H)
    assert _codes(heater, run) == [CASE_WATER_HEATER_OFF], "while it lasts"
    # What is kept says since when; an earlier release reads past it.
    kept = json.loads(json.dumps(heater.stored()))
    assert kept["held_off_since"] == since.isoformat() and kept["held_off"] is True
    plug.lost = False
    await run.go(RETRY_ON + 2 * MIN)
    assert plug.real == "on" and _codes(heater, run) == []
    assert heater.stored()["held_off_since"] is None


async def test_a_switch_held_off_that_does_not_read_past_the_longest_off_stretch_is_told(hass: HomeAssistant, freezer: Any) -> None:
    run = await _off(hass, freezer)
    heater = run.heater
    since = heater.off_lapse.since  # type: ignore[union-attr]
    await run.go(H)
    hass.states.async_set(HEATER, "unavailable")
    while run.at < since + MAX_OFF - 5 * MIN:
        await run.go(5 * MIN)
        assert _codes(heater, run) == []
    await run.go(RETRY_ON + MIN)
    assert _codes(heater, run) == [CASE_WATER_HEATER_OFF]
    # Back and turned on at its first readable look; a planned off after that is a new off stretch.
    run.plug.report()
    await run.go(3 * MIN)
    assert run.plug.calls[:2] == ["off", "on"] and _codes(heater, run) == []
    assert heater.off_lapse is None or heater.off_lapse.since > since + MAX_OFF


async def test_a_record_of_3_0_0b10_counts_the_off_from_the_start(hass: HomeAssistant, freezer: Any) -> None:
    run = await _off(hass, freezer)
    kept = json.loads(json.dumps(run.heater.stored()))
    kept.pop("held_off_since")
    freezer.move_to(run.at + 9 * H)
    run.at += 9 * H
    fresh = _restarted(run)
    fresh.restore(kept)
    assert fresh.held_off and fresh.off_lapse is not None and fresh.off_lapse.since == run.at
    assert _codes(fresh, run) == []


async def test_full_heat_not_seen_for_two_days_is_the_legionella_case_until_it_is_seen(hass: HomeAssistant, freezer: Any) -> None:
    _site_entry, run = await _start(hass, freezer)
    heater = run.heater
    assert _codes(heater, run) == []
    heater.rules.kept.stopped = True  # `Rules.gave_up`: no full heat for `GIVE_UP_AFTER` while control ran
    (case,) = heater.safety_cases(run.at)
    assert case.code == CASE_LEGIONELLA and case.name == "varmvatten"
    heater.rules.kept.stopped = False  # full heat seen (`Rules.observe`)
    assert _codes(heater, run) == []


async def test_an_old_switch_that_stays_off_after_its_owed_ons_is_told_once_it_has_been_off_that_long(
    hass: HomeAssistant, freezer: Any
) -> None:
    site, heater, devices, at = await _held_off(hass, freezer)
    devices.add(NEW, "off")
    devices.ignore.add(HEATER)
    _choose(hass, site, NEW)
    moment = at + MIN
    while moment < at + MAX_OFF:
        await heater.async_look(moment)
        assert heater.safety_cases(moment) == [], "its ons are still being tried"
        moment += 10 * MIN
    await heater.async_look(moment + 10 * MIN)
    await heater.async_look(moment + 12 * MIN)
    (case,) = heater.safety_cases(moment)
    assert case.code == CASE_WATER_HEATER_OFF and case.key == HEATER
    # It takes an on: over.
    devices.ignore.discard(HEATER)
    for minutes in range(15, 120, 10):
        await heater.async_look(moment + minutes * MIN)
    assert devices.state(HEATER) == "on" and heater.safety_cases(moment) == []
