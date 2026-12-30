"""The heat settings' optional hot-water sensor on a pump without an adapter (`heat/hot_water_sensor.py`): the pump's
hot-water mode (a binary sensor) classifies the runs and keeps blocks off while on; a tank sensor feeds the tank rule;
a reading that is missing or stale falls back to what holds without one."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.heat.config import HeatConfig, apply_changes, read_config
from custom_components.spotnav.heat.hot_water_sensor import kind_of, mode_from_states, mode_now, tank_now
from custom_components.spotnav.heat.meter_split import DhwMode, levels, runs_with, split_day

from .test_heat_api import update
from .test_heat_control import MIN, _running
from .test_heat_meter_split import DAY, FIVE, villa_day
from .test_demand_site import pilot_site

pytestmark = pytest.mark.usefixtures("offline_relay")

MODE = "binary_sensor.vp_varmvatten"
TANK = "sensor.vp_tank"
H = timedelta(hours=1)


# ------------------------------------------------------------------------------------------------ pure


def test_the_kind_follows_the_domain() -> None:
    assert (kind_of(MODE), kind_of(TANK), kind_of(None), kind_of("switch.x")) == ("mode", "tank", None, None)


def test_the_modes_on_and_known_time_from_its_states() -> None:
    states = [(DAY - H, "off"), (DAY + H, "on"), (DAY + H + 20 * MIN, "off"), (DAY + 2 * H, "unavailable"), (DAY + 3 * H, "off")]
    mode = mode_from_states(states, DAY, DAY + 4 * H)
    assert mode.on == ((DAY + H, DAY + H + 20 * MIN),)
    assert mode.known == ((DAY, DAY + 2 * H), (DAY + 3 * H, DAY + 4 * H))


def test_the_mode_replaces_the_plateaus_where_it_read() -> None:
    day = villa_day()
    found = levels(day)
    plateaus = runs_with(day, found, None)
    assert len(plateaus) == 3
    # The mode read all day and was on once, at 12:00 for 20 minutes, during plain heating: that is the day's only
    # run, with the meter's energy over it; the three plateaus were the pump heating hard.
    mode = DhwMode(on=((DAY + 12 * H, DAY + 12 * H + 20 * MIN),), known=((DAY, DAY + 24 * H),))
    runs = runs_with(day, found, mode)
    assert [(run.start, run.end) for run in runs] == [(DAY + 12 * H, DAY + 12 * H + 20 * MIN)]
    assert abs(runs[0].kwh - sum(day[DAY + 12 * H + i * FIVE] for i in range(4)) / 12) < 1e-9
    split = split_day(day, DAY, DAY + 24 * H, mode)
    assert split.hot_water_kwh is not None and abs(split.hot_water_kwh - runs[0].kwh) < 1e-9
    # Where the mode did not read (from 07:00 on), the plateaus stand.
    partial = DhwMode(on=(), known=((DAY, DAY + 7 * H),))
    assert [run.start - DAY for run in runs_with(day, found, partial)] == [timedelta(hours=7, minutes=25), timedelta(hours=19, minutes=25)]
    # No mode: as before.
    assert split_day(day, DAY, DAY + 24 * H).hot_water_kwh == split_day(day, DAY, DAY + 24 * H, None).hot_water_kwh


def test_the_setting_is_judged() -> None:
    def check(entity_id: str, role: str) -> bool | None:
        return {MODE: True, TANK: True, "sensor.cpu": False}.get(entity_id)

    now = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
    set_, errors = apply_changes(HeatConfig(), {"hot_water_sensor": MODE}, now=now, check=check)
    assert not errors and set_.hot_water_sensor == MODE and set_.as_dict()["hot_water_sensor"] == MODE
    assert apply_changes(set_, {"hot_water_sensor": None}, now=now, check=check)[0].hot_water_sensor is None
    for value, code in (("switch.x", "wrong_kind"), ("sensor.cpu", "wrong_kind"), ("sensor.gone", "entity_not_found"), (3, "invalid_value")):
        _config, errors = apply_changes(HeatConfig(), {"hot_water_sensor": value}, now=now, check=check)
        assert [(error.field, error.code) for error in errors] == [("hot_water_sensor", code)]
    assert read_config({"hot_water_sensor": "switch.x"}).hot_water_sensor is None
    assert read_config({"hot_water_sensor": TANK}).hot_water_sensor == TANK


# ------------------------------------------------------------------------------------------------ the shell


async def test_the_update_api_takes_a_mode_or_a_temperature_sensor_only(hass: HomeAssistant, freezer) -> None:
    site = await pilot_site(hass, freezer)
    hass.states.async_set(MODE, "off")
    hass.states.async_set(TANK, "48.0", {"unit_of_measurement": "°C"})
    hass.states.async_set("sensor.cpu_load", "12", {"unit_of_measurement": "%"})
    for entity_id in (MODE, TANK):
        answer = await update(hass, api_version=1, site_id=site.entry_id, changes={"hot_water_sensor": entity_id})
        assert answer["result"]["ok"] and answer["result"]["config"]["hot_water_sensor"] == entity_id
    bad = await update(hass, api_version=1, site_id=site.entry_id, changes={"hot_water_sensor": "sensor.cpu_load"})
    assert bad["result"]["field_errors"] == [{"field": "hot_water_sensor", "code": "wrong_kind"}]


async def test_the_readings_now_and_when_they_are_no_reading(hass: HomeAssistant, freezer) -> None:
    now = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
    freezer.move_to(now)
    mode, tank = HeatConfig(hot_water_sensor=MODE), HeatConfig(hot_water_sensor=TANK)
    hass.states.async_set(MODE, "on")
    hass.states.async_set(TANK, "120", {"unit_of_measurement": "°F"})
    assert mode_now(hass, mode, now) is True and mode_now(hass, tank, now) is None
    assert tank_now(hass, tank, now) == pytest.approx(48.9, abs=0.05) and tank_now(hass, mode, now) is None
    # Stale or unavailable: no reading.
    assert mode_now(hass, mode, now + 3 * H) is None and tank_now(hass, tank, now + 40 * MIN) is None
    hass.states.async_set(MODE, "unavailable")
    assert mode_now(hass, mode, now) is None


async def test_no_block_while_the_pumps_hot_water_mode_is_on(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set(MODE, "on")
    _site_, control, relay, now = await _running(hass, freezer, 0, 1, hot_water_sensor=MODE)
    hass.states.async_set(MODE, "on", force_update=True)
    await control.async_look(now)
    assert relay.calls == [] and control.status()["reason"] == "hot_water"
    # Off: the block starts; on again just after the closing, it ends at once (the closing caught the run).
    hass.states.async_set(MODE, "off")
    await control.async_look(now + 5 * MIN)
    assert relay.calls == ["on"]
    hass.states.async_set(MODE, "on")
    await control.async_look(now + 7 * MIN)
    assert relay.calls == ["on", "off"] and control.status()["reason"] == "hot_water"


async def test_a_mode_sensor_that_does_not_read_falls_back_to_the_meter(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set(MODE, "unavailable")
    _site_, control, relay, now = await _running(hass, freezer, 0, 1, hot_water_sensor=MODE)
    # Without a reading the meter decides, as without a sensor (none here: no run seen), never "not making hot water"
    # on the sensor's word.
    assert control.shadow.hot_water.making_now() is False
    await control.async_look(now)
    assert relay.calls == ["on"]


async def test_a_tank_sensor_feeds_the_tank_rule(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set(TANK, "38.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    _site_, control, relay, now = await _running(hass, freezer, 0, 1, hot_water_sensor=TANK)
    hass.states.async_set(TANK, "38.0", {"unit_of_measurement": "°C", "device_class": "temperature"}, force_update=True)
    assert control.shadow.hot_water.tank_c() == 38.0
    await control.async_look(now)
    assert relay.calls == [] and control.status()["reason"] == "hot_water_low"
    # 42 °C is not enough to come back (45 °C is); unavailable is no tank: the tank rule as without a sensor.
    hass.states.async_set(TANK, "42.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    await control.async_look(now + MIN)
    assert relay.calls == [] and control.status()["reason"] == "hot_water_low"
    hass.states.async_set(TANK, "unavailable")
    assert control.shadow.hot_water.tank_c() is None
