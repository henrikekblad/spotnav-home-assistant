"""The person hold for one charging controller: a charge the charger begins by itself while a person's Stop pauses
Auto is stopped (C7, the core's `hold_stop_*`).

`PersonHold.observe` is the one gate of these stops, fed by a report (`ChargingController._observe_person_hold`) or
as a timer (`PersonHold.observe_timer`: its retry, a restore, a stop's retry); `PersonHold.reset` starts them afresh.
It keeps no state of its own: the retry's timer, whether a stop's task runs and when the last one ended are kept on the
controller it belongs to, which reads the fact `hold_stop_overdue` and cancels the retry at its shutdown.

A charger that has learnt to rest stays in its own solar mode under a person's Stop, and the core has nothing to stop
there (C7 reads the control as off). A boost of the charger's own that begins there is this gate's too, by a rule of
its own (`decide.stop.ends_boost_under_stop`): ended once for the plug-in, when it is first seen (`_observe_boost`).
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from ...core import events as core_events
from ...core.ownership import PERSON_HOLD_MAX_STOPS, PERSON_HOLD_STOP_GAP_S, PERSON_HOLD_WINDOW_S
from ..session_runner import CommandOutcome
from .const import AUTOMATIC_STOP, BOOST_STOP_SETTLE_S
from .decide import stop as decide

if TYPE_CHECKING:
    from .core import ChargingController

#: The controller's own logger, as its lines have always been told.
_LOGGER = logging.getLogger(__package__)


class PersonHold:
    """The stops under a person's Stop for one charging controller (`controller`), whose state it reads and writes."""

    def __init__(self, controller: ChargingController) -> None:
        self._controller = controller
        # The plug-in (`_session_generation`) whose log already said that a boost is being ended: a try that did not
        # go out comes back with the automatic stop's retry, and each later try of the same plug-in is logged at debug.
        self._boost_end_said_for: int | None = None

    def observe(self) -> None:
        """While a person's Stop pauses Auto, a charge the charger begins by itself (a free-charging OCPP
        charger, an Easee without authorization, at plug-in or at any time) is stopped at once, whatever the
        plan's windows say. Never a Start on its way: the person's own Start replaces their Stop, decided
        again under the boundary's lock.

        At most one stop per `PERSON_HOLD_STOP_GAP_S` (a charger whose status lags says `on` at every report
        after a stop it took), and at most `PERSON_HOLD_MAX_STOPS` in any `PERSON_HOLD_WINDOW_S`, whether the
        charger took them or not (one that takes each stop and begins again is cycled no more than that): then
        no more, and the status says the charger does not take SpotNav's stop until the person acts or the car
        is unplugged. The one gate for these stops, the stop's own retry included (`_async_retry_stop`)."""
        if not self._controller._held_off_by_person():
            self.reset()
            return
        self._observe_boost()
        # The core decided C7 for the report or the timer being fed (`_core_hold_verdict`): the give-up, a stop, or a
        # look again after the gap. No verdict (it could not decide): nothing is sent, the next report decides again.
        verdict = self._controller._core_hold_verdict
        if verdict is None:
            return
        if ("notify", "charger_ignores_stop") in verdict:
            _LOGGER.warning(
                "SpotNav charger %s: the charger began charging again after %s stops within %s minutes under a "
                "person's Stop; no more are sent until the person acts or the car is unplugged",
                self._controller.entry_id,
                PERSON_HOLD_MAX_STOPS,
                int(PERSON_HOLD_WINDOW_S / 60),
            )
            self._controller._notify()
            return
        if ("stop", "person_hold") in verdict:
            self._spawn_stop()
            return
        tried_at = self._controller._c7.tried_at
        if (
            tried_at is None
            or self._controller._c7.stop_pending
            or self._controller._c7.gave_up
            or self._controller._control_observation is not True
            or self._controller.start_pending
        ):
            return
        wait_s = PERSON_HOLD_STOP_GAP_S - (dt_util.utcnow() - tried_at).total_seconds()
        if wait_s > 0 and self._controller._person_hold_retry_cancel is None:
            # Looked at again when the gap is over, even if the charger reports nothing new by then.
            self._controller._person_hold_retry_cancel = async_call_later(
                self._controller.hass, wait_s, self._retry_callback
            )

    @callback
    def _retry_callback(self, _now: datetime) -> None:
        self._controller._person_hold_retry_cancel = None
        self.observe_timer()

    def cancel_retry(self) -> None:
        cancel = self._controller._person_hold_retry_cancel
        self._controller._person_hold_retry_cancel = None
        if cancel is not None:
            cancel()

    def reset(self) -> None:
        """A new plug-in session, the person acting, or no person's Stop any more: the stops start afresh."""
        gave_up = self._controller._c7.gave_up
        self.cancel_retry()
        if gave_up:
            self._controller._notify()

    def _spawn_stop(self) -> None:
        self._controller._person_hold_task_running = True
        self._controller._async_spawn(self._async_stop(), "the stop under a person's Stop")

    async def _async_stop(self) -> None:
        """The stop under a person's Stop a report or a timer decided, decided again under the boundary's lock
        (`_recheck`): a person's Start may have replaced their Stop meanwhile."""
        try:
            async with self._controller._automatic(AUTOMATIC_STOP):
                await self._controller._recheck(core_events.RECHECK_PERSON_HOLD, self._stop_locked)
        finally:
            self._controller._person_hold_task_running = False
            self._controller._person_hold_task_ended_at = dt_util.utcnow()
            if (
                self._controller._c7.stop_pending
                and not self._controller._shut_down
                and self._controller._person_hold_retry_cancel is None
            ):
                # The core still awaits this stop (its re-check could not be fed): looked at again once it is
                # overdue, so the stops under the person's Stop go on even if the charger reports nothing new.
                self._controller._person_hold_retry_cancel = async_call_later(
                    self._controller.hass, PERSON_HOLD_STOP_GAP_S + 1, self._retry_callback
                )

    def _boost_begun(self) -> bool:
        """Whether a boost of the charger's own runs at rest under the person's Stop and is to be ended now
        (`decide.stop.ends_boost_under_stop`). Where it would be but the charger's integration has no service for it,
        the log says so once (`_tell_missing_boost_stop`)."""
        controller = self._controller
        resting = controller.in_rest_mode
        boosting = resting and controller.boosts_on_own_solar
        ended_at = controller._boost_stop_at
        if boosting and not controller._boost_ended_under_stop:
            controller._tell_missing_boost_stop()
        return decide.ends_boost_under_stop(
            held_off_by_person=controller._held_off_by_person(),
            start_pending=controller.start_pending,
            ended_this_plug_in=controller._boost_ended_under_stop,
            resting=resting,
            boosting=boosting,
            can_end=controller.adapter.ends_boost,
            since_last_s=None if ended_at is None else (dt_util.utcnow() - ended_at).total_seconds(),
            settle_s=BOOST_STOP_SETTLE_S,
        )

    def _observe_boost(self) -> None:
        """Under a person's Stop, at each look of this gate: a boost of the charger's own that began at rest in its
        own solar mode is ended, in a task of its own (`_async_end_boost`), one at a time."""
        controller = self._controller
        if controller._boost_end_task_running or controller._shut_down or not self._boost_begun():
            return
        controller._boost_end_task_running = True
        controller._async_spawn(self._async_end_boost(), "the end of a boost under a person's Stop")

    async def _async_end_boost(self) -> None:
        """The one ending of a boost that began under a person's Stop, decided again under the boundary's lock and the
        operation lock: a person's Start may have replaced their Stop meanwhile, or the boost have ended. The ordinary
        automatic stop, which on a charger at rest with a boost running calls the service that ends the boost and
        leaves the mode (`_stop_locked`), fed to the core as a stop outside any plan: the charger rests before it and
        after it. Only an ending that went out is the plug-in's one (`_boost_ended_under_stop`): one that was not
        executed is tried again as any automatic stop is (`_automatic_stop_locked`, whose retry comes back through
        this gate)."""
        controller = self._controller
        try:
            async with controller._automatic(AUTOMATIC_STOP):
                if controller._shut_down or not self._boost_begun():
                    return
                said = self._boost_end_said_for == controller._session_generation
                (_LOGGER.debug if said else _LOGGER.info)(
                    "SpotNav charger %s: the charger's own boost began while a person's Stop pauses Auto; ending it, "
                    "once for this plug-in",
                    controller.entry_id,
                )
                self._boost_end_said_for = controller._session_generation
                ended_before = controller._boost_stop_at
                token = controller._runner.begin()
                outcome = CommandOutcome(False)
                try:
                    outcome = controller._core_stop_outcome(
                        await controller._automatic_stop_locked("the end of a boost under a person's Stop")
                    )
                finally:
                    controller._runner.end(token, core_events.DirectStop(clear_schedule=False), outcome=outcome)
                if controller._boost_stop_at != ended_before:
                    controller._boost_ended_under_stop = True
        finally:
            controller._boost_end_task_running = False

    def hold_stop_overdue(self) -> bool:
        """The fact `hold_stop_overdue`: a stop under a person's Stop is still awaited, but no task of it runs and
        the last ended at least `PERSON_HOLD_STOP_GAP_S` ago (its decision never came back)."""
        ended = self._controller._person_hold_task_ended_at
        return (
            self._controller._c7.stop_pending
            and not self._controller._person_hold_task_running
            and ended is not None
            and (dt_util.utcnow() - ended).total_seconds() >= PERSON_HOLD_STOP_GAP_S
        )

    async def _stop_locked(self) -> bool:
        """One stop of a charge a person's Stop holds off, counted (`observe`). Runs with the operation lock held."""
        _LOGGER.info(
            "SpotNav charger %s: a charge began while a person's Stop pauses Auto; stopping it",
            self._controller.entry_id,
        )
        # Every attempt counts, taken or not, but one that sent nothing (a stop of ours still settles): the core counts
        # it from the stop's result.
        return await self._controller._automatic_stop_locked("the stop under a person's Stop")

    def observe_timer(self) -> None:
        """`observe` outside a report (its retry, a restore, a stop's retry), fed as a timer."""
        token = self._controller._runner.begin()
        facts = self._controller._core_facts(
            lambda: {
                # A charger at rest in its own solar mode has nothing for a person's Stop to stop.
                "control_on": self._controller._control_observation is True and not self._controller.in_rest_mode,
                "start_pending": self._controller.start_pending,
                "hold_stop_overdue": self.hold_stop_overdue(),
            },
            core_events.Timer.kind,
            token=token,
        )
        if facts is not None:
            self._controller._core_hold_verdict = self._controller._runner.verdict(core_events.Timer(**facts), token)
        try:
            self.observe()
        finally:
            self._controller._core_hold_verdict = None
            self._controller._core_end_event(token, facts, lambda: core_events.Timer(**facts))
