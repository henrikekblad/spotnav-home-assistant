"""A write that lands after SpotNav gave it up, on its way at a crash, or at Home Assistant's stop (`loads/hold.py`,
`loads/hold_part.py`): it is SpotNav's, never the person's, so the sauna's lock and longest run, the pool's interlock
and every hand-back apply to it. Every write goes to a fake service; nothing reaches a device."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.spotnav.loads.hold import LATE, OBSERVED_LATE, READ_BACK_LOCAL, Held
from custom_components.spotnav.loads.hold_part import STATE_CONTROLLED, STATE_PAUSED
from custom_components.spotnav.pool import control as pool_control

from .pool_spa_fakes import H, MIN, NOW, S, Devices, looks, make_control
from .test_pool_control import CIRC, _devices, _pool
from .test_spa_control import SAUNA, SPA, _balboa, _bastu, _sauna, _spa

HEAT, OFF = ("climate.set_hvac_mode", SAUNA, "heat"), ("climate.set_hvac_mode", SAUNA, "off")


async def _late_sauna(hass: HomeAssistant, **extra: Any) -> tuple[Devices, Any, Any]:
    """A sauna whose start was given up, and then lands at seven minutes."""
    devices = _bastu(hass)
    devices.ignore.add(SAUNA)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna", **extra))
    shadow.sauna.set("hold", current=22.0, session=NOW + 5 * H, max_on=90 * MIN)
    await looks(control, NOW, NOW + 6 * MIN)
    assert (control.sauna.part.state, control.sauna.part.reason) == (STATE_PAUSED, "no_read_back")
    assert devices.writes() == [HEAT] and not control.holds_any()
    devices.ignore.clear()
    devices.set(SAUNA, "heat")
    return devices, control, shadow


# ---------------------------------------------------------------------------------------------- the sauna


async def test_the_lock_turns_a_sauna_that_started_late_off(hass: HomeAssistant) -> None:
    devices, control, shadow = await _late_sauna(hass)
    await looks(control, NOW + 7 * MIN, NOW + 8 * MIN)
    assert control.sauna.part.state == STATE_CONTROLLED and control.sauna.part.held("heat").person == "off"
    assert devices.writes() == [HEAT], "the plan still wants it on: it goes on, as SpotNav's"
    shadow.sauna.set("hold", current=40.0, session=NOW + 5 * H, locked=True)
    await control.async_look(NOW + 9 * MIN)
    assert devices.writes() == [HEAT, OFF] and devices.state(SAUNA) == "off"


async def test_a_sauna_already_locked_when_its_start_lands_is_turned_off_at_once(hass: HomeAssistant) -> None:
    devices, control, shadow = await _late_sauna(hass)
    shadow.sauna.set("hold", current=40.0, session=NOW + 5 * H, locked=True)
    await control.async_look(NOW + 7 * MIN)
    assert devices.writes() == [HEAT, OFF] and devices.state(SAUNA) == "off"


async def test_a_sauna_that_started_late_never_runs_past_its_longest_run(hass: HomeAssistant) -> None:
    devices, control, _shadow = await _late_sauna(hass)
    await looks(control, NOW + 7 * MIN, NOW + (7 + 92) * MIN, MIN)
    assert devices.writes() == [HEAT, OFF] and control.sauna.part.reason == "max_on"


@pytest.mark.parametrize("how", ["no_session", "opt_out", "stale", "other_pause"])
async def test_a_sauna_that_started_late_with_nothing_to_keep_it_on_is_turned_off(hass: HomeAssistant, how: str) -> None:
    devices, control, shadow = await _late_sauna(hass)
    if how == "no_session":
        shadow.sauna.set("off", current=40.0, session=None)
    elif how == "opt_out":
        shadow.raw = _sauna("tylo_sauna", control=False)
    elif how == "stale":
        shadow.sauna.plan.made_at = NOW - 10 * H
    else:
        control.sauna.part.paused_reason = "foreign_change"
    await looks(control, NOW + 7 * MIN, NOW + 8 * MIN)
    assert devices.state(SAUNA) == "off" and devices.writes() == [HEAT, OFF]
    assert control.sauna.part.held("heat").person == "off"


async def test_a_start_that_lands_after_the_wait_is_the_person_s(hass: HomeAssistant) -> None:
    devices, control, _shadow = await _late_sauna(hass)
    devices.set(SAUNA, "off")
    await looks(control, NOW + 7 * MIN, NOW + LATE + 4 * MIN, MIN)
    devices.set(SAUNA, "heat")
    await looks(control, NOW + LATE + 5 * MIN, NOW + LATE + 20 * MIN, MIN)
    assert devices.writes() == [HEAT] and control.sauna.part.held("heat").person == "heat"


async def test_the_wait_starts_over_while_the_sauna_cannot_be_read(hass: HomeAssistant) -> None:
    devices, control, shadow = await _late_sauna(hass)
    devices.set(SAUNA, "unavailable")
    await looks(control, NOW + 7 * MIN, NOW + 3 * H, 5 * MIN)
    devices.set(SAUNA, "heat")
    shadow.sauna.set("hold", current=40.0, session=NOW + 5 * H, locked=True)
    await control.async_look(NOW + 3 * H + 5 * MIN)
    assert devices.writes() == [HEAT, OFF]


# ---------------------------------------------------------------------------------------------- a crash, and the stop


async def test_a_start_is_kept_before_it_is_sent_and_a_crash_does_not_make_it_the_person_s(
    hass: HomeAssistant, hass_storage: dict[str, Any]
) -> None:
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=22.0, session=NOW + 5 * H, max_on=90 * MIN)
    kept: list[Any] = []
    devices.ignore.add(SAUNA)

    async def call(data: Any) -> None:
        kept.append(hass_storage[pool_control.store_key("site_a")]["data"]["sauna"])
        devices.calls.append(HEAT)

    hass.services.async_register("climate", "set_hvac_mode", call)
    await control.async_look(NOW)
    assert "'late': 'heat'" in str(kept[0]) and "'person': 'off'" in str(kept[0])
    # A crash here: a new control reads what was kept, and the sauna turns out to be on and locked.
    devices = _bastu(hass, "heat")
    again, shadow2, _order = make_control(hass, _sauna("tylo_sauna"))
    again.sauna.restore(kept[0])
    shadow2.sauna.set("hold", current=40.0, session=NOW + 5 * H, locked=True)
    await again.async_look(NOW + MIN)
    assert devices.writes() == [OFF]


async def test_a_start_whose_store_fails_is_not_sent_but_a_hard_rule_s_off_is(hass: HomeAssistant, monkeypatch) -> None:
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))

    async def broken(_data: Any) -> None:
        raise TimeoutError  # slow or failing; a full disk is only logged by Home Assistant's store

    shadow.sauna.set("hold", current=22.0, session=NOW + 5 * H)
    with monkeypatch.context() as patch:
        patch.setattr(control._store, "async_save", broken)
        await looks(control, NOW, NOW + 2 * MIN)
        assert devices.calls == [] and control.sauna.part.budget.writes == {}
    await looks(control, NOW + 3 * MIN, NOW + 4 * MIN)
    assert devices.writes() == [HEAT]
    monkeypatch.setattr(control._store, "async_save", broken)
    shadow.sauna.set("hold", current=40.0, session=NOW + 5 * H, locked=True)
    await control.async_look(NOW + 5 * MIN)
    assert devices.writes() == [HEAT, OFF]


async def test_a_save_before_a_write_leaves_the_delayed_saves_working(hass: HomeAssistant) -> None:
    control, _shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    control.sauna.part.failures = 1
    control._save()
    assert control._save_pending
    assert await control.async_keep()
    assert not control._save_pending
    control.sauna.part.failures = 2
    control._save()
    assert control._save_pending


async def test_a_start_that_reads_back_during_the_stop_is_handed_back(hass: HomeAssistant) -> None:
    devices = _bastu(hass)
    devices.ignore.add(SAUNA)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    now = dt_util.utcnow()  # the stop waits on the real clock
    shadow.sauna.set("hold", current=22.0, session=now + 5 * H)
    await control.async_look(now)
    assert control.sauna.part.held("heat").pending is not None

    async def lands() -> None:
        await asyncio.sleep(0.3)
        devices.ignore.clear()
        devices.set(SAUNA, "heat")

    task = hass.async_create_task(lands())
    await control.async_shutdown()
    await task
    assert devices.state(SAUNA) == "off" and devices.writes() == [HEAT, OFF] and not control.holds_any()


async def test_a_sauna_found_on_after_a_crash_is_turned_off_however_long_it_took(hass: HomeAssistant) -> None:
    """Reviews 2 and 8: its run is not known, so it is handed back as one held at the stop is."""
    devices = _bastu(hass)
    devices.ignore.add(SAUNA)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=22.0, session=NOW + 20 * H)
    await control.async_look(NOW)
    stored = control.sauna.stored()
    devices = _bastu(hass, "heat")
    again, shadow2, _order = make_control(hass, _sauna("tylo_sauna"))
    again.sauna.restore(stored)
    shadow2.sauna.set("hold", current=70.0, session=NOW + 20 * H)
    await again.async_look(NOW + 10 * H)
    assert devices.writes() == [OFF] and devices.state(SAUNA) == "off"


async def test_another_load_s_slow_device_does_not_hold_the_sauna_s_hand_back_at_the_stop(hass: HomeAssistant) -> None:
    """Review 4: the spa's write never reads back; the sauna's start does, during the stop."""
    devices = _balboa(hass)
    devices.add(SAUNA, "off", temperature=80, current_temperature=22, min_temp=40, max_temp=110, hvac_modes=["off", "heat"])
    devices.ignore |= {SPA, SAUNA}
    control, shadow, _order = make_control(hass, {**_spa(), **_sauna("tylo_sauna")})
    now = dt_util.utcnow()
    shadow.sauna.set("hold", current=22.0, session=now + 5 * H)
    shadow.spa.set("heat", current=33.0)
    await control.async_look(now)
    assert any(held.pending for held in control.spa.part.helds.values())

    async def lands() -> None:
        await asyncio.sleep(0.3)
        devices.ignore.discard(SAUNA)
        devices.set(SAUNA, "heat")

    task = hass.async_create_task(lands())
    await control.async_shutdown()
    await task
    assert devices.state(SAUNA) == "off" and devices.writes(SAUNA)[-1] == OFF


# ---------------------------------------------------------------------------------------------- the panel


@pytest.mark.parametrize("ends", ["lock", "max_on", "session"])
async def test_a_sauna_whose_temperature_is_changed_at_the_panel_keeps_its_lock_and_longest_run(
    hass: HomeAssistant, ends: str
) -> None:
    """Review 5: the load is handed back, and what SpotNav started still ends; nothing is started or set any more."""
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    session = NOW + 5 * H
    shadow.sauna.set("hold", current=22.0, session=session, max_on=90 * MIN)
    await looks(control, NOW, NOW + 2 * MIN)
    control.sauna.part.held("setpoint").written = 80.0  # the dial's value is SpotNav's
    devices.set(SAUNA, temperature=90)
    await looks(control, NOW + 3 * MIN, NOW + 6 * MIN)
    assert control.sauna.part.state == "handed_back" and devices.state(SAUNA) == "heat", "it goes on: they are there"
    if ends == "lock":
        shadow.sauna.set("hold", current=60.0, session=session, max_on=90 * MIN, locked=True)
        await control.async_look(NOW + 7 * MIN)
    elif ends == "session":
        shadow.sauna.set("off", current=80.0, session=None)
        await control.async_look(NOW + 7 * MIN)
    else:
        await looks(control, NOW + 7 * MIN, NOW + 95 * MIN, MIN)
    assert devices.state(SAUNA) == "off" and control.sauna.part.state == "handed_back"
    shadow.sauna.set("hold", current=60.0, session=session, max_on=90 * MIN)
    await looks(control, NOW + 100 * MIN, NOW + 130 * MIN, MIN)
    assert [call for call in devices.writes() if call[0] == "climate.set_hvac_mode"] == [HEAT, OFF]
    assert devices.attr(SAUNA, "temperature") == 90, "their temperature stands"


# ---------------------------------------------------------------------------------------------- calls that fail


@pytest.mark.parametrize(("error", "late"), [(TimeoutError(), True), (RuntimeError("no answer"), True), (ServiceValidationError("no"), False)])
async def test_a_failed_call_may_show_late_but_a_refused_one_cannot(hass: HomeAssistant, error: Exception, late: bool) -> None:
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))
    shadow.sauna.set("hold", current=22.0, session=NOW + 5 * H)

    async def fails(_call: Any) -> None:
        raise error

    hass.services.async_register("climate", "set_hvac_mode", fails)
    await looks(control, NOW, NOW + 2 * MIN)
    held = control.sauna.part.held("heat")
    assert control.sauna.part.reason == "no_read_back" and (held.late == "heat") is late
    devices.set(SAUNA, "heat")
    await control.async_look(NOW + 3 * MIN)
    assert held.person == ("off" if late else "heat")


# ---------------------------------------------------------------------------------------------- the pool and the spa


async def test_a_circulation_that_starts_late_is_spotnav_s_and_handed_back(hass: HomeAssistant) -> None:
    devices = _devices(hass)
    devices.ignore.add(CIRC)
    control, shadow, _order = make_control(hass, _pool())
    shadow.pool_action("filter")
    await looks(control, NOW, NOW + 3 * MIN)
    assert control.pool.circ.reason == "no_read_back"
    devices.ignore.clear()
    devices.set(CIRC, "on")
    await looks(control, NOW + 4 * MIN, NOW + 5 * MIN)
    assert control.pool.circ.state == STATE_CONTROLLED and control.pool.circ.held("circulation").person == "off"
    shadow.raw = _pool(control_circulation=False, control_heat_pump=False)
    await looks(control, NOW + 6 * MIN, NOW + 20 * MIN)
    assert devices.state(CIRC) == "off" and not control.holds_any()


async def test_a_heat_pump_that_starts_late_without_circulation_is_turned_off_at_once(hass: HomeAssistant) -> None:
    devices = _devices(hass)
    control, shadow, _order = make_control(hass, _pool())
    pump = control.config().pool.heat_pump.entity_id  # type: ignore[union-attr]
    shadow.pool_action("heat")
    devices.ignore.add(pump)
    moment = NOW
    while not devices.writes(pump):
        await control.async_look(moment)
        moment += 30 * S
        assert moment < NOW + 20 * MIN
    await looks(control, moment, moment + 3 * MIN)
    assert control.pool.hp.reason == "no_read_back"
    devices.ignore.clear()
    devices.set(CIRC, "off")  # the water stopped meanwhile
    devices.set(pump, "heat")
    await control.async_look(moment + 4 * MIN)
    assert devices.state(pump) == "off" and devices.writes(pump)[-1][2] == "off"


async def test_a_spa_preset_that_shows_late_is_spotnav_s(hass: HomeAssistant) -> None:
    devices = _balboa(hass)
    devices.ignore.add(SPA)
    control, shadow, _order = make_control(hass, _spa())
    shadow.spa.set("heat", current=33.0)
    await looks(control, NOW, NOW + 4 * MIN)
    assert control.spa.part.reason == "no_read_back"
    devices.ignore.clear()
    devices.set(SPA, "heat", preset_mode="ready")
    await looks(control, NOW + 5 * MIN, NOW + 6 * MIN)
    assert control.spa.part.held("heat").person == "rest" and control.spa.part.state == STATE_CONTROLLED
    shadow.raw = _spa(control=False)
    await looks(control, NOW + 7 * MIN, NOW + 9 * MIN)
    assert devices.attr(SPA, "preset_mode") == "rest"


# ---------------------------------------------------------------------------------------------- the rules alone


def _given_up() -> Held:
    held = Held("heat")
    held.observe("off", NOW, READ_BACK_LOCAL)
    held.wrote("on", NOW)
    assert held.observe("off", NOW + READ_BACK_LOCAL, READ_BACK_LOCAL) == "failed"
    held.drop("off")
    return held


def test_another_value_or_a_gone_load_ends_the_wait_and_the_person_s_own_does_not() -> None:
    held = _given_up()
    assert held.observe("off", NOW + 3 * MIN, READ_BACK_LOCAL) is None and held.late == "on"
    assert held.observe("on", NOW + 4 * MIN, READ_BACK_LOCAL) == OBSERVED_LATE
    assert (held.person, held.written, held.late) == ("off", "on", None)
    held = _given_up()
    held.observe("auto", NOW + 3 * MIN, READ_BACK_LOCAL)
    assert held.late is None and held.observe("on", NOW + 4 * MIN, READ_BACK_LOCAL) is None and held.person == "on"
    held = _given_up()
    held.drop(None)
    assert held.late is None


def test_a_late_value_over_one_still_held_is_spotnav_s_after_a_restart() -> None:
    held = Held("setpoint")
    held.observe(80.0, NOW, READ_BACK_LOCAL)
    held.wrote(70.0, NOW)
    held.observe(70.0, NOW + S, READ_BACK_LOCAL)
    held.wrote(60.0, NOW + MIN)
    again = Held.from_stored("setpoint", held.stored())
    assert again.late == 60.0 and again.written == 70.0
    assert again.observe(60.0, NOW + 2 * MIN, READ_BACK_LOCAL) == OBSERVED_LATE
    assert (again.person, again.written) == (80.0, 60.0)
    assert Held.from_stored("x", {"late": ["on"]}).late is None and Held.from_stored("x", {}).late is None


def test_a_late_value_seen_while_spotnav_still_holds_it_ends_the_wait() -> None:
    """Review 1: a timed-out call lands before the next look and is handed back; the same value 40 minutes later is
    the person's."""
    held = Held("heat")
    held.observe("off", NOW, READ_BACK_LOCAL)
    held.written = "on"  # what a failed call leaves
    held.await_late("on", NOW)
    assert held.observe("on", NOW + S, READ_BACK_LOCAL) is None and held.late is None
    held.wrote("off", NOW + S, home=True)
    assert held.observe("off", NOW + 2 * S, READ_BACK_LOCAL) == "confirmed"
    assert held.observe("on", NOW + 40 * MIN, READ_BACK_LOCAL) is None and held.person == "on"


def test_the_time_counts_from_the_first_reading_after_a_restart() -> None:
    """Review 2: however long Home Assistant was down."""
    again = Held.from_stored("heat", _given_up().stored())
    assert again.observe("on", NOW + 30 * H, READ_BACK_LOCAL) == OBSERVED_LATE and again.person == "off"
    again = Held.from_stored("heat", _given_up().stored())
    again.observe("off", NOW + 30 * H, READ_BACK_LOCAL)
    again.observe("off", NOW + 30 * H + LATE, READ_BACK_LOCAL)
    assert again.late is None
