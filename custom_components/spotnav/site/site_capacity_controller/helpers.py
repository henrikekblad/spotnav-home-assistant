"""The site controller's functions outside the class: the instants a set-aside is kept with, a charger's write lock and
the overload that must lower, the regulated setpoint, the shutdown in progress, whether a paused charge is still
wanted and may be resumed, the hand-back of a charge held back, and the transition logs."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ...const import DEFAULT_MIN_CURRENT_A
from ...planning.auto_settings import MANUAL_START, MANUAL_STOP
from ...runtime import controller_for, domain_data
from ...util import amps_at_floor
from ..measurement_source import PhaseMeasurementSource
from ..regulator import is_import_overload, RegulatorDecision
from ..site_capacity import SiteCapacityResult
from ..site_membership import SiteMembershipConflict
from .const import (
    REASON_MAGNITUDE_LOWERING, RELEASED_UNTIL_UNPLUG, RELEASED_UNTIL_UNPLUG_LATEST_HOUR, RELEASED_UNTIL_UNPLUG_LEAST,
    SHUTDOWNS_KEY,
)

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


def _log_replan_failure(site_entry_id: str, charger_entry_id: str, task: asyncio.Task[Any]) -> None:
    """A plan made again in the background (`_replan`) that failed: logged, not lost with the task."""
    if task.cancelled():
        return
    error = task.exception()
    if error is not None:
        _LOGGER.warning(
            "SpotNav site %s: the plan of charger %s could not be made again", site_entry_id, charger_entry_id,
            exc_info=(type(error), error, error.__traceback__),
        )

def _aware_instant(value: str) -> datetime | None:
    """An instant kept as text, with its offset; one without (a store edited by hand) is taken as UTC, and one that
    cannot be read is `None`: never a naive datetime to compare with an aware one."""
    try:
        moment = dt_util.parse_datetime(value)
    except ValueError:
        return None
    if moment is None:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=dt_util.UTC)

def _plan_departure(plan: Any) -> datetime | None:
    """A plan's departure as an aware instant, else `None`: no plan, no departure, one that cannot be read, or one
    without its offset (plans write theirs with it; anything else is refused rather than guessed)."""
    value = None if plan is None else getattr(plan, "departure", None)
    if not value or not isinstance(value, str):
        return None
    try:
        moment = dt_util.parse_datetime(value)
    except ValueError:
        return None
    return moment if moment is not None and moment.tzinfo is not None else None


def _unplug_release_since(value: str) -> datetime | None:
    """When an until-unplug set-aside (`RELEASED_UNTIL_UNPLUG/<instant>`) was given, else `None`."""
    head, _, since = value.partition("/")
    return _aware_instant(since) if head == RELEASED_UNTIL_UNPLUG and since else None

def unplug_release_value(now: datetime) -> str:
    """The value an until-unplug set-aside given at `now` is kept as."""
    return f"{RELEASED_UNTIL_UNPLUG}/{now.isoformat()}"

def unplug_release_latest(since: datetime) -> datetime:
    """The first local noon at least `RELEASED_UNTIL_UNPLUG_LEAST` after `since`: an until-unplug set-aside ends
    there at the latest, so a release given late in the morning still lasts to the next day's noon."""
    earliest = since + RELEASED_UNTIL_UNPLUG_LEAST
    local = dt_util.as_local(earliest)
    noon = local.replace(hour=RELEASED_UNTIL_UNPLUG_LATEST_HOUR, minute=0, second=0, microsecond=0)
    # Wall-clock arithmetic on the local zone: the next day's noon also across a DST change.
    return noon if noon >= earliest else noon + timedelta(days=1)

def _current_write_lock(charger_controller: Any) -> tuple[float, float, float | None]:
    """A charger's current writes as the import target counts them (`TargetMember`): the seconds until its current
    may be written again, the least time between two writes, and what it is set to (`None` when unknown). `(0, 0,
    None)` for a charger whose current SpotNav does not write. Never raises."""
    try:
        adapter = getattr(charger_controller, "adapter", None)
        current = getattr(adapter, "current", None)
        if (
            current is None
            or not getattr(current, "can_set", False)
            or not getattr(adapter, "current_enabled", False)
            or not current.policy.regulator_writes
        ):
            return 0.0, 0.0, None
        wait_s = float(current.wait_s())
        interval_s = float(current.policy.min_interval_s)
        setpoint = current.setpoint_a()
        if setpoint is None:
            setpoint = getattr(charger_controller, "requested_current_a", None)
        set_a = float(setpoint) if isinstance(setpoint, (int, float)) and not isinstance(setpoint, bool) else None
        return (
            wait_s if math.isfinite(wait_s) and wait_s > 0 else 0.0,
            interval_s if math.isfinite(interval_s) and interval_s > 0 else 0.0,
            set_a,
        )
    except Exception:  # noqa: BLE001 - a charger that cannot say counts as one written at once, as before
        _LOGGER.debug("A charger's current write lock could not be read", exc_info=True)
        return 0.0, 0.0, None

def _must_lower(decision: RegulatorDecision) -> bool:
    """Whether `decision` lowers a charger for an overload: an import overload (`is_import_overload`), or one by |I|
    where the direction is not known (`REASON_MAGNITUDE_LOWERING`). Neither is held by anything that is not about
    safety; both are re-checked on the fresh reading before they are written."""
    return is_import_overload(decision) or decision.reason == REASON_MAGNITUDE_LOWERING

def _shutdowns(hass: HomeAssistant) -> dict[str, asyncio.Task[None]]:
    return hass.data.setdefault(SHUTDOWNS_KEY, {})

async def async_wait_for_shutdown(hass: HomeAssistant, entry_id: str, timeout: float) -> bool:
    """Wait (at most `timeout` seconds) for a shutdown of the site still in progress (an earlier copy's hand-back);
    `True` once none runs."""
    task = _shutdowns(hass).get(entry_id)
    if task is None or task.done():
        return True
    _LOGGER.info("SpotNav site %s: waiting for the copy before to finish handing back", entry_id)
    done, _pending = await asyncio.wait({task}, timeout=timeout)
    return bool(done)

def regulated_setpoint(current_a: float, floor_a: float) -> int | float:
    """The damped current as the regulator writes it. An AC charger's (floor 6 A): rounded to the nearest ampere, as
    ever. A charger whose floor is below 6 A (a DC charger, `execution/chargers/sigenergy.py`): rounded down, never
    above the damped current (a yield step from a fractional floor, 3.77 + 2 = 5.77 A at 230 V, would otherwise be
    written as 6 A, past the stepper's licence), and its floor as it is, never rounded down to a whole ampere into a
    pause."""
    if floor_a < DEFAULT_MIN_CURRENT_A:
        return amps_at_floor(current_a + 1e-9, floor_a)
    return amps_at_floor(current_a, floor_a, rounding=round)

def _phase_count(site: Any) -> int | None:
    """A site controller's phase count (`SiteCapacityController.site_phases`), `None` for a stand-in without one."""
    phases = getattr(site, "site_phases", None)
    return len(phases) if isinstance(phases, tuple) and phases else None

def _home_zone(hass: Any) -> str:
    """Home Assistant's own time zone, `UTC` when it names none."""
    zone = getattr(getattr(hass, "config", None), "time_zone", None)
    return zone if isinstance(zone, str) and zone else "UTC"

def charge_still_wanted(hass: HomeAssistant, charger_entry_id: str, charger_controller: Any) -> bool:
    """Whether a charge balancing paused is still wanted (`SiteCapacityController._charge_still_wanted`); when it is
    not, the mark is dropped (`forget_balancing_pause`)."""
    store = domain_data(hass).auto_store
    settings = None if store is None else store.settings(charger_entry_id)
    if settings is None or not settings.pause.admitted:
        return True
    pause = settings.pause
    persons_stop = pause.manual and pause.action == MANUAL_STOP
    persons_charge = getattr(charger_controller, "paused_charge_origin", None) == "manual" or (
        pause.manual and pause.action == MANUAL_START
    )
    if persons_charge and not persons_stop:
        return True
    charger_controller.forget_balancing_pause()
    return False

def _held_still_on(result: SiteCapacityResult, phases: Sequence[str]) -> bool:
    """Whether a phase among `phases` counts as fresh only because its voltage or another reading moves while its
    active power sits still (`phase_signed_active_power_held_still`): never a reason to start or raise a charger."""
    held = result.phase_signed_active_power_held_still
    return any(held.get(phase) is not None for phase in phases)  # type: ignore[call-overload]

def _plugged_in_for_resume(adapter: Any) -> bool:
    """Whether a charge load balancing paused (for the fuse or the import target) may be resumed as far as the plug
    goes: a charger that can say whether a car is plugged in must say one is; one that cannot (a plain switch, an
    OCPP charger whose connector status is not found, a status sensor on a platform with no mapping:
    `reports_connection` false) is resumed while the charge is still wanted, or a pause would hold it off for good."""
    connected = adapter.vehicle_connected()
    if connected is not None:
        return connected is True
    return not getattr(adapter, "reports_connection", True)

async def async_release_held_charges(hass: HomeAssistant, charger_entry_ids: Sequence[str]) -> None:
    """Load balancing governs these chargers no more (turned off, a charger taken off its site, the site removed or
    disabled), so no
    regulator will resume a charge it holds back: one still wanted is given back as the regulator's resume gives it
    back (`async_battery_probe_start`, at the current on record, with no site left to cap it), one no longer wanted is
    forgotten. Not at another unload: a reload's controller and the next start of Home Assistant resume it
    themselves."""
    for charger_entry_id in charger_entry_ids:
        charger_controller = controller_for(hass, charger_entry_id)
        if charger_controller is None or not charger_controller.paused_by_balancing:
            continue
        if not charge_still_wanted(hass, charger_entry_id, charger_controller):
            continue
        requested = charger_controller.requested_current_a
        if (
            requested is None
            or charger_controller.held_by_charger
            or charger_controller.adapter.vehicle_connected() is False
            or charger_controller.car_ended_holds_charge
        ):
            continue
        try:
            started = await charger_controller.async_battery_probe_start(requested)
        except Exception:  # noqa: BLE001 - the others are still given back
            _LOGGER.warning(
                "SpotNav charger %s: the charge load balancing held back could not be given back", charger_entry_id,
                exc_info=True,
            )
            continue
        if started:
            _LOGGER.info(
                "SpotNav charger %s: load balancing governs it no more; the charge it held back goes on", charger_entry_id
            )

def _source_entity_ids(source: PhaseMeasurementSource) -> set[str]:
    """Every entity a `PhaseMeasurementSource` reads from."""
    if source.kind in ("attributes", "power"):
        return {source.entity_id} if source.entity_id else set()
    return set((source.entity_ids or {}).values())

def _log_transitions(
    entry_id: str, previous: SiteCapacityResult, current: SiteCapacityResult
) -> None:
    """Debug-log state and allocation transitions, only on change and without entity ids or raw
    measurements.
    """
    if previous.state != current.state:
        _LOGGER.debug(
            "SpotNav site %s: state changed %s -> %s (%s)",
            entry_id,
            previous.state,
            current.state,
            current.reason,
        )
    previous_by_id = {a.charger_entry_id: a for a in previous.allocations}
    for allocation in current.allocations:
        prior = previous_by_id.get(allocation.charger_entry_id)
        if prior is None or prior.state != allocation.state:
            _LOGGER.debug(
                "SpotNav site %s charger %s: allocation state changed to %s (%s), proposed=%sA",
                entry_id,
                allocation.charger_entry_id,
                allocation.state,
                allocation.reason,
                allocation.proposed_current_a,
            )

def _log_membership_conflicts(
    entry_id: str,
    previous: list[SiteMembershipConflict],
    current: list[SiteMembershipConflict],
) -> None:
    """Warn once when a duplicate-membership conflict appears or changes; the apply step refuses
    while any conflict exists.
    """
    if previous == current:
        return
    if not current:
        _LOGGER.info("SpotNav site %s: duplicate-membership conflict cleared", entry_id)
        return
    for conflict in current:
        _LOGGER.warning(
            "SpotNav site %s: charger %s is also claimed by site %s -- observation continues, "
            "but this must be resolved before active control can ever be enabled",
            entry_id,
            conflict.charger_entry_id,
            conflict.conflicting_site_entry_id,
        )

def _log_regulator_decisions(
    entry_id: str,
    previous: dict[str, RegulatorDecision],
    current: dict[str, RegulatorDecision],
) -> None:
    """Debug-log a regulator decision only when its proposed current or reason changed.

    Carries the basis numbers (signed power, measured current and their ages) so a decision can be
    compared with Recorder history later. A second line lists every phase's basis, not only the
    limiting one, since a multi-phase proposal depends on all of them.
    """
    for charger_entry_id, decision in current.items():
        prior = previous.get(charger_entry_id)
        if (
            prior is not None
            and prior.reason == decision.reason
            and prior.proposed_current_a == decision.proposed_current_a
        ):
            continue
        limiting_basis = decision.basis.get(decision.limiting_phase) if decision.limiting_phase else None
        _LOGGER.debug(
            "SpotNav site %s regulator: charger %s proposed=%sA (%s) limiting_phase=%s "
            "signed_active_power_w=%s (age=%ss) measured_current_a=%s (age=%ss)",
            entry_id,
            charger_entry_id,
            decision.proposed_current_a,
            decision.reason,
            decision.limiting_phase,
            limiting_basis.signed_active_power_w if limiting_basis else None,
            limiting_basis.signed_active_power_age_s if limiting_basis else None,
            limiting_basis.measured_current_a if limiting_basis else None,
            limiting_basis.measured_current_age_s if limiting_basis else None,
        )
        # Per-phase basis line for every phase the charger uses, in sorted order so the log stays
        # comparable.
        phases_logged = " ".join(
            (
                f"{phase}=[signed_active_power_w={entry.signed_active_power_w}"
                f" age={entry.signed_active_power_age_s}"
                f" measured_current_a={entry.measured_current_a}"
                f" age={entry.measured_current_age_s}"
                f" requested_current_a={entry.requested_current_a}"
                f" direction={entry.direction}"
                f" confirmed_direction={entry.confirmed_direction}]"
            )
            for phase, entry in sorted(decision.basis.items())
        )
        _LOGGER.debug(
            "SpotNav site %s regulator: charger %s per-phase basis (all phases): %s",
            entry_id,
            charger_entry_id,
            phases_logged,
        )
