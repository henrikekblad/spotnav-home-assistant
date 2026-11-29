"""What the heat control cannot verify (`HeatControl.safety_cases`), for the safety notices: contact A or B still closed
past its time after its openings failed or while it does not read, and a contact SpotNav held closed and let go (another
device under its entity id). Never for one opening that was lost. Every write goes to a fake service; nothing reaches
a device."""

from __future__ import annotations

import json
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.heat.control import LEFT_TOLD_FOR, OPEN_TRIES, READ_BACK, RETRY_OPEN, HeatControl
from custom_components.spotnav.heat.relay_control import MAX_RUN
from custom_components.spotnav.notifications.safety import CASE_RELAY_LEFT, CASE_RELAY_LOWERED, CASE_RELAY_RAISED

from .test_heat_entity_rename import A, B, H, MIN, RELAY, S, SG, Site, _held, _pass, _register, _site

pytestmark = [pytest.mark.usefixtures("offline_relay"), pytest.mark.parametrize("expected_lingering_timers", [True])]


def _codes(site: Site) -> list[str]:
    return [case.code for case in site.heat.safety_cases(site.at)]


def _opens(site: Site, entity_id: str) -> int:
    return site.written(entity_id).count("off")


async def test_a_relay_that_does_not_open_is_told_only_after_its_openings_failed(
    hass: HomeAssistant, freezer: Any, expected_lingering_timers: bool
) -> None:
    site = await _site(hass, freezer, RELAY)
    _pass(site, A)
    await site.hold("lower", _held(site, A))
    assert _codes(site) == []
    # The lowering ends; the relay drops the opening.
    site.devices.ignore.add(A)
    site.until = site.at
    while _opens(site, A) == 0:
        await site.go(30 * S)
    await site.go(READ_BACK + MIN)
    assert _opens(site, A) == 1 and site.heat.held and _codes(site) == [], "one opening not seen is no case"
    while _opens(site, A) < OPEN_TRIES:
        assert _codes(site) == []
        await site.go(30 * S)
    await site.go(READ_BACK + MIN)
    (case,) = site.heat.safety_cases(site.at)
    assert case.code == CASE_RELAY_LOWERED and case.name == "sg a" and case.key == A
    await site.go(H)
    assert _codes(site) == [CASE_RELAY_LOWERED], "while it stays closed"
    # It takes the next opening: over.
    site.devices.ignore.discard(A)
    await site.go(RETRY_OPEN + MIN)
    assert site.devices.state(A) == "off" and not site.heat.held and _codes(site) == []


async def test_a_raise_contact_that_does_not_open_is_told_as_a_raise(
    hass: HomeAssistant, freezer: Any, expected_lingering_timers: bool
) -> None:
    site = await _site(hass, freezer, SG)
    _pass(site, A)
    await site.hold("preheat", _held(site, B))
    site.devices.ignore.add(B)
    site.until = site.at
    while _opens(site, B) == 0:
        await site.go(30 * S)
    await site.go(READ_BACK + MIN)
    assert _opens(site, B) == 1 and site.heat.raised and _codes(site) == [], "one opening not seen is no case"
    for _ in range(200):
        if _codes(site):
            break
        await site.go(MIN)
    assert _opens(site, B) >= OPEN_TRIES
    (case,) = site.heat.safety_cases(site.at)
    assert case.code == CASE_RELAY_RAISED and case.key == B
    site.devices.ignore.discard(B)
    await site.go(2 * H)
    assert site.devices.state(B) == "off" and _codes(site) == []


async def test_a_relay_held_closed_that_does_not_read_is_told_once_it_is_past_its_longest_run(
    hass: HomeAssistant, freezer: Any, expected_lingering_timers: bool
) -> None:
    site = await _site(hass, freezer, RELAY)
    _pass(site, A)
    await site.hold("lower", _held(site, A))
    since = site.heat.held_since
    assert since is not None
    site.devices.set(A, "unavailable")
    while site.at < since + MAX_RUN:
        await site.go(10 * MIN)
        if site.at < since + MAX_RUN:
            assert _codes(site) == [], "within its longest run it is not past its time"
    await site.go(RETRY_OPEN + MIN)
    assert site.devices.calls == [] and _codes(site) == [CASE_RELAY_LOWERED]
    # It reads again, closed: opened at that look.
    site.devices.set(A, "on")
    await site.go(2 * MIN)
    assert site.devices.state(A) == "off" and _codes(site) == []


async def test_another_device_under_the_relay_s_id_is_told_for_a_day_and_kept_over_a_restart(
    hass: HomeAssistant, freezer: Any, expected_lingering_timers: bool
) -> None:
    site = await _site(hass, freezer, RELAY)
    _pass(site, A)
    await site.hold("lower", _held(site, A))
    # The relay's entity is deleted and another device gets its id.
    site.remove(A)
    _register(hass, A, "another")
    site.devices.add(A, "on")
    site.until = site.at
    await site.go(5 * MIN)
    control = site.heat
    assert site.written(A) == [] and not control.held
    (case,) = control.safety_cases(site.at)
    assert case.code == CASE_RELAY_LEFT and case.name == "sg a" and case.key != A, "named by the id it was known by"
    # Kept; a fresh control reads it, and 3.0.0b10 reads past the key.
    kept = json.loads(json.dumps(control._data()))  # noqa: SLF001
    assert list(kept["left"].values()) == [{"at": kept["left"][next(iter(kept["left"]))]["at"], "name": A}]
    fresh = HeatControl(hass, control.shadow)
    fresh._restore(kept)  # noqa: SLF001
    assert [case.code for case in fresh.safety_cases(site.at)] == [CASE_RELAY_LEFT]
    control.shadow.control = control
    await site.go(LEFT_TOLD_FOR - H)
    assert _codes(site) == [CASE_RELAY_LEFT]
    await site.go(H + 10 * MIN)
    assert _codes(site) == [] and site.heat.left == {}, "after a day SpotNav knows nothing more of it"
