"""The stop: a person's, load balancing's or an automatic decision's (`_stop_locked`), one that did not go out or held
the charge at its floor, and an automatic stop owed or tried again."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from homeassistant.util import dt as dt_util
from homeassistant.util.hass_dict import HassKey

from ...const import DEFAULT_MIN_CURRENT_A, DOMAIN
from ..chargers.base import STOP_HELD_AT_FLOOR
from ...core.ownership import SENT_STOP
from .const import (
    BOOST_STOP_SETTLE_S,
    EXECUTION_STOP_HELD_AT_FLOOR,
    EXECUTION_STOP_NOT_EXECUTED,
    STOP_NOT_DONE_CODES,
    STOP_RETRY_S,
)
from .decide import stop as decide
from .results import ChargingExecutionError

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)

#: The chargers already told that their integration has no service to end a boost (`_tell_missing_boost_stop`): once
#: per charger for each run of Home Assistant, also when the charger's entry is loaded again meanwhile.
_MISSING_BOOST_STOP_TOLD: HassKey[set[str]] = HassKey(f"{DOMAIN}_missing_boost_stop_told")


class Stop(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    async def async_stop(
        self,
        *,
        clear_schedule: bool = False,
        balancing: bool = False,
        urgent: bool = True,
        by_person: bool = False,
        hard: bool = False,
    ) -> None:
        """Stop charging, optionally removing the saved schedule. Takes the operation lock and
        delegates to `_stop_locked`. A person's Stop is the execution boundary's: it pauses Auto for the
        plug-in session and clears the plan (`AutoExecutor`), and says so (`by_person`): a person's stop is never
        undone when the charger is handed back.

        Any stop but load balancing's pause (`balancing`) ends a top-off, and with it the plan whose
        windows are all past: a person's Stop, a pause, solar standing it down. A stop through here goes out
        even while another settles (`urgent`, a person's): an automatic decision passes `urgent=False`.

        On a charger that has learnt to rest, the stop is carried out as a rest in its own solar mode (`_stop_locked`),
        unless it must end the draw whatever it costs (`hard`: load balancing's stop for an overload).
        """
        async with self._lock:
            request = self._stop_request_locked(
                clear_schedule=clear_schedule, balancing=balancing, urgent=urgent, by_person=by_person, hard=hard
            )
            if self._runner.depth:
                await request
                return
            await self._core_direct_stop(request, clear_schedule)

    async def _stop_request_locked(
        self,
        *,
        clear_schedule: bool = False,
        balancing: bool = False,
        urgent: bool = False,
        defer_unready: bool = False,
        by_person: bool = False,
        hard: bool = False,
    ) -> None:
        """`async_stop` itself, with the operation lock held."""
        if decide.ends_top_off(top_off_running=self._top_off_until is not None, balancing=balancing):
            # The plan ends with its top-off.
            _LOGGER.info("SpotNav charger %s: the top-off is stopped", self.entry_id)
            clear_schedule = True
        await self._stop_locked(
            clear_schedule=clear_schedule,
            urgent=urgent,
            defer_unready=defer_unready,
            by_person=by_person,
            hard=hard,
        )

    async def _stop_locked(
        self,
        *,
        clear_schedule: bool = False,
        urgent: bool = False,
        defer_unready: bool = False,
        by_person: bool = False,
        hard: bool = False,
    ) -> None:
        """The stop itself, with the operation lock held: stop charging, optionally removing the saved
        schedule.

        A stop that goes out makes the charger's stopped state SpotNav's own (`_own_stop`), unless a person asked for
        it (`by_person`) or it upholds a person's Stop or pause; a person's stop clears it whether or not anything
        is sent.

        Says nothing about a target stop: `_async_target_stop` writes that record before calling this, so
        the window-end stop and an explicit cancel record nothing. Clearing the plan drops the state-change
        subscription, since a gone plan enforces nothing. A stop of an automatic decision while another
        settles (`_stop_settling`) sends nothing (`_stop_settled` says so); an `urgent` one (a safety stop, a
        person's Stop) always goes out.

        An automatic decision's stop (`defer_unready`) that would send nothing only because the charge control
        cannot be read yet (its integration has not loaded, right after a restart) is not done either: it raises
        `EXECUTION_STOP_NOT_EXECUTED` before anything is forgotten, and `_automatic_stop_locked` owes it.

        A stop the charger answers by holding the charge at its floor (`STOP_HELD_AT_FLOOR`) did not end the charge:
        like one not executed it forgets nothing and raises, as `EXECUTION_STOP_HELD_AT_FLOOR`.

        A charger that has learnt to rest (`StartStopPath.rests`: its stop ends a session of its own that no command
        begins again) is put in its own solar mode instead, where it draws the surplus only and keeps that session:
        the same stop for everything here, carried out as a rest and told as one (`_stop_rested`, for the core). One
        already resting has nothing more to be sent, unless it runs a boost of its own there (a zappi's manual, smart
        or timer boost in Eco+: `boosts_on_own_solar`). That is a charge, from the grid, which a reached target or a
        person's Stop has to end as any: the service the charger's profile names ends the boost and leaves the mode
        (`ChargerAdapter.async_end_boost`). Where the charger's integration, as installed, does not have that
        service (an ha-myenergi from before it), it is not called and nothing is sent, as to any charger at rest: the
        boost runs on, which the log says once (`_tell_missing_boost_stop`). Only a `hard` stop (load balancing's,
        for an overload) selects the charger's stop there: the fuse comes before the session.

        While the car discharges through the charger (`hands_off`) no stop goes out, whoever asks: it would end the
        discharge the person started, and a discharge draws nothing from the grid. The stop sends nothing as one whose
        charge control cannot be read does (`StopPlan.unobserved`): who owns the charge is kept, nothing is owed or
        tried again, and what the charger does once the discharge ends is decided from what it reports then.
        """
        if by_person:
            self._set_own_stop(False)
        rest = self.adapter.rests and not hard
        resting = rest and self.in_rest_mode
        boosting = resting and self.boosts_on_own_solar
        if boosting:
            self._tell_missing_boost_stop()
        boost_stop_at = self._boost_stop_at
        end_boost = decide.ends_boost(
            resting=resting,
            boosting=boosting,
            can_end=self.adapter.ends_boost,
            since_last_s=None if boost_stop_at is None else (dt_util.utcnow() - boost_stop_at).total_seconds(),
            settle_s=BOOST_STOP_SETTLE_S,
        )
        self._stop_rested = False
        hands_off = self.hands_off
        if hands_off:
            _LOGGER.debug("SpotNav charger %s: the stop was not sent, the car discharges", self.entry_id)
        stop_needed = not hands_off and self._stop_needed and (not resting or end_boost)
        if not hands_off and decide.stop_deferred(
            defer_unready=defer_unready, stop_needed=stop_needed, control_observation=self._control_observation
        ):
            _LOGGER.debug(
                "SpotNav charger %s: the stop was not sent, the charge control cannot be read yet", self.entry_id
            )
            raise ChargingExecutionError(EXECUTION_STOP_NOT_EXECUTED, "the charger is not ready")
        # What cannot be read (a restart before the charger's entities exist) says nothing about whether the charge is
        # still running, so its owner survives until it can be seen.
        was_owner = self._core_owner
        # Any stop also goes out while a Start of ours is unanswered: the control still reads off, and the start would
        # land after a stop that sent nothing (05:15 on 2026-11-01: a pause five seconds after the window's start, the
        # car then charging against it; a window's end would let the late start run past it the same way). Sent, it
        # answers that start: nothing awaits the start's answer any more.
        plan = decide.plan_stop(
            stop_needed=stop_needed,
            urgent=urgent,
            start_pending=self.start_pending and not hands_off,
            control_observation=self._control_observation,
            settling=self._stop_settling(),
        )
        start_on_its_way = plan.start_on_its_way
        # For the core: a stop that sends nothing because the control says nothing keeps the owner.
        self._core_unobserved = plan.unobserved
        self._stop_settled = False
        if plan.send == "settled":
            # A stop of ours is on its way and the charger has not answered it: this off decision is that stop's.
            # Sent again it meets no transaction, and the charger rejects it.
            _LOGGER.debug(
                "SpotNav charger %s: a stop is already on its way; not sent again", self.entry_id
            )
            self._stop_settled = True
            self._cancel_stop_retry()
            self._command_unfed = SENT_STOP
        elif plan.send == "send":
            was_sent_at = self._stop_sent_at
            self._stop_sent_at = dt_util.utcnow()
            self._last_switch_command = ("off", self._stop_sent_at)
            # A rest leaves the charger on its own solar regulation: no edge to learn a switched current from.
            self._last_switch_own_solar = rest or self.on_own_solar
            self._stop_in_flight = True
            failure: Exception | None = None
            try:
                # Under `_assign_lock`: a current write already on its way lands before the stop goes out, so it
                # cannot lift the stop after it (Easee pauses by its limit). The stop waits for that one write
                # at most: every regulator write behind it sees `_stop_in_flight` and sends nothing.
                async with self._assign_lock:
                    if end_boost:
                        executed = await self.adapter.async_end_boost()
                    elif rest:
                        executed = await self.adapter.async_rest()
                    else:
                        executed = await self.adapter.async_stop()
            except Exception as err:  # noqa: BLE001 - a command that failed outright did not execute either
                failure = err
                executed = False
            finally:
                self._stop_in_flight = False
            floored = executed == STOP_HELD_AT_FLOOR
            if executed is False or floored:
                # The command never went out (the control is unavailable): nothing of the charge is
                # forgotten, neither who owns it nor the plan, so the retries that apply to a running
                # charge (a pause's retry, the stray-charge stop) still find it.
                self._stop_sent_at = was_sent_at
                self._notify()
                if floored:
                    _LOGGER.warning(
                        "SpotNav charger %s: the charge was not paused; the charger allows no more pauses for now, so "
                        "it holds the charge at %s A instead",
                        self.entry_id,
                        int(DEFAULT_MIN_CURRENT_A),
                    )
                    raise ChargingExecutionError(
                        EXECUTION_STOP_HELD_AT_FLOOR, "the charger held the charge at its floor instead of pausing it"
                    )
                _LOGGER.warning(
                    "SpotNav charger %s: the stop was not executed (the charge control is unavailable)",
                    self.entry_id,
                )
                raise ChargingExecutionError(
                    EXECUTION_STOP_NOT_EXECUTED, "the stop command was not executed"
                ) from failure
            self._cancel_stop_retry()
            # No start is waited on any more (`execution/start_not_taken.py`).
            self._start_not_taken.note_stop()
            # A rest is answered by the mode it selected, not by a control that reads off: nothing settles.
            self._stop_settle_since = None if rest else self._stop_sent_at
            self._stop_rested = rest
            if end_boost:
                self._boost_stop_at = self._stop_sent_at
                _LOGGER.info(
                    "SpotNav charger %s: the charger's own boost was ended; it stays at rest in its own solar mode",
                    self.entry_id,
                )
            self._seen_charging = self.charging
            self._command_unfed = SENT_STOP
            session = self._runner.session
            own = decide.own_stop_after_send(
                by_person=by_person,
                held_off_by_person=session.held_off_by_person,
                span_pause=session.span_pause is not None,
            )
            if own is not None and not rest:
                # A stop of SpotNav's own decision, unless it holds the charger off for a person's Stop or pause.
                self._set_own_stop(own)
            if start_on_its_way:
                # Nor is a current owed to it once it lands (a session-bound number): a late answer of the start
                # would otherwise write the plan's current into the paused charge.
                self._start_sent_at = None
                self._start_write_pending = False
                # The start's late answer (the control on, then off once the stop lands) is not the charge starting
                # again: the stop stays the one on its way, and is not sent again before it has had its time.
                self._seen_charging = None
        elif plan.send == "unfed":
            self._command_unfed = SENT_STOP
        if resting:
            # Nothing was sent and nothing was owed: the charger rests already, and the stop's result says so.
            self._stop_rested = True
        # Whatever start was on its way is over: its share of the site's margin is free for another.
        self._reserve_start(None)
        if self._core_owner != was_owner and not clear_schedule:
            await self._async_save_quietly()
        if clear_schedule:
            self._command_unfed = SENT_STOP
            self.plan = None
            self._clear_top_off()
            self._cancel_timers()
            self._async_disarm_target_listener()
            await self._async_save()
        self._notify()

    def _tell_missing_boost_stop(self) -> None:
        """A boost of the charger's own runs at rest in its own solar mode, and SpotNav would end it now. Where the
        charger's profile names the service for that and the charger's integration, as installed, does not have it
        (`ChargerAdapter.missing_boost_stop`: an ha-myenergi from before its stop-boost service), the service is
        never called: the call would fail, and an automatic stop would try it again every `STOP_RETRY_S` with a
        warning each time. Said instead once per charger for each run of Home Assistant, at warning level, whatever
        decides the stop again after that."""
        missing = self.adapter.missing_boost_stop
        told = self.hass.data.setdefault(_MISSING_BOOST_STOP_TOLD, set())
        if missing is None or self.entry_id in told:
            return
        told.add(self.entry_id)
        _LOGGER.warning(
            "SpotNav charger %s: this version of the charger's integration has no service %s, so a boost at the "
            "charger cannot be ended and the car may charge past its target; update the charger's integration",
            self.entry_id,
            missing,
        )

    async def _automatic_stop_locked(
        self, what: str, *, clear_schedule: bool = False, request: bool = False
    ) -> bool:
        """An automatic decision's stop (a re-arm, a window's end, the hold, a stray charge, a top-off, a
        target, a person's Stop holding the charger off), with the operation lock held. Returns whether it
        went out.

        A stop the charger's control did not execute is never raised to an automatic path: what owns the
        charge and the plan are kept (`_stop_locked`), a warning is logged, and while the charger is seen
        charging the decision is taken again in `STOP_RETRY_S` (and at its next report). A charger whose
        control cannot be read and that is not seen charging needs no stop. A stop a person asked for is
        theirs to hear about (`stop_not_executed`), never through here. A stop the charger answered by holding the
        charge at its floor (`stop_held_at_floor`) is the same: the charge runs on, and the stop is tried again.
        """
        sent_before = self._stop_sent_at
        try:
            if request:
                await self._stop_request_locked(clear_schedule=clear_schedule, defer_unready=True)
            else:
                await self._stop_locked(clear_schedule=clear_schedule, defer_unready=True)
        except ChargingExecutionError as err:
            if err.code not in STOP_NOT_DONE_CODES:
                raise
            floored = err.code == EXECUTION_STOP_HELD_AT_FLOOR
            not_done = decide.automatic_stop_not_done(
                err.code,
                ready=False if floored else self._charger_ready(),
                charging=False if floored else self.charging,
                control_on=self._control_observation is True,
            )
            if not_done.told == "floor_retry":
                # The charge runs on at the floor: the stop is tried again until the charger has a pause to give.
                _LOGGER.info(
                    "SpotNav charger %s: %s held the charge at the floor; trying again in %ss",
                    self.entry_id,
                    what,
                    int(STOP_RETRY_S),
                )
                self._arm_stop_retry()
                return False
            if not_done.owe:
                # The charger's integration has not loaded: the decision is taken again once it has.
                self._owe(what)
            if not_done.told == "retry":
                _LOGGER.warning(
                    "SpotNav charger %s: %s was not executed; trying again in %ss",
                    self.entry_id,
                    what,
                    int(STOP_RETRY_S),
                )
                self._arm_stop_retry()
            elif not_done.told == "nothing_left":
                _LOGGER.info(
                    "SpotNav charger %s: %s was not executed; the charger is not seen charging, so nothing is "
                    "left to stop",
                    self.entry_id,
                    what,
                )
            return False
        sent_at = self._stop_sent_at
        if sent_at is not None and sent_at != sent_before and not self._stop_rested:
            # A rest is not checked as a stop is: the charger may go on charging, on the surplus.
            self._arm_stop_check(sent_at, what)
        return True
