"""The active-control apply pass: queued once per recompute, it spawns each charger's step as that charger's own
operation (one at a time per charger, a skipped one decided again when its operation returns), routes each decision
(held, switch-only, a battery probe, a lost measurement, a decision on the magnitude, the regulator's own current)
and decides a regulated step (the resume and the probe first, the step guard, yield stepping, an overload's lowering
or the damper's write or hold)."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from dataclasses import replace
from typing import Any, cast, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ...const import CONF_MAX_AGE_S, CONF_YIELD_STEPPING_ENABLED, DEFAULT_MAX_AGE_S, DEFAULT_YIELD_STEPPING_ENABLED
from ...execution.yield_stepping import YieldVerdict
from ...runtime import controller_for
from ..regulator_damping import DampingDecision
from ..regulator import applyability_failure, DEFAULT_ZERO_MARGIN_W, is_import_overload, RegulatorDecision
from ..site_capacity import PhaseName, SiteCapacityResult
from .const import (
    DETAIL_HELD_BATTERY_AT_LIMIT, DETAIL_HELD_METER_TOO_SLOW, REASON_HELD_STILL_NO_RAISE, REASON_IMPORT_TARGET_HELD,
)
from .state import ChargerRoute, RegulatedStep, RegulationStart
from .decide.overload import (
    guard_taken,
    held_while_phases_settle,
    overload_target_a,
    raise_held_while_paused,
    route_by_decision,
    step_start,
    yield_judges_overload,
)
from .helpers import _must_lower, regulated_setpoint

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


def _must_lower_now(decisions: Mapping[str, RegulatorDecision], charger_entry_id: str) -> bool:
    """Whether this pass's decision for a charger is an overload's lowering (`_must_lower`)."""
    decision = decisions.get(charger_entry_id)
    return decision is not None and _must_lower(decision)


class Apply(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _schedule_apply_active_control(self) -> None:
        """Queue one apply pass unless one is queued and has not begun (it reads the latest decisions when it
        does). A pass that is waiting for its chargers' operations holds no other pass back: a charger whose
        operation still runs is skipped, and looked at again when that operation returns.
        """
        if self._closed or self._apply_pending:
            return
        self._apply_pending = True
        task = self.hass.async_create_task(
            self._async_apply_active_control(), f"spotnav site {self.entry_id} apply pass"
        )
        self._apply_task = task
        self._apply_passes.add(task)
        task.add_done_callback(self._apply_passes.discard)

    async def _async_apply_active_control(self) -> None:
        """Write this recompute's decisions to the chargers that opted in.

        The only place a regulator decision becomes a charger command; gated by
        `_active_control_allowed`. Per charger, in decision order:

        1. skip a charger that is not commandable (`_is_commandable_charger`);
        2. skip a decision with no proposed current (a refusal is never a silent keep);
        3. hold unless `applyability_failure` passes on freshly re-read measurements;
        4. if yield stepping is enabled, consult the `YieldStepper`:
           "hold" writes nothing, "write" replaces the proposal, "passthrough" keeps it (all pass
           `urgent` on);
        5. let the charger's `RegulatorDamper` decide between write and hold;
        6. round to whole amps (debug-logged when it changes the value) and call the charger's
           `_async_assign_current`.

        An import overload (`is_import_overload`: `MUST_LOWER_REASONS`, or the pause an overload was legalised to) passes every gate that is not about safety: a membership
        conflict, a slow meter, a resume or probe about to start, the step guard's holds, yield stepping's holds
        and steps, the band of a battery at the limit and the damper. Steps 1 and 3 still apply, a running battery
        probe still judges its car, and the lowering is written at once (`_async_apply_must_lower`), unless the
        battery's yield is verified on the site and the site is below the yield ceiling (the stepper then judges
        it as in 4).

        Outcomes are logged once per change (`_log_active_control_outcome`). This method knows
        nothing about why a decision says what it says; that is `site/regulator.py`.
        """
        self._apply_pending = False
        if not self._active_control_allowed() or self._closed:
            return
        decisions = dict(self.regulator_decisions)
        # A charger out of the overload ends the hold of its overload's lowering (`_ride_through_until`): a new overload
        # may wait for one write interval again.
        for charger_entry_id in [key for key in self._ride_through_until if not _must_lower_now(decisions, key)]:
            del self._ride_through_until[charger_entry_id]
        # A charger of doubtful ownership is not regulated, and nothing is regulated on a meter load balancing
        # reads that is fresh only now and then. Neither holds an import overload's lowering: less current is
        # safe whoever owns the charger, and the lowering is still re-checked on the fresh readings below.
        # Held proposals are still logged.
        held_detail: str | None = None
        if self.membership_conflicts:
            held_detail = "membership_conflict"
        elif self.load_balancing_slow_meters:
            held_detail = DETAIL_HELD_METER_TOO_SLOW
        if held_detail is not None:
            for charger_entry_id, decision in decisions.items():
                if decision.proposed_current_a is not None and not _must_lower(decision):
                    self._log_active_control_outcome(
                        charger_entry_id, decision, outcome="held", detail=held_detail
                    )
            decisions = {
                charger_entry_id: decision
                for charger_entry_id, decision in decisions.items()
                if _must_lower(decision)
            }
            if not decisions:
                return
        fresh = self._calculate()
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        margin_by_charger = self._most_restrictive_margin_by_charger(fresh)
        # Each charger's step runs as its own task: one charger's slow service call (a write, a resume's or a
        # probe's start through a cloud that takes its time to answer) never holds another charger's
        # must-lower write, in this pass or the next. Steps start in decision order; one step per charger.
        spawned: list[asyncio.Task[None]] = []
        for charger_entry_id, decision in decisions.items():
            if not self._active_control_allowed():
                break
            running = self._charger_ops.get(charger_entry_id)
            if running is not None and not running.done():
                # Its previous operation still runs: decided again as soon as that returns.
                self._skipped_while_busy.add(charger_entry_id)
                _LOGGER.debug(
                    "SpotNav site %s active control: charger %s skipped this pass, its previous command runs",
                    self.entry_id,
                    charger_entry_id,
                )
                continue
            task = self.hass.async_create_task(
                self._async_charger_step(charger_entry_id, decision, fresh, max_age_s, margin_by_charger),
                f"spotnav site {self.entry_id} step for {charger_entry_id}",
            )
            self._charger_ops[charger_entry_id] = task
            task.add_done_callback(
                lambda done, charger_entry_id=charger_entry_id: self._on_charger_op_done(charger_entry_id, done)
            )
            spawned.append(task)
        if not spawned:
            return
        # Awaited so that whoever awaits this pass sees its steps through; no later pass waits for it.
        try:
            await asyncio.wait(spawned)
        except asyncio.CancelledError:
            # A retired pass takes its steps with it: none is left running unowned.
            for task in spawned:
                task.cancel()
            raise
        await self._async_pause_fallbacks(decisions, fresh, max_age_s, margin_by_charger)

    async def _async_pause_fallbacks(
        self,
        decisions: Mapping[str, RegulatorDecision],
        fresh: SiteCapacityResult,
        max_age_s: float,
        margin_by_charger: dict[str, float | None],
    ) -> None:
        """A switch-only charger's pause that could not be sent in this pass: the chargers this pass held at their
        minimum for it (`RegulatorDecision.pause_if_switched_pause_fails`) on a phase it shares are paused instead,
        in this same pass. Their lowering to the minimum already went out; this only follows a failed command."""
        if not self._failed_switched_pauses:
            return
        failed = self._failed_switched_pauses
        self._failed_switched_pauses = []
        phases: set[PhaseName] = set()
        for _charger_entry_id, freed in failed:
            phases.update(freed)
        steps: list[asyncio.Task[None]] = []
        for charger_entry_id, decision in decisions.items():
            if not decision.pause_if_switched_pause_fails or not phases.intersection(decision.basis):
                continue
            if not self._active_control_allowed():
                break
            running = self._charger_ops.get(charger_entry_id)
            if running is not None and not running.done():
                continue
            pause = replace(
                decision,
                proposed_current_a=0.0,
                reason="paused_safe_current_below_charger_minimum",
                pause_if_switched_pause_fails=False,
            )
            _LOGGER.warning(
                "SpotNav site %s active control: a switch-only charger could not be paused; charger %s is paused instead",
                self.entry_id,
                charger_entry_id,
            )
            task = self.hass.async_create_task(
                self._async_charger_step(charger_entry_id, pause, fresh, max_age_s, margin_by_charger),
                f"spotnav site {self.entry_id} fallback pause for {charger_entry_id}",
            )
            self._charger_ops[charger_entry_id] = task
            task.add_done_callback(
                lambda done, charger_entry_id=charger_entry_id: self._on_charger_op_done(charger_entry_id, done)
            )
            steps.append(task)
        if steps:
            await asyncio.wait(steps)

    async def _async_charger_step(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
        margin_by_charger: dict[str, float | None],
    ) -> None:
        """One charger's step of a pass, as that charger's own task; its failure is its own."""
        try:
            await self._async_apply_to_charger(charger_entry_id, decision, fresh, max_age_s, margin_by_charger)
        except Exception:  # noqa: BLE001 - one charger's failure must not cost the others their writes
            self._log_charger_pass_failure(charger_entry_id)

    def _on_charger_op_done(self, charger_entry_id: str, task: asyncio.Task[None]) -> None:
        """A charger's operation ended: forget it, and if a pass skipped the charger meanwhile, decide again now
        on the latest decisions (a lower current that came up meanwhile goes out at once)."""
        if self._charger_ops.get(charger_entry_id) is task:
            del self._charger_ops[charger_entry_id]
        if charger_entry_id in self._skipped_while_busy:
            self._skipped_while_busy.discard(charger_entry_id)
            if not self._closed and not task.cancelled():
                self._schedule_apply_active_control()

    def _log_charger_pass_failure(self, charger_entry_id: str) -> None:
        _LOGGER.exception(
            "SpotNav site %s active control: charger %s failed; the pass goes on with the others",
            self.entry_id,
            charger_entry_id,
        )

    def _held_while_phases_settle(
        self, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision
    ) -> bool:
        """Whether this pass decides nothing on a charger whose phase switch settles (`ChargingController.
        phase_switch_settling`): no raise, no resume, no probe on a charge the charger itself interrupts. A
        must-lower (an import overload) and any lowering still act: a phase switch never holds back the fuse's
        protection."""
        if getattr(charger_controller, "phase_switch_settling", False) is not True:
            return False
        return held_while_phases_settle(
            settling=True, decision=decision, previous_setpoint=self._last_written_a(charger_entry_id)
        )

    async def _async_apply_to_charger(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
        margin_by_charger: dict[str, float | None],
    ) -> bool:
        """One charger's step of `_async_apply_active_control`, run as that charger's operation
        (`_async_charger_step`). `False` when active control was turned off meanwhile.

        Decide and write alternate in a fixed order, and nothing is decided across an await: the path is chosen
        (`_charger_route`) and taken (`_async_take_route`); a regulated step is prepared (`_regulation_start`), the
        resume and the battery probe are tried (awaited), and only then its current is decided
        (`_decide_regulated_step`) and written (`_async_take_regulated_step`)."""
        # Re-checked per charger: a pass admitted while active control was on must not
        # keep writing after it was turned off (see `async_disable_active_control`).
        if not self._active_control_allowed():
            return False
        charger_controller = controller_for(self.hass, charger_entry_id)
        if getattr(charger_controller, "hands_off", False) is True:
            # The car discharges through the charger (`ChargingController.hands_off`): it draws nothing from the grid,
            # and any command would end the discharge. Regulated again from the first pass after the discharge.
            _LOGGER.debug(
                "SpotNav site %s active control: charger %s left alone, the car discharges", self.entry_id, charger_entry_id
            )
            return True
        route = self._charger_route(charger_entry_id, charger_controller, decision, fresh, max_age_s)
        if route.kind != "regulate":
            await self._async_take_route(
                route, charger_entry_id, charger_controller, decision, fresh, max_age_s, margin_by_charger
            )
            return True
        start = self._regulation_start(charger_entry_id, charger_controller, decision, fresh)
        # A grid-charging battery that may give way to the car: start the car at its minimum as
        # a probe (only where nothing else would start it; see `site/battery_probe.py`). Never in place of a
        # lowering that is due; a charger the overload has already stopped may still be resumed or probed.
        if not start.lowering_due and await self._async_maybe_resume_paused_charge(
            charger_entry_id, charger_controller, start.decision, fresh, start.damper, start.previous_setpoint
        ):
            return True
        if not start.lowering_due and await self._async_maybe_start_battery_probe(
            charger_entry_id, charger_controller, start.decision, fresh, start.damper, start.previous_setpoint
        ):
            return True
        step = self._decide_regulated_step(charger_entry_id, charger_controller, start, fresh, margin_by_charger)
        return await self._async_take_regulated_step(
            charger_entry_id, charger_controller, start, step, fresh, margin_by_charger
        )

    def _charger_route(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
    ) -> ChargerRoute:
        """Which path this charger's step takes, the first that applies: a charger whose current is not set (a
        switch-only one, else held), a running battery probe, a lost measurement, a phase switch settling, no
        proposal, the lowering of a charger whose own reading cannot be used, a decision on the current's magnitude,
        the fresh readings re-checked; else the regulator's own current (`regulate`). Nothing is awaited here."""
        if not self._is_commandable_charger(charger_controller):
            if self._is_switch_only_charger(charger_controller):
                return ChargerRoute("switch_only")
            return ChargerRoute(
                "held",
                detail=(
                    "charger_not_commandable"
                    if charger_controller is not None
                    else "charger_not_loaded"
                ),
            )
        probe = self._battery_probes.get(charger_entry_id)
        if probe is not None and probe.probing:
            # A battery probe is running (or its stop is not confirmed yet): it alone judges
            # this charger until it is over, on the freshly read measurements. It is a safety judge of its
            # own, an import overload included: bounded by the fuse (`PROBE_MAX_FUSE_FACTOR`), by what the car
            # can explain and by its window, and ended by a hard stop (`_async_battery_probe_pass`).
            return ChargerRoute("battery_probe", probe=probe)
        lost = self._measurement_lost_due(charger_entry_id, fresh)
        if lost is not None and self._draws_above_minimum(charger_entry_id, charger_controller):
            return ChargerRoute("step_to_minimum", lost=lost)
        if self._held_while_phases_settle(charger_entry_id, charger_controller, decision):
            return ChargerRoute("held", detail="phase_switch_settling")
        by_decision = route_by_decision(
            decision,
            paused_by_balancing=charger_controller.paused_by_balancing,
        )
        if by_decision is not None:
            return ChargerRoute(by_decision)
        failure = applyability_failure(
            decision=decision,
            signed_active_power_w=fresh.phase_signed_active_power_w,
            signed_active_power_age_s=fresh.phase_signed_active_power_age_s,
            signed_active_power_reason=fresh.phase_signed_active_power_reason,
            max_age_s=max_age_s,
            zero_margin_w=DEFAULT_ZERO_MARGIN_W,
        )
        if failure is not None:
            return ChargerRoute("held", detail=failure.kind, detail_phase=failure.phase)
        return ChargerRoute("regulate")

    async def _async_take_route(
        self,
        route: ChargerRoute,
        charger_entry_id: str,
        charger_controller: Any,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
        margin_by_charger: dict[str, float | None],
    ) -> None:
        """Take a path `_charger_route` chose, other than `regulate`: log a hold, or hand the charger to the
        path's own step."""
        kind = route.kind
        if kind == "held":
            self._log_active_control_outcome(
                charger_entry_id, decision, outcome="held", detail=route.detail, detail_phase=route.detail_phase
            )
        elif kind == "switch_only":
            await self._async_apply_to_switch_only(charger_entry_id, charger_controller, decision, fresh, max_age_s)
        elif kind == "battery_probe":
            await self._async_battery_probe_pass(
                charger_entry_id, charger_controller, decision, fresh, route.probe
            )
        elif kind == "step_to_minimum":
            await self._async_step_to_minimum(charger_entry_id, charger_controller, decision, route.lost)
        elif kind == "resume_direction_unknown":
            # A charge an overload by |I| paused on a phase whose direction is not known: resumed as any balancing
            # pause is, within the room |I| leaves (a start needs no direction), never probed.
            damper = self._damper_for(charger_entry_id)
            await self._async_maybe_resume_paused_charge(
                charger_entry_id, charger_controller, decision, fresh, damper, damper.last_written_a
            )
        elif kind == "resume_or_probe_unusable":
            # A charger load balancing stopped is off by its own control, and an OCPP charger sends no meter
            # values then: its reading grows too old to decide a current on, but a stopped charger draws
            # nothing, and the resume and the probe judge the site's own readings. Without this the charge it
            # holds back is never tried again (the night of 2026-10-09).
            damper = self._damper_for(charger_entry_id)
            if not await self._async_maybe_resume_paused_charge(
                charger_entry_id, charger_controller, decision, fresh, damper, damper.last_written_a
            ):
                await self._async_maybe_start_battery_probe(
                    charger_entry_id, charger_controller, decision, fresh, damper, damper.last_written_a
                )
        elif kind == "unread_lowering":
            await self._async_apply_unread_lowering(charger_entry_id, charger_controller, decision, fresh, max_age_s)
        elif kind == "magnitude_lowering":
            await self._async_apply_magnitude_lowering(charger_entry_id, charger_controller, decision, fresh, max_age_s)
        elif kind == "magnitude_raise":
            await self._async_apply_magnitude_raise(
                charger_entry_id, charger_controller, decision, fresh, max_age_s, margin_by_charger.get(charger_entry_id)
            )

    def _regulation_start(
        self, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision, fresh: SiteCapacityResult
    ) -> RegulationStart:
        """A regulated step up to the resume and the battery probe: what was written, what is on the charger, the
        overload's proposal capped at what was written, and whether a lowering is due."""
        # `_charger_route` routes a decision without a proposal elsewhere.
        proposed = cast(float, decision.proposed_current_a)
        # Damping decides write or hold; consulted every pass so a pending value's dwell
        # advances.
        damper = self._damper_for(charger_entry_id)
        # Captured before `consider` advances the damper; also the yield stepper's `assigned_a`
        # (the value last written).
        previous_setpoint = damper.last_written_a
        min_current_a = self._min_current_a(charger_entry_id)
        previous_setpoint = self._forget_pause_when_charging(
            damper, charger_controller, previous_setpoint, min_current_a, proposed
        )

        # What was written, before an overload takes a reading above it for what is on the charger.
        written_a = previous_setpoint
        # An import overload (`is_import_overload`, its pause included): from here on no gate that is not about safety
        # holds its lowering. It ends in a write of a lower current (or, refused, the charger's safety stop), unless
        # what is on the charger is already at or below the proposal (`_async_apply_must_lower`). Its proposal never
        # goes above what was written on account of a charger reading above it (`step_start`).
        overload = is_import_overload(decision)
        on_charger = (
            self._overload_from_charger(
                charger_entry_id,
                charger_controller,
                decision,
                damper,
                previous_setpoint,
                min_current_a,
                self._phase_read_at(fresh, decision.limiting_phase),
            )
            if overload
            else None
        )
        begun = step_start(
            proposed=proposed, previous_setpoint=previous_setpoint, on_charger=on_charger, overload=overload
        )
        if begun.capped:
            decision = replace(decision, proposed_current_a=begun.proposed)
        return RegulationStart(
            decision=decision,
            proposed=begun.proposed,
            damper=damper,
            previous_setpoint=begun.previous_setpoint,
            written_a=written_a,
            overload=begun.overload,
            lowering_due=begun.lowering_due,
        )

    def _decide_regulated_step(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        start: RegulationStart,
        fresh: SiteCapacityResult,
        margin_by_charger: dict[str, float | None],
    ) -> RegulatedStep:
        """What a regulated step does once the resume and the probe have passed: the proposal guarded
        (`_guarded_proposal`), the yield stepper consulted (`_regulated_yield_verdict`), and then an overload's
        lowering (`_overload_step`) or the damper's write or hold (`_damped_step`). Nothing is awaited; the damper's
        and the stepper's bookkeeping advance as they are consulted."""
        decision = start.decision
        proposed = start.proposed
        previous_setpoint = start.previous_setpoint
        minimum = self._min_current_a(charger_entry_id)
        if raise_held_while_paused(
            lowering_due=start.lowering_due,
            previous_setpoint=previous_setpoint,
            min_current_a=minimum,
            proposed=proposed,
            paused_by_balancing=charger_controller.paused_by_balancing,
        ):
            # A charge load balancing paused is given back by the resume or the probe above, with their margin and
            # dwell, never by a raise of the regulator's: the charger is stopped, and a current written to it would
            # stand for one on it (the damper's), which no resume follows any more. The raise comes from the stopped
            # charger's last reading (an OCPP charger sends none without a transaction), the car's draw from before
            # the pause, which the regulator keeps "unchanged" once the overload is gone.
            return RegulatedStep("held", decision, detail="paused_by_balancing")
        decision, proposed, site_read_at, phases_read_at = self._guarded_proposal(
            charger_entry_id, start, decision, proposed, minimum, fresh, margin_by_charger
        )
        yield_verdict = self._regulated_yield_verdict(charger_entry_id, decision, fresh, previous_setpoint)
        if start.overload and not yield_judges_overload(yield_verdict):
            return self._overload_step(
                charger_entry_id,
                charger_controller,
                start,
                decision,
                proposed,
                yield_verdict,
                fresh,
                site_read_at,
                phases_read_at,
            )
        return self._damped_step(
            charger_entry_id,
            charger_controller,
            start,
            decision,
            proposed,
            yield_verdict,
            fresh,
            margin_by_charger,
            site_read_at,
        )

    def _guarded_proposal(
        self,
        charger_entry_id: str,
        start: RegulationStart,
        decision: RegulatorDecision,
        proposed: float,
        minimum: float,
        fresh: SiteCapacityResult,
        margin_by_charger: dict[str, float | None],
    ) -> tuple[RegulatorDecision, float, float | None, dict[PhaseName, float | None]]:
        """The proposal after the first word on a charge with the battery filling the fuse and after the step
        guard, with the readings it was guarded on: `(decision, proposed, site_read_at, phases_read_at)`."""
        previous_setpoint = start.previous_setpoint
        if (
            previous_setpoint is None
            and proposed > minimum
            and not self._car_draws(charger_entry_id, decision)
            and self._battery_takes_the_fuse()
        ):
            # The first word on a charge that starts with its current not known here (a start, a charger that began
            # by itself): with the battery filling the fuse it is the car's minimum, never the whole request on a
            # basis yield stepping has not had yet. A lowering only, and never of a car already drawing; the stepper
            # raises it on what the battery gives up.
            decision = replace(decision, proposed_current_a=minimum)
            proposed = minimum

        # No step to the very edge, no cut on a charger reading that cannot show the last step yet, one cut per
        # site reading (`site/step_guard.py`). A real overload passes through untouched, but it too is cut once per
        # reading of the phase that limits it (`_async_apply_must_lower`), so that reading's own time is the one kept.
        site_read_at = self._phase_read_at(fresh, decision.limiting_phase)
        phases_read_at = self._phases_read_at(fresh)
        guarded = self._step_guard_for(charger_entry_id).guard(
            now=dt_util.utcnow().timestamp(),
            proposed_a=proposed,
            previous_a=previous_setpoint,
            requested_a=next((basis.requested_current_a for basis in decision.basis.values()), None),
            margin_a=margin_by_charger.get(charger_entry_id),
            charger_read_at=self._charger_read_at(decision),
            site_read_at=site_read_at,
            min_current_a=self._min_current_a(charger_entry_id),
        )
        # An overload takes the guard's gentler lowering (a trimmed overshoot), never its hold.
        if guard_taken(
            rule=guarded.rule,
            guarded_a=guarded.proposed_a,
            proposed=proposed,
            overload=start.overload,
            previous_setpoint=previous_setpoint,
        ):
            _LOGGER.debug(
                "SpotNav site %s active control: charger %s proposal %sA taken as %sA (%s)",
                self.entry_id,
                charger_entry_id,
                proposed,
                guarded.proposed_a,
                guarded.rule,
            )
            decision = replace(decision, proposed_current_a=guarded.proposed_a)
            proposed = guarded.proposed_a
        return decision, proposed, site_read_at, phases_read_at

    def _regulated_yield_verdict(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        previous_setpoint: float | None,
    ) -> YieldVerdict | None:
        """The yield stepper's verdict on this step, recorded and logged; `None` with yield stepping off."""
        # Yield-verified stepping, only when enabled.
        yield_verdict: YieldVerdict | None = None
        if bool(self.config.get(CONF_YIELD_STEPPING_ENABLED, DEFAULT_YIELD_STEPPING_ENABLED)):
            yield_verdict = self._consult_yield_stepper(
                charger_entry_id=charger_entry_id,
                decision=decision,
                fresh=fresh,
                assigned_a=previous_setpoint,
            )
            self._record_yield_stepping_verdict(charger_entry_id, yield_verdict)
            self._log_yield_stepping_transition(charger_entry_id, yield_verdict, fresh)
            yield_verdict = self._yield_verdict_under_target(
                charger_entry_id, decision, yield_verdict, previous_setpoint
            )
            if (
                decision.reason == REASON_HELD_STILL_NO_RAISE
                and yield_verdict is not None
                and yield_verdict.action == "write"
                and yield_verdict.current_a is not None
                and (previous_setpoint is None or yield_verdict.current_a > previous_setpoint)
            ):
                # A still phase is trusted for holding and lowering, never for raising: not the stepper's step or
                # probe either (its readings of the phase come from the same still power).
                yield_verdict = replace(yield_verdict, action="hold", current_a=None, reason=REASON_HELD_STILL_NO_RAISE)
        return yield_verdict

    def _overload_step(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        start: RegulationStart,
        decision: RegulatorDecision,
        proposed: float,
        yield_verdict: YieldVerdict | None,
        fresh: SiteCapacityResult,
        site_read_at: float | None,
        phases_read_at: dict[PhaseName, float | None],
    ) -> RegulatedStep:
        """An import overload the stepper does not judge: its lowering (`must_lower`), or the battery's band holding
        it."""
        previous_setpoint = start.previous_setpoint
        # The stepper is still fed the observation (its bookkeeping follows the site), but only its own lowering
        # is taken from it; a hold, a step up or a passthrough leaves the overload's proposal as it is. The
        # exceptions are a battery whose yield is verified on this site, below the yield ceiling (the stepper's
        # hard ceiling, `yield_ceiling_a`), and a step into the battery's share within its allowance over the
        # limit, which is how that yield gets verified on a battery holding the grid at the fuse: the stepper
        # judges that overload, and takes the step back unless the battery gives way.
        # The stepper's own lowering (a step taken back) never goes above the overload's: the lower one is written.
        target_a = overload_target_a(proposed=proposed, previous_setpoint=previous_setpoint, verdict=yield_verdict)
        if self._lowering_held_by_battery(
            charger_entry_id, charger_controller, decision, fresh, previous_setpoint, target_a
        ):
            # Within the band, the battery's own regulation: the car keeps its current (the fuse still holds as
            # the ceiling of every step until the battery is seen to give way). Nothing is lowered, so what is
            # on the charger is what was written: a reading above it that the overload took for the charger's
            # (an OCPP meter value half a minute behind a cut) must not stand for it, or the next raise to the
            # plan's current would be lost in the deadband.
            return RegulatedStep(
                "held",
                decision,
                yield_verdict=yield_verdict,
                detail=DETAIL_HELD_BATTERY_AT_LIMIT,
                restore_written_a=start.written_a,
            )
        return RegulatedStep(
            "must_lower",
            decision,
            yield_verdict=yield_verdict,
            target_a=target_a,
            site_read_at=site_read_at,
            phases_read_at=phases_read_at,
        )

    def _damped_step(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        start: RegulationStart,
        decision: RegulatorDecision,
        proposed: float,
        yield_verdict: YieldVerdict | None,
        fresh: SiteCapacityResult,
        margin_by_charger: dict[str, float | None],
        site_read_at: float | None,
    ) -> RegulatedStep:
        """Any other regulated step: the stepper's hold, the battery's band, or the damper's write or hold."""
        damper = start.damper
        previous_setpoint = start.previous_setpoint
        overload = start.overload
        if yield_verdict is not None and yield_verdict.action == "hold":
            # A hold carries no current: skip the damper and write nothing.
            return RegulatedStep(
                "held", decision, yield_verdict=yield_verdict, detail=f"yield_stepping_{yield_verdict.reason}"
            )

        if (
            not overload
            and not self._target_lowering(decision, previous_setpoint)
            and yield_verdict is not None
            and yield_verdict.action == "passthrough"
            and (
                (
                    yield_verdict.reason != "passthrough_ceiling"
                    and self._battery_holds_grid_at_limit(
                        decision, fresh, charger_controller, charger_entry_id, previous_setpoint
                    )
                )
                # A grid read at exactly the limit is the unverified ceiling's hit, not an overload: held the same
                # way as an overload within the band.
                or self._lowering_held_by_battery(
                    charger_entry_id, charger_controller, decision, fresh, previous_setpoint, proposed
                )
            )
        ):
            # The battery regulating the grid to the limit, not an overload: the car is not
            # stepped down for it. Anything above the band never gets here.
            return RegulatedStep(
                "held", decision, yield_verdict=yield_verdict, detail=DETAIL_HELD_BATTERY_AT_LIMIT
            )

        # An overload the stepper judges (a verified battery below the yield ceiling) is never held for the dwell:
        # urgency only ever hastens a reduction. The import target's lowering to a current is not held either: an amp's
        # lowering kept back by the deadband would be drawn to the hour's end, past the target. Its pause still waits
        # for the dwell, as every pause does: a pause decided in the hour's last seconds is then never sent.
        target_lowering = (
            self._target_lowering(decision, previous_setpoint) and decision.reason == REASON_IMPORT_TARGET_HELD
        )
        if yield_verdict is not None and yield_verdict.action == "write":
            # The stepper's own current replaces the raw proposal; `urgent` lets a revert skip
            # deadband and dwell.
            damping = damper.consider(
                proposed_current_a=yield_verdict.current_a,
                margin_a=margin_by_charger.get(charger_entry_id),
                urgent=yield_verdict.urgent or overload or target_lowering,
                # A step sized from a battery that was verified to give way is paced by the
                # stepper's own settle time and gap, not by the dwell.
                verified_step=(
                    yield_verdict.battery_credit_a is not None
                    or yield_verdict.reason == "down_step_absorbed_by_battery"
                ),
                # The last step to the request may be smaller than the deadband; it still waits
                # for the dwell.
                reaches_request=yield_verdict.reaches_request
                or self._restores_target_lowering(charger_entry_id, yield_verdict.current_a, previous_setpoint),
            )
        else:
            # Passthrough: the raw proposal, urgent only if the stepper says so. A raise that gives back the target's
            # own lowering this hour is not swallowed by the deadband (it still waits for the dwell), or a 1 A lowering
            # written at once would never come back within the hour.
            damping = damper.consider(
                proposed_current_a=proposed,
                margin_a=margin_by_charger.get(charger_entry_id),
                urgent=(yield_verdict.urgent if yield_verdict is not None else False) or overload or target_lowering,
                reaches_request=self._restores_target_lowering(charger_entry_id, proposed, previous_setpoint),
            )
        if not damping.write or damping.current_a is None:
            return RegulatedStep(
                "held", decision, yield_verdict=yield_verdict, detail=f"damping_{damping.reason}"
            )
        setpoint = regulated_setpoint(damping.current_a, self._charger_floor_a(charger_entry_id))
        if setpoint != damping.current_a:
            _LOGGER.debug(
                "SpotNav site %s active control: charger %s proposal %sA is "
                "rounded to %sA before writing",
                self.entry_id,
                charger_entry_id,
                damping.current_a,
                setpoint,
            )
        # Last synchronous check before the write; nothing awaits between here and the charger's
        # lock.
        if not self._active_control_allowed() or self._closed:
            return RegulatedStep("stopped", decision)
        return RegulatedStep(
            "write",
            decision,
            yield_verdict=yield_verdict,
            damping=damping,
            setpoint=setpoint,
            site_read_at=site_read_at,
        )

    async def _async_take_regulated_step(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        start: RegulationStart,
        step: RegulatedStep,
        fresh: SiteCapacityResult,
        margin_by_charger: dict[str, float | None],
    ) -> bool:
        """Carry out what `_decide_regulated_step` decided, at once (nothing is awaited before the write itself):
        log a hold, or write the must-lower or the damped setpoint. `False` when active control was turned off."""
        damper = start.damper
        if step.kind == "held":
            restore = step.restore_written_a
            if restore is not None and damper.last_written_a != restore:
                damper.forget_write(restore)
            self._log_active_control_outcome(
                charger_entry_id,
                step.decision,
                outcome="held",
                detail=step.detail,
                yield_verdict=step.yield_verdict,
            )
            return True
        if step.kind == "stopped":
            return False
        if step.kind == "must_lower":
            return await self._async_apply_must_lower(
                charger_entry_id,
                charger_controller,
                step.decision,
                damper,
                cast(float, step.target_a),
                start.previous_setpoint,
                margin_by_charger.get(charger_entry_id),
                step.yield_verdict,
                step.site_read_at,
                written_a=start.written_a,
                fresh=fresh,
                phases_read_at=cast(Mapping[PhaseName, float | None], step.phases_read_at),
            )
        await self._async_write_regulated(
            charger_entry_id,
            charger_controller,
            step.decision,
            damper,
            cast(DampingDecision, step.damping),
            cast(int, step.setpoint),
            start.previous_setpoint,
            step.yield_verdict,
            site_read_at=step.site_read_at,
        )
        return True
