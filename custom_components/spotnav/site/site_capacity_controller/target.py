"""The site's import target: the level the running hour is held under (the target lifted to the month's free level, the
price's power level), the hold itself, what a plan counts on under it hour by hour, a person's "Take what fits" and
"Later departure", and what will not be ready in time."""

from __future__ import annotations

import logging
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from functools import partial
from typing import Any, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ...const import CONF_CHARGER_ENTRY_IDS, CONF_MEASURED_CURRENT_SOURCE, CONF_PHASE_WIRING
from ..demand_tracker import TargetMark
from ..import_target import (
    effective_target,
    held_level_kw,
    member_w,
    stored_import_target_kw,
)
from ...core.electric import site_fuse_kw
from ..does_not_fit import site_does_not_fit
from ..not_ready import site_not_ready
from ...planning.auto_settings import IF_NOT_READY_ASK, IF_NOT_READY_HOLD, IF_NOT_READY_RELEASE
from ...runtime import charger_data, controller_for, domain_data, preview_for
from ..regulator import RegulatorDecision
from ..site_capacity import ChargerRequest, PhaseName
from .decide.target import (
    plan_hold_kw,
    planned_kw,
    target_ceiling_a,
    target_mark,
    target_start_cap,
    typical_house_kw,
)
from .const import (
    ERROR_NO_DEPARTURE, ERROR_NO_IMPORT_TARGET, ERROR_NO_LATER_DEPARTURE, ERROR_STALE_DEPARTURE, PLAN_LEVEL_HOURS,
    RELEASE_END_DEPARTURE_CHANGED, TARGET_HOUSE_HOURS,
)
from .helpers import _aware_instant, _log_replan_failure, _phase_count, _plan_departure

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class ImportTarget(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def _target_mark(self) -> TargetMark | None:
        """What the import target did this hour as of its last decision (held a charger's current down, or paused a
        charger), for the power view's marks; `None` while it holds nothing."""
        budget = self._target_budget
        if budget is None or self._target_soft:
            # Don't add's soft level marks nothing as the import target's.
            return None
        mark = target_mark(
            held=bool(self._target_lowered or self._target_locked),
            paused_hours=self._target_paused_hour.values(),
            hour_start=budget.hour_start,
        )
        if mark is None:
            return None
        held, paused = mark
        return TargetMark(hour_start=budget.hour_start, held=held, paused=paused)

    def _import_target_kw(self) -> float | None:
        """The site's import target as stored, read from its entry: it is written without a reload."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        return stored_import_target_kw(self.config if entry is None else entry.data)

    def _power_level(self) -> Any:
        """The power level of the electricity price the site measures for (`PowerLevel`), `None` without one."""
        from ...pricing.price_source import site_power_level  # noqa: PLC0415 - it imports the planner

        return site_power_level(self.hass, self.entry_id)

    def _hold_set_kw(self) -> float | None:
        """What the hold keeps the hour under before the month's free level and the power level: the import target
        as set, else the power level (held in its own hours only), `None` with neither."""
        target_kw = self._import_target_kw()
        if target_kw is not None:
            return target_kw
        level = self._power_level()
        return None if level is None else level.level_kw

    def prices_end(self, now: datetime) -> datetime | None:
        """The end of the prices held for the site's area (nothing is fetched), `None` without any: how far a "Later
        departure" is looked for (`import_target.later_departure`)."""
        from ...battery.plan_runtime import price_days, site_price_source_of  # noqa: PLC0415 - it imports the site

        try:
            documents = price_days(self.hass, site_price_source_of(self.hass, self), now)
        except Exception:  # noqa: BLE001 - no later departure is offered rather than a recompute failing
            _LOGGER.debug("SpotNav site %s: the prices held could not be read", self.entry_id, exc_info=True)
            return None
        return max((document.intervals[-1].utc_end for document in documents if document.intervals), default=None)

    def plan_hold_kw_at(self, start: datetime, target_kw: float | None, level: Any) -> float | None:
        """The level a plan counts on the hold keeping the hour starting at `start` under (kW, before its margin): the
        import target, no more than the power level where it holds then; the power level alone without a target, in
        its hours; `None` where nothing holds the hour."""
        tz = self.demand.tracker.tz
        return plan_hold_kw(target_kw, level.level_kw if level is not None and level.counts(start, tz) else None)

    def effective_import_target_kw(self, set_kw: float | None) -> float | None:
        """The level the running hour is held under now (`ImportTargetHold._effective_import_target`): the import
        target lifted to the month's free level, for the dashboard's line beside the target. `None` without a target. Worked out on its
        own, never through the hold's cache: reading it changes nothing a charger is told."""
        if set_kw is None:
            return None
        return self._worked_out_import_target(set_kw, self.demand.now())[0].kw

    def target_quarter(self, now: datetime) -> bool:
        """Whether the import target holds the running quarter hour instead of the hour (`import_target.hour_budget`):
        a demand-charge part, or the power level, that counts the running hour bills quarter hours."""
        from ...planning.demand_charge import counted_day, hour_start  # noqa: PLC0415 - kept beside its only use
        from ...pricing.price_source import site_demand_components  # noqa: PLC0415 - it imports the planner

        tz = self.demand.tracker.tz
        current = hour_start(now, tz)
        if any(
            component.quarter and counted_day(component, current, tz) is not None
            for component in site_demand_components(self.hass, self.entry_id)
        ):
            return True
        level = self._power_level()
        return level is not None and level.quarter and level.counts(current, tz)

    def _worked_out_import_target(
        self, set_kw: float, now: datetime, known_key: Any = None
    ) -> tuple[Any, Any]:
        """`(effective target, its key)`; `(None, key)` when `known_key` is the key and the hold's own figure stands."""
        from ...planning.demand_charge import hour_start  # noqa: PLC0415 - kept beside its only use
        from ...pricing.price_source import site_demand_components  # noqa: PLC0415 - it imports the planner

        components = site_demand_components(self.hass, self.entry_id)
        tracker = self.demand.tracker
        current = hour_start(now, tracker.tz)
        # The power level holding in the running hour: a cap nothing lifts.
        power_level = self._power_level()
        level_kw = (
            power_level.level_kw if power_level is not None and power_level.counts(current, tracker.tz) else None
        )
        key = (set_kw, components, level_kw, tracker.month, len(tracker.hours), current, tracker.tz)
        if known_key is not None and key == known_key and self._target_effective is not None:
            return None, key
        if not components:
            return effective_target(set_kw, (), level_kw), key
        from ...planning.demand_charge import component_month, free_level_hours  # noqa: PLC0415 - kept beside its only use

        # Each hour at its floor (its import over the whole hour, a gap counted as none): never above what the
        # operator billed, where the mean over the time measured may be. An hour read from Home Assistant's
        # statistics (`imported`) is an approximation: it lifts the target only when shown `complete` (all twelve
        # 5-minute rows, read once with the back-fill, never here).
        hours = free_level_hours(tracker.month_hours(now))
        levels = [component_month(component, hours, tracker.tz, now).free_kw for component in components]
        return effective_target(set_kw, levels, level_kw), key

    def soft_level_rate_kw(self, now: datetime) -> float | None:
        """What the rest of the running hour (or quarter, as the parts count it) may still import on average under
        don't add's soft level, its margin taken (kW, `import_target.hour_budget`'s `rate_w`): the most the home
        battery's grid charge may lift the site's import to (`battery/control/exec_inputs.py`). `None` while an
        import target or the power level holds the running hour, don't add does not act or no priced part counts the
        hour, or the hour cannot be measured well enough (the guard is then off, as the hold is)."""
        from ...planning.demand_charge import hour_start  # noqa: PLC0415 - kept beside its use
        from ..import_target import hour_budget  # noqa: PLC0415

        if self._import_target_kw() is not None:
            return None
        level = self._power_level()
        if level is not None and level.counts(hour_start(now, self.demand.tracker.tz), self.demand.tracker.tz):
            return None
        soft_kw = self.demand_ceiling.soft_level_kw(now)
        if soft_kw is None:
            return None
        budget, _reason = hour_budget(
            target_kw=soft_kw,
            running=self.demand.tracker.running_hour(now),
            now=now,
            house_w=0.0,
            ceiling_w=float("inf"),
            quarter=self.target_quarter(now),
        )
        return None if budget is None else budget.rate_w / 1000.0

    def _import_ceiling_w(self) -> float:
        """The most the import target's budget lets the chargers draw (W): the main fuse as power on the site's
        network and phases (`site_fuse_kw`); unbounded without a fuse, 0 W for one that is stored but unusable."""
        fuse_kw = site_fuse_kw(self.config, _phase_count(self))
        return float("inf") if fuse_kw is None else fuse_kw * 1000.0

    def _typical_house_kw(self) -> float | None:
        """What the house typically draws (kW): its mean over its last `TARGET_HOUSE_HOURS` measured hours and the
        running hour so far, each by the time it was measured; `None` before any is. A kettle's half minute weighs half
        a minute in it."""
        tracker = self.demand.tracker
        # Only SpotNav's own hours: one read from Home Assistant's statistics never changes what a charger is told.
        hours = [
            hour.house_kw
            for hour in (*tracker.previous, *tracker.hours)
            if hour.house_kw is not None and not hour.imported
        ]
        running = tracker.running
        return typical_house_kw(
            hours,
            hours_kept=TARGET_HOUSE_HOURS,
            running_wh=None if running is None else running.house_wh,
            running_covered_s=0.0 if running is None else running.house_covered_s,
        )

    def _hold_to_import_target(
        self,
        decisions: dict[str, RegulatorDecision],
        requests: Sequence[ChargerRequest],
        voltage_by_phase: Mapping[PhaseName, float | None],
        max_age_s: float,
    ) -> dict[str, RegulatorDecision]:
        """The fuse's decisions with the import target min-ed in (`ImportTargetHold.hold`, `site/import_target_hold.py`)."""
        return self._import_target_hold.hold(decisions, requests, voltage_by_phase, max_age_s)

    def _if_not_ready(self, charger_entry_id: str, departure: str | None = None) -> str:
        """The plan's choice for a departure the target makes it miss (`AutoSettings.if_not_ready`): `hold` for the
        departure a person chose "Take what fits" for (`async_take_what_fits`; `departure` `None`: the plan's own)."""
        if departure is None:
            plan = getattr(controller_for(self.hass, charger_entry_id), "plan", None)
            departure = None if plan is None else plan.departure
        acknowledged = self._target_acknowledged.get(charger_entry_id)
        if acknowledged is not None and acknowledged == departure:
            return IF_NOT_READY_HOLD
        store = domain_data(self.hass).auto_store
        return IF_NOT_READY_ASK if store is None else store.settings(charger_entry_id).if_not_ready

    def async_take_what_fits(
        self, charger_entry_id: str, *, for_departure: int | None = None, source: str | None = None
    ) -> str | None:
        """A person's "Take what fits" for this charge (the card, the app): the plan's departure ahead is held as
        `if_not_ready` `hold` would hold it, for that departure only; the lasting `if_not_ready` is left as it is. Ends
        at the departure, an unplug or another departure (`_prune_released`); kept across a restart. The error's code,
        else `None`: `spotnav_no_import_target` (the site has neither a target nor a power level),
        `spotnav_no_departure` (no plan's departure ahead), `spotnav_stale_departure` (a phone's button told for a
        departure, `for_departure` in epoch seconds, that is not the plan's any more)."""
        if self._hold_set_kw() is None:
            self._log_target(charger_entry_id, "takes_what_fits_refused", source=source, error=ERROR_NO_IMPORT_TARGET)
            return ERROR_NO_IMPORT_TARGET
        plan = getattr(controller_for(self.hass, charger_entry_id), "plan", None)
        departure = _plan_departure(plan)
        if departure is None or departure <= dt_util.utcnow():
            self._log_target(charger_entry_id, "takes_what_fits_refused", source=source, error=ERROR_NO_DEPARTURE)
            return ERROR_NO_DEPARTURE
        assert plan is not None
        if for_departure is not None and for_departure != int(departure.timestamp()):
            self._log_target(charger_entry_id, "takes_what_fits_refused", source=source, error=ERROR_STALE_DEPARTURE)
            return ERROR_STALE_DEPARTURE
        _LOGGER.info(
            "SpotNav site %s: charger %s takes what fits under the import target until %s, as a person chose",
            self.entry_id,
            charger_entry_id,
            plan.departure,
        )
        self._target_acknowledged[charger_entry_id] = plan.departure
        if self._target_auto_released.get(charger_entry_id) == plan.departure:
            # The plan's own release gives way to the person's choice for this departure.
            del self._target_auto_released[charger_entry_id]
        risk = self._target_risk.get(charger_entry_id)
        if risk is not None and risk.departure == plan.departure:
            # Said as chosen at once; the phones' notice is taken off.
            self._target_risk[charger_entry_id] = replace(risk, choice=IF_NOT_READY_HOLD)
            self._tell_target_risk()
        self._save_released()
        self._log_target(charger_entry_id, "takes_what_fits", self._target_budget, source=source, until=plan.departure)
        self._recompute()
        return None

    def async_later_departure(
        self,
        charger_entry_id: str,
        *,
        for_departure: int | None = None,
        to: int | None = None,
        source: str | None = None,
    ) -> str | None:
        """A person's "Later departure" (the card, the app, a phone's button): the plan's departure ahead is moved to
        the later one where it all fits under the same ceiling (`TargetRisk.later_departure`; a phone's button gives
        the time it was told, `to` in epoch seconds), for this departure only: the departure's settings (the daily
        time, the weekdays, the calendar) are left as they are, and the charger's plan is made again for it
        (`later_departure_for`). Ends at the later departure, an unplug or another departure set; kept across a
        restart. The error's code, else `None`: `spotnav_no_import_target`, `spotnav_no_departure`,
        `spotnav_stale_departure` (`for_departure` is not the plan's departure any more), `spotnav_no_later_departure`
        (nothing later fits within the prices held, or `to` is not the later departure the risk holds now, or cannot
        be read)."""
        if self._hold_set_kw() is None:
            self._log_target(charger_entry_id, "later_departure_refused", source=source, error=ERROR_NO_IMPORT_TARGET)
            return ERROR_NO_IMPORT_TARGET
        plan = getattr(controller_for(self.hass, charger_entry_id), "plan", None)
        departure = None if plan is None or not plan.departure else _aware_instant(plan.departure)
        now = dt_util.utcnow()
        if departure is None or departure <= now:
            self._log_target(charger_entry_id, "later_departure_refused", source=source, error=ERROR_NO_DEPARTURE)
            return ERROR_NO_DEPARTURE
        assert plan is not None
        if for_departure is not None and for_departure != int(departure.timestamp()):
            self._log_target(charger_entry_id, "later_departure_refused", source=source, error=ERROR_STALE_DEPARTURE)
            return ERROR_STALE_DEPARTURE
        risk = self._target_risk.get(charger_entry_id)
        later = (
            None
            if risk is None or risk.departure != plan.departure or risk.later_departure is None
            else _aware_instant(risk.later_departure)
        )
        if to is not None and later is not None:
            # A phone's button: only the later departure it was told, and the one the risk still holds. A time that
            # cannot be read, or any other time, is not taken.
            try:
                told: datetime | None = datetime.fromtimestamp(to, tz=dt_util.UTC)
            except (OverflowError, ValueError, OSError):
                _LOGGER.debug("SpotNav site %s: a later departure's time %r cannot be read", self.entry_id, to)
                told = None
            if told is None or int(told.timestamp()) != int(later.timestamp()):
                _LOGGER.debug(
                    "SpotNav site %s: the later departure told (%r) is not the one held now (%s); not taken",
                    self.entry_id, to, later.isoformat(),
                )
                later = None
        if later is None or later <= departure:
            self._log_target(charger_entry_id, "later_departure_refused", source=source, error=ERROR_NO_LATER_DEPARTURE)
            return ERROR_NO_LATER_DEPARTURE
        was = self._target_later.get(charger_entry_id)
        # A departure already moved keeps the one first moved: the plan's own departure is what it replaces.
        moved = departure if was is None or was[1] != departure else was[0]
        _LOGGER.info(
            "SpotNav site %s: charger %s departs at %s instead of %s, for this departure only, as a person chose",
            self.entry_id,
            charger_entry_id,
            later.isoformat(),
            plan.departure,
        )
        self._target_later[charger_entry_id] = (moved, later)
        self._save_released()
        self._log_target(
            charger_entry_id, "later_departure", self._target_budget, source=source, until=later.isoformat(),
            was=plan.departure,
        )
        self._replan(charger_entry_id)
        return None

    def later_departure_for(self, charger_entry_id: str) -> tuple[datetime, datetime] | None:
        """`(departure moved, departure it moves to)` where a person chose "Later departure" for this charger's
        departure (`async_later_departure`), else `None`: what its plan reads (`AutoPlannerController`)."""
        return self._target_later.get(charger_entry_id)

    def drop_later_departure(self, charger_entry_id: str, reason: str = RELEASE_END_DEPARTURE_CHANGED) -> None:
        """A person set another departure (the charger's departure settings were written): a "Later departure" no
        longer holds. The plan is made again by the write itself."""
        moved = self._target_later.pop(charger_entry_id, None)
        if moved is None:
            return
        self._save_released()
        self._log_target(charger_entry_id, "later_departure_ended", reason=reason, until=moved[1].isoformat())

    def _replan(self, charger_entry_id: str) -> None:
        """The charger's plan made again (its departure moved, or moved back), then the site's recompute."""
        preview = preview_for(self.hass, charger_entry_id)
        if preview is not None:
            task = self.hass.async_create_background_task(
                preview.async_recalculate(), f"spotnav replan {charger_entry_id}", eager_start=False
            )
            task.add_done_callback(partial(_log_replan_failure, self.entry_id, charger_entry_id))
        self._recompute()

    def _notifier_of(self, charger_entry_id: str) -> Any:
        data = charger_data(self.hass, charger_entry_id)
        return None if data is None else data.notifier

    def _tell_target_risk(self) -> None:
        """Tell what will not be ready in time (`notifications/site_notice.py`): a car alone as its charger's notifier
        tells it (`ChargerNotifier.does_not_fit`, where the plan asks the person), several deadlines (cars, the spa's
        baths, the sauna's sessions) as the site's one combined notice; told once per deadline in the daytime, and
        taken off the phones once it fits again or a choice is made."""
        blocks: dict[str, dict[str, Any] | None] = {}
        risks: dict[str, Any] = {}
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            if self._notifier_of(charger_entry_id) is None:
                continue
            risk = self._target_risk.get(charger_entry_id)
            # Asked only where the plan asks; `hold` and `release` (the person's lasting answer, or a choice for this
            # departure) are said in the status alone.
            told = risk if risk is not None and risk.choice == IF_NOT_READY_ASK else None
            block = None
            if told is not None:
                try:
                    block = site_does_not_fit(self, charger_entry_id)
                except Exception:  # noqa: BLE001 - the phones keep what they were told; the hold goes on
                    _LOGGER.debug("SpotNav site %s: the does-not-fit block could not be made", self.entry_id, exc_info=True)
                    continue
            blocks[charger_entry_id] = block
            risks[charger_entry_id] = told
        try:
            site_block = site_not_ready(self, blocks)
        except Exception:  # noqa: BLE001 - the cars are told on their own as before
            _LOGGER.debug("SpotNav site %s: what will not be ready could not be reckoned", self.entry_id, exc_info=True)
            site_block = None
        outcomes = self.site_notice.update(site_block, blocks)
        for charger_entry_id, outcome in outcomes.items():
            # What the phones were told, for the change log: told, or taken off (with the departure and shortfall last
            # told).
            told = risks.get(charger_entry_id)
            if outcome == "told" and told is not None:
                self._target_noticed[charger_entry_id] = (told.departure, told.missing_kwh)
                departure, missing_kwh = told.departure, told.missing_kwh
            else:
                departure, missing_kwh = self._target_noticed.pop(charger_entry_id, (None, None))
            self._log_target(charger_entry_id, f"notice_{outcome}", departure=departure, missing_kwh=missing_kwh)

    def _target_ceiling_a(self, charger_entry_id: str) -> float | None:
        """The most the import target leaves this charger now (`TargetShare.room_a`; `0.0` while it pauses it), `None`
        when it holds nothing back: no yield step and no probe goes above it."""
        share = self._target_shares.get(charger_entry_id)
        if share is None:
            return None
        return target_ceiling_a(share.action, share.room_a, self._target_raise_lock.get(charger_entry_id))

    def import_target_plan_kw(self, charger_entry_id: str) -> float | None:
        """The power a plan for this charger counts on under the site's import target (kW): the target less what the
        house typically draws (`_typical_house_kw`), and never below the charger's minimum, which is all the hold ever
        gives a charge it runs. `None` while the target holds nothing (not set, load balancing off), cannot hold this
        charger (no current of its own, `_target_inert`) or held it only part of the way (`_target_floor_limited`), or
        the house's load is not known: the plan then counts on the car's
        own power, and a window the hold keeps short is planned again at its end (`planning/plan_watch.py`)."""
        level = self._target_plan_level(charger_entry_id)
        if level is not None and self._import_target_kw() is None:
            # The power level alone holds in its own hours only: those are capped hour by hour
            # (`import_target_plan_kw_by_hour`), every other hour counts on the car's own power.
            return None
        house_kw = None if level is None else self._typical_house_kw()
        if level is None or house_kw is None:
            return None
        held_kw, minimum_kw = level
        return planned_kw(held_kw, minimum_kw, house_kw)

    def import_target_plan_kw_by_hour(self, charger_entry_id: str) -> dict[datetime, float] | None:
        """Per hour (`{hour_start (UTC): kW}`), what `import_target_plan_kw` is with the house's expected load in that
        hour (`site/house_forecast.py`'s `plan_kw_by_hour`: the import less the chargers, also on a battery site whose
        house figure is the whole load) in place of its typical load: the target less it, never below the charger's
        minimum. Only the hours the forecast knows; the plan takes `import_target_plan_kw` for the rest
        (`PlanRequest.power_cap_kw_by_hour`). In the power level's hours the target is no more than the level, and
        without a target the level alone caps its own hours (`plan_hold_kw_at`), from the house's typical load where
        there is no forecast. `None` whenever `import_target_plan_kw` holds nothing for the charger, or
        there is no forecast: the plan is then the one with the flat figure."""
        from ...planning.demand_charge import hour_start  # noqa: PLC0415 - kept beside its use

        level = self._target_plan_level(charger_entry_id)
        if level is None:
            return None
        now = self.demand.now()
        by_hour = self.house_forecast.plan_kw_by_hour(now)
        _held_kw, minimum_kw = level
        target_kw = self._import_target_kw()
        power_level = self._power_level()
        if power_level is not None and not by_hour:
            # No forecast: the power level's hours still hold, at the house's typical load.
            typical = self._typical_house_kw()
            if typical is None:
                return None
            current = hour_start(now, self.demand.tracker.tz)
            by_hour = {current + timedelta(hours=offset): typical for offset in range(PLAN_LEVEL_HOURS)}
        if not by_hour:
            return None
        caps: dict[datetime, float] = {}
        for start, house_kw in by_hour.items():
            hold_kw = self.plan_hold_kw_at(start, target_kw, power_level)
            if hold_kw is not None:
                caps[start] = planned_kw(held_level_kw(hold_kw), minimum_kw, house_kw)
        return caps or None

    def _target_plan_level(self, charger_entry_id: str) -> tuple[float, float] | None:
        """`(held level, the charger's minimum)` in kW for a plan under the import target (`import_target_plan_kw`), or
        `None` when the target holds nothing for this charger's plan."""
        target_kw = self._hold_set_kw()
        if target_kw is None or not self._active_control_allowed():
            return None
        wiring = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        if self._if_not_ready(charger_entry_id) == IF_NOT_READY_RELEASE:
            # The plan lets the departure win: it counts on the car's own power, and the target gives way when needed.
            return None
        switch_only = self._is_switch_only_charger(controller_for(self.hass, charger_entry_id))
        if (
            (not switch_only and not wiring.get(CONF_MEASURED_CURRENT_SOURCE))
            or charger_entry_id in self._target_inert
            or charger_entry_id in self._target_floor_limited
        ):
            # The hold cannot act on this charger (no current of its own to judge a lowering on, or a phase that cannot
            # be judged now): the plan counts on the car's own power, not on a hold that does not come.
            return None
        # The target as set, less its margin as the hold keeps it (`held_level_kw`): the month's free level lifts the
        # running hour's hold only, and a plan's later hours may be counted by no part, a new day or a new month.
        return held_level_kw(target_kw), self.plan_minimum_kw(charger_entry_id)

    def plan_minimum_kw(self, charger_entry_id: str) -> float:
        """The least power the charger charges at (kW): its minimum current on the phases it is reckoned on."""
        phases, _phase = self.reckoned_phases(charger_entry_id)
        return member_w(phases, self._min_current_a(charger_entry_id)) / 1000.0

    def _target_start_cap(self, charger_entry_id: str) -> float | None:
        """The most a resume or a probe may give this charger for the import target: `0.0` while the target pauses
        it, the held amps while it holds it (no more than the hour's end keeps it at), `None` when the target holds
        nothing back."""
        share = self._target_shares.get(charger_entry_id)
        if share is None:
            return None
        # The hour's end raises nothing the target held above where it keeps it, and a resume is a raise.
        return target_start_cap(share.action, share.cap_a, self._target_raise_lock.get(charger_entry_id))
