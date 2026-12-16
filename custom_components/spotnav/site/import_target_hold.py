"""The import target's hold on the fuse's decisions (`site/import_target.py` decides, this applies it).

`ImportTargetHold.hold` mins the running hour's budget into the regulator's decisions, once per recompute, for the
site controller it belongs to (`SiteCapacityController._hold_to_import_target`). It keeps no state of its own: what it
works out (the hour's budget, the shares, the chargers it lowered, paused or locked, the risks and set-asides) is kept
on the site controller, which the diagnostics, the status and the plans read.

Each pass also runs the site's shed order on the same projection (`site/shed_order.py`, `_shed`): the water heater
before the car and heat after it. What the water heater is about to give is counted ahead in the cars' budget
(`ShedOrder.credit_w`), never above the fuse's ceiling; without a budget every step is put back.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
import logging
import math
from typing import Any, Final

from homeassistant.util import dt as dt_util

from ..const import CONF_CHARGER_ENTRY_IDS, CONF_MAX_AGE_S, CONF_PHASE_WIRING, DEFAULT_MAX_AGE_S
from ..execution.min_soc_floor import ORIGIN_MIN_SOC
from ..planning.auto_settings import IF_NOT_READY_RELEASE
from ..runtime import controller_for, preview_for
from .import_target import (
    ACTION_HELD,
    ACTION_PAUSED,
    PAUSE_SLOW_CHARGER,
    battery_discharge_shares_w,
    departure_at_risk,
    departure_shortfall_kwh,
    EffectiveTarget,
    held_level_kw,
    hour_budget,
    hour_end_lock_a,
    HourBudget,
    later_departure,
    lowering_floor_a,
    member_w,
    NOT_APPLIED_GAP,
    NOT_APPLIED_NO_HOUR,
    NOT_APPLIED_NO_READING,
    plan_remaining_kwh,
    RISK_LEAVE_KWH,
    share_budget,
    TargetMember,
    TargetShare,
)
from .regulator import RegulatorDecision
from .priority import effective_order
from .shed_order import combine, END_OFF, LOAD_COOLING, LOAD_HEAT, LOAD_WATER_HEATER, Offer, Projection, ShedOrder
from .site_capacity import allocation_order, ChargerRequest, PhaseName, PHASES
from .site_capacity_controller import (
    _current_write_lock,
    _must_lower,
    REASON_IMPORT_TARGET_HELD,
    REASON_IMPORT_TARGET_PAUSED,
    RELEASE_END_TARGET_REMOVED,
    RELEASE_SOURCE_PLAN,
    SiteCapacityController,
    TARGET_INERT_EXPORTING,
    TARGET_INERT_NOT_JUDGED,
    TARGET_NOT_APPLIED_BATTERY_UNKNOWN,
    TARGET_NOT_APPLIED_LOAD_BALANCING_OFF,
    TARGET_NOT_APPLIED_OUTSIDE_LEVEL,
    TARGET_NOT_APPLIED_TRACKER_STALLED,
    TARGET_STATE_APPLIED,
    TARGET_STATE_OFF,
    TargetRisk,
)

_LOGGER = logging.getLogger(__name__)

#: How long the shares must pause a car the water heater's pause would keep charging before the heater goes at once
#: (s): a spike is no reason, and the regulator's 60 s dwell is still ahead of the car's pause.
PAUSE_DUE_S: Final = 15.0


class ImportTargetHold:
    """The import target's hold for one site controller (`site`), whose state it reads and writes."""

    def __init__(self, site: SiteCapacityController) -> None:
        self._site = site

    def hold(
        self,
        decisions: dict[str, RegulatorDecision],
        requests: Sequence[ChargerRequest],
        voltage_by_phase: Mapping[PhaseName, float | None],
        max_age_s: float,
    ) -> dict[str, RegulatorDecision]:
        """The fuse's decisions with the import target min-ed in (`site/import_target.py`).

        Only ever lowers: a decision is replaced only by a smaller proposal, so the smaller of the fuse's ceiling and
        the target's always wins. An overload's lowering (`_must_lower`) and a decision with nothing to write are
        never touched, and a lowering never goes below what keeps every phase the charger draws on an import
        (`_target_floor_a`), so the target can never raise the current the fuse carries. Not applied (nothing held)
        while load balancing is off, the hour cannot be measured well enough, or the site's target is not set. A
        failure here leaves the fuse's decisions as they are (`_compute_regulator_decisions`)."""
        previously_held = self._site._target_lowered | self._site._target_locked
        self._site._target_shares = {}
        self._site._target_lowered = set()
        self._site._target_locked = set()
        self._site._target_raise_lock = {}
        self._site._target_write_wait = {}
        self._site._target_inert = {}
        self._site._target_floor_limited = set()
        self._site._target_budget = None
        now = dt_util.utcnow()
        target_kw = self._site._hold_set_kw()
        # Where no import target or power level holds the running hour, don't add's soft level may (`_soft_level_kw`).
        holds = target_kw is not None and not (
            self._site._import_target_kw() is None
            and self._effective_import_target(target_kw, now).level_kw is None
        )
        soft_kw = None if holds else self._soft_level_kw(now)
        self._site._target_soft = soft = soft_kw is not None
        if not soft:
            self._site._soft_released = {}
        if target_kw is None and soft:
            # No target: what a target set aside or told is over; the soft level holds the hour.
            self._drop_target_state()
        if target_kw is None and not soft:
            self._site._target_not_applied = None
            self._site._note_target_state(TARGET_STATE_OFF)
            self._site._target_effective = None
            self._site._target_paused_hour.clear()
            self._site._target_risk = {}
            for charger_entry_id, until in self._site._target_auto_released.items():
                self._site._log_target(
                    charger_entry_id, "release_ended", reason=RELEASE_END_TARGET_REMOVED, until=until, automatic=True
                )
            self._site._target_auto_released = {}
            self._site._tell_target_risk()
            if self._site._target_released:
                for charger_entry_id, until in self._site._target_released.items():
                    self._site._log_target(
                        charger_entry_id, "release_ended", reason=RELEASE_END_TARGET_REMOVED, until=until
                    )
                self._site._target_released.clear()
                self._site._save_released()
            self._site._target_last_cap.clear()
            self._shed(now, None, [], lasting=True)
            return decisions
        if soft:
            # Don't add's soft level (`SiteDemandCeiling.soft_level_kw`): S'_h, already above the month's free level.
            assert soft_kw is not None
            self._site._target_effective = EffectiveTarget(set_kw=soft_kw, free_kw=None, kw=soft_kw)
            # Not the target's figure: the next pass works the target's out again (`_effective_import_target`).
            self._site._target_effective_key = None
            if target_kw is not None:
                # The power level outside its hours: what it told is over for this hour (a set-aside stays).
                self._site._target_risk = {}
                self._site._tell_target_risk()
        else:
            # The target lifted to the month's free level where a demand-charge part counts the running hour: only
            # ever higher than the target, to a level already paid for, and only the budget's; the fuse is untouched.
            assert target_kw is not None
            self._site._target_effective = self._effective_import_target(target_kw, now)
        if not soft and self._site._import_target_kw() is None and self._site._target_effective.level_kw is None:
            # The power level alone, outside its hours: nothing holds this hour (a set-aside stays as it is).
            self._site._target_effective = None
            self._site._target_not_applied = TARGET_NOT_APPLIED_OUTSIDE_LEVEL
            self._site._note_target_state(TARGET_NOT_APPLIED_OUTSIDE_LEVEL)
            self._site._target_risk = {}
            self._site._tell_target_risk()
            self._shed(now, None, [], lasting=True)
            return decisions
        budget, reason = self._import_target_budget(self._site._target_effective.kw, now)
        if (
            reason in (NOT_APPLIED_NO_HOUR, NOT_APPLIED_NO_READING, NOT_APPLIED_GAP)
            and self._site.hour_feed_stalled
        ):
            # The hour cannot be measured because its feed fails (`_observe_demand`), not for want of a reading.
            reason = TARGET_NOT_APPLIED_TRACKER_STALLED
        self._site._target_not_applied = reason
        if not soft:
            # Don't add's soft level is no import target: it comes and goes by the hour on a site without one, and
            # is never logged as the target applied or off.
            self._site._note_target_state(TARGET_STATE_APPLIED if reason is None else reason)
        if budget is None:
            # Load balancing off holds for good; a reading missing, a gap or the house unknown is a passing loss.
            self._shed(now, None, [], lasting=reason == TARGET_NOT_APPLIED_LOAD_BALANCING_OFF)
            return decisions
        self._site._target_budget = budget
        # A pause and a held current hold to the end of their hour only.
        self._site._target_paused_hour = {
            charger_entry_id: hour
            for charger_entry_id, hour in self._site._target_paused_hour.items()
            if hour == budget.hour_start
        }
        self._site._target_last_cap = {
            charger_entry_id: held
            for charger_entry_id, held in self._site._target_last_cap.items()
            if held[0] == budget.hour_start
        }
        self._site._latch_target_pauses(budget)
        ordered = allocation_order(requests)
        self._site._prune_released(now)
        members = [
            self._target_member(request, decisions.get(request.charger_entry_id), budget, self._site._target_released)
            for request in ordered
        ]
        shares = share_budget(budget.allowed_w, members, remaining_s=budget.remaining_s)
        held_cars: list[TargetMember] = []
        if soft:
            # The soft level never tells, asks or sets aside. A car is held only where its plan in force counts on
            # the soft level (`_car_plan_counts_on_soft`); any other charge goes on as the fuse lets it, and the water
            # heater and the battery's grid charge give way. A charge whose departure it would make miss is not held
            # for it until that departure (`_soft_release`).
            counting = [member for member in members if self._car_plan_counts_on_soft(member.charger_entry_id)]
            released = {
                **{member.charger_entry_id: "" for member in members if member not in counting},
                **self._soft_release(counting, budget, now),
            }
            held_cars = [member for member in counting if member.charger_entry_id not in released]
            if released:
                members = [
                    self._target_member(
                        request, decisions.get(request.charger_entry_id), budget,
                        {**self._site._target_released, **released},
                    )
                    for request in ordered
                ]
                shares = share_budget(budget.allowed_w, members, remaining_s=budget.remaining_s)
        else:
            # Above the car's minimum level the target holds a plan's charge even past its departure: whether it would miss
            # it is said (`_target_risk`, decided again on every recompute, with a margin either way), and a person may set
            # the target aside for it (`async_release_import_target`).
            risks: dict[str, TargetRisk] = {}
            # A charge the plan's own choice set aside stays so until its departure (or an unplug, or a new departure),
            # as a person's does: no hold again mid-hour that would then pause it for the rest of the hour.
            automatic: dict[str, str] = dict(self._site._target_auto_released)
            for member in members:
                if not member.holdable or member.charger_entry_id in automatic:
                    continue
                found = self._target_shortfall(member, budget, now)
                if found is None:
                    continue
                departure, shortfall, need_kwh, later = found
                was = self._site._target_risk.get(member.charger_entry_id)
                if not departure_at_risk(shortfall, at_risk=was is not None and was.departure == departure):
                    continue
                choice = self._site._if_not_ready(member.charger_entry_id, departure)
                risks[member.charger_entry_id] = TargetRisk(
                    departure=departure,
                    missing_kwh=round(max(0.0, shortfall), 1),
                    target_kw=budget.target_kw,
                    choice=choice,
                    set_kw=budget.target_kw
                    if self._site._target_effective is None
                    else self._site._target_effective.set_kw,
                    need_kwh=round(need_kwh, 1),
                    later_departure=None if later is None else later.isoformat(),
                )
                if choice == IF_NOT_READY_RELEASE:
                    # The plan's own choice: the departure wins by itself, as long as holding would miss it.
                    automatic[member.charger_entry_id] = departure
            for charger_entry_id, risk in risks.items():
                if charger_entry_id not in self._site._target_risk:
                    self._site._note_target(charger_entry_id, "at_risk", budget, departure=risk.departure)
            for charger_entry_id, departure in automatic.items():
                if charger_entry_id not in self._site._target_auto_released:
                    self._site._log_target(
                        charger_entry_id, "release", budget, source=RELEASE_SOURCE_PLAN, until=departure, automatic=True
                    )
                risks.pop(charger_entry_id, None)
            self._site._target_risk = risks
            self._site._target_auto_released = automatic
            self._site._tell_target_risk()
            if automatic:
                released = {**self._site._target_released, **automatic}
                members = [
                    self._target_member(request, decisions.get(request.charger_entry_id), budget, released)
                    for request in ordered
                ]
                shares = share_budget(budget.allowed_w, members, remaining_s=budget.remaining_s)
        # A car the shares pause for the rest of the period: the water heater goes first, now (`_car_pause_due`).
        offers = self._offers(now)
        if soft:
            # Under the soft level only the water heater gives way beside the car: heat and the watched loads keep
            # their comfort (plan power_tariff_3_1_design §3.7).
            offers = {LOAD_WATER_HEATER: offers.get(LOAD_WATER_HEATER)}
        car_pause_due, deferred = self._car_pause_due(now, budget, members, shares, offers.get(LOAD_WATER_HEATER))
        credit_w = self._shed(now, budget, members, car_pause_due=car_pause_due, offers=offers)
        if deferred and credit_w <= 0:
            # While it is being confirmed, the car is held at its minimum rather than paused for the hour (at most
            # `PAUSE_DUE_S`, once a period): the few watt-hours it carries the budget takes back from the period.
            for member in members:
                if member.charger_entry_id in deferred:
                    shares[member.charger_entry_id] = TargetShare(ACTION_HELD, member.min_a, member.min_a)
        if credit_w > 0:
            # The water heater's pause counted ahead: the cars take only what remains after it (`site/shed_order.py`).
            ceiling_w = max(0.0, self._site._import_ceiling_w())
            budget = replace(budget, allowed_w=min(max(0.0, budget.rate_w - budget.house_w + credit_w), ceiling_w))
            self._site._target_budget = budget
            shares = share_budget(budget.allowed_w, members, remaining_s=budget.remaining_s)
        if held_cars:
            shares = self._soft_floors(shares, held_cars, now)
        self._site._target_shares = shares
        self._site._target_write_wait = {member.charger_entry_id: member.write_wait_s for member in members}
        # The hour's last minutes raise nothing the target held this hour above what it held it to: what is left of
        # the budget is spread over too little time to be worth a raise the next hour takes back (and the lowering
        # then waits for the dwell, past the hour's start). A charger the target did not hold (one the fuse lowered,
        # say) is the fuse's and the budget's to raise, as at any other time. For a charger whose current may be
        # written only every few minutes the lock starts a whole interval and a dwell before the hour's end
        # (`raise_lock_s`), so the lowering that takes a raise back always comes within the hour, and it is kept
        # where it is set: a raise there would hold into the next hour, as no write may follow it before then. Such
        # a charger is locked whenever the target held it this hour, also when the budget freed it just before the
        # window; never below its minimum (a current set below it by hand is no reason to pause it).
        for member in members:
            held_cap = self._site._target_last_cap.get(member.charger_entry_id)
            lock = hour_end_lock_a(
                member,
                held_cap_a=None if held_cap is None else held_cap[1],
                held_last_pass=member.charger_entry_id in previously_held,
                remaining_s=budget.remaining_s,
                period_s=budget.period_s,
            )
            if lock is not None:
                self._site._target_raise_lock[member.charger_entry_id] = lock
        held = dict(decisions)

        def holds_now(request: ChargerRequest) -> bool:
            """Whether this charger is one the target may lower in this pass (running, held, above its share)."""
            share = shares.get(request.charger_entry_id)
            decision = decisions.get(request.charger_entry_id)
            member = next(m for m in members if m.charger_entry_id == request.charger_entry_id)
            return not (
                share is None
                or decision is None
                or decision.proposed_current_a is None
                or not member.holdable
                or not request.requested_current_a
            )

        # Under `battery_first` the battery's live discharge is shared out among the chargers the target lowers in
        # this pass, so two cannot each count on the whole of it (`_target_floor_a`).
        discharge_shares = battery_discharge_shares_w(
            self._site._battery_first_discharge()[1] or 0.0,
            [
                request.charger_entry_id
                for request in ordered
                if holds_now(request)
                and (cap := shares[request.charger_entry_id].cap_a) is not None
                and decisions[request.charger_entry_id].proposed_current_a > cap  # type: ignore[operator]
            ],
        )
        for request in ordered:
            charger_entry_id = request.charger_entry_id
            share = shares.get(charger_entry_id)
            decision = decisions.get(charger_entry_id)
            if not holds_now(request):
                # Nothing held, or a charge that is not running (a paused one is held back by `_target_start_cap`).
                continue
            proposed = decision.proposed_current_a
            locked = None if share.action == ACTION_PAUSED else self._site._target_raise_lock.get(charger_entry_id)
            if share.cap_a is None or proposed <= share.cap_a:
                if locked is not None and proposed > locked:
                    # The budget has room, the hour's end does not: kept where the target held it, under the fuse's
                    # own reason (the target does not claim to hold what its budget would allow).
                    held[charger_entry_id] = replace(decision, proposed_current_a=locked)
                    self._site._target_locked.add(charger_entry_id)
                continue
            cap_a = share.cap_a if locked is None else min(share.cap_a, locked)
            floor = self._target_floor_a(
                request, voltage_by_phase, max_age_s, discharge_shares.get(charger_entry_id, 0.0)
            )
            if floor is None:
                self._site._target_inert[charger_entry_id] = TARGET_INERT_NOT_JUDGED
                continue
            if share.action == ACTION_PAUSED and floor <= 0.0:
                held[charger_entry_id] = replace(decision, proposed_current_a=0.0, reason=REASON_IMPORT_TARGET_PAUSED)
                if charger_entry_id not in self._site._target_paused_hour:
                    # Why this pause, until it is taken (a pause already latched keeps the reason it was taken for).
                    if share.reason is not None:
                        self._site._target_pause_reasons[charger_entry_id] = (budget.hour_start, share.reason)
                    else:
                        self._site._target_pause_reasons.pop(charger_entry_id, None)
                # Kept to the hour's end once the charger is seen paused for it (`_latch_target_pauses`): a pause
                # decided for a kettle's half minute and taken back before the dwell let it out pauses nothing.
                self._site._target_pause_pending[charger_entry_id] = budget.hour_start
                self._site._target_lowered.add(charger_entry_id)
                continue
            if request.switch_only:
                # It runs whole or not at all, and the pause would turn a phase it draws on to export.
                self._site._target_inert[charger_entry_id] = TARGET_INERT_EXPORTING
                continue
            lowered = max(cap_a, request.min_current_a, float(math.ceil(floor - 1e-9)))
            if lowered < proposed:
                held[charger_entry_id] = replace(decision, proposed_current_a=lowered, reason=REASON_IMPORT_TARGET_HELD)
                self._site._target_lowered.add(charger_entry_id)
                # The highest the target held it to this hour: the lock at the hour's end keeps no less, and a raise
                # back to it is the target giving back its own lowering (`_restores_target_lowering`).
                was_held = self._site._target_last_cap.get(charger_entry_id)
                highest = lowered if was_held is None or was_held[0] != budget.hour_start else max(was_held[1], lowered)
                self._site._target_last_cap[charger_entry_id] = (budget.hour_start, highest)
                self._site._note_target(charger_entry_id, "held", budget, cap_a=lowered)
            if lowered > max(cap_a, request.min_current_a):
                if lowered >= proposed:
                    # Nothing could be lowered: every amp of the drop would turn a phase it draws on to export.
                    self._site._target_inert[charger_entry_id] = TARGET_INERT_EXPORTING
                else:
                    # Lowered, but not as far as its share: the floor stopped it (`floor_limited`).
                    self._site._target_floor_limited.add(charger_entry_id)
        return held

    def _soft_level_kw(self, now: datetime) -> float | None:
        """Don't add's soft level for the running hour (`SiteDemandCeiling.soft_level_kw`), `None` without one."""
        ceiling = getattr(self._site, "demand_ceiling", None)
        return None if ceiling is None else ceiling.soft_level_kw(now)

    def _car_plan_counts_on_soft(self, charger_entry_id: str) -> bool:
        """Whether this car's plan in force was made under the soft level (`AutoController.planned_under_soft`, plan
        power_tariff_3_1_design §5 item 4): only then does the soft level hold the car, trimming what the house's miss
        leaves no room for; what it holds back is planned again under the same room at the window's end
        (`planning/plan_watch.py`), never at full power onto the house's peak. Held without such a plan, the car's
        energy moves to the hours before its departure and sets a peak there (plans/power_tariff_backtest_b2.md,
        stage 2)."""
        preview = preview_for(self._site.hass, charger_entry_id)
        return bool(getattr(preview, "planned_under_soft", False))

    def _soft_floors(
        self, shares: dict[str, TargetShare], members: Sequence[TargetMember], now: datetime
    ) -> dict[str, TargetShare]:
        """The soft level never holds a car below the power its departure needs, spread evenly over its plan's windows
        left (`_soft_need_a`): what it held back earlier is caught up within the plan's room, a little in every hour,
        never at full power in the last ones (plans/power_tariff_backtest_b2.md, stage 2)."""
        found = dict(shares)
        for member in members:
            share = found.get(member.charger_entry_id)
            if share is None or share.cap_a is None:
                continue
            need_a = self._soft_need_a(member, now)
            if need_a is not None and share.cap_a < need_a:
                found[member.charger_entry_id] = TargetShare(ACTION_HELD, need_a, max(share.room_a or 0.0, need_a))
        return found

    def _soft_need_a(self, member: TargetMember, now: datetime) -> float | None:
        """The whole amps (at least the charger's minimum, at most what it asks) that deliver what the car's plan still
        needs before its departure evenly over its windows' time left; `None` without a plan, a departure or time."""
        charger_controller = controller_for(self._site.hass, member.charger_entry_id)
        plan = None if charger_controller is None else getattr(charger_controller, "plan", None)
        departure = None if plan is None or not plan.departure else dt_util.parse_datetime(plan.departure)
        if plan is None or departure is None or departure.tzinfo is None:
            return None
        left_s = sum(
            max(0.0, (min(end, departure) - max(start, now)).total_seconds()) for start, end in plan.windows
        )
        if left_s <= 0:
            return None
        need_kwh = plan_remaining_kwh(plan.windows, _plan_power_kw(plan), now, departure)
        preview = preview_for(self._site.hass, member.charger_entry_id)
        if preview is not None:
            need_kwh += preview.import_target_shortfall_kwh()
        watts = need_kwh * 1000.0 * 3600.0 / left_s
        amps = float(math.ceil(watts / member_w(member.phases, 1.0) - 1e-9))
        return min(max(amps, member.min_a), max(member.wants_a, member.min_a))

    def _drop_target_state(self) -> None:
        """No import target is set: what a target told, asked or set aside is over (as when it is removed)."""
        self._site._target_risk = {}
        for charger_entry_id, until in self._site._target_auto_released.items():
            self._site._log_target(
                charger_entry_id, "release_ended", reason=RELEASE_END_TARGET_REMOVED, until=until, automatic=True
            )
        self._site._target_auto_released = {}
        self._site._tell_target_risk()
        if self._site._target_released:
            for charger_entry_id, until in self._site._target_released.items():
                self._site._log_target(charger_entry_id, "release_ended", reason=RELEASE_END_TARGET_REMOVED, until=until)
            self._site._target_released.clear()
            self._site._save_released()

    def _soft_release(self, members: Sequence[TargetMember], budget: HourBudget, now: datetime) -> dict[str, str]:
        """The charges the soft level gives way to (`{charger: departure}`): one whose plan would miss its departure
        held under the soft level this hour (`_target_shortfall`: a later hour the forecast knows at the car's own
        power, or the power level's where it holds; one it does not know at the soft level), kept until that
        departure passes or the plan's moves. Nothing is told, and it is no release a person sees (the change log
        says it, `soft_gives_way`): the soft level is no target a person set."""
        kept: dict[str, str] = {}
        for charger_entry_id, departure in self._site._soft_released.items():
            charger_controller = controller_for(self._site.hass, charger_entry_id)
            plan = None if charger_controller is None else getattr(charger_controller, "plan", None)
            at = dt_util.parse_datetime(departure)
            if plan is not None and plan.departure == departure and at is not None and at > now:
                kept[charger_entry_id] = departure
        for member in members:
            if not member.holdable or member.charger_entry_id in kept:
                continue
            found = self._target_shortfall(member, budget, now)
            if found is None:
                continue
            departure, shortfall, _need_kwh, _later = found
            if departure_at_risk(shortfall, at_risk=False):
                kept[member.charger_entry_id] = departure
                self._site._log_target(member.charger_entry_id, "soft_gives_way", budget, until=departure)
        self._site._soft_released = kept
        return kept

    def _shed(
        self,
        now: datetime,
        budget: HourBudget | None,
        members: Sequence[TargetMember],
        *,
        lasting: bool = False,
        car_pause_due: bool = False,
        offers: dict[str, Offer | None] | None = None,
    ) -> float:
        """The site's shed order on this pass's projection (`site/shed_order.py`); `budget` `None`: nothing held now,
        for good (`lasting`: no target or power level, outside the level's hours, load balancing off: every step put
        back at once) or for a moment (the steps hold a while). The water heater's give counted ahead for the cars
        (W). A failure puts every step back and counts nothing: the hold goes on as without it."""
        order: ShedOrder = self._site.shed_order
        before = {load: step.live for load, step in order.steps.items()}
        logged = order.logged
        try:
            if budget is None:
                if lasting:
                    order.clear(now, END_OFF)
                else:
                    order.update(now, None, {})
                credit_w = 0.0
            else:
                # The site's priority list sets the order the loads give way in (`site/priority.py`).
                order.set_priority(effective_order(self._site.config))
                projection = replace(
                    _projection(budget, members, self._planned_w(members, now)),
                    car_pause_due=car_pause_due,
                    battery_help_w=self._battery_help_w(),
                )
                credit_w = order.update(now, projection, self._offers(now) if offers is None else offers)
        except Exception:  # noqa: BLE001 - the shed order never stands in the hold's way
            if not getattr(self, "_shed_failed_logged", False):
                self._shed_failed_logged = True
                _LOGGER.exception("SpotNav site %s: the shed order failed; every step is put back", self._site.entry_id)
            order.clear(now, "error")
            credit_w = 0.0
        # Each step taken or put back in the site's change log too (`_log_target`, kept a day across restarts).
        fresh = min(order.logged - logged, len(order.log))
        for entry in list(order.log)[len(order.log) - fresh :] if fresh > 0 else []:
            fields = {key: value for key, value in entry.items() if key not in ("at", "what")}
            self._site._log_target(None, f"shed_order_{entry['what']}", budget, **fields)
        after = {load: step.live for load, step in order.steps.items()}
        if before != after:
            # A step taken or put back: the loads' controls look at once rather than at their next look.
            for name in ("water_heater_control", "heat_control", "zones_control", "pool_spa_control"):
                part = getattr(self._site, name, None)
                if part is not None:
                    part.request_look()
        return credit_w

    def _car_pause_due(
        self,
        now: datetime,
        budget: HourBudget,
        members: Sequence[TargetMember],
        shares: Mapping[str, Any],
        heater: Offer | None,
    ) -> tuple[bool, set[str]]:
        """`(due, deferred)`: whether the hold would pause a car for the rest of the period that the water heater's
        pause would keep charging: a holdable charger (not switch-only, not paused already) whose share pauses it, not
        for its slow writes (`PAUSE_SLOW_CHARGER`), and which the shares made with the heater's give added do not
        pause. Due only once that has held `PAUSE_DUE_S` in a row (a kettle's spike is no reason); meanwhile, once a
        period, those chargers' pause is deferred (`deferred`: held at their minimum instead), so the pause the
        confirmation is about is not written before it ends."""
        due = False
        paused: set[str] = set()
        if heater is not None and heater.live and heater.useful:
            paused = {
                member.charger_entry_id
                for member in members
                if member.holdable
                and not member.switch_only
                and not member.paused_this_hour
                and member.wants_a > 0
                and (share := shares.get(member.charger_entry_id)) is not None
                and share.action == ACTION_PAUSED
                and share.reason != PAUSE_SLOW_CHARGER
            }
            if paused:
                ceiling_w = max(0.0, self._site._import_ceiling_w())
                allowed_w = min(max(0.0, budget.rate_w - budget.house_w + heater.give_w), ceiling_w)
                with_heater = share_budget(allowed_w, members, remaining_s=budget.remaining_s)
                paused = {charger for charger in paused if charger in with_heater and with_heater[charger].action != ACTION_PAUSED}
                due = bool(paused)
        since = getattr(self._site, "_shed_pause_due_since", None)
        since = (since or now) if due else None
        self._site._shed_pause_due_since = since
        if since is None:
            return False, set()
        if (now - since).total_seconds() >= PAUSE_DUE_S:
            return True, set()
        # Being confirmed: deferred once per period.
        deferring = getattr(self._site, "_shed_pause_deferred", None)
        if deferring is not None and deferring != (budget.hour_start, since):
            if deferring[0] == budget.hour_start:
                return False, set()
        self._site._shed_pause_deferred = (budget.hour_start, since)
        return False, paused

    def _planned_w(self, members: Sequence[TargetMember], now: datetime) -> dict[str, float]:
        """Per holdable charger with a plan of SpotNav's whose window runs now: what the plan needs now (W, its own
        rate, `_plan_power_kw`). A charge without one counts at what it wants."""
        out: dict[str, float] = {}
        for member in members:
            if not member.holdable:
                continue
            charger_controller = controller_for(self._site.hass, member.charger_entry_id)
            plan = None if charger_controller is None else getattr(charger_controller, "plan", None)
            if plan is None or not getattr(plan, "auto_owned", False):
                continue
            if not any(start <= now < end for start, end in plan.windows):
                continue
            out[member.charger_entry_id] = _plan_power_kw(plan) * 1000.0
        return out

    def _battery_help_w(self) -> float:
        """What the home battery's discharge covers of the house now (W), where the hold does not count it as import
        (`Projection.battery_help_w`); 0 without a battery read live or under `battery_first`."""
        try:
            counts, _discharge = self._site._battery_first_discharge()
            if counts:
                return 0.0
            configured, battery_w = self._site._battery_live_w()
        except Exception:  # noqa: BLE001 - no help known: the loads below the battery are judged as the others
            return 0.0
        return max(0.0, -battery_w) if configured and battery_w is not None else 0.0

    def _offers(self, now: datetime | None = None) -> dict[str, Offer | None]:
        """Each stepped load's offer, from what its control saw at its last look (`shed_order.Offer`); the pool's,
        the spa's and the sauna's are live where their control steers them locally (`pool/control.py`), else `would`
        only, as house cooling's."""
        heater_control = getattr(self._site, "water_heater_control", None)
        heat_control = getattr(self._site, "heat_control", None)
        zones_control = getattr(self._site, "zones_control", None)
        offers: dict[str, Offer | None] = {
            LOAD_WATER_HEATER: None if heater_control is None else heater_control.shed_offer(),
            LOAD_HEAT: combine(
                [
                    None if heat_control is None else heat_control.offer,
                    *(() if zones_control is None else zones_control.offers.values()),
                ]
            ),
        }
        if now is None:
            return offers
        try:
            pool_spa = getattr(self._site, "pool_spa", None)
            if pool_spa is not None:
                offers.update(pool_spa.shed_offers(now))
            offers[LOAD_COOLING] = self._cooling_offer(zones_control)
        except Exception:  # noqa: BLE001 - watched loads never stand in the hold's way
            _LOGGER.debug("SpotNav site %s: the watched loads' offers could not be read", self._site.entry_id, exc_info=True)
        return offers

    def _cooling_offer(self, zones_control: Any) -> Offer | None:
        """House cooling's offer (`would` only): the zones reading `cool`, at their measured power. Its step would be a
        raise of the setpoint (`pool/rules.COOL_RAISE_C`); nothing is written yet."""
        if zones_control is None:
            return None
        give = 0.0
        cooling = False
        for entity_id, kw in dict(getattr(zones_control, "kw", {}) or {}).items():
            state = self._site.hass.states.get(entity_id)
            if state is not None and state.state == "cool":
                cooling = True
                give += max(0.0, kw or 0.0) * 1000.0
        return Offer(live=False, ready=True, give_w=give) if cooling else None

    def _effective_import_target(self, set_kw: float, now: datetime) -> EffectiveTarget:
        """The import target lifted to the month's free level for the running hour (`effective_target`), from the
        hours the site's tracker kept this month and the electricity price's demand-charge parts. Worked out again
        when an hour completes, the hour turns or the parts or the target change."""
        found, key = self._site._worked_out_import_target(set_kw, now, self._site._target_effective_key)
        if found is None:
            assert self._site._target_effective is not None
            return self._site._target_effective
        self._site._target_effective_key = key
        return found

    def _import_target_budget(self, target_kw: float, now: datetime) -> tuple[HourBudget | None, str | None]:
        """The running hour's budget (`hour_budget`) on this recompute's readings, or why it is not applied."""
        from ..execution.solar_execution import site_car_w, site_net_grid_w  # noqa: PLC0415 - it imports us

        if not self._site._active_control_allowed():
            return None, TARGET_NOT_APPLIED_LOAD_BALANCING_OFF
        battery_counts, discharge_w = self._site._battery_first_discharge()
        if battery_counts and discharge_w is None:
            return None, TARGET_NOT_APPLIED_BATTERY_UNKNOWN
        grid_w = site_net_grid_w(self._site)
        # Steers chargers: a charger it cannot read keeps the house unknown even when it looks idle; one the site reads
        # no current for is read by its own power sensor (a zappi's CT power, a smart plug), a measurement.
        car_w = None if grid_w is None else site_car_w(self._site.hass, self._site, own_power=True)
        house_w = None if grid_w is None or car_w is None else grid_w + (discharge_w or 0.0) - car_w
        if house_w is not None and self._a_start_not_yet_drawing():
            # A charger just started (written at or above its minimum) still reads below its minimum while the meter,
            # or a battery covering the car, already sees the car: its draw would count as the house's. Never more
            # than what the house typically draws then, so the hold does not flash on a start.
            typical_kw = self._site._typical_house_kw()
            if typical_kw is not None:
                house_w = min(house_w, max(0.0, typical_kw) * 1000.0)
        running = self._site.demand.tracker.running_hour(now)
        return hour_budget(
            target_kw=target_kw,
            running=running,
            now=now,
            house_w=house_w,
            ceiling_w=self._site._import_ceiling_w(),
            extra_wh=0.0 if running is None else running.discharge_wh,
            extra_covered_s=(None if running is None else running.discharge_covered_s) if battery_counts else None,
            quarter=self._site.target_quarter(now),
        )

    def _target_member(
        self,
        request: ChargerRequest,
        decision: RegulatorDecision | None,
        budget: HourBudget,
        released: Collection[str] = (),
    ) -> TargetMember:
        """One charger as the target's budget is shared: what it would draw, and whether the target may hold it (not
        a person's Start, not the car's minimum level's charge, nor a charge in `released`, set aside by a person
        until its departure)."""
        charger_entry_id = request.charger_entry_id
        charger_controller = controller_for(self._site.hass, charger_entry_id)
        phases = len(request.phases_used() or ()) or request.phases
        drawn = 0.0
        if request.measured_current_a is not None:
            values = [request.measured_current_a.get(phase).value for phase in (request.phases_used() or ())]
            drawn = max((value for value in values if value is not None), default=0.0)
        origin = None
        if charger_controller is not None:
            origin = getattr(charger_controller, "charge_origin", None) or getattr(
                charger_controller, "paused_charge_origin", None
            )
        paused = bool(getattr(charger_controller, "paused_by_balancing", False))
        proposed = None if decision is None else decision.proposed_current_a
        holdable = (
            charger_controller is not None
            # A person's Start charges now, within the target, as any charge does (its way past the target is a release,
            # `async_release_import_target`). Below the car's minimum level SpotNav charges at once
            # (`execution/min_soc_floor.py`): the floor wins over the target.
            and origin != ORIGIN_MIN_SOC
            # A person set the target aside for this charge until its departure (`async_release_import_target`).
            and charger_entry_id not in released
            # Neither an overload's lowering nor a decision with nothing to write is the target's to change.
            and (paused or (proposed is not None and decision is not None and not _must_lower(decision)))
        )
        if paused and holdable:
            # What the paused charge would resume at: a resume or a probe gives it no more (`_target_start_cap`).
            requested = getattr(charger_controller, "requested_current_a", None)
            wants = request.min_current_a if request.switch_only else float(requested or 0.0)
        elif holdable:
            wants = float(proposed or 0.0)
        elif paused:
            # A charge the target does not hold, paused by the fuse: it draws nothing while it waits, and when the fuse
            # resumes it, it is counted at what it draws then.
            wants = 0.0
        else:
            wants = drawn if proposed is None else max(0.0, proposed)
        write_wait_s, write_interval_s, set_a = _current_write_lock(charger_controller)
        return TargetMember(
            charger_entry_id=charger_entry_id,
            phases=phases,
            min_a=request.min_current_a,
            wants_a=wants,
            holdable=holdable,
            switch_only=request.switch_only,
            paused_this_hour=self._site._target_paused_hour.get(charger_entry_id) == budget.hour_start,
            draws_a=0.0 if paused else drawn,
            set_a=0.0 if paused else set_a,
            write_wait_s=write_wait_s,
            write_interval_s=write_interval_s,
        )

    def _a_start_not_yet_drawing(self) -> bool:
        """Whether a member charger is in a charge it was written at least its minimum for, but its own reading is
        still below that minimum: a start (or a resume) whose draw the charger has not reported yet."""
        max_age_s = float(self._site.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        wiring_by_charger: dict[str, Any] = self._site.config.get(CONF_PHASE_WIRING) or {}
        for charger_entry_id in self._site.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            charger_controller = controller_for(self._site.hass, charger_entry_id)
            if charger_controller is None or not (charger_controller.charging or charger_controller.start_pending):
                continue
            minimum = self._site._min_current_a(charger_entry_id)
            written = getattr(charger_controller.adapter, "last_current_a", None)
            if not isinstance(written, (int, float)) or isinstance(written, bool) or written < minimum:
                continue
            delivered = self._site._read_charger_measured_current(wiring_by_charger.get(charger_entry_id) or {})
            readings = (
                []
                if delivered is None
                else [
                    value.value
                    for value in (delivered.get(phase) for phase in PHASES)
                    if value.value is not None
                    and value.problem is None
                    and value.age_s is not None
                    and value.age_s <= max_age_s
                ]
            )
            if readings and max(readings) < minimum:
                return True
        return False

    def _target_shortfall(
        self, member: TargetMember, budget: HourBudget, now: datetime
    ) -> tuple[str, float, float, datetime | None] | None:
        """`(departure, kWh short, kWh needed, later departure)`: how much a plan's charge would miss its departure by
        under the target (`departure_shortfall_kwh`, negative: to spare) of what it still needs, and where it misses
        it the earliest whole hour after it by which it all fits under the same ceiling within the prices held
        (`later_departure`, `None`: none); or `None` for a charge with no plan and departure ahead.

        This hour and later ones are reckoned at the target less the house's typical load (`_typical_house_kw`, the
        estimate the plan counts on too, `import_target_plan_kw`), a later hour the house load forecast knows at the
        target less its expected load there (`import_target_plan_kw_by_hour`), never its load this instant: a
        kettle's half minute must not say the car will not be ready. What it still needs is what the plan expects of its windows' time
        left, plus what the running window is already behind (`PlanWatch.shortfall_kwh`): a window the target held
        is planned again at its end, so earlier windows' shortfalls are in the plan already
        (`planning/plan_watch.py`)."""
        charger_controller = controller_for(self._site.hass, member.charger_entry_id)
        plan = None if charger_controller is None else getattr(charger_controller, "plan", None)
        if plan is None or not plan.departure or not getattr(plan, "auto_owned", False):
            return None
        departure = dt_util.parse_datetime(plan.departure)
        if departure is None or departure.tzinfo is None:
            return None
        # What the plan still expects to deliver before the departure: its energy spread over its windows (the power
        # it planned at, which may already be the target's, `import_target_plan_kw`), for the windows' time left.
        windows = plan.windows
        power_kw = _plan_power_kw(plan)
        need_kwh = plan_remaining_kwh(windows, power_kw, now, departure)
        preview = preview_for(self._site.hass, member.charger_entry_id)
        if preview is not None:
            need_kwh += preview.import_target_shortfall_kwh()
        house_kw = self._site._typical_house_kw()
        if house_kw is None:
            house_kw = max(0.0, budget.house_w) / 1000.0
        # This hour at what its budget leaves beside the house's typical load (never above the plan's power, nothing
        # below the charger's minimum), every later hour at the target less that load.
        car_kw = member_w(member.phases, max(member.min_a, member.wants_a)) / 1000.0
        ceiling_kw = max(power_kw, car_kw)
        held_kw = min(ceiling_kw, max(0.0, budget.rate_w / 1000.0 - max(0.0, house_kw)))
        # Later hours at the target as set, less its margin as the hold keeps it: the month's free level lifts the
        # running hour only.
        set_kw = held_level_kw(
            budget.target_kw if self._site._target_effective is None else self._site._target_effective.set_kw
        )
        minimum_kw = member_w(member.phases, member.min_a) / 1000.0

        def later(house: float, hold_kw: float = set_kw) -> float:
            kw = min(ceiling_kw, max(0.0, hold_kw - max(0.0, house)))
            return 0.0 if kw < minimum_kw else kw

        later_kw = later(house_kw)
        # A later hour the house load forecast knows at the target less its own expected load (`site/load_forecast.py`),
        # the target no more than the power level where it holds then (the level alone without a target).
        target_kw = self._site._import_target_kw()
        power_level = self._site._power_level()
        later_by_hour = {}
        for start, kw in self._site.house_forecast.plan_kw_by_hour(now).items():
            if start < budget.hour_end:
                continue
            hold_kw = self._site.plan_hold_kw_at(start, target_kw, power_level)
            later_by_hour[start] = ceiling_kw if hold_kw is None else later(kw, held_level_kw(hold_kw))
        held_kw = 0.0 if held_kw < minimum_kw else held_kw
        shortfall = departure_shortfall_kwh(
            need_kwh=need_kwh,
            now=now,
            departure=departure,
            hour_end=budget.hour_end,
            held_kw=held_kw,
            later_kw=later_kw,
            later_kw_by_hour=later_by_hour,
        )
        if shortfall is None:
            return None
        later = None
        if shortfall > RISK_LEAVE_KWH:
            # Only where it may be at risk: the hours up to the end of the prices held, the first that fits.
            later = later_departure(
                need_kwh=need_kwh,
                now=now,
                departure=departure,
                hour_end=budget.hour_end,
                held_kw=held_kw,
                later_kw=later_kw,
                later_kw_by_hour=later_by_hour,
                until=self._site.prices_end(now),
                tz=dt_util.get_default_time_zone(),
            )
        return (plan.departure, shortfall, need_kwh, later)

    def _target_floor_a(
        self,
        request: ChargerRequest,
        voltage_by_phase: Mapping[PhaseName, float | None],
        max_age_s: float,
        battery_discharge_w: float = 0.0,
    ) -> float | None:
        """How far the target may lower this charger without raising what the fuse carries (`lowering_floor_a`), on
        this recompute's own readings; `None` when a phase cannot be judged. Under `battery_first` with the home
        battery read live and discharging, a drop up to this charger's part of its discharge (`battery_discharge_w`, the
        caller's share of `_battery_first_discharge`) only lowers the discharge, within the smallest fuse margin over
        its phases; under `car_first`, or with a battery that cannot be read live, the grid's phases alone decide."""
        phases = request.phases_used() or ()
        result = self._site.result
        if not phases or request.measured_current_a is None:
            return None
        for phase in phases:
            age = result.phase_signed_active_power_age_s.get(phase)
            if result.phase_signed_active_power_reason.get(phase) is not None or age is None or age > max_age_s:
                return None
        signed_current = any(result.phase_direction_source.get(phase) == "signed_current" for phase in phases)
        return lowering_floor_a(
            phases=phases,
            measured_a={phase: request.measured_current_a.get(phase).value for phase in phases},
            signed_power_w={phase: result.phase_signed_active_power_w.get(phase) for phase in phases},
            voltage_v={phase: voltage_by_phase.get(phase) for phase in phases},
            margin_a={phase: result.measured_margin_a.get(phase) for phase in phases} if signed_current else None,
            battery_discharge_w=battery_discharge_w,
            fuse_margin_a={phase: result.measured_margin_a.get(phase) for phase in phases},
        )


def _plan_power_kw(plan: Any) -> float:
    """The power a plan charges at in its windows (kW): its energy spread over its windows, else its own power."""
    window_h = sum(max(0.0, (end - start).total_seconds()) for start, end in plan.windows) / 3600.0
    if plan.energy_kwh and window_h > 0:
        return float(plan.energy_kwh) / window_h
    return float(plan.power_kw) if plan.power_kw else member_w(plan.phases, plan.amps) / 1000.0


def _projection(
    budget: HourBudget, members: Sequence[TargetMember], planned_w: Mapping[str, float] | None = None
) -> Projection:
    """The hold's period as the shed order reads it: its budget, and what the cars want (`share_budget`'s members): the
    ones it may hold at what they would draw, no more than what their plan needs now (`planned_w`: a car charging
    faster than its plan needs is no reason to shed anything; a charge paused for the rest of the period wants
    nothing in it), the others at what they draw."""
    planned = planned_w or {}
    held = sum(
        min(member_w(member.phases, member.wants_a), planned.get(member.charger_entry_id, float("inf")))
        for member in members
        if member.holdable and not member.paused_this_hour
    )
    unheld = sum(member_w(member.phases, member.wants_a) for member in members if not member.holdable)
    return Projection(
        period_start=budget.hour_start,
        period_end=budget.hour_end,
        period_s=budget.period_s,
        remaining_s=budget.remaining_s,
        rate_w=budget.rate_w,
        house_w=budget.house_w,
        cars_held_w=held,
        cars_unheld_w=unheld,
    )
