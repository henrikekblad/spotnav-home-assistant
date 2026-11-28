"""The car stops taking the plan's charge by itself and no level shows it has room: the plan is done for the plug-in.

Field reports of 27 November: a Peblar (`suspended`) on a plan with no target and a car with no level to read opened
five windows in two hours, the car ending each within minutes, 0 kWh; an Easee (`completed`) opened a window at 02:30
for a car that had ended the plan's charge at 01:49 with no fresh level. Before, the car's end skipped only the window
open then. Now no later window of the plug-in starts the car until a level read after the end shows room, the car is
plugged in again, or a person starts it (a person's Start still charges it). A level read fresh at the end that
shows room keeps the old rule (`test_car_ended_waits_for_level`), and so does a wait for the level.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Any

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.spotnav.core.ownership import (
    CarFacts,
    car_ended_done_for_session,
    car_ended_holds_window,
)
from custom_components.spotnav.core.session import CarEnded, ChargeSession
from custom_components.spotnav.execution.controller import ChargingController, ChargingPlan
from custom_components.spotnav.execution.plan_car_ended import PLAN_CAR_IDLE_S
from custom_components.spotnav.execution.target_stop import SocReading

from .helpers import install_schedule
from .pause_world import pause_world, two_windows, World
from .relay import FakeScheduler
from .test_plan_car_ended import _later

T0 = datetime(2026, 11, 27, 11, 50, tzinfo=timezone.utc)


# -- the rule (pure)


def test_a_plan_done_record_holds_every_later_window_until_a_level_read_since_shows_room() -> None:
    record = CarEnded(at=T0, plan_done=True)
    session = ChargeSession(car_ended=record)
    later = T0 + timedelta(minutes=40)
    assert car_ended_holds_window(session, open_window_start=later)
    assert car_ended_holds_window(session, open_window_start=later, facts=CarFacts(car_level=60.0, car_level_at=T0 - timedelta(hours=1)))
    full_since = CarFacts(car_level=100.0, car_level_at=T0 + timedelta(minutes=5), car_level_full=True)
    assert car_ended_holds_window(session, open_window_start=later, facts=full_since)
    room_since = CarFacts(car_level=60.0, car_level_at=T0 + timedelta(minutes=5))
    assert not car_ended_done_for_session(record, room_since)
    assert not car_ended_holds_window(session, open_window_start=later, facts=room_since)
    # A record of a person's charge, or one where a level showed room at the end: the old rule.
    assert not car_ended_holds_window(ChargeSession(car_ended=CarEnded(at=T0)), open_window_start=later)


def test_the_plan_done_flag_round_trips_and_an_older_record_reads_without_it() -> None:
    session = ChargeSession(car_ended=CarEnded(at=T0, plan_done=True))
    raw = session.to_dict()
    assert raw["car_ended"]["plan_done"] is True
    assert ChargeSession.from_dict(raw).car_ended == CarEnded(at=T0, plan_done=True)
    plain = ChargeSession(car_ended=CarEnded(at=T0)).to_dict()
    assert "plan_done" not in plain["car_ended"], "the shape an earlier build reads"
    assert ChargeSession.from_dict(plain).car_ended == CarEnded(at=T0)


# -- the controller on a plain switch charger


class NoLevel:
    """A car whose level SpotNav cannot read, until `reads` gives one."""

    def __init__(self) -> None:
        self.percent: float | None = None
        self.read_at: datetime | None = None

    def __call__(self, _vehicle: str | None) -> SocReading | None:
        if self.percent is None or self.read_at is None:
            return None
        age = (dt_util.utcnow() - self.read_at).total_seconds()
        return SocReading(self.percent, "vehicle", "sensor.car_soc", None, age, estimated=False)

    def reads(self, percent: float) -> None:
        self.percent, self.read_at = percent, dt_util.utcnow()


async def _ended(hass: HomeAssistant, timers: FakeScheduler, car: Any) -> World:
    world = await pause_world(hass, timers)
    world.controller._soc_reader = car  # noqa: SLF001
    world.controller._car_drawing = lambda: False  # type: ignore[method-assign]  # noqa: SLF001
    await install_schedule(world.controller, two_windows())  # a kWh plan: no target
    await hass.async_block_till_done()
    assert world.controller.charging
    await world.controller._async_plan_car_ended()  # noqa: SLF001 - the watch's five minutes
    await hass.async_block_till_done()
    await world.switch("off")
    return world


async def _next_window(world: World, freezer: Any) -> None:
    freezer.tick(timedelta(hours=2, minutes=1))
    await world.fire("_async_start_callback")


async def test_no_later_window_starts_a_car_that_ended_the_plans_charge_with_no_level_to_read(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    world = await _ended(hass, timers, NoLevel())
    assert world.controller._runner.session.car_ended.plan_done  # noqa: SLF001
    starts = len(world.starts)
    await _next_window(world, freezer)
    assert len(world.starts) == starts, "the plan is done for the plug-in"
    await world.shutdown()


async def test_a_level_read_since_that_shows_room_charges_the_car_again(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    car = NoLevel()
    world = await _ended(hass, timers, car)
    freezer.tick(timedelta(minutes=30))
    car.reads(55.0)
    starts = len(world.starts)
    await _next_window(world, freezer)
    assert len(world.starts) == starts + 1
    await world.shutdown()


async def test_a_persons_start_still_charges_the_car_and_a_plug_in_again_ends_it(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    world = await _ended(hass, timers, NoLevel())
    starts = len(world.starts)
    await world.executor.async_manual_start()
    await hass.async_block_till_done()
    assert len(world.starts) == starts + 1, "a person's Start is never held"
    await world.shutdown()

    world = await _ended(hass, timers, NoLevel())
    await world.plug.set(False)
    await world.plug.set(True)
    assert world.controller._runner.session.car_ended is None  # noqa: SLF001
    await world.shutdown()


async def test_a_fresh_level_with_room_at_the_end_keeps_the_old_rule(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    car = NoLevel()
    car.reads(60.0)
    world = await _ended(hass, timers, car)
    assert not world.controller._runner.session.car_ended.plan_done  # noqa: SLF001
    starts = len(world.starts)
    await _next_window(world, freezer)
    assert len(world.starts) == starts + 1
    await world.shutdown()


# -- the field shapes: a Peblar that says `suspended`, an Easee that says `completed`


def _kwh_plan(hours: float = 0.5) -> ChargingPlan:
    now = dt_util.utcnow()
    start, end = now - timedelta(minutes=5), now + timedelta(hours=hours)
    later = end + timedelta(minutes=30)
    return ChargingPlan(
        start=start.isoformat(),
        end=(later + timedelta(minutes=30)).isoformat(),
        amps=16,
        periods=[
            {"start": start.isoformat(), "end": end.isoformat()},
            {"start": later.isoformat(), "end": (later + timedelta(minutes=30)).isoformat()},
        ],
        target_soc_percent=None,
        vehicle_id=None,
        auto_identity="0123456789abcdef0123456789abcdef",
        auto_settings_revision=1,
        auto_price_identity="test-price-identity",
    )


async def _shape_controller(hass: HomeAssistant, shape: str, entry_id: str) -> ChargingController:
    from custom_components.spotnav.flows.charger_detection import detect_charger

    from .charger_helpers import detected_config
    from .charger_shapes import SHAPES, register_shape

    ids = register_shape(hass, SHAPES[shape])
    found = detect_charger(hass, ids["device_id"])
    controller = ChargingController(
        hass, entry_id, detected_config(found), soc_reader=lambda _vehicle: None, vehicle_limit_reader=lambda _v: None
    )
    await controller.async_initialize()
    return controller


async def test_a_peblar_car_that_suspends_the_plans_charge_is_not_started_by_a_later_window(
    hass: HomeAssistant, freezer: Any
) -> None:
    starts: list[str] = []

    async def switch(call: ServiceCall) -> None:
        starts.append(call.service) if call.service == "turn_on" else None
        hass.states.async_set("switch.peblar_charge", "on" if call.service == "turn_on" else "off")

    hass.services.async_register("switch", "turn_on", switch)
    hass.services.async_register("switch", "turn_off", switch)
    async_mock_service(hass, "number", "set_value")
    controller = await _shape_controller(hass, "peblar", "entry_peblar")
    hass.states.async_set("switch.peblar_charge", "off")
    hass.states.async_set("sensor.peblar_cp_state", "suspended")
    await controller.async_install(_kwh_plan())
    await hass.async_block_till_done()
    assert starts == ["turn_on"], "the open window starts the charge"
    hass.states.async_set("sensor.peblar_cp_state", "charging")
    await _later(hass, freezer, 120)
    hass.states.async_set("sensor.peblar_cp_state", "suspended")
    await _later(hass, freezer, PLAN_CAR_IDLE_S + 60)
    assert controller.car_ended_at is not None
    assert controller._runner.session.car_ended.plan_done  # noqa: SLF001

    await _later(hass, freezer, 75 * 60, step=60.0)  # past the first window and into the second
    assert starts == ["turn_on"], "no later window starts a car that took nothing"
    assert controller.plan is not None
    await controller.async_shutdown()


async def test_an_easee_car_that_completes_the_plans_charge_with_no_level_is_not_started_by_a_later_window(
    hass: HomeAssistant, freezer: Any
) -> None:
    commands: list[str] = []

    async def action(call: ServiceCall) -> None:
        commands.append(call.data["action_command"])
        if call.data["action_command"] == "resume":
            hass.states.async_set("sensor.easee_status", "charging", {"config_authorizationRequired": False})
        elif call.data["action_command"] == "pause":
            hass.states.async_set("sensor.easee_status", "awaiting_start", {"config_authorizationRequired": False})

    hass.services.async_register("easee", "action_command", action)
    async_mock_service(hass, "easee", "set_charger_dynamic_limit")
    controller = await _shape_controller(hass, "easee", "entry_easee")
    hass.states.async_set("sensor.easee_status", "ready_to_charge", {"config_authorizationRequired": False})
    await controller.async_install(_kwh_plan())
    await hass.async_block_till_done()
    assert commands.count("resume") == 1
    await _later(hass, freezer, 120)
    hass.states.async_set("sensor.easee_status", "completed", {"config_authorizationRequired": False})
    await _later(hass, freezer, PLAN_CAR_IDLE_S + 60)
    assert controller.car_ended_at is not None
    assert controller._runner.session.car_ended.plan_done  # noqa: SLF001

    await _later(hass, freezer, 75 * 60, step=60.0)
    assert commands.count("resume") == 1, "no later window resumes a car that ended the charge"
    await controller.async_shutdown()
