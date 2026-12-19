"""A charge load balancing paused, given back: the resume once every phase has room for its minimum for the dwell (with
its back-off after too many), the battery probe's start and passes and their timer, and the pause as the status says
it."""

from __future__ import annotations

import logging
import math
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any, TYPE_CHECKING

from homeassistant.core import callback
from homeassistant.helpers.event import async_call_later
from homeassistant.util import dt as dt_util

from ...const import CONF_CHARGER_ENTRY_IDS, CONF_PHASE_WIRING, REGULATOR_DWELL_S
from ...runtime import controller_for
from ...loads.short_cycle import held_back
from ...util import amps_at_floor
from ..battery_probe import BatteryProbe, PROBE_IDLE_BELOW_A
from ..regulator_damping import RegulatorDamper
from ..regulator import RegulatorDecision
from ..site_capacity import SiteCapacityResult
from .const import (
    SWITCH_ONLY_CYCLE,
    DIRECTION_UNKNOWN_REASONS, REASON_CHARGER_MEASUREMENT_UNUSABLE, LIMIT_BATTERY_CHARGING_W, LIMIT_CAUSE_BATTERY_SHARES_FUSE, LIMIT_CAUSE_HOUSE_CONSUMPTION,
    LIMIT_CAUSE_IMPORT_TARGET, RESUME_BACKOFF_S, RESUME_LIMIT, RESUME_WINDOW_S,
)
from .state import BalancingPauseState
from .helpers import _plugged_in_for_resume, charge_still_wanted

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class Resume(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _cancel_probe_timer(self) -> None:
        """Drop the probe timer and every check due (a reset or a shutdown)."""
        self._probe_checks_due.clear()
        self._disarm_probe_timer()

    def _disarm_probe_timer(self) -> None:
        if self._probe_timer_cancel is not None:
            self._probe_timer_cancel()
            self._probe_timer_cancel = None
        self._probe_timer_due = None

    def _schedule_probe_check(self, delay_s: float) -> None:
        """Re-evaluate the running probes `delay_s` from now, whatever else triggers a pass.

        One timer serves every charger's probe, armed for the earliest check due: a check asked for
        later never moves an earlier one (another charger's window end) out. A check left over from a
        probe that has ended only runs one more pass."""
        now = self._yield_now()
        self._probe_checks_due.add(round(now + delay_s, 1))
        self._arm_probe_timer(now)

    def _arm_probe_timer(self, now: float) -> None:
        # A check is over once its timer (one second after it) has had its time.
        self._probe_checks_due = {due for due in self._probe_checks_due if due + 1.0 >= now}
        if not self._probe_checks_due:
            return
        due = min(self._probe_checks_due)
        if (
            self._probe_timer_cancel is not None
            and self._probe_timer_due is not None
            and now <= self._probe_timer_due + 1.0
            and self._probe_timer_due <= due
        ):
            return  # an earlier check is armed and still to come
        self._disarm_probe_timer()

        @callback
        def fire(_now: Any) -> None:
            self._probe_timer_cancel = None
            self._probe_timer_due = None
            if self._closed:
                return
            fired_at = self._yield_now()
            self._probe_checks_due = {due for due in self._probe_checks_due if due > fired_at}
            self._arm_probe_timer(fired_at)
            self._recompute()

        self._probe_timer_due = due
        self._probe_timer_cancel = async_call_later(self.hass, max(0.0, due - now) + 1.0, fire)

    def _record_probe_event(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        *,
        outcome: str,
        detail: str,
        setpoint: int | None,
        previous_setpoint: float | None,
    ) -> None:
        """One decision-log entry and one INFO line for a probe's start or end."""
        self._record_decision(
            charger_entry_id,
            decision,
            outcome=outcome,
            detail=detail,
            detail_phase=None,
            setpoint=setpoint,
            previous_setpoint=None if previous_setpoint is None else round(previous_setpoint),
            yield_verdict=None,
        )
        _LOGGER.info(
            "SpotNav site %s battery probe: charger %s %s (%s), set to %sA",
            self.entry_id,
            charger_entry_id,
            outcome,
            detail,
            setpoint,
        )

    def _charge_still_wanted(self, charger_entry_id: str, charger_controller: Any) -> bool:
        """Whether a charge balancing paused is still wanted: Auto is not paused, or the charge is a
        person's (their Start, under any pause but their own Stop), or a person's Start paused Auto (a stop,
        window end, solar off or new plan outside every window has already cleared the controller's own
        mark). When it is not wanted the mark is dropped."""
        return charge_still_wanted(self.hass, charger_entry_id, charger_controller)

    async def _async_maybe_resume_paused_charge(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        damper: RegulatorDamper,
        previous_setpoint: float | None,
    ) -> bool:
        """Restart a charge load balancing paused once the site has headroom for the minimum again.

        Only for a charge the regulator's own pause stopped and nothing has touched since, with a
        vehicle plugged in, the request on record at least the minimum, the car not drawing, every
        phase measured, and a margin of one amp above the minimum (so it does not flap) that has
        lasted for the dwell. It restarts at `min(request, allowance)`. `True` when it started.
        A charge stopped because the charger's own reading cannot be used needs no reading of the car, and room for
        all it asks for instead of its minimum (`_unread_held`).
        Never a plan's charge the car ended by itself (`car_ended_holds_charge`): no window starts that car
        again either, until its level is read or the wait ends otherwise.
        """
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(
            charger_entry_id
        ) or {}
        min_current_a = self._min_current_a(charger_entry_id)
        phases = tuple(decision.basis.keys())
        if decision.reason == REASON_CHARGER_MEASUREMENT_UNUSABLE or (
            not phases and decision.reason in DIRECTION_UNKNOWN_REASONS
        ):
            # Nothing was decided on a phase whose direction is not known, and a decision that ended at the first
            # reading it could not use has the phases before that one only: the phases the charger draws on.
            request = next(
                (r for r in self._build_requests(credit=False) if r.charger_entry_id == charger_entry_id), None
            )
            phases = tuple((None if request is None else request.phases_used()) or ())
        requested: float | None = charger_controller.requested_current_a
        switch_only = self._is_switch_only_charger(charger_controller)
        if switch_only:
            # Resumed whole or not at all: its switched current is both its minimum and what it asks for.
            min_current_a = float(math.ceil(charger_controller.switched_current().amps - 1e-9))
            requested = min_current_a
        now = self._yield_now()
        if (
            not phases
            or requested is None
            or requested < min_current_a
            or fresh.state != "observing"
            or not charger_controller.paused_by_balancing
            or not self._charge_still_wanted(charger_entry_id, charger_controller)
            or charger_controller.held_by_charger
            or not _plugged_in_for_resume(charger_controller.adapter)
            or (previous_setpoint is not None and previous_setpoint >= min_current_a)
            or charger_controller.car_ended_holds_charge
            # A hardware test holds the site's chargers stopped (`site/charger_test_hold.py`).
            or self.charger_test_hold.active
        ):
            self._resume_ready_since.pop(charger_entry_id, None)
            return False
        target_cap = self._target_start_cap(charger_entry_id)
        if target_cap is not None and target_cap < min_current_a:
            # The import target holds it back until the next clock hour, or the hour's budget has no room for even
            # its minimum.
            self._resume_ready_since.pop(charger_entry_id, None)
            return False
        delivered = self._stopped_charger_reading(charger_entry_id, wiring)
        if delivered is None and switch_only:
            phase_count, chosen = self.reckoned_phases(charger_entry_id)
            delivered = self._switched_measurement(charger_controller, phase_count, chosen, min_current_a)
        # A charge stopped because the charger's own reading cannot be used (`_unread_held`): no reading says that the
        # car draws nothing, and none will while the sensor is away. It is resumed on the site's own readings alone,
        # once every phase has room for all it asks for: what it will draw is not known, so it counts as all of it.
        # Told from the reading itself too (a phase with no number), so it holds after a restart, which remembers no hold.
        unread = charger_entry_id in self._unread_held or (
            delivered is not None and any(delivered.get(phase).value is None for phase in phases)
        )
        if delivered is None or any(
            (delivered.get(phase).value is None and not unread)
            or (delivered.get(phase).value or 0.0) >= PROBE_IDLE_BELOW_A
            for phase in phases
        ):
            return False
        margins = [fresh.measured_margin_a.get(phase) for phase in phases]
        # One amp above its minimum, so a resume at the minimum does not flap. Room for its whole request needs none:
        # the site's safety margin is in the margins already, and a 16 A request on a 16 A fuse could never have it.
        needed_a = float(requested) if unread else min_current_a + 1.0
        if any(margin is None for margin in margins) or min(margins) < needed_a:
            self._resume_ready_since.pop(charger_entry_id, None)
            return False
        since = self._resume_ready_since.setdefault(charger_entry_id, now)
        dwell_s = REGULATOR_DWELL_S
        if now - since < dwell_s:
            return False
        if switch_only and self._switch_off_too_short(charger_entry_id, now):
            # The short-cycle guard (`SWITCH_ONLY_CYCLE`): its contactor and the car's on-board charger are not switched
            # back on within minutes of the pause. The dwell stands, so the resume goes out at the first pass after.
            return False
        if getattr(charger_controller, "safety_gap_running", False) is True:
            # A safety stop's gap still runs: the core would refuse the resume. The dwell stands, so the resume goes
            # out at the first pass after the gap that still has the room.
            return False
        if self._resume_backed_off(charger_entry_id, decision, now, previous_setpoint):
            return False
        amps = amps_at_floor(
            min(float(requested), min(margins), math.inf if target_cap is None else target_cap),
            self._charger_floor_a(charger_entry_id),
        )
        started = await charger_controller.async_battery_probe_start(amps, capped=True)
        if not started:
            if getattr(charger_controller, "start_held_unwritten", False) is True:
                # Held back again because its current could not be written (`ChargingController._hold_start_unlimited`):
                # a try like any resume, so the dwell runs anew and the resumes' own limit and back-off bound them,
                # instead of a write, a read and a save at every pass.
                self._resume_ready_since.pop(charger_entry_id, None)
                self._resume_times.setdefault(charger_entry_id, deque()).append(now)
            return False
        self._resume_ready_since.pop(charger_entry_id, None)
        self._resume_times.setdefault(charger_entry_id, deque()).append(now)
        damper.record_write(float(amps))
        self._written_at[charger_entry_id] = dt_util.utcnow().timestamp()
        self._record_probe_event(
            charger_entry_id,
            decision,
            outcome="resumed",
            detail="headroom_returned",
            setpoint=amps,
            previous_setpoint=previous_setpoint,
        )
        return True

    def _resumes_in_window(self, charger_entry_id: str, now: float) -> int:
        times = self._resume_times.get(charger_entry_id)
        if not times:
            return 0
        while times and now - times[0] >= RESUME_WINDOW_S:
            times.popleft()
        return len(times)

    def _switch_off_too_short(self, charger_entry_id: str, now: float) -> bool:
        """Whether a switch-only charger's pause by load balancing is younger than the short-cycle guard's minimum off
        time (`SWITCH_ONLY_CYCLE`, `loads/short_cycle.py`), on the site's own clock (`_yield_now`)."""
        paused = self._switch_paused_at.get(charger_entry_id)
        if paused is None:
            return False
        # The guard reads instants; the site's clock is seconds of its own, so both are put on one time line.
        hold = held_back(
            want_on=True,
            on_since=None,
            off_since=datetime.fromtimestamp(paused, UTC),
            now=datetime.fromtimestamp(now, UTC),
            rules=SWITCH_ONLY_CYCLE,
        )
        if hold is None:
            del self._switch_paused_at[charger_entry_id]
        return hold is not None

    def _resume_backed_off(
        self, charger_entry_id: str, decision: RegulatorDecision, now: float, previous_setpoint: float | None
    ) -> bool:
        """Whether a resume due now is held back: `RESUME_LIMIT` resumes went out within `RESUME_WINDOW_S`, so none
        goes out for `RESUME_BACKOFF_S` (said once in the decision log, and in `balancing_resume_snapshot`)."""
        until = self._resume_backoff_until.get(charger_entry_id)
        if until is not None:
            if now < until:
                return True
            del self._resume_backoff_until[charger_entry_id]
            self._resume_times.pop(charger_entry_id, None)
            return False
        if self._resumes_in_window(charger_entry_id, now) < RESUME_LIMIT:
            return False
        self._resume_backoff_until[charger_entry_id] = now + RESUME_BACKOFF_S
        self._record_probe_event(
            charger_entry_id,
            decision,
            outcome="held",
            detail="resume_backed_off",
            setpoint=None,
            previous_setpoint=previous_setpoint,
        )
        return True

    def balancing_resume_snapshot(self) -> dict[str, dict[str, Any]]:
        """Per charger the resumes of a balancing pause within `RESUME_WINDOW_S` and the back-off left (seconds, or
        `None`), for the site sensor and the diagnostics."""
        now = self._yield_now()
        snapshot: dict[str, dict[str, Any]] = {}
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            until = self._resume_backoff_until.get(charger_entry_id)
            snapshot[charger_entry_id] = {
                "resumes_in_window": self._resumes_in_window(charger_entry_id, now),
                "backoff_remaining_s": None if until is None or until <= now else round(until - now, 1),
            }
        return snapshot

    def balancing_pause(self, charger_entry_id: str) -> BalancingPauseState | None:
        """The charge load balancing holds back at this charger, as the status says it, or `None` when it holds
        none back. `retry_at` is when it is tried again: the battery probe's or the resume's back-off end, the
        probe's first; `None` when nothing holds it back but room (the probe tries at once on a battery that fills
        the fuse, the resume after its dwell). `cause` is the battery filling the fuse (a fresh reading charging at
        least `LIMIT_BATTERY_CHARGING_W`), else the house's own consumption; the import target where it paused the
        charge this hour (`retry_at` is then the next hour's start, when it is tried again)."""
        charger_controller = controller_for(self.hass, charger_entry_id)
        if charger_controller is None or not charger_controller.paused_by_balancing:
            return None
        if getattr(charger_controller, "phase_pause_running", False) is True:
            # Stopped around a phase switch, which starts it again itself: no room is wanted for it.
            return None
        budget = self._target_budget
        if budget is not None and self._target_paused_hour.get(charger_entry_id) == budget.hour_start:
            # The import target paused it: it is tried again when the next clock hour begins.
            return BalancingPauseState(retry_at=budget.hour_end, cause=LIMIT_CAUSE_IMPORT_TARGET)
        now = self._yield_now()
        remaining: float | None = None
        probe = self._battery_probes.get(charger_entry_id)
        if probe is not None:
            remaining = probe.snapshot(now)["backoff_remaining_s"]
        if remaining is None:
            until = self._resume_backoff_until.get(charger_entry_id)
            remaining = None if until is None or until <= now else until - now
        watts = self._fresh_battery_w()
        return BalancingPauseState(
            retry_at=None if remaining is None else dt_util.utcnow() + timedelta(seconds=remaining),
            cause=(
                LIMIT_CAUSE_BATTERY_SHARES_FUSE
                if watts is not None and watts >= LIMIT_BATTERY_CHARGING_W
                else LIMIT_CAUSE_HOUSE_CONSUMPTION
            ),
        )

    async def _async_maybe_start_battery_probe(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        damper: RegulatorDamper,
        previous_setpoint: float | None,
    ) -> bool:
        """Start a battery probe of a charge load balancing paused (`BatteryProbeRunner.async_maybe_start`,
        `site/battery_probe_runner.py`); `True` when a probe was started (the pass is then this probe's). None while a
        hardware test holds the site's chargers stopped (`site/charger_test_hold.py`)."""
        if self.charger_test_hold.active:
            return False
        return await self._battery_probe_runner.async_maybe_start(
            charger_entry_id, charger_controller, decision, fresh, damper, previous_setpoint
        )

    async def _async_battery_probe_pass(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        probe: BatteryProbe,
    ) -> None:
        """One pass of a running probe (`BatteryProbeRunner.async_pass`, `site/battery_probe_runner.py`)."""
        await self._battery_probe_runner.async_pass(charger_entry_id, charger_controller, decision, fresh, probe)

    @property
    def battery_probe_snapshot(self) -> dict[str, dict[str, Any]]:
        """Per-charger battery-probe diagnostics for the site sensor and the diagnostics dump:
        state, the last outcome and why, probes so far and the back-off left. Present for every
        associated charger."""
        now = self._yield_now()
        applies = self._battery_rules_apply()
        snapshot: dict[str, dict[str, Any]] = {}
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            probe = self._battery_probes.get(charger_entry_id)
            entry: dict[str, Any] = (
                probe.snapshot(now)
                if probe is not None
                else {
                    "state": "idle",
                    "last_outcome": None,
                    "last_reason": None,
                    "last_age_s": None,
                    "backoff_remaining_s": None,
                    "probes": 0,
                    "car_refusals": 0,
                }
            )
            snapshot[charger_entry_id] = {"enabled": applies, **entry}
        return snapshot
