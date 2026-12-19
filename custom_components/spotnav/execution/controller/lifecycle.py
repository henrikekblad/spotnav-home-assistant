"""The charging controller's life: the restore of what it saved (`async_initialize`), the person intent the execution
boundary keeps, Home Assistant's stop and the entry's unload (`async_shutdown`), and the tasks its timers and
reports spawn."""

from __future__ import annotations

import logging
from typing import Any, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ..chargers.adapter import PRE_SPOTNAV_CURRENT_STORE_KEY, PreSpotnavCurrent
from ..phase_switching import PhaseSwitchState, STORE_KEY as PHASE_SWITCHING_STORE_KEY
from ..switched_current import SwitchedCurrent
from ..ownership_state import own_stop_from_record
from ...core import events as core_events
from ...core.session import OWNER_CHARGER_SELF, OWNER_NONE, OWNER_RESTING
from ...core.migration import legacy_intent, legacy_owner, migrate_from_keys
from ...card_asset import async_manifest_version
from .const import OVERLOAD_STOPPED_STORE_KEY, RATE_LIMITED_STOP_STORE_KEY, SWITCHED_CURRENT_STORE_KEY
from .plan_record import stored_plan
from .records import _carries_ownership_keys
from .values import _validate_stored_amps

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class Lifecycle(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    async def async_initialize(self, *, arm: bool = True) -> None:
        """Restore a saved schedule and requested-current memory, and resume.

        `arm=False` restores the record only, with no timer armed and nothing decided about the restored plan: what
        Home Assistant's setup does before the first calculation, so the calculation reconciles with the plan and the
        charge as they were (never with an empty controller, whose plan installed then would also be saved over the
        record before it was read). A later call arms it, once; a plan installed meanwhile was armed by its install."""
        async with self._lock:
            await self._initialize_locked(arm=arm)

    async def _initialize_locked(self, *, arm: bool = True) -> None:
        """The restore itself, with the operation lock held.

        The target-stop record is restored too: it explains why a finished charge ended, and a restart must
        not erase it.
        """
        if not self._restored:
            try:
                await self._restore_locked()
            finally:
                self._restored = True
        if arm and not self._armed:
            await self._reschedule_locked()

    @property
    def restored(self) -> bool:
        """Whether the saved state has been restored (`async_initialize`)."""
        return self._restored

    async def _restore_locked(self) -> None:
        # The restored plan is armed afresh, whatever was armed before the record was read.
        self._armed = False
        # The coverage tally first: from the store's read to the restart below nothing awaits, so no reader sees
        # ownership half restored.
        await self._runner.coverage.async_load(await self._integration_version())
        saved = await self._store.async_load()
        # The core's own record is the truth. The ownership keys a 2.x release kept are read only to migrate
        # (`migrate_from_keys`): no record, one it cannot read, or an earlier build's saying the keys were written after
        # it (`_stored_session`).
        stored, migrate = self._stored_session(saved)
        # What the charger carried before SpotNav first wrote it: still to be read for a new charger, unknown for one
        # whose record is older than this reading (SpotNav may have written to it already).
        self.adapter.pre_current = PreSpotnavCurrent.from_store(
            saved.get(PRE_SPOTNAV_CURRENT_STORE_KEY) if isinstance(saved, dict) else None,
            record_exists=bool(saved),
        )
        self.adapter.pre_current_recorded = self._async_save_quietly
        if saved:
            if saved.get("plan"):
                # Never a plain `ChargingPlan(**record)`: the record carries ownership, so it goes
                # through the strict reader (`stored_plan`).
                plan = stored_plan(saved["plan"])
                if plan is None:
                    _LOGGER.warning("Discarding invalid saved SpotNav charging plan")
                else:
                    self.plan = plan
            self._legacy_person_stopped = saved.get("person_stopped") is True
            backoff = saved.get("solar_credit_backoff")
            if isinstance(backoff, dict):
                until = backoff.get("until")
                parsed_until = dt_util.parse_datetime(until) if isinstance(until, str) else None
                self._credit_backoff_until = (
                    parsed_until if parsed_until is not None and parsed_until.tzinfo is not None else None
                )
                next_s = backoff.get("next_s")
                self._credit_backoff_next_s = (
                    float(next_s) if isinstance(next_s, (int, float)) and not isinstance(next_s, bool) and next_s > 0
                    else None
                )
            car_ended = saved.get("solar_car_ended")
            # Storage is untrusted: the coordinator decodes each field again; only the shape is checked here.
            self._solar_car_ended = dict(car_ended) if isinstance(car_ended, dict) else None
            plugged = saved.get("plugged_in_at")
            parsed = dt_util.parse_datetime(plugged) if isinstance(plugged, str) else None
            self._plugged_in_at = parsed if parsed is not None and parsed.tzinfo is not None else None
            raw_requested = saved.get("requested_current_a")
            validated_requested = _validate_stored_amps(raw_requested)
            if raw_requested is not None and validated_requested is None:
                _LOGGER.warning(
                    "Discarding invalid saved SpotNav requested current: %r", raw_requested
                )
            self._requested_current_a = validated_requested
            raw_target_stop = saved.get("target_stop")
            if isinstance(raw_target_stop, dict):
                self._target_stop = raw_target_stop
            elif raw_target_stop is not None:
                # Storage is untrusted: a record of another shape is dropped, not reported as fact.
                _LOGGER.warning(
                    "Discarding invalid saved SpotNav target stop record: %r", raw_target_stop
                )
            raw_top_off = saved.get("top_off_until")
            parsed_top_off = dt_util.parse_datetime(raw_top_off) if isinstance(raw_top_off, str) else None
            self._top_off_until = (
                parsed_top_off if parsed_top_off is not None and parsed_top_off.tzinfo is not None else None
            )
            self.adapter.restore_memory(saved.get("adapter_memory"))
            self._own_stop = own_stop_from_record(saved)
            raw_stop = saved.get(RATE_LIMITED_STOP_STORE_KEY)
            parsed_stop = dt_util.parse_datetime(raw_stop) if isinstance(raw_stop, str) else None
            self._rate_limited_stop_at = parsed_stop if parsed_stop is not None and parsed_stop.tzinfo is not None else None
            # Load balancing's stop for an overload that no start followed before the restart. A record from before
            # the key was kept, or one that was never so stopped, has none: no such stop, as a restart read it then.
            # A car that left meanwhile ends it at the first connection the charger states (`_connection_changed`).
            self._overload_stopped = saved.get(OVERLOAD_STOPPED_STORE_KEY) is True
            # Forced to one phase by us before the restart: kept, until the charger's read-back says otherwise
            # (`reconcile_phases`).
            self._phases = PhaseSwitchState.from_store(saved.get(PHASE_SWITCHING_STORE_KEY))
            self._switched = SwitchedCurrent.from_store(saved.get(SWITCHED_CURRENT_STORE_KEY))
        session = (
            migrate_from_keys(saved or {}) if stored is None else self._car_ended_from_keys(saved, stored)
        )
        # The core's session is what was read back, with the person intent the execution boundary keeps (the card shows
        # it and the gate reads it) and whether the charger charges by itself, which is seen now, not stored.
        manual, span = self._boundary_intent()
        session = session.with_changes(manual=manual, span_pause=span)
        if session.owner in (OWNER_NONE, OWNER_CHARGER_SELF):
            session = session.with_changes(
                owner=legacy_owner(
                    origin=None,
                    top_off=False,
                    charging=self.charging,
                    start_pending=self.start_pending,
                    stop_recent=self._core_stop_recent(),
                )
            )
            if self.in_rest_mode and not self.start_pending:
                # The charger rests in its own solar mode: seen now, as the charge above, never stored.
                session = session.with_changes(owner=OWNER_RESTING)
        self._runner.restart(
            core_events.Restart(legacy_person_stop=self._legacy_person_stopped and self._automatic_gate is not None),
            session,
        )
        # A pause around a phase switch the restart broke into: the charge is started again at its end.
        self._restore_phase_pause()
        # Readers are told the owner the restart read back with everything else at the first `_notify`.
        self._owner_told = self._core_owner
        self._session_saved = stored
        self._saved_memory = self._memory_signature()
        self._saved_handback = self._handback_facts()
        if migrate or _carries_ownership_keys(saved):
            # Migrated from the ownership keys once (the core's own record is written now), or a 2.x record that still
            # carries them beside its own: written again at once in this release's shape, without them.
            await self._async_save_quietly()
        # Armed for the controller's whole life, not only while a plan is: a manual Start has no
        # plan, and a scheduled one is observed from acceptance.
        self._async_arm_progress_listener()

    def _boundary_intent(self) -> tuple[Any, str | None]:
        """The person intent the execution boundary keeps (`PauseIntent`), or a person's Stop an older release stored
        that the boundary has not taken over yet, as the session's `manual` and `span_pause`."""
        gate = self._automatic_gate
        pause = None
        if gate is not None:
            try:
                pause = getattr(gate, "pause_intent", None)
            except Exception:  # noqa: BLE001 - an unreadable pause is read as none, and said: a person's Stop is lost
                _LOGGER.warning(
                    "SpotNav charger %s: the stored pause could not be read; it is taken as none", self.entry_id,
                    exc_info=True,
                )
                pause = None
        return legacy_intent(pause, gate is not None and self._legacy_person_stopped)

    def take_legacy_person_stop(self) -> bool:
        """A person's Stop an older release stored (`person_stopped`), once: the execution boundary takes it
        over as its manual pause, and it is never stored here again."""
        legacy = self._legacy_person_stopped
        self._legacy_person_stopped = False
        return legacy

    async def async_shutdown(self) -> None:
        """Cancel local callbacks without changing the charger."""
        # Before the lock: a regulator write or resume waiting behind it sends nothing once it gets it.
        self._shut_down = True
        async with self._lock:
            await self._shutdown_locked()

    def retire_record(self) -> None:
        """The charger is handed back at its entry's disable, after this controller's shutdown saved: from now on
        nothing of this controller is saved (a save still queued, the shutdown run again at the unload's end), so the
        record the hand-back leaves is what the entry starts from when it is enabled again."""
        self._record_retired = True

    async def _shutdown_locked(self) -> None:
        """The shutdown itself. Runs with the operation lock held."""
        self._cancel_timers()
        # Not one of the plan's timers (a plan installed again keeps it: it decides on what holds when it looks).
        self._cancel_unheld_check()
        # The charger is unloaded (a reload, a removal): its failing-decisions issue and timer go with it.
        self._failure_repairs.clear()
        # A change of the core's session still waiting for its debounced save, or decided while this shutdown waited
        # for the lock (`_shut_down` is set before it, and no decision saves once it is).
        self._cancel_session_save()
        await self._async_save_changed()
        await self._async_save_handback_facts()
        await self._runner.coverage.async_flush()
        self._cancel_stop_retry()
        self._cancel_stop_check(reset=True)
        self._cancel_owed()
        self._cancel_setting_retry()
        self._cancel_person_hold_retry()
        self._cancel_phase_confirm()
        # A pause around a phase switch stays stored: the restart takes it up (`_restore_phase_pause`).
        self._cancel_phase_pause()
        # A top-off's deadline stays stored: the next start resumes it or ends it.
        self._cancel_top_off_timers()
        # State-change subscriptions are local callbacks too: nothing may be decided or called
        # once this controller is gone.
        self._async_disarm_target_listener()
        self._cancel_estimate_check_timer()
        self._async_disarm_charge_state_listener()
        self._async_disarm_progress_listener()
        self._car_plug.shutdown()
        self.adapter.cancel_pending_reads()
        # Terminal and silent: an unexpired grace period must not produce an advisory about a
        # charger nobody is observing.
        self._charge_progress.shutdown()

    async def async_flush_session(self) -> None:
        """Home Assistant stops (`__init__._async_stop`): it unloads no entry, so `async_shutdown` never runs. A change of
        the core's session still waiting for its debounced save is saved now, and the core's coverage tally."""
        self._cancel_session_save()
        await self._async_save_changed()
        await self._async_save_handback_facts()
        await self._runner.coverage.async_flush()

    async def _integration_version(self) -> str | None:
        """This integration's version, which names a coverage tally begun now (`None` when it cannot be read)."""
        try:
            version = await async_manifest_version(self.hass)
        except Exception:  # noqa: BLE001 - the tally only names it
            _LOGGER.debug("integration_version: ignored failure (the tally only names it)", exc_info=True)
            return None
        return None if version is None else str(version)

    def _async_spawn(self, work: Any, what: str) -> None:
        """Run one decision a timer or a report made, as a task whose failure is logged, not raised into
        Home Assistant's loop: a stop the charger did not execute keeps the charge as it was, and the
        next report or timer decides again."""
        self.hass.async_create_task(self._async_logged(work, what))

    async def _async_logged(self, work: Any, what: str) -> None:
        try:
            await work
        except Exception as err:  # noqa: BLE001 - logged; the charge stays as it was
            _LOGGER.warning("SpotNav charger %s: %s failed: %s: %s", self.entry_id, what, type(err).__name__, err)
            _LOGGER.debug("SpotNav charger %s: %s failed", self.entry_id, what, exc_info=True)

    def _cancel_timers(self) -> None:
        for cancel in self._timer_cancels:
            cancel()
        self._timer_cancels.clear()
        # The plan's timers go (a plan replaced or dropped, a re-arm, a shutdown): so does a window start's retry.
        self._cancel_start_retry()
