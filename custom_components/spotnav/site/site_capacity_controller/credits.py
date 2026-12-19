"""What a charger is credited with while its own reading lags: a start's draw by the site's rise since it went out (less
what the other chargers and the home battery account for), a raise's step where the site shows the car took it, and
the reservations of starts and writes on their way, with what a start may be given now."""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ...const import (
    CONF_BATTERY_PER_PHASE_SOURCE,
    CONF_CHARGER_ENTRY_IDS,
    CONF_MAX_AGE_S,
    CONF_MEASUREMENT_MODE,
    DEFAULT_MAX_AGE_S,
    MEASUREMENT_MODE_DIRECT,
)
from ...execution.charge_progress import START_ACK_TIMEOUT_S
from ...execution.chargers.base import WRITE_SESSION_START, WRITE_SOLAR
from ...runtime import controller_for
from ..measurement_source import read_phase_measurement, source_from_dict
from ..battery_probe import PROBE_IDLE_BELOW_A
from ..step_guard import CATCH_UP_S
from ..site_capacity import (
    ChargerRequest,
    classify_current,
    DirectPhaseMeasurement,
    PhaseName,
    PHASES,
    PhaseValue,
    SiteCapacityResult,
)
from .const import (
    _WRITES_KEPT, RAISE_CREDIT_LOWERING_SETTLE_S, RAISE_CREDIT_STEP_TOLERANCE_A, START_CREDIT_S, START_RESERVATION_S,
)
from .decide.credits import (
    battery_fall_credit,
    drawn_a,
    expired_reservations,
    last_lowered_at,
    lowered_still_over,
    others_rise_a,
    raise_credit_a,
    raise_credit_begun,
    raise_credit_in_force,
    raise_credit_writes,
    raise_matches,
    raise_reading_caught_up,
    shows_car,
    start_allowance_a,
    start_allowance_for_battery,
    start_credit_a,
    start_credit_cap,
    start_credit_life_s,
    start_needs_a,
    start_report_lag_s,
    undrawn_a,
    written_at_reading,
)
from .state import RaiseCredit, StartCredit

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class Credits(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def start_credit_snapshot(self) -> dict[str, dict[str, Any]]:
        """The start credits in force, for the diagnostics: per charger the amps, the seconds since the start and
        the amps credited per phase on the last decision."""
        now = self._yield_now()
        return {
            charger_entry_id: {
                "amps": credit.amps,
                "age_s": round(now - credit.since, 1),
                "credited_a": dict(self._credited_a.get(charger_entry_id) or {}),
            }
            for charger_entry_id, credit in self._start_credits.items()
        }

    def _begin_start_credit(
        self,
        charger_entry_id: str,
        amps: float,
        baseline: Mapping[PhaseName, float | None],
        battery: tuple[float | None, dict[PhaseName, float] | None],
        *,
        sent: bool = False,
    ) -> None:
        self._start_credits.pop(charger_entry_id, None)
        self._credited_a.pop(charger_entry_id, None)
        self._start_credit_seq += 1
        self._start_credits[charger_entry_id] = StartCredit(
            float(amps),
            self._yield_now(),
            dict(baseline),
            {
                other: draw
                for other, draw in self._drawn_a(self._build_requests(credit=False)).items()
                if other != charger_entry_id
            },
            self._start_credit_seq,
            battery[0],
            battery[1],
            sent,
        )

    def _drawn_a(
        self, requests: list[ChargerRequest], *, credited: bool = True
    ) -> dict[str, dict[PhaseName, float]]:
        """What each charger draws per phase: its own reading, or (with `credited`) what its start or its last raise
        was credited with on the last decision where that is more."""
        return {
            request.charger_entry_id: drawn_a(
                request.measured_current_a,
                request.phases_used() or (),
                (
                    [
                        self._credited_a.get(request.charger_entry_id) or {},
                        self._raise_credited_a.get(request.charger_entry_id) or {},
                    ]
                    if credited
                    else []
                ),
            )
            for request in requests
        }

    def _end_start_credit(self, charger_entry_id: str) -> None:
        self._start_credits.pop(charger_entry_id, None)
        self._credited_a.pop(charger_entry_id, None)

    def _observe_charger_starts(
        self, previous: SiteCapacityResult, previous_battery: tuple[float | None, dict[PhaseName, float] | None]
    ) -> None:
        """A charger seen charging that was not (it began by itself, or a start of ours without a reservation):
        its start is credited as one of ours is, against the site's current and the battery's power before this
        recompute."""
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            charger_controller = controller_for(self.hass, charger_entry_id)
            charging = charger_controller is not None and bool(charger_controller.charging)
            was = self._seen_charging.get(charger_entry_id)
            self._seen_charging[charger_entry_id] = charging
            if not charging:
                if charger_controller is None or not self._start_on_its_way(charger_entry_id, charger_controller):
                    self._end_start_credit(charger_entry_id)
                continue
            if was is False and charger_entry_id not in self._start_credits:
                amps = charger_controller.resolve_current().amps
                if amps is not None and amps > 0:
                    self._begin_start_credit(
                        charger_entry_id, amps, previous.measured_phase_current_a, previous_battery
                    )

    def _start_report_interval_s(self, charger_entry_id: str, charger_controller: Any) -> float:
        """How far apart (s) this charger's own reports come: the slowest of its reading's entities, once each one's
        cadence is known (`ReportCadence`); else the least time its write policy keeps between two writes, which is
        a cloud's round (`WritePolicy.min_interval_s`); 0 where neither says."""
        entity_ids = self._charger_reading_entity_ids().get(charger_entry_id) or []
        intervals = [self._cadence.interval_s(entity_id) for entity_id in entity_ids]
        known = [interval for interval in intervals if interval is not None]
        if known and len(known) == len(intervals):
            return max(known)
        policy = getattr(getattr(charger_controller, "adapter", None), "policy", None)
        interval = getattr(policy, "min_interval_s", None)
        return float(interval) if isinstance(interval, (int, float)) and not isinstance(interval, bool) else 0.0

    def _start_credit_life_s(self, charger_entry_id: str) -> float:
        """How long this charger's start credit lasts (`start_credit_life_s`): `START_CREDIT_S`, longer for a charger
        whose reports come further apart."""
        return start_credit_life_s(
            self._start_report_interval_s(charger_entry_id, controller_for(self.hass, charger_entry_id)),
            ack_s=START_ACK_TIMEOUT_S,
            least_s=START_CREDIT_S,
            most_s=START_RESERVATION_S,
        )

    def _start_on_its_way(self, charger_entry_id: str, charger_controller: Any) -> bool:
        """Whether a start of ours is on its way to this charger as the site reckons it: still pending at the charger
        (`ChargingController.start_pending`), or past that but not reported yet (`_start_unreported`). Such a charger
        asks for what it was given and is never known idle, so an overload meanwhile lowers it as any charge."""
        return bool(charger_controller.start_pending) or self._start_unreported(charger_entry_id, charger_controller)

    def _start_unreported(self, charger_entry_id: str, charger_controller: Any) -> bool:
        """Whether a start of ours (`reserve_start`) may still be on its way to this charger, or taken by the car with
        the charger not saying so yet: its credit was begun before the start command went out, and a charger read
        over a cloud says "Charging" only at its next report, which may come after its start no longer counts as
        pending (`START_ACK_TIMEOUT_S`). 2026-12-19 10:30: a Charge Amps polled every 30 s said "Charging" 30.04 s
        after its start; the credit ended 10 ms before it, and the one begun when it said so started from a reading
        that already carried the car. For as long as its reports may lag (`start_report_lag_s`) its credit stands;
        after that a charger still not charging draws nothing of its own, and the credit ends."""
        credit = self._start_credits.get(charger_entry_id)
        if credit is None or not credit.sent:
            return False
        lag_s = start_report_lag_s(
            self._start_report_interval_s(charger_entry_id, charger_controller),
            ack_s=START_ACK_TIMEOUT_S,
            life_s=self._start_credit_life_s(charger_entry_id),
        )
        return self._yield_now() - credit.since <= lag_s

    def _credited_measurements(
        self, requests: list[ChargerRequest], site_a: Mapping[PhaseName, float | None]
    ) -> dict[str, DirectPhaseMeasurement]:
        """Each charger just started credited with the draw the site shows it took, where that is more than its own
        reading; the chargers not credited are left out.

        While a start credit holds (`START_CREDIT_S`, longer for a charger reported seldom: `_start_credit_life_s`) and the charger's own reading still shows it drawing nothing
        on every phase it uses, each such phase is credited with what the site's current rose by since the start,
        never more than the charger was given: the amps of the start, the current on record, and what the
        regulator last wrote, whichever is least. Exactly as a measured draw would be. One rise is credited once:
        the credits are taken in the order the starts went out, and each gets only what the site rose by that the
        other chargers' draws (their readings, or the credits before it) do not already account for, plus what the
        home battery stopped drawing since (less what it began to draw), on fresh readings of it then and now: a
        battery that stops charging as the car starts (05:15 on 2026-11-01, 8 kW off as the car's 14.6 A came on)
        leaves a rise far smaller than the car's draw (`_battery_fall_credit`). A reading
        that is missing, unusable or stale credits nothing (it stays what it is). Once the charger's own reading
        shows it drawing, the measurement counts and the credit ends. The credit never hides an overload: the
        site's current itself is never changed, only how much of it is the car's, so a phase over the fuse with
        the credit applied is still over the fuse and is lowered or paused at once. Nor does it ever raise a
        charger (`START_CREDIT_RAISE_TOLERANCE_A`).
        """
        if not self._start_credits:
            return {}
        by_id = {request.charger_entry_id: request for request in requests}
        # Every charger by its own reading; a credit taken below then counts for the credits after it.
        drawn = self._drawn_a(requests, credited=False)
        now = self._yield_now()
        battery_now = self._battery_reading()
        result: dict[str, DirectPhaseMeasurement] = {}
        for charger_entry_id, credit in sorted(
            self._start_credits.items(), key=lambda item: (item[1].since, item[1].seq)
        ):
            request = by_id.get(charger_entry_id)
            measured = None if request is None else request.measured_current_a
            phases = None if request is None else request.phases_used()
            if measured is None or not phases:
                continue
            if now - credit.since > self._start_credit_life_s(charger_entry_id):
                self._end_start_credit(charger_entry_id)
                continue
            values = {phase: measured.get(phase) for phase in phases}
            if shows_car(values.values(), PROBE_IDLE_BELOW_A):
                # The charger's own reading shows the car: it counts from now on.
                self._end_start_credit(charger_entry_id)
                continue
            given = [credit.amps]
            charger_controller = controller_for(self.hass, charger_entry_id)
            if charger_controller is not None:
                requested = charger_controller.resolve_current().amps
                if requested is not None:
                    given.append(float(requested))
            damper = self._dampers.get(charger_entry_id)
            written = None if damper is None else damper.last_written_a
            credited: dict[PhaseName, float] = {}
            replaced: dict[PhaseName, PhaseValue] = {}
            # What the other chargers began to draw since this start, per phase, is theirs, not this charger's.
            theirs_by_phase = {phase: others_rise_a(drawn, credit.others_a, charger_entry_id, phase) for phase in PHASES}
            battery_bound = self._battery_fall_credit(
                credit, battery_now, site_a, theirs_by_phase, tuple(values), self.site_phases
            )
            for phase, value in values.items():
                if value.value is None or value.problem is not None:
                    continue
                # What the regulator last wrote, as far as this phase's reading can show it: a reading taken before
                # that write still shows the current before it (`_written_at_reading`).
                in_force = self._written_at_reading(charger_entry_id, written, self._reading_at(phase))
                # A rise below what counts as drawing is the house's flicker, not a car.
                amps = start_credit_a(
                    value=value,
                    cap_a=start_credit_cap(given, in_force),
                    now_a=site_a.get(phase),
                    before_a=credit.baseline_a.get(phase),
                    theirs_a=theirs_by_phase[phase],
                    battery_bound_a=None if battery_bound is None else battery_bound.get(phase),
                    idle_below_a=PROBE_IDLE_BELOW_A,
                )
                if amps is not None:
                    credited[phase] = round(amps, 2)
                    replaced[phase] = replace(value, value=amps)
                    drawn.setdefault(charger_entry_id, {})[phase] = amps
            self._credited_a[charger_entry_id] = credited
            if replaced:
                result[charger_entry_id] = DirectPhaseMeasurement(
                    l1=replaced.get("L1", measured.l1),
                    l2=replaced.get("L2", measured.l2),
                    l3=replaced.get("L3", measured.l3),
                )
        return result

    def _battery_reading(self) -> tuple[float | None, dict[PhaseName, float] | None]:
        """The home battery's power (W, positive while it charges) on a fresh reading, else `None`, and its current
        per phase (A, positive while it charges) where the site reads it per phase (`CONF_BATTERY_PER_PHASE_SOURCE`)
        and every phase is fresh and usable, else `None`. The per-phase reading is a magnitude: its sign is the
        power's, so it needs the fresh power too."""
        watts = self._fresh_battery_w()
        if watts is None:
            return None, None
        source = source_from_dict(self.config.get(CONF_BATTERY_PER_PHASE_SOURCE))
        if source is None:
            return watts, None
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        values = read_phase_measurement(self.hass, source, classify_current)
        sign = 1.0 if watts >= 0.0 else -1.0
        per_phase: dict[PhaseName, float] = {}
        for phase in PHASES:
            value = values[phase]
            if value.value is None or value.problem is not None or value.age_s is None or value.age_s > max_age_s:
                return watts, None
            per_phase[phase] = sign * abs(float(value.value))
        return watts, per_phase

    @staticmethod
    def _battery_fall_credit(
        credit: StartCredit,
        battery_now: tuple[float | None, dict[PhaseName, float] | None],
        site_a: Mapping[PhaseName, float | None],
        theirs_by_phase: Mapping[PhaseName, float],
        car_phases: tuple[PhaseName, ...],
        site_phases: tuple[PhaseName, ...] = PHASES,
    ) -> dict[PhaseName, float] | None:
        """What a just-started car drew per phase it uses, by the site's rise since the start and what the home battery
        stopped drawing since, where the battery changed; `None` where it cannot be said (no fresh battery reading at
        the start or now, a site phase unread), and the rise alone then counts.

        With the battery read per phase, each phase is credited its own rise plus its own fall. With its power alone
        nothing says on which phases it fell, and an equal split would credit a phase it is not on (a single-phase
        battery) with a fall that never was there. What the site shows whatever the split: the car draws the same on
        each phase it uses, so what it drew is the site's rise over every phase plus the battery's whole fall, shared
        over the car's phases. No phase is credited more than its own rise plus that whole fall, nor, where the battery
        began to draw more, more than its own rise."""
        return battery_fall_credit(credit, battery_now, site_a, theirs_by_phase, car_phases, site_phases)

    def _begin_raise_credit(self, charger_entry_id: str, at: float, amps: float) -> None:
        """The regulator raised this charger to `amps` at `at` (epoch seconds): what the site rises by from the
        readings just before may be the car's, until its own reading has had the time to show it
        (`_raise_credited_measurements`). A raise on one still open is measured from the readings before that one;
        a charger not drawing on every phase it uses, or drawing on one phase only, is credited nothing (a start has
        its own credit)."""
        earlier = self._raise_credits.get(charger_entry_id)
        if earlier is not None:
            self._raise_credits[charger_entry_id] = replace(earlier, writes=(*earlier.writes, (at, amps)))
            return
        requests = self._build_requests(credit=False)
        request = next((r for r in requests if r.charger_entry_id == charger_entry_id), None)
        measured = None if request is None else request.measured_current_a
        phases = None if request is None else request.phases_used()
        # A single-phase charger's raise and any load on its phase show alike on the site: never credited.
        delivered = raise_credit_begun(measured, phases, PROBE_IDLE_BELOW_A)
        if delivered is None:
            return
        self._raise_credits[charger_entry_id] = RaiseCredit(
            at,
            ((at, amps),),
            dict(self._calculate().measured_phase_current_a),
            delivered,
            {other: draw for other, draw in self._drawn_a(requests).items() if other != charger_entry_id},
        )

    def _end_raise_credit(self, charger_entry_id: str) -> None:
        self._raise_credits.pop(charger_entry_id, None)
        self._raise_credited_a.pop(charger_entry_id, None)

    def _raise_credit_writes(self, charger_entry_id: str, credit: RaiseCredit, now: float) -> RaiseCredit | None:
        """`credit` with every write to the charger since its last one added (a lowering, a pause, the floor a pause
        left, a resume, another path's write), whatever path wrote it: what the charger was last given
        (`RegulatorDamper.last_written_a`) and when (`_written_at`; now where the path does not say). `None` once the
        regulator no longer knows what the charger was given (a start)."""
        damper = self._dampers.get(charger_entry_id)
        synced = raise_credit_writes(
            credit,
            None if damper is None else damper.last_written_a,
            self._written_at.get(charger_entry_id),
            now,
        )
        if synced is not None:
            self._raise_credits[charger_entry_id] = synced
        return synced

    @staticmethod
    def _raise_credit_in_force(credit: RaiseCredit, reading_at: float) -> float | None:
        """What was on the charger, by the credit's writes, when a site reading was taken at `reading_at`, `None` before
        the raise. A raise counts on a reading taken after it (one of the same moment is not in it yet); a lowering or a
        pause only on one taken more than `RAISE_CREDIT_LOWERING_SETTLE_S` after it, the car having had the time to come
        down: until then the current before it stays in force, as the site still shows it."""
        return raise_credit_in_force(credit, reading_at, RAISE_CREDIT_LOWERING_SETTLE_S)

    def _raise_credited_measurements(
        self,
        requests: list[ChargerRequest],
        site_a: Mapping[PhaseName, float | None],
        start_credited: Mapping[str, DirectPhaseMeasurement],
    ) -> dict[str, DirectPhaseMeasurement]:
        """Each charger the regulator raised while it drew, credited with the step written where the site shows the
        car took it, until its own reading has had the time to show it; the chargers not credited are left out.
        `start_credited` is what `_credited_measurements` credited the same decision with.

        An OCPP charger's meter values come half a minute apart: right after a raise its reading still shows the
        current before it, while the site meter already shows the car at the new one. Reckoned at its old reading,
        the car's raise reads as house load, and a house load that comes on then pauses the car where lowering it
        would do (the morning of 2026-11-01: 8 to 16 A, a washing machine's heater on L1 six seconds later, the car
        paused for an overload a lowering to about 10 A would have ended).

        The step is measured from the readings before it was written, the site's and the charger's. On each phase the
        step is what is on the charger as the site read the phase (the last write before that reading, a lowering or
        a pause included: `_raise_credit_in_force`) less the charger's reading before the raise, and the site's rise
        since is less what the other chargers began to draw. Only a rise that matches the step is the car's: at least
        the step, less `RAISE_CREDIT_STEP_TOLERANCE_A`, on every phase the charger uses (a car's raise shows on each of
        them), and no more than the step, plus that tolerance, on at least one (a load that came on with the raise
        shows more; a house load on some of the phases is no matter). Anything else credits nothing, and the car is
        reckoned on its reading as before; so does a single-phase charger (its raise and a load on its phase look
        alike), and so does every charger while more than one has a raise open (which rise is whose is not known).
        The credit is the reading before the raise plus the step, never more than is on the charger and never less
        than its own reading now (a reading that shows part of the step is not counted twice). Only a raise is
        credited: a lowering keeps the reading, the higher of the two.

        As a last line, a lowering made on the credit that the site does not show more than
        `RAISE_CREDIT_LOWERING_SETTLE_S` after it, with a phase still over the limit, ends the credit, and the same decision is taken on the
        charger's own reading. The credit also ends once the charger's own reading was taken `CATCH_UP_S` after the
        raise (it has had the time to show it, `charger_above_written`), once that reading is missing, unusable or
        shows the car idle, after `START_CREDIT_S`, at a start (the regulator no longer knows what it gave the
        charger), or when a start of the charger is credited instead (`_credited_measurements`). The site's current
        itself is never changed, only how much of it is the car's, and a decision on the credit never raises the
        charger (`START_CREDIT_RAISE_TOLERANCE_A`)."""
        if not self._raise_credits:
            return {}
        by_id = {request.charger_entry_id: request for request in requests}
        drawn = self._drawn_a(
            [
                replace(request, measured_current_a=start_credited[request.charger_entry_id])
                if request.charger_entry_id in start_credited
                else request
                for request in requests
            ],
            credited=False,
        )
        now = dt_util.utcnow().timestamp()
        reading_at: dict[PhaseName, float] = {}
        for phase in PHASES:
            at = self._reading_at(phase)
            reading_at[phase] = now if at is None else at.timestamp()
        margins = self.result.measured_margin_a
        open_credits: dict[str, tuple[RaiseCredit, DirectPhaseMeasurement, dict[PhaseName, PhaseValue]]] = {}
        for charger_entry_id, credit in list(self._raise_credits.items()):
            request = by_id.get(charger_entry_id)
            measured = None if request is None else request.measured_current_a
            phases = None if request is None else request.phases_used()
            synced = None if measured is None else self._raise_credit_writes(charger_entry_id, credit, now)
            if (
                synced is None
                or measured is None
                or not phases
                or len(phases) < 2
                or charger_entry_id in self._start_credits
                or now - credit.at > START_CREDIT_S
            ):
                self._end_raise_credit(charger_entry_id)
                continue
            credit = synced
            values = {phase: measured.get(phase) for phase in phases}
            if raise_reading_caught_up(values, credit, now, idle_below_a=PROBE_IDLE_BELOW_A, catch_up_s=CATCH_UP_S):
                # The charger's own reading has had the time to show the raise (or shows nothing to go by): it counts
                # alone from now on.
                self._end_raise_credit(charger_entry_id)
                continue
            if lowered_still_over(
                last_lowered_at(credit.writes), phases, reading_at, margins, RAISE_CREDIT_LOWERING_SETTLE_S
            ):
                # Lowered on the credit, and the site is still over the limit once it had the time to show it: the
                # credit is not the car's after all.
                self._end_raise_credit(charger_entry_id)
                continue
            open_credits[charger_entry_id] = (credit, measured, values)
        result: dict[str, DirectPhaseMeasurement] = {}
        for charger_entry_id, (credit, measured, values) in open_credits.items():
            credited: dict[PhaseName, float] = {}
            steps: dict[PhaseName, float] = {}
            rises: dict[PhaseName, float] = {}
            for phase in values:
                in_force = self._raise_credit_in_force(credit, reading_at[phase])
                now_a = site_a.get(phase)
                before_a = credit.baseline_a.get(phase)
                if in_force is None or now_a is None or before_a is None:
                    break
                steps[phase] = in_force - credit.delivered_a[phase]
                # What the other chargers began to draw since this raise is theirs, not this charger's.
                rises[phase] = now_a - before_a - others_rise_a(drawn, credit.others_a, charger_entry_id, phase)
            # More than one raise open: which rise is whose is not known, so none is credited.
            matches = raise_matches(
                steps,
                rises,
                phase_count=len(values),
                open_credits=len(open_credits),
                idle_below_a=PROBE_IDLE_BELOW_A,
                tolerance_a=RAISE_CREDIT_STEP_TOLERANCE_A,
            )
            replaced: dict[PhaseName, PhaseValue] = {}
            if matches:
                for phase, value in values.items():
                    amps = raise_credit_a(credit.delivered_a[phase], steps[phase], rises[phase], value.value)
                    if amps is not None:
                        credited[phase] = round(amps, 2)
                        replaced[phase] = replace(value, value=amps)
            self._raise_credited_a[charger_entry_id] = credited
            if replaced:
                result[charger_entry_id] = DirectPhaseMeasurement(
                    l1=replaced.get("L1", measured.l1),
                    l2=replaced.get("L2", measured.l2),
                    l3=replaced.get("L3", measured.l3),
                )
        return result

    def _reading_at(self, phase: PhaseName) -> datetime | None:
        """When the site's reading of `phase` was last reported (changed or not), or `None`: its active-power
        entity's own `last_reported` where the site is derived, else what `self.result` says of its age."""
        reported = self._active_power_last_reported(phase)
        if reported is not None:
            return reported
        age = self.result.phase_report_age_s.get(phase)
        if age is None:
            age = self.result.phase_age_s.get(phase)
        return None if age is None else dt_util.utcnow() - timedelta(seconds=age)

    def _written_at_reading(
        self, charger_entry_id: str, written: float | None, reading_at: datetime | None
    ) -> float | None:
        """The regulator's last written current `written` as a reading taken at `reading_at` shows it: the current in
        force before that write when the write went out after the reading (`None` when that is not known), else
        `written`. One reading is the measure of one current: a pass on a reading the site took before the
        regulator's last write must not credit the car with that write's lower current, or the same excess lowers the
        car again on every pass until a new reading comes (02:15:12, 2026-10-09: 16, 15, 11, 7 A within 0.6 s on one
        reading). A new reading that is still over lowers it again at once."""
        writes = self._regulated_writes.get(charger_entry_id)
        return written_at_reading(written, writes[-1] if writes else None, reading_at)

    def start_allowance_a(self, charger_entry_id: str) -> float | None:
        """What a start may give this charger now, in amps: the tightest phase's uncredited margin
        plus what the charger already delivers there, and no more than the car's minimum while the home
        battery fills the fuse (`_battery_takes_the_fuse`). `None` (no cap) unless active control is on,
        nothing blocks writing, and the measurement is usable on every phase the charger uses."""
        if not self._active_control_allowed() or self.membership_conflicts:
            return None
        fresh = self._calculate()
        if fresh.state != "observing":
            return None
        # Its own reading only: a start credit may keep a charger from a pause, never give it more.
        request = next(
            (r for r in self._build_requests(credit=False) if r.charger_entry_id == charger_entry_id), None
        )
        phases = None if request is None else request.phases_used()
        if not phases:
            return None
        delivered = request.measured_current_a
        reserved = self._reserved_by_others_a(charger_entry_id)
        # Where the direction is not known, the lowering by |I| is the only thing that brings the car down, and a
        # charger read far less often than the site (a cloud) still reports what it drew before that lowering: what
        # it is credited with is never more than was last written to it, so the sun's write, a resend or a changed
        # setting do not give the lowered current straight back.
        written = (
            None if self._direction_known_for(charger_entry_id) else self._last_written_a(charger_entry_id)
        )
        allowance = start_allowance_a(phases, fresh.measured_margin_a, delivered, written, reserved)
        if allowance is None:
            return None
        minimum = self._min_current_a(charger_entry_id)
        if allowance >= minimum and self._battery_takes_the_fuse():
            # The battery fills the fuse as the car starts: the car goes in at its minimum, so the battery has a car
            # it can give way to rather than a full one on top of it, and yield stepping raises it from there. A DC
            # charger's start needs its floor and `EVDC_START_MARGIN_A` (`ChargingController.start_needs_a`): that much
            # is offered where the room has it, never more than the room, and the start still writes only the floor
            # (`util.amps_at_floor`). For an AC charger the need is its minimum: exactly as before.
            return start_allowance_for_battery(
                allowance, minimum_a=minimum, start_needs_a=self._start_needs_a(charger_entry_id)
            )
        return allowance

    def _start_needs_a(self, charger_entry_id: str) -> float:
        """The least allowance a start of a charger whose floor is below 6 A (a DC charger) goes out at
        (`ChargingController.start_needs_a`); 0 for any other charger, so its minimum stands as before."""
        charger = controller_for(self.hass, charger_entry_id)
        if charger is None:
            return 0.0
        return start_needs_a(getattr(charger, "min_current_a", None), getattr(charger, "start_needs_a", None))

    def reserve_start(self, charger_entry_id: str, amps: float | None) -> None:
        """A start of `amps` is on its way to this charger (`None`: it did not go out, or is over). Until
        the charger draws it or `START_RESERVATION_S` pass, another start on the site is given only what is
        left (`start_allowance_a`): two starts in one tick never both take the whole margin."""
        if amps is None or amps <= 0:
            self._start_reservations.pop(charger_entry_id, None)
            self._end_start_credit(charger_entry_id)
            return
        request = next((r for r in self._build_requests() if r.charger_entry_id == charger_entry_id), None)
        phases = None if request is None else request.phases_used()
        if not phases:
            return
        # The site's current just before the start goes out: what it rises by from here may be the car's.
        self._begin_start_credit(
            charger_entry_id, amps, self._calculate().measured_phase_current_a, self._battery_reading(), sent=True
        )
        self._start_reservations[charger_entry_id] = (
            float(amps),
            tuple(phases),
            self._yield_now() + START_RESERVATION_S,
        )

    def note_charger_write(self, charger_entry_id: str, amps: float, reason: str) -> None:
        """A current went to this charger by a path other than the regulator (a start, a resend after a status
        blip, the deferred session write, the sun's own write). Never measured against a value from before it:

        * a start (`WRITE_SESSION_START`, its deferred session write included) begins a charge, and the damper
          forgets what it last wrote, as for any charge whose current the regulator has not written yet: its
          first word goes out at once (`first_write`), whatever it is;
        * any other write is taken as the value on the charger, as for the regulator's own write: the damper,
          the step guard and the record of writes measure the next decision against it, so an overload above
          an older, lower value is never "no change", and a reading taken before it is not its result.

        Nothing to do while active control is off: enabling it starts from clean state."""
        if self._closed or not self._active_control_allowed():
            return
        damper = self._damper_for(charger_entry_id)
        previous = damper.last_written_a
        now = dt_util.utcnow()
        self._written_at[charger_entry_id] = now.timestamp()
        if reason == WRITE_SESSION_START:
            damper.forget_write(None)
            return
        if reason == WRITE_SOLAR:
            self._reserve_write(self._solar_write_reservations, charger_entry_id, amps)
        if previous == amps:
            return
        damper.record_write(amps)
        self._step_guard_for(charger_entry_id).note_write(
            now=now.timestamp(), previous_a=previous, written_a=amps, site_read_at=None
        )
        writes = self._regulated_writes.setdefault(charger_entry_id, deque(maxlen=_WRITES_KEPT))
        writes.append((now, float(amps), previous))
        _LOGGER.debug(
            "SpotNav site %s active control: charger %s was written %sA outside the regulator (%s), was %sA",
            self.entry_id,
            charger_entry_id,
            amps,
            reason,
            previous,
        )

    def _reserved_by_others_a(self, charger_entry_id: str) -> dict[PhaseName, float]:
        """Per phase, the amps the other chargers' starts on their way have not drawn yet. What a charger
        has drawn is read from its own current only: while that reads nothing the whole share is held (a
        change of the site's margin may be another load's), until `START_RESERVATION_S` pass."""
        return self._undrawn_a(
            (self._start_reservations, self._solar_write_reservations, self._regulator_write_reservations),
            exclude=charger_entry_id,
        )

    def _solar_reserved_a(self) -> dict[PhaseName, float]:
        """Per phase, what the sun's own writes on a direct site gave its chargers and they have not drawn yet:
        room the regulator does not give to its own chargers' raises meanwhile."""
        return self._undrawn_a((self._solar_write_reservations,), exclude=None)

    def _undrawn_a(
        self,
        tables: Sequence[dict[str, tuple[float, tuple[PhaseName, ...], float]]],
        *,
        exclude: str | None,
    ) -> dict[PhaseName, float]:
        """Per phase, what the reservations in `tables` (but `exclude`'s) have not drawn yet, read from each
        charger's own current; expired ones are dropped."""
        now = self._yield_now()
        for table in tables:
            for other in expired_reservations(table, now):
                del table[other]
        if not any(tables):
            return {}
        delivered = {r.charger_entry_id: r.measured_current_a for r in self._build_requests(credit=False)}
        return undrawn_a(tables, delivered, exclude)

    def _reserve_write(
        self,
        table: dict[str, tuple[float, tuple[PhaseName, ...], float]],
        charger_entry_id: str,
        amps: float,
    ) -> None:
        """Hold a write of `amps` to this charger in `table` (direct sites only, see `__init__`)."""
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DIRECT:
            return
        request = next((r for r in self._build_requests() if r.charger_entry_id == charger_entry_id), None)
        phases = None if request is None else request.phases_used()
        if not phases or amps <= 0:
            table.pop(charger_entry_id, None)
            return
        table[charger_entry_id] = (float(amps), tuple(phases), self._yield_now() + START_RESERVATION_S)
