"""The sauna, the spa or the pool changed in the settings, renamed or replaced while SpotNav holds it
(`loads/hold_part.py`, `spa/control.py`, `pool/control.py`): the old device is handed back through its own family's
calls (also after a restart, and tried for a week while it cannot be reached), someone else's change to it is left
alone, nothing is written to the new one for the old one's sake, and a rename keeps the hold. Every write goes to a
fake service; nothing reaches a device."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from custom_components.spotnav import entity_renames
from custom_components.spotnav.const import CONF_HEAT
from custom_components.spotnav.loads import hold_part
from custom_components.spotnav.loads.hold_part import STATE_OFF
from custom_components.spotnav.pool import control as pool_control
from custom_components.spotnav.pool.control import PoolSpaControl
from custom_components.spotnav.runtime import site_controller_for
from custom_components.spotnav.spa.control import DeadlinePart

from .pool_spa_fakes import H, MIN, NOW, S, Devices, looks, make_control
from .test_api_pool_spa import _site as _real_site
from .test_pool_control import CIRC, PUMP, _devices, _pool
from .test_spa_control import SAUNA, SPA, _balboa, _bastu, _sauna, _spa

DAY = timedelta(days=1)
NEW_SAUNA = "climate.bastu_b"
NEW_SPA = "climate.spa_b"
NEW_PUMP = "climate.poolpump_b"
NEW_CIRC = "switch.cirkulation_b"
HEAT, OFF = ("climate.set_hvac_mode", SAUNA, "heat"), ("climate.set_hvac_mode", SAUNA, "off")


@pytest.fixture
def unheard(monkeypatch: pytest.MonkeyPatch) -> None:
    """A rename SpotNav's listener does not hear (the site is not loaded): nothing is rewritten or reloaded."""

    async def nothing(*_args: Any) -> list[str]:
        return []

    monkeypatch.setattr(entity_renames, "async_follow_rename", nothing)


def _register(hass: HomeAssistant, entity_id: str, unique_id: str) -> str:
    """`entity_id` in the registry, its state kept; the registry's own id."""
    domain, name = entity_id.split(".", 1)
    state = hass.states.get(entity_id)
    hass.states.async_remove(entity_id)
    entry = er.async_get(hass).async_get_or_create(domain, "demo", unique_id, suggested_object_id=name)
    assert entry.entity_id == entity_id
    if state is not None:
        hass.states.async_set(entity_id, state.state, state.attributes)
    return entry.id


def _rename(hass: HomeAssistant, devices: Devices, old: str, new: str) -> None:
    state, attributes = devices.entities.pop(old)
    hass.states.async_remove(old)
    er.async_get(hass).async_update_entity(old, new_entity_id=new)
    devices.add(new, state, **attributes)


def _gone(hass: HomeAssistant, devices: Devices, entity_id: str) -> None:
    hass.states.async_remove(entity_id)
    devices.entities.pop(entity_id)
    er.async_get(hass).async_remove(entity_id)


async def _restarted(control: PoolSpaControl) -> PoolSpaControl:
    """A fresh control from what `control` has stored."""
    await control.async_save()
    again = PoolSpaControl(control.hass, control.site)
    again.request_look = lambda: None  # type: ignore[method-assign]
    await again.async_start()
    assert again._timer_cancel is not None  # noqa: SLF001
    again._timer_cancel()  # noqa: SLF001
    return again


def _new_sauna(devices: Devices, state: str = "off") -> None:
    devices.add(NEW_SAUNA, state, temperature=80, current_temperature=22, min_temp=40, max_temp=110, hvac_modes=["off", "heat"])


async def _sauna_on(hass: HomeAssistant, **extra: Any) -> tuple[Devices, PoolSpaControl, Any]:
    """A registered sauna SpotNav started, read back."""
    devices = _bastu(hass)
    _register(hass, SAUNA, "bastu")
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna", **extra))
    shadow.sauna.set("hold", current=22.0, session=NOW + 5 * H, max_on=90 * MIN)
    await looks(control, NOW, NOW + 4 * MIN)
    assert devices.writes() == [HEAT] and control.holds_any()
    return devices, control, shadow


def _change_sauna(shadow: Any, devices: Devices, how: str) -> None:
    if how == "removed":
        shadow.raw = {}
        return
    _new_sauna(devices, "heat" if how == "another_on" else "off")
    if how == "another_family":
        devices.add("switch.bastu_b", "on")
        shadow.raw = _sauna("relay", "switch.bastu_b", safety_declared=True, control=False)
    else:
        shadow.raw = _sauna("saunum", NEW_SAUNA, control=False)


# ---------------------------------------------------------------------------------------------- the sauna


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("how", ["removed", "another", "another_on", "another_family"])
async def test_a_sauna_spotnav_started_is_turned_off_when_the_settings_name_another_or_none(
    hass: HomeAssistant, how: str, restart: bool
) -> None:
    devices, control, shadow = await _sauna_on(hass)
    _change_sauna(shadow, devices, how)
    if restart:
        control = await _restarted(control)
    await control.async_look(NOW + 5 * MIN)
    assert devices.writes() == [HEAT, OFF] and devices.state(SAUNA) == "off"
    await looks(control, NOW + 6 * MIN, NOW + 30 * MIN, MIN)
    assert devices.writes() == [HEAT, OFF] and not control.holds_any()
    assert control.former == []


async def test_the_same_sauna_under_another_family_is_handed_back_by_the_old_one(hass: HomeAssistant) -> None:
    devices, control, shadow = await _sauna_on(hass)
    shadow.raw = _sauna("generic")  # watched only
    await looks(control, NOW + 5 * MIN, NOW + 7 * MIN)
    assert devices.writes() == [HEAT, OFF] and not control.holds_any()


async def test_the_stop_hands_back_a_sauna_changed_since_the_last_look(hass: HomeAssistant) -> None:
    devices, control, shadow = await _sauna_on(hass)
    _change_sauna(shadow, devices, "another_on")
    await control.async_shutdown()
    assert devices.writes() == [HEAT, OFF] and devices.state(NEW_SAUNA) == "heat"
    assert not control.holds_any()


async def test_an_old_sauna_that_cannot_be_reached_is_turned_off_when_it_reads(hass: HomeAssistant) -> None:
    devices, control, shadow = await _sauna_on(hass)
    devices.set(SAUNA, "unavailable")
    _change_sauna(shadow, devices, "another_on")
    await looks(control, NOW + 5 * MIN, NOW + 2 * H, 5 * MIN)
    assert control.holds_any() and devices.writes() == [HEAT]
    control = await _restarted(control)
    await looks(control, NOW + 2 * H, NOW + 3 * DAY, H)
    devices.set(SAUNA, "heat")
    await control.async_look(NOW + 3 * DAY + MIN)
    assert devices.writes() == [HEAT, OFF] and devices.state(NEW_SAUNA) == "heat"
    await control.async_look(NOW + 3 * DAY + 2 * MIN)
    assert not control.holds_any()


async def test_an_old_sauna_that_does_not_take_its_off_is_tried_for_a_week(hass: HomeAssistant, caplog: Any) -> None:
    devices, control, shadow = await _sauna_on(hass)
    devices.ignore.add(SAUNA)
    _change_sauna(shadow, devices, "another")
    await looks(control, NOW + 5 * MIN, NOW + 8 * DAY, 2 * MIN)
    count = len(devices.writes(SAUNA))
    assert 100 < count < 1100 and devices.writes(NEW_SAUNA) == []
    assert control.former == [] and f"{SAUNA}, no longer chosen, could not be handed back" in caplog.text
    await looks(control, NOW + 8 * DAY, NOW + 8 * DAY + H, 2 * MIN)
    assert len(devices.writes(SAUNA)) == count


async def test_an_old_sauna_is_still_turned_off_after_a_long_time_down(hass: HomeAssistant) -> None:
    devices, control, shadow = await _sauna_on(hass)
    _change_sauna(shadow, devices, "removed")
    devices.set(SAUNA, "unavailable")
    await control.async_look(NOW + 5 * MIN)
    control = await _restarted(control)
    await control.async_look(NOW + 9 * DAY)
    devices.set(SAUNA, "heat")  # its integration is up
    await control.async_look(NOW + 9 * DAY + 2 * MIN)
    assert devices.writes() == [HEAT, OFF]


async def test_a_person_s_change_to_the_old_sauna_is_left_alone(hass: HomeAssistant) -> None:
    devices, control, shadow = await _sauna_on(hass)
    devices.set(SAUNA, "unavailable")
    _change_sauna(shadow, devices, "removed")
    await control.async_look(NOW + 5 * MIN)
    devices.set(SAUNA, "off")  # turned off at the panel
    await control.async_look(NOW + 6 * MIN)
    assert not control.holds_any()
    devices.set(SAUNA, "heat")  # and on again by a person
    await looks(control, NOW + 7 * MIN, NOW + 2 * H, MIN)
    assert devices.writes() == [HEAT] and devices.state(SAUNA) == "heat"


async def test_the_person_s_own_sauna_is_left_on_when_it_is_removed(hass: HomeAssistant) -> None:
    devices = _bastu(hass, "heat")
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("off", current=60.0)
    await looks(control, NOW, NOW + 2 * MIN)
    shadow.raw = {}
    await looks(control, NOW + 3 * MIN, NOW + 10 * MIN)
    assert devices.calls == [] and control.former == []


@pytest.mark.parametrize("restart", [False, True])
async def test_a_start_that_lands_after_the_sauna_was_removed_is_turned_off(hass: HomeAssistant, restart: bool) -> None:
    devices = _bastu(hass)
    devices.ignore.add(SAUNA)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=22.0, session=NOW + 5 * H, max_on=90 * MIN)
    await control.async_look(NOW)
    assert devices.writes() == [HEAT]
    shadow.raw = {}
    await looks(control, NOW + MIN, NOW + 5 * MIN)
    if restart:
        control = await _restarted(control)
    devices.ignore.clear()
    devices.set(SAUNA, "heat")
    await looks(control, NOW + 7 * MIN, NOW + 8 * MIN)
    assert devices.writes() == [HEAT, OFF] and not control.holds_any() and control.former == []


async def test_a_removed_sauna_chosen_again_is_handed_back_before_it_is_controlled(hass: HomeAssistant) -> None:
    devices, control, shadow = await _sauna_on(hass)
    devices.set(SAUNA, "unavailable")
    shadow.raw = {}
    await control.async_look(NOW + 5 * MIN)
    shadow.raw = _sauna("tylo_sauna")
    await control.async_look(NOW + 6 * MIN)
    devices.set(SAUNA, "heat")
    await control.async_look(NOW + 7 * MIN)
    assert devices.writes() == [HEAT, OFF] and control.sauna.part.state == STATE_OFF
    await looks(control, NOW + 8 * MIN, NOW + 12 * MIN)
    # Handed back; the plan still wants its session, which starts with the lock and the longest run again.
    assert devices.writes() == [HEAT, OFF, HEAT] and control.sauna.part.held("heat").person == "off"
    shadow.sauna.set("hold", current=40.0, session=NOW + 5 * H, locked=True)
    await control.async_look(NOW + 13 * MIN)
    assert devices.state(SAUNA) == "off" and control.former == []


async def test_the_time_already_run_counts_when_the_sauna_is_chosen_again(hass: HomeAssistant) -> None:
    devices, control, shadow = await _sauna_on(hass)
    await looks(control, NOW + 5 * MIN, NOW + 80 * MIN, MIN)
    shadow.raw = {}
    await control.async_look(NOW + 81 * MIN)
    shadow.raw = _sauna("tylo_sauna")
    await looks(control, NOW + 82 * MIN, NOW + 110 * MIN, MIN)
    assert devices.writes()[-1] == OFF and control.sauna.part.reason == "max_on"


# ---------------------------------------------------------------------------------------------- renamed or replaced


@pytest.mark.parametrize("restart", [False, True])
async def test_a_renamed_sauna_keeps_its_hold_its_lock_and_its_person_s_value(
    hass: HomeAssistant, unheard: None, restart: bool
) -> None:
    devices, control, shadow = await _sauna_on(hass)
    _rename(hass, devices, SAUNA, NEW_SAUNA)
    shadow.raw = _sauna("tylo_sauna", NEW_SAUNA)
    if not restart:
        await looks(control, NOW + 5 * MIN, NOW + 8 * MIN)
        assert devices.writes() == [HEAT] and control.sauna.part.held("heat").person == "off"
        shadow.sauna.set("hold", current=60.0, session=NOW + 5 * H, locked=True)
        await control.async_look(NOW + 9 * MIN)
    else:
        control = await _restarted(control)
        await control.async_look(NOW + 5 * MIN)
    assert devices.writes() == [HEAT, ("climate.set_hvac_mode", NEW_SAUNA, "off")] and control.former == []


async def test_a_sauna_renamed_after_it_was_removed_is_turned_off_under_its_new_id(
    hass: HomeAssistant, unheard: None
) -> None:
    devices, control, shadow = await _sauna_on(hass)
    _rename(hass, devices, SAUNA, NEW_SAUNA)
    devices.add(SAUNA, "heat", temperature=80)  # another device has its old id now
    shadow.raw = {}
    control = await _restarted(control)
    await control.async_look(NOW + 5 * MIN)
    assert devices.writes() == [HEAT, ("climate.set_hvac_mode", NEW_SAUNA, "off")]


@pytest.mark.parametrize("restart", [False, True])
async def test_another_sauna_under_the_old_id_is_never_written_and_the_old_one_is_when_it_comes_back(
    hass: HomeAssistant, restart: bool
) -> None:
    devices, control, shadow = await _sauna_on(hass)
    _gone(hass, devices, SAUNA)
    devices.add(SAUNA, "heat", temperature=80, min_temp=40, max_temp=110, hvac_modes=["off", "heat"])
    _register(hass, SAUNA, "ny")
    shadow.raw = _sauna("tylo_sauna", control=False)
    if restart:
        control = await _restarted(control)
    await looks(control, NOW + 5 * MIN, NOW + 2 * H, MIN)
    assert devices.writes() == [HEAT] and devices.state(SAUNA) == "heat"
    # Home Assistant gives a removed entity its registry id again.
    entry = er.async_get(hass).async_get_or_create("climate", "demo", "bastu", suggested_object_id="bastu_gamla")
    devices.add(entry.entity_id, "heat", temperature=80)
    await control.async_look(NOW + 2 * H + MIN)
    assert devices.writes() == [HEAT, ("climate.set_hvac_mode", entry.entity_id, "off")]


@pytest.mark.usefixtures("offline_relay")
@pytest.mark.parametrize("expected_lingering_timers", [True])
async def test_a_real_rename_reloads_the_site_and_the_hold_goes_on(hass: HomeAssistant) -> None:
    heat = {"pool": {"circulation_id": CIRC, "circulation_kw": 0.4, "control_circulation": True}}
    _charger, site, controller = await _real_site(hass, heat)
    devices = Devices(hass)
    devices.add(CIRC, "off")
    _register(hass, CIRC, "cirk")
    control = controller.pool_spa_control
    now = dt_util.utcnow()
    await control.async_look(now)
    part = control.pool.circ
    await part.async_write("circulation", ("switch", "turn_on", {"entity_id": CIRC}), "on", now, kind="switch", limit=5)
    part.observe("circulation", "on", now + S, 90 * S)
    assert part.holds() and devices.state(CIRC) == "on"
    devices.calls.clear()
    devices.refuse.add(NEW_CIRC)  # not there yet when the site stops
    _rename(hass, devices, CIRC, NEW_CIRC)
    await hass.async_block_till_done()
    assert site.data[CONF_HEAT]["pool"]["circulation_id"] == NEW_CIRC
    again = site_controller_for(hass, site.entry_id)
    assert again is not None and again is not controller
    devices.refuse.clear()
    later = dt_util.utcnow() + 10 * MIN
    await looks(again.pool_spa_control, later, later + MIN)
    assert again.pool_spa_control.former == [] and {call[1] for call in devices.calls} <= {NEW_CIRC}
    assert ("switch.turn_off", NEW_CIRC, "off") in devices.calls


# ---------------------------------------------------------------------------------------------- the spa


@pytest.mark.parametrize("restart", [False, True])
async def test_the_old_spa_s_preset_and_setpoint_come_back_and_the_new_one_is_not_written(
    hass: HomeAssistant, restart: bool
) -> None:
    devices = _balboa(hass, setpoint=36.0)
    control, shadow, _order = make_control(hass, _spa())
    shadow.spa.set("heat", current=33.0)
    await looks(control, NOW, NOW + 2 * MIN)
    assert devices.attr(SPA, "preset_mode") == "ready" and devices.attr(SPA, "temperature") == 38.0
    count = len(devices.calls)
    devices.add(NEW_SPA, "heat", temperature=38, min_temp=20, max_temp=40)
    shadow.raw = _spa("intex_spa", NEW_SPA, control=False)
    if restart:
        control = await _restarted(control)
    await looks(control, NOW + 3 * MIN, NOW + 6 * MIN)
    assert sorted(devices.calls[count:]) == [
        ("climate.set_preset_mode", SPA, "rest"),
        ("climate.set_temperature", SPA, 36.0),
    ]
    assert not control.holds_any() and control.former == []


async def test_a_new_spa_never_heats_for_the_old_one_s_floor(hass: HomeAssistant) -> None:
    devices = _balboa(hass)
    control, shadow, _order = make_control(hass, _spa())
    shadow.spa.set("idle", current=9.5)
    await looks(control, NOW, NOW + MIN)
    assert control.spa.floor_heating
    devices.add(NEW_SPA, "off", temperature=38, min_temp=20, max_temp=40)
    shadow.raw = _spa("intex_spa", NEW_SPA)
    shadow.spa.set("off", current=11.0)
    await looks(control, NOW + 2 * MIN, NOW + 4 * MIN)
    assert [call for call in devices.writes(NEW_SPA) if call[0] == "climate.set_hvac_mode"] == []


# ---------------------------------------------------------------------------------------------- the pool


async def _pool_on(hass: HomeAssistant) -> tuple[Devices, PoolSpaControl, Any, datetime]:
    """The circulation and the heat pump started by SpotNav (both were off), the dial written."""
    devices = _devices(hass, setpoint=26.0)
    _register(hass, PUMP, "pump")
    _register(hass, CIRC, "cirk")
    control, shadow, _order = make_control(hass, _pool(target_c=28.0))
    shadow.pool_action("heat")
    last = await looks(control, NOW, NOW + 40 * MIN)
    assert devices.state(PUMP) == "heat" and devices.state(CIRC) == "on" and devices.attr(PUMP, "temperature") == 28.0
    devices.calls.clear()
    return devices, control, shadow, last


PUMP_HOME = [("climate.set_hvac_mode", PUMP, "off"), ("climate.set_temperature", PUMP, 26.0)]


def _new_pump(devices: Devices, mode: str = "off") -> None:
    devices.add(NEW_PUMP, mode, temperature=30.0, min_temp=12, max_temp=40, hvac_modes=["off", "heat"])


@pytest.mark.parametrize("restart", [False, True])
async def test_a_removed_pool_is_handed_back_the_heat_pump_before_the_circulation(
    hass: HomeAssistant, restart: bool
) -> None:
    devices, control, shadow, last = await _pool_on(hass)
    shadow.raw = {}
    if restart:
        control = await _restarted(control)
    await control.async_look(last + MIN)
    assert devices.calls == PUMP_HOME
    if restart:
        control = await _restarted(control)
    await looks(control, last + 2 * MIN, last + 5 * MIN + 30 * S)
    assert devices.writes(CIRC) == [], "the circulation runs on"
    await looks(control, last + 6 * MIN, last + 9 * MIN)
    assert devices.calls == [*PUMP_HOME, ("switch.turn_off", CIRC, "off")]
    assert not control.holds_any() and control.former == []


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("how", ["removed", "another", "another_on"])
async def test_the_old_heat_pump_goes_off_and_the_circulation_kept_runs_on_for_it(
    hass: HomeAssistant, how: str, restart: bool
) -> None:
    devices, control, shadow, last = await _pool_on(hass)
    if how == "removed":
        shadow.raw = _pool(heat_pump=None, control_heat_pump=False)
    else:
        _new_pump(devices, "heat" if how == "another_on" else "off")
        shadow.raw = _pool(heat_pump={"entity_id": NEW_PUMP}, control_heat_pump=False)
        devices.set(NEW_PUMP, hvac_action="idle")  # it says it does not run: only the old one needs the water
    shadow.pool_action("off")
    if restart:
        control = await _restarted(control)
    await control.async_look(last + MIN)
    if not restart:
        assert devices.calls == PUMP_HOME
        assert control.pool.circ.held("circulation").holds(), "the circulation's hold goes on"
    await looks(control, last + 90 * S, last + 5 * MIN + 30 * S)
    assert devices.calls == PUMP_HOME, "nothing else, and the circulation runs on for the old pump"
    await looks(control, last + 6 * MIN, last + 9 * MIN)
    assert devices.writes(CIRC) == [("switch.turn_off", CIRC, "off")] and devices.writes(NEW_PUMP) == []
    assert control.former == []


async def test_the_circulation_waits_a_week_at_most_for_an_old_heat_pump_that_cannot_be_read(
    hass: HomeAssistant, caplog: Any
) -> None:
    devices, control, shadow, last = await _pool_on(hass)
    devices.set(PUMP, "unavailable")
    shadow.raw = _pool(heat_pump=None, control_heat_pump=False)
    shadow.pool_action("off")
    await looks(control, last + MIN, last + 3 * DAY, 10 * MIN)
    control = await _restarted(control)
    await looks(control, last + 3 * DAY, last + 7 * DAY, 10 * MIN)
    assert devices.calls == []
    await looks(control, last + 7 * DAY + 10 * MIN, last + 7 * DAY + H, 10 * MIN)
    assert devices.calls == [("switch.turn_off", CIRC, "off")] and control.former == []
    assert f"{PUMP}, no longer chosen, could not be handed back" in caplog.text


async def test_an_old_circulation_back_in_reach_does_not_wait_for_a_heat_pump_it_ran_on_for(hass: HomeAssistant) -> None:
    devices, control, shadow, last = await _pool_on(hass)
    devices.add(NEW_CIRC, "on")
    devices.set(CIRC, "unavailable")
    shadow.raw = _pool(circulation_id=NEW_CIRC, control_circulation=False, target_c=28.0)
    await looks(control, last + MIN, last + 5 * MIN)
    assert devices.calls == [], "the heat pump goes on"
    shadow.pool_action("off")
    await looks(control, last + 6 * MIN, last + H, MIN)
    shadow.pool_action("heat")
    await looks(control, last + H + MIN, last + 2 * H, MIN)
    assert [call[2] for call in devices.writes(PUMP)] == ["off", "heat"]
    control = await _restarted(control)
    devices.set(CIRC, "on")
    await looks(control, last + 2 * H + MIN, last + 2 * H + 3 * MIN)
    assert devices.writes(CIRC) == [("switch.turn_off", CIRC, "off")] and devices.writes(NEW_CIRC) == []
    assert control.former == []


@pytest.mark.parametrize("restart", [False, True])
async def test_another_circulation_that_is_off_stops_the_heat_pump_and_the_old_one_runs_on(
    hass: HomeAssistant, restart: bool
) -> None:
    devices, control, shadow, last = await _pool_on(hass)
    devices.add(NEW_CIRC, "off")
    # As the settings write it: another circulation starts watched, the heat pump's opt-in stays.
    shadow.raw = _pool(circulation_id=NEW_CIRC, control_circulation=False, target_c=28.0)
    if restart:
        control = await _restarted(control)
    await control.async_look(last + MIN)
    assert devices.calls[0] == PUMP_HOME[0], "the new circulation's interlock (a restart hands it all back)"
    await looks(control, last + 90 * S, last + 5 * MIN + 30 * S)
    assert devices.writes(CIRC) == [], "the old circulation runs on for its heat pump"
    await looks(control, last + 6 * MIN, last + 9 * MIN)
    assert devices.writes(CIRC) == [("switch.turn_off", CIRC, "off")] and devices.writes(NEW_CIRC) == []
    assert devices.state(PUMP) == "off" and control.former == []


async def test_a_circulation_chosen_again_before_it_is_handed_back_waits_for_the_chosen_heat_pump(
    hass: HomeAssistant
) -> None:
    devices, control, shadow, last = await _pool_on(hass)
    devices.add(NEW_CIRC, "on")
    devices.ignore.add(CIRC)  # its off does not take
    shadow.raw = _pool(circulation_id=NEW_CIRC, control_circulation=False, target_c=28.0)
    shadow.pool_action("off")
    last = await looks(control, last + MIN, last + 30 * MIN)
    assert devices.writes(CIRC) and control.former[0].part.hp.device is None  # type: ignore[union-attr]
    shadow.raw = _pool(target_c=28.0)
    shadow.pool_action("heat")
    last = await looks(control, last + 30 * S, last + 30 * MIN)
    assert devices.state(PUMP) == "heat" and devices.state(CIRC) == "on"
    devices.ignore.clear()
    count = len(devices.writes(CIRC))
    last = await looks(control, last + 30 * S, last + H)
    assert len(devices.writes(CIRC)) == count, "never off under the heat pump"
    shadow.pool_action("off")
    await looks(control, last + 30 * S, last + 5 * MIN)
    assert len(devices.writes(CIRC)) == count and devices.state(PUMP) == "off"
    await looks(control, last + 6 * MIN, last + 20 * MIN)
    assert devices.state(CIRC) == "off" and control.former == []


async def test_a_heat_pump_no_longer_chosen_for_long_does_not_hold_the_circulation(hass: HomeAssistant) -> None:
    devices, control, shadow, last = await _pool_on(hass)
    shadow.raw = _pool(heat_pump=None, control_heat_pump=False)
    shadow.pool_action("filter")
    await looks(control, last + MIN, last + H, MIN)
    assert devices.calls == PUMP_HOME and control.former == []
    devices.set(PUMP, "heat")  # the person's own from now on
    shadow.raw = {}
    await looks(control, last + H + MIN, last + H + 3 * MIN)
    assert devices.calls == [*PUMP_HOME, ("switch.turn_off", CIRC, "off")] and control.former == []


async def test_a_removed_pool_s_circulation_comes_back_and_its_heat_pump_is_left_off(hass: HomeAssistant) -> None:
    """The person had both on and SpotNav turned them off."""
    devices, control, shadow, last = await _pool_off(hass, "off")
    shadow.raw = {}
    await looks(control, last + MIN, last + 5 * MIN)
    assert devices.calls == [("switch.turn_on", CIRC, "on")] and control.former == []


async def test_a_person_s_change_to_the_old_pool_is_left_alone(hass: HomeAssistant) -> None:
    devices, control, shadow, last = await _pool_on(hass)
    devices.set(PUMP, "cool")
    devices.set(CIRC, "off")
    shadow.raw = {}
    await looks(control, last + MIN, last + 20 * MIN)
    assert devices.calls == [("climate.set_temperature", PUMP, 26.0)], "only the setpoint still read SpotNav's"
    assert control.former == []


async def _pool_off(hass: HomeAssistant, plan: str) -> tuple[Devices, PoolSpaControl, Any, datetime]:
    """The person had the heat pump and the circulation on; SpotNav turned off what [plan] does not run."""
    devices = _devices(hass, mode="heat", circ="on", setpoint=27.0)
    _register(hass, PUMP, "pump")
    _register(hass, CIRC, "cirk")
    control, shadow, _order = make_control(hass, _pool())
    shadow.pool_action("heat")
    last = await looks(control, NOW, NOW + 40 * MIN)
    assert devices.calls == []
    if plan != "heat":
        shadow.pool_action(plan)
        last = await looks(control, last + MIN, last + 20 * MIN)
        assert devices.state(PUMP) == "off" and control.pool.hp.held("heat_pump").person == "heat"
    assert devices.state(CIRC) == ("off" if plan == "off" else "on")
    devices.calls.clear()
    return devices, control, shadow, last


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("how", ["removed", "another"])
async def test_the_person_s_heat_is_never_started_on_a_heat_pump_no_longer_chosen(
    hass: HomeAssistant, caplog: Any, how: str, restart: bool
) -> None:
    devices, control, shadow, last = await _pool_off(hass, "filter")
    _new_pump(devices)
    devices.set(NEW_PUMP, hvac_action="off")
    pump = None if how == "removed" else {"entity_id": NEW_PUMP}
    shadow.raw = _pool(heat_pump=pump, control_heat_pump=False)
    if restart:
        control = await _restarted(control)
    await looks(control, last + MIN, last + 10 * MIN)
    shadow.pool_action("off")
    await looks(control, last + 11 * MIN, last + 90 * MIN)
    assert devices.calls == [("switch.turn_off", CIRC, "off")], "never off under a heat pump it started"
    assert devices.state(PUMP) == "off" and control.former == []
    assert caplog.text.count("is not started again") == 1


@pytest.mark.parametrize("person", ["heat", "off"])
async def test_a_heat_pump_spotnav_runs_is_turned_off_whatever_the_person_s_value(
    hass: HomeAssistant, person: str
) -> None:
    devices, control, shadow, last = await (_pool_off(hass, "filter") if person == "heat" else _pool_on(hass))
    shadow.pool_action("heat")
    last = await looks(control, last + MIN, last + 40 * MIN)
    assert devices.state(PUMP) == "heat" and control.pool.hp.held("heat_pump").person == person
    devices.calls.clear()
    shadow.raw = _pool(heat_pump=None, control_heat_pump=False)
    shadow.pool_action("off")
    await looks(control, last + MIN, last + 5 * MIN + 30 * S)
    assert devices.writes(PUMP)[0] == ("climate.set_hvac_mode", PUMP, "off") and devices.state(PUMP) == "off"
    assert devices.writes(CIRC) == []
    await looks(control, last + 7 * MIN, last + 9 * MIN)
    assert devices.writes(CIRC) == [("switch.turn_off", CIRC, "off")] and devices.state(PUMP) == "off"


async def test_the_person_s_heat_on_its_way_back_when_another_is_chosen_is_turned_off_where_it_shows(
    hass: HomeAssistant
) -> None:
    devices, control, shadow, last = await _pool_off(hass, "filter")
    devices.ignore.add(PUMP)
    shadow.raw = _pool(control_heat_pump=False)
    await control.async_look(last + MIN)
    assert devices.calls == [("climate.set_hvac_mode", PUMP, "heat")]
    shadow.raw = _pool(heat_pump=None, control_heat_pump=False)
    await looks(control, last + 90 * S, last + 10 * MIN)
    devices.ignore.clear()
    devices.set(PUMP, "heat")
    await looks(control, last + 11 * MIN, last + 12 * MIN)
    assert [call[2] for call in devices.writes(PUMP)] == ["heat", "off"] and devices.state(PUMP) == "off"


@pytest.mark.parametrize("restart", [False, True])
async def test_the_heat_pump_goes_on_under_the_new_circulation_while_the_old_one_is_out_of_reach(
    hass: HomeAssistant, restart: bool
) -> None:
    devices, control, shadow, last = await _pool_off(hass, "off")
    devices.add(NEW_CIRC, "on")
    devices.set(CIRC, "unavailable")
    shadow.raw = _pool(circulation_id=NEW_CIRC, control_circulation=False)
    if restart:
        control = await _restarted(control)
    shadow.pool_action("heat")
    await looks(control, last + MIN, last + H, MIN)
    assert devices.state(PUMP) == "heat", "its hold and its control stay with the chosen pool"
    assert devices.writes(CIRC) == [] and devices.writes(NEW_CIRC) == []
    devices.set(NEW_CIRC, "off")
    await control.async_look(last + H + MIN)
    assert devices.state(PUMP) == "off", "the interlock is the new circulation's"
    assert control.pool.hp.held("heat_pump").person == "heat"


async def _circulation_changed(
    hass: HomeAssistant, *, new: str, restart: bool = False, **settings: Any
) -> tuple[Devices, PoolSpaControl, Any, datetime]:
    """The person's value is heat, SpotNav runs both, and only the circulation changes."""
    devices, control, shadow, last = await _pool_off(hass, "off")
    devices.set(CIRC, "off")  # the person has the circulation off by now
    control.pool.circ.helds.clear()
    shadow.pool_action("heat")
    last = await looks(control, last + MIN, last + 60 * MIN)
    assert devices.state(PUMP) == "heat" and control.pool.circ.held("circulation").person == "off"
    devices.calls.clear()
    devices.add(NEW_CIRC, new)
    shadow.raw = _pool(circulation_id=NEW_CIRC, **{"control_circulation": False, **settings})
    if restart:
        control = await _restarted(control)
    return devices, control, shadow, last


CIRC_OFF = ("switch.turn_off", CIRC, "off")
PUMP_OFF = ("climate.set_hvac_mode", PUMP, "off")


@pytest.mark.parametrize("restart", [False, True])
async def test_the_old_circulation_goes_once_the_new_one_has_run_its_lead(hass: HomeAssistant, restart: bool) -> None:
    """The heat pump heats on for days under the new one, whose interlock has it."""
    devices, control, _shadow, last = await _circulation_changed(hass, new="on", restart=restart)
    await looks(control, last + 30 * S, last + MIN)
    assert devices.calls == [], "on for less than the interlock's own lead"
    await looks(control, last + 90 * S, last + 5 * MIN)
    assert devices.calls == [CIRC_OFF] and devices.state(PUMP) == "heat"
    assert control.former == [] and control.pool.hp.state == "controlled"


async def test_the_old_circulation_stays_where_the_new_one_stops_before_its_lead(hass: HomeAssistant) -> None:
    devices, control, _shadow, last = await _circulation_changed(hass, new="on")
    await looks(control, last + 30 * S, last + MIN)
    devices.set(NEW_CIRC, "off")
    off = last + 90 * S
    await looks(control, off, off + 5 * MIN)
    assert devices.calls == [PUMP_OFF], "the interlock's off, and the old circulation runs on"
    await looks(control, off + 6 * MIN, off + 8 * MIN)
    assert devices.calls == [PUMP_OFF, CIRC_OFF]


@pytest.mark.parametrize("state", ["off", "unavailable"])
async def test_the_heat_pump_goes_off_at_once_where_the_new_circulation_stops_after_the_old_one_went(
    hass: HomeAssistant, state: str
) -> None:
    devices, control, _shadow, last = await _circulation_changed(hass, new="on")
    moment = last
    while devices.writes(CIRC) == []:
        moment += 30 * S
        await control.async_look(moment)
        assert moment < last + 5 * MIN
    devices.set(NEW_CIRC, state)  # in the moment after the old one was turned off
    await control.async_look(moment + 30 * S)
    assert devices.calls == [CIRC_OFF, PUMP_OFF] and devices.state(PUMP) == "off"


async def test_a_new_circulation_of_spotnav_s_that_stops_then_is_turned_on_again(hass: HomeAssistant) -> None:
    devices, control, _shadow, last = await _circulation_changed(hass, new="on", control_circulation=True)
    moment = last
    while devices.writes(CIRC) == []:
        moment += 30 * S
        await control.async_look(moment)
        assert moment < last + 5 * MIN
    devices.set(NEW_CIRC, "off")
    await control.async_look(moment + 30 * S)
    assert devices.calls == [CIRC_OFF, PUMP_OFF, ("switch.turn_on", NEW_CIRC, "on")], "its run-on"


@pytest.mark.parametrize("why", ["not_controlled", "unreadable", "automation", "stop", "no_flow"])
async def test_the_old_circulation_waits_while_no_interlock_has_the_heat_pump(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    devices, control, shadow, last = await _circulation_changed(
        hass, new="on", control_heat_pump=why != "not_controlled"
    )
    devices.set(PUMP, hvac_action="heating")
    if why == "not_controlled":
        control.pool.hp.helds.clear()  # the heat is the person's own
    elif why == "unreadable":
        devices.set(PUMP, "unavailable")
    elif why == "automation":
        control.pool.hp.helds.clear()
        monkeypatch.setattr(pool_control, "steering_automations", lambda *_args: [object()])
    elif why == "no_flow":
        monkeypatch.setattr(control.pool, "_flow_ok", lambda _pool: False)
    if why == "stop":
        await looks(control, last + 30 * S, last + MIN)
        control.halt()
        control._follow(control.config(), last + 10 * MIN)  # noqa: SLF001
        await control.former[0].part.async_leave(last + 10 * MIN)
    else:
        await looks(control, last + 30 * S, last + 4 * MIN)
    assert devices.writes(CIRC) == []


async def test_both_changed_keep_the_old_run_on(hass: HomeAssistant) -> None:
    devices, control, shadow, last = await _circulation_changed(hass, new="on", heat_pump={"entity_id": NEW_PUMP})
    _new_pump(devices)
    await looks(control, last + 30 * S, last + 5 * MIN)
    assert [call for call in devices.calls if call[1] in (PUMP, CIRC) and "mode" in call[0]] == [PUMP_OFF]
    assert devices.writes(CIRC) == []
    await looks(control, last + 6 * MIN, last + 8 * MIN)
    assert devices.writes(CIRC) == [CIRC_OFF]


@pytest.mark.parametrize("restart", [False, True])
@pytest.mark.parametrize("how", ["removed", "another"])
async def test_the_circulation_runs_on_for_the_person_s_own_heat_on_the_old_heat_pump(
    hass: HomeAssistant, how: str, restart: bool
) -> None:
    devices, control, shadow, last = await _pool_off(hass, "heat")
    assert not control.holds_any()
    _new_pump(devices)
    devices.set(NEW_PUMP, hvac_action="off")
    pump = None if how == "removed" else {"entity_id": NEW_PUMP}
    if restart:
        await control.async_save()
    shadow.raw = _pool(heat_pump=pump, control_heat_pump=False)
    if restart:
        control = await _restarted(control)
    shadow.pool_action("off")
    await looks(control, last + MIN, last + 3 * H, MIN)
    assert devices.calls == [], "the old heat pump heats: its water still moves"
    devices.set(PUMP, "off")
    off = last + 3 * H + MIN
    await looks(control, off, off + 4 * MIN + 30 * S)
    assert devices.calls == []
    await looks(control, off + 5 * MIN, off + 7 * MIN)
    assert devices.calls == [("switch.turn_off", CIRC, "off")] and control.former == []


async def test_a_heat_pump_of_the_person_s_holds_the_circulation_a_week_at_most(
    hass: HomeAssistant, caplog: Any
) -> None:
    devices, control, shadow, last = await _pool_off(hass, "heat")
    shadow.raw = _pool(heat_pump=None, control_heat_pump=False)
    shadow.pool_action("off")
    await looks(control, last + MIN, last + 7 * DAY - H, 30 * MIN)
    assert devices.calls == []
    await looks(control, last + 7 * DAY, last + 7 * DAY + 2 * H, 30 * MIN)
    assert devices.calls == [("switch.turn_off", CIRC, "off")] and control.former == []
    assert "could not be handed back" not in caplog.text, "nothing of SpotNav's was on it"


@pytest.mark.parametrize("step", [-3 * DAY, 9 * DAY])
async def test_an_old_heat_pump_that_reads_soon_after_a_step_of_the_clock_is_handed_back(hass: HomeAssistant, step: timedelta) -> None:
    """A pump out of reach is still handed back when it reads ten minutes after the step, with its run-on."""
    devices, control, shadow, last = await _pool_on(hass)
    devices.set(PUMP, "unavailable")
    shadow.raw = _pool(heat_pump=None, control_heat_pump=False)
    shadow.pool_action("off")
    await looks(control, last + MIN, last + 5 * MIN)
    now = last + 5 * MIN + step
    await looks(control, now, now + 9 * MIN)
    assert devices.calls == [] and len(control.former) == 1, "still to be handed back nine minutes after the step"
    devices.set(PUMP, "heat")
    await looks(control, now + 10 * MIN, now + 12 * MIN)
    assert devices.calls == PUMP_HOME
    await looks(control, now + 13 * MIN, now + 18 * MIN)
    assert control.former == [] and devices.state(PUMP) == "off"
    # Known (not changed here): after a step back the circulation's own shortest run waits for the clock.
    assert devices.writes(CIRC) == ([] if step < timedelta(0) else [("switch.turn_off", CIRC, "off")])


async def test_a_step_back_of_the_clock_does_not_put_the_week_off(hass: HomeAssistant) -> None:
    devices, control, shadow = await _sauna_on(hass)
    devices.set(SAUNA, "unavailable")
    shadow.raw = {}
    await control.async_look(NOW + 5 * MIN)
    start = NOW - 30 * DAY
    await looks(control, start, start + 7 * DAY + 2 * H, 30 * MIN)
    assert control.former == []


@pytest.mark.parametrize("how", ["hangs", "fails"])
async def test_an_old_device_that_fails_does_not_hold_the_pool_and_the_spa_up(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    devices = _balboa(hass)
    devices.add(SAUNA, "off", temperature=80, current_temperature=22, min_temp=40, max_temp=110, hvac_modes=["off", "heat"])
    devices.add(CIRC, "off")
    pool = _pool(heat_pump=None, control_heat_pump=False)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=22.0, session=NOW + 5 * H)
    await looks(control, NOW, NOW + 2 * MIN)
    assert devices.state(SAUNA) == "heat"
    shadow.raw = {**pool, **_spa()}
    shadow.pool_action("filter")
    shadow.spa.set("heat", current=33.0)
    tries: list[Any] = []

    async def bad(*args: Any) -> Any:
        tries.append(args)
        if how == "fails":
            raise ValueError("broken")
        await asyncio.sleep(60)

    if how == "hangs":
        monkeypatch.setattr(hold_part, "CALL_TIMEOUT_S", 0.05)
        hass.services.async_register("climate", "set_hvac_mode", bad)
    else:
        monkeypatch.setattr(DeadlinePart, "async_leave", bad)
    async with asyncio.timeout(5):
        await looks(control, NOW + 3 * MIN, NOW + 4 * MIN)
    assert tries and devices.state(CIRC) == "on" and devices.attr(SPA, "preset_mode") == "ready"
    assert len(control.former) == 1, "still to be handed back"


async def test_core_tuya_s_pump_is_handed_back_by_its_switch_and_number(hass: HomeAssistant) -> None:
    devices = _devices(hass)
    devices.add("switch.tuya", "off")
    devices.add("number.tuya", "26", unit_of_measurement="°C", min=10, max=40)
    pump = {"entity_id": "switch.tuya", "shape": "switch_number", "switch_id": "switch.tuya", "number_id": "number.tuya"}
    control, shadow, _order = make_control(hass, _pool(heat_pump=pump, target_c=28.0))
    shadow.pool_action("heat")
    last = await looks(control, NOW, NOW + 40 * MIN)
    assert devices.state("switch.tuya") == "on" and devices.state("number.tuya") == "28.0"
    devices.calls.clear()
    shadow.raw = _pool(control_heat_pump=False)  # the climate instead
    control = await _restarted(control)
    await looks(control, last + MIN, last + 3 * MIN)
    assert ("switch.turn_off", "switch.tuya", "off") in devices.calls
    assert ("number.set_value", "number.tuya", 26.0) in devices.calls
    assert devices.writes(PUMP) == []


async def test_the_stop_hands_back_a_pool_removed_since_the_last_look(hass: HomeAssistant) -> None:
    devices, control, shadow, _last = await _pool_on(hass)
    shadow.raw = {}
    await control.async_shutdown()
    assert devices.calls == PUMP_HOME, "the circulation is kept for its run-on"
    later = dt_util.utcnow()
    again = await _restarted(control)
    await looks(again, later, later + 8 * MIN)
    assert devices.calls == [*PUMP_HOME, ("switch.turn_off", CIRC, "off")]


async def test_a_sauna_without_a_registry_entry_replaced_under_its_id_is_taken_for_the_old_one(hass: HomeAssistant) -> None:
    """A known limit (`loads/entity_ref.py`): the id is all there is to know it by."""
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=22.0, session=NOW + 5 * H)
    await looks(control, NOW, NOW + 2 * MIN)
    hass.states.async_remove(SAUNA)
    await control.async_look(NOW + 3 * MIN)
    devices.add(SAUNA, "heat", temperature=80, min_temp=40, max_temp=110, hvac_modes=["off", "heat"])
    _register(hass, SAUNA, "ny")
    shadow.raw = _sauna("tylo_sauna", control=False)
    await control.async_look(NOW + 4 * MIN)
    assert devices.writes() == [HEAT, OFF] and control.former == []


# ---------------------------------------------------------------------------------------------- what is stored


async def test_a_hold_stored_without_its_device_is_the_chosen_one_s(hass: HomeAssistant) -> None:
    """What 3.0.0b10 stored: a role alone."""
    devices = _bastu(hass, "heat")
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    old = {"helds": {"heat": {"person": "off", "written": "heat", "prior": None}}, "budget": {}, "run_key": None}
    control.sauna.restore(old)
    control.restore_former(None)
    shadow.sauna.set("hold", current=50.0, session=NOW + 5 * H)
    await control.async_look(NOW)
    assert devices.writes() == [OFF]
    # With no sauna chosen nothing says which it was: let go without a write.
    control, _shadow, _order = make_control(hass, {})
    control.sauna.restore(old)
    await control.async_look(NOW)
    assert devices.writes() == [OFF] and not control.holds_any() and control.former == []


async def test_a_broken_record_of_an_old_device_is_dropped(hass: HomeAssistant) -> None:
    control, _shadow, _order = make_control(hass, {})
    held = {"heat": {"person": "off", "written": "heat"}}
    for broken in (
        "x",
        [3, {}, {"kind": "bastu"}],
        [{"kind": "sauna", "since": "igår", "kept": {}}],
        [{"kind": "sauna", "since": NOW.isoformat(), "kept": {"helds": held}}],
        [{"kind": "pool", "since": NOW.isoformat(), "kept": {"heat_pump": {"helds": held, "device": {"how": "x"}}}}],
        [{"kind": "spa", "since": NOW.isoformat(), "kept": {"helds": held, "device": {"how": "balboa", "entities": {"entity_id": 3}}}}],
    ):
        control.restore_former(broken)
        await control.async_look(NOW)
        assert control.former == []


async def test_an_old_device_still_held_is_named_when_the_site_is_removed(hass: HomeAssistant, caplog: Any) -> None:
    devices, control, shadow = await _sauna_on(hass)
    devices.set(SAUNA, "unavailable")
    shadow.raw = {}
    await control.async_look(NOW + 5 * MIN)
    await control.async_save()
    await PoolSpaControl.async_remove_stored(hass, control.site.entry_id)
    said = caplog.text.split("set it back by hand: ", 1)[1]
    assert "heat" in said and SAUNA in said and "back to off" in said
