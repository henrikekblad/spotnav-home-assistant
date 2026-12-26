"""The plan's target state of charge (`execution/target_stop.py`): the decision and its stop, an estimate confirmed by
asking the car, the record of the stop, and the watch of the car's reading."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, TYPE_CHECKING

from homeassistant.core import callback, Event, EventStateChangedData, HassJob
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from ..target_stop import (
    charges_to_vehicle_limit,
    CONFIRM_ASK,
    CONFIRM_ESTIMATE,
    confirm_estimate,
    decide_target_stop,
    ESTIMATE_CONFIRM_WAIT_S,
    estimate_needs_confirming,
    EstimateCheck,
    SocReading,
    target_stop_lapse,
)
from ...core import events as core_events
from ...vehicles import vehicle_limit_raise as _limit_raise
from ..session_runner import CommandOutcome
from .const import AUTOMATIC_STOP
from .decide import target as decide

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class Target(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    @callback
    def note_car_level(self) -> None:
        """The car's level, size or limit moved (`SocReader`'s callback): a hold of a plan the car's end made done is
        decided again, also when its level had no entity to watch as the listener was armed."""
        if self.plan is not None and self._watches_level_for_plan_done():
            self._async_arm_target_listener()
            self._async_spawn(self._async_enforce_target(), "the car's level after it ended the charge")

    async def _async_enforce_target(self) -> bool:
        """Make the target decision for the plan in force, and act on it. Takes the operation lock
        and delegates; readings arrive from a state-change listener that could otherwise land
        mid plan-replacement.
        """
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            if not allowed:
                return False
            if await self._enforce_target_locked(gated=True):
                return True
            await self._end_car_ended_wait_locked()
            return False

    async def _end_car_ended_wait_locked(self) -> None:
        """A level read after the car ended the plan's charge says it is below the target (`_car_ended_awaits_level`),
        or has room for a plan the car's end made done for the plug-in (`plan_done_until`, a plan with or without a
        target): the wait is over, and a window open now starts as a re-arm starts it (later windows by their timers).
        The window that was open when the car ended the charge stays skipped (R3). With the lock held."""
        if self._car_ended.wait is None and self._car_ended.plan_done_until is None:
            return
        car = self._car_ended_car()
        level = self._car_ended_level_since(car)
        if level is None or self._car_ended_level_full(level, car):
            return
        _LOGGER.info(
            "SpotNav charger %s: the car reads %.0f %% since it ended the charge; the plan charges again",
            self.entry_id,
            level.soc_percent or 0.0,
        )
        self._runner.feed(
            core_events.CarLevelRead(
                car_level=level.soc_percent,
                car_level_at=None
                if level.age_s is None
                else dt_util.utcnow() - timedelta(seconds=max(0.0, level.age_s)),
                car_level_full=False,
            ),
        )
        # Saved once decided: the core's record keeps what the plan waits for.
        await self._async_save_quietly()
        if self.plan is not None and not self._control_on and self._open_window_end() is not None:
            await self._reschedule_locked()
        self._notify()

    async def _enforce_target_locked(self, *, gated: bool = False) -> bool:
        """The target decision itself, with the operation lock held.

        The one place the decision is taken, so the evaluation points (a schedule arriving, a window
        opening, a reading changing) cannot drift apart. Returns whether it stopped the charge; does nothing
        with no plan or a plan without a target.

        A stop already on its way owns the decision: `async_stop` clears the plan only after its
        `switch.turn_off` is awaited, so an in-flight flag prevents a second reading from stopping the same
        charge again. Check and set are synchronous, so two enforcements cannot interleave.
        """
        if self.plan is None or self.plan.target_soc_percent is None:
            return False
        if self._target_stopping:
            return False
        reading = self.target_reading()
        target = self.plan.target_soc_percent
        to_vehicle_limit = self.charges_to_vehicle_limit()
        stood = self._standing_target_stop(reading, to_vehicle_limit)
        if stood is not None:
            self._target_stopping = True
            try:
                await self._target_stop_locked(reading, stood=stood)
            finally:
                self._target_stopping = False
            return True
        if self._car_ended_awaits_level():
            level = self._car_ended_level_since(self._car_ended_car())
            if level is not None:
                # The car's level read after it ended the plan's charge says it is full for the plan: the plan
                # ends there, told with that level (`complete.target_reading` or `complete.stopped_below`).
                self._target_stopping = True
                try:
                    await self._target_stop_locked(level, gated=gated, car_ended=True)
                finally:
                    self._target_stopping = False
                return True
        self._note_estimate_answer(reading, target)
        if estimate_needs_confirming(target_soc_percent=target, reading=reading, to_vehicle_limit=to_vehicle_limit):
            assert reading is not None
            if not self._confirm_estimate(reading, target):
                return False
        decision = decide_target_stop(
            target_soc_percent=target,
            reading=reading,
            to_vehicle_limit=to_vehicle_limit,
        )
        if not decision.stop:
            return False
        # Set before the first await and always cleared: a raising service call must not leave
        # the controller refusing to enforce a later plan.
        self._target_stopping = True
        try:
            await self._target_stop_locked(reading, gated=gated)
        finally:
            self._target_stopping = False
        return True

    def _standing_target_stop(self, reading: SocReading | None, to_vehicle_limit: bool) -> dict[str, Any] | None:
        """The record of the stop a plan being installed replaces, while it still describes the car for the new plan
        (`target_stop_lapse`: the same car, a target not above the level stopped at, no lower level read since) and
        the level now (read or estimated) is still at the target: the same charge's target, already stopped for.
        The new plan ends on it without asking the car again and without a second completion. `None` otherwise
        (outside an install, a record that lapsed, or a level below the target: the new plan is decided as any)."""
        record = self._replaced_target_stop
        plan = self.plan
        if (
            record is None
            or plan is None
            or plan.target_soc_percent is None
            or not decide.stop_may_stand(
                plan_target=plan.target_soc_percent,
                to_vehicle_limit=to_vehicle_limit,
                reading=reading,
            )
        ):
            return None
        lapse = target_stop_lapse(
            record,
            vehicle_id=plan.vehicle_id,
            target_percent=plan.target_soc_percent,
            soc_percent=None if reading is None else reading.soc_percent,
            soc_age_s=None if reading is None else reading.age_s,
            now=dt_util.utcnow(),
        )
        return record if lapse is None else None

    def _note_estimate_answer(self, reading: SocReading | None, target: float) -> None:
        """A reading (not an estimate) taken after the car was asked, below the target: the ask is answered, and
        the car is asked again only once the estimate has moved on (`confirm_estimate`)."""
        check = self._estimate_check
        if check is None or reading is None or not decide.estimate_answered(
            check, reading, target=target, now=dt_util.utcnow()
        ):
            return
        _LOGGER.info(
            "SpotNav charger %s: the car read %s%% after it was asked, below the target %s%%; charging on",
            self.entry_id,
            reading.soc_percent,
            target,
        )
        self._estimate_check = replace(check, answered=True)
        self._cancel_estimate_check_timer()

    def _confirm_estimate(self, reading: SocReading, target: float) -> bool:
        """Only an estimate says the target is reached: ask the car for a fresh reading the first time (and again
        once the estimate moved on after a reading answered below the target), and keep charging while the answer
        is awaited. Returns whether the estimate may decide now (`confirm_estimate`'s `estimate`).

        Nothing here is a command to the charger, so the ownership core hears nothing of it: it hears the target's
        stop (`TargetReached`) when one is made, on a reading or, after the wait, on the estimate."""
        assert reading.soc_percent is not None
        now = dt_util.utcnow()
        step = confirm_estimate(target_soc_percent=target, reading=reading, check=self._estimate_check, now=now)
        if step == CONFIRM_ESTIMATE:
            return True
        if step != CONFIRM_ASK:
            return False
        asker = self._reading_asker
        refreshable = False
        if asker is not None:
            try:
                refreshable = bool(asker(reading.vehicle_id))
            except Exception:  # noqa: BLE001 - a car that cannot be asked is one that offers no refresh
                _LOGGER.debug("SpotNav charger %s: asking the car for a fresh reading failed", self.entry_id)
        self._estimate_check = EstimateCheck(
            vehicle_id=reading.vehicle_id,
            asked_at=now,
            estimate_percent=reading.soc_percent,
            refreshable=refreshable,
        )
        _LOGGER.info(
            "SpotNav charger %s: the estimate %.1f%% reaches the target %s%%; %s",
            self.entry_id,
            reading.soc_percent,
            target,
            "asking the car for a fresh reading before stopping"
            if refreshable
            else "the car offers no fresh reading, so the estimate decides with its margin",
        )
        if not refreshable:
            return True
        self._arm_estimate_check_timer()
        return False

    def _arm_estimate_check_timer(self) -> None:
        """Look again when the wait for the asked reading is over: a register that moves seldom would otherwise
        leave the decision waiting for its next step."""
        self._cancel_estimate_check_timer()
        left = decide.estimate_wait_left_s(
            self._estimate_check, now=dt_util.utcnow(), wait_s=ESTIMATE_CONFIRM_WAIT_S, shut_down=self._shut_down
        )
        if left is None:
            return

        @callback
        def _due(_now: datetime) -> None:
            self._estimate_check_cancel = None
            if self._shut_down or self.hass.is_stopping:
                return
            if self.plan is not None and self.plan.target_soc_percent is not None:
                self._async_spawn(self._async_enforce_target(), "the target's stop")

        self._estimate_check_cancel = async_call_later(
            self.hass, left + 1.0, HassJob(_due, "SpotNav estimate check", cancel_on_shutdown=True)
        )

    def _cancel_estimate_check_timer(self) -> None:
        if self._estimate_check_cancel is not None:
            self._estimate_check_cancel()
            self._estimate_check_cancel = None

    def _end_estimate_check(self) -> None:
        """The charge the ask was for is over (a target's stop, an unplug): the next one asks afresh."""
        self._estimate_check = None
        self._cancel_estimate_check_timer()

    async def _target_stop_locked(
        self,
        reading: SocReading | None,
        *,
        gated: bool = False,
        car_ended: bool = False,
        stood: dict[str, Any] | None = None,
    ) -> None:
        """Stop for a reached target and record why before ending the plan. The lock is held. `car_ended`: the car
        stopped taking the charge by itself and the reading says it is full (`_async_plan_car_ended`). `stood`: the
        record of the stop this charge already had (`_standing_target_stop`), kept as it is."""
        token = self._runner.begin()
        outcome = CommandOutcome(False)
        try:
            outcome = self._core_stop_outcome(
                await self._target_stop_body(reading, car_ended=car_ended, stood=stood)
            )
        finally:
            self._runner.end(token, core_events.TargetReached(gated=gated), outcome=outcome)

    async def _target_stop_body(
        self, reading: SocReading | None, *, car_ended: bool = False, stood: dict[str, Any] | None = None
    ) -> bool:
        self._end_estimate_check()
        if stood is not None:
            # A plan charge's target is stopped for once: a plan installed after that stop (a calculation that
            # followed it) ends on the same record, and the charge is not told complete a second time.
            self._target_stop = stood
            _LOGGER.info(
                "SpotNav charger %s: the target stop made at %s still stands; the new plan ends with it",
                self.entry_id,
                stood.get("at"),
            )
            return await self._automatic_stop_locked("the target's stop", clear_schedule=True)
        # Which evidence ended the charge (a fresh reading, or the delivered-energy estimate when no fresh reading
        # arrived), and whether the car had stopped taking the charge by itself (`_async_plan_car_ended`).
        self._target_stop = decide.target_stop_record(
            reading,
            target=self.plan.target_soc_percent if self.plan else None,
            car_ended=car_ended,
            now=dt_util.utcnow(),
        )
        _LOGGER.info(
            "SpotNav charger %s: target %s%% reached on %s (%s%%, %s)%s, stopping",
            self.entry_id,
            self.plan.target_soc_percent if self.plan else None,
            "an estimate from delivered energy" if self._target_stop["estimated"] else "a reading",
            reading.soc_percent if reading else None,
            reading.source if reading else None,
            " after the car stopped taking the charge" if car_ended else "",
        )
        self._record_completion(
            # A charge to the car's own limit that the car ended is the car being full, as a top-off's end is.
            decide.target_completion(car_ended=car_ended, to_vehicle_limit=car_ended and self.charges_to_vehicle_limit()),
            target_soc_percent=self._target_stop["target_soc_percent"],
            soc_percent=self._target_stop["soc_percent"],
            # What the level is: a reading or the estimate from delivered energy, and how old the reading
            # behind it was, so a notice never calls an estimate the target reached.
            basis=self._target_stop["basis"],
            reading_age_s=self._target_stop["reading_age_s"],
        )
        return await self._automatic_stop_locked("the target's stop", clear_schedule=True)

    def target_reading(self) -> SocReading | None:
        """The live reading for the plan's vehicle, or `None` with no plan, no way to read a vehicle, or a
        reader that fails (an unreadable car is a level not known, as for every other reader). Read fresh on
        every call.
        """
        return None if self.plan is None else self._level_of(self.plan.vehicle_id)

    def _level_of(self, vehicle_id: str | None) -> SocReading | None:
        """The live reading for `vehicle_id`, or `None` with no way to read it or a reader that fails."""
        if self._soc_reader is None:
            return None
        try:
            return self._soc_reader(vehicle_id)
        except Exception:  # noqa: BLE001 - an unreadable car is a level not known
            _LOGGER.debug("SpotNav charger %s: the car's level could not be read", self.entry_id, exc_info=True)
            return None

    def vehicle_limit_percent(self, vehicle_id: str | None) -> float | None:
        """The limit the plan's target is charged to: the car's own charge limit, or, for a plan's target above it
        that SpotNav can still raise the limit to in this plug-in, that target (`limit_raise_max`). `None` when
        unknown or nothing reads it."""
        plan = self.plan
        target = None if plan is None or plan.vehicle_id != vehicle_id else plan.target_soc_percent
        return _limit_raise.ceiling_for(self.vehicle_own_limit_percent(vehicle_id), target, self.limit_raise_max(vehicle_id, target))

    def vehicle_own_limit_percent(self, vehicle_id: str | None) -> float | None:
        """The vehicle's own charge limit as it reads, or `None` when unknown or nothing reads it."""
        if self._vehicle_limit_reader is None:
            return None
        return self._vehicle_limit_reader(vehicle_id)

    def charges_to_vehicle_limit(self) -> bool:
        """Whether the plan in force charges to the car's own limit, so the car, not SpotNav, ends it: a
        target at or above that limit (or 100 % when it is unknown), or a manual amount Auto capped at the
        room left in the battery (`ChargingPlan.to_vehicle_limit`)."""
        plan = self.plan
        if plan is None:
            return False
        if plan.target_soc_percent is None:
            return plan.to_vehicle_limit
        if self.limit_raise_owns_target(plan.vehicle_id, plan.target_soc_percent):
            # A target above the car's own limit that SpotNav raises (or raised) the limit to is SpotNav's to reach
            # and stop, as a target below the limit: the car ending at the raised limit is a reached target.
            return False
        return charges_to_vehicle_limit(plan.target_soc_percent, self.vehicle_limit_percent(plan.vehicle_id))

    @property
    def charging_to_vehicle_limit(self) -> bool:
        """A Start is in effect for a plan that charges to the car's own limit: the car ends it."""
        return self.charges_to_vehicle_limit() and self._control_on

    @property
    def target_stop_record(self) -> dict[str, Any] | None:
        """The recorded target stop, or `None`.

        It lives from the stop until it no longer describes the present: a new schedule, any charge started or
        seen (`_start_locked`, `_observe_charging_again`), an unplug (`_connection_changed`), or, as Auto finds
        when it plans (`lapse_target_stop`), another car, a target raised above the stop level, or a level read
        after the stop below the target.
        """
        return self._target_stop

    def lapse_target_stop(
        self,
        *,
        vehicle_id: str | None = None,
        target_percent: float | None = None,
        soc_percent: float | None = None,
        soc_age_s: float | None = None,
    ) -> str | None:
        """End the target stop's record when the car the charger plans for now (`vehicle_id`, its target and its
        level, `soc_age_s` the age of the reading the level comes from) says it no longer describes the car
        (`target_stop.target_stop_lapse`). Returns why it ended, or `None` while it stands (or there is none)."""
        record = self._target_stop
        if record is None:
            return None
        reason = target_stop_lapse(
            record,
            vehicle_id=vehicle_id,
            target_percent=target_percent,
            soc_percent=soc_percent,
            soc_age_s=soc_age_s,
            now=dt_util.utcnow(),
        )
        if reason is not None and self._end_target_stop(reason):
            self._notify()
        return reason

    def _end_target_stop(self, reason: str) -> bool:
        """Forget the target stop's record, saved soon so a restart does not bring it back. Returns whether one
        was there. Sends nothing to the charger: the record is only what the status tells."""
        if self._target_stop is None:
            return False
        self._target_stop = None
        _LOGGER.info("SpotNav charger %s: the target stop no longer describes the car (%s)", self.entry_id, reason)
        if self._restored:
            self._async_spawn(self._async_save_target_stop(), "saving the target stop's end")
        return True

    async def _async_save_target_stop(self) -> None:
        async with self._lock:
            if self._target_stop is None:
                await self._async_save_quietly()

    def _async_arm_target_listener(self) -> None:
        """Watch the plan's vehicle for as long as a target is enforced.

        Remade whenever the plan changes, so there is one subscription. Armed even when the current reading
        is unusable (a sleeping car's entity reports nothing, and watching it is how waking is noticed);
        with no entity to watch nothing is armed and the reason is reported as `no_source`.
        """
        self._async_disarm_target_listener()
        if self.plan is None or (self.plan.target_soc_percent is None and not self._watches_level_for_plan_done()):
            return
        reading = self.target_reading()
        if reading is None and self.plan.target_soc_percent is None and self._soc_reader is not None:
            # A plan of kWh names no car: the level that may end the hold is the one Auto plans for's.
            reading = self._level_of(self._car_ended_car())
        # The charger's energy register is watched with the reading: between two readings of a
        # cloud-polled car it is the only thing that moves, and it drives the stopping estimate
        # (`soc_estimate`).
        entity_ids = [
            entity_id
            for entity_id in (
                reading.entity_id if reading is not None else None,
                self.energy_register_entity_id if self._soc_reader is not None else None,
            )
            if entity_id
        ]
        if not entity_ids:
            return
        self._state_listener_cancel = async_track_state_change_event(
            self.hass, entity_ids, self._async_target_state_changed
        )

    def _async_disarm_target_listener(self) -> None:
        """Drop the state-change subscription, if one is held."""
        if self._state_listener_cancel is not None:
            self._state_listener_cancel()
            self._state_listener_cancel = None

    @callback
    def _async_target_state_changed(self, _event: Event[EventStateChangedData]) -> None:
        """A new reading arrived while a target is being enforced.

        Fires whether or not a window is open (a car charged elsewhere makes a later plan moot). It stops
        something, or ends a wait for the car's level (`_end_car_ended_wait_locked`, which lets an open window start
        as a re-arm would); it never changes a current, and does nothing once the plan is gone, which makes a target
        stop terminal. Also for a plan without a target the car's end made done (`_watches_level_for_plan_done`).
        """
        if self.plan is None:
            return
        if self.plan.target_soc_percent is None:
            if self._watches_level_for_plan_done():
                # A plan without a target the car's end made done: a level with room charges it again.
                self._async_spawn(self._async_enforce_target(), "the car's level after it ended the charge")
            return
        self._async_spawn(self._async_enforce_target(), "the target's stop")

    def _watches_level_for_plan_done(self) -> bool:
        """Whether the car's level is watched for a plan without a target that the car's end made done for the
        plug-in (`plan_done_until`): a level read that shows room charges it again in an open window."""
        return self._car_ended.plan_done_until is not None
