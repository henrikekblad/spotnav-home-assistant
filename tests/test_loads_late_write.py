"""A write that lands after SpotNav gave it up, on its way at a crash, or at Home Assistant's stop (`loads/hold.py`,
`loads/hold_part.py`): it is SpotNav's, never the person's, so the sauna's lock and longest run, the pool's interlock
and every hand-back apply to it. Every write goes to a fake service; nothing reaches a device."""

from __future__ import annotations

import asyncio
from datetime import timedelta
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


async def test_what_cannot_be_kept_is_not_started_but_a_hard_rule_s_off_goes_out(hass: HomeAssistant, monkeypatch) -> None:
    devices = _bastu(hass)
    control, shadow, _order = make_control(hass, _sauna("tylo_sauna"))

    async def broken(_data: Any) -> None:
        raise OSError("disk full")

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
    assert Held.from_stored("x", {"late": "on", "late_until": "never"}).late is None
    assert Held.from_stored("x", {"late_until": (NOW + timedelta(hours=1)).isoformat()}).late_until is None
