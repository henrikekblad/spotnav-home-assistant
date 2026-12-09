"""The top-off (`execution/top_off.py`): the car finishing a charge to its own limit past the plan's last window, until
it stops drawing or the deadline; and the charge left on once the car ended such a charge by itself
(`execution/left_on.py`)."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any, TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval, async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from .. import left_on, top_off
from ...core import events as core_events
from ...core.ownership import window_end_spared
from ...core.session import OWNER_LEFT_ON, OWNER_RESTING
from ..session_runner import CommandOutcome
from .const import AUTOMATIC_STOP, TOP_OFF_DEADLINE, TOP_OFF_FULL
from .decide import topping_off as decide
from .plan_record import ChargingPlan, _parse_datetime

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class TopOff(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    # ------------------------------------------------------------------ the top-off (`top_off.py`)

    @property
    def top_off_until(self) -> datetime | None:
        """While the car finishes a charge to its own limit past the plan's last window, the latest the
        top-off may run to (`top_off.deadline`); else `None`."""
        if self._top_off_until is None or self.plan is None:
            return None
        return self._top_off_until

    def _plan_departure(self) -> datetime | None:
        """The departure the plan is for, or `None` when it has none (or it cannot be read)."""
        plan = self.plan
        if plan is None or not plan.departure:
            return None
        try:
            return _parse_datetime(plan.departure)
        except ValueError:
            return None

    def car_drawing(self) -> bool | None:
        """Whether the car draws current now (`top_off.car_drawing`), `None` when nothing can tell."""
        return self._car_drawing()

    def _car_drawing(self) -> bool | None:
        """Whether the car draws current now, from the facts the progress observation reads."""
        facts = self.charge_progress_facts()
        return top_off.car_drawing(
            connector_status=facts.connector_status,
            current_a=facts.current_import_a,
            power_mode=facts.power_mode,
            power_w=facts.power_w,
            idle_power_w=facts.idle_power_w,
        )

    def _top_off_end_holds(self, reason: str, until: datetime) -> bool:
        """Whether a top-off's end still holds now, for its `reason` (`decide.top_off_end_holds`)."""
        return decide.top_off_end_holds(
            reason,
            now=dt_util.utcnow(),
            until=until,
            connected=self.adapter.vehicle_connected(),
            control_observation=self._control_observation,
            balancing_paused=self._balancing.paused,
            idle_since=self._top_off_idle_since,
            drawing=self._car_drawing(),
            idle_s=top_off.IDLE_S,
        )

    def _top_off_wanted(self) -> datetime | None:
        """The deadline of the top-off the plan's last window ending calls for, else `None`.

        Only for a plan that charges to the car's own limit, with its charge still on and the plan's (not a
        person's or the sun's, `core.ownership.window_end_spared`), nothing else owning the charger (a pause,
        solar), load balancing not pausing it, a car not known to be gone,
        and the car still drawing by what the charger measures (a control that is merely on is no
        evidence). Never past the departure: a deadline already reached is none.
        """
        plan = self.plan
        if plan is None or not self.charges_to_vehicle_limit():
            return None
        try:
            window_end = plan.windows[-1][1]
        except ValueError:
            return None
        facts = decide.TopOffFacts(
            control_on=self._control_on,
            balancing_paused=self._balancing.paused,
            hold_blocked=self._hold_blocked(),
            spared=window_end_spared(self._runner.session),
            connected=self.adapter.vehicle_connected(),
            drawing=self._car_drawing(),
            idle_long_enough=self._observe_car_idle(),
        )
        return decide.top_off_wanted(
            facts,
            to_vehicle_limit=True,
            last_window_end=window_end,
            departure=self._plan_departure(),
            now=dt_util.utcnow(),
        )

    async def _async_begin_top_off(self) -> None:
        """The plan's last window ended with the car still drawing on a charge to its own limit: keep the
        charge on until the car stops by itself or the deadline. Decided again under the lock; when it
        may no longer run, the plan ends as its last window's end ends it."""
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            plan = self.plan
            if not allowed:
                self._runner.feed(core_events.FinalWindowEnd())
                return
            if plan is None or self._top_off_until is not None:
                return
            try:
                window_end = plan.windows[-1][1]
            except ValueError:
                return
            if dt_util.utcnow() < window_end:
                # Replaced meanwhile by a plan with a window still ahead: its own timers decide.
                return
            if self._top_off_wanted() is None and await self._leave_on_locked(core_events.LEAVE_ON_FINAL_WINDOW_END):
                # The car stopped drawing meanwhile: it is full, and the charger is left on for it.
                return
            token = self._runner.begin()
            until: datetime | None = None
            outcome: CommandOutcome | None = None
            try:
                until = self._top_off_wanted()
                # The core decides: the last window's stop, a top-off, or a charge it leaves running.
                verdict = self._runner.verdict(core_events.FinalWindowEnd(top_off_wanted=until is not None), token)
                if verdict is None:
                    # It could not decide: nothing is sent, no top-off begins, and the plan is left as it is.
                    return
                stop = ("stop", "final_window_end") in verdict
                begin = decide.begin_top_off(
                    wanted=until is not None,
                    stop=stop,
                    control_on=self._control_on,
                    car_ended_waits=self._car_ended.wait is not None,
                )
                if begin.action != "top_off":
                    until = None
                    if begin.plan_done:
                        self._record_completion("plan_done", target_soc_percent=plan.target_soc_percent)
                    if begin.action == "spare":
                        # Not the plan's charge: it goes on, and the plan ends.
                        await self._window_end_spare_locked(clear_schedule=True)
                        return
                    outcome = CommandOutcome(False)
                    stopped = await self._automatic_stop_locked("the last window end's stop", clear_schedule=True)
                    outcome = self._core_stop_outcome(stopped)
                    return
                assert until is not None
                self._top_off_until = until
                # A car already drawing nothing at the window's end counts from when it stopped (`_car_idle_since`).
                self._top_off_idle_since = self._car_idle_since if self._car_drawing() is False else None
                _LOGGER.info(
                    "SpotNav charger %s: the last window ended with the car still drawing; letting it finish "
                    "until it stops by itself, at most until %s",
                    self.entry_id,
                    until.isoformat(),
                )
                await self._async_save_quietly()
                self._arm_top_off_timers()
                self._notify()
            finally:
                self._runner.end(token, core_events.FinalWindowEnd(top_off_wanted=until is not None), outcome=outcome)

    def _resume_top_off(self, now: datetime) -> bool:
        """At a re-arm with every window past (a restart, a follow): go on with a stored top-off whose
        deadline is still ahead. One that is over is forgotten, and the plan's charge is stopped as any
        charge that strays past the last window is. Whether one goes on."""
        until = self._top_off_until
        resume = decide.resume_top_off(
            until=until, plan=self.plan is not None, now=now, hold_blocked=until is not None and self._hold_blocked()
        )
        if resume == "none":
            return False
        if resume == "clear":
            self._clear_top_off()
            return False
        assert until is not None
        # A restart looks afresh: the car must stop drawing for the whole idle time again.
        self._top_off_idle_since = None
        self._arm_top_off_timers()
        _LOGGER.info(
            "SpotNav charger %s: going on with the top-off, at most until %s", self.entry_id, until.isoformat()
        )
        return True

    def _arm_top_off_timers(self) -> None:
        """The top-off's deadline, and a regular look (a car at 0 A reports nothing new)."""
        self._cancel_top_off_timers()
        until = self._top_off_until
        if until is None:
            return
        self._top_off_cancels.append(
            async_track_point_in_utc_time(self.hass, self._async_top_off_deadline_callback, until)
        )
        self._top_off_cancels.append(
            async_track_time_interval(
                self.hass, self._async_top_off_interval, top_off.CHECK_INTERVAL, cancel_on_shutdown=True
            )
        )

    def _cancel_top_off_timers(self) -> None:
        for cancel in self._top_off_cancels:
            cancel()
        self._top_off_cancels.clear()

    def _clear_top_off(self) -> None:
        """Forget a top-off (its record is saved with the plan's next save)."""
        self._cancel_top_off_timers()
        self._top_off_until = None
        self._top_off_idle_since = None

    @callback
    def _async_top_off_deadline_callback(self, _now: datetime) -> None:
        self._async_spawn(self._async_end_top_off(TOP_OFF_DEADLINE), "the top-off\'s end")

    @callback
    def _async_top_off_interval(self, _now: datetime) -> None:
        self._top_off_tick()

    @callback
    def _top_off_tick(self) -> None:
        """One look at a running top-off: past its deadline, the car gone, the charge off by other means,
        or the car drawing nothing for `top_off.IDLE_S` in a row ends it. A charge load balancing paused
        is not the car's choice, and a car whose drawing cannot be read is not counted as idle."""
        until = self.top_off_until
        if until is None:
            return
        tick = decide.top_off_tick(
            now=dt_util.utcnow(),
            until=until,
            connected=self.adapter.vehicle_connected(),
            balancing_paused=self._balancing.paused,
            control_observation=self._control_observation,
            drawing=self._car_drawing(),
            idle_since=self._top_off_idle_since,
            idle_s=top_off.IDLE_S,
        )
        self._top_off_idle_since = tick.idle_since
        if tick.end is not None:
            self._async_spawn(self._async_end_top_off(tick.end), "the top-off\'s end")

    async def _async_end_top_off(self, reason: str) -> None:
        """End a top-off, decided again under the lock, and the plan with it.

        `full` (the car stopped drawing by itself) is a completion of its own; the deadline is the plan's
        ordinary end (`plan_done` while the charge is on); the car gone or the charge already off records
        nothing.
        """
        async with self._automatic(AUTOMATIC_STOP):
            until = self._top_off_until
            plan = self.plan
            if until is None or plan is None:
                return
            if (
                reason == TOP_OFF_FULL
                and self._top_off_end_holds(reason, until)
                and await self._leave_on_locked(
                    core_events.LEAVE_ON_TOP_OFF_END,
                    completion="vehicle_full",
                    target_soc_percent=plan.target_soc_percent,
                )
            ):
                return
            token = self._runner.begin()
            note: dict[str, Any] = {"outcome": None, "valid": False, "token": token}
            try:
                await self._end_top_off_locked(reason, until, plan, note)
            finally:
                self._runner.end(
                    token, core_events.TopOffEnd(reason=reason, valid=note["valid"]), outcome=note["outcome"]
                )

    async def _end_top_off_locked(
        self, reason: str, until: datetime, plan: ChargingPlan, note: dict[str, Any]
    ) -> None:
        """`_async_end_top_off` itself, with the boundary's lock and the operation lock held."""
        valid = self._top_off_end_holds(reason, until)
        note["valid"] = valid
        verdict = self._runner.verdict(core_events.TopOffEnd(reason=reason, valid=valid), note["token"])
        if verdict is None or ("stop", "top_off_end") not in verdict:
            return
        _LOGGER.info("SpotNav charger %s: the top-off ends (%s)", self.entry_id, reason)
        completion = decide.top_off_completion(reason, control_on=self._control_on)
        if completion is not None:
            self._record_completion(completion, target_soc_percent=plan.target_soc_percent)
        note["outcome"] = CommandOutcome(False)
        stopped = await self._automatic_stop_locked("the top-off's stop", clear_schedule=True)
        note["outcome"] = self._core_stop_outcome(stopped)

    # ------------------------------------------------------------------ the charge left on (`left_on.py`)

    @property
    def left_on(self) -> bool:
        """Whether the charger is left on after a charge to the car's own limit that the car ended by itself
        (`left_on.py`): the core's owner is `left_on`, until the unplug, a person's Stop, the charger seen off or the
        next plan's window."""
        return self._runner.session.owner == OWNER_LEFT_ON

    @property
    def resting(self) -> bool:
        """Whether the charger is at rest in its own solar mode in place of a stop (a zappi that has learnt to rest,
        `StartStopPath.rests`): the core's owner is `resting`. Its control reads on, and what it charges there is the
        surplus, nobody's charge. One that has unlearnt it since (`forget_rest`) rests no more, whatever the core
        still holds until the charger's next readable report."""
        return self._runner.session.owner == OWNER_RESTING and self.adapter.rests

    def _observe_car_idle(self) -> bool:
        """One look at whether the car draws nothing with the charge on (`_car_idle_since`, kept at every report and
        every plan watch): the charge control on, the car known to draw nothing, load balancing not holding it back
        and no start of ours on its way; anything else starts the clock again. Returns whether it has drawn nothing
        for `top_off.IDLE_S` in a row now: at the last window's end, a car that idled that long is full, a shorter
        pause is not (`left_on.py`, `_top_off_wanted`)."""
        now = dt_util.utcnow()
        idle = (
            self._control_on
            and self._car_drawing() is False
            and not self._balancing.paused
            and not self.start_pending
        )
        since = self._car_idle_since
        if not idle:
            self._car_idle_since = None
            return False
        if since is None or since > now:
            # Newly idle, or a clock stepped back since: counted from now.
            self._car_idle_since = since = now
        return (now - since).total_seconds() >= top_off.IDLE_S

    def _leave_on_wanted(self, *, idle_needed: bool = False) -> bool:
        """Whether the plan's end, now, leaves the charger on (`left_on.leave_on`), by what the charger measures;
        `idle_needed`: only once the car has drawn nothing for `top_off.IDLE_S` in a row (the last window's end)."""
        if self.plan is None:
            return False
        return left_on.leave_on(
            left_on.LeaveOnFacts(
                to_vehicle_limit=self.charges_to_vehicle_limit(),
                control_on=self._control_on,
                drawing=self._car_drawing(),
                connected=self.adapter.vehicle_connected(),
                balancing_paused=self._balancing.paused,
                hold_blocked=self._hold_blocked(),
                idle_long_enough=not idle_needed or self._observe_car_idle(),
            )
        )

    async def _leave_on_locked(self, source: str, *, completion: str | None = None, **facts: Any) -> bool:
        """End the plan with its charge left on, when the rule wants it (`_leave_on_wanted`) and the core takes it as
        the plan's own (`core_events.LeaveOn`): nothing is sent to the charger, the completion (if any) is told, and
        the plan, its top-off and its timers are cleared. With the operation lock held. Returns whether it did; when
        not, the caller ends the plan as before (its stop)."""
        if not self._leave_on_wanted(idle_needed=source == core_events.LEAVE_ON_FINAL_WINDOW_END):
            return False
        self._runner.feed(core_events.LeaveOn(source=source))
        if not self.left_on:
            return False
        _LOGGER.info(
            "SpotNav charger %s: the car stopped drawing by itself on a charge to its own limit (%s); the charger is "
            "left on for the car's own use until it is unplugged, stopped or the next plan's window",
            self.entry_id,
            source,
        )
        if completion is not None:
            self._record_completion(completion, **facts)
        await self._end_plan_locked()
        return True
