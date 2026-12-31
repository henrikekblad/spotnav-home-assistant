"""The heat settings' optional hot-water sensors on a pump without an adapter (`heat/hot_water_sensor.py`): the pump's
hot-water mode (a binary sensor) classifies the runs and keeps blocks off while on; a tank sensor feeds the tank rule;
both may be chosen, one of each kind; a reading that is missing or stale falls back to what holds without one."""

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


def test_an_older_entrys_single_sensor_reads_as_a_list_of_it() -> None:
    for entity_id, mode, tank in ((MODE, MODE, None), (TANK, None, TANK)):
        config = read_config({"hot_water_sensor": entity_id})
        assert config.hot_water_sensors == (entity_id,) and (config.mode_sensor, config.tank_sensor) == (mode, tank)
        assert config.as_dict()["hot_water_sensors"] == [entity_id] and config.as_dict()["hot_water_sensor"] == entity_id
        # Written back and read again: the same.
        assert read_config(config.as_dict()) == config
    # The list wins over the single id; the first of each kind is kept, anything else left out.
    both = read_config({"hot_water_sensors": [TANK, "switch.x", MODE, "sensor.other", "binary_sensor.other"], "hot_water_sensor": "sensor.z"})
    assert both.hot_water_sensors == (MODE, TANK)
    assert read_config({"hot_water_sensors": "nonsense"}).hot_water_sensors == ()
    assert read_config({}).hot_water_sensors == () and read_config({}).as_dict()["hot_water_sensor"] is None


def test_two_sensors_of_different_kinds_are_taken_and_two_of_one_kind_refused() -> None:
    def check(entity_id: str, role: str) -> bool | None:
        return {MODE: True, TANK: True, "binary_sensor.b": True, "sensor.t2": True, "sensor.cpu": False}.get(entity_id)

    now = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
    both, errors = apply_changes(HeatConfig(), {"hot_water_sensors": [TANK, MODE]}, now=now, check=check)
    assert not errors and both.hot_water_sensors == (MODE, TANK)
    assert both.as_dict()["hot_water_sensors"] == [MODE, TANK] and both.as_dict()["hot_water_sensor"] == MODE
    for value, code in (
        ([MODE, "binary_sensor.b"], "same_kind"),
        ([TANK, "sensor.t2"], "same_kind"),
        ([MODE, MODE], "duplicate"),
        ([MODE, TANK, "sensor.t2"], "too_many"),
        ([MODE, "sensor.cpu"], "wrong_kind"),
        ([MODE, "sensor.gone"], "entity_not_found"),
        ({"a": 1}, "invalid_value"),
    ):
        config, errors = apply_changes(both, {"hot_water_sensors": value}, now=now, check=check)
        assert [(error.field, error.code) for error in errors] == [("hot_water_sensors", code)] and config == both
    # One alone, or none.
    assert apply_changes(both, {"hot_water_sensors": [TANK]}, now=now, check=check)[0].hot_water_sensors == (TANK,)
    assert apply_changes(both, {"hot_water_sensors": []}, now=now, check=check)[0].hot_water_sensors == ()
    assert apply_changes(both, {"hot_water_sensors": None}, now=now, check=check)[0].hot_water_sensors == ()
    # A writer of a single sensor replaces both; a list under the single name is not its shape.
    assert apply_changes(both, {"hot_water_sensor": TANK}, now=now, check=check)[0].hot_water_sensors == (TANK,)
    assert apply_changes(both, {"hot_water_sensor": None}, now=now, check=check)[0].hot_water_sensors == ()
    errors = apply_changes(both, {"hot_water_sensor": [MODE, TANK]}, now=now, check=check)[1]
    assert [(error.field, error.code) for error in errors] == [("hot_water_sensor", "invalid_value")]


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


async def test_the_update_api_takes_one_of_each_kind_and_answers_both_shapes(hass: HomeAssistant, freezer) -> None:
    site = await pilot_site(hass, freezer)
    hass.states.async_set(MODE, "off")
    hass.states.async_set(TANK, "48.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set("sensor.vp_tank_top", "50.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    answer = await update(hass, api_version=1, site_id=site.entry_id, changes={"hot_water_sensors": [TANK, MODE]})
    config = answer["result"]["config"]
    # The list for the card; the single one (the mode) for a reader of one sensor.
    assert answer["result"]["ok"] and config["hot_water_sensors"] == [MODE, TANK] and config["hot_water_sensor"] == MODE
    bad = await update(
        hass, api_version=1, site_id=site.entry_id, changes={"hot_water_sensors": [TANK, "sensor.vp_tank_top"]},
        expected={"hot_water_sensors": [MODE, TANK]},
    )
    assert bad["result"]["field_errors"] == [{"field": "hot_water_sensors", "code": "same_kind"}]
    # What the caller last saw is compared: a stale list is a conflict.
    stale = await update(
        hass, api_version=1, site_id=site.entry_id, changes={"hot_water_sensors": [MODE]}, expected={"hot_water_sensors": [MODE]}
    )
    assert stale["result"]["error"] == "spotnav_conflict"


async def test_both_sensors_each_do_their_own_part(hass: HomeAssistant, freezer) -> None:
    now = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
    freezer.move_to(now)
    both = read_config({"hot_water_sensors": [MODE, TANK]})
    hass.states.async_set(MODE, "off")
    hass.states.async_set(TANK, "47.5", {"unit_of_measurement": "°C"})
    assert mode_now(hass, both, now) is False and tank_now(hass, both, now) == 47.5


async def test_a_low_tank_holds_blocks_while_the_mode_reads_off(hass: HomeAssistant, freezer) -> None:
    hass.states.async_set(MODE, "off")
    hass.states.async_set(TANK, "38.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    _site_, control, relay, now = await _running(hass, freezer, 0, 1, hot_water_sensors=[MODE, TANK])
    hass.states.async_set(MODE, "off", force_update=True)
    hass.states.async_set(TANK, "38.0", {"unit_of_measurement": "°C", "device_class": "temperature"}, force_update=True)
    assert control.shadow.hot_water.making_now() is False and control.shadow.hot_water.tank_c() == 38.0
    await control.async_look(now)
    assert relay.calls == [] and control.status()["reason"] == "hot_water_low"
    # The tank warm again: the mode on still keeps the block off; off, it starts.
    hass.states.async_set(TANK, "50.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    hass.states.async_set(MODE, "on")
    await control.async_look(now + MIN)
    assert relay.calls == [] and control.status()["reason"] == "hot_water"
    hass.states.async_set(MODE, "off")
    await control.async_look(now + 5 * MIN)
    assert relay.calls == ["on"]


async def test_the_readings_now_and_when_they_are_no_reading(hass: HomeAssistant, freezer) -> None:
    now = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
    freezer.move_to(now)
    mode, tank = HeatConfig(hot_water_sensors=(MODE,)), HeatConfig(hot_water_sensors=(TANK,))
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
