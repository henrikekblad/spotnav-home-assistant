"""The sauna's longest run counts the time it cannot be read (`spa/control.py`): a sauna SpotNav started that reads
on before and after a time away was on meanwhile, so a poor link is no way past the cap, and past it the sauna is
turned off at the first look that reads it. Every write goes to a fake service; nothing reaches a device."""

from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant

from .pool_spa_fakes import H, MIN, NOW, S, looks, make_control
from .test_spa_control import SAUNA, _bastu, _sauna

HEAT = ("climate.set_hvac_mode", SAUNA, "heat")
OFF = ("climate.set_hvac_mode", SAUNA, "off")


async def test_a_sauna_past_its_longest_run_while_away_is_turned_off_when_it_reads_again(hass: HomeAssistant) -> None:
    """On for 80 of its 90 minutes, then not readable for an hour while it heats on."""
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=80.0, session=NOW + 9 * H, max_on=90 * MIN)
    at = await looks(control, NOW, NOW + 80 * MIN) + 30 * S
    devices.set(SAUNA, "unavailable")
    at = await looks(control, at, at + H) + 30 * S
    assert devices.writes() == [HEAT]
    devices.set(SAUNA, "heat")
    await control.async_look(at)
    assert devices.writes() == [HEAT, OFF] and control.sauna.part.reason == "max_on"
    # Not started again for the same session.
    await looks(control, at + 30 * S, at + 30 * MIN)
    assert devices.writes() == [HEAT, OFF]


async def test_short_times_away_add_up_to_the_longest_run(hass: HomeAssistant) -> None:
    """A poor link: not readable for 10 of every 20 minutes. SpotNav's own cap is three hours."""
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=80.0, session=NOW + 12 * H, max_on=3 * H)
    await looks(control, NOW, NOW + MIN)
    assert devices.writes() == [HEAT]
    at = NOW + MIN
    while OFF not in devices.writes() and at < NOW + 12 * H:
        at += 30 * S
        away = (at - NOW) % (20 * MIN) >= 10 * MIN
        if away != (devices.state(SAUNA) == "unavailable"):
            devices.set(SAUNA, "unavailable" if away else "heat")
        await control.async_look(at)
    assert 3 * H <= at - NOW <= 3 * H + 11 * MIN, f"on for {at - NOW}"


@pytest.mark.parametrize("back", ["off", "fan_only"])
async def test_a_sauna_that_reads_off_or_another_mode_after_the_time_away_was_not_on(hass: HomeAssistant, back: str) -> None:
    """Its own timer ended the run while it could not be read: nothing is written and the time away is not counted."""
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=80.0, session=NOW + 9 * H, max_on=90 * MIN)
    at = await looks(control, NOW, NOW + 30 * MIN) + 30 * S
    devices.set(SAUNA, "unavailable")
    at = await looks(control, at, at + 2 * H) + 30 * S
    devices.set(SAUNA, back)
    await looks(control, at, at + 5 * MIN)
    assert devices.writes() == [HEAT] and control.sauna.last_on_look is None


async def test_a_sauna_the_person_started_is_never_turned_off_for_the_time_away(hass: HomeAssistant) -> None:
    devices = _bastu(hass, "heat")
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("idle", current=80.0, max_on=90 * MIN)
    at = await looks(control, NOW, NOW + 30 * MIN) + 30 * S
    devices.set(SAUNA, "unavailable")
    at = await looks(control, at, at + 3 * H) + 30 * S
    devices.set(SAUNA, "heat")
    await looks(control, at, at + 30 * MIN)
    assert devices.writes() == [] and devices.state(SAUNA) == "heat"


async def test_a_lock_that_closes_while_away_turns_the_sauna_off_when_it_reads_again(hass: HomeAssistant) -> None:
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=60.0, session=NOW + 5 * H, max_on=3 * H, locked=False)
    at = await looks(control, NOW, NOW + 10 * MIN) + 30 * S
    devices.set(SAUNA, "unavailable")
    shadow.sauna.set("hold", current=60.0, session=NOW + 5 * H, max_on=3 * H, locked=True)
    at = await looks(control, at, at + 20 * MIN) + 30 * S
    devices.set(SAUNA, "heat")
    await control.async_look(at)
    assert devices.writes() == [HEAT, OFF]
