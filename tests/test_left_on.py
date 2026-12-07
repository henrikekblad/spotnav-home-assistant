"""A charge to the car's own limit that the car ended by itself leaves the charger on (`execution/left_on.py`).

GitHub issue 6 (a Zappi and a VW ID.4): the charger was stopped at the departure, so the cabin preconditioning at
06:30 drew from the car's battery, and a car still balancing its cells at 98-99 % was cut off. Now, when the plan
charges to the car's own limit and the car has stopped drawing by itself, the stop is not sent: the charger stays on
until the car is unplugged, a person stops it, or the next plan's window takes it over. A plan below the car's limit,
a car still drawing at a top-off's deadline and a charger that cannot tell whether the car draws end as before.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.const import CONF_CHARGE_CONTROL
from custom_components.spotnav.core import events as ev
from custom_components.spotnav.core.ownership import decide, SAFETY_STOP_HELD, window_end_spared
from custom_components.spotnav.core.session import (
    ChargeSession,
    ManualPause,
    OWNER_CHARGER_SELF,
    OWNER_LEFT_ON,
    OWNER_NONE,
    OWNER_PLAN,
    OWNER_SOLAR,
    OWNER_TOP_OFF,
)
from custom_components.spotnav.execution import left_on
from custom_components.spotnav.execution.controller import ChargingController, ChargingPlan
from custom_components.spotnav.execution.plan_car_ended import PLAN_CAR_IDLE_S

from .test_plan_car_ended import _charging as _charging_in_window, Car
from .test_top_off import _charging_at_the_window_end, _controller, _later, _plan, Charger, SWITCH

T0 = dt_util.parse_datetime("2026-12-06T05:00:00+00:00")
assert T0 is not None


# ---------------------------------------------------------------------------- the pure rule


def _facts(**changes: Any) -> left_on.LeaveOnFacts:
    base: dict[str, Any] = {
        "to_vehicle_limit": True,
        "control_on": True,
        "drawing": False,
        "connected": None,
        "balancing_paused": False,
        "hold_blocked": False,
    }
    base.update(changes)
    return left_on.LeaveOnFacts(**base)


def test_a_car_that_draws_nothing_on_a_charge_to_its_own_limit_is_left_on() -> None:
    assert left_on.leave_on(_facts())
    assert left_on.leave_on(_facts(connected=True))


@pytest.mark.parametrize(
    "changes",
    [
        {"to_vehicle_limit": False},  # a lower target, a manual amount: it would charge past it
        {"drawing": True},  # still drawing: the top-off, or the deadline's stop
        {"drawing": None},  # a blind charger: nothing tells whether the car draws
        {"control_on": False},  # nothing on to leave
        {"connected": False},  # the car is gone
        {"balancing_paused": True},  # load balancing holds it back
        {"hold_blocked": True},  # a pause or the sun owns the charger
        {"idle_long_enough": False},  # a pause too short to call the car full, where the end asks for it
    ],
)
def test_anything_else_ends_as_before(changes: dict[str, Any]) -> None:
    assert not left_on.leave_on(_facts(**changes))


# ---------------------------------------------------------------------------- the core


def _run(session: ChargeSession, *events: ev.Event) -> tuple[ChargeSession, list[tuple[str, str]]]:
    commands: tuple = ()
    for event in events:
        session, commands = decide(session, event, T0)
    return session, [(command.kind, getattr(command, "reason", "")) for command in commands if command.kind != "keep"]


LEFT_ON = ChargeSession(plugged=True, owner=OWNER_LEFT_ON)


@pytest.mark.parametrize("owner", [OWNER_PLAN, OWNER_TOP_OFF])
def test_the_core_leaves_the_plans_own_charge_on_with_no_command(owner: str) -> None:
    session, commands = _run(ChargeSession(plugged=True, owner=owner), ev.LeaveOn(source=ev.LEAVE_ON_TOP_OFF_END))
    assert session.owner == OWNER_LEFT_ON and commands == []


@pytest.mark.parametrize(
    "session",
    [
        ChargeSession(owner="person"),
        ChargeSession(owner=OWNER_SOLAR),
        ChargeSession(owner=OWNER_NONE),
        ChargeSession(owner=OWNER_PLAN, manual=ManualPause("stop", "plug_in")),
        ChargeSession(owner=OWNER_PLAN, span_pause="until_resumed"),
        ChargeSession(owner=OWNER_PLAN, guest_met=True),
    ],
)
def test_the_core_leaves_nothing_on_that_is_not_the_plans_or_under_a_pause(session: ChargeSession) -> None:
    after, commands = _run(session, ev.LeaveOn())
    assert after == session and commands == []


def test_nothing_that_spares_a_persons_charge_stops_one_left_on() -> None:
    assert window_end_spared(LEFT_ON)
    assert _run(LEFT_ON, ev.WindowEnd())[1] == []
    assert _run(LEFT_ON, ev.FinalWindowEnd())[1] == []
    # The next departure's plan installed outside its windows: its re-arm keeps it.
    assert _run(LEFT_ON, ev.Rearm(past_last=False, charging=True, connected=True))[1] == []
    assert _run(LEFT_ON, ev.Rearm(past_last=True, control_on=True))[1] == []
    # Preconditioning: the charger reports a charge outside a window, with a window ahead or Auto waiting for prices.
    report = ev.ChargerReportedOn(charging=True, was_on=False, window_ahead_outside=True, connected=True)
    session, commands = _run(LEFT_ON, report)
    assert commands == [] and session.owner == OWNER_LEFT_ON and not session.held
    hold = ev.Recheck(what=ev.RECHECK_HOLD, control_on=True, window_ahead_outside=True)
    assert _run(LEFT_ON, hold)[1] == []
    stray = ev.Recheck(what=ev.RECHECK_STRAY, control_on=True, plan_present=True)
    assert _run(LEFT_ON, stray)[1] == []
    # Nor the sun.
    assert _run(LEFT_ON, ev.SolarStop())[1] == []
    assert _run(LEFT_ON, ev.SolarStop(take_over=True, charging=True))[1] == []


def test_the_next_plans_window_takes_it_over() -> None:
    session, commands = _run(LEFT_ON, ev.WindowStart(open_window_start=T0, connected=True))
    assert commands == [("start", "plan_window")]
    session, _ = _run(session, ev.CommandResult(command="start", reason="plan_window"))
    assert session.owner == OWNER_PLAN
    # Already on at a plug-in or a report inside an open window: claimed, with no command to the charger.
    session, commands = _run(LEFT_ON, ev.ChargerReportedOn(charging=True, was_on=True, window_open=True))
    assert commands == [("start", "claim")]
    session, _ = _run(session, ev.CommandResult(command="start", reason="claim"))
    assert session.owner == OWNER_PLAN


@pytest.mark.parametrize(
    "event",
    [
        ev.Unplug(previous=True),
        ev.PlugIn(previous=False),  # an unplug nobody saw
    ],
)
def test_the_core_ends_it_at_the_unplug_and_stops_the_charger_once(event: ev.Event) -> None:
    """Left on, the charger would charge the next car at any price: the hold sees only a charge it turns on."""
    session, commands = _run(LEFT_ON, event)
    assert session.owner == OWNER_NONE and commands == [("stop", "left_on")]
    # Its task decides it again under the lock: the plain stop of a plan's end, nobody's Stop.
    recheck = ev.Recheck(what=ev.RECHECK_LEFT_ON, control_on=True)
    session, commands = _run(session, recheck)
    assert commands == [("stop", "left_on")]
    session, _ = _run(session, ev.CommandResult(command="stop", reason="left_on"))
    assert session.owner == OWNER_NONE and session.pending == () and session.manual is None
    assert not session.held and not session.held_off_by_person and not session.balancing_paused


@pytest.mark.parametrize(
    "session, recheck",
    [
        # Already off: nothing to stop.
        (ChargeSession(plugged=False), ev.Recheck(what=ev.RECHECK_LEFT_ON, control_on=False)),
        # A plan's window took the next car's charge meanwhile, or a person started it.
        (ChargeSession(plugged=True, owner=OWNER_PLAN), ev.Recheck(what=ev.RECHECK_LEFT_ON, control_on=True)),
        (ChargeSession(plugged=True, owner="person"), ev.Recheck(what=ev.RECHECK_LEFT_ON, control_on=True)),
        # A start of ours on its way.
        (ChargeSession(plugged=True), ev.Recheck(what=ev.RECHECK_LEFT_ON, control_on=True, start_pending=True)),
        # The sun's charge.
        (ChargeSession(plugged=True, owner=OWNER_SOLAR), ev.Recheck(what=ev.RECHECK_LEFT_ON, control_on=True)),
    ],
)
def test_its_task_stops_nothing_something_else_took(session: ChargeSession, recheck: ev.Recheck) -> None:
    assert _run(session, recheck)[1] == []


def test_the_core_stops_a_charge_left_on_after_a_gap() -> None:
    """A gap the car may have left in: the task finds it still left on, and stops it once as nobody's."""
    session, commands = _run(LEFT_ON, ev.Recheck(what=ev.RECHECK_LEFT_ON, control_on=True))
    assert commands == [("stop", "left_on")] and session.owner == OWNER_NONE
    session, _ = _run(session, ev.CommandResult(command="stop", reason="left_on", executed=False))
    assert session.owner == OWNER_NONE, "not left on for a car that may be another"


def test_the_core_ends_it_when_the_charger_is_seen_off() -> None:
    """Its own button, its app: nothing more to stop."""
    session, commands = _run(LEFT_ON, ev.ChargerReportedOff(connected=True))
    assert session.owner == OWNER_NONE and commands == []


def test_the_core_ends_it_at_a_persons_stop() -> None:
    session, commands = _run(LEFT_ON, ev.PersonStop(connected=True))
    assert commands == [("stop", "person")]
    session, _ = _run(session, ev.CommandResult(command="stop", reason="person"))
    assert session.owner == OWNER_NONE


def test_load_balancing_pauses_and_gives_it_back() -> None:
    session, commands = _run(LEFT_ON, ev.BalancingPause(was_on=True, code="pause"))
    assert commands == [("stop", "balancing")]
    session, _ = _run(session, ev.CommandResult(command="stop", reason="balancing"))
    assert session.balancing_paused and session.paused_origin == OWNER_LEFT_ON
    assert window_end_spared(session), "held back, it is still the car's"
    session, commands = _run(session, ev.BalancingResume())
    assert commands == [("start", "balancing_resume")]
    session, _ = _run(session, ev.CommandResult(command="start", reason="balancing_resume"))
    assert session.owner == OWNER_LEFT_ON and not session.spotnav_resumed
    assert OWNER_LEFT_ON in SAFETY_STOP_HELD


def test_a_restart_forgets_it() -> None:
    """Memory only: the stored record names nobody's charge, and an earlier build can still read it."""
    stored = LEFT_ON.to_store()
    assert stored["owner"] == OWNER_NONE
    assert ChargeSession.from_store(stored) == LEFT_ON.stored()
    paused = ChargeSession(plugged=True, balancing_paused=True, paused_origin=OWNER_LEFT_ON)
    assert ChargeSession.from_store(paused.to_store()).paused_origin is None
    # A debug bundle keeps it.
    assert ChargeSession.from_json(LEFT_ON.to_json()).owner == OWNER_LEFT_ON
    # Read back, the charge the charger still runs is the charger's own, as after any restart.
    session, _ = _run(ChargeSession.from_store(stored), ev.Restart())
    assert session.owner in (OWNER_NONE, OWNER_CHARGER_SELF)


# ---------------------------------------------------------------------------- the controller


async def test_a_full_car_at_the_departure_is_left_on(hass: HomeAssistant, freezer: Any) -> None:
    """The issue's night: the plan's last window ends at the departure with the car already full."""
    end_in = dt_util.utcnow() + timedelta(minutes=10)
    controller, charger, _ = await _charging_at_the_window_end(
        hass, freezer, amps=0.0, to_vehicle_limit=True, departure=end_in
    )
    assert controller.plan is None and controller.top_off_until is None
    assert charger.stops == 0 and controller.left_on and controller.charge_control_on
    assert controller._runner.session.owner == OWNER_LEFT_ON  # noqa: SLF001
    assert controller.completion_record is not None and controller.completion_record["reason"] == "plan_done"
    # Cabin preconditioning at the departure: the car draws again, and nothing stops it.
    charger.amps(12.0)
    await _later(hass, freezer, 20 * 60)
    charger.amps(0.0)
    await _later(hass, freezer, 3600)
    assert charger.stops == 0 and controller.left_on
    await controller.async_shutdown()


async def test_a_top_off_that_ends_full_is_left_on(hass: HomeAssistant, freezer: Any) -> None:
    controller, charger, _ = await _charging_at_the_window_end(hass, freezer, to_vehicle_limit=True)
    assert controller.top_off_until is not None
    charger.amps(0.0)
    await _later(hass, freezer, 150)
    assert controller.plan is None and controller.top_off_until is None
    assert charger.stops == 0 and controller.left_on
    assert controller.completion_record is not None and controller.completion_record["reason"] == "vehicle_full"
    await controller.async_shutdown()


async def _idle_before_the_window_end(
    hass: HomeAssistant, freezer: Any, idle_s: float, *, departure_at_end: bool = False
) -> tuple[ChargingController, Charger]:
    """A plan to the car's own limit charging at 10 A, the car then drawing nothing for the window's last `idle_s`."""
    charger = Charger(hass)
    controller = await _controller(hass)
    end = dt_util.utcnow() + timedelta(minutes=10)
    await controller.async_install(_plan(end, to_vehicle_limit=True, departure=end if departure_at_end else None))
    await hass.async_block_till_done()
    charger.amps(10.0)
    await hass.async_block_till_done()
    await _later(hass, freezer, 600 - idle_s)
    charger.amps(0.0)
    await hass.async_block_till_done()
    await _later(hass, freezer, idle_s)
    return controller, charger


async def test_a_brief_pause_at_the_window_end_is_topped_off_not_left_on(hass: HomeAssistant, freezer: Any) -> None:
    """Half a minute at 0 A when the last window ends is no full car: the top-off watches it, its deadline bounding it,
    and leaves it on once it has drawn nothing for the idle time, counted from before the window's end."""
    controller, charger = await _idle_before_the_window_end(hass, freezer, 30)
    assert controller.top_off_until is not None and controller.plan is not None
    assert not controller.left_on and charger.stops == 0
    await _later(hass, freezer, 90)
    assert controller.plan is None and controller.top_off_until is None
    assert controller.left_on and charger.stops == 0
    assert controller.completion_record is not None and controller.completion_record["reason"] == "vehicle_full"
    await controller.async_shutdown()


async def test_a_brief_pause_that_draws_again_is_topped_off_as_any(hass: HomeAssistant, freezer: Any) -> None:
    controller, charger = await _idle_before_the_window_end(hass, freezer, 30)
    assert controller.top_off_until is not None
    charger.amps(8.0)
    await _later(hass, freezer, 600)
    assert controller.top_off_until is not None and not controller.left_on and charger.stops == 0
    await _later(hass, freezer, 3600)
    assert controller.plan is None and charger.stops == 1 and not controller.left_on, "the deadline stops it"
    await controller.async_shutdown()


async def test_a_car_idle_through_the_windows_last_minutes_is_left_on(hass: HomeAssistant, freezer: Any) -> None:
    controller, charger = await _idle_before_the_window_end(hass, freezer, 150)
    assert controller.plan is None and controller.top_off_until is None
    assert controller.left_on and charger.stops == 0
    assert controller.completion_record is not None and controller.completion_record["reason"] == "plan_done"
    await controller.async_shutdown()


async def test_a_brief_pause_at_the_departure_is_stopped(hass: HomeAssistant, freezer: Any) -> None:
    """The window ends at the departure: no room for a top-off, and too short a pause to call the car full."""
    controller, charger = await _idle_before_the_window_end(hass, freezer, 30, departure_at_end=True)
    assert controller.plan is None and controller.top_off_until is None
    assert charger.stops == 1 and not controller.left_on
    await controller.async_shutdown()


@pytest.mark.parametrize("plan", [{"target": 70.0}, {}])
async def test_a_plan_below_the_cars_limit_still_stops(hass: HomeAssistant, freezer: Any, plan: dict[str, Any]) -> None:
    """A target below the car's own limit (80 %), or an ordinary manual amount: left on, it would charge past it."""
    controller, charger, _ = await _charging_at_the_window_end(hass, freezer, amps=0.0, **plan)
    assert controller.plan is None and charger.stops == 1 and not controller.left_on
    await controller.async_shutdown()


async def test_a_car_still_drawing_at_the_top_offs_deadline_is_stopped(hass: HomeAssistant, freezer: Any) -> None:
    controller, charger, _ = await _charging_at_the_window_end(hass, freezer, to_vehicle_limit=True)
    await _later(hass, freezer, 61 * 60)
    assert controller.plan is None and controller.top_off_until is None
    assert charger.stops == 1 and not controller.left_on
    await controller.async_shutdown()


async def test_a_blind_charger_is_stopped(hass: HomeAssistant, freezer: Any) -> None:
    """No current, power or status: nothing tells whether the car draws, so nothing is left on."""
    charger = Charger(hass)
    controller = ChargingController(hass, "entry_blind", {CONF_CHARGE_CONTROL: SWITCH}, vehicle_limit_reader=lambda _v: 80.0)
    await controller.async_initialize()
    end = dt_util.utcnow() + timedelta(minutes=10)
    await controller.async_install(_plan(end, to_vehicle_limit=True))
    await hass.async_block_till_done()
    assert controller.car_drawing() is None
    await _later(hass, freezer, 600)
    assert controller.plan is None and charger.stops == 1 and not controller.left_on
    await controller.async_shutdown()


def _later_plan(*, hours_ahead: float = 3.0, to_vehicle_limit: bool = False) -> ChargingPlan:
    start = dt_util.utcnow() + timedelta(hours=hours_ahead)
    return _plan(start + timedelta(hours=1), to_vehicle_limit=to_vehicle_limit)


async def _left_on(hass: HomeAssistant, freezer: Any) -> tuple[ChargingController, Charger]:
    controller, charger, _ = await _charging_at_the_window_end(hass, freezer, amps=0.0, to_vehicle_limit=True)
    assert controller.left_on and charger.stops == 0
    return controller, charger


async def test_preconditioning_is_not_stopped_by_the_hold_the_rearm_or_the_price_wait(
    hass: HomeAssistant, freezer: Any
) -> None:
    controller, charger = await _left_on(hass, freezer)

    # Auto waits for prices with no plan: a charge running then is held, but not this one.
    controller.set_price_wait_probe(lambda: True)
    charger.amps(9.0)
    await hass.async_block_till_done()
    controller.look_at_price_wait()
    await _later(hass, freezer, 120)
    assert charger.stops == 0 and controller.left_on
    controller.set_price_wait_probe(None)

    # The next departure's plan is installed outside its windows: its re-arm stops no charge of the car's own.
    await controller.async_install(_later_plan())
    await hass.async_block_till_done()
    assert controller.plan is not None and charger.stops == 0 and controller.left_on
    assert controller.hold_until is None, "nothing is held back for that window"
    assert not controller.self_started_charge(), "not the charger's own charge, for the sun to take or stop"

    # Preconditioning comes and goes; the charger reports it charging.
    charger.amps(0.0)
    await _later(hass, freezer, 600)
    charger.amps(11.0)
    await _later(hass, freezer, 600)
    assert charger.stops == 0 and controller.left_on
    await controller.async_shutdown()


async def test_the_next_plans_window_owns_it_and_its_end_ends_it_as_usual(hass: HomeAssistant, freezer: Any) -> None:
    controller, charger = await _left_on(hass, freezer)
    await controller.async_install(_later_plan(hours_ahead=1.0))
    await hass.async_block_till_done()
    assert controller.left_on and charger.stops == 0

    charger.amps(10.0)
    await _later(hass, freezer, 3600 + 60)
    assert not controller.left_on and controller.charge_origin == "plan_window", "the window took it over"
    assert charger.stops == 0

    # An ordinary amount: its window's end stops it, as any plan's.
    await _later(hass, freezer, 3600)
    assert controller.plan is None and charger.stops == 1 and not controller.left_on
    await controller.async_shutdown()


async def _unplugged(hass: HomeAssistant, freezer: Any) -> tuple[ChargingController, Charger, list[bool | None]]:
    controller, charger = await _left_on(hass, freezer)
    connected: list[bool | None] = [True]
    controller.adapter.vehicle_connected = lambda: connected[0]  # type: ignore[method-assign]
    hass.states.async_set(SWITCH, "on", {"stamp": 1})
    await hass.async_block_till_done()
    assert controller.left_on

    connected[0] = False
    hass.states.async_set(SWITCH, "on", {"stamp": 2})
    await hass.async_block_till_done()
    return controller, charger, connected


async def test_the_unplug_ends_it_and_stops_the_charger_once(hass: HomeAssistant, freezer: Any) -> None:
    """Left on, the charger would charge the next car at any price; the plan's end would have stopped it."""
    controller, charger, _ = await _unplugged(hass, freezer)
    assert not controller.left_on and charger.stops == 1
    assert hass.states.get(SWITCH).state == "off"
    assert not controller.held_off_by_person and controller._runner.session.manual is None  # noqa: SLF001
    assert controller._runner.session.pending == ()  # noqa: SLF001
    await _later(hass, freezer, 600)
    assert charger.stops == 1, "once"
    await controller.async_shutdown()


async def test_after_the_unplug_a_car_plugged_in_with_no_plan_does_not_charge(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Auto off, the need met or a guest with no plan: nothing decides a charge, so the car must not charge. A plan's
    window then starts it as after any plan's end: the stop was no person's and holds nothing back."""
    controller, charger, connected = await _unplugged(hass, freezer)
    calls = len(charger.calls)
    connected[0] = True
    hass.states.async_set(SWITCH, "off", {"stamp": 3})
    await hass.async_block_till_done()
    await _later(hass, freezer, 3600)
    assert charger.calls[calls:] == [] and hass.states.get(SWITCH).state == "off" and not controller.charging

    await controller.async_install(_plan(dt_util.utcnow() + timedelta(hours=1)))
    await hass.async_block_till_done()
    assert charger.calls[calls:] == ["turn_on"], "the next plan's open window starts it"
    await controller.async_shutdown()


async def test_a_gap_in_the_connection_ends_it_with_the_stop(hass: HomeAssistant, freezer: Any) -> None:
    """The charger says nothing for a while (offline, a cloud outage) and then a car again: it may be another, or the
    car may have left and come back. The charge is not left on for it: the charger is stopped once."""
    controller, charger = await _left_on(hass, freezer)
    connected: list[bool | None] = [True]
    controller.adapter.vehicle_connected = lambda: connected[0]  # type: ignore[method-assign]
    hass.states.async_set(SWITCH, "on", {"stamp": 1})
    await hass.async_block_till_done()
    connected[0] = None
    hass.states.async_set(SWITCH, "on", {"stamp": 2})
    await hass.async_block_till_done()
    assert controller.left_on and charger.stops == 0, "a gap alone ends nothing"

    connected[0] = True
    hass.states.async_set(SWITCH, "on", {"stamp": 3})
    await hass.async_block_till_done()
    assert not controller.left_on and charger.stops == 1
    await _later(hass, freezer, 600)
    assert charger.stops == 1
    await controller.async_shutdown()


async def test_a_persons_stop_ends_it(hass: HomeAssistant, freezer: Any) -> None:
    controller, charger = await _left_on(hass, freezer)
    await controller.async_stop(by_person=True)
    await hass.async_block_till_done()
    assert charger.stops == 1 and not controller.left_on
    await controller.async_shutdown()


async def test_a_restart_forgets_it_and_todays_rules_apply(hass: HomeAssistant, freezer: Any) -> None:
    controller, charger = await _left_on(hass, freezer)
    await controller.async_shutdown()

    restarted = await _controller(hass)
    await hass.async_block_till_done()
    assert not restarted.left_on and charger.stops == 0, "the restart itself stops nothing"
    # The next departure's plan installed outside its windows stops the charge then, as any nobody here started.
    await restarted.async_install(_later_plan())
    await hass.async_block_till_done()
    assert charger.stops == 1
    await restarted.async_shutdown()


async def test_a_car_that_ends_the_plans_charge_full_inside_a_window_is_left_on(
    hass: HomeAssistant, freezer: Any
) -> None:
    """Full at its own limit before the window ends (read full): the plan ends, nothing is stopped."""
    controller, halo, told = await _charging_in_window(hass, freezer, Car(100.0, estimated=False))
    halo.amps(0.0)
    await _later(hass, freezer, PLAN_CAR_IDLE_S + 30)
    assert controller.plan is None and halo.stops == 0 and controller.left_on
    assert controller.target_stop_record is None
    assert controller.completion_record is not None and controller.completion_record["reason"] == "vehicle_full"
    assert told == [("ev6", True)]
    await _later(hass, freezer, 4 * 3600)
    assert halo.calls == ["turn_on"], "no later window starts the full car again, nothing stops it"
    await controller.async_shutdown()


async def test_a_car_that_ends_a_lower_target_inside_a_window_is_stopped(hass: HomeAssistant, freezer: Any) -> None:
    controller, halo, _ = await _charging_in_window(hass, freezer, Car(79.5, estimated=False), target=80.0)
    halo.amps(0.0)
    await _later(hass, freezer, PLAN_CAR_IDLE_S + 30)
    assert controller.plan is None and halo.stops == 1 and not controller.left_on
    await controller.async_shutdown()
