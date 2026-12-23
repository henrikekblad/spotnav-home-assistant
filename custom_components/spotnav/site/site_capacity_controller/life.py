"""The site controller's life: its start (the timers, the listeners and every part loaded and started in its order), its
shutdown (halted, the apply passes retired, the hardware test, the battery and the heat handed back within their
bounds, every part saved and closed), the chargers' start caps, the listeners told of a change, and a recompute
queued once per turn of the event loop."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from datetime import timedelta
from typing import Any, TYPE_CHECKING

from homeassistant.core import callback, Event, EventStateChangedData, EventStateReportedData
from homeassistant.helpers.event import (
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from ...const import CONF_CHARGER_ENTRY_IDS, SITE_RECOMPUTE_INTERVAL_S
from ..phase_peaks import SAMPLE_S as PHASE_PEAKS_SAMPLE_S
from ..site_history import SAMPLE_INTERVAL_S as HISTORY_SAMPLE_INTERVAL_S
from ..steady_reading import listen_heartbeats
from ...runtime import controller_for
from .const import RETIRE_TIMEOUT_S
from .helpers import _shutdowns

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class Life(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    async def async_initialize(self) -> None:
        """Recompute once, then on a periodic timer, tracked-entity state changes (once per turn of the event
        loop, `_schedule_recompute`) and each charger controller's listener (a requested-current change need not
        change any HA state; at once, in step with the charger's own commands).
        """
        # Before the first recompute: an issue a reload left standing is this run's to keep or delete.
        self._adopt_phase_conflict_issue()
        # A notice of a charger's unreadable current that a run before this one left: its charge is not remembered.
        self._clear_unread_issues(left_over=True)
        self._recompute()
        self._timer_cancel = async_track_time_interval(
            self.hass,
            self._async_periodic_recompute,
            timedelta(seconds=SITE_RECOMPUTE_INTERVAL_S),
        )
        tracked_entity_ids = self._tracked_entity_ids()
        if tracked_entity_ids:
            self._state_listener_cancel = async_track_state_change_event(
                self.hass, tracked_entity_ids, self._async_state_changed
            )
        cadence_entity_ids = self.cadence_entity_ids()
        if cadence_entity_ids:
            self._report_listener_cancel = async_track_state_report_event(
                self.hass, cadence_entity_ids, self._async_state_reported
            )
        heartbeat_entity_ids = self.heartbeat_entity_ids()
        if heartbeat_entity_ids:
            # Noted for the frozen-reading rules only, never a recompute: a heartbeat moves on every poll.
            # Only the heartbeats listened to here vouch for a steady reading (`steady_reading.listen_heartbeats`).
            unsubscribe = async_track_state_change_event(self.hass, heartbeat_entity_ids, self._async_heartbeat_seen)
            forget = listen_heartbeats(self.hass, self.entry_id, heartbeat_entity_ids)

            def _cancel_heartbeats() -> None:
                unsubscribe()
                forget()

            self._heartbeat_listener_cancel = _cancel_heartbeats
        self._register_controller_listeners()
        await self.demand.async_load()
        await self.demand_ceiling.async_load()
        await self.house_forecast.async_load()
        await self.sun_review.async_load()
        await self._async_load_released()
        await self._async_load_grid_sign()
        await self._async_load_fuse_exceeded()
        await self.battery_shadow.async_start()
        # Never awaited here: a restore after a restart may wait up to two minutes for the battery's integration.
        self.battery_control.async_launch(self.hass.config_entries.async_get_entry(self.entry_id))
        await self.switch_load.async_start()
        await self.solar_correction.async_start()
        await self.solar_shadow.async_start()
        await self.heat_shadow.async_start()
        await self.heat_control.async_start()
        await self.zones_control.async_start()
        await self.water_heater_control.async_start()
        await self.site_notice.async_load()
        self.site_notice.async_start()
        await self.safety_notice.async_load()
        self.safety_notice.async_start()
        await self.pool_spa.async_start()
        await self.pool_spa_control.async_start()
        await self.hardware_test.async_load()
        # An OCPP charger a hardware test left out of service when Home Assistant stopped: set back to operative.
        await self.charger_test_hold.async_load()
        await self._history.async_load()
        await self.decision_history.async_load()
        self._history_cancel = async_track_time_interval(
            self.hass, self._async_sample_history, timedelta(seconds=HISTORY_SAMPLE_INTERVAL_S)
        )
        await self.phase_peaks.async_load(dt_util.utcnow().timestamp())
        self._phase_peaks_cancel = async_track_time_interval(
            self.hass, self._async_sample_phase_peaks, timedelta(seconds=PHASE_PEAKS_SAMPLE_S)
        )
        # The days before the marks kept, from the recorder's history: in the background, cancelled at the unload.
        self.phase_peaks.start_backfill(self)

    async def async_shutdown(self, deadline: float | None = None) -> None:
        """Shut the site down, once: every caller (the entry's unload, Home Assistant's stop, a failed setup's
        clean-up) awaits the same run, kept per entry (`async_wait_for_shutdown`) and not cancelled with its caller.

        The order: every timer, listener and part that could act stops first (`_halt`), and the apply passes end;
        then the hardware test, the home battery and the heat path are handed back, each within its own bounds and,
        when given, by `deadline` (the event loop's clock: Home Assistant's stop); then every part saves and closes.
        What a hand-back cut short still holds stays stored and is handed back at the next start."""
        task = self._shutdown_task
        if task is None:
            name = f"spotnav site shutdown {self.entry_id}"
            if deadline is None:
                task = self.hass.async_create_background_task(self._async_shutdown(deadline), name)
            else:
                # Home Assistant's stop: its shutdown job (`__init__._async_stop_hand_back`) starts this before Home
                # Assistant cancels the background tasks, and a background task would be cancelled with them. A plain
                # loop task, kept by `_shutdown_task` and `_shutdowns`, bounded by SpotNav's own deadlines.
                self.battery_control.at_stop = True
                task = asyncio.get_running_loop().create_task(self._async_shutdown(deadline), name=name)
            self._shutdown_task = task
            shutdowns = _shutdowns(self.hass)
            shutdowns[self.entry_id] = task

            def _forget(done: asyncio.Task[None]) -> None:
                if shutdowns.get(self.entry_id) is done:
                    del shutdowns[self.entry_id]

            task.add_done_callback(_forget)
        try:
            await asyncio.shield(task)
        except Exception:
            # A hand-back that failed is over all the same: the caps must not point at a site that is gone. A
            # waiter that is cancelled (not an Exception) lets go of nothing: the shielded hand-back still runs.
            if deadline is None:
                self.release_start_caps()
            raise
        if deadline is None:
            # The chargers stay live while the site hands back: until then a start, a resend or a session's write
            # is still capped by the site. At Home Assistant's stop (`deadline`) nothing unloads and the chargers
            # run on until the end, so the cap stays; the entry's unload after it lets go.
            self.release_start_caps()

    @callback
    def release_start_caps(self) -> None:
        """Let go of the chargers' start caps, once the site has handed back. Idempotent."""
        for cancel in self._start_cap_cancels:
            cancel()
        self._start_cap_cancels.clear()

    async def _async_shutdown(self, deadline: float | None) -> None:
        self._halt()
        await self._async_retire_operations()
        cut = await self._async_hand_back(deadline)
        if cut:
            await self._async_keep_after_cut()
        await self._async_cancel_backfill()
        parts: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
            ("history", self._history.async_close),
            ("decision history", self.decision_history.async_close),
            ("phase peaks", self.phase_peaks.async_close),
            ("demand", self.demand.async_close),
            ("battery", self.battery_shadow.async_shutdown),
            ("switched load", self.switch_load.async_shutdown),
            ("house forecast", self.house_forecast.async_close),
            ("sun review", self.sun_review.async_close),
            ("solar correction", self.solar_correction.async_shutdown),
            ("solar shadow", self.solar_shadow.async_shutdown),
            ("heat shadow", self.heat_shadow.async_shutdown),
            ("pool and spa", self.pool_spa.async_shutdown),
            ("grid sign", self._async_save_grid_sign),
            ("main fuse notice", self._async_save_fuse_exceeded),
            ("charger test hold", self.charger_test_hold.async_close),
            ("safety notices", self.safety_notice.async_close),
        )
        for name, close in parts:
            try:
                await close()
            except Exception:  # noqa: BLE001 - one part's failure must not leave the others running
                _LOGGER.warning("SpotNav site: closing the %s failed", name, exc_info=True)

    @callback
    def _halt(self) -> None:
        """Nothing new starts from here: the site's timers and listeners end, and every part that runs on a timer
        stops (the battery plan, a live hot-water boost, the switched load, the shadows; the battery control's
        looks). The heat control keeps looking until the hardware test is handed back (`_async_hand_back`). The
        chargers' start caps stay until the hand-back has ended (`release_start_caps`)."""
        self._closed = True
        self._cancel_probe_timer()
        if self._ride_through_timer_cancel is not None:
            self._ride_through_timer_cancel()
            self._ride_through_timer_cancel = None
        self._clear_unread_issues()
        for name in ("_history_cancel", "_phase_peaks_cancel", "_timer_cancel", "_state_listener_cancel",
                     "_report_listener_cancel", "_heartbeat_listener_cancel"):
            cancel = getattr(self, name)
            if cancel is not None:
                cancel()
                setattr(self, name, None)
        for cancel in self._controller_listener_cancels:
            cancel()
        self._controller_listener_cancels.clear()
        if self._backfill_task is not None and not self._backfill_task.done():
            self._backfill_task.cancel()
        halts: tuple[tuple[str, Callable[[], None]], ...] = (
            ("battery control", self.battery_control.halt),
            ("battery", self.battery_shadow.halt),
            ("switched load", self.switch_load.halt),
            ("solar correction", self.solar_correction.halt),
            ("solar shadow", self.solar_shadow.halt),
            ("heat shadow", self.heat_shadow.halt),
            ("zones", self.zones_control.halt),
            ("water heater", self.water_heater_control.halt),
            ("pool and spa", self.pool_spa.halt),
            ("pool and spa control", self.pool_spa_control.halt),
            ("combined notice", self.site_notice.async_shutdown),
            ("safety notices", self.safety_notice.async_shutdown),
            ("house forecast", self.house_forecast.halt),
            ("sun review", self.sun_review.halt),
        )
        for name, halt in halts:
            try:
                halt()
            except Exception:  # noqa: BLE001 - one part's failure must not leave the others running
                _LOGGER.warning("SpotNav site: stopping the %s failed", name, exc_info=True)

    async def _async_hand_back(self, deadline: float | None) -> bool:
        """The hardware test, then the home battery and the export limit, then the heat path, handed back; each
        bounded by itself and by `deadline` when given. `True` when the deadline cut it short."""
        steps: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
            ("ending the hardware test", self.hardware_test.async_shutdown),
            ("handing the battery back", self._async_battery_hand_back),
            ("handing the heat back", self._async_heat_hand_back),
        )
        loop = asyncio.get_running_loop()
        for name, step in steps:
            if deadline is not None and loop.time() >= deadline:
                return True
            try:
                async with asyncio.timeout_at(deadline):
                    await step()
            except TimeoutError:
                return True
            except Exception:  # noqa: BLE001 - the rest is still handed back; what is held stays stored
                _LOGGER.warning("SpotNav site: %s failed", name, exc_info=True)
        return False

    async def _async_battery_hand_back(self) -> None:
        # The test is over: the heat control's own looks end too, so nothing of it writes during the battery's
        # hand-back (its shutdown, next, opens what it holds).
        self.heat_control.halt()
        await self.battery_control.async_shutdown()

    async def _async_heat_hand_back(self) -> None:
        """The heat relay opened, the water heater turned on and the zones set back, side by side: each writes to its
        own entities, and a switch or a thermostat that does not answer must not use up the time the others have
        (Home Assistant's stop gives the whole hand-back one deadline; the relay's opening waits for nothing new).
        The heat control's store, which keeps all three, is saved once more when they have ended: the heat control's
        own shutdown saves it, maybe before the other two were done."""
        steps: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
            ("opening the heat relay", self.heat_control.async_shutdown),
            ("turning the water heater on", self.water_heater_control.async_shutdown),
            ("setting the zones back", self.zones_control.async_shutdown),
            ("handing the pool, the spa and the sauna back", self.pool_spa_control.async_shutdown),
        )
        results = await asyncio.gather(*(step() for _name, step in steps), return_exceptions=True)
        for (name, _step), result in zip(steps, results, strict=True):
            if isinstance(result, Exception):
                _LOGGER.warning("SpotNav site: %s failed", name, exc_info=result)
        await self.heat_control.async_save()

    async def _async_keep_after_cut(self) -> None:
        """The hand-back was cut short (Home Assistant's stop ran out of time): what is still held is saved as it
        stands and logged; the next start hands it back."""
        self.heat_control.halt()
        _LOGGER.warning(
            "SpotNav site %s: the hand-back did not finish by the stop's deadline; left for the next start: hardware"
            " test running %s, home battery or export limit held %s, heat relay held %s, raise held %s, a zone held %s,"
            " water heater held off %s, the pool, spa or sauna held %s",
            self.entry_id,
            self.hardware_test.running,
            self.battery_control.holds_anything(),
            self.heat_control.held,
            self.heat_control.raised,
            self.zones_control.holds_any(),
            self.water_heater_control.held_off,
            self.pool_spa_control.holds_any(),
        )
        for name, save in (("battery control", self.battery_control.async_save),
                           ("heat control", self.heat_control.async_save)):
            try:
                await save()
            except Exception:  # noqa: BLE001 - what was stored before stands
                _LOGGER.warning("SpotNav site: saving the %s failed", name, exc_info=True)

    async def _async_cancel_backfill(self) -> None:
        """A back-fill still reading the statistics ends before the demand's stores close: it never files into a
        closed store, nor runs on beside the next controller's after a reload. One cancelled files nothing and
        leaves no marker, so the next controller runs it again."""
        task, self._backfill_task = self._backfill_task, None
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.wait((task,), timeout=RETIRE_TIMEOUT_S)

    async def _async_retire_operations(self) -> None:
        """Cancel every apply pass and every charger's operation in flight, and wait for them to end (at most
        `RETIRE_TIMEOUT_S`): nothing this controller decided reaches a charger afterwards. A cancelled
        command may already have left; what the charger then carries is for the next reader to see."""
        self._apply_task = None
        self._apply_pending = False
        self._skipped_while_busy.clear()
        tasks = [task for task in (*self._apply_passes, *self._charger_ops.values()) if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=RETIRE_TIMEOUT_S)
            if pending:
                _LOGGER.warning(
                    "SpotNav site %s: %s charger operation(s) did not end within %ss of being cancelled",
                    self.entry_id,
                    len(pending),
                    RETIRE_TIMEOUT_S,
                )
            for task in tasks:
                if task.done() and not task.cancelled() and task.exception() is not None:
                    _LOGGER.debug("Retired active-control operation had failed", exc_info=task.exception())
        self._charger_ops.clear()

    def _register_controller_listeners(self) -> None:
        """Subscribe to each associated charger controller once per controller lifetime; unloaded or
        removed chargers are skipped.
        """
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            charger_controller = controller_for(self.hass, charger_entry_id)
            if charger_controller is not None:
                self._controller_listener_cancels.append(
                    charger_controller.add_listener(self._on_charger_controller_changed)
                )
                charger_controller.set_start_cap(
                    lambda charger_entry_id=charger_entry_id: self.start_allowance_a(charger_entry_id),
                    reserve=lambda amps, charger_entry_id=charger_entry_id: self.reserve_start(
                        charger_entry_id, amps
                    ),
                    record=lambda amps, reason, charger_entry_id=charger_entry_id: self.note_charger_write(
                        charger_entry_id, amps, reason
                    ),
                )
                self._start_cap_cancels.append(
                    lambda controller=charger_controller: controller.set_start_cap(None)
                )
                set_test_hold = getattr(charger_controller, "set_test_hold", None)
                if set_test_hold is not None:
                    set_test_hold(
                        lambda charger_entry_id=charger_entry_id: self.charger_test_hold.holds(charger_entry_id),
                        refused=lambda charger_entry_id=charger_entry_id: self.charger_test_hold.note_refused(
                            charger_entry_id
                        ),
                    )
                    self._start_cap_cancels.append(lambda set_test_hold=set_test_hold: set_test_hold(None))

    @callback
    def _on_charger_controller_changed(self) -> None:
        self._recompute()

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _notify(self) -> None:
        for listener in self._listeners:
            listener()

    @callback
    def notify_solar_surplus_changed(self) -> None:
        """Re-render this site's listeners now; called by `SolarExecutionCoordinator`.

        A solar verdict is applied asynchronously, after this controller's own `_notify()` for the
        tick, so the sensor would otherwise show the previous snapshot. It carries no new reading:
        while it runs `rerendering` says so, and no solar coordinator evaluates again for it (one
        charger's re-render would otherwise make the next one's evaluation, and that one's the first's).
        """
        self._rerendering = True
        try:
            self._notify()
        finally:
            self._rerendering = False

    @property
    def rerendering(self) -> bool:
        """Whether the listeners are being told of a solar re-render (`notify_solar_surplus_changed`), not of a
        recompute."""
        return self._rerendering

    @callback
    def _async_periodic_recompute(self, _now: Any) -> None:
        self._recompute()

    @callback
    def _async_state_changed(self, _event: Event[EventStateChangedData]) -> None:
        self._schedule_recompute()

    @callback
    def _schedule_recompute(self) -> None:
        """Recompute once for every change in this turn of the event loop: a meter that writes its phases one entity
        at a time, and the chargers that tell the site of each of their own changes, would otherwise recompute (and
        queue an apply pass on) every partial state. The recompute runs at the next turn (`call_soon`), so it sees
        every change of this one.

        While the site is over its limit on an import (`_import_overload_now`) a change is recomputed at once, as
        before: an overload's lowering waits for nothing, not even the rest of the loop's turn."""
        if self._closed:
            return
        if self._import_overload_now():
            self._recompute()
            return
        if self._recompute_pending:
            return
        self._recompute_pending = True
        self.hass.loop.call_soon(self._run_scheduled_recompute)

    @callback
    def _run_scheduled_recompute(self) -> None:
        self._recompute_pending = False
        if not self._closed:
            self._recompute()

    @callback
    def _async_heartbeat_seen(self, event: Event[EventStateChangedData]) -> None:
        """A heartbeat of a steady reading moved (`site/steady_reading.py`): its instant is noted, for the frozen-reading
        rules."""
        new_state = event.data.get("new_state")
        if new_state is not None:
            self._cadence.observe(event.data["entity_id"], getattr(new_state, "last_reported", None))

    @callback
    def _async_state_reported(self, event: Event[EventStateReportedData]) -> None:
        """A write that changed nothing: only its instant is noted, for the meter's cadence."""
        new_state = event.data.get("new_state")
        if new_state is not None:
            self._cadence.observe(event.data["entity_id"], getattr(new_state, "last_reported", None))
