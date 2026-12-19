"""A charger whose own current reading cannot be used (missing, unknown, on one phase only, or unchanged for longer
than the maximum age) while its charge runs: what the site remembers of it, the Repairs notice that names its sensor,
and its lowering to the minimum, then its stop, while the site's own measurement shows an overload.

The regulator decides the lowering (`regulator.unread_lowering`); this is what the site reads for it and does with it:

* what the charger last drew on a reading that could be used, and since when it has been in a charge, so a charger
  known to be idle is left alone (`_known_idle`: an OCPP charge point sends no meter values while no transaction runs);
* the lowering written at once as any lowering the fuse needs (refused, the charge is stopped), and the charge stopped
  as a refused lowering is when the site's reading still shows the overload `STILL_OVER_S` after the charger was at its
  minimum (`_async_apply_unread_lowering`);
* with no overload nothing is written: once it has lasted `UNREAD_TOLD_AFTER_S` a Repairs notice names the sensor, at
  most once per charge, gone when it reads again or the charge ends (`_update_unread`). A reading only unchanged that
  its entity still reports is not told: a steady current on a coarse sensor is no fault to look for;
* a charger the rule lowered or stopped is held (`_unread_held`) until its reading is back or the car is unplugged: its
  notice is raised at once and kept, and its charge is resumed, with a safety stop's own gap, once the site's readings
  have room for all it asks for (`Resume._async_maybe_resume_paused_charge`).
"""

from __future__ import annotations

import contextlib
import logging
from dataclasses import replace
from datetime import datetime
from collections.abc import Sequence
from typing import Any, TYPE_CHECKING

from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from ...const import (
    CHARGER_CURRENT_UNREAD_ISSUE,
    CONF_CHARGER_ENTRY_IDS,
    CONF_MAX_AGE_S,
    CONF_MEASURED_CURRENT_SOURCE,
    CONF_PHASE_WIRING,
    DEFAULT_MAX_AGE_S,
    DOMAIN,
)
from ...notifications.safety import CASE_CHARGER_UNREAD, SafetyCase
from ...execution.controller import ChargingController, REGULATED_SHUT_DOWN, REGULATED_STOPPED, REGULATED_STOPPING
from ...runtime import controller_for
from ..measurement_source import PhaseMeasurementSource, source_from_dict
from ..regulator import (
    applyability_failure,
    DEFAULT_ZERO_MARGIN_W,
    reading_unusable,
    RegulatorDecision,
    SWITCHED_DRAWING_FROM_A,
)
from ..regulator_damping import DampingDecision
from ..site_capacity import DirectPhaseMeasurement, PhaseName, PHASES, SiteCapacityResult
from ..step_guard import IN_FLIGHT_S, STILL_OVER_S
from .const import START_CREDIT_S, UNREAD_STOP_CAUSE, UNREAD_TOLD_AFTER_S
from .decide.overload import (
    known_idle,
    phase_read_at,
    unread_fits_export,
    unread_over_phases,
    unread_step_a,
    unread_still_over,
)
from .helpers import _source_entity_ids

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


def _failing_entity_ids(source: PhaseMeasurementSource, phases: Sequence[PhaseName]) -> list[str]:
    """The entities to check for these phases: each phase's own where the source has one per phase, else the one
    entity that carries them all."""
    if source.kind == "separate_entities" and source.entity_ids:
        named = sorted({source.entity_ids[phase] for phase in phases if phase in source.entity_ids})
        if named:
            return named
    return sorted(_source_entity_ids(source))


def unread_issue_id(charger_entry_id: str) -> str:
    """The id of a charger's Repairs notice for a current that cannot be read."""
    return f"{CHARGER_CURRENT_UNREAD_ISSUE}_{charger_entry_id}"


class Unread(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _known_idle(
        self, charger_entry_id: str, charger_controller: Any, measured: DirectPhaseMeasurement | None
    ) -> bool:
        """Whether this charger, were its own reading unusable, is known to draw nothing (`decide.known_idle`): by its
        last usable reading, or, with none remembered (a restart), by the value its sensors still show and when they
        last reported it."""
        if charger_controller is None or measured is None:
            return False
        last_draw = self._last_draw.get(charger_entry_id)
        if last_draw is None:
            values = [measured.get(phase) for phase in PHASES]
            if all(value.value is not None and value.problem is None and value.age_s is not None for value in values):
                now = dt_util.utcnow().timestamp()
                ages = [value.age_s if value.report_age_s is None else min(value.age_s, value.report_age_s) for value in values]  # type: ignore[type-var]
                last_draw = (max(value.value for value in values), now - max(ages))  # type: ignore[type-var,operator]
        return known_idle(
            start_pending=self._start_on_its_way(charger_entry_id, charger_controller),
            last_draw=last_draw,
            charge_since=self._charge_since.get(charger_entry_id),
            drawing_from_a=SWITCHED_DRAWING_FROM_A,
            settled_s=START_CREDIT_S,
        )

    def _update_unread(self) -> None:
        """Note, per charger with a reading configured: since when it has been in a charge, what it last drew on a
        reading that could be used, and since when its reading has been silent while it charges; raise the Repairs
        notice once that has lasted `UNREAD_TOLD_AFTER_S` (once per charge), and take it away when it reads again
        or the charge is over. A pause by load balancing neither counts nor clears: a paused charge point sends no
        meter values, and the charge is not over.

        A charger this rule has lowered or stopped (`_unread_held`, with its notice raised then) keeps both until its
        reading is back or the car is unplugged, whatever becomes of the charge in between."""
        now = dt_util.utcnow().timestamp()
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        requests = {request.charger_entry_id: request for request in self._build_requests(credit=False)}
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            charger_controller = controller_for(self.hass, charger_entry_id)
            drawing = charger_controller is not None and bool(
                charger_controller.charging or charger_controller.start_pending
            )
            if drawing:
                self._charge_since.setdefault(charger_entry_id, now)
            else:
                self._charge_since.pop(charger_entry_id, None)
            in_charge = self._in_charge(charger_entry_id)
            connected = None if charger_controller is None else charger_controller.adapter.vehicle_connected()
            unplugged = connected is False or (connected is None and not in_charge)
            if unplugged:
                # Where the charger cannot say whether a car is there, the charge being over stands in for it.
                self._unread_held.discard(charger_entry_id)
            held = charger_entry_id in self._unread_held
            if unplugged or (not in_charge and not held):
                # The charge is over (not only paused by load balancing): the next one may be told of again.
                self._unread_told.discard(charger_entry_id)
            request = requests.get(charger_entry_id)
            measured = None if request is None else request.measured_current_a
            phases = None if request is None else request.phases_used()
            wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
            source = source_from_dict(wiring.get(CONF_MEASURED_CURRENT_SOURCE))
            if request is None or measured is None or not phases or source is None:
                self._unread_since.pop(charger_entry_id, None)
                self._unread_held.discard(charger_entry_id)
                self._clear_unread_issue(charger_entry_id)
                continue
            if not any(reading_unusable(measured.get(phase), max_age_s) for phase in phases):
                self._last_draw[charger_entry_id] = (
                    max(measured.get(phase).value or 0.0 for phase in phases),
                    now - max(measured.get(phase).age_s or 0.0 for phase in phases),
                )
                self._unread_since.pop(charger_entry_id, None)
                self._unread_held.discard(charger_entry_id)
                self._clear_unread_issue(charger_entry_id)
                continue
            if held:
                self._unread_since.pop(charger_entry_id, None)
                continue
            if not in_charge or unplugged:
                self._unread_since.pop(charger_entry_id, None)
                self._clear_unread_issue(charger_entry_id)
                continue
            if not drawing:
                # Paused by load balancing: nothing is learnt of the sensor, and a notice that stands stays. A sensor
                # that shows no number at all holds the charge as this rule's (the resume then asks for room for all
                # of its request) and is told: so it is after a restart, which remembers neither.
                self._unread_since.pop(charger_entry_id, None)
                if any(measured.get(phase).value is None for phase in phases):
                    self._hold_unread(charger_entry_id, no_number=True)
                continue
            # Silent as its entities say, not only unchanged: a value its sensor keeps reporting is no fault to find.
            silent: list[PhaseName] = [
                phase
                for phase in phases
                if (value := measured.get(phase)).value is None
                or value.problem is not None
                or value.report_age_s is None
                or value.report_age_s > max_age_s
            ]
            if not silent or request.known_idle:
                self._unread_since.pop(charger_entry_id, None)
                self._clear_unread_issue(charger_entry_id)
                continue
            since = self._unread_since.setdefault(charger_entry_id, now)
            if now - since >= UNREAD_TOLD_AFTER_S and charger_entry_id not in self._unread_told:
                self._unread_told.add(charger_entry_id)
                self._raise_unread_issue(charger_entry_id, _failing_entity_ids(source, silent))

    def _hold_unread(self, charger_entry_id: str, *, no_number: bool = False) -> None:
        """This rule lowered or stopped the charger, or holds its paused charge with no number to read (`no_number`):
        held from now (`_unread_held`). Its notice is raised whenever it becomes held, however short the reading has
        been away and whatever the charge was told of before; only a notice that already stands is not raised again.
        It names the sensors of the phases the charger draws on that cannot be used; with `no_number`, those that
        show no number at all (a paused charge point's other values are merely old)."""
        if charger_entry_id in self._unread_held:
            return
        self._unread_held.add(charger_entry_id)
        self._unread_told.add(charger_entry_id)
        if charger_entry_id in self._unread_issues:
            return
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        source = source_from_dict(wiring.get(CONF_MEASURED_CURRENT_SOURCE))
        # As the regulator reads it: the phases it draws on, a flat 0 A aged by its sensor's reports.
        request = next(
            (r for r in self._build_requests(credit=False) if r.charger_entry_id == charger_entry_id), None
        )
        measured = None if request is None else request.measured_current_a
        if source is None or request is None or measured is None:
            return
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        failing: list[PhaseName] = [
            phase
            for phase in request.phases_used() or PHASES
            if (measured.get(phase).value is None if no_number else reading_unusable(measured.get(phase), max_age_s))
        ]
        self._raise_unread_issue(charger_entry_id, _failing_entity_ids(source, failing))

    def unread_safety_cases(self, _now: datetime) -> list[SafetyCase] | None:
        """The chargers this rule holds lowered or paused (`_unread_held`), for the safety notices
        (`notifications/safety_notice.py`): each to the phones that follow that charger. A reading only missing, with
        no overload and nothing lowered, stays the Repairs notice alone: nothing was changed for the person. `None`
        (not judged) until load balancing has made its first decision after a start: what it holds is not kept, so
        what was told before then stands."""
        if not self._unread_judged:
            return None
        out = []
        for charger_entry_id in sorted(self._unread_held):
            charger = self.hass.config_entries.async_get_entry(charger_entry_id)
            name = charger_entry_id if charger is None else charger.title
            out.append(SafetyCase(CASE_CHARGER_UNREAD, name, key=charger_entry_id, charger=charger_entry_id))
        return out

    def _raise_unread_issue(self, charger_entry_id: str, entity_ids: list[str]) -> None:
        charger = self.hass.config_entries.async_get_entry(charger_entry_id)
        sensors = ", ".join(entity_ids)
        _LOGGER.warning(
            "SpotNav site %s load balancing: the own current of charger %s cannot be read (%s); it is not regulated "
            "until it reads again. If the main fuse is overloaded meanwhile it is lowered to its minimum, then paused, "
            "and a paused charge is resumed once there is room for all it asks for",
            self.entry_id,
            charger_entry_id,
            sensors,
        )
        self._unread_issues.add(charger_entry_id)
        with contextlib.suppress(Exception):  # the notice is words only: never in a decision's way
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                unread_issue_id(charger_entry_id),
                is_fixable=False,
                severity=ir.IssueSeverity.WARNING,
                translation_key=CHARGER_CURRENT_UNREAD_ISSUE,
                translation_placeholders={
                    "charger": charger_entry_id if charger is None else charger.title,
                    "sensor": sensors,
                },
            )

    def _clear_unread_issue(self, charger_entry_id: str) -> None:
        if charger_entry_id not in self._unread_issues:
            return
        self._unread_issues.discard(charger_entry_id)
        with contextlib.suppress(Exception):  # the notice is words only: never in a decision's way
            ir.async_delete_issue(self.hass, DOMAIN, unread_issue_id(charger_entry_id))

    def _clear_unread_issues(self, *, left_over: bool = False) -> None:
        """Take away every notice this run raised (a shutdown), or with `left_over` any a run before it left for the
        site's chargers (a start: what a charge was told of is not remembered across one)."""
        ids = (
            list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []) if left_over else list(self._unread_issues)
        )
        self._unread_issues.update(ids)
        for charger_entry_id in ids:
            self._clear_unread_issue(charger_entry_id)

    async def _async_apply_unread_lowering(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
    ) -> None:
        """Write a `regulator.unread_lowering` decision: a charger whose own reading cannot be used, on a site whose
        own measurement shows an overload on a phase it draws on. Only while the fresh reading still shows it (and,
        where the direction is known, the same direction: `applyability_failure`).

        Above its minimum, or at a current not known here, it is lowered to the minimum at once, as a lowering the
        fuse needs: a charger that will not take it is stopped (`ChargingController.async_apply_regulated_current`).
        Where a phase that nets to export has less room than that step takes off, it is lowered as far as the room
        allows (`decide.overload.unread_step_a`), and again at the next pass.
        At its minimum, the site's reading is given `STILL_OVER_S` to show the overload gone (`IN_FLIGHT_S` where its
        value never changes); one taken later that still shows it stops the charge as a refused lowering is stopped (`UNREAD_STOP_CAUSE`), and the regulator's
        resume gives it back under its own rules. The wait is dropped by the first recompute that asks for no such
        lowering (`_forget_ended_waits`): a later overload has its own. Nothing is read from the charger, and neither the step guard nor
        yield stepping holds it: both reckon with what the charger draws."""
        over = unread_over_phases(
            decision, fresh.measured_margin_a, fresh.phase_direction_source, fresh.phase_signed_active_power_w
        )
        failure = (
            applyability_failure(
                decision=decision,
                signed_active_power_w=fresh.phase_signed_active_power_w,
                signed_active_power_age_s=fresh.phase_signed_active_power_age_s,
                signed_active_power_reason=fresh.phase_signed_active_power_reason,
                max_age_s=max_age_s,
                zero_margin_w=DEFAULT_ZERO_MARGIN_W,
            )
            if decision.overload
            else None
        )
        if fresh.state != "observing" or not over or failure is not None:
            self._log_active_control_outcome(
                charger_entry_id,
                decision,
                outcome="held",
                detail="overload_over" if failure is None else failure.kind,
                detail_phase=None if failure is None else failure.phase,
            )
            return
        if charger_controller.stop_settling or charger_controller.paused_by_balancing:
            # A stop of ours is on its way, or the charge is paused: nothing lower can be asked of it.
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="overload_already_lowered")
            return
        damper = self._damper_for(charger_entry_id)
        minimum = self._minimum_setpoint(charger_entry_id)
        previous_setpoint = self._forget_pause_when_charging(
            damper, charger_controller, damper.last_written_a, self._min_current_a(charger_entry_id), float(minimum)
        )
        limiting_phase = min(over, key=lambda phase: fresh.measured_margin_a[phase])  # type: ignore[arg-type,return-value]
        site_read_at = self._phase_read_at(fresh, limiting_phase)
        phases_read_at = self._phases_read_at(fresh)
        now = dt_util.utcnow().timestamp()
        # When the over phase's value last changed: the wait at the minimum ends on a reading that is new, or, where
        # the meter shows the very same value all along, on one reported again long enough after (`unread_still_over`).
        site_changed_at = phase_read_at(
            reported_at=None,
            signed_age_s=fresh.phase_signed_active_power_age_s.get(limiting_phase),
            age_s=fresh.phase_age_s.get(limiting_phase),
            now=now,
        )
        if not self._active_control_allowed() or self._closed:
            return
        self._unread_over_seen_at[charger_entry_id] = now
        # What it is lowered from: what the site wrote; with nothing on record (a restart), what the charger itself
        # carries, read from it now; only with neither, all it asks for. A charger found at its minimum goes on to
        # the wait and the stop below.
        from_a = previous_setpoint
        if from_a is None:
            from_a = await charger_controller.async_carried_a()
            if not self._active_control_allowed() or self._closed:
                return
        if from_a is None:
            from_a = next((basis.requested_current_a for basis in decision.basis.values()), None)
        lowering = from_a is None or from_a > minimum
        if lowering:
            setpoint = (
                float(minimum)
                if from_a is None
                else unread_step_a(decision, fresh.measured_margin_a, from_a=from_a, minimum_a=float(minimum))
            )
            if setpoint is None:
                # A phase that nets to export has no room for even an amp off the charger: kept where it is, said once.
                self._log_active_control_outcome(
                    charger_entry_id, decision, outcome="held", detail="step_no_room_on_export"
                )
                return
            # One reading of the phase that exports, one step: its room was reckoned with the charger's draw before
            # the last step, and a second step on the same reading would count that room twice.
            exporting: list[PhaseName] = [
                phase for phase, basis in decision.basis.items() if basis.direction == "net_export"
            ]
            export_read_at = min(
                (at for at in (self._phase_read_at(fresh, phase) for phase in exporting) if at is not None), default=None
            )
            stepped_on = self._unread_stepped_on.get(charger_entry_id)
            if stepped_on is not None and export_read_at is not None and export_read_at <= stepped_on:
                self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="held_same_reading")
                return
            at_minimum = setpoint <= minimum
            damper.record_write(setpoint)
            write = await self._async_write_regulated(
                charger_entry_id,
                charger_controller,
                decision if at_minimum else replace(decision, proposed_current_a=setpoint),
                damper,
                DampingDecision(True, setpoint, "urgent"),
                minimum if at_minimum else int(setpoint),
                previous_setpoint,
                None,
                site_read_at=site_read_at,
            )
            if write.written or write.outcome == REGULATED_STOPPED:
                self._hold_unread(charger_entry_id)
                self._note_cut_reading(charger_entry_id, site_read_at, phases_read_at)
                if write.written and export_read_at is not None:
                    self._unread_stepped_on[charger_entry_id] = export_read_at
                if write.written and at_minimum:
                    # At its minimum from now: the site's readings after this say whether that was enough.
                    self._unread_lowered_at[charger_entry_id] = now
                else:
                    self._unread_lowered_at.pop(charger_entry_id, None)
                return
            if not at_minimum:
                # A step part of the way that was not taken: asked again at the next pass. Refused by the charger with
                # no stop, it carries no more than that already (`ChargingController.async_apply_regulated_current`),
                # so the next step is reckoned from there.
                if write.code not in (REGULATED_STOPPING, REGULATED_SHUT_DOWN, "stop_failed"):
                    damper.record_write(setpoint)
                return
            # Held: the charger carries no more than its minimum already, so the wait runs from when that was found
            # (and on, whatever the damper has on record: `_forget_ended_waits`).
        lowered_at = self._unread_lowered_at.setdefault(charger_entry_id, now)
        if not unread_still_over(
            lowered_at=lowered_at,
            site_changed_at=site_changed_at,
            site_reported_at=site_read_at,
            still_over_s=STILL_OVER_S,
            unchanged_s=IN_FLIGHT_S,
        ):
            if not lowering:
                self._log_active_control_outcome(
                    charger_entry_id,
                    decision,
                    outcome="held",
                    detail="overload_already_lowered",
                    previous_setpoint=None if previous_setpoint is None else round(previous_setpoint),
                )
            return
        if not unread_fits_export(decision, fresh.measured_margin_a, float(minimum)):
            # A phase that nets to export has no room for the minimum the stop takes off: kept at its minimum, said
            # once (the log keeps one line per outcome).
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="stop_no_room_on_export")
            return
        write = await self._async_write_regulated(
            charger_entry_id,
            charger_controller,
            decision,
            damper,
            DampingDecision(True, 0.0, "urgent"),
            0,
            previous_setpoint,
            None,
            site_read_at=site_read_at,
            refused=UNREAD_STOP_CAUSE,
        )
        if write.outcome == REGULATED_STOPPED:
            self._hold_unread(charger_entry_id)
            self._unread_lowered_at.pop(charger_entry_id, None)
            self._note_cut_reading(charger_entry_id, site_read_at, phases_read_at)
