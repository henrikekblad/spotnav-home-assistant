"""The charging controller's record: what it saves (`_async_save`, the one writer), what a save keeps beside the core's
session, the debounced save of a change of the session, and what the charger's hand-back reads."""

from __future__ import annotations

import logging
from dataclasses import asdict, replace
from typing import Any, TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.util import dt as dt_util

from ..chargers.adapter import PRE_SPOTNAV_CURRENT_STORE_KEY
from ..phase_switching import STORE_KEY as PHASE_SWITCHING_STORE_KEY
from ..ownership_state import OWN_STOP_STORE_KEY
from ...core import events as core_events
from ...core.ownership import owner_as_sent
from ...core.replay import CLOCK_TOLERANCE_S
from ...core.session import ChargeSession, OWNER_CHARGER_SELF, OWNER_NONE, SessionError, STORED_VERSION
from ...core.migration import car_ended_from_keys
from .const import (
    OVERLOAD_STOPPED_STORE_KEY,
    RATE_LIMITED_STOP_STORE_KEY,
    SESSION_ORDER_KEY,
    SESSION_SAVE_DELAY_S,
    SESSION_STORE_KEY,
    SWITCHED_CURRENT_STORE_KEY,
)
from .records import _earlier_keys_newer

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object

_LOGGER = logging.getLogger(__name__)


class Record(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    def _handback_facts(self) -> tuple[Any, ...]:
        """What the charger's hand-back reads from the record (`charger_handback.py`), as one comparable value."""
        pre = self.adapter.pre_current
        # Whether the charger has learnt to rest is in the adapter's memory: the hand-back stops a charger at rest.
        return (self._own_stop, None if pre is None else (pre.recorded, pre.amps), self.adapter.rests)

    async def _async_save_handback_facts(self) -> None:
        """At a shutdown or Home Assistant's stop: save the record when what the hand-back reads changed since the last
        save, so a charger removed right after (its unload saves, then the removal reads) is handed back as it was."""
        if self._restored and self._handback_facts() != self._saved_handback:
            await self._async_save_quietly()

    async def async_save_record(self) -> None:
        """Save this charger's record as it stands (a key an older release stored is dropped by it)."""
        async with self._lock:
            await self._async_save_quietly()

    async def _async_save_quietly(self) -> None:
        """`_async_save`, logging a failure instead of raising it: the record is a safeguard, never a reason to fail."""
        try:
            await self._async_save()
        except Exception as err:  # noqa: BLE001 - the flag is a safeguard, never a reason to fail
            _LOGGER.warning(
                "SpotNav charger %s: saving the charger record failed: %s: %s", self.entry_id, type(err).__name__, err
            )
            _LOGGER.debug("SpotNav charger %s: saving the charger record failed", self.entry_id, exc_info=True)

    def _memory_signature(self) -> tuple[Any, ...]:
        """The facts `_save_memory_soon` keeps saved, as one comparable value."""
        return (
            self._balancing.paused,
            self._balancing.charge,
            self._hold_state.held,
            self._hold_state.overridden,
            self._owner_origin,
            self._is_plan_charge,
            tuple(sorted(self.adapter.memory().items())),
            self._phases.to_store(),
            self._switched.signature(),
            self._own_stop,
            self._rate_limited_stop_at,
            self._overload_stopped,
            None if (pre := self.adapter.pre_current) is None else (pre.recorded, pre.amps),
            # Last: `_persist_session` compares it alone.
            self._car_ended_signature(),
        )

    def _car_ended_signature(self) -> tuple[Any, ...]:
        """The car-ended record as `_memory_signature` keeps it saved."""
        record = self._car_ended
        wait = None if record.wait is None else tuple(sorted(record.wait.items()))
        return (record.at, record.soc, record.vehicle, wait)

    def _save_memory_soon(self) -> None:
        """Save the record soon when one of the facts a restart must not forget changed outside a save of
        its own (a balancing pause, its stop for an overload, the hold, a charge seen ending by itself, an Easee pause
        of ours)."""
        if not self._restored or self._memory_signature() == self._saved_memory:
            return
        self._async_spawn(self._async_save_memory(), "saving the charger's memory")

    async def _async_save_memory(self) -> None:
        async with self._lock:
            if self._memory_signature() != self._saved_memory:
                await self._async_save_quietly()

    async def _async_save(self) -> None:
        """The one writer of the charger's record: the core's session (`SESSION_STORE_KEY`) with the rest of the
        charger's state, as they are now. Prepared at once (nothing awaits before the write), so it may run off the
        operation lock: a save that begins later writes later. A session that cannot be stored now drops the record
        rather than keep one older than the rest: a restart then reads no owner (nobody's charge, or the charger's own
        when it charges), so SpotNav undoes nothing it cannot show was its own."""
        if self._record_retired:
            return
        signature = self._memory_signature()
        record = self._store_record()
        session = self._session_record()
        if session is not None:
            record[SESSION_STORE_KEY] = session[1]
        handback = self._handback_facts()
        await self._store.async_save(record)
        self._saved_memory = signature
        self._saved_handback = handback
        self._session_saved = None if session is None else session[0]
        if session is not None:
            self._cancel_session_save()

    async def _async_save_changed(self) -> None:
        """Save (`_async_save`, never raising) when the core's session differs from the one saved last: an owner's or
        the person intent's change, a debounced change, a shutdown, Home Assistant's stop. Never behind the operation
        lock, so it delays no decision."""
        session = self._session_record()
        if session is not None and session[0] == self._session_saved:
            return
        await self._async_save_quietly()

    def _store_record(self) -> dict[str, Any]:
        """The charger's state beside the core's session, as saved."""
        record: dict[str, Any] = {
            "plan": asdict(self.plan) if self.plan else None,
            "requested_current_a": self._requested_current_a,
            "plugged_in_at": None if self._plugged_in_at is None else self._plugged_in_at.isoformat(),
            # Written only by the target-stop path. A window ending normally and an explicit cancel
            # record nothing here (`async_stop` does not touch this key).
            "target_stop": self._target_stop,
            # The deadline of a top-off that runs past the last window, else `None`.
            "top_off_until": None if self._top_off_until is None else self._top_off_until.isoformat(),
            # What the start/stop path remembers (an Easee pause of ours).
            "adapter_memory": self.adapter.memory(),
            "solar_credit_backoff": {
                "until": None if self._credit_backoff_until is None else self._credit_backoff_until.isoformat(),
                "next_s": self._credit_backoff_next_s,
            },
            "solar_car_ended": self._solar_car_ended,
        }
        phases = self._phases.to_store()
        if phases is not None:
            # Only while there is something to keep: a charger that never switched keeps exactly its old record.
            record[PHASE_SWITCHING_STORE_KEY] = phases
        switched = self._switched.to_store()
        if switched is not None:
            # Only once something is learned: a charger whose current is set keeps exactly its old record.
            record[SWITCHED_CURRENT_STORE_KEY] = switched
        # For the charger's hand-back when its entry is deleted (`charger_handback.py`).
        record[OWN_STOP_STORE_KEY] = self._own_stop
        if self._rate_limited_stop_at is not None:
            # Only once there was one: a charger never so stopped keeps exactly its old record.
            record[RATE_LIMITED_STOP_STORE_KEY] = self._rate_limited_stop_at.isoformat()
        if self._overload_stopped:
            # Only while it holds: a charger never stopped for an overload keeps exactly its old record.
            record[OVERLOAD_STOPPED_STORE_KEY] = True
        if self.adapter.pre_current is not None:
            record[PRE_SPOTNAV_CURRENT_STORE_KEY] = self.adapter.pre_current.to_store()
        return record

    # ------------------------------------------------------------------ the core's stored session

    def _session_record(self, session: ChargeSession | None = None) -> tuple[ChargeSession, dict[str, Any]] | None:
        """The core's session (`session`, else the runner's) as a restart reads it back, and as stored. A start or a
        stop of ours that went out in the feed still open is saved as the owner it makes (`core.ownership.owner_as_sent`):
        its result is decided at that feed's end, and a restart before then reads the charge as the command made it. `None` when the session could not be stored."""
        try:
            current = self._runner.session if session is None else session
            stored = current.stored()
            owner = owner_as_sent(current, self._command_unfed)
            if owner != stored.owner:
                stored = stored.with_changes(owner=owner)
            return stored, stored.to_store()
        except Exception:  # noqa: BLE001 - the record is a safeguard, never a reason to fail a save
            _LOGGER.debug("SpotNav charger %s: the charge session could not be stored", self.entry_id, exc_info=True)
            return None

    def _stored_session(self, saved: dict[str, Any] | None) -> tuple[ChargeSession | None, bool]:
        """The core's session as stored (`None`: none, or none it can read), and whether the ownership keys are to be
        migrated into its record (one is missing, of a version it does not know, or an earlier build's whose order marks
        say the keys were written after it). A record with no keys migrates to nobody's charge."""
        raw = saved.get(SESSION_STORE_KEY) if saved else None
        if raw is None:
            return None, bool(saved)
        version = raw.get("version") if isinstance(raw, dict) else None
        if isinstance(version, int) and version > STORED_VERSION:
            # Written by a later release (this one was rolled back to): its record is not ours to read; whatever
            # ownership keys the record carries are, as at a migration. Expected, so no failure.
            _LOGGER.debug(
                "SpotNav charger %s: the stored session is version %s, from a later release; read from the keys",
                self.entry_id,
                version,
            )
            return None, True
        if _earlier_keys_newer(saved.get(SESSION_ORDER_KEY)):
            # An earlier build read the keys over such a record; so does this one, once, and writes its own. The
            # person intent comes from the settings store then, as at every migration (that build took the record's);
            # they differ only after a crash between a person's Start's own save and the store's pause.
            return None, True
        try:
            return ChargeSession.from_store(raw), False
        except SessionError as err:
            # Read from the ownership keys, if any, not silently (a warning once, a count, Repairs when failures repeat).
            self._runner.failed("stored_session", core_events.Restart.kind, err)
            return None, True

    def _car_ended_from_keys(self, saved: dict[str, Any] | None, stored: ChargeSession) -> ChargeSession:
        """The first restart after an upgrade from a version 1 record, which kept only when the car ended: the
        `car_ended_*` keys a 2.x release wrote beside it hold the rest of that record (the level read then, the car, what the
        plan waits for). Taken from them when they are of the same end (their instant within `CLOCK_TOLERANCE_S` of
        the record's); a record of another end keeps only its instant, and the keys are not read for it."""
        raw = saved.get(SESSION_STORE_KEY) if saved else None
        record = stored.car_ended
        keys = car_ended_from_keys(saved or {})
        if not isinstance(raw, dict) or raw.get("version") != 1 or record is None or keys is None:
            return stored
        if abs((keys.at - record.at).total_seconds()) > CLOCK_TOLERANCE_S:
            return stored
        return stored.with_changes(car_ended=replace(keys, at=record.at))

    def _persist_session(self, session: ChargeSession) -> None:
        """The core decided (`SessionRunner`, only when it drives). A session whose stored record changed is saved
        by the first decision at least `SESSION_SAVE_DELAY_S` after the change (with whatever else changed by then),
        by any other save (`_async_save`, the one writer), or at shutdown: a report that changes nothing stored
        writes nothing, and many changes in a row are one save. A change of the owner or of the person intent is saved at once (a task, off
        the decision's own path): Home Assistant's stop unloads no entry, so nothing later may be counted on to save
        it."""
        if not self._restored or self._shut_down:
            return
        if self._saved_memory is not None and self._car_ended_signature() != self._saved_memory[-1]:
            # The core's car-ended record changed (the car's end, a level read since, a plug-in, an unplug, a person's
            # Start): saved soon with the rest.
            self._save_memory_soon()
        record = self._session_record(session)
        if record is None:
            return
        stored = record[0]
        if stored == self._session_saved:
            self._session_dirty_since = None
            return
        if self._ownership_changed(stored):
            self._session_dirty_since = None
            self._async_spawn(self._async_save_changed(), "saving the charge session")
            return
        now = dt_util.utcnow()
        since = self._session_dirty_since
        if since is None or since > now:
            # A change since a stamp after now (the clock stepped back) waits its delay from now, not for the clock.
            self._session_dirty_since = now
        elif (now - since).total_seconds() >= SESSION_SAVE_DELAY_S:
            self._session_dirty_since = None
            self._async_spawn(self._async_save_changed(), "saving the charge session")

    def _owner_settled(self) -> None:
        """No feed is open any more (`SessionRunner`): what a start or stop did is the session's from now on
        (`_command_unfed`). An owner other than the one readers were last told (a decision at
        the feed's end, after its own `_notify`, or one that told them nothing) is told now, soon and not inline,
        since `_notify` opens a feed of its own."""
        self._command_unfed = None
        if not self._restored or self._shut_down or self._core_owner == self._owner_told:
            return
        self._owner_told = self._core_owner
        self.hass.loop.call_soon(self._notify_after_owner)

    @callback
    def _notify_after_owner(self) -> None:
        """Readers are told an owner the core decided (`_owner_settled`), unless this controller has shut down."""
        if not self._shut_down:
            self._notify()

    def _ownership_changed(self, stored: ChargeSession) -> bool:
        """Whether `stored` names another owner or another person intent than the record saved last. The charger's own
        charge and nobody's are one at a restart (it is seen again then), so a charger reporting on and off is no
        such change."""
        saved = self._session_saved if self._session_saved is not None else ChargeSession()
        if (stored.manual, stored.span_pause) != (saved.manual, saved.span_pause):
            return True
        unseen = {OWNER_NONE, OWNER_CHARGER_SELF}
        return stored.owner != saved.owner and not {stored.owner, saved.owner} <= unseen

    def _cancel_session_save(self) -> bool:
        """Forget a change of the core's session still waiting to be saved; whether one was waiting."""
        waiting = self._session_dirty_since is not None
        self._session_dirty_since = None
        return waiting
