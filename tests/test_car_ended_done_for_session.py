"""The car stops taking the plan's charge by itself and no level shows it has room: the plan is done for the plug-in.

Field reports of 27 November: a Peblar (`suspended`) on a plan with no target and a car with no level to read opened
five windows in two hours, the car ending each within minutes, 0 kWh; an Easee (`completed`) opened a window at 02:30
for a car that had ended the plan's charge at 01:49 with no fresh level. Before, the car's end skipped only the window
open then. Now no later window of the plug-in starts the car until a level read after the end shows room, the car is
plugged in again, or a person starts it (a person's Start still charges it). A level read fresh at the end that
shows room keeps the old rule (`test_car_ended_waits_for_level`), and so does a wait for the level.

Bounded since the final review before 3.0.0b9 (finding 2): only a car that had drawn in the charge (or a charger that
says it finished) makes the plan done, not a car that refuses before any draw (its own timer or departure schedule)
nor refused battery probes; it ends at the next local midnight, when a plan for another need or departure is
installed, on a level read that shows room (also one read in an open window of a plan without a target, which starts
the charge), on a new plug-in or a person's Start; and the status says so with Start as the way to charge now.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_mock_service

from custom_components.spotnav.core import events as ev
from custom_components.spotnav.core.ownership import (
    CarFacts,
    decide,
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


MIDNIGHT = T0 + timedelta(hours=11)  # the bound the shell gives it (`decide.car_ended.plan_done_until`)


def test_a_plan_done_record_holds_every_later_window_until_a_level_read_since_shows_room() -> None:
    record = CarEnded(at=T0, plan_done_until=MIDNIGHT)
    session = ChargeSession(car_ended=record)
    later = T0 + timedelta(minutes=40)
    assert car_ended_holds_window(session, open_window_start=later)
    assert car_ended_holds_window(session, open_window_start=later, facts=CarFacts(car_level=60.0, car_level_at=T0 - timedelta(hours=1)))
    full_since = CarFacts(car_level=100.0, car_level_at=T0 + timedelta(minutes=5), car_level_full=True)
    assert car_ended_holds_window(session, open_window_start=later, facts=full_since)
    room_since = CarFacts(car_level=60.0, car_level_at=T0 + timedelta(minutes=5))
    assert not car_ended_done_for_session(record, room_since, at=later)
    assert not car_ended_holds_window(session, open_window_start=later, facts=room_since)
    # A record of a person's charge, or one where a level showed room at the end: the old rule.
    assert not car_ended_holds_window(ChargeSession(car_ended=CarEnded(at=T0)), open_window_start=later)


def test_a_plan_done_ends_at_its_bound() -> None:
    session = ChargeSession(car_ended=CarEnded(at=T0, plan_done_until=MIDNIGHT))
    assert car_ended_holds_window(session, open_window_start=MIDNIGHT - timedelta(minutes=1))
    assert not car_ended_holds_window(session, open_window_start=MIDNIGHT)
    assert not car_ended_holds_window(session, open_window_start=MIDNIGHT + timedelta(hours=2))


def test_a_plan_for_another_need_and_a_level_with_room_end_it_in_the_core() -> None:
    session = ChargeSession(owner="plan", car_ended=CarEnded(at=T0, plan_done_until=MIDNIGHT))
    same, _ = decide(session, ev.PlanInstalled(window_open=False), T0 + timedelta(minutes=5))
    assert same.car_ended.plan_done, "a replan for new prices keeps it"
    other, _ = decide(session, ev.PlanInstalled(window_open=False, need_changed=True), T0 + timedelta(minutes=5))
    assert other.car_ended == CarEnded(at=T0), "the end itself stays: the window open then is still skipped"
    room = ev.CarLevelRead(car_level=55.0, car_level_at=T0 + timedelta(minutes=30), car_level_full=False)
    read, _ = decide(session, room, T0 + timedelta(minutes=31))
    assert read.car_ended == CarEnded(at=T0)
    older = ev.CarLevelRead(car_level=55.0, car_level_at=T0 - timedelta(minutes=30), car_level_full=False)
    kept, _ = decide(session, older, T0 + timedelta(minutes=31))
    assert kept.car_ended.plan_done, "a level from before the end says nothing new"


def test_the_plan_done_bound_round_trips_and_an_older_record_reads_without_it() -> None:
    session = ChargeSession(car_ended=CarEnded(at=T0, plan_done_until=MIDNIGHT))
    raw = session.to_dict()
    assert raw["car_ended"]["plan_done_until"] == MIDNIGHT.isoformat()
    assert ChargeSession.from_dict(raw).car_ended == CarEnded(at=T0, plan_done_until=MIDNIGHT)
    plain = ChargeSession(car_ended=CarEnded(at=T0)).to_dict()
    assert "plan_done_until" not in plain["car_ended"], "the shape an earlier build reads"
    assert ChargeSession.from_dict(plain).car_ended == CarEnded(at=T0)
    # The unbounded flag of a build before 3.0.0b9: read, and dropped (a plan done with no bound holds no window).
    legacy = ChargeSession(car_ended=CarEnded(at=T0)).to_dict()
    legacy["car_ended"]["plan_done"] = True
    assert ChargeSession.from_dict(legacy).car_ended == CarEnded(at=T0)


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


async def _ended(hass: HomeAssistant, timers: FakeScheduler, car: Any, *, drew: bool = True) -> World:
    world = await pause_world(hass, timers)
    world.controller._soc_reader = car  # noqa: SLF001
    world.controller._car_drawing = lambda: False  # type: ignore[method-assign]  # noqa: SLF001
    await install_schedule(world.controller, two_windows())  # a kWh plan: no target
    await hass.async_block_till_done()
    assert world.controller.charging
    if drew:
        # The car drew in the charge before it stopped (the watch saw it).
        world.controller._plan_watch.observe(  # noqa: SLF001
            now=dt_util.utcnow(), plan_charge=True, control_on=True, drawing=True, connector_status=None,
            held=False, balancing_paused=False, start_pending=False,
        )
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
    record = world.controller._runner.session.car_ended  # noqa: SLF001
    assert record.plan_done
    local = dt_util.as_local(record.at)
    assert dt_util.as_local(record.plan_done_until) == datetime.combine(
        local.date() + timedelta(days=1), datetime.min.time(), tzinfo=local.tzinfo
    ), "the next local midnight"
    assert world.controller.car_ended_done == {"until": record.plan_done_until}
    starts = len(world.starts)
    await _next_window(world, freezer)
    assert len(world.starts) == starts, "the plan is done for the plug-in"
    await world.shutdown()


async def test_a_car_that_refused_before_it_drew_skips_only_the_window_open_then(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    # A car whose own timer or departure schedule allows charging later refuses the 20:00 window before drawing:
    # the 02:00 window still starts it.
    world = await _ended(hass, timers, NoLevel(), drew=False)
    record = world.controller._runner.session.car_ended  # noqa: SLF001
    assert record is not None and not record.plan_done
    assert world.controller.car_ended_done is None
    starts = len(world.starts)
    await _next_window(world, freezer)
    assert len(world.starts) == starts + 1
    await world.shutdown()


async def test_a_plan_done_ends_at_the_next_local_midnight(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    local = dt_util.as_local(dt_util.utcnow())
    freezer.move_to(local.replace(hour=22, minute=30, second=0, microsecond=0))
    world = await _ended(hass, timers, NoLevel())
    assert world.controller._runner.session.car_ended.plan_done  # noqa: SLF001
    starts = len(world.starts)
    await _next_window(world, freezer)  # 00:31: past midnight
    assert len(world.starts) == starts + 1, "a new day charges the car again"
    await world.shutdown()


async def test_a_plan_for_another_departure_charges_the_car_again(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    world = await _ended(hass, timers, NoLevel())
    assert world.controller.car_ended_done is not None
    plan = world.controller.plan
    assert plan is not None
    await world.controller.async_install(replace(plan, departure=(dt_util.utcnow() + timedelta(days=1)).isoformat()))
    await hass.async_block_till_done()
    assert not world.controller._runner.session.car_ended.plan_done  # noqa: SLF001
    assert world.controller.car_ended_done is None
    starts = len(world.starts)
    await _next_window(world, freezer)
    assert len(world.starts) == starts + 1
    await world.shutdown()


def _night(freezer: Any) -> None:
    """Well before the local midnight that ends the hold by itself."""
    freezer.move_to(dt_util.as_local(dt_util.utcnow()).replace(hour=3, minute=0, second=0, microsecond=0))


async def test_the_rest_capped_at_the_batterys_room_is_not_another_need(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    _night(freezer)
    world = await _ended(hass, timers, NoLevel())
    plan = world.controller.plan
    assert plan is not None
    await world.controller.async_install(replace(plan, to_vehicle_limit=True, energy_kwh=4.26))
    assert world.controller._runner.session.car_ended.plan_done  # noqa: SLF001
    await world.shutdown()


async def test_a_plan_after_the_last_window_ended_may_be_another_visits_and_charges_the_car(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    """With no plan in force nothing says the need is the one the car ended: without plug detection the car may have
    been driven since. A car left uncharged is worse than a full one started once more."""
    _night(freezer)
    world = await _ended(hass, timers, NoLevel())
    ended = world.controller.plan
    assert ended is not None
    freezer.tick(timedelta(hours=3, minutes=1))
    await world.fire("_async_final_end_callback")
    assert world.controller.plan is None
    start = dt_util.utcnow() + timedelta(minutes=30)
    end = start + timedelta(minutes=30)
    await world.controller.async_install(
        replace(
            ended, start=start.isoformat(), end=end.isoformat(), energy_kwh=4.26,
            periods=[{"start": start.isoformat(), "end": end.isoformat()}],
        )
    )
    assert not world.controller._runner.session.car_ended.plan_done  # noqa: SLF001
    starts = len(world.starts)
    freezer.tick(timedelta(minutes=31))
    await world.fire("_async_start_callback")
    assert len(world.starts) == starts + 1
    await world.shutdown()


@pytest.mark.parametrize("how", ["restart", "ha_restart"])
async def test_the_hold_is_kept_across_a_restart(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any, how: str
) -> None:
    _night(freezer)
    world = await _ended(hass, timers, NoLevel())
    world = await getattr(world, how)()
    assert world.controller._runner.session.car_ended.plan_done  # noqa: SLF001
    starts = len(world.starts)
    await _next_window(world, freezer)
    assert len(world.starts) == starts
    await world.shutdown()


class PlannedCar:
    """Levels by car, as the real reader answers: nothing for no car (a plan of kWh names none)."""

    def __init__(self) -> None:
        self.percent: float | None = None
        self.read_at: datetime | None = None

    def __call__(self, vehicle: str | None) -> SocReading | None:
        if vehicle != "car" or self.percent is None or self.read_at is None:
            return None
        age = (dt_util.utcnow() - self.read_at).total_seconds()
        return SocReading(self.percent, "vehicle", "sensor.car_soc", None, age, estimated=False)

    def reads(self, percent: float) -> None:
        self.percent, self.read_at = percent, dt_util.utcnow()


@pytest.mark.parametrize(
    ("level", "limit", "known", "starts"),
    [
        (40.0, None, True, 1),  # room: the car charges again
        (100.0, None, True, 0),
        (80.0, 80.0, True, 0),  # full at its own limit, not at 100 %
        (80.0, 100.0, True, 1),
        (40.0, None, False, 0),  # no car known (or a guest's): as with no level
    ],
)
async def test_a_kwh_plans_hold_ends_on_a_level_with_room_of_the_car_auto_plans_for(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any, level: float, limit: float | None, known: bool, starts: int
) -> None:
    _night(freezer)
    car = PlannedCar()
    world = await _ended(hass, timers, car)
    controller = world.controller
    controller._vehicle_limit_reader = lambda vehicle: limit if vehicle == "car" else None  # noqa: SLF001
    controller.set_planned_car(lambda: "car" if known else None)
    assert controller.plan.vehicle_id is None and controller._runner.session.car_ended.plan_done  # noqa: SLF001
    freezer.tick(timedelta(minutes=5))
    car.reads(level)
    before = len(world.starts)
    await _next_window(world, freezer)
    assert len(world.starts) - before == starts
    await world.shutdown()


async def test_a_full_cars_plan_is_cleared_only_for_the_car_that_ended_here_with_nothing_charging(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every doubt keeps the plan: a full level alone may be another car's (the planned one, full elsewhere, while
    this charger's car waits for its window)."""
    _night(freezer)
    world = await pause_world(hass, timers)
    controller = world.controller
    await world.plug.set(False)
    await world.plug.set(True)
    await install_schedule(controller, two_windows())
    await hass.async_block_till_done()
    assert controller.charging and controller.known_connected is True
    now = dt_util.utcnow()
    runner = controller._runner  # noqa: SLF001
    sent = len(world.starts), len(world.stops)

    async def kept(read_at: datetime | None = None) -> bool:
        at = dt_util.utcnow() if read_at is None else read_at
        return not await controller.async_end_plan_car_full(at) and controller.plan is not None

    freezer.tick(timedelta(minutes=5))
    now = dt_util.utcnow()
    ended = CarEnded(at=now - timedelta(minutes=2))
    runner.session = runner.session.with_changes(car_ended=ended)
    assert await kept(now), "the car ends a charge that runs"
    await world.switch("off")
    runner.session = runner.session.with_changes(car_ended=None)
    assert await kept(), "no charge was ended by a car in this plug-in"
    runner.session = runner.session.with_changes(car_ended=ended)
    assert await kept(now - timedelta(minutes=2)) and await kept(now - timedelta(minutes=3)), "read before that end"
    plan = controller.plan
    controller.plan = replace(plan, target_soc_percent=80.0)
    assert await kept(), "a target has its own stop"
    controller.plan = plan
    for connected in (False, None):
        world.plug.connected = connected
        assert await kept(), "not plugged in, or not known to be"
    world.plug.connected = True
    seen = controller._plug_in_seen  # noqa: SLF001
    controller._plug_in_seen = False  # noqa: SLF001 - a restart, or a gap in what the charger says
    assert seen and await kept(), "another car may have come unseen"
    controller._plug_in_seen = True  # noqa: SLF001
    runner.session = runner.session.with_changes(car_ended=CarEnded(at=controller.plugged_in_since - timedelta(hours=1)))
    assert await kept(), "an end from before this plug-in"
    runner.session = runner.session.with_changes(car_ended=ended)
    attributes = hass.states.get("switch.a").attributes
    hass.states.async_set("switch.a", "unavailable", attributes)
    await hass.async_block_till_done()
    assert await kept(), "a control that cannot be read may still be charging"
    hass.states.async_set("switch.a", "off", attributes)
    await hass.async_block_till_done()
    runner.session = runner.session.with_changes(car_ended=ended)
    assert await controller.async_end_plan_car_full(now)
    assert controller.plan is None and (len(world.starts), len(world.stops)) == sent, "nothing is sent"
    assert not await controller.async_end_plan_car_full(now)
    await world.shutdown()


async def test_a_level_that_had_nothing_to_watch_still_ends_the_hold_in_an_open_window(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    """No car resolved as the plan was armed (after a restart its integration may come late): the reader's callback
    (`note_car_level`) decides the hold again, and the window already open starts the car."""
    _night(freezer)
    car = PlannedCar()
    world = await _ended(hass, timers, car)
    controller = world.controller
    starts = len(world.starts)
    await _next_window(world, freezer)
    assert len(world.starts) == starts and controller.car_ended_done is not None, "held, with no car known"
    controller.set_planned_car(lambda: "car")
    freezer.tick(timedelta(minutes=5))
    car.reads(40.0)
    controller.note_car_level()
    await hass.async_block_till_done()
    assert len(world.starts) == starts + 1
    await world.shutdown()


class StaleLevel(NoLevel):
    """A car whose level was read long before the end, from `sensor.car_soc`."""

    def __init__(self, hass: HomeAssistant) -> None:
        super().__init__()
        self.hass = hass
        self.percent, self.read_at = 62.0, dt_util.utcnow() - timedelta(hours=6)
        hass.states.async_set("sensor.car_soc", "62", {"unit_of_measurement": "%"})

    def reads(self, percent: float) -> None:
        super().reads(percent)
        self.hass.states.async_set("sensor.car_soc", str(percent), {"unit_of_measurement": "%"})


async def test_a_level_read_in_an_open_window_of_a_plan_without_a_target_starts_the_charge(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    car = StaleLevel(hass)
    world = await _ended(hass, timers, car)
    assert world.controller._runner.session.car_ended.plan_done, "a level six hours old shows nothing now"  # noqa: SLF001
    starts = len(world.starts)
    await _next_window(world, freezer)
    assert len(world.starts) == starts, "held"
    freezer.tick(timedelta(minutes=10))
    car.reads(58.0)
    await hass.async_block_till_done()
    assert len(world.starts) == starts + 1, "the level shows room: the open window starts the car"
    assert world.controller.car_ended_done is None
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


async def test_a_plan_done_for_the_plug_in_reserves_nothing_in_the_battery_plan_until_the_car_draws_again(
    hass: HomeAssistant, timers: FakeScheduler, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The windows of a plan the car's end made done take no power from the battery plan (`site_car_windows`): the
    home battery is free to charge in them. A car that draws again brings them back, a change of the battery plan's
    inputs that plans it again."""
    from types import SimpleNamespace

    from custom_components.spotnav import runtime
    from custom_components.spotnav.battery.plan_runtime import site_car_windows
    from custom_components.spotnav.const import CONF_CHARGER_ENTRY_IDS

    world = await _ended(hass, timers, NoLevel())
    controller = world.controller
    assert controller.car_ended_done is not None and controller.plan is not None
    monkeypatch.setattr(runtime, "controller_for", lambda _hass, entry_id: controller if entry_id == "car" else None)
    site = SimpleNamespace(config={CONF_CHARGER_ENTRY_IDS: ["car"]})
    assert site_car_windows(hass, site) == []  # type: ignore[arg-type]
    controller._car_drawing = lambda: True  # type: ignore[method-assign]  # noqa: SLF001 - the car draws again
    assert controller.car_ended_done is None
    assert len(site_car_windows(hass, site)) == len(controller.plan.windows) > 0  # type: ignore[arg-type]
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


# -- the status line


def test_the_status_line_and_what_an_older_app_gets_in_its_place() -> None:
    from custom_components.spotnav.api.dashboard import _car_ended_done_until
    from custom_components.spotnav.api.webhook import APP_READS_CAR_ENDED_DONE, _for_app
    from custom_components.spotnav.planning.status_compose import STATUS_CODES

    assert STATUS_CODES["car_ended_done"] == ("normal", ("until",))
    assert _car_ended_done_until({"until": MIDNIGHT}) == MIDNIGHT
    assert _car_ended_done_until(None) is None
    line = {"code": "car_ended_done", "params": {"until": MIDNIGHT.isoformat()}}
    body = {"ok": True, "status": {"tone": "normal", "lines": [line]}}
    older = _for_app(body, {"action": "dashboard", "reads": ["car_ended_waiting"]})
    assert older["status"]["lines"] == [{"code": "waiting_for_vehicle_update", "params": {}}]
    assert _for_app(body, {"action": "dashboard", "reads": [APP_READS_CAR_ENDED_DONE]}) == body


async def test_a_limit_raised_here_ends_the_hold_for_that_car_only(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    """The car ended at its 80 % limit and nothing reads its level since: a person raises the limit through SpotNav and
    the open window starts it. Another car's limit, or no hold, changes nothing; nor does the core keep the hold."""
    _night(freezer)
    world = await _ended(hass, timers, NoLevel())
    controller = world.controller
    controller.set_planned_car(lambda: "car")
    assert not await controller.async_note_limit_raised("other")
    assert controller._runner.session.car_ended.plan_done  # noqa: SLF001
    starts = len(world.starts)
    await _next_window(world, freezer)
    assert len(world.starts) == starts, "held"
    assert await controller.async_note_limit_raised("car")
    await hass.async_block_till_done()
    assert not controller._runner.session.car_ended.plan_done  # noqa: SLF001
    assert len(world.starts) == starts + 1, "the open window starts it"
    assert not await controller.async_note_limit_raised("car"), "no hold left"
    await world.shutdown()


async def test_a_limit_raised_while_the_boundary_refuses_starts_ends_the_hold_but_starts_nothing(
    hass: HomeAssistant, timers: FakeScheduler, freezer: Any
) -> None:
    _night(freezer)
    world = await _ended(hass, timers, NoLevel())
    controller = world.controller
    controller.set_planned_car(lambda: "car")
    await _next_window(world, freezer)
    gate = controller._automatic_gate  # noqa: SLF001
    turn = gate.automatic_turn
    asked: list[str] = []

    @asynccontextmanager
    async def refused(kind: str) -> AsyncIterator[bool]:
        # Only the gate's answer keeps the window shut here: the boundary refuses this start.
        asked.append(kind)
        async with turn(kind):
            yield False

    gate.automatic_turn = refused
    controller._hold_guard = None  # noqa: SLF001 - no other guard decides it
    starts = len(world.starts)
    assert await controller.async_note_limit_raised("car")
    await hass.async_block_till_done()
    assert not controller._runner.session.car_ended.plan_done  # noqa: SLF001
    assert len(world.starts) == starts and asked == ["start"], "a pause the boundary holds (its Stop not landed, a wait) is kept"
    await world.shutdown()


def test_the_core_ends_a_wait_or_a_done_plan_on_a_raised_limit_and_keeps_the_end() -> None:
    session = ChargeSession(owner="plan", car_ended=CarEnded(at=T0, plan_done_until=MIDNIGHT))
    after, _ = decide(session, ev.CarLimitRaised(), T0 + timedelta(minutes=5))
    assert after.car_ended == CarEnded(at=T0) and after.owner == "plan"
    plain = ChargeSession(owner="plan", car_ended=CarEnded(at=T0))
    assert decide(plain, ev.CarLimitRaised(), T0)[0] == plain
    assert decide(ChargeSession(), ev.CarLimitRaised(), T0)[0] == ChargeSession()
