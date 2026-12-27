"""The writes that lower: a switch-only charger paused on an overload or for the import target, an import overload's
must-lower (one cut per reading of the limiting phase, from what the charger draws), a lowering and a raise on the
magnitude where the direction is not known, and the one write of a regulated current with what it means for the
damper, the step guard and the record of writes."""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

import logging
from collections import deque
from collections.abc import Mapping
from dataclasses import replace

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from ...core.electric import stored_safety_margin_a
from ...const import CONF_CHARGER_ENTRY_IDS, CONF_MAX_AGE_S, CONF_PHASE_WIRING, DEFAULT_MAX_AGE_S, DEFAULT_MIN_CURRENT_A
from ...execution.charger_outcomes import ASSIGN_RATE_LIMITED
from ...execution.controller import ChargingController, REGULATED_FLOORED, REGULATED_HELD, REGULATED_STOPPED, RegulatedWrite
from ...execution.yield_stepping import YieldVerdict
from ...util import amps_at_floor
from ..assigned_current_follow import note_not_followed_stop
from ..regulator_damping import DampingDecision, RegulatorDamper
from ..step_guard import CATCH_UP_S, charger_above_written, IN_FLIGHT_S, STILL_OVER_S, UP_MARGIN_A
from ..regulator import (
    applyability_failure,
    DEFAULT_ZERO_MARGIN_W,
    magnitude_decision,
    magnitude_overload_lowering,
    is_import_overload,
    reading_unusable,
    RegulatorDecision,
    unread_lowering,
)
from ..site_capacity import PhaseName, PHASES, SiteCapacityResult
from .decide.overload import (
    basis_readings,
    drawn_above_written,
    forgets_pause,
    highest_basis_current,
    is_a_raise,
    is_must_lower,
    lowering_fits_a,
    magnitude_lowering,
    magnitude_raise,
    must_lower_cut,
    over_basis_phases,
    reads_from_charger,
    ride_through_fits_a,
    write_must_lower,
)
from .helpers import _current_write_lock
from .const import _WRITES_KEPT, DRAWN_ABOVE_FALLING_A, DRAWN_ABOVE_STOP_CAUSE, IMPORT_TARGET_REASONS, REASON_CHARGER_MEASUREMENT_UNUSABLE, REASON_IMPORT_TARGET_PAUSED, REASON_MAGNITUDE_LOWERING, REASON_MAGNITUDE_RAISE

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class Lowering(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    async def _async_apply_to_switch_only(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
    ) -> None:
        """One switch-only charger's step (`ChargingController.is_switch_only`): its current cannot be set, so there is
        nothing to lower, to step to its minimum or to probe with. Two actions only:

        * an import overload (`is_import_overload`, `decide_switched_load`'s pause) still shown on the freshly read
          measurements pauses the charge at once, through the regulator's own pause (`_async_write_regulated` with
          0 A: `ChargingController.async_apply_regulated_current`, a balancing pause the core sees as any other);
        * a charge balancing paused (or whose start it held back) is resumed by `_async_maybe_resume_paused_charge`
          once every phase has room for its whole switched current plus the usual margin, for the dwell.

        A lost site measurement does nothing here: the charger cannot be lowered, and pausing it on no evidence of
        an overload would stop charges on every meter hiccup, as for a charger already at its minimum.
        """
        damper = self._damper_for(charger_entry_id)
        if decision.reason == REASON_MAGNITUDE_LOWERING and decision.proposed_current_a is not None:
            # A charge whose direction was lost mid-charge on a direct site, over the limit by |I|: paused while the
            # fresh reading still shows it (as `_async_apply_magnitude_lowering` lowers a charger whose current is set).
            request = next(
                (r for r in self._build_requests(credit=False) if r.charger_entry_id == charger_entry_id), None
            )
            again = (
                None
                if request is None or fresh.state != "observing"
                else magnitude_overload_lowering(site_result=fresh, request=request, max_age_s=max_age_s)
            )
            if again is None or again.proposed_current_a is None:
                self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="overload_over")
                return
            await self._async_pause_switch_only(charger_entry_id, charger_controller, decision, damper)
            return
        if is_import_overload(decision) and decision.proposed_current_a is not None:
            failure = applyability_failure(
                decision=decision,
                signed_active_power_w=fresh.phase_signed_active_power_w,
                signed_active_power_age_s=fresh.phase_signed_active_power_age_s,
                signed_active_power_reason=fresh.phase_signed_active_power_reason,
                max_age_s=max_age_s,
                zero_margin_w=DEFAULT_ZERO_MARGIN_W,
            )
            if failure is not None:
                self._log_active_control_outcome(
                    charger_entry_id, decision, outcome="held", detail=failure.kind, detail_phase=failure.phase
                )
                return
            await self._async_pause_switch_only(charger_entry_id, charger_controller, decision, damper)
            return
        if decision.reason == REASON_IMPORT_TARGET_PAUSED and decision.proposed_current_a == 0.0:
            # The import target: its whole switched power no longer fits the hour. Paused on the fresh readings
            # (`_hold_to_import_target` judged that the pause keeps every phase it draws on an import).
            failure = applyability_failure(
                decision=decision,
                signed_active_power_w=fresh.phase_signed_active_power_w,
                signed_active_power_age_s=fresh.phase_signed_active_power_age_s,
                signed_active_power_reason=fresh.phase_signed_active_power_reason,
                max_age_s=max_age_s,
                zero_margin_w=DEFAULT_ZERO_MARGIN_W,
            )
            if failure is not None:
                self._log_active_control_outcome(
                    charger_entry_id, decision, outcome="held", detail=failure.kind, detail_phase=failure.phase
                )
                return
            await self._async_pause_switch_only(charger_entry_id, charger_controller, decision, damper)
            return
        if charger_controller.paused_by_balancing:
            await self._async_maybe_resume_paused_charge(
                charger_entry_id, charger_controller, decision, fresh, damper, damper.last_written_a
            )
            return
        if self._unread_pause_held_for_export(charger_entry_id, decision, fresh, max_age_s):
            # Its own reading cannot be used and a phase is over on import, but a phase that nets to export has no
            # room for its whole current: it cannot be lowered, and pausing it might overload that phase. Said once.
            self._log_active_control_outcome(
                charger_entry_id, decision, outcome="held", detail="pause_no_room_on_export"
            )
            return
        self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="switch_only_kept")

    def _unread_pause_held_for_export(
        self, charger_entry_id: str, decision: RegulatorDecision, fresh: SiteCapacityResult, max_age_s: float
    ) -> bool:
        """Whether a switch-only charger with no decision for its unusable reading would have been paused but for a
        phase that nets to export (`regulator.unread_lowering`): a charger whose current is set gets the decision on
        the same readings."""
        if decision.proposed_current_a is not None or decision.reason != REASON_CHARGER_MEASUREMENT_UNUSABLE:
            return False
        request = next(
            (r for r in self._build_requests(credit=False) if r.charger_entry_id == charger_entry_id), None
        )
        phases = None if request is None else request.phases_used()
        if request is None or not phases or fresh.state != "observing":
            return False
        return (
            unread_lowering(
                site_result=fresh, request=replace(request, switch_only=False), phases=phases, max_age_s=max_age_s
            )
            is not None
        )

    async def _async_pause_switch_only(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        damper: RegulatorDamper,
    ) -> None:
        """Pause a switch-only charger in a charge, through the regulator's own pause. A pause of ours still settling
        (the charger has not answered it yet) is not sent again, as for a charger whose current is set; once it has
        had its time, a charger still charging is paused again."""
        if not (charger_controller.charging or self._start_on_its_way(charger_entry_id, charger_controller)):
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="not_charging")
            return
        if charger_controller.resting and decision.reason in IMPORT_TARGET_REASONS:
            # At rest in its own solar mode already (a zappi that has learnt to rest): the import target's pause
            # would only rest it again, and it holds nothing back there. An overload still stops it, below.
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="resting")
            return
        previous = damper.last_written_a
        if previous is not None and previous < DEFAULT_MIN_CURRENT_A:
            if charger_controller.stop_settling:
                self._log_active_control_outcome(
                    charger_entry_id, decision, outcome="held", detail="overload_already_lowered"
                )
                return
            # Paused before, and charging again: what it draws is not what was last written.
            damper.forget_write(None)
            previous = None
        if not self._active_control_allowed() or self._closed:
            return
        try:
            write = await self._async_write_regulated(
                charger_entry_id,
                charger_controller,
                decision,
                damper,
                DampingDecision(True, 0.0, "urgent"),
                0,
                previous,
                None,
                # Paused whole, from no current on record: the import target's pause is told apart by its reason.
                target_pause=decision.reason in IMPORT_TARGET_REASONS,
            )
        except Exception:
            self._failed_switched_pauses.append((charger_entry_id, frozenset(decision.basis)))
            raise
        if write.outcome != REGULATED_STOPPED:
            # Not paused (the command failed or was refused): the chargers held at their minimum for it are paused.
            self._failed_switched_pauses.append((charger_entry_id, frozenset(decision.basis)))
        else:
            self._switch_paused_at[charger_entry_id] = self._yield_now()
            if any(basis.measured_current_a is None for basis in decision.basis.values()):
                # Paused with its own reading unusable (`regulator.unread_lowering`): held as such, its notice raised.
                self._hold_unread(charger_entry_id)

    async def _async_apply_must_lower(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        damper: RegulatorDamper,
        target_a: float,
        previous_setpoint: float | None,
        margin_a: float | None,
        yield_verdict: YieldVerdict | None,
        site_read_at: float | None,
        *,
        written_a: float | None = None,
        fresh: SiteCapacityResult,
        phases_read_at: Mapping[PhaseName, float | None],
    ) -> bool:
        """The end of an import overload's step (`is_import_overload`; a pause below the minimum stops the charge): `target_a` goes out at once, whole amps
        rounded down, past the damper's deadband, dwell and an unusable margin, as a must-lower write (a charger
        that cannot take it in time is stopped, `ChargingController.async_apply_regulated_current`).

        Written nothing in two cases. What is on the charger (what was last written, or the charger's own reading
        above it, `charger_above_written`) is already at or below `target_a`: there is nothing to lower, and the
        regulator lowers again from the next reading that still shows the overload. Or the cut would be a cut again
        on the reading of the limiting phase the last cut was made on (`site_read_at`, as `_phase_read_at` has it)
        while the charger's own reading shows that cut took (`StepGuard.cut_took_on_reading`, `written_a` what was
        written then): the site's meter has not reported since the cut, and reckoned against the charger's new current
        its old reading counts the house too high by the whole cut (a pause on a site 6 A over after a 9 A cut, the
        night of 2026-11-11). Held, `held_same_reading`, until the next reading of the phase, which decides as ever;
        a charger still reading above what was written is cut again at once, and so is a cut asked for while another
        phase over the limit has reported since the cut (`_cut_took_on_reading`). `phases_read_at` is when each
        phase's reading was taken, as this pass found them before anything was written.

        Before any of that: a charger that has gone on drawing above what was written for longer than a car needs to
        follow, the site still over, is stopped as a refused lowering is (`_lowering_not_followed`)."""
        if self._lowering_not_followed(charger_entry_id, charger_controller, written_a, site_read_at):
            return await self._async_stop_not_followed(
                charger_entry_id, charger_controller, decision, damper, previous_setpoint, yield_verdict,
                site_read_at, phases_read_at,
            )
        cut = must_lower_cut(target_a, previous_setpoint)
        setpoint = cut.setpoint
        if cut.already_lowered:
            assert previous_setpoint is not None
            self._log_active_control_outcome(
                charger_entry_id,
                decision,
                outcome="held",
                detail="overload_already_lowered",
                previous_setpoint=round(previous_setpoint),
                yield_verdict=yield_verdict,
            )
            return True
        if self._cut_took_on_reading(charger_entry_id, decision, written_a, site_read_at, fresh, phases_read_at):
            self._log_active_control_outcome(
                charger_entry_id,
                decision,
                outcome="held",
                detail="held_same_reading",
                previous_setpoint=None if previous_setpoint is None else round(previous_setpoint),
                yield_verdict=yield_verdict,
            )
            return True
        damping = damper.consider(proposed_current_a=float(setpoint), margin_a=margin_a, urgent=True)
        if not damping.write or damping.current_a != setpoint:
            # Only the damper's bookkeeping is kept from it: an overload is not held by the damper.
            damper.record_write(float(setpoint))
            damping = DampingDecision(True, float(setpoint), "urgent")
        if not self._active_control_allowed() or self._closed:
            return False
        write = await self._async_write_regulated(
            charger_entry_id,
            charger_controller,
            decision,
            damper,
            damping,
            setpoint,
            previous_setpoint,
            yield_verdict,
            site_read_at=site_read_at,
        )
        if write.written or write.outcome == REGULATED_STOPPED:
            # A cut, a pause included, whatever was on the charger before (a first write knows no previous value):
            # this reading made it.
            self._step_guard_for(charger_entry_id).note_cut_reading(site_read_at, phases_read_at)
        return True

    def _lowering_not_followed(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        written_a: float | None,
        site_read_at: float | None,
    ) -> bool:
        """Whether an overload's lowering counts as refused although the charger reports it as taken: its own reading
        has stayed a step or more above `written_a`, what was last written, for longer than a car needs to follow
        (`decide.overload.drawn_above_written`, on the step guard's own times), on a site reading (`site_read_at`) that
        is still over the limit. Today's lowering was held as already made (`overload_already_lowered`) for as long as
        that lasted: a charge point that stores a limit without applying it, a car that ignores the pilot.

        Judged on the charger's own reading as it is now, never a start's or a raise's credit, each phase read when its
        value last changed (`_own_highest_reading`): a steady value only sent again is no new reading, and a charger
        that reads the very same for longer than the maximum age falls to the rule for a reading that cannot be used.
        Asked on every pass of an overload, which is what moves the wait on; nothing is remembered where nothing was
        written, a pause was (the stop is on its way), or the charger reads within a step of what was written. A
        recompute that finds it following drops the wait, and so does `IN_FLIGHT_S` without an overload's pass
        (`_forget_ended_waits`): a reading or two within the limit in between does not.

        Only where the charger itself shows the lowering as taken (`ChargingController.reports_lowering`: OCPP's
        read-back, a limit it reports at or below what was written). A charger that cannot show it has its own rule,
        which sends the lowering again before it stops the charge (`CurrentPath.lowering_doubt`)."""
        minimum = self._min_current_a(charger_entry_id)
        reading = None
        if written_a is not None and written_a >= minimum and not charger_controller.stop_settling:
            reading = self._own_highest_reading(charger_entry_id)
        seen, refused = drawn_above_written(
            seen=self._drawn_above.get(charger_entry_id),
            now=dt_util.utcnow().timestamp(),
            written_a=written_a,
            measured_a=None if reading is None else reading[0],
            charger_read_at=None if reading is None else reading[1],
            site_read_at=site_read_at,
            step_a=UP_MARGIN_A,
            falling_a=DRAWN_ABOVE_FALLING_A,
            catch_up_s=CATCH_UP_S,
            still_over_s=STILL_OVER_S,
            forget_s=IN_FLIGHT_S,
        )
        if seen is None:
            self._drawn_above.pop(charger_entry_id, None)
        else:
            self._drawn_above[charger_entry_id] = seen
        # Asked last, and only of a charger the wait has run out for.
        return refused and written_a is not None and charger_controller.reports_lowering(written_a)

    def _forget_ended_waits(self) -> None:
        """Once a recompute has decided: drop a wait that is over. A charger seen drawing above what was written
        (`_drawn_above`) that now reads within a step of it follows. That one, and the wait at its minimum of a
        charger whose reading cannot be used (`_unread_lowered_at`), is dropped once no
        overload's pass has looked at it for `IN_FLIGHT_S`: that overload is over, and the next gives the car its whole
        time again. A single recompute within the limit drops nothing, or a dip in the load more often than the wait
        is long would keep the stop away for good."""
        now = dt_util.utcnow().timestamp()
        for charger_entry_id, seen in list(self._drawn_above.items()):
            written_a = self._last_written_a(charger_entry_id)
            reading = self._own_highest_reading(charger_entry_id)
            follows = written_a is not None and reading is not None and reading[0] < written_a + UP_MARGIN_A
            if follows or now - seen.seen_at > IN_FLIGHT_S:
                del self._drawn_above[charger_entry_id]
        for charger_entry_id in list(self._unread_lowered_at):
            # Never by what the damper has on record: a step the charger refused because it carries its minimum
            # already leaves no write there, and the wait must run on. A charger written anew starts its wait anew
            # where that is written (`_async_apply_unread_lowering`).
            seen_at = self._unread_over_seen_at.get(charger_entry_id)
            if seen_at is None or now - seen_at > IN_FLIGHT_S:
                del self._unread_lowered_at[charger_entry_id]
                self._unread_over_seen_at.pop(charger_entry_id, None)

    def _own_highest_reading(self, charger_entry_id: str) -> tuple[float, float] | None:
        """The highest of the charger's own usable phase readings now and when its value last changed (epoch seconds);
        `None` with none usable. Never when its entity last reported it: a cloud that sends an old value again has
        read nothing new of the car, and such a reading must not count as taken after a lowering."""
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        delivered = self._read_charger_measured_current(wiring)
        if delivered is None:
            return None
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        now = dt_util.utcnow().timestamp()
        readings = [
            (value.value, now - value.age_s)
            for value in (delivered.get(phase) for phase in PHASES)
            if value.value is not None and value.age_s is not None and not reading_unusable(value, max_age_s)
        ]
        return max(readings, key=lambda one: one[0]) if readings else None

    async def _async_stop_not_followed(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        damper: RegulatorDamper,
        previous_setpoint: float | None,
        yield_verdict: YieldVerdict | None,
        site_read_at: float | None,
        phases_read_at: Mapping[PhaseName, float | None],
    ) -> bool:
        """Stop a charge whose lowering was not followed (`_lowering_not_followed`), as a refused lowering is stopped.
        `False` when active control was turned off meanwhile."""
        if not self._active_control_allowed() or self._closed:
            return False
        write = await self._async_write_regulated(
            charger_entry_id,
            charger_controller,
            decision,
            damper,
            DampingDecision(True, 0.0, "urgent"),
            0,
            previous_setpoint,
            yield_verdict,
            site_read_at=site_read_at,
            refused=DRAWN_ABOVE_STOP_CAUSE,
        )
        if write.outcome == REGULATED_STOPPED:
            self._drawn_above.pop(charger_entry_id, None)
            self._note_cut_reading(charger_entry_id, site_read_at, phases_read_at)
            if write.stop_sent:
                # Counted per plug-in; repeated on a charger that sets AssignedCurrent, Repairs offers its session
                # number instead (`site/assigned_current_follow.py`).
                note_not_followed_stop(
                    self.hass, charger_entry_id, plug_in=charger_controller.plugged_in_at, now=dt_util.utcnow()
                )
        return True

    def _note_cut_reading(
        self, charger_entry_id: str, site_read_at: float | None, phases_read_at: Mapping[PhaseName, float | None]
    ) -> None:
        """Tell the charger's step guard the site reading a cut (a lowering or a stop) was made on
        (`StepGuard.note_cut_reading`)."""
        self._step_guard_for(charger_entry_id).note_cut_reading(
            site_read_at, {str(phase): read_at for phase, read_at in phases_read_at.items()}
        )

    def _cut_took_on_reading(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        written_a: float | None,
        site_read_at: float | None,
        fresh: SiteCapacityResult,
        phases_read_at: Mapping[PhaseName, float | None],
    ) -> bool:
        """Whether a cut on `site_read_at` would be a cut again on the reading the last cut was made on while the
        charger's own readings, the decision's basis phase by phase, show that cut took (`StepGuard.
        cut_took_on_reading`): `written_a` is what was written then, the write's time the record of writes has.

        Never while a phase the charger draws on is over the limit (by the site's reading, or on the headroom the
        decision was made on, `RegulatorDecision.overloaded_phases`) on a reading newer than the cut's: the limiting
        phase is the one with the least room, which a stale reading inflated by the charger's old current can stay,
        and another phase's newer overload is not left to stand until that phase reports."""
        now = dt_util.utcnow().timestamp()
        over = over_basis_phases(decision, fresh.measured_margin_a)
        return self._step_guard_for(charger_entry_id).cut_took_on_reading(
            site_read_at=site_read_at,
            written_a=written_a,
            readings=basis_readings(decision, now),
            written_at=self._written_at.get(charger_entry_id),
            over_read_at=[(phase, phases_read_at.get(phase)) for phase in over],
        )

    @staticmethod
    def _forget_pause_when_charging(
        damper: RegulatorDamper,
        charger_controller: ChargingController,
        previous_setpoint: float | None,
        min_current_a: float,
        proposed: float,
    ) -> float | None:
        """What was written, with a remembered pause forgotten when the charger charges again (a start, a resume, a
        person): what it is at is not known here, so the next proposal is a first write, at once (a lowering one
        above all), never the pause again. Not while a stop of ours settles: the charger still reporting the charge
        has not answered that stop yet. Paused again it is sent nothing, but the site is told again and decides again
        at once (a pass, the pause, a recompute, a pass, as fast as the loop runs, until the charger reports off). The
        pause stays remembered; once the stop has had its time, a charger still charging is paused again. A proposal
        with room again does not forget it either (`forgets_pause`): `proposed` is no longer consulted."""
        if forgets_pause(
            previous_setpoint=previous_setpoint,
            min_current_a=min_current_a,
            charging=charger_controller.charging,
            start_pending=charger_controller.start_pending,
            stop_settling=charger_controller.stop_settling,
        ):
            damper.forget_write(None)
            return None
        return previous_setpoint

    def _overload_from_charger(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        damper: RegulatorDamper,
        written_a: float | None,
        min_current_a: float,
        site_read_at: float | None,
    ) -> float | None:
        """For an overload (by import, or by |I| where the direction is not known): the charger's fresh reading
        when it is a step above `written_a`, what was last written (`charger_above_written`: a limit the charger
        dropped, a current set in its own app, a write the site was not told of), else `None`. Then the damper
        takes that reading for what is on the charger and the lowering starts from there; the caller keeps its
        proposal at or below `written_a`.

        Never while a stop of ours settles (`written_a` below the minimum): the charger reads its old current until
        it answers, which is the stop on its way, not a current above the one written (the pause would otherwise be
        sent again and again)."""
        if written_a is None or not reads_from_charger(
            written_a=written_a, min_current_a=min_current_a, stop_settling=charger_controller.stop_settling
        ):
            return None
        on_charger = charger_above_written(
            written_a=written_a,
            measured_a=highest_basis_current(decision),
            charger_read_at=self._charger_read_at(decision),
            written_at=self._written_at.get(charger_entry_id),
            site_read_at=site_read_at,
        )
        if on_charger is None:
            return None
        # It may come again at the next look while the charger keeps drawing above what is written: debug.
        _LOGGER.debug(
            "SpotNav site %s active control: charger %s reads %.1fA, above the %sA written to it; "
            "the overload is lowered from what it draws",
            self.entry_id,
            charger_entry_id,
            on_charger,
            written_a,
        )
        damper.record_write(on_charger)
        self._previous_read_a[charger_entry_id] = on_charger
        return on_charger

    async def _async_apply_magnitude_lowering(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
    ) -> None:
        """Write a `magnitude_overload_lowering` decision: only while the fresh reading still shows the overload
        by |I|, never above it again, and never above what was last written (a lowering only), at once. One site
        reading makes one cut (`StepGuard.cut_took_on_reading`, the same rule as an import overload's,
        `_async_apply_must_lower`): the charger's own reading often shows the lowering before the site's meter does,
        and reckoned afresh from that reading against the site's unchanged overload the charger would be cut again,
        by the whole overload a second time (a 16 A car cut to 6 A by an oven was paused on the next pass). The
        reading is the over phase's own; a cut is made again on it only where the charger reads above what was
        written (the first cut did not take)."""
        request = next(
            (r for r in self._build_requests(credit=False) if r.charger_entry_id == charger_entry_id), None
        )
        again = (
            None
            if request is None or fresh.state != "observing"
            else magnitude_overload_lowering(site_result=fresh, request=request, max_age_s=max_age_s)
        )
        if again is None or again.proposed_current_a is None or decision.proposed_current_a is None:
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="overload_over")
            return
        site_read_at = self._phase_read_at(fresh, again.limiting_phase)
        phases_read_at = self._phases_read_at(fresh)
        damper = self._damper_for(charger_entry_id)
        # A pause remembered while the charger charges again (a person restarted it) is a first write, as for an
        # import overload: the charge is lowered, not paused again.
        previous_setpoint = self._forget_pause_when_charging(
            damper,
            charger_controller,
            damper.last_written_a,
            self._min_current_a(charger_entry_id),
            min(decision.proposed_current_a, again.proposed_current_a),
        )
        # What was written, before a reading above it is taken for what is on the charger.
        written_a = previous_setpoint
        # A charger reading above what was written is lowered from what it draws, as an import overload is: the
        # ceiling is its reading, and the setpoint never goes above what was written (a car drawing 16 A on a
        # remembered 8 A, 3 A over, was held `not_a_lowering` at 13 A on every pass, the phase over the fuse).
        on_charger = self._overload_from_charger(
            charger_entry_id,
            charger_controller,
            decision,
            damper,
            previous_setpoint,
            self._min_current_a(charger_entry_id),
            site_read_at,
        )
        lowering = magnitude_lowering(
            proposed=decision.proposed_current_a,
            again_a=again.proposed_current_a,
            previous_setpoint=previous_setpoint,
            measured_a=highest_basis_current(decision),
            on_charger=on_charger,
        )
        setpoint, previous_setpoint = lowering.setpoint, lowering.previous_setpoint
        if self._lowering_not_followed(charger_entry_id, charger_controller, written_a, site_read_at):
            # Drawn above what was written for longer than a car needs to follow, the site still over: stopped.
            await self._async_stop_not_followed(
                charger_entry_id, charger_controller, decision, damper, previous_setpoint, None, site_read_at,
                phases_read_at,
            )
            return
        if not lowering.lowers:
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="not_a_lowering")
            return
        guard = self._step_guard_for(charger_entry_id)
        if self._cut_took_on_reading(charger_entry_id, decision, written_a, site_read_at, fresh, phases_read_at):
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="held_same_reading")
            return
        damping = damper.consider(
            proposed_current_a=setpoint,
            margin_a=fresh.measured_margin_a.get(again.limiting_phase) if again.limiting_phase else None,
            urgent=True,
        )
        if not damping.write or damping.current_a is None or damping.current_a > setpoint:
            self._log_active_control_outcome(
                charger_entry_id, decision, outcome="held", detail=f"damping_{damping.reason}"
            )
            return
        if not self._active_control_allowed() or self._closed:
            return
        write = await self._async_write_regulated(
            charger_entry_id,
            charger_controller,
            replace(decision, proposed_current_a=setpoint),
            damper,
            damping,
            amps_at_floor(setpoint, self._charger_floor_a(charger_entry_id)),
            previous_setpoint,
            None,
            site_read_at=site_read_at,
        )
        if write.written or write.outcome == REGULATED_STOPPED:
            # A cut, whatever was on the charger before (a first write knows no previous value): this reading made it.
            guard.note_cut_reading(site_read_at, phases_read_at)

    async def _async_apply_magnitude_raise(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
        margin_a: float | None,
    ) -> None:
        """Write a `magnitude_decision` raise: a charge on a phase whose direction is not known, below its request
        with no phase over, is raised within the room the measured |I| leaves. Judged again on the fresh reading
        (`magnitude_decision` on the site's own margins, less what other chargers' starts and writes on their way have
        not drawn yet), and the step is reckoned from no more than was last written: a charger read seldom (a cloud)
        still reports the current from before a lowering, and a raise reckoned from that reading would give it that
        current straight back. Never above the proposal, the request or the fresh room, never at or below what was
        written (that is no raise), and then as any raise: the step guard stops a step short of the edge and keeps
        off a level that overshot, the damper's deadband and dwell hold it until the room has lasted (a cycling load
        such as an oven lowers at once and raises once it has stayed off), and the charger's own write policy may
        refuse it until its interval has passed."""
        request = next(
            (r for r in self._build_requests(credit=False) if r.charger_entry_id == charger_entry_id), None
        )
        phases = None if request is None else request.phases_used()
        delivered = None if request is None else request.measured_current_a
        if (
            request is None
            or not phases
            or delivered is None
            or fresh.state != "observing"
            or decision.proposed_current_a is None
            or charger_controller.paused_by_balancing
        ):
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="room_not_judged")
            return
        again = magnitude_decision(site_result=fresh, request=request, max_age_s=max_age_s)
        if again.reason != REASON_MAGNITUDE_RAISE or again.proposed_current_a is None:
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="room_gone")
            return
        damper = self._damper_for(charger_entry_id)
        # A pause remembered while the charger charges again (a person restarted it) is a first write, as everywhere.
        previous_setpoint = self._forget_pause_when_charging(
            damper, charger_controller, damper.last_written_a, self._min_current_a(charger_entry_id), again.proposed_current_a
        )
        reserved = self._reserved_by_others_a(charger_entry_id)
        raised = magnitude_raise(
            drawn_a=max((delivered.get(phase).value or 0.0) for phase in phases),
            previous_setpoint=previous_setpoint,
            rooms_a=[fresh.measured_margin_a.get(phase) for phase in phases],
            reserved_a=[reserved.get(phase, 0.0) for phase in phases],
            proposed=decision.proposed_current_a,
            again_a=again.proposed_current_a,
            floor_a=self._charger_floor_a(charger_entry_id),
        )
        base, setpoint = raised.base, raised.setpoint
        if setpoint is None:
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="room_not_judged")
            return
        if not is_a_raise(setpoint, base=base, previous_setpoint=previous_setpoint):
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="not_a_raise")
            return
        guarded = self._step_guard_for(charger_entry_id).guard(
            now=dt_util.utcnow().timestamp(),
            proposed_a=float(setpoint),
            previous_a=previous_setpoint,
            requested_a=request.requested_current_a,
            margin_a=margin_a,
            charger_read_at=self._charger_read_at(decision),
            site_read_at=None,
            min_current_a=self._min_current_a(charger_entry_id),
        )
        if guarded.rule is not None and guarded.proposed_a != setpoint:
            _LOGGER.debug(
                "SpotNav site %s active control: charger %s proposal %sA taken as %sA (%s)",
                self.entry_id,
                charger_entry_id,
                setpoint,
                guarded.proposed_a,
                guarded.rule,
            )
            setpoint = amps_at_floor(guarded.proposed_a + 1e-9, self._charger_floor_a(charger_entry_id))
            if not is_a_raise(setpoint, base=base, previous_setpoint=previous_setpoint):
                self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail=guarded.rule)
                return
        decision = replace(decision, proposed_current_a=float(setpoint))
        damping = damper.consider(proposed_current_a=float(setpoint), margin_a=margin_a)
        if not damping.write or damping.current_a is None:
            self._log_active_control_outcome(
                charger_entry_id, decision, outcome="held", detail=f"damping_{damping.reason}"
            )
            return
        if damping.current_a > setpoint:
            # The dwell's pending value was a little above today's room: today's room decides.
            damper.record_write(float(setpoint))
            damping = DampingDecision(True, float(setpoint), damping.reason)
        if not self._active_control_allowed() or self._closed:
            return
        await self._async_write_regulated(
            charger_entry_id,
            charger_controller,
            decision,
            damper,
            damping,
            amps_at_floor(damping.current_a, self._charger_floor_a(charger_entry_id)),
            previous_setpoint,
            None,
            site_read_at=None,
        )

    def _ride_through_fits_a(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        sole_charger: bool,
    ) -> float | None:
        """What the charger may go on carrying while an overload's lowering it refuses for its write interval waits
        for its next write (`decide.overload.ride_through_fits_a`), on the site's latest readings; `None`: a stop."""
        if not sole_charger or not is_must_lower(decision):
            return None
        fresh = self._calculate()
        wait_s, _interval_s, _set_a = _current_write_lock(charger_controller)
        return ride_through_fits_a(
            decision=decision,
            sole_charger=sole_charger,
            site_phases=self.site_phases,
            margins_a=fresh.measured_margin_a,
            phase_age_s=fresh.phase_age_s,
            max_age_s=fresh.max_age_s,
            safety_margin_a=stored_safety_margin_a(self.config),
            wait_s=wait_s,
            now=dt_util.utcnow().timestamp(),
            held_until=self._ride_through_until.get(charger_entry_id),
        )

    def _note_ride_through(self, charger_entry_id: str, charger_controller: ChargingController) -> None:
        """An overload's lowering is held for the charger's next write: the first hold of the overload sets when that
        write is allowed (`_ride_through_until`), and a pass runs then, so the lowering goes out at once."""
        now = dt_util.utcnow().timestamp()
        if charger_entry_id not in self._ride_through_until:
            wait_s, _interval_s, _set_a = _current_write_lock(charger_controller)
            self._ride_through_until[charger_entry_id] = now + wait_s
            _LOGGER.info(
                "SpotNav site %s: charger %s overload lowering held %.0f s for the charger's next write, the site "
                "within the main fuse's rating",
                self.entry_id,
                charger_entry_id,
                wait_s,
            )
        due = min(self._ride_through_until.values())
        if self._ride_through_timer_cancel is not None:
            self._ride_through_timer_cancel()

        @callback
        def fire(_now: Any) -> None:
            self._ride_through_timer_cancel = None
            if not self._closed:
                self._recompute()

        self._ride_through_timer_cancel = async_call_later(self.hass, max(0.0, due - now) + 0.5, fire)

    async def _async_write_regulated(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        damper: RegulatorDamper,
        damping: DampingDecision,
        setpoint: float,
        previous_setpoint: float | None,
        yield_verdict: YieldVerdict | None,
        *,
        site_read_at: float | None = None,
        target_pause: bool = False,
        refused: str | None = None,
    ) -> RegulatedWrite:
        """The write of one charger's regulated current and what it means for its damper and the log; returns what
        the charger's write path said. `target_pause`: the import target pauses a switch-only charger, whose
        current is never on record (`_target_lowering` cannot tell): no fuse matter either. `refused`: why the site
        takes a lowering the fuse needs as refused though the charger's write path did not say so: nothing is
        written, the charge is stopped as that path stops a refused lowering
        (`ChargingController.async_stop_refused_lowering`)."""
        ride_through_a: float | None = None
        if refused is not None:
            write = await charger_controller.async_stop_refused_lowering(refused)
        else:
            sole_charger = len(self.config.get(CONF_CHARGER_ENTRY_IDS) or []) == 1
            fits_a = lowering_fits_a(decision=decision, damping_reason=damping.reason, sole_charger=sole_charger)
            if fits_a is None:
                # An overload's lowering the charger's interval refuses may wait for its next write while every
                # phase stays within the fuse's own rating (`ride_through_fits_a`), once per overload.
                ride_through_a = self._ride_through_fits_a(charger_entry_id, charger_controller, decision, sole_charger)
                fits_a = ride_through_a
            # The charger's own write path owns the OCPP read-modify-write and stays best-effort; any
            # other adapter may refuse by policy, and then the fuse decides (stop or hold).
            write = await charger_controller.async_apply_regulated_current(
                setpoint,
                # The import target's urgent lowering is no fuse matter: a write the charger refuses is retried,
                # never a stop.
                must_lower=write_must_lower(
                    decision=decision,
                    damping_reason=damping.reason,
                    target_pause=target_pause,
                    target_lowering=damping.reason == "urgent"
                    and not target_pause
                    and self._target_lowering(decision, previous_setpoint),
                ),
                # A lowering into the write margin only, no overload: the charger's interval may hold it back while
                # what the charger carries still fits the fuse, rather than stop the charge for it. An overload's
                # lowering: the same within the fuse's rating, for one interval at most (`ride_through_a`).
                fits_a=fits_a,
            )
        if ride_through_a is not None and write.outcome == REGULATED_HELD and write.code == ASSIGN_RATE_LIMITED:
            self._note_ride_through(charger_entry_id, charger_controller)
        if not write.written:
            if write.outcome == REGULATED_STOPPED and decision.reason == REASON_IMPORT_TARGET_PAUSED:
                # The import target's pause went out: it holds to the hour's end from here, whatever the charger's
                # status says a moment later (`_latch_target_pauses` for one taken without this write's word).
                self._latch_target_pause(charger_entry_id)
            if write.outcome == REGULATED_STOPPED:
                # Paused (or stopped for safety): the charger is at nothing now. Remembered so the next pass
                # does not pause the stopped charger again, and the resume (`_async_maybe_resume_paused_charge`)
                # is not held back by the current it had before the pause. When: a reading the charger sent before
                # the pause shows the current before it, not a charger above the nothing written
                # (`charger_above_written`), which paused the stopped charger again on every pass until that reading
                # was too old to use (the night of 2026-11-01). Only when a stop went out, or at the first pause on
                # record: a pass that finds the stop still on its way sends nothing, and moving the time would keep
                # sliding the window in which a reading counts as the charge before the pause
                # (`_stopped_charger_reading`), so a charger that ignores the stop would never be seen drawing.
                if write.stop_sent or damper.last_written_a != 0.0:
                    self._written_at[charger_entry_id] = dt_util.utcnow().timestamp()
                damper.record_write(0.0)
            elif write.outcome == REGULATED_FLOORED:
                # The stop did not pause the charge: the charger holds it at the 6 A floor (a Peblar out of
                # pauses), and that is what is counted until a later pass pauses it.
                damper.record_write(float(DEFAULT_MIN_CURRENT_A))
            elif damper.last_written_a == damping.current_a:
                # Nothing went out: the damper must not believe it did, or the next deadband and the
                # restore would be measured against a value the charger never had. (Unless another path's
                # write was told meanwhile: that one is on the charger.)
                damper.forget_write(previous_setpoint)
            self._log_active_control_outcome(
                charger_entry_id,
                decision,
                outcome="held",
                detail=(
                    f"adapter_{write.code}"
                    if write.outcome == "held"
                    else write.code
                    if refused is None
                    else f"{write.code}_{refused}"
                ),
                yield_verdict=yield_verdict,
            )
            return write
        if damper.last_written_a != damping.current_a:
            # Another path's write was told to the site while this one was on its way (`note_charger_write`):
            # this write landed last, so it is what the charger carries.
            damper.record_write(float(setpoint))
        if previous_setpoint is None or setpoint > previous_setpoint:
            # A raise: the sun's own writes to other chargers are not given this room meanwhile.
            self._reserve_write(self._regulator_write_reservations, charger_entry_id, float(setpoint))
        writes = self._regulated_writes.setdefault(charger_entry_id, deque(maxlen=_WRITES_KEPT))
        written_at = dt_util.utcnow()
        self._written_at[charger_entry_id] = written_at.timestamp()
        writes.append((written_at, float(setpoint), previous_setpoint))
        if previous_setpoint is not None and setpoint > previous_setpoint:
            self._begin_raise_credit(charger_entry_id, written_at.timestamp(), float(setpoint))
        self._step_guard_for(charger_entry_id).note_write(
            now=written_at.timestamp(),
            previous_a=previous_setpoint,
            written_a=float(setpoint),
            site_read_at=site_read_at,
        )
        self._log_active_control_outcome(
            charger_entry_id,
            decision,
            outcome="wrote",
            detail=damping.reason,
            setpoint=setpoint,
            previous_setpoint=(
                None if previous_setpoint is None else round(previous_setpoint)
            ),
            yield_verdict=yield_verdict,
        )
        return write
