"""The fuse between the timer's looks: each state change of the readings the site's measurement is made of (its
meter's phases, the chargers' measured currents, the battery's power, the plant's per-phase power) is checked, at
most once every `FUSE_GAP_S`, and a look is run at once where the running command must give way
(`executor.fuse_look_needed`: a hand-back under `RESTORE_HEADROOM_A`, a hold's peak cover, a grid charge whose clamp
fell under its rate). The look is the timer's own (`async_look`): nothing is written that the next timer look would
not have written, only sooner; a raise still waits its `RATE_UP_DWELL_S`, the day's write caps and a cloud recipe's
`min_change_s` still hold, and a check while a look runs (a write in flight) does nothing, since that look reads the
same meter. While a verification, a person's hardware test or a forced test action runs, a check only ever asks for
the hand-back: their steps count readings in the timer's looks, and their command is not the plan's slot the check
builds its inputs from. A look that left the executor's state as it was is not started again for the same why until
that state changes (the timer's looks go on).

A hand-back that is not done is watched too (`Executor.fuse_send_due`): one running, or one whose restore was given up.
Under a near fuse its look is run at once where it has something to send that the stop may hang on (a lost write sent
again, the roles written at once), within the executor's own bound (`FUSE_SENDS`, `FUSE_SEND_GAP_S`). Whether
it could send anything now is asked first (`Executor.fuse_may_send`: the state, the count and the gap), so a reading
within the gap, or after the sends are spent, builds no inputs.

What a reading costs the event loop: a timestamp and, while no check is due, nothing else; a check is a read of the
states the look itself reads, never a service call. A rate written by such a look is timed for the reaction margin
from the reading that asked for it (`reaction_watch`)."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Final

from homeassistant.core import Event, EventStateChangedData, callback
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from ..executor import fuse_look_needed
from ..executor.fuse_check import NEED_HAND_BACK

#: The least time between two checks (s); readings in between are taken together in the next one.
FUSE_GAP_S: Final = 1.0
#: A check waits this long after a reading (s): the site's own recompute of the reading (its `call_soon`) runs first.
FUSE_SETTLE_S: Final = 0.05


class FuseWatch:
    """The fuse between the timer's looks. A mixin of `BatteryControl`, on its state."""

    def _fuse_entities(self) -> list[str]:
        from ...site.phase_peaks import plant_phase_entities  # noqa: PLC0415 - the site imports this package

        found = set(self.site.measurement_entity_ids())
        plant = plant_phase_entities(self.site)
        if plant is not None:
            found.update(plant[0])
        return sorted(found)

    def _start_fuse_watch(self) -> None:
        """Listen to the site's readings (after the start, beside the timer). Never raises into the start."""
        self._stop_fuse_watch()
        try:
            entities = self._fuse_entities()
        except Exception:  # noqa: BLE001 - without it the timer's looks alone
            self._look_failed("fuse_watch")
            return
        if entities:
            self._fuse_cancel = async_track_state_change_event(self.hass, entities, self._on_fuse_reading)

    def _stop_fuse_watch(self) -> None:
        if self._fuse_cancel is not None:
            self._fuse_cancel()
            self._fuse_cancel = None
        if self._fuse_handle is not None:
            self._fuse_handle.cancel()
            self._fuse_handle = None

    @callback
    def _on_fuse_reading(self, event: Event[EventStateChangedData]) -> None:
        """A reading changed: a check after `FUSE_SETTLE_S`, no sooner than `FUSE_GAP_S` after the last one, all the
        readings until then taken together. Cheap: no state is read here."""
        if self._closed or self._halted or not self._started:
            return
        new = event.data.get("new_state")
        at = getattr(new, "last_updated", None) or dt_util.utcnow()
        if self._fuse_reading_at is None or at < self._fuse_reading_at:
            self._fuse_reading_at = at
        if self._fuse_handle is not None:
            return
        loop = self.hass.loop
        delay = max(FUSE_SETTLE_S, self._fuse_checked + FUSE_GAP_S - loop.time())
        self._fuse_handle = loop.call_later(delay, self._fuse_check)

    @callback
    def _fuse_check(self, now: datetime | None = None) -> str | None:
        """One check (see the module): why a look was started, `None` when none was. Never raises."""
        self._fuse_handle = None
        self._fuse_checked = self.hass.loop.time()
        reading_at, self._fuse_reading_at = self._fuse_reading_at, None
        if self._closed or self._halted or not self._started:
            return None
        executor = self.executor
        if executor is None:
            return None
        now = now or dt_util.now()
        # A running command, or a hand-back that a near fuse could make send something now: asked of the executor's
        # own state before anything of the site is read (most readings come while nothing is held).
        if executor.state.phase != "active" and not executor.fuse_may_send(now):
            return None
        try:
            power_kw, age_s = self._battery_power()
            self._observe_response(now, power_kw, age_s)
            if self._look_task is not None and not self._look_task.done() or self._lock.locked():
                return None  # a look runs (a write may be in flight): it reads the same meter
            control = executor.control
            spec = control.phase_control
            # A verification or test step holds its own command (a probe, a trial's slot): the plan's slot the
            # inputs are built from would read it as a charge to lower, and its readings are counted in looks.
            testing = self.trial is not None or (self.verification is not None and not self.verification.done)
            inputs = self.inputs(now, control)
            why = fuse_look_needed(
                executor.state, inputs,
                grid_targets=spec is not None and spec.target_kind == "grid", slow=control.slow or testing,
            )
            if why is None and executor.fuse_send_due(inputs):
                why = NEED_HAND_BACK
        except Exception:  # noqa: BLE001 - the timer's looks go on
            self._look_failed("fuse_check")
            return None
        if why is None:
            return None
        if self._fuse_noop is not None and self._fuse_noop == (why, executor.state):
            return None  # the last look for this why changed nothing: the timer's looks go on
        self.fuse_looks[why] = self.fuse_looks.get(why, 0) + 1
        self._fuse_trigger_at = reading_at if reading_at is not None and reading_at <= now else now
        self._look_task = self.hass.async_create_background_task(
            self._async_fuse_look(why, executor.state), f"spotnav_battery_control_fuse_look_{self.site.entry_id}"
        )
        return why

    async def _async_fuse_look(self, why: str, before: object) -> None:
        self._fuse_noop = None
        try:
            await self.async_look()
        finally:
            self._fuse_trigger_at = None
            executor = self.executor
            if executor is not None and executor.state == before:
                self._fuse_noop = (why, before)

    def _fuse_watch_block(self) -> dict[str, Any]:
        """For the diagnostics: whether the readings are watched and the looks they started, by why."""
        return {"watching": self._fuse_cancel is not None, "looks": dict(self.fuse_looks), "gap_s": FUSE_GAP_S}
