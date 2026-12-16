"""What the import target does, as the status, the minute rows, the change log and the diagnostics say it."""

from __future__ import annotations

import logging
from typing import Any, TYPE_CHECKING

from homeassistant.util import dt as dt_util

from ..import_target import ACTION_PAUSED, HourBudget, member_w
from ...runtime import controller_for
from .const import LIMIT_CAUSE_IMPORT_TARGET, TARGET_ROW_ACTIONS, TARGET_STATE_APPLIED, TARGET_STATE_OFF
from .helpers import _plan_departure
from .state import ImportTargetStatus

if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class TargetStatus(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    def import_target_holds(self, charger_entry_id: str) -> bool:
        """Whether the site's import target holds this charge back now: lowered, kept at the hour's end, or paused this
        hour (`planning/plan_watch.py` buys a window it held back again at its end)."""
        budget = self._target_budget
        if budget is None:
            return False
        if charger_entry_id in self._target_lowered or charger_entry_id in self._target_locked:
            return True
        return self._target_paused_hour.get(charger_entry_id) == budget.hour_start

    def _note_target(
        self,
        charger_entry_id: str,
        action: str,
        budget: HourBudget,
        *,
        cap_a: float | None = None,
        departure: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Keep a change of what the target does to a charger, for the diagnostics (one entry per change)."""
        log = self._history.target_log
        last = next((entry for entry in reversed(log) if entry.get("charger") == charger_entry_id), None)
        hour = budget.hour_start.isoformat()
        if last is not None and (last.get("hour"), last.get("action"), last.get("cap_a")) == (hour, action, cap_a):
            return
        self._log_target(charger_entry_id, action, budget, cap_a=cap_a, departure=departure, reason=reason)

    def _log_target(
        self, charger_entry_id: str | None, action: str, budget: HourBudget | None = None, **fields: Any
    ) -> None:
        """One entry of the import target's change log (`SiteHistory.note_target`), kept 24 hours across restarts:
        when, which charger (`None` for the site), what, the hour's budget where there is one, and the action's own
        fields. For the debug bundle only; never raises."""
        try:
            entry: dict[str, Any] = {"at": dt_util.utcnow().isoformat(), "charger": charger_entry_id, "action": action}
            if budget is not None:
                entry.update(
                    hour=budget.hour_start.isoformat(),
                    hold_kw=round(budget.hold_kw, 3),
                    hour_kw=round(budget.hour_kw, 3),
                    allowed_w=round(budget.allowed_w),
                    house_w=round(budget.house_w),
                )
            # Empty fields left out: a day of entries stays small.
            entry.update({key: value for key, value in fields.items() if value is not None})
            self._history.note_target(entry)
        except Exception:  # noqa: BLE001 - a diagnostic log never disturbs a decision
            _LOGGER.debug("SpotNav site %s: the import target's change could not be logged", self.entry_id, exc_info=True)

    def _note_target_state(self, state: str) -> None:
        """Log the import target's state (off, applied, or why it is not applied) when it changes."""
        if state == self._target_logged_state:
            return
        self._target_logged_state = state
        if state in (TARGET_STATE_APPLIED, TARGET_STATE_OFF):
            self._log_target(None, state)
        else:
            self._log_target(None, "not_applied", reason=state)

    def import_target_row(self) -> list[Any]:
        """The import target's columns on the site's minute row (`site_history.TARGET_SITE_COLUMNS`): the level the
        hour is held under (kW), what the chargers may draw (W), the house's power the budget used (W), and why it is
        not applied. All empty while no target is set, and under don't add's soft level (no target a person set:
        the diagnostics and the change log say it)."""
        budget = self._target_budget
        if budget is None or self._target_soft:
            return [None, None, None, self._target_not_applied]
        return [round(budget.hold_kw, 3), round(budget.allowed_w), round(budget.house_w), None]

    def import_target_charger_row(self, charger_entry_id: str) -> list[Any]:
        """The import target's columns on a member charger's minute row (`site_history.TARGET_CHARGER_COLUMNS`): what
        it does to the charger (`free`, `held`, `paused`, `released`, `exempt`) and the amps it caps it at. Empty under
        don't add's soft level, as `import_target_row`."""
        if self._target_budget is None or self._target_soft:
            return [None, None]
        if charger_entry_id in self._target_released or charger_entry_id in self._target_auto_released:
            return ["released", None]
        share = self._target_shares.get(charger_entry_id)
        if share is None:
            return [None, None]
        return [TARGET_ROW_ACTIONS.get(share.action, share.action), share.cap_a]

    @staticmethod
    def _release_until(charger_controller: Any) -> str | None:
        """The departure a release would last until (the plan's, while ahead), else `None`: until the unplug."""
        plan = getattr(charger_controller, "plan", None)
        departure = _plan_departure(plan)
        return None if departure is None or departure <= dt_util.utcnow() else plan.departure

    def _release_peak_kw(self, charger_entry_id: str, charger_controller: Any, budget: HourBudget) -> float | None:
        """The hour's import a release may reach (kW, whole): the house's expected load in the running hour (the house
        load forecast's, else its typical load, else its load now while none is measured) and the charge's full power
        at the current it is set to."""
        amps = getattr(charger_controller, "requested_current_a", None)
        plan = getattr(charger_controller, "plan", None)
        if not amps and plan is not None:
            amps = plan.amps
        if not amps:
            return None
        phases, _phase = self.reckoned_phases(charger_entry_id)
        house_kw = self.house_forecast.plan_kw_at(self.demand.now())
        if house_kw is None:
            house_kw = self._typical_house_kw()
        if house_kw is None:
            house_kw = max(0.0, budget.house_w) / 1000.0
        return float(round(max(0.0, house_kw) + member_w(phases, float(amps)) / 1000.0))

    def import_target_status(self, charger_entry_id: str) -> ImportTargetStatus | None:
        """What the import target does to this charger now, as the status says it, or `None` while it does nothing
        (not set, or not applied this hour), and under don't add's soft level: it tells nothing and asks nothing."""
        budget = self._target_budget
        if budget is None or self._target_soft:
            return None
        charger_controller = controller_for(self.hass, charger_entry_id)
        paused = (
            self._target_paused_hour.get(charger_entry_id) == budget.hour_start
            and charger_controller is not None
            and bool(getattr(charger_controller, "paused_by_balancing", False))
        )
        held_a: float | None = None
        if charger_entry_id in self._target_lowered and not paused:
            limit_a, cause = self.load_balancing_limit(charger_entry_id)
            if cause == LIMIT_CAUSE_IMPORT_TARGET:
                held_a = limit_a
        effective = self._target_effective
        return ImportTargetStatus(
            target_kw=budget.target_kw,
            set_kw=budget.target_kw if effective is None else effective.set_kw,
            hour_kw=round(budget.hour_kw, 2),
            held_a=held_a,
            paused_until=budget.hour_end if paused else None,
            released_for=self._target_released.get(charger_entry_id)
            or self._target_auto_released.get(charger_entry_id),
            house_over=budget.house_over,
            released_automatically=charger_entry_id not in self._target_released
            and charger_entry_id in self._target_auto_released,
            release_until=self._release_until(charger_controller),
            release_peak_kw=self._release_peak_kw(charger_entry_id, charger_controller, budget),
            at_risk=None if charger_entry_id in self._target_auto_released else self._target_risk.get(charger_entry_id),
        )

    def import_target_snapshot(self) -> dict[str, Any]:
        """The import target as the diagnostics show it: the hour's budget, or why it is not applied; what it does to
        each charger; the hour each was paused in, the departure it was set aside for, and its recent changes."""
        budget = self._target_budget
        return {
            "target_kw": self._import_target_kw(),
            # The level held to this hour: the target lifted to the month's free level (`free_kw`) where a part counts it.
            "effective": None
            if self._target_effective is None
            else {
                "kw": self._target_effective.kw,
                "free_kw": self._target_effective.free_kw,
                # The price's power level where it holds this hour: the level is never above it.
                "level_kw": self._target_effective.level_kw,
                # What the hour is held under: the level less its margin, once.
                "hold_kw": round(self._target_effective.hold_kw, 3),
            },
            "not_applied": self._target_not_applied,
            # The hold keeps the hour under don't add's soft level (`SiteDemandCeiling.soft_level_kw`), not a target;
            # the charges it gave way to for their departures.
            "soft": self._target_soft,
            "soft_released": dict(self._soft_released),
            "budget": None
            if budget is None
            else {
                "hour_start": budget.hour_start.isoformat(),
                # The level shown (the target, or the month's peak) and what the hour is held under.
                "target_kw": budget.target_kw,
                "hold_kw": round(budget.hold_kw, 3),
                "hour_kw": round(budget.hour_kw, 3),
                "so_far_kwh": round(budget.so_far_kwh, 3),
                "remaining_s": round(budget.remaining_s, 1),
                "house_w": round(budget.house_w),
                "allowed_w": round(budget.allowed_w),
                "house_over": budget.house_over,
            },
            "chargers": {
                charger_entry_id: {
                    "action": share.action,
                    "cap_a": share.cap_a,
                    "lowered": charger_entry_id in self._target_lowered,
                    "kept_at_hour_end": charger_entry_id in self._target_locked,
                    "inert": self._target_inert.get(charger_entry_id),
                    "floor_limited": charger_entry_id in self._target_floor_limited,
                    # Why a rule beyond the share decided (`slow_charger`), and the wait for its next current write.
                    "reason": share.reason
                    or (self._target_pause_reason(charger_entry_id, budget) if share.action == ACTION_PAUSED else None),
                    "write_wait_s": round(self._target_write_wait.get(charger_entry_id, 0.0), 1),
                }
                for charger_entry_id, share in self._target_shares.items()
            },
            "paused_hour": {key: value.isoformat() for key, value in self._target_paused_hour.items()},
            "released": dict(self._target_released),
            "released_by_plan": dict(self._target_auto_released),
            # The departures a person chose "Take what fits" for (`async_take_what_fits`).
            "takes_what_fits": dict(self._target_acknowledged),
            # The departures a person moved with "Later departure" (`async_later_departure`).
            "later_departure": {
                charger_entry_id: {"from": moved.isoformat(), "to": to.isoformat()}
                for charger_entry_id, (moved, to) in self._target_later.items()
            },
            "at_risk": {
                charger_entry_id: {"departure": risk.departure, "missing_kwh": risk.missing_kwh, "choice": risk.choice}
                for charger_entry_id, risk in self._target_risk.items()
            },
            "log": self._history.target_log,
        }
