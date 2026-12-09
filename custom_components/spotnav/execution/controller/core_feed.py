"""The charge-ownership core's runner as the controller feeds it (`session_runner.py`): the facts of each event, read
without raising into the real path, the verdicts, the outcomes of the commands, a background task's recheck and a
report's own decision."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ...core import events as core_events
from ...core.ownership import NO_CAR_FACTS
from ..session_runner import CommandOutcome, SessionRunner, FeedToken
from .const import STOP_ACK_S
from .records import _report_kind

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object


class CoreFeed(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    # ------------------------------------------------------------------ the charge-ownership core's runner

    @property
    def session_runner(self) -> SessionRunner:
        """The charge-ownership core's runner (`session_runner.py`): diagnostics read it, the execution boundary feeds
        it."""
        return self._runner

    def _core_stop_recent(self) -> bool:
        """A stop of ours sent less than `STOP_ACK_S` ago that is not forgotten as answered (`forget_answered_stop`)."""
        sent_at = self._stop_sent_at
        return sent_at is not None and (dt_util.utcnow() - sent_at).total_seconds() < STOP_ACK_S

    def _core_handed_off(self) -> bool:
        return self._end_window_guard is not None and bool(self._end_window_guard())

    def _core_hold_facts(self) -> dict[str, bool]:
        """What else may own the charger, split as the core decides it: the sun's phase, and whether the plan is
        Auto's (a pause holds the hold only for an Auto plan). With no probe for the sun's part the guard is read
        whole, as the sun's."""
        guard = self._hold_guard
        if guard is None:
            return {"solar_holds": False, "plan_auto_owned": False}
        probe = self._solar_hold_probe
        if probe is None:
            return {"solar_holds": bool(guard()), "plan_auto_owned": False}
        plan = self.plan
        return {"solar_holds": bool(probe()), "plan_auto_owned": plan is not None and plan.auto_owned}

    def _price_waits(self) -> bool:
        """Whether Auto waits for prices still to be published, with no plan installed (`set_price_wait_probe`)."""
        probe = self._price_wait_probe
        return probe is not None and bool(probe())

    def _core_windows(self) -> tuple[datetime | None, bool]:
        """The start of the plan's window open now (`None`: none), and whether one is ahead outside every window."""
        plan = self.plan
        if plan is None:
            # Auto waits for prices still to be published: its windows are ahead, only not known yet.
            return None, self._price_waits()
        try:
            windows = plan.windows
        except ValueError:
            return None, False
        now = dt_util.utcnow()
        open_start = next((start for start, end in windows if start <= now < end), None)
        return open_start, self._next_window_start() is not None

    def _core_start_facts(self) -> dict[str, Any]:
        open_start, _ahead = self._core_windows()
        return {
            "open_window_start": open_start,
            "control_on": self._plan_start_in_effect,
            "connected": self.adapter.vehicle_connected(),
            # A charger that says the car finished, with no stop of SpotNav's behind it: the car ended the charge.
            "finished": self._finished_repeat(),
            "start_pending": self.start_pending,
            **self._core_hold_facts(),
        }

    def _core_take_car_facts(self) -> dict[str, Any]:
        """The car facts the car-ended rule last read (`_car_ended_holds_window`), once, as an event's facts."""
        facts = self._core_car_facts
        self._core_car_facts = NO_CAR_FACTS
        return facts.facts()

    def _core_facts(
        self, read: Callable[[], dict[str, Any]], kind: str, *, token: FeedToken | None = None
    ) -> dict[str, Any] | None:
        """Facts for an event of `kind`, read without ever raising into the real path (`None`: they could not be
        read, the event is not fed, and nothing automatic is sent for it: a failure, `SessionRunner.failed`)."""
        try:
            return read()
        except Exception as err:  # noqa: BLE001 - a failure, told: the event is not fed
            self._runner.failed("facts", kind, err, token=token)
            return None

    def _core_end_event(
        self,
        token: FeedToken,
        facts: dict[str, Any] | None,
        build: Callable[[], core_events.Event],
        *,
        outcome: CommandOutcome | None = None,
    ) -> None:
        if facts is None:
            self._runner.cancel(token)
            return
        try:
            event = build()
        except Exception as err:  # noqa: BLE001 - a failure, told: the event is not fed
            self._runner.failed("event", None, err, token=token)
            self._runner.cancel(token)
            return
        self._runner.end(token, event, outcome=outcome)

    def _core_stop_outcome(self, executed: bool) -> CommandOutcome:
        """What became of a stop: it went out (or the charger was known stopped), or not; one that sent nothing
        because the charge control said nothing is `unobserved`, one a stop of ours still on its way answered
        for is `settled`, and one carried out as a rest in the charger's own solar mode is `rested`."""
        return CommandOutcome(
            executed,
            unobserved=executed and self._core_unobserved,
            settled=executed and self._stop_settled,
            rested=executed and self._stop_rested,
        )

    def _core_start_outcome(self, executed: bool) -> CommandOutcome:
        return CommandOutcome(executed, balancing_held=not executed and self._start_held_back)

    async def _recheck(self, what: str, act: Callable[[], Awaitable[bool]], *, refused: bool = False) -> bool:
        """A background task's decision taken again under the boundary's lock and the operation lock: the core
        decides on its session now (`core_events.Recheck`), and its verdict sends the command (`act`), or nothing.
        What the command did comes back to the core as its `CommandResult`. Returns whether it went out.
        A refused command (`refused`) is a plain not-sent outcome: no balancing hold is read into it."""
        token = self._runner.begin()
        facts = self._core_facts(
            lambda: self._recheck_facts(what), core_events.Recheck.kind, token=token
        )
        command = "start" if what == core_events.RECHECK_CLAIM else "stop"
        outcome: CommandOutcome | None = None
        try:
            verdict = None if facts is None else self._runner.verdict(core_events.Recheck(what=what, **facts), token)
            if verdict is None or (command, what) not in verdict:
                return False
            outcome = CommandOutcome(False)
            executed = await act()
            if refused:
                outcome = CommandOutcome(False)
            else:
                outcome = self._core_start_outcome(executed) if command == "start" else self._core_stop_outcome(executed)
            return executed
        finally:
            self._core_end_event(token, facts, lambda: core_events.Recheck(what=what, **facts), outcome=outcome)

    def _recheck_facts(self, what: str) -> dict[str, Any]:
        """The facts a background task's rule reads, read again under the lock (`core_events.Recheck`).

        The car-ended rule's facts are read only for the claim, the one decision that reads them: reading them may read
        the car's state of charge, which moves and saves its anchor."""
        open_start, ahead = self._core_windows()
        self._core_car_facts = NO_CAR_FACTS
        if what == core_events.RECHECK_CLAIM:
            self._car_ended_holds_window()
        car_facts = self._core_take_car_facts()
        commanded = what in (core_events.RECHECK_HOLD, core_events.RECHECK_PERSON_HOLD)
        if what == core_events.RECHECK_LEFT_ON:
            # The stop of a charge left on whose car left: anything the stop may still have to do (a control not known
            # off; one that cannot say, such as Easee's pause and resume once the car has gone).
            control_on = self._stop_needed
        else:
            control_on = self._control_on if commanded else self._control_observation is True
            if commanded and self.in_rest_mode:
                # The hold's and a person's Stop's stops find nothing to stop on a charger at rest in its own mode.
                control_on = False
        return {
            "control_on": control_on,
            "window_ahead_outside": ahead,
            "window_open": self.plan_window_active_now,
            "in_window": open_start is not None,
            "plan_present": self.plan is not None,
            "open_window_start": open_start,
            **car_facts,
            "handed_off": self._core_handed_off(),
            "top_off": self.top_off_until is not None,
            "start_pending": self.start_pending,
            "owned": self._hold_state.owned,
            **self._core_hold_facts(),
        }

    async def _core_direct_stop(self, stop: Any, clear_schedule: bool) -> None:
        token = self._runner.begin()
        outcome = CommandOutcome(False)
        try:
            await stop
            outcome = self._core_stop_outcome(True)
        finally:
            self._runner.end(
                token, core_events.DirectStop(clear_schedule=clear_schedule), outcome=outcome
            )

    def _core_report_begin(self) -> tuple[FeedToken, core_events.Event | None]:
        """Before a report's decisions: the event as the report found it, decided at once (`_core_report_verdict`)."""
        token = self._runner.begin()
        event: core_events.Event | None = None
        observed = self._control_observation
        try:
            connected = self.adapter.vehicle_connected()
            if observed is False:
                event = core_events.ChargerReportedOff(
                    start_pending=self.start_pending, connected=connected
                )
            elif observed is True:
                open_start, ahead = self._core_windows()
                self._core_car_facts = NO_CAR_FACTS
                self._car_ended_holds_window()
                event = core_events.ChargerReportedOn(
                    charging=self.charging,
                    was_on=self._hold.was_on,
                    connected=connected,
                    window_ahead_outside=ahead,
                    window_open=self.plan_window_active_now,
                    in_window=open_start is not None,
                    plan_present=self.plan is not None,
                    open_window_start=open_start,
                    handed_off=self._core_handed_off(),
                    start_pending=self.start_pending,
                    stop_recent=self._core_stop_recent(),
                    owned=self._hold_state.owned,
                    hold_stop_overdue=self._hold_stop_overdue(),
                    rest_mode=self.in_rest_mode,
                    **self._core_hold_facts(),
                    **self._core_car_facts.facts(),
                )
            elif connected is False:
                # A control that cannot be read says nothing of the charge; the report's "no car" still ends the hold.
                event = core_events.ChargerReportedUnreadable(connected=False)
        except Exception as err:  # noqa: BLE001 - nothing is sent for it: a failure, told
            self._runner.failed("report_facts", _report_kind(observed), err, token=token)
            event = None
        if event is not None:
            self._core_report_verdict = self._core_hold_verdict = self._runner.verdict(event, token)
        return token, event

    def _core_report_end(self, report: tuple[FeedToken, core_events.Event | None]) -> None:
        token, event = report
        self._core_report_verdict = self._core_hold_verdict = None
        if event is None:
            self._runner.cancel(token)
            return
        self._runner.end(token, event)
