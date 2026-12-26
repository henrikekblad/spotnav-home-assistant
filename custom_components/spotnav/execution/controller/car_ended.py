"""The car ending a charge by itself: the record of it the core keeps, what it holds back (a window, a wait for the
car's level), the plan watch that sees the car stop taking the plan's charge, and the end of the plan it may make."""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from ..target_stop import car_ended_full, charge_ceiling_percent, SOC_FRESH_MAX_AGE_S, SocReading
from .. import top_off
from ..ownership_state import CarEndedRecord
from ...core import events as core_events
from ..charger_connection import FINISHED as CONNECTION_FINISHED
from ...core.ownership import (
    car_ended_awaits_level,
    car_ended_done_for_session,
    car_ended_waits,
    car_ended_holds_window as core_car_ended_holds_window,
    car_ended_reads_level,
    CarFacts,
    NO_CAR_FACTS,
)
from ...core.session import CarEnded as EndedRecord, ChargeSession
from ...site.solar_surplus import SolarConfig
from .const import AUTOMATIC_START, AUTOMATIC_STOP
from .decide import car_ended as decide
from .decide.windows import open_window_start
from .plan_record import ChargingPlan
from .records import _ended_record

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class CarEnded(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    def _car_ended_holds_window(self) -> bool:
        """Whether the car ended a person's charge by itself in this plug-in (`async_note_car_ended`) and the
        window open now is not to start it again.

        A car known full (`core.ownership.car_ended_known_full`) keeps every later window of the plug-in from
        starting it, unless its state of charge has dropped since by the hysteresis the sun's rules use
        (`SOC_DROP_PCT`): the need grew. After the plan's own charge, a car that drew and then stopped with no level
        read to show room keeps every later window from starting it until the local midnight after the end, a level
        read since that shows room, or a plan for another need (`core.ownership.car_ended_done_for_session`). A car
        that only refused before drawing (its own timer or departure schedule), a person's charge it stopped, or a
        car that refused load balancing's probes skips just the window already open then; a later window charges it
        as planned."""
        holds, facts = self._car_ended_hold()
        if facts is not None:
            self._core_car_facts = facts
        return holds

    def _car_ended_hold(self) -> tuple[bool, CarFacts | None]:
        """`_car_ended_holds_window` without keeping its facts for the core's event: whether the window open now holds, and the car facts
        it was decided on (`None` when no window is open or nothing ended). The rule is the core's
        (`core.ownership.car_ended_holds_window`), on the car-ended record and the car facts read now."""
        record = _ended_record(self._car_ended)
        if record is None or self.plan is None:
            return False, None
        try:
            windows = self.plan.windows
        except ValueError:
            return False, None
        open_start = open_window_start(windows, dt_util.utcnow())
        if open_start is None:
            return False, None
        facts = self._car_facts(record)
        holds = core_car_ended_holds_window(ChargeSession(car_ended=record), open_window_start=open_start, facts=facts)
        return holds, facts

    def _car_plan_facts(self) -> CarFacts:
        """The plan's part of the car facts (`core.ownership.CarFacts`): its target, its car, and the level a car read
        at the end must have reached to be known full for it (the car's own ceiling when the plan charges to it, else
        the target). None known with no plan."""
        plan = self.plan
        if plan is None:
            return NO_CAR_FACTS
        full_at = (
            charge_ceiling_percent(self.vehicle_limit_percent(plan.vehicle_id))
            if self.charges_to_vehicle_limit()
            else plan.target_soc_percent
        )
        return CarFacts(plan_target=plan.target_soc_percent, plan_vehicle=plan.vehicle_id, plan_full_at=full_at)

    def _car_facts(
        self,
        record: EndedRecord,
        reads: Callable[[EndedRecord | None, CarFacts], bool] = car_ended_reads_level,
    ) -> CarFacts:
        """What the car-ended rule reads besides the record, read now: the plan's part, and the record's car's level
        only when the rule reads it (`reads`: whether its need grew, or a level read since the end): a reading may move
        and save its estimate's anchor."""
        facts = self._car_plan_facts()
        if not reads(record, facts) or self._soc_reader is None:
            return facts
        try:
            car = self._car_ended_car()
            reading = self._soc_reader(car)
        except Exception:  # noqa: BLE001 - an unreadable car says nothing new
            _LOGGER.debug("car_facts: ignored failure (an unreadable car says nothing new)", exc_info=True)
            return facts
        if reading is None or reading.soc_percent is None:
            return facts
        read_at = None if reading.age_s is None else dt_util.utcnow() - timedelta(seconds=max(0.0, reading.age_s))
        return replace(
            facts,
            car_level=reading.soc_percent,
            car_level_at=read_at,
            car_level_full=self._car_ended_level_full(reading, car),
        )

    @property
    def car_ended_holds_charge(self) -> bool:
        """Whether the car ended the plan's charge by itself and the window open now is not to start it again
        (`_car_ended_holds_window`, a wait for its level among them): load balancing neither resumes nor probes a
        plan's charge it holds back then. A charge that is not the plan's (a person's, the sun's) is not held here.

        A wait for the car's level that ended (a level read below the target, a raised target) holds nothing more,
        though the window open at the end would still skip a start: the charge control the watch's end leaves on lets
        the car take what it wants then, and load balancing gives back the charge it holds back the same way."""
        paused = self._balancing.charge
        if self._balancing.paused and paused is not None and not paused[1]:
            return False
        holds, facts = self._car_ended_hold()
        return decide.car_ended_holds_charge(holds, _ended_record(self._car_ended), facts)

    @property
    def plug_in_generation(self) -> int:
        """Which plug-in this is: changes with every plug-in and unplug this controller sees."""
        return self._session_generation

    def _car_ended_awaits_level(self) -> bool:
        """Whether the plan waits for the car's level after the car ended its charge short of the target
        (`_car_ended_wait`): every window holds, the one open then and every later one, until a level read after
        the end says the car is below the target (`_car_ended_level_since`, by more than the margin a car that ended
        a charge may read below its goal and still be full), the car is unplugged or plugged in again, the target is
        raised above the one the car ended at, or a person starts the charge. A level read since at the target ends
        the plan instead (`_enforce_target_locked`). The rule is the core's (`core.ownership.car_ended_awaits_level`).

        Before, only the window open at the end was skipped and a later one started a car that took nothing (the
        field night of 14 October: an estimate of 86 % against a target of 91 % for a car that was full)."""
        record = _ended_record(self._car_ended)
        if record is None or record.wait is None or self.plan is None:
            return False
        return car_ended_awaits_level(record, self._car_facts(record, car_ended_waits))

    def _car_ended_level_since(self, car: str | None) -> SocReading | None:
        """The level of `car` (`_car_ended_car`) read after it ended the plan's charge (`_car_ended_at`), or `None`: a reading made after
        it, or an estimate carried from one."""
        ended_at = self._car_ended.at
        if ended_at is None or self._soc_reader is None:
            return None
        try:
            reading = self._soc_reader(car)
        except Exception:  # noqa: BLE001 - an unreadable car says nothing new
            _LOGGER.debug("car_ended_level_since: ignored failure (an unreadable car says nothing new)", exc_info=True)
            return None
        if reading is None or reading.soc_percent is None or reading.age_s is None:
            return None
        read_at = dt_util.utcnow() - timedelta(seconds=max(0.0, reading.age_s))
        return reading if read_at > ended_at else None

    def _car_ended_level_full(self, reading: SocReading, car: str | None) -> bool:
        """Whether a level of `car` read after it ended the plan's charge says it is full for the plan
        (`target_stop.car_ended_full`): for a plan that names no car, at `car`'s own limit."""
        plan = self.plan
        return plan is not None and car_ended_full(
            reading,
            target_soc_percent=plan.target_soc_percent,
            vehicle_max_percent=self.vehicle_limit_percent(plan.vehicle_id or car),
        )

    def car_ended_waits_for(self, *, target_percent: float | None, vehicle_id: str | None) -> bool:
        """Whether the planner waits for the car's level rather than plan the target again
        (`vehicle_update_wait`): the car ended the plan's charge short of the target with no level read then that
        says it is full, for this car, and the target is not raised above the one it ended at. Whether a level was
        read since is the planner's own (the reading's age)."""
        return decide.car_ended_waits_for(
            self._car_ended.wait,
            ended_at=self._car_ended.at,
            ended_vehicle=self._car_ended.vehicle,
            target_percent=target_percent,
            vehicle_id=vehicle_id,
        )

    @property
    def car_ended_wait(self) -> dict[str, Any] | None:
        """For the status: the car ended the plan's charge and nothing since says its level is below the target, and
        it is not drawing now. `{"soc_percent", "estimated", "target_percent"}`: the level it ended at (`None` when
        none was known), whether that was an estimate, and the target then; `None` otherwise."""
        wait = self._car_ended.wait
        if wait is None or self._car_ended.at is None:
            return None
        car = self._car_ended_car()
        level = self._car_ended_level_since(car)
        level_full = None if level is None else self._car_ended_level_full(level, car)
        return decide.car_ended_wait_status(
            wait,
            ended_at=self._car_ended.at,
            level_full=level_full,
            drawing=level_full is not False and self._car_drawing_now(),
        )

    def _charger_says_finished(self) -> bool:
        """Whether the charger's own status says the car finished the charge (`charger_connection.FINISHED`)."""
        return self.adapter.connection()[0] == CONNECTION_FINISHED

    @property
    def car_ended_done(self) -> dict[str, Any] | None:
        """For the status: the car stopped taking the plan's charge by itself and the plan is done for the plug-in
        (`core.ownership.car_ended_done_for_session`), and it is not drawing now. `{"until"}`: when windows charge it
        again at the latest (the local midnight after the end); a level read that shows room, a plan for another need
        or a person's Start does sooner. `None` otherwise."""
        record = _ended_record(self._car_ended)
        if record is None or record.plan_done_until is None or self.plan is None:
            return None
        facts = self._car_facts(record)
        if not car_ended_done_for_session(record, facts, at=dt_util.utcnow()) or self._car_drawing_now():
            return None
        return {"until": record.plan_done_until}

    def _car_drawing_now(self) -> bool:
        """Whether the car draws current now (`_car_drawing`); what cannot be read is not drawing."""
        try:
            return self._car_drawing() is True
        except Exception:  # noqa: BLE001 - what cannot be read is not drawing
            _LOGGER.debug("car_drawing_now: ignored failure (what cannot be read is not drawing)", exc_info=True)
            return False

    async def async_note_car_ended(self, vehicle_id: str | None = None) -> dict[str, Any]:
        """The car ended a person's charge by itself (it is full, or stopped drawing): no window of the plan
        starts it again in this plug-in unless its need grew (`_car_ended_holds_window`), and the sun's
        rules wait afresh, as after a charge they ran that the car ended (`_seed_ended`): tried again after the
        first retry from now, at once after a new plug-in. `vehicle_id` is the car whose state of charge is
        read for it. Returns the record's facts for the core's `CarEnded` (fed by the execution boundary, whose
        feed this is): the core's record is the one it decides from them."""
        async with self._lock:
            now = dt_util.utcnow()
            reading = None
            if self._soc_reader is not None:
                try:
                    reading = self._soc_reader(vehicle_id)
                except Exception:  # noqa: BLE001 - an unreadable car is a state of charge not known
                    _LOGGER.debug("async_note_car_ended: ignored failure (an unreadable car is a state of charge not known)", exc_info=True)
                    reading = None
            # Only a read state of charge says whether the car is full (`core.ownership.car_ended_known_full`), never
            # an estimate carried forward. A person's charge the car ended waits for nothing: only the plan's own
            # charge does.
            soc = None if reading is None or getattr(reading, "estimated", False) else reading.soc_percent
            # A record kept from an earlier charge (its retry long past) must not let the sun start the car the
            # watch just found full: the wait starts now.
            retry_s = SolarConfig().ended_retry_s
            self._solar_car_ended = {
                "cause": "car_stopped",
                "retry_at": (now + timedelta(seconds=retry_s)).isoformat(),
                "next_retry_s": retry_s * 2.0,
                "context": {
                    "plugged_in_at": None if self._plugged_in_at is None else self._plugged_in_at.isoformat(),
                    "soc_percent": soc,
                    "limit_percent": None,
                    "target_percent": None,
                },
            }
            await self._async_save_quietly()
            return {"soc": soc, "vehicle": vehicle_id}

    @property
    def car_ended_at(self) -> datetime | None:
        """When the car last ended a charge by itself in this plug-in (a person's, or the plan's), or `None`."""
        return self._car_ended.at

    def set_car_ended_observer(self, observer: Callable[[str | None, bool], None] | None) -> None:
        """Who is told when the car ended the plan's charge by itself: the car whose level was read, and whether
        that level says it is full (the planner plans again, and the car is asked once for a fresh reading)."""
        self._car_ended_observer = observer

    def set_reading_asker(self, asker: Callable[[str | None], bool] | None) -> None:
        """Who asks a car's integration to read the car again (`vehicle_refresh.async_ask_vehicle_update`): called
        with the car when only an estimate says the target is reached, it answers whether a re-read was asked (a car
        with nothing to re-read offers none). Without one, the estimate decides at once (`confirm_estimate`)."""
        self._reading_asker = asker

    async def async_note_limit_raised(self, vehicle_id: str) -> bool:
        """A person raised `vehicle_id`'s own charge limit through SpotNav: when that car (the record's, else the car
        Auto plans for) ended the plan's charge and the windows are held for it, they are held no more, and a window
        open now starts as a re-arm starts it, as an automatic start (`_automatic`): a pause or a person's Stop keeps it
        from starting anything. Returns whether a hold ended."""
        async with self._automatic(AUTOMATIC_START) as allowed:
            record = self._car_ended
            if record.at is None or (record.wait is None and record.plan_done_until is None):
                return False
            if self._car_ended_car() != vehicle_id:
                return False
            _LOGGER.info(
                "SpotNav charger %s: the car's charge limit was raised after it ended the charge; the plan charges again",
                self.entry_id,
            )
            self._runner.feed(core_events.CarLimitRaised())
            await self._async_save_quietly()
            if allowed and self.plan is not None and not self._control_on and self._open_window_end() is not None:
                await self._reschedule_locked()
            self._notify()
            return True

    def set_planned_car(self, resolver: Callable[[], str | None] | None) -> None:
        """Who says which car Auto plans for (`None`: none known, or a guest's), for a plan that names no car: its
        level may end the hold of a plan the car's end made done (`_car_ended_car`)."""
        self._planned_car = resolver

    def _car_ended_car(self) -> str | None:
        """The car whose level is read after the end: the record's, else, while the plan is done for the plug-in (a
        plan of kWh names no car), the car Auto plans for. It only ever ends that hold: without a level read that
        shows room the hold is the same as with no car."""
        record = self._car_ended
        if record.vehicle is not None or record.plan_done_until is None or self._planned_car is None:
            return record.vehicle
        return self._planned_car()

    @callback
    def note_car_refused_probe(self) -> None:
        """Load balancing's battery probes found the car taking nothing, in a row, with the charger saying so too
        (`site/battery_probe.py`, `car_refused`): the car has ended the plan's charge by itself, though load balancing
        holds that charge back and the watch (`PlanChargeWatch`) cannot see it. Handled as the watch's end, under the
        lock (`_async_plan_car_ended`)."""
        if self._shut_down:
            return
        self._async_spawn(
            self._async_plan_car_ended(by_probe=True), "the car's end of the plan's charge, seen by the battery probe"
        )

    @callback
    def _look_at_plan_charge_timer(self, _now: datetime) -> None:
        self._car_plug_tick()
        if self.hands_off:
            # The car discharges through the charger: nothing it shows is the car ending or refusing a charge.
            self._plan_watch.reset()
            return
        # A car at 0 A reports nothing new: whether it draws nothing is looked at here too (`_observe_car_idle`).
        self._observe_car_idle()
        # The car refusing the offered current first: a start in the car begins the plan watch's idle clock again.
        self._look_at_car_start()
        # A target above the car's own limit: the limit raised as the car nears it (`vehicles/vehicle_limit_raise.py`),
        # or, once none came after the car ended the plan's charge, no longer expected in this plug-in.
        self._look_at_limit_raise()
        self._look_at_limit_raise_give_up()
        self._look_at_plan_charge()

    @callback
    def _look_at_plan_charge(self) -> None:
        """One look at the plan's charge in an open window (`PlanChargeWatch`): the car ending it by itself is
        handled under the lock (`_async_plan_car_ended`)."""
        if self._shut_down:
            return
        if self.hands_off:
            # The car discharges through the charger: the watch begins afresh once the discharge ends.
            self._plan_watch.reset()
            return
        in_window = self.plan is not None and self.top_off_until is None and self._open_window_end() is not None
        facts = self.charge_progress_facts()
        ended = self._plan_watch.observe(
            now=dt_util.utcnow(),
            plan_charge=in_window and self._is_plan_charge and not self._target_stopping,
            control_on=self._control_on,
            drawing=top_off.car_drawing(
                connector_status=facts.connector_status,
                current_a=facts.current_import_a,
                power_mode=facts.power_mode,
                power_w=facts.power_w,
                idle_power_w=facts.idle_power_w,
            ),
            connector_status=facts.connector_status,
            held=self.adapter.held_by_charger(),
            balancing_paused=self._balancing.paused or self.balancing_stop_on_its_way,
            start_pending=self.start_pending,
            phase_switch_settling=self.phase_switch_settling,
            restart_at=self.car_start_at,
        )
        if ended:
            self._async_spawn(self._async_plan_car_ended(), "the car's end of the plan's charge")

    async def _async_plan_car_ended(self, *, by_probe: bool = False) -> None:
        """The car stopped taking the plan's charge by itself in an open window (`PlanChargeWatch`), or refused load
        balancing's battery probes while it held that charge back (`by_probe`: the charge control is off then, and the
        charge balancing holds back must be the plan's).

        Decided again under the lock, as an automatic decision. The car-ended record (R3) starts now, as after a
        person's charge: the window open now does not start the car again, and a later one does only when the car
        was not read full. When its level (a reading, or the estimate from delivered energy) says it is full for the
        plan (`car_ended_full`), the plan ends there: a target's stop, with its record, or a met need, and the windows
        ahead are cleared, so nothing chases a car that takes no more. Otherwise the charge and the plan stay; the
        car may have stopped for a reason of its own. Either way the observer is told once.
        """
        entry_id = self.entry_id
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            if self._shut_down:
                # Unloaded while this waited for the lock: nothing is decided or saved for a controller that is gone.
                return
            plan = self.plan
            paused = self._balancing.charge
            end = decide.PlanChargeEnd(
                allowed=allowed,
                plan=plan is not None,
                by_probe=by_probe,
                plan_charge_running=not by_probe and self._is_plan_charge and self._control_on,
                balancing_holds_plan_charge=self._balancing.paused and paused is not None and paused[1],
                top_off=self.top_off_until is not None,
                target_stopping=self._target_stopping,
                window_open=self._open_window_end() is not None,
            )
            if plan is None or not decide.plan_charge_end_decided(end):
                return
            vehicle_id = plan.vehicle_id
            reading: SocReading | None = None
            if self._soc_reader is not None:
                try:
                    reading = self._soc_reader(vehicle_id)
                except Exception:  # noqa: BLE001 - an unreadable car is a state of charge not known
                    _LOGGER.debug("async_plan_car_ended: ignored failure (an unreadable car is a state of charge not known)", exc_info=True)
                    reading = None
            full = car_ended_full(
                reading,
                target_soc_percent=plan.target_soc_percent,
                vehicle_max_percent=self.vehicle_limit_percent(vehicle_id),
            )
            # Only a read state of charge makes the car known full for later windows
            # (`core.ownership.car_ended_known_full`).
            ended = CarEndedRecord(
                at=dt_util.utcnow(),
                soc=None if reading is None or reading.estimated else reading.soc_percent,
                vehicle=vehicle_id,
                wait=self._car_ended_wait_for(plan, reading, full),
            )
            wait_for = ended.wait
            # The car had drawn (or the charger says it finished), not full, no level to wait for, and no level read
            # fresh now that shows room: the plan is done for the plug-in until the next local midnight, a level read
            # later that shows room, or a plan for another need (`core.ownership.car_ended_done_for_session`). A car
            # that refused before any draw (its own timer) and refused battery probes skip only the window open now.
            drew = not by_probe and (self._plan_watch.drawn or self._charger_says_finished())
            done = decide.plan_done_for_session(
                full=full, wait=wait_for, reading=reading, fresh_max_age_s=SOC_FRESH_MAX_AGE_S, drew=drew
            )
            done_until = dt_util.as_utc(decide.plan_done_until(dt_util.as_local(ended.at))) if done else None
            self._runner.feed(
                core_events.CarEnded(
                    plan=True,
                    soc=ended.soc,
                    vehicle=ended.vehicle,
                    wait_target=None if wait_for is None else wait_for["target"],
                    wait_level=None if wait_for is None else wait_for["level"],
                    wait_estimated=False if wait_for is None else wait_for["estimated"],
                    plan_done_until=done_until,
                ),
            )
            self._plan_car_ended = (self._session_generation, dt_util.utcnow())
            # Saved once decided: the core's record keeps the car's end.
            await self._async_save_quietly()
            _LOGGER.info(
                "SpotNav charger %s: the car stopped taking the plan's charge by itself (%s%s)",
                entry_id,
                "full" if full else "not shown full",
                "; it refused load balancing's probes" if by_probe else "",
            )
            wait = self._car_ended.wait
            if wait is not None:
                _LOGGER.info(
                    "SpotNav charger %s: the car ended the charge at %s against a target of %.0f %%; no window starts "
                    "it again until its level is read",
                    entry_id,
                    "an unknown level" if wait["level"] is None
                    else f"{wait['level']:.0f} % ({'estimated' if wait['estimated'] else 'an older reading'})",
                    wait["target"],
                )
                if wait["estimated"]:
                    # Told as the charge's end, on the estimate: "Charging stopped at about 86 % (estimated), the
                    # target is 91 %." A level read later tells the end again if it ends the plan.
                    self._record_completion(
                        "target",
                        target_soc_percent=wait["target"],
                        soc_percent=wait["level"],
                        basis="estimate",
                        reading_age_s=None if reading is None else reading.age_s,
                    )
            if done:
                _LOGGER.info(
                    "SpotNav charger %s: no level read shows the car has room; no window starts it again until %s, a "
                    "level read shows room or the plan's need changes (a person's Start still charges it)",
                    entry_id,
                    None if done_until is None else done_until.isoformat(),
                )
                # A level read from now on can show room in an open window (`_end_car_ended_wait_locked`).
                self._async_arm_target_listener()
            if full:
                await self._end_plan_car_ended_full_locked(plan, reading)
            self._notify()
        self._tell_car_ended(vehicle_id, full)

    def _tell_car_ended(self, vehicle_id: str | None, full: bool) -> None:
        """Tell the observer (`set_car_ended_observer`) that the car ended the plan's charge, and whether it is full."""
        observer = self._car_ended_observer
        if observer is not None:
            try:
                observer(vehicle_id, full)
            except Exception:  # noqa: BLE001 - the charge is decided; telling it must not undo that
                _LOGGER.exception("SpotNav charger %s: telling that the car ended the charge failed", self.entry_id)

    async def _end_plan_car_ended_full_locked(self, plan: ChargingPlan, reading: SocReading | None) -> None:
        """The car ended the plan's charge and reads full for it: the plan ends. A charge to the car's own limit is
        left on for what the car draws on its own (`left_on.py`); else a target's stop, with its record, or a met
        need. With the lock held."""
        if await self._leave_on_locked(
            core_events.LEAVE_ON_CAR_ENDED,
            completion="vehicle_full",
            target_soc_percent=plan.target_soc_percent,
            soc_percent=None if reading is None else reading.soc_percent,
        ):
            return
        if plan.target_soc_percent is not None:
            self._target_stopping = True
            try:
                await self._target_stop_locked(reading, gated=True, car_ended=True)
            finally:
                self._target_stopping = False
        else:
            await self._need_met_locked(completion="vehicle_full")

    async def _async_car_full_after_raise_given_up(self) -> None:
        """No raise of the car's own limit came after the car ended the plan's charge (`_look_at_limit_raise_give_up`):
        its own limit caps the target again, so its level read now may say it is full, which the end itself could not
        say while a raise was expected. Only while the give-up still holds for the plan in force (the same plug-in,
        car and target). The plan ends then as at the car's end, under the lock and as an automatic
        decision; not while the car draws, a charge that is not the plan's runs, a start is pending, a top-off runs or
        the target is being stopped. The observer is told either way: the planner plans again on the car's own
        limit."""
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            if self._shut_down:
                # Unloaded while this waited for the lock: nothing is ended or told for a controller that is gone.
                return
            plan = self.plan
            if plan is None or plan.vehicle_id is None:
                return
            vehicle_id = plan.vehicle_id
            if not self._limit_raise_given_up_for(vehicle_id, plan.target_soc_percent):
                # The target, the car or the plug-in changed since the give-up (or a person's Start dropped it): the
                # plan in force now is not the one given up for, and a raise is expected for it again.
                return
            reading = self._level_of(vehicle_id)
            full = car_ended_full(
                reading,
                target_soc_percent=plan.target_soc_percent,
                vehicle_max_percent=self.vehicle_limit_percent(vehicle_id),
            )
            if (
                full
                and allowed
                and not (self._control_on and not self._is_plan_charge)
                and not self.start_pending
                and self.top_off_until is None
                and not self._target_stopping
                and not self._car_drawing_now()
            ):
                _LOGGER.info(
                    "SpotNav charger %s: the car reads full at its own limit with no raise to come; the plan ends",
                    self.entry_id,
                )
                await self._end_plan_car_ended_full_locked(plan, reading)
            self._notify()
        self._tell_car_ended(vehicle_id, full)

    def _car_ended_wait_for(
        self, plan: ChargingPlan, reading: SocReading | None, full: bool
    ) -> dict[str, Any] | None:
        """What the plan waits for after the car ended its charge (`_car_ended_wait`): only a plan with a target, for a
        car whose level can be read at all, ended short of full on a level nobody read then (an estimate from
        delivered energy, or a reading older than the end). `None` when the car is full, or read below the target
        just now (a later window charges it as planned), or there is no level to wait for."""
        return decide.car_ended_wait_for(
            full=full, target=plan.target_soc_percent, reading=reading, fresh_max_age_s=SOC_FRESH_MAX_AGE_S
        )
