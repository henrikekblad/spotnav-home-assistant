"""The plan itself: its validation and install (stored, adopted, armed, or rolled back), and every other way it changes
or ends (cancelled, followed, dropped, handed to the sun, met, a guest's amount, superseded, a revision)."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any, TYPE_CHECKING

from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ...const import MAX_SCHEDULE_PERIODS
from ...core import events as core_events
from ..session_runner import CommandOutcome
from .const import AUTOMATIC_STOP, EXECUTION_RESCHEDULE_FAILED, EXECUTION_ROLLBACK_FAILED, EXECUTION_STORAGE_FAILED
from .decide import car_ended as car_ended_decide
from .plan_record import ChargingPlan
from .results import ChargingExecutionError

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class Install(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    async def async_rearm(self) -> None:
        """Arm the plan in force again, as a restore does: a window open now starts through its veto and the
        execution boundary's gate, and a charge outside every window is decided as any re-arm decides it.
        For a pause that ended while its plan stayed (its stop had failed): a window timer that fired while
        it held started nothing."""
        async with self._lock:
            if self.plan is not None:
                await self._reschedule_locked()

    async def async_stop_stray_without_plan(self) -> bool:
        """A person's Resume handed their charge to the plan, and the calculation after it installed no plan (prices
        missing, the need already met): the plan's charge has no plan to run it. It is decided as a re-arm past the
        plan's last window decides it (`Rearm`, `past_last`): a charge the plan owns strays and is stopped, with no
        notice; the car's minimum level, the sun's charge, a guest's, a Charge-now start and load balancing's pause go
        on, as do a pause and the hybrid hand-off. A plan in force decides through its own re-arm, and a charger not
        charging needs nothing. Returns whether a stop went out."""
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            if not allowed or self.plan is not None or not self.charging:
                return False
            token = self._runner.begin()
            facts = self._core_facts(
                lambda: {
                    "control_on": self._control_observation is True,
                    "handed_off": self._core_handed_off(),
                    **self._core_hold_facts(),
                },
                core_events.Rearm.kind,
                token=token,
            )
            outcome: CommandOutcome | None = None
            try:
                verdict = (
                    None
                    if facts is None
                    else self._runner.verdict(core_events.Rearm(past_last=True, top_off_resumes=False, **facts), token)
                )
                if verdict is None or ("stop", "stray") not in verdict:
                    return False
                _LOGGER.info(
                    "SpotNav charger %s: resumed with no plan to run the charge; stopping it", self.entry_id
                )
                outcome = CommandOutcome(False)
                stopped = await self._automatic_stop_locked("the stop of a resumed charge with no plan to run it")
                outcome = self._core_stop_outcome(stopped)
                return stopped
            finally:
                self._core_end_event(
                    token,
                    facts,
                    lambda: core_events.Rearm(past_last=True, top_off_resumes=False, **facts),
                    outcome=outcome,
                )

    async def async_drop_plan(self) -> None:
        """Drop Auto's plan without touching the charger: a person's Start paused Auto, and a plan of a paused
        Auto is not kept (its window ends would stop what the person started). Its top-off goes with it."""
        async with self._lock:
            if self.plan is None:
                return
            token = self._runner.begin()
            try:
                self.plan = None
                self._clear_top_off()
                self._cancel_timers()
                self._async_disarm_target_listener()
                await self._async_save_quietly()
                self._notify()
            finally:
                self._runner.end(token, core_events.PlanDropped())

    async def async_hand_charge_to_sun(self) -> None:
        """The strategy left the plan for the sun while a charge runs that the sun's rules keep (the execution
        boundary decided it, under its lock, in its strategy change's feed): the plan is cleared with no stop, and
        the running charge is the sun's from now, as if it had started it. Its next evaluation modulates it."""
        async with self._lock:
            self.plan = None
            self._clear_top_off()
            self._cancel_timers()
            self._async_disarm_target_listener()
            _LOGGER.info("SpotNav charger %s: the strategy changed; the sun takes the running charge over", self.entry_id)
            await self._async_save_quietly()
            self._notify()

    async def async_end_plan_need_met(self) -> bool:
        """The need is met before the plan ran out: stop the charge the plan started and clear the
        windows still ahead. A person's Start, a solar charge, a charge something else owns (a pause,
        solar, the hybrid hand-off) and one that started by itself go on. Returns whether a plan was
        cleared.

        A plan with a target ends only on the target stop's own evidence (`decide_target_stop`: a reading
        at the target, or an estimate past it by its margin), never on the planner's estimate alone.
        """
        async with self._lock:
            if self.plan is None:
                return False
            if self.charges_to_vehicle_limit():
                # The car ends this charge itself when it is full: no count or estimate of ours ends it. Said
                # once per plan: every calculation while the need reads met asks again.
                if self._left_to_car is not self.plan:
                    self._left_to_car = self.plan
                    _LOGGER.info(
                        "SpotNav charger %s: the plan charges to the car's own limit, leaving its end to the car",
                        self.entry_id,
                    )
                return False
            if self.plan.target_soc_percent is not None:
                # The target's own stop, with its record, or nothing.
                return await self._enforce_target_locked()
            return await self._need_met_locked()

    async def async_end_plan_car_full(self, read_at: datetime) -> bool:
        """The car of a plan without a target was read full at `read_at`, just now (`AutoSnapshot.room_full_read_at`):
        clear the windows still ahead and the one open now, which would only start a full car.

        Only for the car at this charger, as far as that can be told: it ended a charge by itself in this plug-in,
        which this controller has seen whole (`plugged_in_since`: no restart and no gap in which another car may have
        come), its level was read after that, and the charger says now that a car is plugged in (the level may be
        another car's, so a full reading alone clears nothing). And only while the charge reads stopped (`control_confirmed_off`: a
        control that cannot be read is not): a charge that runs, a start not answered, a top-off or a charge load
        balancing holds back is left to the car, which ends it itself. Nothing is sent and no end is recorded.
        Returns whether the plan was cleared."""
        async with self._lock:
            plan = self.plan
            ended_at = self._car_ended.at
            since = self.plugged_in_since
            if (
                plan is None
                or plan.target_soc_percent is not None
                or ended_at is None
                or read_at <= ended_at
                or since is None
                or since > ended_at
                or self.adapter.vehicle_connected() is not True
                or not self.control_confirmed_off
                or self.start_pending
                or self.top_off_until is not None
                or self._balancing.paused
            ):
                return False
            _LOGGER.info("SpotNav charger %s: the car reads full, clearing the plan", self.entry_id)
            token = self._runner.begin()
            try:
                await self._end_plan_locked()
            finally:
                self._runner.end(token, core_events.PlanDropped())
            return True

    async def _need_met_locked(self, *, completion: str = "energy") -> bool:
        """A plan without a target has what it needs: stop the charge the plan started (one a person, the sun or the
        hand-off owns goes on) and clear the plan, with the lock held. `completion` is what the completed charge is
        recorded as (`vehicle_full` when the car ended it full). Returns whether a plan was cleared."""
        if self.plan is None:
            return False
        token = self._runner.begin()
        facts = self._core_facts(
            lambda: {
                "control_on": self._control_on,
                "handed_off": self._core_handed_off(),
                **self._core_hold_facts(),
            },
            core_events.NeedMet.kind,
            token=token,
        )
        outcome: CommandOutcome | None = None
        try:
            verdict = None if facts is None else self._runner.verdict(core_events.NeedMet(**facts), token)
            if verdict is None:
                # The core could not decide: nothing is stopped and the plan is kept; the next calculation asks again.
                return False
            stop = ("stop", "need_met") in verdict
            _LOGGER.info(
                "SpotNav charger %s: the need is met, clearing the plan%s",
                self.entry_id,
                " and stopping the charge" if stop else "",
            )
            if stop:
                self._record_completion(completion, target_soc_percent=self.plan.target_soc_percent)
                outcome = CommandOutcome(False)
                await self._stop_locked(clear_schedule=True)
                outcome = self._core_stop_outcome(True)
                return True
            self.plan = None
            self._cancel_timers()
            self._async_disarm_target_listener()
            await self._async_save()
            self._notify()
            return True
        finally:
            self._core_end_event(token, facts, lambda: core_events.NeedMet(**facts), outcome=outcome)

    async def async_guest_met(self, met: bool = True) -> bool:
        """A guest car's amount is delivered (`met`), or its plan ended without an unplug (`met` false): fed to the
        core (`GuestMet`), which holds the charger until the unplug. A charge the core stops for it is stopped and the
        plan cleared; with nothing to stop, the plan still ahead is cleared. A person's Start or a Charge-now start
        goes on. Returns whether a stop went out."""
        async with self._lock:
            token = self._runner.begin()
            facts = self._core_facts(
                lambda: {
                    "met": met,
                    "control_on": self._control_on,
                    "start_pending": self.start_pending,
                    "stop_recent": self._core_stop_recent(),
                },
                core_events.GuestMet.kind,
                token=token,
            )
            outcome: CommandOutcome | None = None
            try:
                verdict = None if facts is None else self._runner.verdict(core_events.GuestMet(**facts), token)
                if verdict is None or not met:
                    return False
                if ("stop", "guest_met") in verdict:
                    _LOGGER.info(
                        "SpotNav charger %s: the guest car's amount is delivered, stopping until it is unplugged",
                        self.entry_id,
                    )
                    self._record_completion("energy", target_soc_percent=None)
                    outcome = CommandOutcome(False)
                    await self._stop_locked(clear_schedule=True)
                    outcome = self._core_stop_outcome(True)
                    return True
                if self.plan is not None and self.plan.auto_owned:
                    # Nothing to stop: the windows still ahead start nothing for the guest any more.
                    self.plan = None
                    self._cancel_timers()
                    self._async_disarm_target_listener()
                    await self._async_save()
                self._notify()
                return False
            finally:
                self._core_end_event(token, facts, lambda: core_events.GuestMet(**facts), outcome=outcome)

    @property
    def guest_met(self) -> bool:
        """Whether a guest car's amount is delivered at this plug-in: the charger is held until the unplug (the core's
        `guest_met`)."""
        return self._runner.session.guest_met

    def validate_plan(self, plan: ChargingPlan) -> ChargingPlan:
        """The shared plan rules for a plan however built. Pure: nothing stored, timed or notified."""
        windows = plan.windows
        if not 1 <= len(windows) <= MAX_SCHEDULE_PERIODS:
            # `periods=[]` on a typed plan means no window list, which `windows` reads as the single
            # `start`/`end`; a count outside the bound is refused whatever the shape.
            raise ValueError(
                f"Schedule must contain between one and {MAX_SCHEDULE_PERIODS} periods"
            )
        previous_end: datetime | None = None
        for start, end in windows:
            if end <= start:
                raise ValueError("Period end must be after its start")
            if previous_end is not None and start < previous_end:
                raise ValueError("Charging periods must be ordered and must not overlap")
            previous_end = end
        if plan.end_time <= dt_util.utcnow():
            raise ValueError("End time must be in the future")
        if plan.end_time > dt_util.utcnow() + timedelta(days=7):
            raise ValueError("End time must be within seven days")
        self._validate_amps(plan.amps)
        return plan

    async def async_install(self, plan: ChargingPlan) -> None:
        """Store and activate an already validated plan exactly once, or change nothing.

        Order matters: check the live current bounds, persist, then adopt in memory and arm.

        * a validation failure changes nothing;
        * a storage failure restores the previous in-memory plan and target record, so no timer, listener
          or service call happens;
        * a failure while arming rolls back to the previous plan, in storage and memory, because timers that
          do not match the plan would charge at hours nobody asked for; a rollback that itself fails has its
          own stable code.

        Returns `None` on success, else a `ChargingExecutionError`. Nothing is notified on failure. Held
        under the operation lock.
        """
        async with self._lock:
            await self._install_locked(plan)

    async def _install_locked(self, plan: ChargingPlan) -> None:
        """The installation itself. Runs with the operation lock held."""
        # Re-run on purpose: this method is also reachable directly, and the cost is one entity read.
        self._validate_amps(plan.amps)
        previous_plan = self.plan
        previous_target_stop = self._target_stop
        token = self._runner.begin()
        window_open = False
        # A plan for another need or departure is not done because the car ended the one before by itself.
        need_changed = car_ended_decide.plan_need_changed(previous_plan, plan)
        try:
            # A new plan replaces the one a top-off finished: its windows decide from here.
            self._clear_top_off()
            self.plan = plan
            # The plan this record described is being replaced.
            self._target_stop = None
            # A new plan with no window open now ends the wish a balancing pause interrupted, and whose charge it was
            # with it (the core decides it).
            window_open = self.plan_window_active_now
        finally:
            self._runner.end(token, core_events.PlanInstalled(window_open=window_open, need_changed=need_changed))
        try:
            await self._async_save()
        except Exception as err:
            self.plan = previous_plan
            self._target_stop = previous_target_stop
            raise ChargingExecutionError(
                EXECUTION_STORAGE_FAILED, "the charging plan could not be stored"
            ) from err
        try:
            # A schedule that arrives already satisfied ends at once rather than booking unusable
            # quarter-hours. Satisfied by the stop of the plan it replaces (the re-arm opening its window, or the
            # check below), it ends on that stop's record (`_standing_target_stop`).
            self._replaced_target_stop = previous_target_stop
            try:
                await self._reschedule_locked()
                await self._enforce_target_locked()
            finally:
                self._replaced_target_stop = None
        except Exception as err:
            await self._rollback_install(previous_plan, previous_target_stop, err)
            if isinstance(err, ChargingExecutionError):
                raise
            raise ChargingExecutionError(
                EXECUTION_RESCHEDULE_FAILED, "the charging plan could not be armed"
            ) from err
        self._notify()

    async def _rollback_install(
        self,
        plan: ChargingPlan | None,
        target_stop: dict[str, Any] | None,
        cause: BaseException,
    ) -> None:
        """Put the previous plan back, in memory and storage. Best effort, and named."""
        self._cancel_timers()
        self.plan = plan
        self._target_stop = target_stop
        try:
            await self._async_save()
            await self._reschedule_locked()
        except Exception as err:  # noqa: BLE001 - reported as a rollback failure, not raised raw
            _LOGGER.error(
                "SpotNav charger %s: rolling back a failed installation also failed: %s: %s",
                self.entry_id,
                type(err).__name__,
                err,
            )
            _LOGGER.debug("SpotNav charger %s: the rollback failed", self.entry_id, exc_info=True)
            raise ChargingExecutionError(
                EXECUTION_ROLLBACK_FAILED,
                "the previous charging plan could not be restored",
            ) from cause

    async def async_cancel(self, *, by_person: bool = False) -> None:
        """Stop charging and remove the active schedule. One operation, one lock. `by_person` as for `async_stop`."""
        async with self._lock:
            if self._runner.depth:
                await self._stop_locked(clear_schedule=True, by_person=by_person)
                return
            await self._core_direct_stop(self._stop_locked(clear_schedule=True, by_person=by_person), True)

    async def async_follow_schedule(self) -> None:
        """Immediately restore the charger state required by the saved plan."""
        async with self._lock:
            await self._follow_locked()

    async def _follow_locked(self) -> None:
        """The follow itself. Runs with the operation lock held."""
        if self.plan is None:
            raise HomeAssistantError("No charging schedule is active")
        await self._reschedule_locked()

    async def async_clear_plan_keep_charge(self, *, dropped: bool = False) -> None:
        """Clear the plan without touching the charger: the strategy left it while a charge that is not the plan's
        runs (the car's minimum charge level's), decided in the strategy change's feed. `dropped`: nothing fed the
        core this clear (a plan whose settings are gone, `AutoExecutor._clear_superseded_locked`), so it is fed as
        a dropped plan (`PlanDropped`), as `async_drop_plan` feeds it."""
        async with self._lock:
            if not dropped:
                await self._end_plan_locked()
                return
            token = self._runner.begin()
            try:
                await self._end_plan_locked()
            finally:
                self._runner.end(token, core_events.PlanDropped())

    async def async_confirm_plan_revision(self, identity: str, revision: int) -> None:
        """A calculation of settings revision `revision` proposed what the installed plan `identity` already does: the
        plan carries that revision from now, saved with it (`AutoExecutor._confirm_revision`). The plan is the same
        object; nothing else of it changes."""
        async with self._lock:
            plan = self.plan
            if plan is None or not plan.auto_owned or plan.auto_identity != identity:
                return
            current = plan.auto_settings_revision
            if current is not None and current >= revision:
                return
            plan.auto_settings_revision = revision
            await self._async_save_quietly()
            self._notify()

    async def async_end_superseded_plan(self) -> bool:
        """A settings change whose answer is to wait superseded the plan (`AutoExecutor._clear_superseded_locked`),
        decided under this controller's lock, so no start of ours is half way:

        * the plan's own charge whose control reads on is stopped and the plan cleared; the core decides the stop
          (`PlanSuperseded`): one a person, the car's minimum level, the sun or the hybrid hand-off owns goes on and
          only the plan is cleared;
        * the plan's own charge that cannot be seen (its control unreadable, or a start of ours not answered yet)
          keeps the plan: dropped now, the charge would run on with nothing to stop it. The boundary decides again at
          this controller's next change;
        * otherwise the plan is cleared touching no charge (fed as a dropped plan), and a charge of it load balancing
          holds back is not given back.

        Nothing is told: the charge did not stop unexpectedly. Returns whether the plan was cleared (`False`: kept, also
        when the core could not decide)."""
        async with self._lock:
            if self.plan is None:
                return True
            if self._owner_origin == "plan_window" and not self._control_on:
                if self._control_observation is None or self.start_pending:
                    _LOGGER.debug(
                        "SpotNav charger %s: the earlier plan's charge cannot be seen yet; the plan is kept until it can",
                        self.entry_id,
                    )
                    return False
            if not (self._owner_origin == "plan_window" and self._control_on):
                if self.balancing_holds("plan_window"):
                    # The plan's charge load balancing paused is not wanted any more: not given back.
                    self.forget_balancing_pause()
                token = self._runner.begin()
                try:
                    await self._end_plan_locked()
                finally:
                    self._runner.end(token, core_events.PlanDropped())
                return True
            token = self._runner.begin()
            facts = self._core_facts(
                lambda: {
                    "control_on": self._control_on,
                    "handed_off": self._core_handed_off(),
                    **self._core_hold_facts(),
                },
                core_events.PlanSuperseded.kind,
                token=token,
            )
            outcome: CommandOutcome | None = None
            try:
                verdict = None if facts is None else self._runner.verdict(core_events.PlanSuperseded(**facts), token)
                if verdict is None:
                    return False
                if ("stop", "superseded") in verdict:
                    _LOGGER.info(
                        "SpotNav charger %s: the settings changed and the answer for them is to wait; stopping the "
                        "earlier plan's charge",
                        self.entry_id,
                    )
                    outcome = CommandOutcome(False)
                    await self._stop_locked(clear_schedule=True)
                    outcome = self._core_stop_outcome(True)
                    return self.plan is None
                await self._end_plan_locked()
                return True
            finally:
                self._core_end_event(token, facts, lambda: core_events.PlanSuperseded(**facts), outcome=outcome)
