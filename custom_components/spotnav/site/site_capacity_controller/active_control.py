"""Active control turned on and off in place (off: every operation retired, each lowered charger restored, a charge held
back given back), and what it did, logged once per change and kept in the decision log."""

from __future__ import annotations

import logging
from typing import Any, Literal, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ...const import CONF_ACTIVE_CONTROL_ENABLED, CONF_CHARGER_ENTRY_IDS, CONF_PHASE_WIRING
from ...execution.controller import CurrentRestore, RESTORE_FAILED, RESTORE_NOT_NEEDED, RESTORE_RESTORED
from ...execution.yield_stepping import YieldVerdict
from ...runtime import charger_data, controller_for
from ..regulator import RegulatorDecision
from ..site_capacity import ACTIVE_CONTROL_READY, PhaseName, PHASES
from .const import (
    ENABLE_ALREADY, ENABLE_ENABLED, ENABLE_UNAVAILABLE, RESTORE_CHARGER_NOT_LOADED, RESTORE_MEMBERSHIP_CONFLICT,
)
from .decide.reasons import logged_reason
from .state import ChargerRestoreReport, RestoreReport, SiteControllerClosed
from .helpers import async_release_held_charges

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class ActiveControl(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _log_active_control_outcome(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        *,
        outcome: Literal["wrote", "held"],
        detail: str | None = None,
        detail_phase: PhaseName | None = None,
        setpoint: int | None = None,
        previous_setpoint: int | None = None,
        yield_verdict: YieldVerdict | None = None,
    ) -> None:
        """Log one line per charger per change, not per pass: a write at INFO, a held decision at DEBUG.

        The signature is the whole logged content, so an identical outcome is logged once. Every decision is also
        kept in the decision record (`_record_decision`); `detail` names the check that stopped a held one.
        """
        signature: tuple[Any, ...] = (
            outcome,
            detail,
            detail_phase,
            setpoint,
            previous_setpoint,
            decision.proposed_current_a,
            decision.reason,
            None if yield_verdict is None else yield_verdict.reason,
        )
        # The charger's own reading taken this pass for what is on it, if the "previous" told is that one.
        read_a = self._previous_read_a.pop(charger_entry_id, None)
        read = read_a is not None and previous_setpoint is not None and round(read_a) == previous_setpoint
        if self._logged_apply_outcomes.get(charger_entry_id) == signature:
            return
        self._logged_apply_outcomes[charger_entry_id] = signature
        # A raise on what the charger draws that gives it less than it was set to is told as the lowering it is.
        reason = logged_reason(
            decision.reason, decision.proposed_current_a, self._set_from_a(charger_entry_id, previous_setpoint)
        )
        self._record_decision(
            charger_entry_id,
            decision,
            outcome=outcome,
            detail=detail,
            detail_phase=detail_phase,
            setpoint=setpoint,
            previous_setpoint=previous_setpoint,
            yield_verdict=yield_verdict,
        )
        was = "none this session" if previous_setpoint is None else f"{previous_setpoint}A{' read' if read else ''}"
        if outcome == "wrote":
            _LOGGER.info(
                "SpotNav site %s active control: charger %s set to %sA (previous %s) "
                "damping=%s reason=%s limiting_phase=%s",
                self.entry_id,
                charger_entry_id,
                setpoint,
                was,
                detail,
                reason,
                decision.limiting_phase,
            )
            return
        # A held decision is in the decision record already (`_record_decision`), and its proposal changes with every
        # reading, so a new signature can come at each look: debug, not info.
        _LOGGER.debug(
            "SpotNav site %s active control: charger %s held at %s, would have written "
            "%sA -- stopped_by=%s%s reason=%s",
            self.entry_id,
            charger_entry_id,
            was,
            decision.proposed_current_a,
            detail,
            f" phase={detail_phase}" if detail_phase is not None else "",
            reason,
        )

    def _set_from_a(self, charger_entry_id: str, previous_setpoint: int | None) -> int | None:
        """What the charger was set to before this decision, as told in the log: `previous_setpoint` where the caller
        knows it (a write), else what its damper last wrote."""
        if previous_setpoint is not None:
            return previous_setpoint
        damper = self._dampers.get(charger_entry_id)
        last_written = None if damper is None else damper.last_written_a
        return None if last_written is None else round(last_written)

    def _record_decision(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        *,
        outcome: str,
        detail: str | None,
        detail_phase: PhaseName | None,
        setpoint: int | None,
        previous_setpoint: int | None,
        yield_verdict: YieldVerdict | None,
    ) -> None:
        """Append one entry to the decision log: when, from and to amps, why, which phase limited,
        the battery's power and the measured currents. Plain values only, so it serialises as is.
        """
        from_a = self._set_from_a(charger_entry_id, previous_setpoint)
        battery = self.battery_aggregate_power()
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(
            charger_entry_id
        ) or {}
        delivered = self._read_charger_measured_current(wiring)
        requested = next(
            (basis.requested_current_a for basis in decision.basis.values()), None
        )
        entry: dict[str, Any] = {
            "time": dt_util.utcnow().isoformat(),
            "charger_id": charger_entry_id,
            "outcome": outcome,
            "from_a": from_a,
            "to_a": setpoint,
            "proposed_a": decision.proposed_current_a,
            "requested_a": requested,
            "reason": logged_reason(decision.reason, decision.proposed_current_a, from_a),
            "detail": detail,
            "yield_reason": None if yield_verdict is None else yield_verdict.reason,
            "yield_state": None if yield_verdict is None else yield_verdict.state,
            "limiting_phase": detail_phase or decision.limiting_phase,
            "battery_power_w": None if battery is None else battery.value,
            "site_current_a": dict(self.result.measured_phase_current_a),
            # The battery's held band per phase on that reading, wider on a low measured voltage (`_held_bands_a`).
            "held_band_a": {phase: round(band, 3) for phase, band in self._held_bands_a(self.result).items()},
            "charger_current_a": (
                None
                if delivered is None
                else {phase: delivered.get(phase).value for phase in PHASES}
            ),
            # What a charger just started was credited with while its own reading lagged (`START_CREDIT_S`).
            "start_credit_a": dict(self._credited_a.get(charger_entry_id) or {}) or None,
            # What a charger was credited with after a raise its own reading did not show yet.
            "raise_credit_a": dict(self._raise_credited_a.get(charger_entry_id) or {}) or None,
        }
        self._decision_log.append(entry)
        # The charger's plug-in keeps it too, across restarts (`debug_day.ChargerDay`).
        data = charger_data(self.hass, charger_entry_id)
        day = None if data is None else data.debug_day
        if day is not None:
            day.note_regulator(entry)

    @property
    def regulator_decision_log(self) -> list[dict[str, Any]]:
        """A copy of this site's bounded decision log, oldest first. Generic on purpose: a list of
        plain dicts that any bundle or diagnostic can include as it is.
        """
        return [dict(entry) for entry in self._decision_log]

    @property
    def active_control_enabled(self) -> bool:
        """The person's opt-in as this running controller holds it -- the value every gate reads."""
        return bool(self.config.get(CONF_ACTIVE_CONTROL_ENABLED, False))

    def _reset_active_control_state(self) -> None:
        """Forget damping, yield-stepping state, its diagnostics and log memory, the record of what was written and
        when, the pauses that failed and the writes reserved; the observation side keeps running. Nothing from
        before a turn off is acted on after it is turned on again.
        """
        self._dampers.clear()
        self._step_guards.clear()
        self._yield_steppers.clear()
        self._battery_probes.clear()
        self._resume_ready_since.clear()
        self._resume_times.clear()
        self._resume_backoff_until.clear()
        self._start_credits.clear()
        self._credited_a.clear()
        self._raise_credits.clear()
        self._raise_credited_a.clear()
        self._failed_switched_pauses.clear()
        self._drawn_above.clear()
        self._previous_read_a.clear()
        self._unread_lowered_at.clear()
        self._unread_over_seen_at.clear()
        self._unread_stepped_on.clear()
        self._unread_held.clear()
        self._written_at.clear()
        self._regulated_writes.clear()
        self._start_reservations.clear()
        self._solar_write_reservations.clear()
        self._regulator_write_reservations.clear()
        self._cancel_probe_timer()
        self._yield_stepping_last.clear()
        self._logged_yield_stepping.clear()
        self._logged_apply_outcomes.clear()

    async def async_enable_active_control(self) -> str:
        """Turn active control on in place; returns `ENABLE_ENABLED`, `ENABLE_ALREADY` or
        `ENABLE_UNAVAILABLE`. Never writes to a charger.

        Requires the capability snapshot to report `active_available`. Starts from clean damping and
        yield state and an empty direction history, and recomputes without scheduling an apply pass;
        the first pass runs on the next ordinary trigger. Callers hold `transition_lock`.
        """
        if self._closed:
            raise SiteControllerClosed
        if self.active_control_enabled:
            return ENABLE_ALREADY
        if not ACTIVE_CONTROL_READY or not self.capability_snapshot.load_balancing.active_available:
            return ENABLE_UNAVAILABLE
        self._reset_active_control_state()
        for history in self._direction_history.values():
            history.clear()
        self.config[CONF_ACTIVE_CONTROL_ENABLED] = True
        self._recompute(schedule_apply=False)
        return ENABLE_ENABLED

    async def async_disable_active_control(self) -> RestoreReport:
        """Turn active control off in place and restore any current balancing lowered.

        Order: (1) flip the opt-in off so every gate refuses immediately; (2) cancel and await any
        in-flight apply pass (a write already dispatched is not assumed to have failed or succeeded;
        the restore reads the charger); (3) capture per-charger evidence of what was written, then
        drop damping and yield state; (4) restore each member charger through
        `ChargingController.async_restore_current`, one after another; (5) give back or forget a charge it held
        back (`async_release_held_charges`), which no regulator resumes any more; (6) notify listeners.

        A charger that cannot be restored is reported `failed` with a stable code; the opt-in stays
        off regardless. Callers hold `transition_lock`.
        """
        if self._closed:
            raise SiteControllerClosed
        was_enabled = self.active_control_enabled
        self.config[CONF_ACTIVE_CONTROL_ENABLED] = False
        # Every pass and every charger's operation in flight is cancelled and waited for (briefly), so no
        # write of theirs lands after the restore below.
        await self._async_retire_operations()
        evidence = {
            charger_entry_id: damper.last_written_a is not None
            for charger_entry_id, damper in self._dampers.items()
        }
        self._reset_active_control_state()
        if not was_enabled:
            # Already off: nothing could have been lowered.
            return RestoreReport(RESTORE_NOT_NEEDED, ())
        conflicted = {conflict.charger_entry_id for conflict in self.membership_conflicts}
        reports: list[ChargerRestoreReport] = []
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            lowered = evidence.get(charger_entry_id, False)
            charger_controller = controller_for(self.hass, charger_entry_id)
            if charger_controller is None:
                restore = CurrentRestore(
                    RESTORE_FAILED if lowered else RESTORE_NOT_NEEDED,
                    RESTORE_CHARGER_NOT_LOADED if lowered else None,
                    None,
                    None,
                )
            elif not self._is_commandable_charger(charger_controller):
                # Never written by the apply path, so nothing here to give back.
                restore = CurrentRestore(RESTORE_NOT_NEEDED, None, None, None)
            elif charger_entry_id in conflicted:
                # Ownership in doubt: never written to from here, restore included.
                restore = CurrentRestore(
                    RESTORE_FAILED if lowered else RESTORE_NOT_NEEDED,
                    RESTORE_MEMBERSHIP_CONFLICT if lowered else None,
                    None,
                    None,
                )
            else:
                restore = await charger_controller.async_restore_current(
                    lowered_by_balancing=lowered
                )
            reports.append(ChargerRestoreReport(charger_entry_id, restore))
            if restore.outcome != RESTORE_NOT_NEEDED:
                _LOGGER.info(
                    "SpotNav site %s active control turned off: charger %s restore %s "
                    "(from %s A to %s A, code %s)",
                    self.entry_id,
                    charger_entry_id,
                    restore.outcome,
                    restore.from_a,
                    restore.to_a,
                    restore.code,
                )
        # Load balancing governs these chargers no more, and nothing else would resume a charge it holds back.
        await async_release_held_charges(
            self.hass,
            [
                charger_entry_id
                for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []
                if charger_entry_id not in conflicted
            ],
        )
        outcomes = {report.restore.outcome for report in reports}
        if RESTORE_FAILED in outcomes:
            outcome = RESTORE_FAILED
        elif RESTORE_RESTORED in outcomes:
            outcome = RESTORE_RESTORED
        else:
            outcome = RESTORE_NOT_NEEDED
        self._notify()
        return RestoreReport(outcome, tuple(reports))
