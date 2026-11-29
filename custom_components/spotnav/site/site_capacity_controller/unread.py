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
  its entity still reports is not told: a steady current on a coarse sensor is no fault to look for.
"""

from __future__ import annotations

import contextlib
import logging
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
from ...execution.controller import ChargingController, REGULATED_STOPPED
from ...runtime import controller_for
from ..measurement_source import source_from_dict
from ..regulator import (
    applyability_failure,
    DEFAULT_ZERO_MARGIN_W,
    reading_unusable,
    RegulatorDecision,
    SWITCHED_DRAWING_FROM_A,
)
from ..regulator_damping import DampingDecision
from ..site_capacity import DirectPhaseMeasurement, PHASES, SiteCapacityResult
from ..step_guard import STILL_OVER_S
from .const import REASON_UNREAD_LOWERING, START_CREDIT_S, UNREAD_STOP_CAUSE, UNREAD_TOLD_AFTER_S
from .decide.overload import known_idle, unread_still_over
from .helpers import _source_entity_ids

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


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
            start_pending=bool(charger_controller.start_pending),
            last_draw=last_draw,
            charge_since=self._charge_since.get(charger_entry_id),
            drawing_from_a=SWITCHED_DRAWING_FROM_A,
            settled_s=START_CREDIT_S,
        )

    def _update_unread(self) -> None:
        """Note, per charger with a reading configured: since when it has been in a charge, what it last drew on a
        reading that could be used, and since when its reading cannot be used in a charge; raise the Repairs notice
        once that has lasted `UNREAD_TOLD_AFTER_S` (once per charge), and take it away when it reads again or the
        charge ends."""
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
            previous = self.regulator_decisions.get(charger_entry_id)
            if not drawing or previous is None or previous.reason != REASON_UNREAD_LOWERING:
                # The overload ended with the minimum (the last recompute asked for no lowering): a later one is new.
                self._unread_lowered_at.pop(charger_entry_id, None)
            if not self._in_charge(charger_entry_id):
                # The charge is over (not only paused by load balancing): the next one may be told of again.
                self._unread_told.discard(charger_entry_id)
            request = requests.get(charger_entry_id)
            measured = None if request is None else request.measured_current_a
            phases = None if request is None else request.phases_used()
            wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
            source = source_from_dict(wiring.get(CONF_MEASURED_CURRENT_SOURCE))
            if request is None or measured is None or not phases or source is None:
                self._unread_since.pop(charger_entry_id, None)
                self._clear_unread_issue(charger_entry_id)
                continue
            if not any(reading_unusable(measured.get(phase), max_age_s) for phase in phases):
                self._last_draw[charger_entry_id] = (
                    max(measured.get(phase).value or 0.0 for phase in phases),
                    now - max(measured.get(phase).age_s or 0.0 for phase in phases),
                )
                self._unread_since.pop(charger_entry_id, None)
                self._clear_unread_issue(charger_entry_id)
                continue
            # Silent as its entities say, not only unchanged: a value its sensor keeps reporting is no fault to find.
            silent = any(
                (value := measured.get(phase)).value is None
                or value.problem is not None
                or value.report_age_s is None
                or value.report_age_s > max_age_s
                for phase in phases
            )
            if not drawing or not silent or request.known_idle:
                self._unread_since.pop(charger_entry_id, None)
                self._clear_unread_issue(charger_entry_id)
                continue
            since = self._unread_since.setdefault(charger_entry_id, now)
            if now - since >= UNREAD_TOLD_AFTER_S and charger_entry_id not in self._unread_told:
                self._unread_told.add(charger_entry_id)
                self._raise_unread_issue(charger_entry_id, sorted(_source_entity_ids(source)))

    def _raise_unread_issue(self, charger_entry_id: str, entity_ids: list[str]) -> None:
        charger = self.hass.config_entries.async_get_entry(charger_entry_id)
        sensors = ", ".join(entity_ids)
        _LOGGER.warning(
            "SpotNav site %s load balancing: charger %s charges but its own current cannot be read (%s); it is not "
            "regulated until it reads again, and lowered to its minimum if the main fuse is overloaded meanwhile",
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
        At its minimum, the site's reading is given `STILL_OVER_S` to show the overload gone; one taken later that
        still shows it stops the charge as a refused lowering is stopped (`UNREAD_STOP_CAUSE`), and the regulator's
        resume gives it back under its own rules. Nothing is read from the charger, and neither the step guard nor
        yield stepping holds it: both reckon with what the charger draws."""
        over = [
            phase for phase in decision.basis if (margin := fresh.measured_margin_a.get(phase)) is not None and margin < 0.0
        ]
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
        if not self._active_control_allowed() or self._closed:
            return
        lowering = previous_setpoint is None or previous_setpoint > minimum
        if lowering:
            damper.record_write(float(minimum))
            write = await self._async_write_regulated(
                charger_entry_id,
                charger_controller,
                decision,
                damper,
                DampingDecision(True, float(minimum), "urgent"),
                minimum,
                previous_setpoint,
                None,
                site_read_at=site_read_at,
            )
            if write.written or write.outcome == REGULATED_STOPPED:
                self._step_guard_for(charger_entry_id).note_cut_reading(site_read_at, phases_read_at)
                if write.written:
                    # At its minimum from now: the site's readings after this say whether that was enough.
                    self._unread_lowered_at[charger_entry_id] = now
                else:
                    self._unread_lowered_at.pop(charger_entry_id, None)
                return
            # Held: the charger carries no more than its minimum already, so the wait runs from when that was found.
        lowered_at = self._unread_lowered_at.setdefault(charger_entry_id, now)
        if not unread_still_over(lowered_at=lowered_at, site_read_at=site_read_at, still_over_s=STILL_OVER_S):
            if not lowering:
                self._log_active_control_outcome(
                    charger_entry_id,
                    decision,
                    outcome="held",
                    detail="overload_already_lowered",
                    previous_setpoint=None if previous_setpoint is None else round(previous_setpoint),
                )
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
            self._unread_lowered_at.pop(charger_entry_id, None)
            self._step_guard_for(charger_entry_id).note_cut_reading(site_read_at, phases_read_at)
