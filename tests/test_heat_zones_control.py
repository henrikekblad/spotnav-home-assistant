"""SpotNav setting the zones' thermostats on the pilot's site (`heat/zones_control.py`): behind each zone's opt-in,
relative to the person's own setpoint, read back, never against someone else's change, blocked by an automation that
steers the thermostat, and the person's value written back on every exit, at the stop and at the next start. Every
write goes to a fake climate service in the test; nothing reaches a device."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall

from custom_components.spotnav.const import CONF_HEAT
from custom_components.spotnav.heat.shadow_rule import BandHour
from custom_components.spotnav.heat import zones_control as zones_module
from custom_components.spotnav.heat.zones_control import ZonesControl
from custom_components.spotnav.runtime import site_controller_for

from .test_demand_site import pilot_site

pytestmark = pytest.mark.usefixtures("offline_relay")

FLOOR = "climate.badrum"
OUTDOOR = "sensor.ute"
MIN = timedelta(minutes=1)
H = timedelta(hours=1)


class Thermostat:
    """A fake climate entity: records each setpoint written and shows it unless told to ignore calls."""

    def __init__(self, hass: HomeAssistant, entity_id: str = FLOOR, setpoint: float = 22.0, current: float = 22.0) -> None:
        self.hass = hass
        self.entity_id = entity_id
        self.calls: list[float] = []
        self.ignore = False
        self.mode = "heat"
        self.attributes: dict[str, Any] = {
            "temperature": setpoint,
            "current_temperature": current,
            "supported_features": 1,
            "target_temp_step": 0.5,
            "min_temp": 5,
            "max_temp": 35,
            "hvac_modes": ["heat", "off"],
        }
        self.show()
        if not hass.services.has_service("climate", "set_temperature"):
            hass.services.async_register("climate", "set_temperature", self._set)

    def show(self) -> None:
        self.hass.states.async_set(self.entity_id, self.mode, self.attributes)

    async def _set(self, call: ServiceCall) -> None:
        self.calls.append(call.data["temperature"])
        if not self.ignore:
            self.attributes = {**self.attributes, "temperature": call.data["temperature"]}
            self.show()

    def set_by_hand(self, value: float) -> None:
        self.attributes = {**self.attributes, "temperature": value}
        self.show()

    @property
    def setpoint(self) -> float:
        return self.hass.states.get(self.entity_id).attributes["temperature"]  # type: ignore[union-attr]


async def _site(hass: HomeAssistant, freezer: Any, *, control: bool = True, **heat: Any) -> tuple[Any, Any, Thermostat]:
    site = await pilot_site(hass, freezer)
    thermostat = Thermostat(hass)
    hass.states.async_set(OUTDOOR, "4.0", {"unit_of_measurement": "°C", "device_class": "temperature"})
    config = {"outdoor_sensor": OUTDOOR, "zones": [{"entity_id": FLOOR, "offset_c": 0.0, "control": control}], **heat}
    hass.config_entries.async_update_entry(site, data={**site.data, CONF_HEAT: config})
    controller = site_controller_for(hass, site.entry_id)
    assert controller is not None
    await hass.async_block_till_done()
    return site, controller, thermostat


def _plan(zones: ZonesControl, now: datetime, actions: dict[int, str]) -> None:
    """The heat plan made now: the hours from the running one with their actions, the rest normal."""
    current = now.replace(minute=0, second=0, microsecond=0)
    shadow = zones.shadow
    shadow.first_plan = shadow.plan = [
        BandHour(current + h * H, actions.get(h, "normal"), 21.0, "dear_hour", 100.0) for h in range(-2, 12)
    ]
    shadow.made_at = now


async def _running(hass: HomeAssistant, freezer: Any, actions: dict[int, str], **site: Any) -> tuple[Any, ZonesControl, Thermostat, datetime]:
    """A site whose zone's data has been good for ten minutes, at a whole hour."""
    entry, controller, thermostat = await _site(hass, freezer, **site)
    zones: ZonesControl = controller.zones_control
    now = controller.demand.now().replace(minute=0, second=0, microsecond=0) + H
    _plan(zones, now - 11 * MIN, actions)
    await zones.async_look(now - 11 * MIN)
    _plan(zones, now, actions)
    return entry, zones, thermostat, now


async def test_nothing_is_written_without_the_zone_s_opt_in(hass: HomeAssistant, freezer) -> None:
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"}, control=False)
    for minute in range(0, 30, 5):
        await zones.async_look(now + minute * MIN)
    assert thermostat.calls == [] and zones.status(FLOOR) is None


async def test_a_lowering_is_relative_to_the_person_s_value_read_back_and_handed_back(hass: HomeAssistant, freezer) -> None:
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    await zones.async_look(now)
    assert thermostat.calls == [21.0] and thermostat.setpoint == 21.0
    await zones.async_look(now + MIN)
    status = zones.status(FLOOR)
    assert status is not None
    assert (status["state"], status["home_c"], status["held_c"], status["check"]) == ("running", 22.0, 21.0, "passed")
    assert status["until"] == (now + 2 * H).isoformat()
    # The plan's two hours, then the person's value back: one write each way.
    await zones.async_look(now + 90 * MIN)
    assert thermostat.calls == [21.0]
    await zones.async_look(now + 2 * H + MIN)
    assert thermostat.calls == [21.0, 22.0] and thermostat.setpoint == 22.0
    await zones.async_look(now + 2 * H + 2 * MIN)
    assert zones.status(FLOOR)["held_c"] is None  # type: ignore[index]
    # The lowering is counted in the forecast once its power is known.
    zones.kw[FLOOR] = 1.0
    assert zones.forecast_delta(now + 2 * H + 3 * MIN)


async def test_the_night_and_away_and_a_pre_heat_follow_the_person_s_value(hass: HomeAssistant, freezer) -> None:
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "night", 1: "away", 2: "preheat"}, night={"on": True, "delta_c": 1.5})
    await zones.async_look(now)
    await zones.async_look(now + H)
    await zones.async_look(now + 2 * H)
    assert thermostat.calls == [20.5, 19.0, 22.5]


async def test_a_hand_change_wins_and_is_the_person_s_new_value(hass: HomeAssistant, freezer) -> None:
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    await zones.async_look(now)
    await zones.async_look(now + MIN)
    thermostat.set_by_hand(23.0)
    await zones.async_look(now + 2 * MIN)
    assert zones.status(FLOOR)["state"] == "waiting"  # type: ignore[index]
    await zones.async_look(now + 4 * MIN)
    status = zones.status(FLOOR)
    assert status is not None and (status["reason"], status["home_c"], status["held_c"]) == ("foreign_change", 23.0, None)
    assert status["paused_until"] is not None
    # Nothing written back, nothing more the rest of the day.
    await zones.async_look(now + 30 * MIN)
    assert thermostat.calls == [21.0] and thermostat.setpoint == 23.0
    # Holding nothing, a hand change is simply the person's value.
    zones.zones[FLOOR].paused_until = None
    thermostat.set_by_hand(21.5)
    _plan(zones, now + 3 * H, {})
    await zones.async_look(now + 3 * H)
    assert zones.status(FLOOR)["home_c"] == 21.5  # type: ignore[index]


async def test_the_mode_leaving_heat_writes_nothing_and_the_person_s_value_comes_back_when_it_heats_again(hass: HomeAssistant, freezer) -> None:
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    await zones.async_look(now)
    await zones.async_look(now + MIN)
    thermostat.mode = "off"
    thermostat.show()
    for minute in range(2, 40, 5):
        await zones.async_look(now + minute * MIN)
    status = zones.status(FLOOR)
    # Paused for the day, nothing written while off, and SpotNav's 21 is not taken for the person's value.
    assert status is not None and (status["reason"], status["home_c"], status["held_c"]) == ("foreign_change", 22.0, 21.0)
    assert status["paused_until"] is not None and thermostat.calls == [21.0]
    # The stop writes nothing to a thermostat that is off either: it stays kept for the next start.
    await zones.async_shutdown()
    assert thermostat.calls == [21.0] and zones.holds_any()
    zones._closed = False  # noqa: SLF001 - looked at again by hand
    # Heating again and still showing SpotNav's value: the person's value is written back.
    thermostat.mode = "heat"
    thermostat.show()
    await zones.async_look(now + 45 * MIN)
    await zones.async_look(now + 46 * MIN)
    status = zones.status(FLOOR)
    assert thermostat.calls == [21.0, 22.0] and status is not None and (status["home_c"], status["held_c"]) == (22.0, None)


async def test_a_setpoint_changed_while_the_mode_is_off_is_left_and_is_the_person_s(hass: HomeAssistant, freezer) -> None:
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    await zones.async_look(now)
    await zones.async_look(now + MIN)
    thermostat.mode = "off"
    thermostat.show()
    await zones.async_look(now + 2 * MIN)
    thermostat.set_by_hand(19.0)
    await zones.async_look(now + 3 * MIN)
    await zones.async_look(now + 5 * MIN)
    thermostat.mode = "heat"
    thermostat.show()
    await zones.async_look(now + 6 * MIN)
    status = zones.status(FLOOR)
    assert thermostat.calls == [21.0] and thermostat.setpoint == 19.0
    assert status is not None and (status["home_c"], status["held_c"]) == (19.0, None)


async def test_the_person_s_value_lost_on_its_way_back_is_never_taken_for_written_nor_let_go(hass: HomeAssistant, freezer) -> None:
    """A pre-heat is half a degree above the person's value, one step of this thermostat: a write back that is lost
    leaves the thermostat a step from the person's value. That is no read-back, SpotNav's value never becomes the
    person's, and the write is tried again until it takes."""
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "preheat"})
    await zones.async_look(now)
    await zones.async_look(now + MIN)
    assert thermostat.calls == [22.5] and zones.status(FLOOR)["held_c"] == 22.5  # type: ignore[index]
    thermostat.ignore = True
    moment = now + H + MIN
    await zones.async_look(moment)
    assert thermostat.calls == [22.5, 22.0]
    # Looked at for an hour and a half: tried again, three times at once and then every half hour; still held.
    for step in range(1, 180):
        await zones.async_look(moment + step * MIN / 2)
        status = zones.status(FLOOR)
        assert status is not None and (status["home_c"], status["held_c"]) == (22.0, 22.5), step
    tries = thermostat.calls.count(22.0)
    assert 4 <= tries <= 7 and set(thermostat.calls) == {22.5, 22.0}
    # The thermostat takes writes again: the next try puts the person's value back.
    thermostat.ignore = False
    for step in range(180, 260):
        await zones.async_look(moment + step * MIN / 2)
    status = zones.status(FLOOR)
    assert thermostat.setpoint == 22.0 and status is not None and (status["home_c"], status["held_c"]) == (22.0, None)


async def test_turning_the_opt_in_off_writes_the_person_s_value_back(hass: HomeAssistant, freezer) -> None:
    entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    await zones.async_look(now)
    heat = dict(entry.data[CONF_HEAT])
    heat["zones"] = [{"entity_id": FLOOR, "offset_c": 0.0, "control": False}]
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HEAT: heat})
    await zones.async_look(now + MIN)
    assert thermostat.calls == [21.0, 22.0]


async def test_a_write_not_read_back_fails_the_check_and_writes_the_person_s_value(hass: HomeAssistant, freezer) -> None:
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    thermostat.ignore = True
    await zones.async_look(now)
    await zones.async_look(now + 2 * MIN)
    status = zones.status(FLOOR)
    assert status is not None and (status["state"], status["reason"], status["check"]) == ("waiting", "check_failed", "failed")
    # It still reads the person's value: nothing to put back. Nothing more until the switch is turned off and on.
    await zones.async_look(now + 10 * MIN)
    assert thermostat.calls == [21.0]


async def test_an_automation_that_steers_the_thermostat_blocks_its_control(hass: HomeAssistant, freezer) -> None:
    from custom_components.spotnav.heat import zones_control as module
    from custom_components.spotnav.heat.automations import SteeringAutomation

    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    await zones.async_look(now)
    found = [SteeringAutomation("automation.pris", "Pris", (FLOOR,))]
    original = module.steering_automations
    module.steering_automations = lambda _hass, ids: found if FLOOR in ids else []  # type: ignore[assignment]
    try:
        await zones.async_look(now + MIN)
    finally:
        module.steering_automations = original  # type: ignore[assignment]
    status = zones.status(FLOOR)
    assert status is not None and status["reason"] == "automation" and status["automation"]["name"] == "Pris"
    assert thermostat.calls == [21.0, 22.0]


async def test_the_zone_is_set_back_at_the_stop_and_at_the_next_start(hass: HomeAssistant, freezer) -> None:
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    await zones.async_look(now)
    await zones.async_look(now + MIN)
    await zones.async_shutdown()
    assert thermostat.calls == [21.0, 22.0] and not zones.holds_any()
    # A stop that could not set it back: the next start does, where it still reads SpotNav's value.
    kept = {"zones": {FLOOR: {"home_c": 22.0, "written_c": 21.0, "action": "lower"}}}
    thermostat.set_by_hand(21.0)
    fresh = ZonesControl(hass, zones.shadow, zones.control)
    fresh.restore(kept)
    fresh._started = True  # noqa: SLF001 - started without its timer
    await fresh.async_look(now + 5 * MIN)
    assert thermostat.calls[-1] == 22.0
    # One someone else set meanwhile is left, and is the person's.
    thermostat.set_by_hand(20.0)
    other = ZonesControl(hass, zones.shadow, zones.control)
    other.restore(kept)
    other._started = True  # noqa: SLF001
    calls = len(thermostat.calls)
    await other.async_look(now + 6 * MIN)
    assert len(thermostat.calls) == calls and other.zones[FLOOR].home_c == 20.0


async def test_no_lowering_in_a_cold_zone_nor_on_a_stale_plan(hass: HomeAssistant, freezer) -> None:
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    thermostat.attributes["current_temperature"] = 21.0
    thermostat.show()
    await zones.async_look(now)
    assert thermostat.calls == [] and zones.status(FLOOR)["reason"] == "zone_cold"  # type: ignore[index]
    thermostat.attributes["current_temperature"] = 22.0
    thermostat.show()
    zones.shadow.made_at = now - 3 * H
    await zones.async_look(now + MIN)
    assert thermostat.calls == [] and zones.status(FLOOR)["reason"] == "stale"  # type: ignore[index]


async def test_the_zones_state_is_kept_in_the_heat_control_s_store(hass: HomeAssistant, freezer) -> None:
    _entry, zones, _thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    await zones.async_look(now)
    data = zones.control._data()  # noqa: SLF001 - what the store keeps
    assert data["zones"]["zones"][FLOOR]["written_c"] == 21.0 and data["zones"]["zones"][FLOOR]["home_c"] == 22.0


async def test_the_zones_are_set_back_at_the_stop_at_the_same_time(hass: HomeAssistant, freezer, monkeypatch) -> None:
    """A slow thermostat does not hold up the others: each zone's set-back starts at once and keeps its own bound."""
    living = "climate.vardagsrum"
    zones_config = [{"entity_id": FLOOR, "offset_c": 0.0, "control": True}, {"entity_id": living, "offset_c": 0.0, "control": True}]
    _entry, zones, floor, now = await _running(hass, freezer, {0: "lower", 1: "lower"}, zones=zones_config)
    other = Thermostat(hass, living)
    by_id = {FLOOR: floor, living: other}

    async def route(call: ServiceCall) -> None:
        await by_id[call.data["entity_id"]]._set(call)  # noqa: SLF001

    hass.services.async_remove("climate", "set_temperature")
    hass.services.async_register("climate", "set_temperature", route)
    await zones.async_look(now)
    await zones.async_look(now + MIN)
    assert floor.setpoint == 21.0 and other.setpoint == 21.0

    # Each call waits until both have started: one after the other, the first would time out and stay held.
    started: list[str] = []
    both = asyncio.Event()

    async def gated(call: ServiceCall) -> None:
        started.append(call.data["entity_id"])
        if len(started) == 2:
            both.set()
        await both.wait()
        await route(call)

    monkeypatch.setattr(zones_module, "CALL_TIMEOUT_S", 0.5)
    hass.services.async_remove("climate", "set_temperature")
    hass.services.async_register("climate", "set_temperature", gated)
    await zones.async_shutdown()
    assert sorted(started) == sorted(by_id)
    assert floor.setpoint == 22.0 and other.setpoint == 22.0 and not zones.holds_any()


async def test_a_zone_s_power_is_read_from_its_power_sensor_beside_an_energy_one(hass: HomeAssistant, freezer, monkeypatch) -> None:
    from custom_components.spotnav.site import heat_zones
    from custom_components.spotnav.site.heat_zones import DeviceSensor

    _entry, zones, _thermostat, _now = await _running(hass, freezer, {})
    sensors = [
        DeviceSensor("sensor.golv_energi", "energy", "kWh", "total_increasing"),
        DeviceSensor("sensor.golv_effekt", "power", "W", "measurement"),
    ]
    monkeypatch.setattr(heat_zones, "device_sensors", lambda _hass, _entity: ("device", sensors))
    hass.states.async_set("sensor.golv_effekt", "450", {"unit_of_measurement": "W"})
    assert zones._zone_power_w(FLOOR) == 450.0  # noqa: SLF001
    hass.states.async_set("sensor.golv_effekt", "0.5", {"unit_of_measurement": "kW"})
    assert zones._zone_power_w(FLOOR) == 500.0  # noqa: SLF001


async def test_the_effect_check_needs_two_looks_in_a_row(hass: HomeAssistant, freezer) -> None:
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    thermostat.attributes = {**thermostat.attributes, "hvac_action": "heating"}
    thermostat.show()
    await zones.async_look(now)
    await zones.async_look(now + MIN)
    zone = zones.zones[FLOOR]
    assert zone.effect is not None
    # One idle look, then heating again: not passed.
    for step, action in enumerate(("idle", "heating", "idle", "idle"), start=2):
        thermostat.attributes = {**thermostat.attributes, "hvac_action": action}
        thermostat.show()
        await zones.async_look(now + step * MIN)
        if step < 5:
            assert zone.check is None, step
    assert zone.check is not None and zone.check["result"] == "passed"


async def test_another_channel_s_fall_does_not_pass_the_effect_check(hass: HomeAssistant, freezer) -> None:
    """The meter on the zone's device falls (another channel's load stopped) while the thermostat still says it heats:
    no pass; past the grace, two looks without the effect fail it."""
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    readings = iter([800.0] + [100.0] * 100)
    zones._zone_power_w = lambda _entity: next(readings)  # type: ignore[method-assign]  # noqa: SLF001
    thermostat.attributes = {**thermostat.attributes, "hvac_action": "heating"}
    thermostat.show()
    await zones.async_look(now)
    await zones.async_look(now + MIN)
    zone = zones.zones[FLOOR]
    assert zone.effect is not None and zone.effect["by"] == "power"
    for step in range(2, 8):
        await zones.async_look(now + step * MIN)
    assert zone.check is None
    for step in range(12, 16):
        await zones.async_look(now + step * MIN)
    assert zone.check is not None and zone.check["result"] == "failed"


async def test_a_thermostat_that_refuses_the_setpoint_is_paused_for_the_day_not_written_again(
    hass: HomeAssistant, freezer
) -> None:
    """SEM #1396/#1409: a thermostat whose integration refuses `set_temperature` (a validation error every time) gets
    one write, then the zone is paused to the next local day: no write every look, and the card does not say lowered."""
    from homeassistant.exceptions import ServiceValidationError

    _entry, zones, thermostat, now = await _running(hass, freezer, {h: "lower" for h in range(0, 6)})

    async def refuse(call: ServiceCall) -> None:
        thermostat.calls.append(call.data["temperature"])
        raise ServiceValidationError("temperature not accepted in this mode")

    hass.services.async_register("climate", "set_temperature", refuse)
    for minute in range(0, 5 * 60, 1):
        await zones.async_look(now + minute * MIN)
    assert thermostat.calls == [21.0], "one write: the check's, failed, and none after it"
    status = zones.status(FLOOR)
    assert status is not None
    assert (status["state"], status["reason"], status["check"]) == ("waiting", "check_failed", "failed")
    assert status["held_c"] is None and thermostat.setpoint == 22.0


async def test_a_thermostat_that_refuses_after_its_check_passed_is_paused_to_the_next_day(
    hass: HomeAssistant, freezer
) -> None:
    from homeassistant.exceptions import ServiceValidationError

    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 2: "lower", 3: "lower", 4: "lower"})
    for minute in range(0, 70, 1):
        zones.shadow.made_at = now + minute * MIN  # the plan made again every hour, the same
        await zones.async_look(now + minute * MIN)
    assert thermostat.calls == [21.0, 22.0] and zones.status(FLOOR)["check"] == "passed"  # type: ignore[index]

    async def refuse(call: ServiceCall) -> None:
        thermostat.calls.append(call.data["temperature"])
        raise ServiceValidationError("temperature not accepted in this mode")

    hass.services.async_register("climate", "set_temperature", refuse)
    for minute in range(70, 5 * 60, 1):
        zones.shadow.made_at = now + minute * MIN
        await zones.async_look(now + minute * MIN)
    assert thermostat.calls == [21.0, 22.0, 21.0], "one refused write, never retried within the day"
    status = zones.status(FLOOR)
    assert status is not None
    assert (status["state"], status["reason"]) == ("waiting", "no_read_back") and status["paused_until"] is not None
    assert status["held_c"] is None and thermostat.setpoint == 22.0


async def test_a_thermostat_in_auto_mode_is_never_written(hass: HomeAssistant, freezer) -> None:
    """A NIBE climate reads `auto` unless its room sensor is in use, and refuses a bare setpoint there: SpotNav writes
    only in `heat` mode, so it sends nothing and never shows a lowering."""
    _entry, zones, thermostat, now = await _running(hass, freezer, {h: "lower" for h in range(0, 6)})
    thermostat.mode = "auto"
    thermostat.attributes = {**thermostat.attributes, "hvac_modes": ["auto", "heat", "off"]}
    thermostat.show()
    for minute in range(0, 3 * 60, 5):
        await zones.async_look(now + minute * MIN)
    assert thermostat.calls == []
    status = zones.status(FLOOR)
    assert status is None or status.get("held_c") is None


# ---- a write shown late


async def _late(hass: HomeAssistant, freezer: Any, *, checked: bool) -> tuple[Any, ZonesControl, Thermostat, datetime, float]:
    """A lowering the thermostat takes but does not show within `READ_BACK`: when it was written, and the value."""
    plan = {0: "lower", 2: "lower", 3: "lower"} if checked else {0: "lower", 1: "lower"}
    entry, zones, thermostat, now = await _running(hass, freezer, plan)
    at = now
    if checked:  # a prompt lowering first: the check passes, and the next lowering is two hours on
        for minute in range(0, 130):
            at = now + minute * MIN
            zones.shadow.made_at = at
            thermostat.ignore = minute >= 100
            await zones.async_look(at)
            if len(thermostat.calls) == 3:
                break
        assert thermostat.calls == [21.0, 22.0, 21.0] and zones.status(FLOOR)["check"] == "passed"  # type: ignore[index]
    else:
        thermostat.ignore = True
        await zones.async_look(at)
        assert thermostat.calls == [21.0]
    return entry, zones, thermostat, at, thermostat.calls[-1]


async def _look(zones: ZonesControl, at: datetime, *seconds: int) -> None:
    for second in seconds:
        zones.shadow.made_at = at + timedelta(seconds=second)
        await zones.async_look(at + timedelta(seconds=second))


@pytest.mark.parametrize("checked", [False, True])
async def test_a_write_shown_late_is_never_the_person_s_value_and_is_set_back(hass: HomeAssistant, freezer, checked: bool) -> None:
    """A cloud thermostat takes the write and shows it after SpotNav has stopped waiting: the person's value is
    written back, and the next day's lowering is from it (not one degree further down)."""
    _entry, zones, thermostat, at, value = await _late(hass, freezer, checked=checked)
    before = list(thermostat.calls)
    await _look(zones, at, 30, 60, 91)
    status = zones.status(FLOOR)
    assert status is not None and (status["home_c"], status["held_c"], thermostat.setpoint) == (22.0, None, 22.0)
    assert thermostat.calls == before, "it still reads the person's value: nothing to write back yet"
    thermostat.ignore = False
    thermostat.set_by_hand(value)  # shown late, with no user behind it
    await _look(zones, at, 120, 150, 180, 600)
    status = zones.status(FLOOR)
    assert status is not None and (status["home_c"], status["held_c"], thermostat.setpoint) == (22.0, None, 22.0)
    assert thermostat.calls == [*before, 22.0] and status["state"] == "waiting"
    # The next day: a zone that had passed its check lowers from the person's own value again.
    day = at + 24 * H
    _plan(zones, day, {0: "lower", 1: "lower"})
    for minute in range(-15, 5):
        await _look(zones, day, minute * 60)
    assert thermostat.calls[len(before) + 1 :] == ([21.0] if checked else [])
    assert zones.status(FLOOR)["home_c"] == 22.0  # type: ignore[index]


async def test_a_thermostat_that_shows_its_writes_slowly_is_waited_for_the_next_time(hass: HomeAssistant, freezer) -> None:
    """A cloud thermostat (Daikin) whose write shows only after two and a half minutes: the first lowering is handed
    back as a late write, the time it took is learnt and kept, and the next day's lowering, shown as slowly, holds."""
    entry, zones, thermostat, at, value = await _late(hass, freezer, checked=True)
    before = list(thermostat.calls)
    await _look(zones, at, 30, 60, 91)
    thermostat.ignore = False
    thermostat.set_by_hand(value)  # shown at 150 s
    await _look(zones, at, 150, 180)
    assert thermostat.calls == [*before, 22.0] and zones.zones[FLOOR].show == timedelta(seconds=150)
    kept = await zones.control.async_keep()
    assert kept
    assert zones.zones[FLOOR].stored()["show_s"] == 150.0
    assert zones_module.ZoneState.from_stored(FLOOR, zones.zones[FLOOR].stored()).show == timedelta(seconds=150)

    day = at + 24 * H
    _plan(zones, day, {0: "lower", 1: "lower"})
    thermostat.ignore = True
    for minute in range(-15, 1):
        await _look(zones, day, minute * 60)
    assert thermostat.calls[-1] == 21.0 and thermostat.setpoint == 22.0
    written = len(thermostat.calls)
    await _look(zones, day, 30, 60, 90, 120)
    assert zones.zones[FLOOR].pending is not None, "still waited for past READ_BACK"
    thermostat.set_by_hand(21.0)  # shown at 150 s again
    await _look(zones, day, 150, 180, 600)
    status = zones.status(FLOOR)
    assert status is not None and (status["state"], status["held_c"]) == ("running", 21.0)
    assert len(thermostat.calls) == written, "nothing handed back"


def test_a_write_shown_within_the_read_back_teaches_nothing_and_the_wait_is_bounded() -> None:
    zone = zones_module.ZoneState(FLOOR)
    zone.shown_after(timedelta(seconds=40))
    assert zone.show is None and zone.read_back() == zones_module.READ_BACK
    # A write shown long after (a cloud outage, not a slow thermostat) teaches nothing.
    zone.shown_after(timedelta(minutes=40))
    assert zone.show is None and zone.read_back() == zones_module.READ_BACK
    zone.shown_after(zones_module.SETTLE_MAX)
    assert zone.show == zones_module.SETTLE_MAX and zone.read_back() == zones_module.SETTLE_MAX
    assert zones_module.ZoneState.from_stored(FLOOR, {"show_s": -5}).show is None


async def test_a_write_shown_late_after_a_restart_is_set_back(hass: HomeAssistant, freezer) -> None:
    """Home Assistant restarts before the write was read back (`written_c` kept, not shown), or after SpotNav gave it
    up (the late write kept): either way the late value is SpotNav's."""
    _entry, zones, thermostat, at, value = await _late(hass, freezer, checked=True)
    await _look(zones, at, 30)
    pending = zones.stored()
    await _look(zones, at, 91)
    given_up = zones.stored()
    assert given_up["zones"][FLOOR]["late_c"] == value and given_up["zones"][FLOOR]["written_c"] is None
    thermostat.ignore = False
    _plan(zones, at, {})  # nothing more to lower: only the late write is judged
    for stored in (pending, given_up):
        thermostat.set_by_hand(22.0)
        zones.restore(stored)
        calls = len(thermostat.calls)
        await _look(zones, at, 150, 180)
        thermostat.set_by_hand(value)
        await _look(zones, at, 210, 240, 270)
        status = zones.status(FLOOR)
        assert status is not None and (status["home_c"], thermostat.setpoint) == (22.0, 22.0)
        assert thermostat.calls[calls:] == [22.0]


async def test_a_late_write_is_set_back_with_the_opt_in_off_and_once_the_thermostat_reads_again(hass: HomeAssistant, freezer) -> None:
    entry, zones, thermostat, at, value = await _late(hass, freezer, checked=True)
    await _look(zones, at, 30, 91)
    heat = {**entry.data[CONF_HEAT], "zones": []}
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HEAT: heat})
    await _look(zones, at, 120)
    assert FLOOR in zones.zones, "no zone any more, but a write may still show late"
    hass.states.async_set(FLOOR, "unavailable", {})
    await _look(zones, at, 1800, 5400)  # away for longer than `LATE`
    thermostat.ignore = False
    thermostat.set_by_hand(value)
    await _look(zones, at, 5430, 5460)
    assert thermostat.calls[-1] == 22.0 and thermostat.setpoint == 22.0
    await _look(zones, at, 5490)
    assert FLOOR not in zones.zones


async def test_a_late_write_s_time_is_not_stored_at_every_look_while_the_thermostat_is_away(hass: HomeAssistant, freezer) -> None:
    """Nor kept for good for one that never comes back."""
    entry, zones, _thermostat, at, _value = await _late(hass, freezer, checked=True)
    await _look(zones, at, 30, 91)
    heat = {**entry.data[CONF_HEAT], "zones": []}
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_HEAT: heat})
    hass.states.async_set(FLOOR, "unavailable", {})
    stored = set()
    for second in range(120, 3720, 30):
        await _look(zones, at, second)
        stored.add(str(zones.zones[FLOOR].late_until))
    assert len(stored) <= 3
    await _look(zones, at, 20 * 3600)
    assert FLOOR in zones.zones
    await _look(zones, at, 25 * 3600, 25 * 3600 + 30)
    assert FLOOR not in zones.zones


async def test_the_person_s_choice_of_the_same_value_stands(hass: HomeAssistant, freezer) -> None:
    """Set back once only: the same value chosen after that is the person's. So is one a user set in Home Assistant,
    one read after `LATE`, and one read after another value has been chosen."""
    from homeassistant.core import Context

    _entry, zones, thermostat, at, value = await _late(hass, freezer, checked=True)
    await _look(zones, at, 30, 91)
    given_up = zones.stored()
    thermostat.ignore = False

    async def home_after(stored: dict[str, Any], start: int, *steps: Any) -> tuple[float | None, list[float]]:
        thermostat.set_by_hand(22.0)
        zones.restore(stored)
        calls = len(thermostat.calls)
        await _look(zones, at, start)
        for index, step in enumerate(steps):
            step()
            await _look(zones, at, *(start + 30 + index * 120 + extra for extra in (0, 30, 60, 90)))
        return zones.status(FLOOR)["home_c"], thermostat.calls[calls:]  # type: ignore[index]

    def by_hand(chosen: float) -> Any:
        return lambda: thermostat.set_by_hand(chosen)

    def by_user() -> None:
        attributes = {**thermostat.attributes, "temperature": value}
        hass.states.async_set(FLOOR, "heat", attributes, context=Context(user_id="someone"))

    assert await home_after(given_up, 120, by_hand(value), by_hand(value)) == (value, [22.0])
    assert await home_after(given_up, 120, by_user) == (value, [])
    assert await home_after(given_up, 3 * 3600, by_hand(value)) == (value, [])
    assert await home_after(given_up, 120, by_hand(23.0), by_hand(value)) == (value, [])


async def test_a_refused_write_is_not_waited_for(hass: HomeAssistant, freezer) -> None:
    from homeassistant.exceptions import ServiceValidationError

    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})

    async def refuse(call: ServiceCall) -> None:
        raise ServiceValidationError("not accepted")

    hass.services.async_register("climate", "set_temperature", refuse)
    await _look(zones, now, 0, 30, 91)
    assert zones.zones[FLOOR].late_c is None
    thermostat.set_by_hand(21.0)
    await _look(zones, now, 120, 150)
    assert zones.status(FLOOR)["home_c"] == 21.0  # type: ignore[index]


async def test_a_thermostat_s_own_rounding_is_no_one_s_change(hass: HomeAssistant, freezer) -> None:
    """A thermostat on 0.1 degree steps that gives 21.0 back as 20.9 a minute later (HomeKit) is still held, and gets
    the person's value back at the end; a change of half a degree is someone's."""
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    thermostat.attributes["target_temp_step"] = 0.1
    thermostat.show()
    await _look(zones, now, 0, 30)
    thermostat.set_by_hand(20.9)
    await _look(zones, now, 60, 120, 180, 240)
    status = zones.status(FLOOR)
    assert status is not None and (status["state"], status["home_c"], status["held_c"]) == ("running", 22.0, 21.0)
    thermostat.set_by_hand(20.5)
    await _look(zones, now, 300, 330, 360, 390)
    status = zones.status(FLOOR)
    assert status is not None and (status["reason"], status["home_c"], status["held_c"]) == ("foreign_change", 20.5, None)


# ---- a cloud thermostat's poll that shows the old value for a while


async def _cloud_lowering(hass: HomeAssistant, freezer: Any) -> tuple[ZonesControl, Thermostat, datetime]:
    """A zone at 6 °C lowered to 5 at 30 s past the hour, read back at once (a cloud heater's own write)."""
    _entry, zones, thermostat, now = await _running(hass, freezer, {0: "lower", 1: "lower"})
    thermostat.set_by_hand(6.0)
    await _look(zones, now, 30)
    assert thermostat.calls == [5.0]
    await _look(zones, now, 60)
    status = zones.status(FLOOR)
    assert status is not None and (status["home_c"], status["held_c"], status["check"]) == (6.0, 5.0, "passed")
    return zones, thermostat, now


async def test_a_cloud_poll_showing_the_old_value_for_a_while_is_no_one_s_change(hass: HomeAssistant, freezer) -> None:
    """The heater's cloud gives the value before the write back on one poll a minute after it was read back, then
    SpotNav's again two polls on: still held, and SpotNav's value never becomes the person's."""
    zones, thermostat, now = await _cloud_lowering(hass, freezer)
    await _look(zones, now, 90)
    thermostat.set_by_hand(6.0)  # 18:01:31
    await _look(zones, now, 120, 150, 156, 180, 210)
    status = zones.status(FLOOR)
    assert status is not None and (status["state"], status["held_c"], status["paused_until"]) == ("running", 5.0, None)
    thermostat.set_by_hand(5.0)  # 18:03:33
    await _look(zones, now, 240, 270, 300, 600)
    status = zones.status(FLOOR)
    assert status is not None and (status["state"], status["home_c"], status["held_c"]) == ("running", 6.0, 5.0)
    assert thermostat.calls == [5.0]
    # The plan's end gives the person's 6 back.
    await _look(zones, now, 2 * 3600 + 60, 2 * 3600 + 90)
    assert thermostat.calls == [5.0, 6.0] and zones.status(FLOOR)["home_c"] == 6.0  # type: ignore[index]


async def test_the_old_value_kept_past_the_settle_window_ends_the_lowering_and_a_late_own_value_is_set_back(
    hass: HomeAssistant, freezer
) -> None:
    """The value before the write still read once the window and the foreign wait are over is someone's: the lowering
    ends and the zone is paused. SpotNav's own 5 shown after that is not the person's: their 6 is written back."""
    zones, thermostat, now = await _cloud_lowering(hass, freezer)
    thermostat.set_by_hand(6.0)
    for second in range(90, 9 * 60, 30):
        await _look(zones, now, second)
    status = zones.status(FLOOR)
    assert status is not None and (status["reason"], status["home_c"], status["held_c"]) == ("foreign_change", 6.0, None)
    assert status["paused_until"] is not None and thermostat.calls == [5.0]
    thermostat.set_by_hand(5.0)
    await _look(zones, now, 600, 630, 660, 690)
    status = zones.status(FLOOR)
    assert status is not None and (status["home_c"], thermostat.setpoint) == (6.0, 6.0)
    assert thermostat.calls == [5.0, 6.0]


async def test_another_value_within_the_settle_window_still_ends_the_lowering(hass: HomeAssistant, freezer) -> None:
    zones, thermostat, now = await _cloud_lowering(hass, freezer)
    thermostat.set_by_hand(7.0)
    await _look(zones, now, 90, 120, 150, 180)
    status = zones.status(FLOOR)
    assert status is not None and (status["reason"], status["home_c"], status["held_c"]) == ("foreign_change", 7.0, None)
    assert thermostat.calls == [5.0]


async def test_the_old_value_set_by_a_user_within_the_settle_window_ends_the_lowering(hass: HomeAssistant, freezer) -> None:
    from homeassistant.core import Context

    zones, thermostat, now = await _cloud_lowering(hass, freezer)
    hass.states.async_set(FLOOR, "heat", {**thermostat.attributes, "temperature": 6.0}, context=Context(user_id="someone"))
    await _look(zones, now, 90, 120, 150, 180)
    status = zones.status(FLOOR)
    assert status is not None and (status["reason"], status["home_c"], status["held_c"]) == ("foreign_change", 6.0, None)


async def test_a_cloud_poll_showing_the_lowered_value_after_the_hand_back_is_not_the_person_s(hass: HomeAssistant, freezer) -> None:
    zones, thermostat, now = await _cloud_lowering(hass, freezer)
    end = 2 * 3600
    await _look(zones, now, end + 30, end + 60)
    assert thermostat.calls == [5.0, 6.0] and zones.status(FLOOR)["held_c"] is None  # type: ignore[index]
    thermostat.set_by_hand(5.0)  # the old value from the cloud for a poll or two
    await _look(zones, now, end + 90, end + 120, end + 150)
    assert zones.status(FLOOR)["home_c"] == 6.0  # type: ignore[index]
    thermostat.set_by_hand(6.0)
    await _look(zones, now, end + 180, end + 600)
    assert zones.status(FLOOR)["home_c"] == 6.0  # type: ignore[index]
    assert thermostat.calls == [5.0, 6.0]
