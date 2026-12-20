"""The site's measurement lost: per charger load balancing governs, since when it has been lost on a phase the charger
may draw on, and, after the grace, the charger stepped to its minimum until it is back."""

from __future__ import annotations

import logging
from typing import Any, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ...const import CONF_CHARGER_ENTRY_IDS, CONF_MAX_AGE_S, CONF_PHASE_WIRING, DEFAULT_MAX_AGE_S
from ...execution.controller import ChargingController
from ..measurement_problem import UNHEALTHY_STATES
from ..regulator_damping import DampingDecision
from ..regulator import (
    ApplyabilityFailure,
    direction_phases,
    measurement_lost,
    MEASUREMENT_LOST_GRACE_S,
    MEASUREMENT_LOST_REASON,
    RegulatorDecision,
)
from ..site_capacity import PHASES, SiteCapacityResult
from .decide.regulation import (
    above_minimum_by_state,
    fresh_readings_above_minimum,
    lost_hold_notice,
    lost_long_enough,
    unhealthy_since,
)
from .const import MEASUREMENT_LOST_ABOVE_MINIMUM_A, MEASUREMENT_LOST_REPEAT_S

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class MeasurementLost(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _measurement_lost_failure(self, charger_entry_id: str, result: SiteCapacityResult) -> ApplyabilityFailure | None:
        """How the site's measurement is lost on a phase this charger may draw on (`regulator.measurement_lost`), or
        `None`: always `None` for a charger load balancing does not govern (`active_control_writes`) and on a site
        that is not configured to measure at all."""
        if result.state not in UNHEALTHY_STATES or not self.active_control_writes(charger_entry_id):
            return None
        request = next(
            (request for request in self._build_requests(credit=False) if request.charger_entry_id == charger_entry_id),
            None,
        )
        if request is None:
            return None
        return measurement_lost(
            site_result=result,
            phases=direction_phases(request),
            max_age_s=float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S)),
        )

    def _update_measurement_lost(self) -> None:
        """Note, per charger, since when the site's measurement has been lost for it, and forget it once it is
        read again: from then on the regulator decides as before (it may raise again by its own rules)."""
        now = self._yield_now()
        entry_id, result = self.entry_id, self.result
        self._measurement_unhealthy_since = unhealthy_since(
            unhealthy=result.state in UNHEALTHY_STATES, since=self._measurement_unhealthy_since, now=now
        )
        stepped, lost_since, warned_at = (
            self._measurement_lost_stepped,
            self._measurement_lost_since,
            self._measurement_lost_warned_at,
        )
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            lost = self._measurement_lost_failure(charger_entry_id, result)
            if lost is None:
                held = charger_entry_id in stepped
                stepped.discard(charger_entry_id)
                warned_at.pop(charger_entry_id, None)
                since = lost_since.pop(charger_entry_id, None)
                if since is not None:
                    # Said where the hold was said; a spell shorter than the grace (or one that held nothing) was
                    # never told, so its end is not either.
                    _LOGGER.log(
                        logging.INFO if held else logging.DEBUG,
                        "SpotNav site %s load balancing: the measurement is back for charger %s after %.0f s; "
                        "regulated again",
                        entry_id,
                        charger_entry_id,
                        now - since,
                    )
                continue
            since = lost_since.setdefault(charger_entry_id, now)
            notice = lost_hold_notice(
                held=charger_entry_id in stepped,
                warned_at=warned_at.get(charger_entry_id),
                now=now,
                repeat_s=MEASUREMENT_LOST_REPEAT_S,
            )
            if notice != "none":
                if notice == "warn":
                    _LOGGER.warning(
                        "SpotNav site %s load balancing: the site's measurement is still lost (%s on %s) after "
                        "%.0f min; charger %s is held at its minimum until it is back",
                        entry_id,
                        lost.kind,
                        lost.phase,
                        (now - since) / 60.0,
                        charger_entry_id,
                    )
                warned_at[charger_entry_id] = now

    def _measurement_lost_due(self, charger_entry_id: str, result: SiteCapacityResult) -> ApplyabilityFailure | None:
        """How the measurement is lost for this charger on `result`, once it has been for `MEASUREMENT_LOST_GRACE_S`;
        else `None`."""
        since = self._measurement_lost_since.get(charger_entry_id)
        if since is None or not lost_long_enough(since, self._yield_now(), MEASUREMENT_LOST_GRACE_S):
            return None
        return self._measurement_lost_failure(charger_entry_id, result)

    def _draws_above_minimum(self, charger_entry_id: str, charger_controller: Any) -> bool:
        """Whether this charger is in a charge at a current above its minimum: what the site last gave it, or where
        the site gave it nothing it knows of (a charge that just started), its own fresh reading, or, with none,
        taken as above (a charge at an unknown current). Never a charger that is off or paused: nothing is
        started."""
        minimum = self._minimum_setpoint(charger_entry_id)
        by_state = above_minimum_by_state(
            charging=charger_controller.charging,
            start_pending=self._start_on_its_way(charger_entry_id, charger_controller),
            paused_by_balancing=charger_controller.paused_by_balancing,
            stop_settling=charger_controller.stop_settling,
            minimum_a=minimum,
            written_a=self._last_written_a(charger_entry_id),
        )
        if by_state is not None:
            return by_state
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        delivered = self._read_charger_measured_current(wiring)
        return fresh_readings_above_minimum(
            () if delivered is None else (delivered.get(phase) for phase in PHASES),
            max_age_s=float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S)),
            minimum_a=minimum,
            above_a=MEASUREMENT_LOST_ABOVE_MINIMUM_A,
        )

    async def _async_step_to_minimum(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        lost: ApplyabilityFailure,
    ) -> None:
        """Step a charger to its minimum current while the site's measurement is lost (`MEASUREMENT_LOST_GRACE_S`).

        A lowering needs no headroom proof, so `applyability_failure` (which refuses every write on a lost
        measurement) is not asked; the write goes the way of the regulator's other lowerings
        (`_async_write_regulated`: the charger's write path and its rate limit, the damper, the step guard and the
        record of writes), at once, but never as a must-lower: nothing shows an overload, so a charger that will not
        take it is not stopped, and the next pass tries again."""
        setpoint = self._minimum_setpoint(charger_entry_id)
        damper = self._damper_for(charger_entry_id)
        previous_setpoint = damper.last_written_a
        stepped = RegulatorDecision(float(setpoint), MEASUREMENT_LOST_REASON, lost.phase, decision.basis)
        damper.record_write(float(setpoint))
        if not self._active_control_allowed() or self._closed:
            damper.forget_write(previous_setpoint)
            return
        if charger_entry_id not in self._measurement_lost_stepped:
            # Said and counted once per lost spell; a write the charger refused is tried again quietly.
            self._measurement_lost_stepped.add(charger_entry_id)
            self._measurement_lost_steps += 1
            self._measurement_lost_last_step_at = dt_util.utcnow()
            _LOGGER.warning(
                "SpotNav site %s load balancing: the site's measurement is lost (%s on %s) for %.0f s or more; "
                "charger %s is held at its minimum of %sA until it is back",
                self.entry_id,
                lost.kind,
                lost.phase,
                MEASUREMENT_LOST_GRACE_S,
                charger_entry_id,
                setpoint,
            )
        await self._async_write_regulated(
            charger_entry_id,
            charger_controller,
            stepped,
            damper,
            DampingDecision(True, float(setpoint), "measurement_lost"),
            setpoint,
            previous_setpoint,
            None,
        )

    def measurement_lost_snapshot(self) -> dict[str, Any]:
        """For the diagnostics: how often a charger was stepped to its minimum on a lost measurement and when last,
        and per charger the seconds its measurement has been lost (only those it is lost for)."""
        now = self._yield_now()
        return {
            "grace_s": MEASUREMENT_LOST_GRACE_S,
            "steps_to_minimum": self._measurement_lost_steps,
            "last_step_at": None
            if self._measurement_lost_last_step_at is None
            else self._measurement_lost_last_step_at.isoformat(),
            "lost_for_s": {
                charger_entry_id: round(now - since, 1) for charger_entry_id, since in self._measurement_lost_since.items()
            },
        }
