"""Each charger's damper, step guard and yield stepper: when a reading was taken, the stepper fed one observation per
step with the import target's ceiling, its verdict as the target allows it, and what it last said for the
diagnostics."""

from __future__ import annotations

import logging
import math
from dataclasses import replace
from typing import Any, cast

from homeassistant.util import dt as dt_util

from ...const import (
    CONF_CHARGER_ENTRY_IDS,
    CONF_MAIN_FUSE_A,
    CONF_PHASE_WIRING,
    CONF_YIELD_STEPPING_ENABLED,
    REGULATOR_DEADBAND_A,
    REGULATOR_DWELL_S,
    yield_ceiling_a,
    DEFAULT_YIELD_STEPPING_ENABLED,
    SOLAR_PRIORITY_CAR_FIRST,
)
from ..priority import solar_priority
from ...execution.yield_stepping import YieldConfig, YieldObservation, YieldStepper, YieldVerdict
from ..regulator_damping import RegulatorDamper
from ..step_guard import StepGuard
from ..regulator import RegulatorDecision
from ..site_capacity import PhaseName, PHASES, SiteCapacityResult
from .const import IMPORT_TARGET_REASONS

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class Stepping:
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _step_guard_for(self, charger_entry_id: str) -> StepGuard:
        """This charger's `StepGuard`, created on first use."""
        guard = self._step_guards.get(charger_entry_id)
        if guard is None:
            guard = self._step_guards[charger_entry_id] = StepGuard()
        return guard

    @staticmethod
    def _site_read_at(fresh: SiteCapacityResult) -> float | None:
        """When the newest of the site's phase readings was taken (epoch seconds), or `None`."""
        ages = [age for age in fresh.phase_signed_active_power_age_s.values() if age is not None]
        if not ages:
            return None
        return dt_util.utcnow().timestamp() - min(ages)

    def _phase_read_at(self, fresh: SiteCapacityResult, phase: PhaseName | None) -> float | None:
        """When this phase's own reading was taken (epoch seconds): the `last_reported` of the entity it is read from
        (`_active_power_last_reported`: a direct site's current entity, a derived site's power entity), the one time
        every pass agrees on, so one reading is known again as the same one (`StepGuard.cut_on_reading`); else
        reckoned back from its age, its signed power's where the site has one, else its measured current's (a direct
        site whose currents carry no sign has no signed power); `None` unknown. Without a phase, the site's newest
        reading (`_site_read_at`)."""
        if phase is None:
            return self._site_read_at(fresh)
        reported = self._active_power_last_reported(phase)
        if reported is not None:
            return reported.timestamp()
        age = fresh.phase_signed_active_power_age_s.get(phase)
        if age is None:
            age = fresh.phase_age_s.get(phase)
        if age is None:
            return None
        return dt_util.utcnow().timestamp() - age

    def _phases_read_at(self, fresh: SiteCapacityResult) -> dict[PhaseName, float | None]:
        """When each phase's own reading was taken (`_phase_read_at`), epoch seconds."""
        return {phase: self._phase_read_at(fresh, phase) for phase in PHASES}

    @staticmethod
    def _charger_read_at(decision: RegulatorDecision) -> float | None:
        """When the oldest of the charger's own phase readings the decision used was taken, or `None`."""
        ages = [basis.measured_current_age_s for basis in decision.basis.values()]
        if not ages or any(age is None for age in ages):
            return None
        return dt_util.utcnow().timestamp() - max(ages)

    def _damper_for(self, charger_entry_id: str) -> RegulatorDamper:
        """This charger's damping state, created on first use with the fixed deadband and dwell.
        Per charger because the rule depends on that charger's own history.
        """
        damper = self._dampers.get(charger_entry_id)
        if damper is None:
            damper = RegulatorDamper(deadband_a=REGULATOR_DEADBAND_A, dwell_s=REGULATOR_DWELL_S)
            self._dampers[charger_entry_id] = damper
        return damper

    def _last_written_a(self, charger_entry_id: str) -> float | None:
        """What the regulator last wrote to this charger (`RegulatorDamper.last_written_a`), `None` while it has no
        damper yet: a read, which never creates one (`_damper_for` is for the paths that write)."""
        damper = self._dampers.get(charger_entry_id)
        return None if damper is None else damper.last_written_a

    def _yield_stepper_for(self, charger_entry_id: str) -> YieldStepper:
        """This charger's `YieldStepper`, created on first use. `ceiling_a` is the fixed multiple of the
        main fuse (`yield_ceiling_a`), `min_current_a` from the charger's wiring (as for the regulator).
        """
        stepper = self._yield_steppers.get(charger_entry_id)
        if stepper is None:
            main_fuse_a = self.config.get(CONF_MAIN_FUSE_A)
            stepper = YieldStepper(
                YieldConfig(
                    ceiling_a=yield_ceiling_a(float(main_fuse_a)) if main_fuse_a is not None else 0.0,
                    # Above the fuse only on a battery whose yield is verified on this site.
                    unverified_ceiling_a=float(main_fuse_a) if main_fuse_a is not None else 0.0,
                    min_current_a=self._min_current_a(charger_entry_id),
                    real_excess_a=REGULATOR_DEADBAND_A,
                )
            )
            self._yield_steppers[charger_entry_id] = stepper
        return stepper

    def _consult_yield_stepper(
        self,
        *,
        charger_entry_id: str,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        assigned_a: float | None,
    ) -> YieldVerdict:
        """Feed this charger's `YieldStepper` one fresh observation and return its verdict.

        Callers have already confirmed the gates. `phases` is `decision.basis`'s keys (non-empty,
        since `applyability_failure` refuses an empty basis). `site_current_a` comes from the fresh
        calculation; `delivered_current_a` is re-read live from the charger's measured-current
        source and is `None` per phase when none is configured, so the stepper passes through.
        """
        stepper = self._yield_stepper_for(charger_entry_id)
        phases = tuple(decision.basis.keys())
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(
            charger_entry_id
        ) or {}
        delivered = self._read_charger_measured_current(wiring)
        if delivered is None:
            delivered_current_a: dict[PhaseName, float | None] = {
                phase: None for phase in phases
            }
        else:
            delivered_current_a = {
                phase: delivered.get(phase).value for phase in phases
            }
        site_current_a = {phase: fresh.measured_phase_current_a.get(phase) for phase in phases}
        # Every basis entry carries the same `requested_current_a`, so any one is this charger's.
        requested_a = next(iter(decision.basis.values())).requested_current_a
        battery = self.battery_aggregate_power()
        battery_power_w = (
            battery.value if battery is not None and battery.problem is None else None
        )
        # The limit per phase: what is measured plus the uncredited margin (fuse less safety margin), and no more than
        # the import target leaves the car (`_target_ceiling_a`): the site as it is, with the car at that ceiling.
        target_a = self._target_ceiling_a(charger_entry_id)
        if target_a is not None:
            requested_a = min(requested_a, max(target_a, float(decision.proposed_current_a or 0.0)))
        limit_a: dict[PhaseName, float | None] = {}
        for phase in phases:
            measured = fresh.measured_phase_current_a.get(phase)
            margin = fresh.measured_margin_a.get(phase)
            limit_a[phase] = None if measured is None or margin is None else measured + margin
            car_a = delivered_current_a.get(phase)
            if target_a is not None and limit_a[phase] is not None and measured is not None and car_a is not None:
                limit_a[phase] = min(cast(float, limit_a[phase]), measured - car_a + target_a)
        observation = YieldObservation(
            now=self._yield_now(),
            site_current_a=site_current_a,
            delivered_current_a=delivered_current_a,
            phases=phases,
            battery_charge_a=self._battery_charge_a(fresh, phases),
            battery_power_w=battery_power_w,
            battery_fresh=self._fresh_battery_w() is not None,
            limit_a=limit_a,
            voltage_v=self._held_band_voltages_v(fresh),
            credit_allowed=(
                solar_priority(self.config) == SOLAR_PRIORITY_CAR_FIRST
            ),
        )
        return stepper.observe(decision.proposed_current_a, requested_a, assigned_a, observation)

    def _restores_target_lowering(
        self, charger_entry_id: str, proposed: float | None, previous_setpoint: float | None
    ) -> bool:
        """Whether a raise only gives back what the target itself lowered this charger by this hour: no higher than the
        most it held it to this hour (`_target_last_cap`)."""
        budget = self._target_budget
        held = self._target_last_cap.get(charger_entry_id)
        return (
            budget is not None
            and held is not None
            and held[0] == budget.hour_start
            and proposed is not None
            and previous_setpoint is not None
            and previous_setpoint < proposed <= held[1]
        )

    @staticmethod
    def _target_lowering(decision: RegulatorDecision, previous_setpoint: float | None) -> bool:
        """Whether `decision` is the import target lowering the charger below what was last written to it: a decision
        the target made that gives the charger more than it has (the fuse would give it more still) is a raise."""
        proposed = decision.proposed_current_a
        return (
            decision.reason in IMPORT_TARGET_REASONS
            and proposed is not None
            and previous_setpoint is not None
            and proposed < previous_setpoint
        )

    def _yield_verdict_under_target(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        verdict: YieldVerdict,
        previous_setpoint: float | None,
    ) -> YieldVerdict | None:
        """Yield stepping's verdict as the import target allows it (`None`: the raw proposal goes as it is).

        A lowering the target made (`_target_lowering`) is the target's: no hold of the stepper's keeps it back, and
        only a write of the stepper's that is lower still is taken. Otherwise a verdict is touched only where it writes
        more than the raw proposal: such a step never goes above what the target leaves the charger
        (`_target_ceiling_a`), taken at it, or not at all where that is no step up. A verdict that writes less than the
        proposal (a revert, a step back) is always kept. The fuse is untouched either way: each only gives the charger
        less than the stepper would."""
        proposed = decision.proposed_current_a
        if self._target_lowering(decision, previous_setpoint):
            if (
                verdict.action == "write"
                and verdict.current_a is not None
                and proposed is not None
                and verdict.current_a < proposed
            ):
                return verdict
            return None
        if verdict.action != "write" or verdict.current_a is None or proposed is None or verdict.current_a <= proposed:
            return verdict
        ceiling = self._target_ceiling_a(charger_entry_id)
        if ceiling is None or verdict.current_a <= ceiling:
            return verdict
        stepped = float(math.floor(ceiling))
        if stepped <= proposed or stepped < self._min_current_a(charger_entry_id):
            return None
        return replace(verdict, current_a=stepped, reaches_request=False)

    @staticmethod
    def _battery_charge_a(
        fresh: SiteCapacityResult, phases: tuple[PhaseName, ...]
    ) -> float | None:
        """The battery's charge current per phase, the smallest across the charger's phases: the
        diagnostic estimate's headroom gain over the measured margin (`site/site_capacity.py`),
        `None` when the battery is not charging or no phase has a usable estimate.
        """
        gains: list[float] = []
        for phase in phases:
            estimate = fresh.estimated_headroom_if_battery_yields_a.get(phase)
            margin = fresh.measured_margin_a.get(phase)
            if estimate is None or margin is None:
                return None
            gains.append(max(0.0, estimate - margin))
        return min(gains) if gains else None

    def _record_yield_stepping_verdict(
        self, charger_entry_id: str, verdict: YieldVerdict
    ) -> None:
        """Remember the latest verdict for the `yield_stepping` diagnostic attribute; never read
        back into a decision.
        """
        self._yield_stepping_last[charger_entry_id] = {
            "state": verdict.state,
            "y": verdict.y,
            "y_age_s": verdict.y_age_s,
            "reference_a": dict(verdict.reference_a),
            "action": verdict.action,
            "reason": verdict.reason,
            "battery_verified": verdict.battery_verified,
            "battery_credit_a": verdict.battery_credit_a,
        }

    def _log_yield_stepping_transition(
        self, charger_entry_id: str, verdict: YieldVerdict, fresh: SiteCapacityResult
    ) -> None:
        """Debug-log once per change (like `_log_active_control_outcome`). `YIELD_STEPPING` is a
        greppable token; the site current is included because `y` is defined from it.
        """
        signature: tuple[Any, ...] = (verdict.action, verdict.reason, verdict.state)
        if self._logged_yield_stepping.get(charger_entry_id) == signature:
            return
        self._logged_yield_stepping[charger_entry_id] = signature
        _LOGGER.debug(
            "YIELD_STEPPING site %s charger %s action=%s reason=%s state=%s y=%s "
            "site_current_a=%s",
            self.entry_id,
            charger_entry_id,
            verdict.action,
            verdict.reason,
            verdict.state,
            verdict.y,
            dict(fresh.measured_phase_current_a),
        )

    @property
    def yield_stepping_snapshot(self) -> dict[str, dict[str, Any]]:
        """Per-charger yield-stepping diagnostics for the site sensor's `yield_stepping` attribute.

        Present for every associated charger even when the option is off. `enabled` is read live;
        the rest is the last verdict, or "unknown" defaults if none yet.
        """
        enabled = bool(self.config.get(CONF_YIELD_STEPPING_ENABLED, DEFAULT_YIELD_STEPPING_ENABLED))
        charger_entry_ids: list[str] = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        snapshot: dict[str, dict[str, Any]] = {}
        for charger_entry_id in charger_entry_ids:
            last = self._yield_stepping_last.get(charger_entry_id)
            snapshot[charger_entry_id] = {
                "enabled": enabled,
                "state": last["state"] if last else "unknown",
                "y": last["y"] if last else None,
                "y_age_s": last["y_age_s"] if last else None,
                "reference_a": last["reference_a"] if last else {},
                "action": last["action"] if last else None,
                "reason": last["reason"] if last else None,
                "battery_verified": bool(last["battery_verified"]) if last else False,
                "battery_credit_a": last["battery_credit_a"] if last else None,
            }
        return snapshot
