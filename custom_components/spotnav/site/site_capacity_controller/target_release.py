"""The import target set aside: a person's release until a departure or the unplug, kept in the site's store with the
departures a person chose for, ended by the rules of each, and the target's pause latched to the hour's end."""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ...const import DOMAIN
from ..import_target import HourBudget
from ...planning.auto_settings import MANUAL_START
from ...runtime import controller_for, domain_data, preview_for
from .const import (
    ACKNOWLEDGED_TAKES_WHAT_FITS, ERROR_NO_IMPORT_TARGET, ERROR_STALE_DEPARTURE, RELEASE_END_CHARGE_ENDED,
    RELEASE_END_DEPARTURE_CHANGED, RELEASE_END_DEPARTURE_PASSED, RELEASE_END_NOON, RELEASE_END_UNPLUGGED,
)
from .helpers import _aware_instant, _unplug_release_since, unplug_release_latest, unplug_release_value

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class TargetRelease:
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

    async def _async_load_released(self) -> None:
        """Read the departures a person set the target aside until; a malformed record is dropped."""
        try:
            raw = await self._target_release_store.async_load()
        except Exception:  # noqa: BLE001 - what was kept is a person's choice: a site never fails to start on it
            _LOGGER.debug("SpotNav site %s: the import target's set-asides could not be read", self.entry_id, exc_info=True)
            return
        released = raw.get("released") if isinstance(raw, dict) else None
        if isinstance(released, dict):
            kept: dict[str, str] = {}
            for key, value in released.items():
                if not isinstance(key, str) or not isinstance(value, str):
                    continue
                since = _unplug_release_since(value)
                if since is not None:
                    kept[key] = unplug_release_value(since)
                    continue
                moment = _aware_instant(value)
                if moment is not None:
                    # Kept as written where it has its offset (the plan's departure is compared as text).
                    kept[key] = value if dt_util.parse_datetime(value).tzinfo is not None else moment.isoformat()
            self._target_released = kept
        acknowledged = raw.get("acknowledged") if isinstance(raw, dict) else None
        if isinstance(acknowledged, dict):
            kept_choices: dict[str, str] = {}
            for key, value in acknowledged.items():
                if not isinstance(key, str) or not isinstance(value, dict):
                    continue
                departure = value.get("departure")
                if value.get("choice") != ACKNOWLEDGED_TAKES_WHAT_FITS or not isinstance(departure, str):
                    continue
                parsed = dt_util.parse_datetime(departure)
                if parsed is not None and parsed.tzinfo is not None:
                    kept_choices[key] = departure
            self._target_acknowledged = kept_choices
        later = raw.get("later") if isinstance(raw, dict) else None
        if isinstance(later, dict):
            kept_later: dict[str, tuple[datetime, datetime]] = {}
            for key, value in later.items():
                if not isinstance(key, str) or not isinstance(value, dict):
                    continue
                moved = value.get("from")
                to = value.get("to")
                if not isinstance(moved, str) or not isinstance(to, str):
                    continue
                moved_at, to_at = _aware_instant(moved), _aware_instant(to)
                if moved_at is not None and to_at is not None and to_at > moved_at:
                    kept_later[key] = (moved_at, to_at)
            self._target_later = kept_later

    def _save_released(self) -> None:
        self._target_release_store.async_delay_save(self._released_record, 1.0)

    def _released_record(self) -> dict[str, Any]:
        """What the site's store keeps: the set-asides, the departures a person chose "Take what fits" for, and the
        ones a person moved with "Later departure"."""
        return {
            "released": dict(self._target_released),
            "acknowledged": {
                charger_entry_id: {"departure": departure, "choice": ACKNOWLEDGED_TAKES_WHAT_FITS}
                for charger_entry_id, departure in self._target_acknowledged.items()
            },
            "later": {
                charger_entry_id: {"from": moved.isoformat(), "to": to.isoformat()}
                for charger_entry_id, (moved, to) in self._target_later.items()
            },
        }

    @staticmethod
    async def async_remove_released(hass: HomeAssistant, entry_id: str) -> None:
        """The site is gone for good: forget what was set aside, and the grid sign's tally."""
        await Store(hass, 1, f"{DOMAIN}.import_target_release.{entry_id}").async_remove()
        await Store(hass, 1, f"{DOMAIN}.grid_sign.{entry_id}").async_remove()

    def _release_over(self, charger_entry_id: str, departure: str, now: datetime) -> bool:
        return self._release_end(charger_entry_id, departure, now) is not None

    def _release_end(self, charger_entry_id: str, departure: str, now: datetime) -> str | None:
        """Whether a set-aside until `departure` has ended: the departure passed, the car was unplugged, or the plan
        is now for another departure (earlier or later), which the set-aside was not given for. One with no departure
        (`RELEASED_UNTIL_UNPLUG`) ends at the unplug, when the car ends the charge by itself after it was given
        (`car_ended_at`), or at the next local noon (`unplug_release_latest`), whichever comes first: a charger that
        cannot report the plug, or a car that is full, does not keep it into the next day."""
        charger_controller = controller_for(self.hass, charger_entry_id)
        unplugged = charger_controller is not None and charger_controller.adapter.vehicle_connected() is False
        if unplugged:
            return RELEASE_END_UNPLUGGED
        since = _unplug_release_since(departure)
        if since is not None:
            ended = None if charger_controller is None else getattr(charger_controller, "car_ended_at", None)
            if isinstance(ended, datetime) and ended > since:
                return RELEASE_END_CHARGE_ENDED
            return RELEASE_END_NOON if now >= unplug_release_latest(since) else None
        moment = _aware_instant(departure)
        if moment is None or moment <= now:
            return RELEASE_END_DEPARTURE_PASSED
        plan = None if charger_controller is None else getattr(charger_controller, "plan", None)
        if plan is None or plan.departure != departure:
            return RELEASE_END_DEPARTURE_CHANGED
        return None

    def _prune_released(self, now: datetime) -> None:
        """A person's set-aside, and one the plan's choice made, end as `_release_over` says. A person's set-aside
        until a departure whose plan a person's Start then dropped is kept, until the unplug (`unplug_release_value`,
        from now): the Start is a charge of theirs, and they released the target for this plug-in."""
        changed = False
        for charger_entry_id, departure in list(self._target_released.items()):
            if self._dropped_by_a_start(charger_entry_id, departure, now):
                kept = unplug_release_value(now)
                self._target_released[charger_entry_id] = kept
                self._log_target(charger_entry_id, "release_kept", reason="person_start", until=kept, was=departure)
                changed = True
                continue
            reason = self._release_end(charger_entry_id, departure, now)
            if reason is not None:
                del self._target_released[charger_entry_id]
                self._log_target(charger_entry_id, "release_ended", reason=reason, until=departure)
                changed = True
        for charger_entry_id, departure in list(self._target_acknowledged.items()):
            reason = self._release_end(charger_entry_id, departure, now)
            if reason is not None:
                del self._target_acknowledged[charger_entry_id]
                self._log_target(charger_entry_id, "takes_what_fits_ended", reason=reason, until=departure)
                changed = True
        for charger_entry_id, (moved, to) in list(self._target_later.items()):
            reason = self._later_end(charger_entry_id, moved, to, now)
            if reason is not None:
                del self._target_later[charger_entry_id]
                self._log_target(charger_entry_id, "later_departure_ended", reason=reason, until=to.isoformat())
                changed = True
                if reason != RELEASE_END_DEPARTURE_CHANGED:
                    # The plan may still be for the later departure: made again for the departure as set.
                    preview = preview_for(self.hass, charger_entry_id)
                    if preview is not None:
                        self.hass.async_create_task(preview.async_recalculate(), eager_start=False)
        if changed:
            self._save_released()
        kept_auto: dict[str, str] = {}
        for charger_entry_id, departure in self._target_auto_released.items():
            reason = self._release_end(charger_entry_id, departure, now)
            if reason is None and self._target_acknowledged.get(charger_entry_id) == departure:
                # A person chose "Take what fits" for this departure: the plan's own release gives way to it.
                reason = "takes_what_fits"
            if reason is None:
                kept_auto[charger_entry_id] = departure
            else:
                self._log_target(charger_entry_id, "release_ended", reason=reason, until=departure, automatic=True)
        self._target_auto_released = kept_auto

    def _later_end(self, charger_entry_id: str, moved: datetime, to: datetime, now: datetime) -> str | None:
        """Why a "Later departure" has ended, else `None`: the later departure passed, the car was unplugged, or the
        plan is for neither the departure moved (not yet made again) nor the later one (another departure was set)."""
        charger_controller = controller_for(self.hass, charger_entry_id)
        if charger_controller is not None and charger_controller.adapter.vehicle_connected() is False:
            return RELEASE_END_UNPLUGGED
        if to <= now:
            return RELEASE_END_DEPARTURE_PASSED
        plan = None if charger_controller is None else getattr(charger_controller, "plan", None)
        departure = None if plan is None or not plan.departure else _aware_instant(plan.departure)
        if departure is None or departure not in (moved, to):
            return RELEASE_END_DEPARTURE_CHANGED
        return None

    def _dropped_by_a_start(self, charger_entry_id: str, departure: str, now: datetime) -> bool:
        """Whether a person's set-aside until `departure` (still ahead, the car still plugged in) lost its plan to a
        person's Start (no plan, and the charge a person's, `_persons_start`): kept then, until the unplug."""
        if _unplug_release_since(departure) is not None:
            return False
        charger_controller = controller_for(self.hass, charger_entry_id)
        if charger_controller is None or getattr(charger_controller, "plan", None) is not None:
            return False
        if not self._persons_start(charger_entry_id, charger_controller):
            return False
        if charger_controller.adapter.vehicle_connected() is False:
            return False
        moment = _aware_instant(departure)
        return moment is not None and moment > now

    def _persons_start(self, charger_entry_id: str, charger_controller: Any) -> bool:
        """Whether the charge is a person's Start: charging as one (`charge_origin` `manual`), held back by load
        balancing as one (for room, or paused by the fuse: `paused_charge_origin`), or stored as one (the manual pause
        with action `start`, as `charge_still_wanted` reads it)."""
        if getattr(charger_controller, "charge_origin", None) == "manual":
            return True
        if getattr(charger_controller, "paused_charge_origin", None) == "manual":
            return True
        store = domain_data(self.hass).auto_store
        settings = None if store is None else store.settings(charger_entry_id)
        if settings is None:
            return False
        pause = settings.pause
        return bool(pause.admitted and pause.manual and pause.action == MANUAL_START)

    def async_release_import_target(
        self, charger_entry_id: str, *, for_departure: int | None = None, source: str | None = None
    ) -> str | None:
        """Set the import target aside for this charger's charge (a person's choice, from the notification, the card or
        the app): until its plan's departure where one is ahead, else (a person's Start, a plan without a departure)
        until the car is unplugged. With no target, the power level the hold keeps in its hours is set aside the same
        way (a release that exceeds it is asked with the count, by the card). The error's code, else `None`:
        `spotnav_no_import_target` (the site has neither set),
        `spotnav_stale_departure` (a phone's button told for a departure, `for_departure` in epoch seconds, that is not
        the plan's any more). `source` (`phone`, `card`, `app`) is only kept in the change log, with any refusal."""
        if self._hold_set_kw() is None:
            self._log_target(charger_entry_id, "release_refused", source=source, error=ERROR_NO_IMPORT_TARGET)
            return ERROR_NO_IMPORT_TARGET
        plan = getattr(controller_for(self.hass, charger_entry_id), "plan", None)
        departure = None if plan is None or not plan.departure else dt_util.parse_datetime(plan.departure)
        if departure is not None and departure <= dt_util.utcnow():
            departure = None
        if departure is None:
            if for_departure is not None:
                _LOGGER.info(
                    "SpotNav site %s: a release of the import target for charger %s was for a departure its plan no "
                    "longer has; nothing is set aside",
                    self.entry_id,
                    charger_entry_id,
                )
                self._log_target(charger_entry_id, "release_refused", source=source, error=ERROR_STALE_DEPARTURE)
                return ERROR_STALE_DEPARTURE
            return self._release(charger_entry_id, unplug_release_value(dt_util.utcnow()), source)
        assert plan is not None
        if for_departure is not None and for_departure != int(departure.timestamp()):
            _LOGGER.info(
                "SpotNav site %s: a Release the import target for this charge for charger %s was for another departure than its plan's %s; "
                "nothing is set aside",
                self.entry_id,
                charger_entry_id,
                plan.departure,
            )
            self._log_target(charger_entry_id, "release_refused", source=source, error=ERROR_STALE_DEPARTURE)
            return ERROR_STALE_DEPARTURE
        _LOGGER.info(
            "SpotNav site %s: the import target is set aside for charger %s until %s, as a person asked",
            self.entry_id,
            charger_entry_id,
            plan.departure,
        )
        return self._release(charger_entry_id, plan.departure, source)

    def _release(self, charger_entry_id: str, until: str, source: str | None = None) -> str | None:
        """Keep the target aside for this charger `until` a departure (ISO) or the unplug (`unplug_release_value`)."""
        self._target_released[charger_entry_id] = until
        self._target_risk.pop(charger_entry_id, None)
        self._tell_target_risk()
        self._target_paused_hour.pop(charger_entry_id, None)
        self._save_released()
        self._log_target(charger_entry_id, "release", self._target_budget, source=source, until=until)
        self._recompute()
        return None

    def _latch_target_pause(self, charger_entry_id: str) -> None:
        """The target's pause of this charger was sent: it stays paused to the end of this hour."""
        budget = self._target_budget
        if budget is None or self._target_paused_hour.get(charger_entry_id) == budget.hour_start:
            return
        self._target_paused_hour[charger_entry_id] = budget.hour_start
        self._target_pause_pending.pop(charger_entry_id, None)
        self._note_target(charger_entry_id, "paused", budget, reason=self._target_pause_reason(charger_entry_id, budget))

    def _latch_target_pauses(self, budget: HourBudget) -> None:
        """A pause the target decided this hour that the charger has taken (paused by load balancing) holds to the
        hour's end: at most one pause per charger per hour, and no resume until the next."""
        pending = self._target_pause_pending
        self._target_pause_pending = {}
        for charger_entry_id, hour in pending.items():
            if hour != budget.hour_start:
                continue
            charger_controller = controller_for(self.hass, charger_entry_id)
            if bool(getattr(charger_controller, "paused_by_balancing", False)):
                if self._target_paused_hour.get(charger_entry_id) != hour:
                    self._target_paused_hour[charger_entry_id] = hour
                    self._note_target(
                        charger_entry_id, "paused", budget, reason=self._target_pause_reason(charger_entry_id, budget)
                    )

    def _target_pause_reason(self, charger_entry_id: str, budget: HourBudget | None) -> str | None:
        """Why the target paused this charger this hour, where a rule beyond the share decided (`slow_charger`)."""
        found = self._target_pause_reasons.get(charger_entry_id)
        if found is None or budget is None or found[0] != budget.hour_start:
            return None
        return found[1]
