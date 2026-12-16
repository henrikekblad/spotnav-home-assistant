"""What holds the charger: the execution boundary's gate for every automatic decision (`_automatic`), a person's Stop
and the stops under it, and the hold of a charge that starts by itself outside a window (its stop, the claim of one
in a window, the stray charge's stop)."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from ..ownership_state import HoldState
from ...core import events as core_events
from ...core.ownership import automatic_allowed, CAUSE_PRICE_WAIT_RELEASE, SENT_START
from ..session_runner import CommandOutcome
from .const import AUTOMATIC_START, AUTOMATIC_STOP, STOP_ACK_S
from .results import AutomaticGate

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class Holds(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    def set_automatic_gate(self, gate: AutomaticGate | None) -> None:
        """Set (or clear) the execution boundary every automatic decision of this controller asks first."""
        self._automatic_gate = gate

    def _automatic_permitted(self, kind: str) -> bool:
        """Whether an automatic decision of this kind may act now, by the person intent the core keeps
        (`core.ownership.automatic_allowed`, as the execution boundary's gate reads its stored pause; a person's Stop
        an older release stored is the core's from the restart on)."""
        return automatic_allowed(self._runner.session, kind)

    def _held_off_by_person(self) -> bool:
        """Whether a person's Stop pauses Auto (the core's person intent): any charge the charger begins is stopped."""
        return self._runner.session.held_off_by_person

    @callback
    def note_person_hold(self) -> None:
        """Look now whether a charge runs that a person's Stop holds off (`_observe_person_hold`)."""
        self._observe_person_hold_timer()

    def _observe_person_hold(self) -> None:
        """The one gate of the stops under a person's Stop (`PersonHold.observe`, `person_hold.py`)."""
        self._person_hold.observe()

    def _cancel_person_hold_retry(self) -> None:
        self._person_hold.cancel_retry()

    def reset_person_hold(self) -> None:
        """A person's Start or Stop (`AutoExecutor`): they acted, so the stops under it start afresh, and the car's
        plug sensor stands in afresh only under a Stop (`end_car_plug_fallback`)."""
        self._reset_person_hold()
        # Under a Stop that still holds (a person's Stop again) this re-arms at once, from now: intended.
        self.end_car_plug_fallback()

    def _reset_person_hold(self) -> None:
        """A new plug-in session, the person acting, or no person's Stop any more: the stops start afresh
        (`PersonHold.reset`)."""
        self._person_hold.reset()

    @property
    def ignores_person_stop(self) -> bool:
        """Under a person's Stop the charger kept charging, or began again, after `PERSON_HOLD_MAX_STOPS` stops
        within `PERSON_HOLD_WINDOW_S`: SpotNav sends no more, and the status says so."""
        return self._c7.gave_up and self._held_off_by_person()

    def _hold_stop_overdue(self) -> bool:
        """The fact `hold_stop_overdue` (`PersonHold.hold_stop_overdue`)."""
        return self._person_hold.hold_stop_overdue()

    @asynccontextmanager
    async def _automatic(self, kind: str) -> AsyncIterator[bool]:
        """One automatic decision (a timer's, a report's, the regulator's): the boundary's lock first, then
        this controller's, and whether it may act, decided at the moment it acts. A pause stored meanwhile
        is seen, and nothing a person does can land between the answer and the command.
        """
        gate = self._automatic_gate
        if gate is None:
            async with self._lock:
                yield True
            return
        async with gate.automatic_turn(kind) as allowed:
            async with self._lock:
                if not allowed:
                    _LOGGER.debug("SpotNav charger %s: an automatic %s is held back by a pause", self.entry_id, kind)
                yield allowed

    def _hold_blocked(self) -> bool:
        """Whether something else owns the charger (a pause, solar execution): nothing is held then."""
        return self._hold_guard is not None and self._hold_guard()

    def _observe_hold(self, state: HoldState) -> bool:
        """Decide, once per report, whether a charge that started by itself outside a window is
        stopped (`window_hold.py`). `state` is the hold's memory before the report. Returns whether what the status
        says moved.
        """
        connected = self.adapter.vehicle_connected()
        before = (state.held, state.overridden, self._last_connected)
        self._last_connected = connected
        # What the control said, which the next report reads as the one before it (`was_on`).
        self._hold.observe(self._control_observation)
        # The core decided the report where its feed began (`_core_report_verdict`): the hold's stop, the claim of a
        # charge the charger began in a window, or the stop of the plan's charge outside every window. Each task decides
        # again under the locks (`_recheck`). No verdict (it could not decide): nothing is sent.
        verdict = self._core_report_verdict or frozenset()
        if ("stop", "hold") in verdict:
            self._async_spawn(self._async_hold_stop(), "the hold's stop")
        elif ("start", "claim") in verdict:
            self._async_spawn(self._async_claim_window_charge(), "the claim of a window's charge")
        elif ("stop", "stray") in verdict:
            self._async_spawn(self._async_stray_stop(), "the stray charge's stop")
        state = self._hold_state
        return ("stop", "hold") in verdict or before != (state.held, state.overridden, connected)

    async def _async_claim_window_charge(self) -> None:
        """The claim of a window charge a report decided, decided again under the boundary's lock (`_recheck`)."""
        async with self._automatic(AUTOMATIC_START) as allowed:
            # Refused by the boundary (a plan superseded by a wait): nothing is claimed, and the core hears the claim did
            # not go out.
            await self._recheck(
                core_events.RECHECK_CLAIM, self._claim_locked if allowed else self._claim_refused, refused=not allowed
            )

    async def _claim_refused(self) -> bool:
        """The claim the execution boundary's gate refused: nothing is claimed."""
        _LOGGER.info(
            "SpotNav charger %s: a charge began by itself in a planned window; the plan is superseded, it is not claimed",
            self.entry_id,
        )
        return False

    async def _claim_locked(self) -> bool:
        """The claim itself: the charge running is the plan's, on the charger's full phases."""
        await self._restore_three_phases_locked()
        # The claim's owner (the plan's), until its result is fed at the feed's end.
        self._command_unfed = SENT_START
        _LOGGER.info("SpotNav charger %s: a charge began by itself in a planned window; it is the plan's", self.entry_id)
        await self._async_save_quietly()
        self._notify()
        return True

    async def _async_hold_stop(self) -> None:
        """The one stop of a charge that started by itself outside a window: the ordinary stop,
        decided again under the lock, since a window may have opened meanwhile.
        """
        async with self._automatic(AUTOMATIC_STOP):
            stopped = await self._recheck(
                core_events.RECHECK_HOLD, lambda: self._automatic_stop_locked("the hold's stop")
            )
            if stopped and self.plan is None and not self._runner.session.guest_met:
                # No plan, no guest delivered: the hold was for Auto's wait for prices (`release_price_wait_hold`).
                self._price_wait_held = True

    async def _async_stray_stop(self) -> None:
        """The ordinary stop of a plan charge that runs outside every window, decided again under the
        lock: a plan may have been installed, or the charge ended, meanwhile.
        """
        async with self._automatic(AUTOMATIC_STOP):
            await self._recheck(core_events.RECHECK_STRAY, lambda: self._automatic_stop_locked("the stray charge's stop"))

    def set_hold_guard(self, guard: Callable[[], bool] | None) -> None:
        """Set (or clear with `None`) the guard that says something else owns the charger (Auto
        paused by the person, solar or hybrid execution running it). A setter for the reason
        `set_end_window_guard` is one: the answer comes from objects built after this controller.
        """
        self._hold_guard = guard
        # A new guard: its sun's part is told again (`set_solar_hold_probe`), or the core's facts read it whole.
        self._solar_hold_probe = None

    def set_price_wait_probe(self, probe: Callable[[], bool] | None) -> None:
        """Set (or clear) the probe that says Auto waits for prices still to be published and has no plan yet. A
        charge the charger begins by itself then is held as one outside a plan's windows is (once per plug-in; a start
        after it is a person's override), and so is one already running when the wait begins
        (`look_at_price_wait`)."""
        self._price_wait_probe = probe

    def look_at_price_wait(self) -> None:
        """Auto has begun to wait for prices with no plan: a charge the charger began by itself before the wait
        was known (at plug-in, before Auto's first answer for the car) is held now, as the hold's own stop, decided
        again under the locks (`_recheck`). Spawned, never awaited: the caller may hold the execution boundary's lock,
        which the stop's gate takes."""
        if self._shut_down or self.plan is not None or not self.charging or self._hold_state.owned or self.resting:
            # At rest in its own solar mode there is nothing to hold: what it charges is the surplus.
            return
        self._async_spawn(self._async_hold_stop(), "the hold's stop for a price wait")

    def release_price_wait_hold(self) -> None:
        """Auto's wait for prices ended with no plan (prices unavailable, settings incomplete, any answer with no
        window): a charge the hold stopped for that wait is started again, through the ordinary start, so the car is
        charged rather than left waiting for a plan that is not coming. Only that hold: a plan's hold, a delivered guest
        car, a person's Stop and a charge started again after the hold keep their rules (the automatic gate and the
        session decide again under the locks). Spawned, never awaited, as `look_at_price_wait`."""
        if self._shut_down or not self._price_wait_held or self.plan is not None:
            return
        self._async_spawn(self._async_release_price_wait_hold(), "the release of the price wait's hold")

    def _price_wait_release_due(self) -> bool:
        session = self._runner.session
        return (
            self._price_wait_held
            and self.plan is None
            and session.held
            and not session.overridden
            and not session.guest_met
            and not self.charging
            and not self.start_pending
            and self.adapter.vehicle_connected() is not False
        )

    async def _async_release_price_wait_hold(self) -> None:
        async with self._automatic(AUTOMATIC_START) as allowed:
            if not self._price_wait_release_due():
                if not self._runner.session.held:
                    # A new plug-in, or the hold ended otherwise: nothing of it is left to release.
                    self._price_wait_held = False
                return
            if not allowed:
                # A pause holds Auto (a person's Stop, say): their rules decide; the hold stays to release later.
                return
            self._price_wait_held = False
            _LOGGER.info(
                "SpotNav charger %s: Auto's wait for prices ended with no plan; the charge it held is started",
                self.entry_id,
            )
            event = core_events.DirectStart(cause=CAUSE_PRICE_WAIT_RELEASE)
            token = self._runner.begin(early=event)
            outcome = CommandOutcome(False)
            try:
                executed = await self._start_locked(None, cause=CAUSE_PRICE_WAIT_RELEASE)
                outcome = self._core_start_outcome(executed)
            finally:
                self._runner.end(token, event, outcome=outcome)

    @property
    def hold_until(self) -> datetime | None:
        """While a charge is held back for a window still ahead, that window's start: the plan has
        one ahead, nothing else owns the charger, SpotNav has not started a charge, it is not
        charging and a vehicle is there (reported
        plugged in, or the hold itself stopped a charge it started). Else `None`.
        """
        start = self._next_window_start()
        if (
            start is None
            or self._hold_blocked()
            or self._hold_state.owned
            or self.charging
            or self._hold_state.overridden
        ):
            return None
        if self._hold_state.held or self.adapter.vehicle_connected() is True:
            return start
        return None

    def self_started_charge(self) -> bool:
        """Whether a charge runs that the charger began by itself (at plug-in, say): nobody here started
        it, it is no plan window's, no Start is on its way, and it is not a person's (one started again
        after a hold). A person's Stop pauses Auto, and nothing automatic decides a charge then. A pure read: a stop of
        ours the charger answered is forgotten by `forget_answered_stop`, where solar execution looks at the charger."""
        if not self.charging:
            return False
        stop_sent_at = self._stop_sent_at
        if stop_sent_at is not None and (dt_util.utcnow() - stop_sent_at).total_seconds() < STOP_ACK_S:
            # A stop of ours the charger has not answered yet.
            return False
        return (
            self._owner_origin is None
            and not self._is_plan_charge
            and not self.start_pending
            # A start of ours still on its way: the charger may report charging before its command returns, and the
            # start's owner is the session's only once its result is fed.
            and not self._start_in_flight
            and not self._hold_state.overridden
            # A charge left on after the car ended a charge to its own limit: what it draws is the car's own
            # (preconditioning, balancing), never a charge for the sun to take or stop (`left_on.py`).
            and not self.left_on
            # Nor what a charger at rest in its own solar mode charges: the surplus, by its own regulation.
            and not self.resting
        )

    def forget_answered_stop(self) -> None:
        """Solar execution looks at the charger for a charge it began by itself (`SolarExecutor._take_over`): a stop of
        ours the charger answered (it does not charge) is no longer on its way, so a charge seen after it is the
        charger's own (`self_started_charge`) and no stop of ours is recent (`_core_stop_recent`). Elsewhere the stop
        is kept for `STOP_ACK_S`."""
        if not self.charging:
            self._stop_sent_at = None

    @property
    def hold_overridden(self) -> bool:
        """Whether a person started the charge again after the hold, and it is allowed to go on."""
        return self._hold_state.overridden and self.charging

    def _observe_person_hold_timer(self) -> None:
        """`_observe_person_hold` outside a report (its retry, a restore, a stop's retry), fed as a timer
        (`PersonHold.observe_timer`)."""
        self._person_hold.observe_timer()
