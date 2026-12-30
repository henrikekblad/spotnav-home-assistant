"""The charging controller's watch of its charger: each report of a watched entity (`_async_progress_state_changed`),
the charge clock, whether the stopped state is SpotNav's own, the car finishing by itself, the current told again to
a charger that forgot it, the phases a charge uses, and the readers told of every change (`_notify`)."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, UTC
from typing import Any, TYPE_CHECKING

from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import callback
from homeassistant.helpers.event import async_track_time_interval, async_track_state_change_event
from homeassistant.util import dt as dt_util

from ...vehicles.ocpp_identity import connector_sensor_entity_id, CURRENT_IMPORT_KEY, STATUS_CONNECTOR_KEY
from ..charger_connection import (
    CHARGING as CONNECTION_CHARGING,
    DISCONNECTED as CONNECTION_DISCONNECTED,
    FINISHED as CONNECTION_FINISHED,
)
from ..chargers.base import WRITE_RESEND, WRITE_SESSION_START
from ..target_stop import LAPSE_CHARGING
from ...core import events as core_events
from ...core.ownership import SOC_DROP_PCT
from ...planning.first_run import site_for_charger
from ...planning.phases import async_record_charge_phases
from ...runtime import site_controller_for
from .const import (
    FINISHED_AFTER_STOP_S,
    PHASE_SAMPLE_INTERVAL,
    PLAN_WATCH_INTERVAL,
    SAFETY_STOP_RESEND_S,
    STOP_SETTLE_S,
)
from .decide.stop import stop_settling
from .plan_record import _parse_datetime

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class Observation(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    @callback
    def _async_progress_state_changed(self, event: Any = None) -> None:
        """A watched fact reported: decide the diagnostic again, and tell readers if it moved.

        A charger that forgets its current limit on plug-in or reboot is told it again.

        While the car discharges through the charger (`hands_off`) nothing is decided from its reports: the report
        that ends the discharge is looked at afresh, as one after a control that could not be read.
        """
        if self._observe_hands_off():
            return
        self._tick_charge_clock()
        self._observe_start_answered()
        self._look_at_stop_exit()
        self._observe_charging_again()
        if self._start_retry_since is not None and self.charging:
            # The window's start took: nothing is sent again.
            self._cancel_start_retry()
        self._maybe_resend_current(event)
        self._maybe_write_after_start(event)
        self._observe_connection()
        self._observe_finished()
        self._observe_car_idle()
        self._top_off_tick()
        self._observe_own_stop()
        self._start_not_taken.observe(charging=self.charging, connected=self.adapter.vehicle_connected())
        # The hold's memory before the report: the core decides the report at once.
        before = self._hold_state
        report = self._core_report_begin()
        try:
            # Seen off with no Start of ours on its way, the charge is nobody's any more: the core decided it where the
            # feed began, and readers are told once the feed is over (`_owner_settled`).
            changed = self._observe_hold(before)
            self._observe_person_hold()
            if self._charge_progress.evaluate() or changed:
                self._notify()
        finally:
            self._core_report_end(report)

    def _observe_hands_off(self) -> bool:
        """Whether the car discharges through the charger (`hands_off`), logged once as it begins and as it ends. Its
        start tells readers (the charger's connection and control read otherwise now)."""
        hands_off = self.hands_off
        if hands_off == self._hands_off_seen:
            return hands_off
        self._hands_off_seen = hands_off
        if hands_off:
            _LOGGER.info(
                "SpotNav charger %s: the car discharges through the charger; SpotNav leaves the charger alone until "
                "the discharge ends",
                self.entry_id,
            )
            self._tick_charge_clock()
            self._notify()
        else:
            _LOGGER.info("SpotNav charger %s: the discharge ended; SpotNav controls the charger again", self.entry_id)
        return hands_off

    def _observe_charging_again(self) -> None:
        """A charger seen charging after it was seen not to: a stop sent before is no longer the one on its way, and
        a target's stop no longer describes the charger (one still reporting the charge while a stop of ours settles
        is that stop on its way)."""
        charging = self.charging
        if charging and self._seen_charging is not True and not self._stop_settling():
            self._end_target_stop(LAPSE_CHARGING)
        if charging and self._seen_charging is False:
            self._stop_settle_since = None
        if not charging:
            # Seen off: a stop of ours landed (or the charge ended anyway); nothing is left to look at again.
            self._cancel_stop_check(reset=True)
        self._seen_charging = charging

    def _set_own_stop(self, own: bool) -> None:
        """Whether the charger's stopped state is SpotNav's own (`_own_stop`), saved soon when it changes."""
        if self._own_stop != own:
            self._own_stop = own
            self._save_memory_soon()

    def note_person_stop(self) -> None:
        """A person stopped or paused the charger (the card, the app, a button) even where no stop was sent: what
        stops it now is theirs, never undone when the charger is handed back."""
        self._set_own_stop(False)
        self._start_not_taken.note_stop()

    def _observe_own_stop(self) -> None:
        """A charge or an "on" control seen while no stop of ours is on its way: something started the charger, so
        its stopped state is no longer SpotNav's own; a stop by anyone else after that is theirs. While a stop of
        ours settles, the charger still showing the charge is that stop not landed yet."""
        if not self._own_stop or self._stop_in_flight or self._stop_settling():
            return
        if self.charging or self._control_observation is True:
            self._set_own_stop(False)

    def _stop_settling(self) -> bool:
        """Whether a stop of ours went out less than `STOP_SETTLE_S` ago and nothing has started the charge since
        (a start of ours, the charger seen charging again): another stop now is the same off decision.

        A stop stamped after now (the system clock stepped back since it went out) is counted from now: its settle is
        neither skipped nor stretched by the step."""
        since, now = self._stop_settle_since, dt_util.utcnow()
        if since is not None and since > now:
            self._stop_settle_since = since = now
        return stop_settling(since, now, STOP_SETTLE_S)

    def _safety_stop_settling(self) -> bool:
        """Whether load balancing's last safety stop went out less than `SAFETY_STOP_RESEND_S` ago and is still the
        stop settling (nothing has started the charge since, and no other stop went out after it): another safety stop
        now is that one on its way, not sent again (`_regulated_stop`). A safety stop after a pause or any other stop
        of ours always goes out: the charger may have resumed between two of its reports.

        A stop stamped after now (the system clock stepped back since it went out) is counted from now."""
        since = self._safety_stop_since
        if since is None or since != self._stop_settle_since:
            return False
        now = dt_util.utcnow()
        if since > now:
            self._safety_stop_since = self._stop_settle_since = since = now
        return stop_settling(since, now, SAFETY_STOP_RESEND_S)

    def _charge_clock_running(self) -> bool:
        """Whether the charge clock runs: the charger charges or its control is on, or this cannot be
        told (an unreadable control, a charger with no status and a control that says nothing, such as a
        button pair). Lenient on purpose: the clock only bounds what an energy register may count."""
        if self._control_on or self._control_observation is None:
            return True
        return not self.adapter.status_readable() and self.adapter.enabled_state() is None

    def _tick_charge_clock(self) -> None:
        """Advance the charge clock: the seconds the charge control has been on (or the charger charging)
        since this controller started, observed at every report and every command."""
        now = dt_util.utcnow()
        since = self._charge_clock_since
        if since is not None and now > since:
            self._charge_clock_s += (now - since).total_seconds()
        self._charge_clock_since = now if self._charge_clock_running() else None

    def charging_seconds(self) -> float:
        """How long the charger has been, or may have been, charging since this controller started
        (`_charge_clock_running`).
        Only differences mean anything: what an energy register may have counted between two readings
        is bounded by the charging time between them (`planning/auto_controller.advance_register`)."""
        self._tick_charge_clock()
        return self._charge_clock_s

    def _observe_finished(self) -> None:
        """Whether the car finished the charge itself: the charger turning to `FINISHED` while the charger's stopped
        state is not SpotNav's own (`_own_stop`, kept across a restart; a stop on a slow cloud may land long after it was
        sent) and no stop of ours is on its way or just went out. Kept while it says so, also through a stop of ours
        sent later (a window's end: an Easee stays `completed`)."""
        connection = self.adapter.connection()[0]
        if connection in (CONNECTION_DISCONNECTED, CONNECTION_CHARGING) or self.charging:
            # Unplugged, or a charge seen: the plan's one try is spent on something else now. A charger that only
            # leaves its finished state for a moment after a try's start (an Easee's `awaiting_start`) keeps it.
            self._finished_tried = self._finished_tried_soc = None
        if connection != CONNECTION_FINISHED:
            self._finished_by_car = None
        elif self._finished_by_car is None:
            since = self._stop_settle_since
            ours = (
                self._stop_in_flight
                or self._own_stop
                or (since is not None and 0 <= (dt_util.utcnow() - since).total_seconds() < FINISHED_AFTER_STOP_S)
            )
            self._finished_by_car = not ours

    def _car_finished(self) -> bool:
        """The charger says the car finished and no stop of SpotNav's made it so (`_observe_finished`)."""
        if self.adapter.connection()[0] != CONNECTION_FINISHED:
            return False
        return self._finished_by_car if self._finished_by_car is not None else not self._own_stop

    def _finished_key(self) -> tuple[Any, ...] | None:
        """What makes a plan another one for a car that finished: its car, target, charge to the car's limit and
        departure. A plan made again for the same (new prices) is the same."""
        plan = self.plan
        if plan is None:
            return None
        departure = None
        if plan.departure:
            try:
                departure = _parse_datetime(plan.departure).astimezone(UTC)
            except ValueError:
                departure = plan.departure
        return (plan.vehicle_id, plan.target_soc_percent, plan.to_vehicle_limit, departure)

    def _finished_soc(self) -> float | None:
        plan = self.plan
        if plan is None or self._soc_reader is None:
            return None
        try:
            reading = self._soc_reader(plan.vehicle_id)
        except Exception:  # noqa: BLE001 - an unreadable car is a level not known
            _LOGGER.debug("SpotNav charger %s: the car's level could not be read", self.entry_id, exc_info=True)
            return None
        return None if reading is None else reading.soc_percent

    def _finished_repeat(self) -> bool:
        """Whether a window's start would only repeat one already tried while the car had finished by itself: the
        same plan (`_finished_key`; a raised target, another car or departure is a new one, tried once), and the car's
        level not `SOC_DROP_PCT` below the one at that try (its need did not grow). A car the charger says finished may
        have stopped at its own lower limit, or the charger's side may have ended it: one try per plan finds out."""
        if not self._car_finished() or self._finished_tried is None or self._finished_tried != self._finished_key():
            return False
        level, tried = self._finished_soc(), self._finished_tried_soc
        return not (level is not None and tried is not None and level <= tried - SOC_DROP_PCT)

    def _note_finished_try(self) -> None:
        """A window's start went out to a car that finished by itself (read before the start): the one try for this
        plan."""
        self._finished_tried = self._finished_key()
        self._finished_tried_soc = self._finished_soc()

    def _maybe_resend_current(self, event: Any) -> None:
        current = self.adapter.current
        needs_resend = getattr(current, "needs_resend", None)
        if needs_resend is None or event is None or not self.adapter.capabilities.set_current:
            return
        data = getattr(event, "data", None) or {}
        if data.get("entity_id") != self.adapter.status_entity_id:
            return
        old, new = data.get("old_state"), data.get("new_state")
        if needs_resend(old.state if old is not None else None, new.state if new is not None else None):
            self._async_spawn(self._async_resend_current(), "the current's resend after a blip")

    def _maybe_write_after_start(self, event: Any) -> None:
        """A current that found its number unavailable at the start is written once the number is
        there (OCPP's session limit exists only while a transaction runs).
        """
        if not self._start_write_pending or event is None:
            return
        data = getattr(event, "data", None) or {}
        if data.get("entity_id") not in self.adapter.current.retry_entity_ids():
            return
        new = data.get("new_state")
        if new is None or new.state == STATE_UNAVAILABLE:
            return
        self._start_write_pending = False
        self._async_spawn(self._async_write_after_start(), "the current's write after the start")

    async def _async_write_after_start(self) -> None:
        """Write the requested current now that the session exists; a refusal is not retried. Under the
        operation lock, so it never lands inside a stop, and no more than the site allows now
        (`_site_capped_amps`): the start that deferred it may be long past. Nothing once the controller shuts down:
        a queued write is not a hand-back."""
        async with self._lock:
            if self._shut_down:
                return
            amps = self._requested_current_a
            if amps is None or not self.adapter.capabilities.set_current:
                return
            await self._async_assign_current_outcome(amps, reason=WRITE_SESSION_START, capped=True)

    async def _async_resend_current(self) -> None:
        """Send the last requested current again, the limit having been cleared by the charger. Under the
        operation lock, so it never lands inside a stop. No more than the site allows now: the request may
        be far above what load balancing has the charger at (`_site_capped_amps`). Nothing once the controller shuts
        down: a queued write is not a hand-back."""
        async with self._lock:
            if self._shut_down:
                return
            amps = self._requested_current_a
            if amps is None:
                return
            await self._async_assign_current_outcome(amps, reason=WRITE_RESEND, capped=True)

    def _watched_control_entities(self) -> list[str]:
        """The charge control and whatever else reports the charging state, each once."""
        entity_ids = [self.charge_control]
        for entity_id in self.adapter.state_entity_ids():
            if entity_id not in entity_ids:
                entity_ids.append(entity_id)
        return entity_ids

    def _async_arm_progress_listener(self) -> None:
        """Watch the facts the vehicle-side observation depends on, for this controller's life.

        Passive: no writes, no service calls. A charger with no unique connector target still watches its
        charge control; missing connector facts are reported as `unknown`.
        """
        if self._progress_listener_cancel is not None:
            return
        entity_ids = self._watched_control_entities()
        target = self.ocpp_target
        if target is not None:
            entity_ids.append(
                connector_sensor_entity_id(self.hass, target, STATUS_CONNECTOR_KEY)
            )
            entity_ids.append(
                connector_sensor_entity_id(self.hass, target, CURRENT_IMPORT_KEY)
            )
        entity_ids.extend(
            entity_id
            for entity_id in (
                *self.adapter.current_entity_ids,
                *self.adapter.current.retry_entity_ids(),
                *((self.power_entity_id,) if self.power_entity_id else ()),
            )
            if entity_id not in entity_ids
        )
        self._progress_listener_cancel = async_track_state_change_event(
            self.hass, entity_ids, self._async_progress_state_changed
        )
        self._phase_timer_cancel = async_track_time_interval(
            self.hass, self._async_sample_phases, PHASE_SAMPLE_INTERVAL, cancel_on_shutdown=True
        )
        # A car at 0 A reports nothing new: the plan's charge is looked at regularly as well as at each report.
        self._plan_watch_cancel = async_track_time_interval(
            self.hass, self._look_at_plan_charge_timer, PLAN_WATCH_INTERVAL, cancel_on_shutdown=True
        )
        # One evaluation now, so the value is honest before anything reads it. A predicate that
        # already holds begins a new grace period, the only honest thing a restart can do.
        self._charge_progress.evaluate()
        # A charge that already runs is not "seen" later: only a start after this point is.
        self._hold.observe(self._control_observation)
        # A person's Stop kept across the restart, at a charger that says nothing now: the car's sensor stands in.
        self._watch_car_plug()
        # A charger that reports seldom: its per-session register gives away an unplug it never reported.
        self._arm_session_register()
        first = self.adapter.vehicle_connected()
        token = self._runner.begin(
            early=None
            if first is None
            else core_events.PlugIn(previous=None)
            if first
            else core_events.Unplug(previous=None)
        )
        self._last_connected = first
        if first:
            # Found connected at start: not a plug-in this controller saw.
            self._first_known_connected_at = dt_util.utcnow()
        if self._plugged is not None:
            # The first connection known since the restart: a car gone meanwhile ended its plug-in.
            try:
                self._tell_connection_observer(None, self._plugged)
            finally:
                self._runner.end(
                    token,
                    core_events.PlugIn(previous=None)
                    if self._plugged
                    else core_events.Unplug(previous=None),
                )
        else:
            self._runner.cancel(token)

    def charge_phase_currents(self) -> tuple[float | None, ...] | None:
        """The charger's measured current per phase: its own three current entities, else its site's
        measurement of it; `None` when neither tells the phases apart.
        """
        own = self.adapter.measured_phase_currents_a()
        if own is not None:
            return own
        site = site_for_charger(self.hass, self.entry_id)
        controller = None if site is None else site_controller_for(self.hass, site.entry_id)
        measured = None if controller is None else controller.charger_measured_current(self.entry_id)
        if measured is None:
            return None
        return tuple(
            value.value if value.problem is None else None for value in (measured.l1, measured.l2, measured.l3)
        )

    @callback
    def _async_sample_phases(self, _now: datetime | None = None) -> None:
        """One look at which phases carry the charge; a finished charge is taken into what is learned."""
        observed = self._phase_observer.sample(
            self.charging,
            self.charge_phase_currents(),
            # A charge forced to one phase, or one whose switch settles, says nothing about the car (`phases.py`).
            switched=self.switched_phases == 1 or self.phase_switch_settling,
        )
        if observed is not None:
            self._async_spawn(
                async_record_charge_phases(self.hass, self.entry_id, observed), "recording the charge's phases"
            )

    def _async_disarm_progress_listener(self) -> None:
        """Drop the observation's subscription, if one is held."""
        if self._progress_listener_cancel is not None:
            self._progress_listener_cancel()
            self._progress_listener_cancel = None
        if self._phase_timer_cancel is not None:
            self._phase_timer_cancel()
            self._phase_timer_cancel = None
        if self._plan_watch_cancel is not None:
            self._plan_watch_cancel()
            self._plan_watch_cancel = None
        self._disarm_session_register()

    def add_charge_state_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Be told when Home Assistant's state for the charge control changes.

        One subscription exists while at least one listener does, dropped with the last or at shutdown.
        """
        self._charge_state_listeners.add(listener)
        if self._charge_state_cancel is None:
            self._charge_state_cancel = async_track_state_change_event(
                self.hass, self._watched_control_entities(), self._on_charge_state_reported
            )
        cancelled = False

        def remove() -> None:
            nonlocal cancelled
            if cancelled:
                return
            cancelled = True
            self._charge_state_listeners.discard(listener)
            if not self._charge_state_listeners and self._charge_state_cancel is not None:
                cancel = self._charge_state_cancel
                self._charge_state_cancel = None
                cancel()

        return remove

    @callback
    def _on_charge_state_reported(self, _event: Any = None) -> None:
        """The charge control reported something: every listener is told once."""
        for listener in list(self._charge_state_listeners):
            listener()

    def _async_disarm_charge_state_listener(self) -> None:
        """Drop the charge-control subscription, if one is held, at shutdown."""
        cancel = self._charge_state_cancel
        self._charge_state_cancel = None
        self._charge_state_listeners.clear()
        if cancel is not None:
            cancel()

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _notify(self) -> None:
        """Tell every reader, deciding the vehicle-side observation once more first.

        Every path that changes this charger's state calls this, so the observation is evaluated once per
        observation point instead of by a polling loop.
        """
        self._tick_charge_clock()
        self._observe_start_answered()
        self._charge_progress.evaluate()
        self._owner_told = self._core_owner
        if (
            self._owner_origin is not None
            and not self.charging
            and self._control_observation is False
            and not self.start_pending
        ):
            # The charge ended by itself: its origin must not label the next one (the core decides it). A Start the
            # charger has not answered yet keeps its origin, or the charge it begins would look like nobody's.
            self._runner.feed(core_events.ChargerReportedOff(notified=True))
        self._save_memory_soon()
        # A copy: a listener may end its own watch (a task Home Assistant starts eagerly runs up to its first
        # wait inside this loop).
        for listener in list(self._listeners):
            listener()
