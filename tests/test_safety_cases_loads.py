"""What the spa, the sauna and the pool cannot verify (`DeadlinePart.unverified`, `PoolPart.unverified`), for the safety
notices: never after one lost answer, only once the hard rule's own tries have failed (`HoldPart.hard_failed`), and
over as soon as a reading says so. Every write goes to a fake service; nothing reaches a device."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant

import json

from custom_components.spotnav.loads.hold_part import HARD_TRIES, HOME_RETRY, HoldPart
from custom_components.spotnav.notifications.safety import CASE_POOL_NO_FLOW, CASE_SAUNA_ON, CASE_SPA_FROST

from .pool_spa_fakes import H, MIN, NOW, S, looks, make_control
from .test_pool_control import CIRC, PUMP, _devices, _pool
from .test_spa_control import SAUNA, SPA, _balboa, _bastu, _sauna, _spa

READY = ("climate.set_preset_mode", SPA, "ready")
OFF = ("climate.set_hvac_mode", SAUNA, "off")
PUMP_OFF = ("climate.set_hvac_mode", PUMP, "off")


def _codes(control: Any, now: datetime) -> list[str]:
    return [case.code for case in control.safety_cases(now) or ()]


# ----------------------------------------------------------------------------------------- the tries, pure


def test_a_hard_rule_s_write_has_failed_only_after_its_tries_were_judged(hass: HomeAssistant) -> None:
    part = HoldPart(hass, "spa", lambda: "Europe/Stockholm", lambda *_args, **_extra: None)
    assert part.hard_failed("heat", NOW) is None
    for n in range(HARD_TRIES):
        assert part.hard_failed("heat", NOW + n * S) is None, "fewer tries than the rule makes at once"
        assert part.hard_due("heat", "on", NOW + n * S)
        part.held("heat").wrote("on", NOW + n * S)
        assert part.hard_failed("heat", NOW + n * S) is None, "a try still awaited"
        part.held("heat").pending = None
    assert part.hard_failed("heat", NOW + 5 * S) == "on"
    assert not part.hard_due("heat", "on", NOW + MIN), "the next try waits"
    assert part.hard_failed("heat", NOW + 9 * MIN) == "on", "failed between two tries too"
    later = NOW + HOME_RETRY + 5 * S
    assert part.hard_due("heat", "on", later)
    part.held("heat").wrote("on", later)
    assert part.hard_failed("heat", later) == "on", "a later try in flight changes nothing"
    assert part.hard_failed("heat", later + 2 * HOME_RETRY) is None, "the rule stopped asking"
    part.observe("heat", "on", later + MIN, MIN)
    assert part.hard_failed("heat", later + MIN) is None, "it shows"


# ------------------------------------------------------------------------------------------------- the spa


async def test_the_spa_s_floor_is_told_only_once_its_heat_has_not_come_on_after_the_tries(hass: HomeAssistant) -> None:
    devices = _balboa(hass)
    control, shadow, _order = make_control(hass, _spa())
    shadow.spa.set("idle", current=9.5)
    await looks(control, NOW, NOW + MIN)
    assert devices.writes(SPA).count(READY) == 1 and _codes(control, NOW + MIN) == [], "the heat came on: nothing to tell"

    # The same water with a spa that does not take the write.
    devices.set(SPA, "off", preset_mode="rest")
    devices.ignore.add(SPA)
    control, shadow, _order = make_control(hass, _spa(), entry_id="site_b")
    shadow.spa.set("idle", current=9.5)
    before = len(devices.writes(SPA))
    await control.async_look(NOW)
    assert len(devices.writes(SPA)) == before + 1 and _codes(control, NOW) == [], "one write not shown yet is no case"
    at = await looks(control, NOW + 30 * S, NOW + 4 * MIN)
    assert _codes(control, at) == [], "not while the first tries are being read back"
    at = await looks(control, at + 30 * S, NOW + 12 * MIN)
    assert devices.writes(SPA).count(READY) >= 1 + HARD_TRIES
    (case,) = control.safety_cases(at)
    assert case.code == CASE_SPA_FROST and case.name == "spa"
    # It stands between two tries and while the spa cannot be read.
    devices.set(SPA, "unavailable")
    at = await looks(control, at + 30 * S, at + 45 * MIN)
    assert _codes(control, at) == [CASE_SPA_FROST]
    # The heat reads on: over.
    devices.set(SPA, "heat", preset_mode="ready")
    await control.async_look(at + 30 * S)
    assert _codes(control, at + 30 * S) == []


async def test_the_spa_s_floor_is_over_once_the_water_is_past_the_floor(hass: HomeAssistant) -> None:
    devices = _balboa(hass)
    devices.ignore.add(SPA)
    control, shadow, _order = make_control(hass, _spa())
    shadow.spa.set("idle", current=9.0)
    at = await looks(control, NOW, NOW + 12 * MIN)
    assert _codes(control, at) == [CASE_SPA_FROST]
    shadow.spa.set("idle", current=30.0)
    await control.async_look(at + 30 * S)
    assert _codes(control, at + 30 * S) == []


# ----------------------------------------------------------------------------------------------- the sauna


async def test_the_sauna_still_on_after_its_lock_is_told_only_after_the_tries(hass: HomeAssistant) -> None:
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=60.0, session=NOW + 5 * H, max_on=3 * H, locked=False)
    at = await looks(control, NOW, NOW + 10 * MIN)
    assert devices.state(SAUNA) == "heat"
    # The door opens; the sauna no longer takes a write.
    devices.ignore.add(SAUNA)
    shadow.sauna.set("hold", current=60.0, session=NOW + 5 * H, max_on=3 * H, locked=True)
    await control.async_look(at + 30 * S)
    assert devices.writes().count(OFF) == 1 and _codes(control, at) == [], "one off not shown yet is no case"
    at = await looks(control, at + MIN, at + 12 * MIN)
    assert devices.writes().count(OFF) >= HARD_TRIES
    (case,) = control.safety_cases(at)
    assert case.code == CASE_SAUNA_ON and case.name == "bastu"
    # Not readable: still told, the sauna may be on.
    devices.set(SAUNA, "unavailable")
    at = await looks(control, at + 30 * S, at + 45 * MIN)
    assert _codes(control, at) == [CASE_SAUNA_ON]
    # It reads off: over.
    devices.set(SAUNA, "off")
    await control.async_look(at + 30 * S)
    assert _codes(control, at + 30 * S) == []


async def test_a_sauna_that_takes_its_off_is_never_told(hass: HomeAssistant) -> None:
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=60.0, session=NOW + 5 * H, max_on=20 * MIN)
    moment = NOW
    while moment <= NOW + H:
        await control.async_look(moment)
        assert _codes(control, moment) == []
        moment += 30 * S
    assert devices.writes().count(OFF) == 1 and devices.state(SAUNA) == "off"


async def test_a_sauna_the_person_started_is_never_told(hass: HomeAssistant) -> None:
    devices = _bastu(hass, "heat")
    devices.ignore.add(SAUNA)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("idle", current=80.0, max_on=20 * MIN, locked=True)
    at = await looks(control, NOW, NOW + H)
    assert devices.writes() == [] and _codes(control, at) == []


# ------------------------------------------------------------------------------------------------ the pool


async def test_the_pool_s_heat_pump_without_circulation_is_told_only_after_the_tries(hass: HomeAssistant) -> None:
    devices = _devices(hass, mode="heat", circ="on")
    control, shadow, _order = make_control(hass, _pool(control_circulation=False))
    shadow.pool_action("heat")
    at = await looks(control, NOW, NOW + 2 * MIN)
    devices.ignore.add(PUMP)
    devices.set(CIRC, "off")
    await control.async_look(at + 30 * S)
    assert devices.writes() == [PUMP_OFF] and _codes(control, at) == [], "one off not shown yet is no case"
    at = await looks(control, at + MIN, at + 12 * MIN)
    assert devices.writes().count(PUMP_OFF) >= HARD_TRIES
    (case,) = control.safety_cases(at)
    assert case.code == CASE_POOL_NO_FLOW and case.name == "poolpump"
    devices.set(PUMP, "unavailable")
    at = await looks(control, at + 30 * S, at + 45 * MIN)
    assert _codes(control, at) == [CASE_POOL_NO_FLOW], "still told while the pump cannot be read"
    # The water moves again: the pump may run.
    devices.set(PUMP, "heat")
    devices.set(CIRC, "on")
    await control.async_look(at + 30 * S)
    assert _codes(control, at + 30 * S) == []


async def test_a_heat_pump_that_takes_the_interlock_s_off_is_never_told(hass: HomeAssistant) -> None:
    devices = _devices(hass, mode="heat", circ="on")
    control, shadow, _order = make_control(hass, _pool(control_circulation=False))
    shadow.pool_action("heat")
    at = await looks(control, NOW, NOW + 2 * MIN)
    devices.set(CIRC, "off")
    moment = at + 30 * S
    while moment <= at + 30 * MIN:
        await control.async_look(moment)
        assert _codes(control, moment) == []
        moment += 30 * S
    assert devices.writes() == [PUMP_OFF]


# ------------------------------------------------------------------ a device that does not answer, and a restart


def _restarted(hass: HomeAssistant, control: Any, heat: dict[str, Any], entry_id: str) -> Any:
    """Home Assistant restarted: a new control on what the old one kept."""
    kept = json.loads(json.dumps(control._data()))  # noqa: SLF001
    fresh, shadow, _order = make_control(hass, heat, entry_id=entry_id)
    fresh.pool.restore(kept["pool"])
    fresh.spa.restore(kept["spa"])
    fresh.sauna.restore(kept["sauna"])
    return fresh, shadow


async def test_a_spa_below_its_floor_that_stops_answering_is_told_after_a_while_not_for_a_short_outage(hass: HomeAssistant) -> None:
    devices = _balboa(hass)
    devices.ignore.add(SPA)
    control, shadow, _order = make_control(hass, _spa())
    shadow.spa.set("idle", current=9.5)
    await control.async_look(NOW)
    # It drops out before the tries have failed.
    devices.set(SPA, "unavailable")
    at = await looks(control, NOW + 30 * S, NOW + 5 * MIN)
    assert _codes(control, at) == [], "a short outage tells nothing"
    devices.set(SPA, "off", preset_mode="rest")
    await control.async_look(at + 30 * S)
    devices.set(SPA, "unavailable")
    gone = at + MIN
    at = await looks(control, gone, gone + HOME_RETRY - MIN)
    assert _codes(control, at) == []
    at = await looks(control, at + 30 * S, gone + HOME_RETRY + MIN)
    (case,) = control.safety_cases(at)
    assert case.code == CASE_SPA_FROST and case.unreachable
    # A restart says the same before and after its first look.
    fresh, fresh_shadow = _restarted(hass, control, _spa(), "site_c")
    assert fresh.safety_cases(at) is None, "not judged yet"
    fresh_shadow.spa.set("idle", current=None)
    await fresh.async_look(at + MIN)
    assert _codes(fresh, at + MIN) == [CASE_SPA_FROST]
    devices.ignore.discard(SPA)
    devices.set(SPA, "heat", preset_mode="ready")
    await fresh.async_look(at + 2 * MIN)
    assert _codes(fresh, at + 2 * MIN) == []


async def test_a_spa_whose_heat_was_on_when_it_stopped_answering_is_not_told(hass: HomeAssistant) -> None:
    devices = _balboa(hass)
    control, shadow, _order = make_control(hass, _spa())
    shadow.spa.set("idle", current=9.5)
    at = await looks(control, NOW, NOW + 3 * MIN)
    assert devices.attr(SPA, "preset_mode") == "ready"
    devices.set(SPA, "unavailable")
    at = await looks(control, at + 30 * S, at + 3 * HOME_RETRY)
    assert _codes(control, at) == [], "its heat was on: the floor works as far as SpotNav knows"


async def test_a_sauna_spotnav_started_that_stops_answering_past_its_lock_or_longest_run_is_told(hass: HomeAssistant) -> None:
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=60.0, session=NOW + 5 * H, max_on=40 * MIN, locked=False)
    at = await looks(control, NOW, NOW + 10 * MIN)
    devices.set(SAUNA, "unavailable")
    gone = at
    at = await looks(control, at + 30 * S, gone + 25 * MIN)
    assert _codes(control, at) == [], "within its longest run: it may be on"
    at = await looks(control, at + 30 * S, gone + 32 * MIN)
    (case,) = control.safety_cases(at)
    assert case.code == CASE_SAUNA_ON and case.unreachable, "past its longest run and not answering"
    fresh, _shadow = _restarted(hass, control, _sauna("tylo_sauna"), "site_d")
    assert fresh.safety_cases(at) is None
    await fresh.async_look(at + MIN)
    assert _codes(fresh, at + MIN) == [CASE_SAUNA_ON]
    devices.set(SAUNA, "off")
    await fresh.async_look(at + 2 * MIN)
    assert _codes(fresh, at + 2 * MIN) == []


async def test_a_sauna_whose_lock_closes_while_it_does_not_answer_is_told_after_a_while(hass: HomeAssistant) -> None:
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=60.0, session=NOW + 5 * H, max_on=3 * H, locked=False)
    at = await looks(control, NOW, NOW + 10 * MIN)
    devices.set(SAUNA, "unavailable")
    shadow.sauna.set("hold", current=60.0, session=NOW + 5 * H, max_on=3 * H, locked=True)
    gone = at
    at = await looks(control, at + 30 * S, gone + HOME_RETRY - MIN)
    assert _codes(control, at) == []
    at = await looks(control, at + 30 * S, gone + HOME_RETRY + MIN)
    assert _codes(control, at) == [CASE_SAUNA_ON]


async def test_a_pool_heat_pump_last_read_on_without_circulation_that_stops_answering_is_told(hass: HomeAssistant) -> None:
    devices = _devices(hass, mode="heat", circ="on")
    control, shadow, _order = make_control(hass, _pool(control_circulation=False))
    shadow.pool_action("heat")
    at = await looks(control, NOW, NOW + 2 * MIN)
    devices.set(PUMP, "unavailable")
    devices.set(CIRC, "off")
    gone = at
    at = await looks(control, at + 30 * S, gone + HOME_RETRY - MIN)
    assert _codes(control, at) == [], "a short outage tells nothing"
    at = await looks(control, at + 30 * S, gone + HOME_RETRY + MIN)
    (case,) = control.safety_cases(at)
    assert case.code == CASE_POOL_NO_FLOW and case.unreachable
    fresh, fresh_shadow = _restarted(hass, control, _pool(control_circulation=False), "site_e")
    assert fresh.safety_cases(at) is None
    fresh_shadow.pool_action("heat")
    await fresh.async_look(at + MIN)
    assert _codes(fresh, at + MIN) == [CASE_POOL_NO_FLOW]
    devices.set(PUMP, "off")
    await fresh.async_look(at + 2 * MIN)
    assert _codes(fresh, at + 2 * MIN) == []


async def test_a_pool_heat_pump_that_stops_answering_while_the_water_moves_is_not_told(hass: HomeAssistant) -> None:
    devices = _devices(hass, mode="heat", circ="on")
    control, shadow, _order = make_control(hass, _pool(control_circulation=False))
    shadow.pool_action("heat")
    at = await looks(control, NOW, NOW + 2 * MIN)
    devices.set(PUMP, "unavailable")
    at = await looks(control, at + 30 * S, at + 3 * HOME_RETRY)
    assert _codes(control, at) == []
