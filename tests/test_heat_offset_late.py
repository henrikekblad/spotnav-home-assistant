"""SpotNav's lowered curve offset never becomes the household's own value (`heat/control.py`, the stored offset): a
lowering that lands late is put back as a relay's late closing is opened, one odd reading is neither the household's
value nor a value to lower from, a value someone set meanwhile is never written over, and an opening that does not
read back is not written without end. Every write goes to a fake number service in the test."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.const import CONF_HEAT, CONF_HEAT_OFFSET_HOME
from custom_components.spotnav.heat import paths
from custom_components.spotnav.heat.control import READ_BACK, HeatControl

from .test_heat_control_paths import NIBE, NIBE_A, NIBE_B, Pump, _nibe, _plan, _running

pytestmark = pytest.mark.usefixtures("offline_relay")

SEC = timedelta(seconds=1)
MIN = timedelta(minutes=1)
H = timedelta(hours=1)


class Looks:
    """Looks every 30 s from `at`, the plan made anew at each: `action` in the running hours while `planned`."""

    def __init__(self, control: HeatControl, at: datetime, action: str = "lower", freezer: Any = None) -> None:
        self.control, self.at, self.action, self.planned = control, at, action, True
        #: Where given, Home Assistant's own clock follows the looks (the stop reads that one).
        self.freezer = freezer

    async def look(self) -> None:
        if self.freezer is not None:
            self.freezer.move_to(self.at)
        _plan(self.control, self.at, {0: self.action, 1: self.action, 2: self.action} if self.planned else {})
        await self.control.async_look(self.at)

    async def go(self, for_: timedelta, step: timedelta = 30 * SEC) -> None:
        end = self.at + for_
        while self.at < end:
            self.at += step
            await self.look()

    def restart(self, kept: Any) -> None:
        self.control.halt()
        fresh = HeatControl(self.control.hass, self.control.shadow)
        fresh._restore(json.loads(json.dumps(kept)))  # noqa: SLF001
        fresh._loaded = True  # noqa: SLF001
        self.control = fresh


def _show(hass: HomeAssistant, value: float) -> None:
    hass.states.async_set(NIBE, str(value), dict(hass.states.get(NIBE).attributes))  # type: ignore[union-attr]


def _home(hass: HomeAssistant, site: Any) -> Any:
    return hass.config_entries.async_get_entry(site.entry_id).data.get(CONF_HEAT_OFFSET_HOME)  # type: ignore[union-attr]


async def _start(hass: HomeAssistant, freezer: Any, action: str = "lower") -> tuple[Any, Looks, Pump]:
    site, control, pump, now = await _running(hass, freezer, _nibe(hass, "0"), {})
    assert _home(hass, site) == {NIBE: 0.0}
    return site, Looks(control, now, action, freezer), pump


# ------------------------------------------------------------------------------------------------ a late lowering


@pytest.mark.parametrize("away", [8 * MIN, 40 * MIN])
async def test_a_lowering_that_lands_long_after_it_was_given_up_is_put_back(hass: HomeAssistant, freezer, away: timedelta) -> None:
    site, looks, pump = await _start(hass, freezer)
    pump.ignore.add(NIBE)
    await looks.look()
    await looks.go(READ_BACK + MIN)
    assert pump.calls == [(NIBE, -2.0), (NIBE, 0.0)] and not looks.control.held
    looks.planned = False
    await looks.go(away)
    pump.ignore.clear()
    _show(hass, -2.0)
    await looks.go(10 * MIN)
    assert pump.calls == [(NIBE, -2.0), (NIBE, 0.0), (NIBE, 0.0)] and pump.value(NIBE) == "0.0"
    assert _home(hass, site) == {NIBE: 0.0} and looks.control.offset_home is None


async def test_a_lowering_on_its_way_at_a_crash_is_put_back_when_it_lands_after_the_old_value_read(hass: HomeAssistant, freezer) -> None:
    site, looks, pump = await _start(hass, freezer)
    pump.ignore.add(NIBE)
    await looks.look()
    kept = looks.control._data()  # noqa: SLF001
    assert kept["held"] is True
    looks.restart(kept)
    looks.planned = False
    pump.ignore.clear()
    looks.at += 2 * MIN
    await looks.look()
    # The value found is written all the same: the old value it reads may be an old reading.
    assert pump.calls == [(NIBE, -2.0), (NIBE, 0.0)] and not looks.control.held
    await looks.go(30 * SEC)
    _show(hass, -2.0)
    await looks.go(10 * MIN)
    assert pump.calls == [(NIBE, -2.0), (NIBE, 0.0), (NIBE, 0.0)] and pump.value(NIBE) == "0.0"
    assert _home(hass, site) == {NIBE: 0.0}
    looks.control.halt()


async def test_a_restore_shown_and_dropped_is_written_again(hass: HomeAssistant, freezer) -> None:
    site, looks, pump = await _start(hass, freezer)
    await looks.look()
    await looks.go(50 * MIN, 5 * MIN)
    looks.planned = False
    await looks.go(30 * SEC)
    assert pump.calls == [(NIBE, -2.0), (NIBE, 0.0)]
    await looks.go(MIN)
    # The pump never took the restore: its next reading is the lowered value again.
    _show(hass, -2.0)
    await looks.go(10 * MIN)
    assert pump.calls == [(NIBE, -2.0), (NIBE, 0.0), (NIBE, 0.0)] and pump.value(NIBE) == "0.0"
    assert _home(hass, site) == {NIBE: 0.0}


# ------------------------------------------------------------------------------------------------ one odd reading


async def test_one_odd_reading_is_neither_lowered_from_nor_the_households_value(hass: HomeAssistant, freezer) -> None:
    site, looks, pump = await _start(hass, freezer)
    looks.planned = False
    await looks.go(MIN)
    looks.planned = True
    _show(hass, 5.0)
    await looks.go(30 * SEC)
    # The look that would lower reads 5: nothing is written from it.
    assert pump.calls == [] and _home(hass, site) == {NIBE: 0.0}
    assert "offset_unsettled" in [item.get("why") for item in looks.control.log]
    _show(hass, 0.0)
    await looks.go(30 * SEC)
    assert pump.calls == [(NIBE, -2.0)] and looks.control.snapshots[NIBE_A].found == 0.0
    await looks.go(50 * MIN, 5 * MIN)
    looks.planned = False
    await looks.go(10 * MIN)
    assert pump.calls == [(NIBE, -2.0), (NIBE, 0.0)] and _home(hass, site) == {NIBE: 0.0} and looks.control.offset_home is None


async def test_one_odd_reading_while_nothing_is_planned_asks_nothing(hass: HomeAssistant, freezer) -> None:
    site, looks, pump = await _start(hass, freezer)
    looks.planned = False
    await looks.go(MIN)
    _show(hass, 5.0)
    await looks.go(30 * SEC)
    assert looks.control.offset_home is None
    _show(hass, 0.0)
    await looks.go(5 * MIN)
    assert pump.calls == [] and _home(hass, site) == {NIBE: 0.0} and looks.control.offset_home is None


async def test_a_change_by_hand_that_stands_is_the_households_value_and_is_lowered_from(hass: HomeAssistant, freezer) -> None:
    site, looks, pump = await _start(hass, freezer)
    looks.planned = False
    await looks.go(MIN)
    _show(hass, 1.0)
    looks.planned = True
    await looks.go(30 * SEC)
    assert pump.calls == [] and _home(hass, site) == {NIBE: 0.0}
    await looks.go(MIN)
    assert _home(hass, site) == {NIBE: 1.0} and pump.calls == [(NIBE, -1.0)]


# ------------------------------------------------------------------------------------------------ someone else's value


@pytest.mark.parametrize("then", ["opt_out", "stop", "pause"])
async def test_a_value_set_by_hand_under_the_lowering_is_never_written_over(hass: HomeAssistant, freezer, then: str) -> None:
    site, looks, pump = await _start(hass, freezer)
    await looks.look()
    await looks.go(10 * MIN)
    assert pump.calls == [(NIBE, -2.0)] and looks.control.held
    _show(hass, 1.0)
    if then == "stop":
        await looks.control.async_shutdown()
    elif then == "opt_out":
        hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {**site.data[CONF_HEAT], "control_enabled": False}})
        await looks.go(2 * MIN)
    else:
        hass.states.async_set("sensor.vardagsrum", "19.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
        await looks.go(2 * MIN)
    assert pump.calls == [(NIBE, -2.0)] and pump.value(NIBE) == "1.0" and not looks.control.held
    assert looks.control._data()["held"] is False  # noqa: SLF001


async def test_a_value_set_by_hand_while_a_dropped_lowering_is_awaited_is_never_written_over(hass: HomeAssistant, freezer) -> None:
    site, looks, pump = await _start(hass, freezer)
    pump.ignore.add(NIBE)
    await looks.look()
    await looks.go(MIN)
    pump.ignore.clear()
    _show(hass, 1.0)
    await looks.go(10 * MIN)
    assert pump.calls == [(NIBE, -2.0)] and pump.value(NIBE) == "1.0" and not looks.control.held


@pytest.mark.parametrize("then", ["opt_out", "stop"])
async def test_one_odd_reading_at_the_hand_back_does_not_leave_the_lowering_standing(hass: HomeAssistant, freezer, then: str) -> None:
    # The look that would put the offset back reads 5 for once: nothing is written over it, but the lowered value
    # that reads again right after is still SpotNav's to put back.
    site, looks, pump = await _start(hass, freezer)
    await looks.look()
    await looks.go(10 * MIN)
    _show(hass, 5.0)
    if then == "stop":
        await looks.control.async_shutdown()
        assert pump.calls == [(NIBE, -2.0)]
        _show(hass, -2.0)
        looks.restart(looks.control._data())  # noqa: SLF001
        looks.planned = False
        looks.at += 3 * MIN
    else:
        hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {**site.data[CONF_HEAT], "control_enabled": False}})
        await looks.go(30 * SEC)
        assert pump.calls == [(NIBE, -2.0)]
        _show(hass, -2.0)
    await looks.go(2 * MIN)
    assert pump.calls == [(NIBE, -2.0), (NIBE, 0.0)] and pump.value(NIBE) == "0.0" and _home(hass, site) == {NIBE: 0.0}
    looks.control.halt()


async def test_a_value_set_by_hand_under_the_raise_is_never_written_over(hass: HomeAssistant, freezer) -> None:
    site, looks, pump = await _start(hass, freezer, "preheat")
    await looks.look()
    assert pump.calls == [(NIBE, 1.0)] and looks.control.raised and NIBE_B in looks.control.snapshots
    await looks.go(5 * MIN)
    _show(hass, 3.0)
    looks.planned = False
    await looks.go(2 * MIN)
    assert pump.calls == [(NIBE, 1.0)] and pump.value(NIBE) == "3.0" and not looks.control.raised


async def test_the_value_found_is_still_written_back_where_the_lowering_reads(hass: HomeAssistant, freezer) -> None:
    site, looks, pump = await _start(hass, freezer)
    await looks.look()
    await looks.go(10 * MIN)
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {**site.data[CONF_HEAT], "control_enabled": False}})
    await looks.go(MIN)
    assert pump.calls == [(NIBE, -2.0), (NIBE, 0.0)] and pump.value(NIBE) == "0.0"


# ------------------------------------------------------------------------------------------------ the day's writes


async def test_a_restore_that_never_reads_back_is_tried_ever_more_seldom_within_the_days_writes(hass: HomeAssistant, freezer) -> None:
    site, looks, pump = await _start(hass, freezer)
    await looks.look()
    await looks.go(50 * MIN, 5 * MIN)
    # The pump takes every write, but the number goes on showing the lowered value.
    pump.ignore.add(NIBE)
    looks.planned = False
    await looks.go(24 * H, MIN)
    restores = [value for _entity, value in pump.calls[1:]]
    assert set(restores) == {0.0} and 4 <= len(restores) <= paths.max_writes(NIBE_A) - 1
    assert looks.control.held
    # The first tries come soon, the later ones far apart.
    pump.calls.clear()
    await looks.go(5 * H, MIN)
    assert len(pump.calls) <= 1


# ------------------------------------------------------------------------------------------------ another path chosen


async def test_a_lowering_that_lands_after_another_path_was_chosen_is_put_back(hass: HomeAssistant, freezer) -> None:
    site, looks, pump = await _start(hass, freezer)
    pump.ignore.add(NIBE)
    await looks.look()
    await looks.go(READ_BACK + MIN)
    assert pump.calls == [(NIBE, -2.0), (NIBE, 0.0)]
    looks.planned = False
    pump.ignore.clear()
    hass.states.async_set("switch.vp_rele", "off")
    heat = {**site.data[CONF_HEAT], "control_path": "relay", "control_entity": "switch.vp_rele"}
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: heat})
    await looks.go(3 * MIN)
    assert looks.control.relay == "switch.vp_rele" and NIBE_A in looks.control.snapshots
    _show(hass, -2.0)
    await looks.go(2 * MIN)
    assert pump.calls == [(NIBE, -2.0), (NIBE, 0.0), (NIBE, 0.0)] and pump.value(NIBE) == "0.0"
    assert ("switch.vp_rele", "off") not in pump.calls
