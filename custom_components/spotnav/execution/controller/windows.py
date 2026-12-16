"""The plan's windows: their timers (`_reschedule_locked`), a window's start by its timer, a re-arm or a plug-in, and a
window's end (its stop, the hand-over to the next plan or the sun, the charge it spares)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers.event import async_track_point_in_utc_time
from homeassistant.util import dt as dt_util

from ...core import events as core_events
from ...core.ownership import NO_CAR_FACTS, window_end_spared
from ..session_runner import CommandOutcome, FeedToken
from .const import AUTOMATIC_START, AUTOMATIC_STOP, HYBRID_LOG_TOKEN
from .decide import windows as decide

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class Windows(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    @property
    def plan_expects_charge(self) -> bool:
        """Whether the installed plan expects this charger to be charging now, so a charge that is not
        running is a surprise: a window of the plan is open, nothing else owns the charger (a pause,
        solar), Auto is not paused (a person's Start or Stop pauses it), the car has not ended the charge
        in this window, load balancing has not paused the charge, the target is not being stopped for, the
        plan is not superseded by a wait (`_superseded_holds_start`), and the vehicle is not known to be unplugged.
        """
        return (
            self.plan_window_active_now
            and not self._target_stopping
            and not self._balancing.paused
            and not self._hold_blocked()
            and self._automatic_permitted(AUTOMATIC_START)
            and not self._superseded_holds_start()
            and not self._car_ended_holds_window()
            and self.adapter.vehicle_connected() is not False
        )

    def _open_window_end(self) -> datetime | None:
        """The end of the plan's window open now (a top-off's deadline while one runs), or `None`."""
        plan = self.plan
        if plan is None:
            return None
        if self.top_off_until is not None:
            return self.top_off_until
        try:
            windows = plan.windows
        except ValueError:
            return None
        return decide.open_window_end(windows, dt_util.utcnow())

    async def async_start_on_plug_in(self) -> bool:
        """A vehicle was plugged in: start the installed plan's window that is open now, as its start
        would have. Returns whether a start was sent.

        Nothing starts while something else owns the charger (Auto paused, which a person's Start or Stop
        does, solar), after the car ended a charge in this plug-in, when the charge control already runs, or
        when the plan's target is reached; a start is capped by load balancing as every start is
        (`_start_locked`).
        """
        async with self._lock:
            return await self._plug_in_start_locked()

    async def _async_plug_in_start(self) -> bool:
        """The plug-in start this controller makes itself (no connection handler takes care of it), as an
        automatic decision (`_automatic`)."""
        async with self._automatic(AUTOMATIC_START) as allowed:
            return allowed and await self._plug_in_start_locked()

    async def _plug_in_start_locked(self, *, trigger: str = core_events.TRIGGER_PLUG_IN) -> bool:
        """The start at plug-in, with the lock held; also a window start's retry (`TRIGGER_RETRY`), which rechecks
        everything a plug-in does."""
        if self._superseded_holds_start():
            # The settings changed and the answer for them is to wait: nothing of the earlier plan starts.
            return False
        token = self._runner.begin()
        self._core_car_facts = NO_CAR_FACTS
        facts = self._core_facts(
            lambda: {
                "window_open": self._open_window_end() is not None,
                "target_stopping": self._target_stopping,
                "top_off": self.top_off_until is not None,
                **self._core_start_facts(),
            },
            core_events.WindowStart.kind,
            token=token,
        )
        note: dict[str, Any] = {"outcome": None, "target": False}
        try:
            verdict = self._core_window_start_verdict(trigger, facts, token)
            if verdict is None:
                return False
            return await self._core_plug_in_start(note, verdict, trigger=trigger)
        finally:
            self._core_end_event(
                token,
                facts,
                lambda: core_events.WindowStart(
                    trigger=trigger,
                    target_reached=note["target"],
                    **facts,
                    **self._core_take_car_facts(),
                ),
                outcome=note["outcome"],
            )

    async def _core_plug_in_start(
        self, note: dict[str, Any], verdict: frozenset[tuple[str, str]], *, trigger: str = core_events.TRIGGER_PLUG_IN
    ) -> bool:
        """The start at plug-in as the core decided it: a claim, a start after the target's own check, or nothing."""
        if ("start", "claim") in verdict:
            if await self._claim_locked():
                note["outcome"] = CommandOutcome(True)
            return False
        if ("start", "plan_window") not in verdict:
            return False
        if await self._enforce_target_locked():
            note["target"] = True
            return False
        return await self._plug_in_start_send(note, trigger)

    async def _plug_in_start_send(self, note: dict[str, Any], trigger: str) -> bool:
        """The start a plug-in (or a window start's retry) decided on."""
        if trigger == core_events.TRIGGER_RETRY:
            _LOGGER.info(
                "SpotNav charger %s: the window's start has not taken; sending it again (retry %s of %s)",
                self.entry_id,
                self._start_retry_count,
                self._start_retry_limit(),
            )
        else:
            _LOGGER.info("SpotNav charger %s: plugged in inside a planned window, starting", self.entry_id)
            self._arm_start_retry()
        note["outcome"] = CommandOutcome(False)
        executed = await self._start_locked(cause="plan_window")
        note["outcome"] = self._core_start_outcome(executed)
        return executed

    def _core_window_start_verdict(
        self, trigger: str, facts: dict[str, Any] | None, token: FeedToken
    ) -> frozenset[tuple[str, str]] | None:
        """The core's verdict on a window start, from the facts and the car-ended rule's (R3), taken for the feed
        `token`; `None` when it could not decide (nothing is sent)."""
        if facts is None:
            return None
        try:
            self._car_ended_holds_window()
            event = core_events.WindowStart(trigger=trigger, **facts, **self._core_car_facts.facts())
        except Exception as err:  # noqa: BLE001 - nothing is sent for it: a failure, told
            self._runner.failed("window_start_facts", core_events.WindowStart.kind, err, token=token)
            return None
        return self._runner.verdict(event, token)

    def _next_window_start(self) -> datetime | None:
        """The start of the next window while the time is outside every window of the plan, else
        `None`: no plan, a plan whose windows are all past, or a window open now.
        """
        plan = self.plan
        if plan is None:
            return None
        try:
            windows = plan.windows
        except ValueError:
            return None
        return decide.next_window_start(windows, dt_util.utcnow())

    async def _reschedule_locked(self) -> None:
        """Arm the plan's timers, or clear a plan that is over. The lock is held.

        Private because every caller already holds the operation lock (`async_install`,
        `_rollback_install`, `async_initialize`, `_follow_locked`); re-acquiring would deadlock.
        """
        self._cancel_timers()
        self._armed = True
        if self.plan is None:
            self._async_disarm_target_listener()
            return
        # Armed before the windows are decided so a plan with a target is watched from the moment
        # it exists, including across a restart (`async_initialize` resumes through this call).
        self._async_arm_target_listener()
        now = dt_util.utcnow()
        try:
            windows = self.plan.windows
        except ValueError:
            # A plan whose instants cannot be read has no window, as every other reader of them takes it: nothing
            # is armed. Plans come through `validate_plan` or `stored_plan`, so only one changed afterwards gets here.
            _LOGGER.warning("SpotNav charger %s: the plan's windows cannot be read; nothing is armed", self.entry_id)
            return
        phase = decide.rearm_phase(windows, now)
        if phase == "past_last":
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
            resumes = False
            try:
                if self._resume_top_off(now):
                    # The car is finishing its charge past the last window (a restart, a follow): the
                    # top-off's own timers end it.
                    resumes = True
                    return
                # A plan whose windows are all past is history, kept so the execution layer can report it
                # as `complete` (a reload must not claim Auto never ran); nothing is armed for it.
                self._async_disarm_target_listener()
                # A plan charge of ours still running past the last window is stopped (never a person's).
                verdict = (
                    None
                    if facts is None
                    else self._runner.verdict(core_events.Rearm(past_last=True, top_off_resumes=False, **facts), token)
                )
                if verdict is not None and ("stop", "stray") in verdict:
                    outcome = CommandOutcome(False)
                    stopped = await self._automatic_stop_locked(
                        "the stop of a plan charge past the plan's last window"
                    )
                    outcome = self._core_stop_outcome(stopped)
                return
            finally:
                self._core_end_event(
                    token,
                    facts,
                    lambda: core_events.Rearm(past_last=True, top_off_resumes=resumes, **facts),
                    outcome=outcome,
                )
        active = phase == "open"
        if active and self._car_ended_holds_window():
            # The car ended a person's charge in this plug-in: the window open then is not started again,
            # nor any later one while the car is known full and its need has not grown.
            pass
        elif active:
            # A window already open is a window start like any other and goes through the veto, so
            # a restart mid-window cannot switch a charger on for a car already at target. Only a plan the
            # target's stop ended arms nothing: one whose stop was not executed stays, and its windows'
            # timers are armed as ever.
            if await self._start_window_locked(trigger=core_events.TRIGGER_REARM) and self.plan is None:
                return
        else:
            # Re-arming outside a window stops a charge that runs; a person who starts it again
            # after that is respected, as after the hold (`window_hold.py`). Only the plan's own charge is
            # the plan's to stop: one a window's end spares (a person's Start, a Charge-now start, the sun's,
            # one load balancing holds back for them), or one something else owns (a pause, solar, the
            # hybrid hand-off), goes on.
            token = self._runner.begin()
            facts = self._core_facts(
                lambda: {
                    "charging": self.charging,
                    # The charger's own word only: a car's cloud saying "unplugged" can be stale.
                    "connected": self.adapter.charger_vehicle_connected(),
                    "handed_off": self._core_handed_off(),
                    **self._core_hold_facts(),
                },
                core_events.Rearm.kind,
                token=token,
            )
            outcome = None
            try:
                verdict = None if facts is None else self._runner.verdict(core_events.Rearm(past_last=False, **facts), token)
                if verdict is not None and ("stop", "rearm") in verdict:
                    was_charging = self.charging
                    generation = self._session_generation
                    outcome = CommandOutcome(False)
                    stopped = await self._automatic_stop_locked("the stop outside the plan's windows")
                    outcome = self._core_stop_outcome(stopped)
                    if stopped and was_charging and self._session_generation == generation:
                        # Saved at once, the owner as the stop makes it: the plug-in is held from its result on, and
                        # a restart now must not read the charge as still running.
                        await self._async_save_quietly()
            finally:
                self._core_end_event(token, facts, lambda: core_events.Rearm(past_last=False, **facts), outcome=outcome)
            # Saved soon once decided: the stop's result held the plug-in, which the core's session keeps.
            self._save_memory_soon()
        for kind, at in decide.window_timers(windows, now):
            # Three methods rather than one taking a flag: binding the flag needs a lambda or partial, which is not
            # marked `@callback`, so Home Assistant runs it in a worker thread where `async_create_task` raises,
            # `async_stop` never runs and the charge control stays on.
            action = (
                self._async_start_callback
                if kind == "start"
                else self._async_final_end_callback
                if kind == "final_end"
                else self._async_end_callback
            )
            self._timer_cancels.append(async_track_point_in_utc_time(self.hass, action, at))

    async def _async_start_window(self) -> bool:
        """Open a window: start its charge, or report that the target ended the plan.

        Takes the operation lock and delegates; a window timer fires into this, and its decision must not
        land beside a plan being replaced. An automatic decision (`_automatic`): a pause stored meanwhile
        keeps it from starting anything.
        """
        async with self._automatic(AUTOMATIC_START) as allowed:
            return allowed and await self._start_window_locked(trigger=core_events.TRIGGER_TIMER)

    async def _start_window_locked(self, *, trigger: str = core_events.TRIGGER_TIMER) -> bool:
        """The window opening itself, with the operation lock held.

        The veto and the start are one step, so no window starts without the decision. A veto only decides
        not to start: it never moves, adds or extends a window and never touches a current. Returns whether
        the target ended the plan instead of starting anything, so a caller arming timers knows there is no
        plan left to arm.
        """
        if self._superseded_holds_start():
            _LOGGER.info(
                "SpotNav charger %s: a window of the earlier plan opens, but the settings changed and the answer for "
                "them is to wait; nothing is started",
                self.entry_id,
            )
            return False
        # The feed opens first: the window start ends the hold of the plug-in session before anything else of it.
        token = self._runner.begin()
        if self._target_stopping:
            # A stop is in flight and the plan stays live until its turn_off is awaited: starting now
            # would race it. Report the charge as over so no caller arms timers or starts it.
            self._runner.end(token, core_events.WindowStart(trigger=trigger, target_stopping=True))
            return True
        try:
            # The target's stop, if it fires, is fed inside this one and decided when it happens.
            ended = await self._enforce_target_locked()
        except BaseException:
            self._runner.end(token, core_events.WindowStart(trigger=trigger, target_reached=True))
            raise
        if ended:
            self._runner.end(token, core_events.WindowStart(trigger=trigger, target_reached=True))
            return True
        self._core_car_facts = NO_CAR_FACTS
        facts = self._core_facts(self._core_start_facts, core_events.WindowStart.kind, token=token)
        outcome: CommandOutcome | None = None
        try:
            verdict = self._core_window_start_verdict(trigger, facts, token)
            if verdict is None or ("start", "plan_window") not in verdict:
                if not self._automatic_permitted(AUTOMATIC_START):
                    _LOGGER.info(
                        "SpotNav charger %s: a window opens while Auto is paused; nothing is started", self.entry_id
                    )
                return False
            outcome = CommandOutcome(False)
            # Armed before the command: a start that raises is decided again too.
            self._arm_start_retry()
            finished = self._car_finished()
            executed = await self._start_locked(cause="plan_window")
            outcome = self._core_start_outcome(executed)
            if executed and finished:
                self._note_finished_try()
            if not executed and not self._start_held_back and not self._charger_ready():
                # Not sent: the charger's integration has not loaded. Decided again once it has.
                self._owe("the window's start")
            return False
        finally:
            self._core_end_event(
                token,
                facts,
                lambda: core_events.WindowStart(trigger=trigger, **facts, **self._core_take_car_facts()),
                outcome=outcome,
            )

    def set_end_window_guard(self, guard: Callable[[], bool] | None) -> None:
        """Set (or clear with `None`) the window-end guard (see `_async_end_callback`).

        A setter because the guard's answer (is this charger's solar coordinator `on` or `disarming`)
        depends on a coordinator built after this controller during the same setup.
        """
        self._end_window_guard = guard

    @property
    def plan_window_active_now(self) -> bool:
        """Whether `self.plan` has a window covering this instant: the read-only half of hybrid
        arbitration (while a plan window is active, the solar coordinator issues no start, stop or
        set_current).

        Unlike `charge_expected_now` it ignores `self.charging` (a fact about the plan, not about the switch
        being on for another reason) and answers `False` for a plan whose stored instants cannot be read. A
        top-off past the last window (`top_off_until`) is the plan's too: nothing else takes the charger
        while it runs.
        """
        plan = self.plan
        if plan is None:
            return False
        if self.top_off_until is not None:
            return True
        try:
            windows = plan.windows
        except ValueError:
            return False
        return decide.window_open(windows, dt_util.utcnow())

    @callback
    def _async_start_callback(self, _now: datetime) -> None:
        if self.hass.is_stopping:
            return  # Home Assistant's stop cancels no point-in-time timer: no start after load balancing shut down
        # Logged when it fails (a start the charger's cloud refused): never an unretrieved task exception.
        self._async_spawn(self._async_start_window(), "the window's start")

    @callback
    def _async_end_callback(self, _now: datetime) -> None:
        """A window ended and another follows: stop the plan's charge (never one a person or the sun owns,
        `core.ownership.window_end_spared`) but keep the schedule, unless
        `end_window_guard` says the sun can carry the charge past this boundary (see
        `set_end_window_guard`), in which case nothing happens and charging continues, or the next plan
        takes the charge over at this boundary (`_successor_continues`).
        """
        self._cancel_start_retry()
        self._cancel_unheld_check()
        if self._end_window_guard is not None and self._end_window_guard():
            _LOGGER.debug(
                "%s charger %s: window ended with sun available, handing off to solar control",
                HYBRID_LOG_TOKEN,
                self.entry_id,
            )
            self._runner.feed(core_events.WindowEnd(handed_off=True))
            return
        if self._successor_continues():
            self._runner.feed(core_events.WindowEnd(continued=True))
            self._async_spawn(self._async_hand_over(final=False), "the window end's hand-over")
            return
        self._window_end()

    def _window_end(self) -> None:
        self._async_spawn(self._async_window_end_stop(clear_schedule=False), "the window end's stop")

    def _superseded_holds_start(self) -> bool:
        """Whether the plan in force is superseded by a wait (`AutoExecutor.superseded_by_wait`): the person changed
        their settings and the answer for them is to wait, so none of its windows starts a charge, whatever opens it
        (its timer, a re-arm after a restart, a plug-in, a retry)."""
        probe = getattr(self._automatic_gate, "superseded_by_wait", None)
        if probe is None:
            return False
        try:
            return bool(probe())
        except Exception:  # noqa: BLE001 - an unreadable boundary holds nothing back: the window as ever
            _LOGGER.debug("superseded_holds_start: ignored failure (an unreadable boundary holds nothing back: the window as ever)", exc_info=True)
            return False

    def _successor_continues(self) -> bool:
        """Whether the execution boundary holds the next plan, waiting for this window boundary, with a window
        open now (`AutoExecutor.successor_continues`): a best-effort plan ending at its departure while the next
        departure's plan begins then. Its install takes the charge over, so this boundary sends no stop and
        records no end: no contactor cycle, one charge. Either order of the two works: a plan installed first
        cancels this end's timer and its re-arm keeps the charge (`_reschedule_locked`)."""
        probe = getattr(self._automatic_gate, "successor_continues", None)
        if probe is None:
            return False
        try:
            return bool(probe())
        except Exception:  # noqa: BLE001 - an unreadable boundary hands nothing over: the end as ever
            _LOGGER.debug("successor_continues: ignored failure (an unreadable boundary hands nothing over: the end as ever)", exc_info=True)
            return False

    async def _async_hand_over(self, *, final: bool) -> None:
        """The window boundary handed to the next plan (`_successor_continues`): it is installed now. When it is
        not after all (its proposal went stale meanwhile), the boundary ends the charge as it always did."""
        plan = self.plan
        apply = getattr(self._automatic_gate, "async_apply_pending", None)
        if apply is not None:
            await apply()
        if self.plan is not plan or self._shut_down:
            return
        _LOGGER.debug("SpotNav charger %s: the next plan was not installed at the window's end", self.entry_id)
        if final:
            self._final_window_end()
        else:
            self._window_end()

    @callback
    def _async_final_end_callback(self, _now: datetime) -> None:
        """The last window ended: stop the plan's charge (a person's or the sun's goes on,
        `core.ownership.window_end_spared`) and clear the schedule, unless `end_window_guard` says the
        sun can carry the charge past this boundary; then neither happens and solar mode owns the
        charger (see `plan_window_active_now`, `False` once every window is past). A plan that charges
        to the car's own limit with the car still drawing is not stopped either: the car finishes it in
        a top-off (`top_off.py`, `_async_begin_top_off`), nor one the next plan takes over at this instant
        (`_successor_continues`). One whose car already draws nothing is left on (`left_on.py`).
        """
        self._cancel_start_retry()
        self._cancel_unheld_check()
        if self._end_window_guard is not None and self._end_window_guard():
            _LOGGER.debug(
                "%s charger %s: final window ended with sun available, handing off to solar control",
                HYBRID_LOG_TOKEN,
                self.entry_id,
            )
            self._runner.feed(core_events.FinalWindowEnd(handed_off=True))
            return
        if self._successor_continues():
            # The next plan begins now and takes the charge over: no stop, no top-off, and no end recorded.
            self._runner.feed(core_events.FinalWindowEnd(continued=True))
            self._async_spawn(self._async_hand_over(final=True), "the last window end's hand-over")
            return
        self._final_window_end()

    def _final_window_end(self) -> None:
        spared = window_end_spared(self._runner.session)
        end = decide.final_window_end(
            spared=spared,
            top_off_wanted=not spared and self._top_off_wanted() is not None,
            plan=self.plan is not None,
            control_on=self._control_on,
            car_ended_waits=self._car_ended.wait is not None,
        )
        if end.action == "spare":
            # Not the plan's charge: the plan ends with its last window, the charge goes on (decided again
            # under the lock).
            self._async_spawn(self._async_window_end_stop(clear_schedule=True), "the last window's end")
            return
        if end.action == "top_off":
            # A car still drawing on a charge to its own limit finishes it: the top-off decides again
            # under the lock, and ends the plan as this would have when it may not run.
            self._async_spawn(self._async_begin_top_off(), "the last window's end")
            return
        if end.plan_done and self.plan is not None:
            # A charge still running at the last window's end: the plan is done. Not when the car ended it short of
            # the target: that end was told when the car ended it.
            self._record_completion("plan_done", target_soc_percent=self.plan.target_soc_percent)
        self._async_spawn(self._async_window_end_stop(clear_schedule=True), "the last window end's stop")

    async def _async_window_end_stop(self, *, clear_schedule: bool) -> None:
        """A window's end stops the plan's charge, as an automatic decision (`_automatic`)."""
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            if (
                clear_schedule
                and allowed
                and await self._leave_on_locked(core_events.LEAVE_ON_FINAL_WINDOW_END)
            ):
                # A charge to the car's own limit the car ended by itself: the plan ends, the charger is left on.
                return
            event = core_events.FinalWindowEnd() if clear_schedule else core_events.WindowEnd()
            token = self._runner.begin()
            outcome: CommandOutcome | None = None
            try:
                verdict = self._runner.verdict(event, token)
                if verdict is None:
                    # The core could not decide: nothing is sent, and the plan is left as it is.
                    return
                if ("stop", "final_window_end" if clear_schedule else "window_end") in verdict:
                    outcome = CommandOutcome(False)
                    stopped = await self._automatic_stop_locked(
                        "the window end's stop", clear_schedule=clear_schedule, request=True
                    )
                    outcome = self._core_stop_outcome(stopped)
                elif allowed:
                    await self._window_end_spare_locked(clear_schedule=clear_schedule)
            finally:
                self._runner.end(token, event, outcome=outcome)

    async def _window_end_spare_locked(self, *, clear_schedule: bool) -> None:
        """A window's end that leaves the charge running, with the operation lock held: it is not the plan's (the
        core's owner), and the last window's end ends the plan."""
        _LOGGER.info(
            "SpotNav charger %s: a planned window ended; the charge is not the plan's (%s), so it goes on%s",
            self.entry_id,
            self._runner.session.owner,
            " and the plan ends" if clear_schedule else "",
        )
        if clear_schedule:
            await self._end_plan_locked()

    async def _end_plan_locked(self) -> None:
        """Clear the plan, its top-off and its timers without touching the charger, as a stop that clears
        the schedule clears them (`_stop_locked`)."""
        self.plan = None
        self._clear_top_off()
        self._cancel_timers()
        self._async_disarm_target_listener()
        await self._async_save()
        self._notify()
