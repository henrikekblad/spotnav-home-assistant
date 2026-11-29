"""The heat pump's hot water when a write is slow, lost or cut off by a crash (`heat/dhw_runtime.py`,
`heat/dhw_ledger.py`): a boost that shows after its read-back was given up is still SpotNav's (shed over the fuse,
backstopped), one odd "off" reading does not end it, every write is in the store before it is sent, and a pulse's
switch is owed an off until a look reads it off. `Pump` takes each command as told ("ok", "lost", "late", "raise",
"refuse"); nothing reaches a device."""

from __future__ import annotations

import asyncio
import copy
import json
from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import Context, HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util import dt as dt_util

from custom_components.spotnav.const import CONF_HEAT
from custom_components.spotnav.heat import dhw_runtime
from custom_components.spotnav.heat import runtime as heat_runtime
from custom_components.spotnav.heat.adapters import HEISHAMON, NIBE_F
from custom_components.spotnav.heat.dhw_ledger import SOURCE_PLAN
from custom_components.spotnav.loads.hold import LATE

from .test_heat_dhw_runtime import LUX, LUX_OPTIONS, _pump, _quick_read_back, _site, press, settle  # noqa: F401 - the autouse fixture
from .test_heat_dhw_safety import HEISHA, PULSE_SWITCH, _fuse, _live

pytestmark = pytest.mark.usefixtures("offline_relay")
MIN = timedelta(minutes=1)
OTHER = "switch.annan_puls"


class Pump:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.calls: list[tuple[str, str]] = []
        self.how: list[str] = []
        self.real: dict[str, str] = {}
        self.late: list[tuple[str, str]] = []
        self.failing = False
        #: Entities whose every command fails.
        self.stuck: set[str] = set()
        self.on_call: Any = None
        for domain, service in (("switch", "turn_on"), ("switch", "turn_off"), ("select", "select_option")):
            hass.services.async_register(domain, service, self._call)

    async def _call(self, call: ServiceCall) -> None:
        entity = call.data["entity_id"]
        if entity not in (LUX, HEISHA, PULSE_SWITCH, OTHER):
            return  # the pilot site's own devices
        value = {"turn_on": "on", "turn_off": "off"}.get(call.service) or str(call.data.get("option"))
        self.calls.append((entity, value))
        how = self.how.pop(0) if self.how else "ok"
        if how == "refuse":
            raise ServiceValidationError("not now")
        if entity in self.stuck:
            await asyncio.sleep(0)  # as a real call: it does not answer within the look that made it
        if how == "raise" or self.failing or entity in self.stuck:
            raise HomeAssistantError("no answer")
        if how == "lost":
            return
        if how == "late":
            self.late.append((entity, value))
            return
        self.show(entity, value)
        if self.on_call is not None:
            self.on_call(value)

    def show(self, entity: str, value: str) -> None:
        self.real[entity] = value
        old = self.hass.states.get(entity)
        self.hass.states.async_set(entity, value, {} if old is None else dict(old.attributes))

    def land(self) -> None:
        self.show(*self.late.pop(0))

    def values(self, entity: str) -> list[str]:
        return [value for called, value in self.calls if called == entity]


async def _look(hass: HomeAssistant, freezer: Any, hot_water: Any, at: Any) -> None:
    freezer.move_to(at)
    hot_water.tick(at)
    await settle(hass)


async def _over_the_fuse(hass: HomeAssistant, freezer: Any, monkeypatch: Any, hot_water: Any, at: Any, looks: int = 4) -> None:
    _fuse(monkeypatch, hot_water, "observing", {"l1": -2.0, "l2": 10.0, "l3": 10.0})
    for minute in range(looks):
        await _look(hass, freezer, hot_water, at + minute * MIN)


async def _planned(hass: HomeAssistant, freezer: Any, monkeypatch: Any, how: list[str]) -> tuple[Any, Pump, Any, Any]:
    """SpotNav's planned boost on a NIBE written at `at`, its command taken as `how` says."""
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    pump = Pump(hass)
    pump.how = list(how)
    await _look(hass, freezer, hot_water, at)
    assert len(pump.calls) == 1
    return hot_water, pump, at, controller


def _restarted(hass: HomeAssistant, monkeypatch: Any, controller: Any, kept: Any) -> Any:
    again = dhw_runtime.HotWater(hass, controller.heat_shadow)
    again.restore(json.loads(json.dumps(kept)))
    monkeypatch.setattr(again, "_meter_fresh", lambda _now: True)
    monkeypatch.setattr(again, "_meter_found", lambda: True)
    controller.heat_shadow.hot_water = again
    return again


# ---- a boost that shows late, or reads off once


@pytest.mark.parametrize("how", ["in_time", "after_the_read_back", "one_off_reading", "after_a_call_that_failed"])
async def test_spotnav_s_own_boost_is_shed_over_the_fuse_however_it_showed(
    hass: HomeAssistant, freezer: Any, monkeypatch: Any, how: str
) -> None:
    script = {"after_the_read_back": ["late"], "after_a_call_that_failed": ["raise"]}.get(how, [])
    hot_water, pump, at, _controller = await _planned(hass, freezer, monkeypatch, script)
    if how == "after_the_read_back":
        assert hot_water.ledger.last().read_back is False and hot_water.ledger.last().late is True
        freezer.move_to(at + timedelta(seconds=45))
        pump.land()
    elif how == "after_a_call_that_failed":
        assert hot_water.ledger.last().late is True
        freezer.move_to(at + timedelta(seconds=45))
        pump.show(LUX, "One time increase")
    started = pump.real[LUX]
    if how == "one_off_reading":
        hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
        await _look(hass, freezer, hot_water, at + MIN)
        assert hot_water.ledger.owner(LUX, at + MIN) is None
        hass.states.async_set(LUX, started, {"options": LUX_OPTIONS})
    await _look(hass, freezer, hot_water, at + 2 * MIN)
    assert hot_water.ledger.owner(LUX, at + 2 * MIN) == SOURCE_PLAN and hot_water.boost(at + 2 * MIN)["source"] == "plan"
    await _over_the_fuse(hass, freezer, monkeypatch, hot_water, at + 3 * MIN)
    assert pump.real[LUX] == "Off" and hot_water.shed_day is not None


async def test_a_boost_that_shows_after_the_hour_is_the_household_s(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    hot_water, pump, at, _controller = await _planned(hass, freezer, monkeypatch, ["lost"])
    assert hot_water.ledger.last().late is True
    freezer.move_to(at + LATE + 5 * MIN)
    pump.show(LUX, "One time increase")
    await _look(hass, freezer, hot_water, at + LATE + 6 * MIN)
    assert hot_water.ledger.owner(LUX, at + LATE + 6 * MIN) is None and hot_water.boost()["source"] == "user"
    await _over_the_fuse(hass, freezer, monkeypatch, hot_water, at + LATE + 7 * MIN)
    assert pump.real[LUX] == "One time increase", "the household's own boost is never shed"


async def test_a_refused_start_cannot_show_late(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    hot_water, pump, at, _controller = await _planned(hass, freezer, monkeypatch, ["refuse"])
    assert hot_water.ledger.last().read_back is False and hot_water.ledger.last().late is False
    freezer.move_to(at + 2 * MIN)
    pump.show(LUX, "3 hrs")
    await _look(hass, freezer, hot_water, at + 3 * MIN)
    assert hot_water.ledger.owner(LUX, at + 3 * MIN) is None
    await _over_the_fuse(hass, freezer, monkeypatch, hot_water, at + 4 * MIN)
    assert pump.real[LUX] == "3 hrs"


async def test_a_boost_the_household_starts_after_spotnav_s_ended_is_theirs(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    """Off at two looks, then on: a new boost, not the one SpotNav started."""
    hot_water, pump, at, _controller = await _planned(hass, freezer, monkeypatch, [])
    pump.show(LUX, "Off")
    await _look(hass, freezer, hot_water, at + 10 * MIN)
    await _look(hass, freezer, hot_water, at + 11 * MIN)
    pump.show(LUX, "3 hrs")
    await _look(hass, freezer, hot_water, at + 12 * MIN)
    assert hot_water.ledger.owner(LUX, at + 12 * MIN) is None
    await _over_the_fuse(hass, freezer, monkeypatch, hot_water, at + 13 * MIN)
    assert pump.real[LUX] == "3 hrs"


async def test_a_boost_that_cannot_be_read_for_a_while_is_still_spotnav_s(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    hot_water, pump, at, _controller = await _planned(hass, freezer, monkeypatch, [])
    started = pump.real[LUX]
    hass.states.async_set(LUX, "unavailable", {"options": LUX_OPTIONS})
    for minute in range(1, 6):
        await _look(hass, freezer, hot_water, at + minute * MIN)
    hass.states.async_set(LUX, started, {"options": LUX_OPTIONS})
    await _over_the_fuse(hass, freezer, monkeypatch, hot_water, at + 6 * MIN)
    assert pump.real[LUX] == "Off"


async def test_a_late_boost_is_still_spotnav_s_after_a_restart(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    hot_water, pump, at, controller = await _planned(hass, freezer, monkeypatch, ["late"])
    again = _restarted(hass, monkeypatch, controller, hot_water.stored())
    freezer.move_to(at + 5 * MIN)
    pump.land()
    await _look(hass, freezer, again, at + 6 * MIN)
    assert again.ledger.owner(LUX, at + 6 * MIN) == SOURCE_PLAN
    await _over_the_fuse(hass, freezer, monkeypatch, again, at + 7 * MIN)
    assert pump.real[LUX] == "Off"


@pytest.mark.parametrize("how", ["in_time", "after_the_read_back", "one_off_reading"])
async def test_the_button_s_unverified_boost_is_stopped_after_its_run_however_it_showed(
    hass: HomeAssistant, freezer: Any, monkeypatch: Any, how: str
) -> None:
    """HeishaMon's Force DHW is not known to end by itself: the backstop stops it."""
    _controller, hot_water, _at = await _live(hass, freezer, monkeypatch, _pump(HEISHAMON, HEISHA))
    hass.states.async_set(HEISHA, "off")
    pump = Pump(hass)
    pump.how = ["late"] if how == "after_the_read_back" else []
    site_id = next(entry.entry_id for entry in hass.config_entries.async_entries("spotnav") if entry.data.get("heat") is not None)
    assert (await press(hass, "start", site_id=site_id))["result"]["ok"] is True
    started = hot_water.ledger.last().at
    if pump.late:
        freezer.move_to(started + timedelta(seconds=45))
        pump.land()
    hot_water.run_len = timedelta(minutes=30)
    for minute in range(1, 120):
        if how == "one_off_reading" and minute in (5, 6):
            hass.states.async_set(HEISHA, "off" if minute == 5 else "on")
        await _look(hass, freezer, hot_water, started + minute * MIN)
    assert pump.real[HEISHA] == "off" and pump.values(HEISHA) == ["on", "off"]


# ---- kept before it is sent


@pytest.mark.parametrize("crash", ["after_the_save", "right_after_the_write"])
async def test_a_boost_that_landed_before_a_crash_is_spotnav_s_at_the_next_start(
    hass: HomeAssistant, freezer: Any, monkeypatch: Any, hass_storage: dict[str, Any], crash: str
) -> None:
    """Home Assistant is killed when the write has landed: what its store holds then is all the next start knows."""
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    shadow = controller.heat_shadow
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    pump = Pump(hass)
    key = heat_runtime.store_key(shadow.site.entry_id)
    await shadow._store.async_save(shadow._data())  # noqa: SLF001 - what an earlier minute stored
    kept: dict[str, Any] = {}
    pump.on_call = lambda _value: kept.update(copy.deepcopy(hass_storage[key]["data"]))
    await _look(hass, freezer, hot_water, at)
    assert pump.real[LUX] != "Off"
    if crash == "after_the_save":
        await shadow._store.async_save(shadow._data())  # noqa: SLF001
        kept = copy.deepcopy(hass_storage[key]["data"])
    again = _restarted(hass, monkeypatch, controller, kept["hot_water"])
    assert again.ledger.used_on(at.astimezone(again.zone).date(), again.zone, SOURCE_PLAN) == 1, "the day's budget"
    await _look(hass, freezer, again, at + 2 * MIN)
    assert again.ledger.owner(LUX, at + 2 * MIN) == SOURCE_PLAN
    await _over_the_fuse(hass, freezer, monkeypatch, again, at + 3 * MIN)
    assert pump.real[LUX] == "Off" and len(pump.calls) == 2


async def test_a_boost_that_cannot_be_kept_is_not_sent(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    controller, hot_water, at = await _live(hass, freezer, monkeypatch, _pump(NIBE_F, LUX))
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    pump = Pump(hass)

    async def full_disk(_data: Any) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(controller.heat_shadow._store, "async_save", full_disk)  # noqa: SLF001
    await _look(hass, freezer, hot_water, at)
    assert pump.calls == [] and hot_water.ledger.last().read_back is False and hot_water.ledger.last().late is False
    site_id = next(entry.entry_id for entry in hass.config_entries.async_entries("spotnav") if entry.data.get("heat") is not None)
    await press(hass, "start", site_id=site_id)
    assert pump.calls == [] and hot_water.boost()["state"] == "failed"


async def test_a_pulse_cut_off_by_a_crash_is_opened_at_the_next_start(
    hass: HomeAssistant, freezer: Any, monkeypatch: Any, hass_storage: dict[str, Any]
) -> None:
    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=PULSE_SWITCH)
    shadow, hot_water = controller.heat_shadow, controller.heat_shadow.hot_water
    hass.states.async_set(PULSE_SWITCH, "off")
    pump = Pump(hass)
    key = heat_runtime.store_key(shadow.site.entry_id)
    await shadow._store.async_save(shadow._data())  # noqa: SLF001
    kept: dict[str, Any] = {}

    def crash(value: str) -> None:
        if value == "on":
            kept.update(copy.deepcopy(hass_storage[key]["data"]))
            pump.how = ["lost"] * 5  # nothing more of this Home Assistant's reaches the switch

    pump.on_call = crash
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    assert pump.real[PULSE_SWITCH] == "on" and list(kept["hot_water"]["pulse_owed"]) == [PULSE_SWITCH]
    pump.how, pump.on_call = [], None
    again = dhw_runtime.HotWater(hass, shadow)
    again.restore(json.loads(json.dumps(kept["hot_water"])))
    shadow.hot_water = again
    await again.async_start()
    assert pump.real[PULSE_SWITCH] == "off"


# ---- a pulse's switch left on


async def _pulsed_and_left_on(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> tuple[Any, Any, Pump, Any]:
    """The pulse's on reached the switch and its off was lost."""
    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=PULSE_SWITCH)
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_set(PULSE_SWITCH, "off")
    pump = Pump(hass)
    pump.how = ["ok", "lost"]
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    assert pump.values(PULSE_SWITCH) == ["on", "off"] and pump.real[PULSE_SWITCH] == "on"
    return site, controller, pump, hot_water.ledger.last().at


@pytest.mark.parametrize("away", [0, 5, 12, 90])
async def test_a_pulse_switch_left_on_is_opened_however_long_it_was_away(
    hass: HomeAssistant, freezer: Any, monkeypatch: Any, away: int
) -> None:
    _site_entry, controller, pump, now = await _pulsed_and_left_on(hass, freezer, monkeypatch)
    hot_water = controller.heat_shadow.hot_water
    if away:
        hass.states.async_set(PULSE_SWITCH, "unavailable")
    for minute in range(1, away + 4):
        if away and minute == away:
            hass.states.async_set(PULSE_SWITCH, "on")
        await _look(hass, freezer, hot_water, now + minute * MIN)
    assert pump.real[PULSE_SWITCH] == "off" and pump.values(PULSE_SWITCH) == ["on", "off", "off"]
    assert hot_water.pulse_owed == {}


async def test_a_pulse_switch_left_on_is_opened_after_another_input_is_chosen(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    site, controller, pump, now = await _pulsed_and_left_on(hass, freezer, monkeypatch)
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_set(OTHER, "on")
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {**site.data[CONF_HEAT], "hot_water_entity": OTHER}})
    await hass.async_block_till_done()
    for minute in range(1, 5):
        await _look(hass, freezer, hot_water, now + minute * MIN)
    assert pump.real[PULSE_SWITCH] == "off"
    # The new input was found on and never pulsed: a load, never turned off.
    assert pump.values(OTHER) == [] and hass.states.get(OTHER).state == "on"


async def test_a_pulse_switch_whose_off_keeps_failing_is_opened_when_it_takes_one(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    """Every off fails for over two hours: tried at each look for two hours, then every ten minutes."""
    _site_entry, controller, pump, now = await _pulsed_and_left_on(hass, freezer, monkeypatch)
    hot_water = controller.heat_shadow.hot_water
    pump.failing = True
    for minute in range(1, 121):
        await _look(hass, freezer, hot_water, now + minute * MIN)
    first = pump.values(PULSE_SWITCH).count("off")
    assert first >= 120
    for minute in range(121, 241):
        await _look(hass, freezer, hot_water, now + minute * MIN)
    offs = pump.values(PULSE_SWITCH).count("off") - first
    assert 11 <= offs <= 13, f"{offs} offs in the third and fourth hour"
    pump.failing = False
    for minute in range(241, 252):
        await _look(hass, freezer, hot_water, now + minute * MIN)
    assert pump.real[PULSE_SWITCH] == "off"


async def test_a_pulse_switch_owed_its_off_is_opened_after_a_restart(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    """Left on, away at the restart, and another input chosen meanwhile: the kept record still opens it."""
    site, controller, pump, now = await _pulsed_and_left_on(hass, freezer, monkeypatch)
    kept = controller.heat_shadow.hot_water.stored()
    hass.states.async_set(PULSE_SWITCH, "unavailable")
    hass.states.async_set(OTHER, "off")
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: {**site.data[CONF_HEAT], "hot_water_entity": OTHER}})
    await hass.async_block_till_done()
    again = dhw_runtime.HotWater(hass, controller.heat_shadow)
    again.restore(json.loads(json.dumps(kept)))
    controller.heat_shadow.hot_water = again
    await again.async_start()
    hass.states.async_set(PULSE_SWITCH, "on")
    for minute in range(20, 24):
        await _look(hass, freezer, again, now + minute * MIN)
    assert pump.real[PULSE_SWITCH] == "off" and pump.values(OTHER) == []


async def test_a_pulse_switch_removed_from_home_assistant_is_not_written(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    _site_entry, controller, pump, now = await _pulsed_and_left_on(hass, freezer, monkeypatch)
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_remove(PULSE_SWITCH)
    for minute in range(1, 10):
        await _look(hass, freezer, hot_water, now + minute * MIN)
    assert pump.values(PULSE_SWITCH) == ["on", "off"]


def test_a_record_of_3_0_0b10_loads_and_the_new_keys_are_optional(hass: HomeAssistant) -> None:
    at = dt_util.utcnow()
    old = {"entity_id": LUX, "value": "One time increase", "at": at.isoformat(), "source": "plan", "read_back": True, "ended": None, "found_off": False}
    hot_water = dhw_runtime.HotWater(hass, None)  # type: ignore[arg-type]
    hot_water.restore({"ledger": [old]})
    assert hot_water.pulse_owed == {} and hot_water.ledger.last().late is False
    assert hot_water.ledger.owner(LUX, at) == SOURCE_PLAN
    hot_water.restore({"ledger": [{**old, "late": True}], "pulse_owed": {PULSE_SWITCH: at.isoformat(), "bad": 3}})
    assert hot_water.pulse_owed == {PULSE_SWITCH: at} and hot_water.ledger.last().late is True


# ---- review of 57fe8316


async def test_a_pulse_switch_that_never_reads_off_does_not_hold_up_the_fuse_shed(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    """A switch owed its off from an input chosen before keeps failing, while SpotNav's boost on the pump's own
    entity is over the fuse."""
    hot_water, pump, at, _controller = await _planned(hass, freezer, monkeypatch, [])
    hass.states.async_set(PULSE_SWITCH, "on")
    hot_water.pulse_owed[PULSE_SWITCH] = at
    pump.stuck.add(PULSE_SWITCH)
    await _over_the_fuse(hass, freezer, monkeypatch, hot_water, at + 3 * MIN)
    assert pump.real[LUX] == "Off", "the boost stays on over the fuse while the stuck switch is tried"
    assert pump.values(PULSE_SWITCH).count("off") >= 3


async def test_one_stuck_pulse_switch_does_not_hold_up_another(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    _site_entry, controller, pump, now = await _pulsed_and_left_on(hass, freezer, monkeypatch)
    hot_water = controller.heat_shadow.hot_water
    pump.stuck.add(PULSE_SWITCH)
    hass.states.async_set(OTHER, "on")
    hot_water.pulse_owed[OTHER] = now
    for minute in range(2, 5):
        await _look(hass, freezer, hot_water, now + minute * MIN)
    assert pump.real.get(OTHER) == "off" and hot_water.pulse_owed.keys() == {PULSE_SWITCH}


async def test_a_boost_the_household_starts_right_after_spotnav_s_run_is_over_is_theirs(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    """SpotNav's boost ends by itself after its run of 30 minutes and the backstop's wait; one look reads off and a
    person starts one within two minutes."""
    hot_water, pump, at, _controller = await _planned(hass, freezer, monkeypatch, [])
    hot_water.run_len = timedelta(minutes=30)
    await _look(hass, freezer, hot_water, at + 49 * MIN)
    pump.show(LUX, "Off")
    await _look(hass, freezer, hot_water, at + 50 * MIN)
    pump.show(LUX, "3 hrs")
    await _look(hass, freezer, hot_water, at + 51 * MIN)
    assert hot_water.ledger.owner(LUX, at + 51 * MIN) is None and hot_water.boost()["source"] == "user"
    await _over_the_fuse(hass, freezer, monkeypatch, hot_water, at + 52 * MIN)
    assert pump.real[LUX] == "3 hrs"


async def test_a_stop_of_spotnav_s_own_that_shows_slowly_is_no_odd_reading(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    """The fuse shed's stop takes two looks to show; a person's boost right after it is theirs."""
    hot_water, pump, at, _controller = await _planned(hass, freezer, monkeypatch, [])
    pump.how = ["late"]
    _fuse(monkeypatch, hot_water, "observing", {"l1": -2.0, "l2": 10.0, "l3": 10.0})
    minute = 1
    while len(pump.calls) == 1:
        await _look(hass, freezer, hot_water, at + minute * MIN)
        minute += 1
    _fuse(monkeypatch, hot_water, "observing", {"l1": 20.0, "l2": 20.0, "l3": 20.0})
    await _look(hass, freezer, hot_water, at + minute * MIN)
    assert pump.real[LUX] != "Off" and len(pump.calls) == 2
    pump.land()
    await _look(hass, freezer, hot_water, at + (minute + 1) * MIN)
    pump.show(LUX, "3 hrs")
    await _look(hass, freezer, hot_water, at + (minute + 2) * MIN)
    assert hot_water.ledger.owner(LUX, at + (minute + 2) * MIN) is None and hot_water.boost()["source"] == "user"


async def test_a_look_while_a_pulse_is_being_kept_does_not_end_what_its_switch_is_owed(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    """A look reads the switch off after the pulse was noted and before its on is sent. The off is then lost and the
    switch is away for 12 minutes."""
    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=PULSE_SWITCH)
    shadow, hot_water = controller.heat_shadow, controller.heat_shadow.hot_water
    hass.states.async_set(PULSE_SWITCH, "off")
    pump = Pump(hass)
    pump.how = ["ok", "lost"]
    keep = shadow.async_keep

    async def looked_at_meanwhile() -> bool:
        await asyncio.sleep(0)
        hot_water.tick(dt_util.utcnow())
        return await keep()

    monkeypatch.setattr(shadow, "async_keep", looked_at_meanwhile)
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    assert pump.real[PULSE_SWITCH] == "on"
    now = hot_water.ledger.last().at
    hass.states.async_set(PULSE_SWITCH, "unavailable")
    for minute in range(1, 16):
        if minute == 12:
            hass.states.async_set(PULSE_SWITCH, "on")
        await _look(hass, freezer, hot_water, now + minute * MIN)
    assert pump.real[PULSE_SWITCH] == "off"


# ---- a pulse's on that lands late


async def _pulse(hass: HomeAssistant, freezer: Any, monkeypatch: Any, *, seen: bool) -> tuple[Any, Pump, Any]:
    """A pulse from the button. Not `seen`: its on did not show when it was sent (kept in `pump.late`); a look then
    reads the switch off."""
    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=PULSE_SWITCH)
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_set(PULSE_SWITCH, "off")
    pump = Pump(hass)
    pump.how = [] if seen else ["late"]
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    now = hot_water.ledger.last().at
    await _look(hass, freezer, hot_water, now + MIN)
    assert hass.states.get(PULSE_SWITCH).state == "off" and hot_water.pulse_owed == {}
    return hot_water, pump, now


async def _on_at(hass: HomeAssistant, freezer: Any, hot_water: Any, now: Any, minute: int, *, by_user: bool = False) -> None:
    """The switch reads on from `minute` after the pulse; looks for five minutes."""
    freezer.move_to(now + minute * MIN)
    hass.states.async_set(PULSE_SWITCH, "on", context=Context(user_id="someone") if by_user else None)
    for later in range(minute + 1, minute + 6):
        await _look(hass, freezer, hot_water, now + later * MIN)


@pytest.mark.parametrize("minute", [5, 12, 55])
async def test_an_on_within_the_hour_after_a_pulse_whose_on_was_never_seen_is_the_pulse_s(
    hass: HomeAssistant, freezer: Any, monkeypatch: Any, minute: int
) -> None:
    hot_water, pump, now = await _pulse(hass, freezer, monkeypatch, seen=False)
    await _on_at(hass, freezer, hot_water, now, minute)
    assert hass.states.get(PULSE_SWITCH).state == "off" and pump.values(PULSE_SWITCH) == ["on", "off", "off"]


@pytest.mark.parametrize("minute", [5, 12])
async def test_an_on_after_a_pulse_that_was_seen_on_and_off_is_the_person_s_at_once(
    hass: HomeAssistant, freezer: Any, monkeypatch: Any, minute: int
) -> None:
    hot_water, pump, now = await _pulse(hass, freezer, monkeypatch, seen=True)
    assert hot_water.pulse_unseen == {}
    await _on_at(hass, freezer, hot_water, now, minute)
    assert hass.states.get(PULSE_SWITCH).state == "on" and pump.values(PULSE_SWITCH) == ["on", "off"]


async def test_a_user_s_own_on_is_theirs_also_after_a_pulse_never_seen(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    hot_water, pump, now = await _pulse(hass, freezer, monkeypatch, seen=False)
    await _on_at(hass, freezer, hot_water, now, 12, by_user=True)
    assert hass.states.get(PULSE_SWITCH).state == "on" and pump.values(PULSE_SWITCH) == ["on", "off"]
    assert hot_water.pulse_unseen == {}


async def test_an_on_after_a_pulse_whose_run_read_back_is_the_person_s(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    hot_water, pump, now = await _pulse(hass, freezer, monkeypatch, seen=False)
    hot_water.ledger.update(hot_water.ledger.last(), read_back=True)
    await _on_at(hass, freezer, hot_water, now, 12)
    assert hass.states.get(PULSE_SWITCH).state == "on" and pump.values(PULSE_SWITCH) == ["on", "off"]


async def test_an_on_over_an_hour_after_a_pulse_never_seen_is_the_person_s(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    hot_water, pump, now = await _pulse(hass, freezer, monkeypatch, seen=False)
    await _on_at(hass, freezer, hot_water, now, 65)
    assert hass.states.get(PULSE_SWITCH).state == "on" and pump.values(PULSE_SWITCH) == ["on", "off"]


async def test_a_pulse_never_seen_counts_for_one_late_on_only(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    hot_water, pump, now = await _pulse(hass, freezer, monkeypatch, seen=False)
    await _on_at(hass, freezer, hot_water, now, 12)
    assert hass.states.get(PULSE_SWITCH).state == "off"
    await _on_at(hass, freezer, hot_water, now, 25)
    assert hass.states.get(PULSE_SWITCH).state == "on" and pump.values(PULSE_SWITCH) == ["on", "off", "off"]


async def test_the_pulse_never_seen_is_kept_over_a_restart(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    hot_water, pump, now = await _pulse(hass, freezer, monkeypatch, seen=False)
    again = dhw_runtime.HotWater(hass, hot_water.shadow)
    again.restore(json.loads(json.dumps(hot_water.stored())))
    hot_water.shadow.hot_water = again
    await _on_at(hass, freezer, again, now, 12)
    assert hass.states.get(PULSE_SWITCH).state == "off"


# ---- review of 23aca8f6


async def test_an_odd_off_reading_between_the_run_s_end_and_the_backstop_does_not_lose_the_backstop(
    hass: HomeAssistant, freezer: Any, monkeypatch: Any
) -> None:
    """HeishaMon's Force DHW from the button, a run of 30 minutes: one look reads off at minute 35, before the
    backstop's stop at 45."""
    _controller, hot_water, _at = await _live(hass, freezer, monkeypatch, _pump(HEISHAMON, HEISHA))
    hass.states.async_set(HEISHA, "off")
    pump = Pump(hass)
    site_id = next(entry.entry_id for entry in hass.config_entries.async_entries("spotnav") if entry.data.get("heat") is not None)
    assert (await press(hass, "start", site_id=site_id))["result"]["ok"] is True
    started = hot_water.ledger.last().at
    hot_water.run_len = timedelta(minutes=30)
    for minute in range(1, 120):
        if minute in (35, 36):
            hass.states.async_set(HEISHA, "off" if minute == 35 else "on")
        await _look(hass, freezer, hot_water, started + minute * MIN)
    assert pump.real[HEISHA] == "off" and pump.values(HEISHA) == ["on", "off"]


async def test_a_pulse_whose_on_and_off_show_after_the_call_returned_was_seen(hass: HomeAssistant, freezer: Any, monkeypatch: Any) -> None:
    """A relay that reports its state a moment after the call answers: on, then off, both after the write. An on by
    hand 12 minutes later is the person's."""
    site, controller = await _site(hass, freezer, monkeypatch, hot_water_entity=PULSE_SWITCH)
    hot_water = controller.heat_shadow.hot_water
    hass.states.async_set(PULSE_SWITCH, "off")
    pump = Pump(hass)
    pump.how = ["late", "lost"]
    freezer.tick(timedelta(seconds=5))
    assert (await press(hass, "start", site_id=site.entry_id))["result"]["ok"] is True
    now = hot_water.ledger.last().at
    assert hot_water.pulse_unseen == {PULSE_SWITCH: now}
    freezer.tick(timedelta(seconds=1))
    pump.land()
    freezer.tick(timedelta(seconds=2))
    pump.show(PULSE_SWITCH, "off")
    await _look(hass, freezer, hot_water, now + MIN)
    assert hot_water.pulse_unseen == {} and hot_water.pulse_owed == {}
    await _on_at(hass, freezer, hot_water, now, 12)
    assert hass.states.get(PULSE_SWITCH).state == "on" and pump.values(PULSE_SWITCH) == ["on", "off"]


async def test_a_stop_of_spotnav_s_own_that_never_took_does_not_make_its_boost_the_household_s(
    hass: HomeAssistant, freezer: Any, monkeypatch: Any
) -> None:
    """The fuse shed's stop is answered and dropped. Ten minutes later one look reads off: still SpotNav's boost."""
    hot_water, pump, at, _controller = await _planned(hass, freezer, monkeypatch, [])
    hot_water.run_len = timedelta(minutes=60)
    pump.how = ["lost"]
    _fuse(monkeypatch, hot_water, "observing", {"l1": -2.0, "l2": 10.0, "l3": 10.0})
    minute = 1
    while len(pump.calls) == 1:
        await _look(hass, freezer, hot_water, at + minute * MIN)
        minute += 1
    _fuse(monkeypatch, hot_water, "observing", {"l1": 20.0, "l2": 20.0, "l3": 20.0})
    started = pump.real[LUX]
    for later in range(minute, minute + 10):
        await _look(hass, freezer, hot_water, at + later * MIN)
    hass.states.async_set(LUX, "Off", {"options": LUX_OPTIONS})
    await _look(hass, freezer, hot_water, at + (minute + 10) * MIN)
    hass.states.async_set(LUX, started, {"options": LUX_OPTIONS})
    await _look(hass, freezer, hot_water, at + (minute + 11) * MIN)
    assert hot_water.ledger.owner(LUX, at + (minute + 11) * MIN) == SOURCE_PLAN
    await _over_the_fuse(hass, freezer, monkeypatch, hot_water, at + (minute + 12) * MIN)
    assert pump.real[LUX] == "Off"
