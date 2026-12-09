"""The car's connection: a plug-in or an unplug the charger states (`_observe_connection`), the car's plug sensor
standing in for a charger that cannot tell under a person's Stop, an unplug a charger that reports seldom never
reported (`_tell_missed_unplug`), and who is told of each."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import Any, TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later, async_track_state_change_event
from homeassistant.util import dt as dt_util

from ..car_plug_fallback import SOURCE_CAR_PLUG
from ..charger_entities import session_register_at_plug_in
from ..target_stop import LAPSE_UNPLUGGED
from ...core import events as core_events
from ...core.ownership import REASON_LEFT_ON
from .const import AUTOMATIC_STOP, CAR_PLUG_REFRESH_TICKS, CONNECTION_PLUGGED_IN, CONNECTION_UNPLUGGED
from .decide import missed_unplug

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class Connection(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    def _observe_connection(self) -> None:
        """Notice a plug-in or an unplug: a change between two connection states the charger reported.

        A plug-in is remembered (`plugged_in_at`) and handed to the connection handler, which replans; a
        plug-in inside an open window of the installed plan starts that window now unless the handler
        takes care of it (`async_start_on_plug_in`).
        """
        own = self._watch_car_plug()
        connected = self.adapter.vehicle_connected()
        # The car's own plug sensor said it, in place of a charger that could not (`car_plug_fallback.py`).
        source = SOURCE_CAR_PLUG if connected is not None and own is None and self._car_plug.armed else None
        if connected is None:
            if self._plugged is True:
                # Nobody watches the connection now (a charger offline, a cloud outage): a car may leave and
                # another arrive unseen. The plug-in stays known for everything else, but not as one watched
                # throughout (`plugged_in_since`), and a car connected after it counts as one found connected
                # (`plugged_in_for_count`), as after a restart.
                self._plug_in_seen = False
                self._first_known_connected_at = None
                self._connection_gap = True
            return
        previous = self._plugged
        by_car = self._plugged_by_car
        if own is not None:
            # The charger's own word: the last connection is no longer the car's sensor's from here on.
            self._plugged_by_car = False
        if self._connection_gap:
            self._connection_gap = False
            if connected and previous is True:
                self._first_known_connected_at = dt_util.utcnow()
                if self.left_on:
                    # The car the charge was left on for may have left during the gap, and this one come unseen: the
                    # charger is stopped once, as at the unplug (`_async_left_on_stop`).
                    self._async_spawn(self._async_left_on_stop(), "the stop of the charge left on, after a gap")
        if previous == connected:
            return
        if source is None and by_car:
            # The charger speaks again after the car's sensor stood in for it: what it says is the first connection
            # it states, as after a restart, not a change of its own (a person's Start may have turned on a connector
            # whose car was plugged in again before the car's sensor said so: that Start is not this plug-in's end).
            previous = None
        # Read before the feed begins: the core decides the plug-in or the unplug there.
        had_car_ended = self._car_ended.at is not None
        if source is not None:
            self._car_plug.note(connected)
            self._plugged_by_car = True
            _LOGGER.info(
                "SpotNav charger %s: the car's plug sensor says it was %s while the charger cannot tell",
                self.entry_id,
                "plugged in" if connected else "unplugged",
            )
        elif self._missed_unplug is not None:
            # An unplug the charger never reported, or the plug-in after it (`_tell_missed_unplug`).
            source = self._missed_unplug
        event = (
            core_events.PlugIn(previous=previous, source=source)
            if connected
            else core_events.Unplug(previous=previous, source=source)
        )
        token = self._runner.begin(early=event)
        try:
            self._connection_changed(previous, connected, had_car_ended=had_car_ended)
        finally:
            self._runner.end(token, event)
        if any(
            command.kind == "stop" and getattr(command, "reason", None) == REASON_LEFT_ON
            for command in token.early_commands
        ):
            # The car a charge was left on for left: the core asked for the charger's one stop.
            self._async_spawn(self._async_left_on_stop(), "the stop of the charge left on, at the unplug")

    def _arm_session_register(self) -> None:
        """Watch the charger's per-session energy register, at a charger whose profile says it falls back to zero at a
        plug-in only and whose status sensor is what says no car is plugged in (a zappi). Nothing is watched at any
        other charger."""
        if self._session_register_cancel is not None:
            return
        entity_id = (
            session_register_at_plug_in(self.hass, self.charge_control, self.adapter.platform)
            if self.adapter.status_says_no_car
            else None
        )
        self._session_register_entity = entity_id
        if entity_id is not None:
            self._session_register_cancel = async_track_state_change_event(
                self.hass, [entity_id], self._on_session_register
            )

    def _disarm_session_register(self) -> None:
        if self._session_register_cancel is not None:
            self._session_register_cancel()
            self._session_register_cancel = None
        if self._register_fall_cancel is not None:
            self._register_fall_cancel()
            self._register_fall_cancel = None
        self._register_fall = None

    @callback
    def _on_session_register(self, event: Any) -> None:
        """The per-session register reported: a fall back to zero (`missed_unplug.register_fell`) is looked at once
        its report has settled (`_look_at_register_fall`), since the status of the same report may be written after
        it. What is known only now is kept with it: whether the charger read connected, and since which plug-in."""
        if self._shut_down or not self._restored or self._register_fall is not None:
            return
        data = getattr(event, "data", None) or {}
        old, new = data.get("old_state"), data.get("new_state")
        if old is None or new is None or not missed_unplug.register_fell(_register_kwh(old), _register_kwh(new)):
            return
        now = dt_util.utcnow()
        plugged_in = self.plugged_in_since
        self._register_fall = missed_unplug.RegisterFall(
            at=now,
            reported_before=old.last_reported,
            connected_before=self._plugged,
            since_plug_in_s=None if plugged_in is None else (now - plugged_in).total_seconds(),
            generation=self._session_generation,
        )
        self._register_fall_cancel = async_call_later(
            self.hass, missed_unplug.SETTLE_S, self._look_at_register_fall
        )

    @callback
    def _look_at_register_fall(self, _now: datetime | None = None) -> None:
        """The report the register fell in has settled: was it an unplug the charger never reported
        (`missed_unplug.missed_unplug`)? Then it is told, with the plug-in after it."""
        fall, self._register_fall = self._register_fall, None
        self._register_fall_cancel = None
        if fall is None or self._shut_down:
            return
        signal = missed_unplug.missed_unplug(
            fell=True,
            connected_before=fall.connected_before,
            connected_now=self.adapter.charger_vehicle_connected(),
            reads_zero_now=self._session_register_reads_zero(),
            since_plug_in_s=fall.since_plug_in_s,
            connection_moved=(
                self._session_generation != fall.generation or self._connection_gap or self._plugged is not True
            ),
        )
        if signal is not None:
            self._tell_missed_unplug(
                signal, not_before=missed_unplug.unplug_not_before(fall.at, fall.reported_before)
            )

    def _session_register_reads_zero(self) -> bool:
        """Whether the per-session register reads zero now: read again once a fall has settled, since a read that
        returned zero once and the energy again after it was no new session."""
        entity_id = self._session_register_entity
        return entity_id is not None and _register_kwh(self.hass.states.get(entity_id)) == 0.0

    def _tell_missed_unplug(self, signal: str, *, not_before: datetime) -> None:
        """Tell an unplug the charger never reported, and the plug-in after it: for one report the charger's status
        reads as with no car (`ChargerAdapter.reads_no_car`), then as it is again. Each is taken in as any report of
        the status is (`_async_progress_state_changed`, then those who hear the charge state), so the unplug and the
        plug-in are decided where the charger's own are (`_observe_connection`, with `signal` as their source) and
        everything that hangs on either follows by the paths it has: the charge and its session end, a person's Stop
        or Start ends, a raised charge limit is put back, the plan is made again, the car is identified anew. A
        charger that forgets its current at a plug-in is not told it again by this (`_maybe_resend_current` reads the
        status's own event): no such charger's profile says its register falls at a plug-in only.

        `not_before`: the earliest the unplug can have been, read by the identification while the two are told
        (`missed_unplug_not_before`)."""
        # A warning: it ends a plug-in the charger never said was over, and a person reading the log should find when
        # and by which signal.
        _LOGGER.warning(
            "SpotNav charger %s: the charger reported no unplug, but %s (signal %s): the plug was taken out and put "
            "in again between two of its reports, so this is taken as an unplug and a plug-in",
            self.entry_id,
            missed_unplug.SIGNAL_TEXT.get(signal, signal),
            signal,
        )
        self._last_missed_unplug = {
            "at": dt_util.utcnow().isoformat(),
            "signal": signal,
            "not_before": not_before.isoformat(),
        }
        self._missed_unplug, self._missed_unplug_not_before = signal, not_before
        try:
            self.adapter.reads_no_car = True
            try:
                self._report_status()
            finally:
                self.adapter.reads_no_car = False
            self._report_status()
        finally:
            self._missed_unplug = self._missed_unplug_not_before = None

    def _report_status(self) -> None:
        """Take in what the charger's status reads now, as a report of it is: the watch of the charger, then those who
        hear its charge state."""
        self._async_progress_state_changed()
        self._on_charge_state_reported()

    @property
    def missed_unplug_not_before(self) -> datetime | None:
        """While an unplug the charger never reported and the plug-in after it are told: the earliest that unplug can
        have been (the charger's last report before the one that gave it away). `None` at any other time, also for an
        unplug the charger reported."""
        return self._missed_unplug_not_before

    async def _async_left_on_stop(self) -> None:
        """The one stop of a charge left on for a car (`left_on.py`) whose car left, or may have during a gap in the
        connection: the ordinary automatic stop, as the plan's end would have sent it, decided again under the locks
        (`RECHECK_LEFT_ON`: nothing is sent once something else took the charger, or it is off). It keeps any plan,
        holds nothing back and is no person's Stop: a plan's window starts the next car as after any plan's end."""
        async with self._automatic(AUTOMATIC_STOP):
            await self._recheck(
                core_events.RECHECK_LEFT_ON, lambda: self._automatic_stop_locked("the stop of the charge left on")
            )

    def _watch_car_plug(self) -> bool | None:
        """Arm the car's plug sensor in place of the charger's reading while a person's Stop holds and the charger,
        which otherwise says when a car is plugged in, says nothing; disarm it once the charger says again (its own
        reading always wins), and once no Stop holds, except between the unplug it gave and the plug-in after it.
        Answers the charger's own reading."""
        fallback = self._car_plug
        own = self.adapter.charger_vehicle_connected()
        if not self.adapter.reports_connection or own is not None:
            fallback.disarm()
        elif self._held_off_by_person():
            fallback.arm()
        elif not fallback.awaits_plug_in:
            fallback.disarm()
        return own

    def end_car_plug_fallback(self) -> None:
        """The person acted (Start, Resume, Stop again): the car's sensor stops standing in, and is armed afresh only
        under a Stop from now."""
        self._car_plug.disarm()
        self._watch_car_plug()

    def charger_says_connected(self) -> bool | None:
        """Whether a car is plugged in by the charger's own word (`None`: it cannot say), never the car's plug sensor
        standing in for it: what refuses a person's Start."""
        if self._car_plug.armed and self.adapter.charger_vehicle_connected() is None:
            return None
        return self.adapter.vehicle_connected()

    @callback
    def _on_car_plug_update(self) -> None:
        """The car's plug sensor changed or reported while it stands in: an unplug or a plug-in it says is seen now,
        whatever the charger reports, and readers are told."""
        if self._shut_down or not self._restored:
            return
        before = self._plugged
        self._observe_connection()
        if self._plugged != before:
            self._notify()

    def _car_plug_tick(self) -> None:
        """Every plan watch: arm or disarm, find the car's sensor again, and look whether it says something new."""
        self._watch_car_plug()
        if self._car_plug.armed:
            # The car or its sensor found again now and then (a car identified, a source chosen meanwhile).
            self._car_plug_ticks = (self._car_plug_ticks + 1) % CAR_PLUG_REFRESH_TICKS
            if self._car_plug_ticks == 0:
                self._car_plug.refresh()
            self._on_car_plug_update()

    @property
    def held_off_by_person(self) -> bool:
        """Whether a person's Stop pauses Auto (the core's person intent)."""
        return self._held_off_by_person()

    @property
    def stop_unplug_unseen(self) -> bool:
        """Under a person's Stop that ends at the unplug, nothing can see the unplug: the charger, which otherwise
        says when a car is plugged in, says nothing now, and the car has no plug sensor that gave a fresh reading
        since. Only Start or Resume ends the stop then."""
        if not self._held_off_by_person() or not self.adapter.reports_connection:
            return False
        if self.adapter.charger_vehicle_connected() is not None:
            return False
        return not self._car_plug.usable

    def _connection_changed(
        self, previous: bool | None, connected: bool, *, had_car_ended: bool | None = None
    ) -> None:
        """`_observe_connection` once the charger stated a connection other than the last one. `had_car_ended`: a
        car-ended record was kept before it (`None`: read it now)."""
        if had_car_ended is None:
            had_car_ended = self._car_ended.at is not None
        if connected and previous is None and self._first_known_connected_at is None:
            self._first_known_connected_at = dt_util.utcnow()
        elif not connected:
            self._first_known_connected_at = None
        # A new plug-in, or the car gone: a start held for an unwritten current is said again when it comes.
        self._start_unwritten_told = False
        if not connected:
            # The car the target stopped for left (or, after a restart, left while nobody looked).
            self._end_target_stop(LAPSE_UNPLUGGED)
            # Nothing is started again for a car that is gone.
            self._cancel_start_retry()
            self._cancel_unheld_check()
            self._end_estimate_check()
            # A limit raised for a target above it is put back now the car is awake anyway; an unplug first seen after
            # a restart puts it back at the car's next plug-in instead (`vehicles/vehicle_limit_raise.py`).
            self._put_back_limit_at_unplug(seen=previous is not None)
        if connected is False or previous is False:
            self._session_generation += 1
            # An overload stop was for the car that drew then. An unplug the charger never reported keeps it: that
            # unplug is read from the session register, not said by the charger, and were the reading false the
            # charger's own solar mode would be back with room for the minimum on a fuse that was just full. The car
            # that came then needs room for the whole current once (`_start_locked`).
            if self._missed_unplug is None:
                self._overload_stopped = False
            # The one ending of a boost under a person's Stop was that plug-in's: the next has its own.
            self._boost_ended_under_stop = False
            # Phase switching's budget and a give-up belong to the plug-in; nothing is sent (the charger stays on
            # whatever phases it is set to until a start sets what it needs).
            self._new_phase_plug_in()
            # A safety stop's hold, the hold of a charge that began by itself outside a window with a person's override
            # of it, and a balancing pause belong to the plug-in they were made in: the core ended them where this
            # feed began, and the core's record that keeps them is saved soon.
            self._save_memory_soon()
        self._tell_connection_observer(previous, connected)
        if previous is None:
            return
        # The stops under a person's Stop belong to the plug-in they were sent in.
        self._reset_person_hold()
        event = CONNECTION_PLUGGED_IN if connected else CONNECTION_UNPLUGGED
        # What the car ended belongs to the plug-in it ended in: the core forgot it where this feed began.
        if connected:
            self._plugged_in_at = dt_util.utcnow()
            self._plug_in_seen = True
        if connected or had_car_ended:
            self._async_spawn(self._async_save_connection(), "saving the connection")
        _LOGGER.debug("SpotNav charger %s: vehicle %s", self.entry_id, event)
        handled = False
        handler = self._connection_handler
        if handler is not None:
            try:
                handled = bool(handler(event))
            except Exception:  # noqa: BLE001 - a failing handler must not stop the observation
                _LOGGER.debug("Connection handler failed", exc_info=True)
        if connected and not handled:
            self._async_spawn(self._async_plug_in_start(), "the start at plug-in")

    async def _async_save_connection(self) -> None:
        async with self._lock:
            await self._async_save_quietly()

    def set_connection_observer(self, observer: Callable[[bool | None, bool], None] | None) -> None:
        """Set (or clear) who hears every change of the connection the charger reports, with the one
        before it: a plug-in (`False` -> `True`), an unplug, or the first known after a restart (`None`
        before). Synchronous: it schedules what it does."""
        self._connection_observer = observer

    def _tell_connection_observer(self, previous: bool | None, connected: bool) -> None:
        observer = self._connection_observer
        if observer is None:
            return
        # Decided when the connection's feed began.
        self._core_connection_manual = self._runner.session.manual
        try:
            observer(previous, connected)
        except Exception:  # noqa: BLE001 - a failing observer must not stop the observation
            _LOGGER.debug("Connection observer failed", exc_info=True)
        finally:
            self._core_connection_manual = ...

    @property
    def core_connection_manual(self) -> Any:
        """While a plug-in or an unplug is told and the core drives: the manual pause the core decided for it
        (`None`: none); `...` otherwise."""
        return self._core_connection_manual

    def set_connection_handler(self, handler: Callable[[str], bool] | None) -> None:
        """Set (or clear) who hears of a plug-in or an unplug (`CONNECTION_*`). It returns whether it
        starts an open window itself after replanning; otherwise this controller does, at once.
        """
        self._connection_handler = handler

    @property
    def plugged_in_at(self) -> datetime | None:
        """When a vehicle was last seen plugged in, or `None` when no plug-in has been seen."""
        return self._plugged_in_at

    @property
    def plugged_in_since(self) -> datetime | None:
        """Since when this controller has itself seen the car plugged in, without a gap: the plug-in it saw
        (a change from known unplugged) while the car is known connected still; `None` otherwise (a plug-in
        from before a restart, a reload or a stretch where the connection was not known, whose car may have
        been swapped meanwhile, or no car)."""
        if self._plug_in_seen and self._plugged is True:
            return self._plugged_in_at
        return None

    @property
    def plugged_in_for_count(self) -> datetime | None:
        """The plug-in a car's charges are counted from while it is connected: the one this controller saw,
        else the first moment it knew of a car connected (a car found plugged in after a restart counts as a
        new plug-in, since another may have left meanwhile); `None` with no car known connected."""
        if self._plugged is not True:
            return None
        return self.plugged_in_since or self._first_known_connected_at

    @property
    def known_connected(self) -> bool | None:
        """The last connection the charger reported in so many words (`None` until it said one since this
        controller started): what a status that now says nothing (a blip, a `Ready`) last said."""
        return self._plugged

    @property
    def reports_plug_in(self) -> bool:
        """Whether the charger says when a car is plugged in (a status entity), so a plug-in can end things."""
        return self.connection()[1] is not None


def _register_kwh(state: Any) -> float | None:
    """A state of the per-session register in kWh (`missed_unplug.register_kwh`), `None` for no state."""
    if state is None:
        return None
    return missed_unplug.register_kwh(state.state, state.attributes.get("unit_of_measurement"))
