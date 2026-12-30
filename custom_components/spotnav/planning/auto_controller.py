"""Auto preview controller: one per charger entry.

Reads saved settings, subscribes to the shared price stream for the selected area,
calculates a proposal with the pure planner and publishes an immutable snapshot. Applying a
proposal is delegated to the injected `AutoExecutor`; without one this only calculates.

* A proposal carries a price identity (dates, index revision, fetch time), so a stale
  snapshot is never presented as freshly recalculated.
* Live facts such as a vehicle's state of charge come through an injected reader at
  calculation time, never from the settings store.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Coroutine
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Final, Literal

from homeassistant.core import callback, HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util import dt as dt_util

from .. import time_zones
from . import history_wait, price_wait, vehicle_update_wait
from ..execution import hybrid_execution
from ..execution.auto_execution import (
    ACTION_RESUME,
    ACTION_STOP,
    application_for,
    AutoControlCommitted,
    AutoControlError,
    AutoControlRefused,
    AutoExecutor,
    ControlDecision,
    EXECUTION_ACTION_UNAVAILABLE,
    EXECUTION_NOT_APPLIED,
    EXECUTION_RECONCILE_FAILED,
)
from ..execution.charge_progress import (
    REASON_POWER_BELOW_THRESHOLD_PENDING,
    REASON_SUSPENDED_EV_ZERO_CURRENT_PENDING,
    STATE_VEHICLE_NOT_REQUESTING_CURRENT,
)
from ..execution.solar_execution import site_controller_for_charger, site_supports_solar
from ..pricing.market_observation import MarketObservation
from ..pricing.price_refresh import PriceRefreshManager
from ..pricing.price_source import entry_source_for, PriceSource, SIGNAL_PRICE_SOURCES, with_source
from ..pricing.relay_contract import AreaEntry
from ..runtime import charger_data, domain_data, holiday_dates
from ..execution.controller import CONNECTION_PLUGGED_IN, CONNECTION_UNPLUGGED
from ..sessions.model import STARTED_OTHER
from ..sessions.recorder import RESET_TOLERANCE_KWH
from ..vehicles.soc_estimate import (
    battery_room_kwh,
    CHARGE_EFFICIENCY,
    read_energy_register_kwh,
    REGISTER_TOLERANCE_KWH,
    SocReader,
)
from ..const import GUEST_VEHICLE_ID
from ..vehicles.guest import is_guest
from ..vehicles.vehicle_discovery import resolve_target_vehicle
from ..vehicles.vehicle_limit_raise import ceiling_for
from ..vehicles.vehicle_properties import resolved_vehicle_id, stored_properties
from ..execution.min_soc_floor import effective_floor, known_soc
from ..execution import catch_up as catch_up_rules
from ..execution.catch_up import CatchUp
from ..execution.target_stop import car_ended_full_percent, SOC_FRESH_MAX_AGE_S, target_stop_time
from .auto_settings import (
    AutoSettings,
    AutoSettingsError,
    AutoSettingsStore,
    DEFAULT_CONSUMPTION_KWH_PER_10KM,
    DRIVER_MANUAL_KWH,
    DRIVER_TARGET_SOC,
    GridTariff,
    EnergyBaseline,
    PAUSE_UNTIL_RESUMED,
    PauseChoice,
    StoredProposal,
    STRATEGY_HYBRID,
    STRATEGY_SOLAR,
)
from .calendar_departure import calendar_departure, CalendarDeparture
from .calendar_reader import CalendarReader
from .grid_voltage import voltage_between_phases_v
from .learned_energy import (
    EnergySampler,
    LearnedEnergy,
    LearnedEnergyStore,
    NOTHING_LEARNED,
    learned_capacity_kwh,
    SocSeen,
    target_need,
)
from .learned_power import (
    LearnedPower,
    LearnedPowerStore,
    PowerSample,
    PowerSampler,
    subject_for,
    TAPER_PERCENT,
    Wiring,
)
from .car_limit import CarLimitWatch, LimitFacts
from .plan_watch import (
    DECISION_END_REPLAN,
    HELD_IMPORT_TARGET,
    next_check_at,
    PlanWatch,
    REPLAN_EVERY_S,
    START_GRACE_S,
    WindowFacts,
)
from .no_draw_wake import no_draw_occasion
from .phases import effective_phases
from .car_demand import CarCeiling, plan_under_ceiling, shadow_facts
from .planner import (
    calculate_plan,
    capped_power_kw,
    ending_at_need,
    FiscalChoice,
    local_instant,
    MAX_DEPARTURE_DAYS_AHEAD,
    plan_unpriced,
    PlannerInputError,
    PlanRequest,
    PlanResult,
    power_kw,
    price_gap,
    resolve_departure,
)


_LOGGER = logging.getLogger(__name__)

#: Stands in for a request's `now` when telling whether a preview failure repeats: the clock moves every call.
_FAILURE_CLOCK: Final = datetime(2000, 1, 1, tzinfo=timezone.utc)


def _calendar_used(found: CalendarDeparture, applied: str | None) -> dict[str, Any]:
    """`calendar_status`'s fields for a departure the calendar makes the plan's."""
    event = found.event
    target = found.target
    return {
        "state": "used",
        "departure": found.instant.astimezone(timezone.utc).isoformat(),
        "summary": None if event is None else (event.summary or None),
        "all_day": bool(event is not None and event.all_day),
        # What the plan used, else what the text says: a bare number not used (out of its unit's bounds) is neither.
        "target_percent": None if target is None else target.level() if applied == "percent" else target.percent,
        "target_kwh": None if target is None else target.amount() if applied == "kwh" else target.kwh,
        "target_used": applied,
    }


#: What a target is planned from while the car's level cannot be read (`AutoPlannerController._soc_basis`): the
#: estimate from the last reading and the energy delivered since, the last reading held, or a full charge.
SOC_BASIS_ESTIMATE: Final = "estimate"
SOC_BASIS_LAST_KNOWN: Final = "last_known"
SOC_BASIS_FULL_CHARGE: Final = "full_charge"
#: The last reading is planned from only while it is younger than this: a car read longer ago may have been driven
#: since, so a full charge is planned instead.
LAST_KNOWN_MAX_AGE: Final = timedelta(hours=24)

#: A guest car with no departure is charged within this long of the calculation (`vehicles/guest.py`).
GUEST_WITHIN: Final = timedelta(hours=12)

#: The car's plan under the demand ceiling (shadow, `_plan_demand_shadow`) is made again at most this often while the
#: plan in force keeps its periods (its ceiling moves with the house forecast's in-day updates)...
DEMAND_SHADOW_MIN_AGE: Final = timedelta(minutes=10)
#: ...and kept at most this long while neither the plan in force nor its ceiling moved.
DEMAND_SHADOW_MAX_AGE: Final = timedelta(hours=1)

#: Owner id prefix for the refresh-manager subscription; never stored.
OWNER_PREFIX: Final = "auto:"

#: A plug-in or unplug is planned for once its status has settled this long (a connector passes
#: through a few values on the way).
CONNECTION_DEBOUNCE_S: Final = 5.0

#: What `note_connection` is told when a charger that cannot report a plug-in begins a new charge.
CHARGE_BEGUN: Final = "charge_begun"

#: A register that falls to this or below starts again from zero (one that counts per plug-in): what it
#: shows is what it counted since. The session recorder reads registers the same way.
SESSION_REGISTER_ZERO_KWH: Final = RESET_TOLERANCE_KWH

#: A reading below the last one counts as a register that started again only once it has held for this
#: many readings over this long: a lifetime register reads 0 for a moment while its charger reboots.
DROP_HOLD_READINGS: Final = 2
DROP_HOLD_S: Final = 120.0

#: This soon after a plug-in, a register that falls to about zero is one that counts per plug-in, and
#: counts again from zero at once.
PLUG_IN_RESTART_S: Final = 900.0

#: Slack on top of what the charger can deliver between two readings: a reading that climbs further is
#: not believed (one false high reading must not end a plan).
JUMP_MARGIN_KWH: Final = 0.5

#: A met need opens again only when the count falls this far below the request (a count wavering at the
#: request is still met), and only once that lower count has held this long.
REOPEN_BELOW_KWH: Final = 0.3

#: The believed count is written at most this often between calculations.
COUNT_SAVE_S: Final = 60.0
REOPEN_HOLD_S: Final = 120.0
#: How long a register that has been read may go unread before the status says the need is counted
#: without it: a restart, or a charger that has not sent its first meter value yet, is not a meter
#: that cannot be read.
UNREAD_NOTICE_GRACE_S: Final = 30 * 60.0
#: The bases a register that reads again is planned on at once (`_on_energy_reading`).
_UNREAD_BASES: Final = ("kept", "kept_recent", "sessions", "requested")

#: The current a rise is judged against at the least: 63 A on three phases (about 43 kW).
CEILING_A: Final = 63

#: A charge whose car is about to be judged as no longer drawing (`charge_progress`): not a car falling behind.
_ENDING_REASONS: Final = (REASON_SUSPENDED_EV_ZERO_CURRENT_PENDING, REASON_POWER_BELOW_THRESHOLD_PENDING)
#: The plan's own decision when the car was seen to take clearly less than it is given (`planning/car_limit.py`).
DECISION_CAR_LIMIT: Final = "car_limit"
#: A car limit plans again when the plan counts on more than this share above it.
_CAR_LIMIT_REPLAN_SHARE: Final = 0.95
#: A car limit is measured only at a plan current at least this far above the charger's least current: near it a
#: car's own draw (a 6 A pilot taken as about 5.3 A) is no limit of the car's.
_CAR_LIMIT_MIN_MARGIN_A: Final = 2.0


@dataclass(frozen=True, slots=True)
class RegisterStep:
    """One reading taken into a baseline: the energy delivered in its epoch, the baseline after it, and
    whether the reading was believed (one that was not leaves the count where it was)."""

    delivered_kwh: float
    baseline: EnergyBaseline
    accepted: bool


def advance_register(
    baseline: EnergyBaseline,
    reading: float,
    now: datetime,
    *,
    max_kw: float,
    plugged_in_at: datetime | None,
    charged_s: float,
    changed_at: datetime | None = None,
) -> RegisterStep:
    """Take one register reading into a baseline's epoch.

    The count only ever moves by what the charger can have delivered while it was charging: `charged_s`
    is the charger's charge clock now (`ChargingController.charging_seconds`), and the baseline keeps the
    clock at its last believed reading (`charge_mark_s`), so a rise is believed when it is no more than
    `max_kw` times the charging time since, plus `JUMP_MARGIN_KWH`. An idle register earns no allowance.

    * A rise beyond that is rejected and remembered. It is believed only when a later, different reading
      (`changed_at` after the rejected one's) holds at or above it and is itself deliverable from it: a
      faster charger, or a meter that caught up. A single false reading never is, however often it is
      read again.
    * A reading that falls back to the one before the last (a rise that did not hold) is the last
      reading proving false: the count goes back to it.
    * Any other drop is a register that started again: at once when it fell to about zero soon after a
      plug-in (one that counts per plug-in), otherwise once the drop has held for `DROP_HOLD_READINGS`
      readings over `DROP_HOLD_S` (until then it is a glitch, such as a lifetime register reading 0 while
      its charger reboots, and nothing moves). What was counted before is carried; the register counts
      from zero when what it shows is deliverable since the last believed reading (so the energy
      delivered while the drop held is counted too), else from its new reading (a meter replaced).
    """
    reference = baseline.register_kwh if baseline.register_kwh is not None else reading
    last = baseline.last_register_kwh if baseline.last_register_kwh is not None else reference
    carried = baseline.carried_kwh
    held = carried + max(0.0, last - reference)
    no_drop = {"pending_drop_kwh": None, "pending_drop_at": None, "pending_drop_count": 0}
    calm = {**no_drop, "rejected_kwh": None, "rejected_at": None, "rejected_mark_s": None}

    def deliverable(rise: float, mark: float | None) -> bool:
        if mark is not None and mark > charged_s:
            # The clock started again (Home Assistant restarted): while it was down charging cannot be
            # ruled out, so the time since the last believed reading counts as well.
            since = baseline.last_register_at
            wall = 0.0 if since is None else max(0.0, (now - since).total_seconds())
            charging = max(charged_s, wall)
        else:
            charging = charged_s if mark is None else charged_s - mark
        return rise <= max_kw * charging / 3600.0 + JUMP_MARGIN_KWH

    def believe(new_reference: float, new_carried: float, previous: float | None) -> RegisterStep:
        updated = replace(
            baseline,
            register_kwh=new_reference,
            carried_kwh=round(new_carried, 6),
            previous_register_kwh=previous,
            last_register_kwh=reading,
            last_register_at=now,
            charge_mark_s=charged_s,
            **calm,
        )
        return RegisterStep(new_carried + max(0.0, reading - new_reference), updated, True)

    if reading >= last - REGISTER_TOLERANCE_KWH:
        if reading <= last:
            # Back at (or just below) the last reading: whatever drop was pending did not hold.
            return RegisterStep(
                carried + max(0.0, reading - reference), replace(baseline, register_kwh=reference, **no_drop), True
            )
        if deliverable(reading - last, baseline.charge_mark_s):
            return believe(reference, carried, last)
        rejected = baseline.rejected_kwh
        later = changed_at is None or baseline.rejected_at is None or changed_at > baseline.rejected_at
        if (
            rejected is not None
            and later
            and reading >= rejected - REGISTER_TOLERANCE_KWH
            and deliverable(reading - rejected, baseline.rejected_mark_s)
        ):
            return believe(reference, carried, last)
        if rejected is not None and not later:
            return RegisterStep(held, replace(baseline, **no_drop), False)  # the same rejected reading, again
        return RegisterStep(
            held,
            replace(
                baseline, rejected_kwh=reading, rejected_at=changed_at or now, rejected_mark_s=charged_s, **no_drop
            ),
            False,
        )
    to_zero = reading <= SESSION_REGISTER_ZERO_KWH
    previous = baseline.previous_register_kwh
    if not to_zero and previous is not None and reading >= previous - REGISTER_TOLERANCE_KWH:
        # Back to where it was before the last rise: that rise was false.
        return believe(reference, carried, baseline.previous_register_kwh)
    near_plug_in = (
        plugged_in_at is not None and 0.0 <= (now - plugged_in_at).total_seconds() <= PLUG_IN_RESTART_S
    )
    if not (near_plug_in and to_zero):
        # A reading that did not continue the drop has cleared it, so a pending drop is this same drop,
        # however far apart its readings come.
        pending_at = baseline.pending_drop_at
        first = pending_at or now
        count = baseline.pending_drop_count + 1 if pending_at is not None else 1
        if count < DROP_HOLD_READINGS or (now - first).total_seconds() < DROP_HOLD_S:
            pending = replace(baseline, pending_drop_kwh=reading, pending_drop_at=first, pending_drop_count=count)
            return RegisterStep(held, pending, False)
    from_zero = to_zero or deliverable(reading, baseline.charge_mark_s)
    return believe(0.0 if from_zero else reading, held, None)


def expected_soc_percent(resolution: _EnergyResolution, planned_kwh: float) -> float | None:
    """The state of charge a target plan reaches with `planned_kwh` from the wall, or `None` for a need
    with no live reading and battery size behind it (a manual need)."""
    soc = resolution.soc_percent
    if soc is None:
        return None
    if resolution.kwh_per_percent is not None and resolution.kwh_per_percent > 0:
        # The car's learned wall kWh per percent (`learned_energy.py`).
        return min(100.0, soc + planned_kwh / resolution.kwh_per_percent)
    capacity = resolution.capacity_kwh
    if capacity is None or capacity <= 0:
        return None
    return min(100.0, soc + planned_kwh * CHARGE_EFFICIENCY / capacity * 100.0)


def follow_register(
    baseline: EnergyBaseline, entity_id: str | None, reading: float | None, now: datetime, *, charged_s: float
) -> EnergyBaseline:
    """A baseline whose readings come from `entity_id` from now on.

    Two registers count from different origins (a session counter at 5 kWh, a lifetime one at 6989 kWh, the energy
    integrated from a power sensor at its own total), so a count never runs across them: on another entity what was
    counted is carried, and the count starts again from the new register's first reading (`reading`, or, while it
    cannot be read, the first one it gives: `register_kwh` is `None` then, which `_manual_kwh_remaining` rebases).
    Whatever was pending or rejected was the old register's. A baseline that names no register (no register when
    it began) takes this one as it is.
    """
    if baseline.register_entity == entity_id:
        return baseline
    if baseline.register_entity is None:
        return replace(baseline, register_entity=entity_id)
    return replace(
        baseline,
        register_entity=entity_id,
        register_kwh=reading,
        carried_kwh=round(counted_kwh(baseline), 6),
        last_register_kwh=reading,
        last_register_at=None if reading is None else now,
        previous_register_kwh=None,
        pending_drop_kwh=None,
        pending_drop_at=None,
        pending_drop_count=0,
        rejected_kwh=None,
        rejected_at=None,
        rejected_mark_s=None,
        charge_mark_s=charged_s,
    )


def counted_kwh(baseline: EnergyBaseline) -> float:
    """The energy a baseline's epoch has counted so far, as its believed readings say."""
    reference = baseline.register_kwh
    last = baseline.last_register_kwh
    if reference is None or last is None:
        return baseline.carried_kwh
    return baseline.carried_kwh + max(0.0, last - reference)


AutoState = Literal[
    "incomplete_settings",
    "waiting_for_prices",
    #: The prices the plan needs are not published yet and everything still fits after they are.
    #: A normal state, not an issue.
    "waiting_for_publication",
    "price_data_stale",
    "proposal_ready",
    "proposal_unpriced",
    "nothing_to_charge",
    "planning_unavailable",
    "error",
]

AutoReason = Literal[
    "settings_missing",
    "area_unknown",
    "fiscal_value_missing",
    "target_capacity_unknown",
    #: A target needs the car's state of charge and no source provides or can estimate one.
    "target_soc_unknown",
    "no_prices_yet",
    "price_data_stale",
    "ready",
    "unpriced",
    #: `waiting_for_publication`: nothing to plan until the missing day's prices arrive.
    "publication_pending",
    #: `waiting_for_publication`: a dated departure, and the weekday history says the hours not yet
    #: published are clearly cheaper than anything published; nothing is planned until they are.
    "waiting_for_history",
    #: `proposal_ready`: only the energy that cannot wait is planned, in known prices.
    "buying_before_publication",
    #: `proposal_unpriced`: the prices never came and the latest safe start arrived; the
    #: remainder is charged at once at unknown prices. A notice, not an alarm.
    "charging_without_prices",
    "already_at_target",
    #: `nothing_to_charge`, `target_soc` only: the charge that just ended delivered, by measurement, at least
    #: what the car's last reading needed, and that reading is older than the charge; nothing is planned
    #: until the car reports its new level, it is unplugged, or a departure leaves only the time the need
    #: would take (`vehicle_update_wait`).
    "waiting_for_vehicle_update",
    #: `nothing_to_charge`, strategy `hybrid`: the forecast sun is credited with the whole remaining need,
    #: so nothing is bought from the grid (the hybrid line says how much the sun is expected to give).
    "solar_covers_need",
    "no_published_prices",
    "price_data_invalid",
    "insufficient_price_horizon",
    "deadline_too_short",
    "missing_fx_rate",
    "unexpected_failure",
    "shutdown",
    #: Strategy is `solar` and the site cannot run it (`solar_execution.site_supports_solar`); the
    #: price planner stands down without being asked for prices.
    "solar_execution_unavailable",
    #: Strategy is `solar` and the site can run it; the price planner stands down and a
    #: `SolarExecutionCoordinator` reports the state (`solar_execution.solar_execution_state`).
    "solar_running",
]


@dataclass(frozen=True, slots=True)
class LiveVehicleFacts:
    """What a vehicle reports right now, supplied at calculation time and never stored.

    `reported_capacity_kwh` is the battery size already resolved for the vehicle; the charger's
    remembered figure is used only when no vehicle resolves. `max_percent` is the vehicle's ceiling.
    """

    vehicle_id: str
    soc_percent: float | None = None
    reported_capacity_kwh: float | None = None
    max_percent: float | None = None
    #: Origin and confidence of `soc_percent`: age of the reading (of the fresh one an estimate was
    #: anchored on), and whether it was carried forward from delivered energy.
    soc_source: str | None = None
    soc_age_s: float | None = None
    soc_estimated: bool = False
    #: The car's minimum charge level (`vehicle_properties`), `None` when off.
    min_percent: float | None = None
    #: The car's level entity resolves but reads nothing now (an expired login, a cloud outage, a sleeping car):
    #: `soc_percent` is then an estimate, or `None`.
    soc_unreadable: bool = False
    #: The last real reading held for this car and when it was made (`SocReader.last_known`), for a plan made while
    #: the level cannot be read and no estimate can be made.
    last_known_percent: float | None = None
    last_known_at: datetime | None = None


def live_vehicle_facts(
    hass: HomeAssistant, soc_source: SocReader, stored_vehicle_id: str, allowed: tuple[str, ...] | None = None
) -> LiveVehicleFacts | None:
    """What the planner knows about the vehicle a target is for, right now.

    Resolved as the dashboard resolves it (`resolve_target_vehicle`), so planning and display agree. Nothing for a
    guest car: no level is read or awaited for it.
    """
    if stored_vehicle_id == GUEST_VEHICLE_ID:
        return None
    vehicle_id, _ = resolve_target_vehicle(hass, stored_vehicle_id or None, allowed)
    soc_source.ensure_watch(vehicle_id)
    reading = soc_source.read(vehicle_id)
    if reading is None or reading.soc_percent is None:
        # Planned without a level: the first one that arrives plans again (`SocReader.await_reading`).
        soc_source.await_reading(stored_vehicle_id or None)
    last_known = soc_source.last_known(vehicle_id)
    max_percent = soc_source.vehicle_max_percent(vehicle_id)
    return LiveVehicleFacts(
        vehicle_id=vehicle_id or "",
        soc_percent=None if reading is None else reading.soc_percent,
        reported_capacity_kwh=soc_source.capacity_kwh(vehicle_id),
        max_percent=max_percent,
        soc_source=None if reading is None else reading.source,
        soc_age_s=None if reading is None else reading.age_s,
        soc_estimated=bool(reading is not None and reading.estimated),
        min_percent=stored_properties(hass, vehicle_id).min_percent,
        soc_unreadable=soc_source.unreadable_entity(vehicle_id) is not None,
        last_known_percent=None if last_known is None else last_known[0],
        last_known_at=None if last_known is None else last_known[1],
    )


@dataclass(frozen=True, slots=True)
class _EnergyResolution:
    """`_energy_for`'s answer: the remaining need, and whether it reflects energy delivered so far.

    A target-SoC need is always trustworthy (live SoC falls as the car charges). A manual need is
    trustworthy only while delivered-energy tracking sees real progress; otherwise `kwh` is the
    stored request unreduced, which stops `hybrid` from crediting forecast sun it cannot verify.
    """

    kwh: float
    delivered_energy_trustworthy: bool
    #: How a manual need was counted: `register` (the energy register vouches for it), `kept` (the
    #: register cannot be read, the last remainder it vouched for is kept), `kept_recent` (the same, while
    #: a register that was read has been unread for less than `UNREAD_NOTICE_GRACE_S`), `rebased` (the
    #: count began without a reading and reads now: what was known before, counted on from now),
    #: `sessions` (no reading, counted from the charger's recorded sessions) or `requested` (nothing
    #: delivered is known); `None` for a target, whose live state of charge already says it. Only `kept`
    #: and `sessions` say the meter cannot be read (`status_compose`).
    basis: str | None = None
    #: The energy counted as delivered toward this need, when the basis knows it.
    delivered_kwh: float | None = None
    #: A manual need only: the wall energy the battery still has room for (to the car's own charge limit,
    #: else 100 %), when a level and a battery size are known; `room_limited` when the need was capped at
    #: it, and `uncapped_kwh` the need before that cap.
    room_kwh: float | None = None
    room_limited: bool = False
    #: `room_limited` with no room left, on a level read (no estimate) at most `SOC_FRESH_MAX_AGE_S` ago: when it
    #: was read. The car is full now, not only counted so.
    room_full_read_at: datetime | None = None
    uncapped_kwh: float | None = None
    #: A manual need under "Fill" (`AutoSettings.fill_to_limit`): `battery` when the need is the room,
    #: `unknown_room` when no room is known and the stored amount stands; `None` otherwise.
    fill: str | None = None
    #: A target only: the live state of charge and the battery size the need was worked out from, so a
    #: plan that cannot reach the target by the departure can say what it reaches instead.
    soc_percent: float | None = None
    capacity_kwh: float | None = None
    #: A target only: the car's learned wall kWh per percent the need was worked out with (`learned_energy.py`),
    #: `None` while nothing trusted is learned (the battery size and `CHARGE_EFFICIENCY` then).
    kwh_per_percent: float | None = None
    #: The battery size learned from charging (`learned_energy.learned_capacity_kwh`) when nobody states one and
    #: the need was worked out with it (a target, "Fill" or a need capped at the room); `None` otherwise.
    learned_capacity_kwh: float | None = None
    #: A target whose car's level cannot be read now: what the need was worked out from (`SOC_BASIS_*`), the level it
    #: started from (`None` for a full charge) and when that level was read (`None` for a full charge); `None` while
    #: the level reads.
    soc_basis: str | None = None
    soc_basis_percent: float | None = None
    soc_basis_read_at: datetime | None = None
    #: A target above `TAPER_PERCENT` on a known level: the part of the need above it (wall kWh), which the plan
    #: counts at `planner.TAPER_POWER_SHARE` of the power (`PlanRequest.taper_kwh`). `0.0` otherwise.
    taper_kwh: float = 0.0
    #: A target only: the car the need was worked out for (`live_vehicle_facts`), so the plan names that car and
    #: not one resolved again after the calculation's awaits.
    vehicle_id: str | None = None


def _departure_fields(settings: AutoSettings) -> tuple[Any, ...]:
    """What makes a charger's departure, as a person sets it (a write changing any is another departure set)."""
    return (
        settings.departure_enabled,
        settings.departure,
        settings.departure_date,
        settings.departure_weekdays,
        settings.departure_calendar,
        settings.departure_calendar_only,
    )


@dataclass(frozen=True, slots=True)
class AutoSnapshot:
    """The controller's whole state as one immutable value.

    Carries a proposal when there is a usable one, plus the compact facts a UI or diagnostics
    dump needs to explain it (no interval arrays).
    """

    state: AutoState
    reason: AutoReason
    settings_revision: int
    generation: int
    calculated_at: datetime | None
    area_id: str | None
    currency: str | None
    major_unit: str | None
    minor_unit: str | None
    timezone: str | None
    missing: tuple[str, ...]
    price_state: str | None
    price_identity: str | None
    today: str | None
    tomorrow: str | None
    proposal: PlanResult | None
    priced_slots: int
    unpriced_slots: int
    unpriced: bool
    applied: bool
    #: Whether `proposal` was calculated by this process; a restored summary never is.
    in_process: bool
    #: The calculation this snapshot came from (a newer attempt makes an older snapshot inert) and
    #: the charger's execution facts, kept separate from this proposal's own state.
    attempt: int
    execution: str
    applied_identity: str | None
    pending_identity: str | None
    last_error_code: str | None
    #: Identity of the application this proposal resolves to, or `None` when it is not executable.
    #: Stamped from the same `application_for` call the execution boundary uses.
    proposal_identity: str | None = None
    #: `waiting`, `buy_now` or `guarantee` when the plan needed unpublished prices (`price_wait.decide`),
    #: else `None`; `publication_at` is the expected publication instant (UTC, margin included) and
    #: `must_buy_kwh` the energy that could not wait.
    price_wait: str | None = None
    publication_at: datetime | None = None
    must_buy_kwh: float | None = None
    #: The last history weighing for a dated departure (`history_wait.evaluate`), whatever it decided; `None`
    #: when the departure is daily or the plan never needed unpublished hours.
    history: history_wait.HistoryDecision | None = None
    #: Which rule decided a plan that needed unpublished prices: `history` (`history_wait`) or `implicit`
    #: (the daily wait for the publication, `price_wait`); `None` when nothing was unpublished.
    wait_rule: str | None = None
    #: `manual_kwh` only: how the remaining need was counted (`_EnergyResolution.basis`), the need that
    #: remains and the energy already delivered toward it; `None` where not counted.
    energy_basis: str | None = None
    remaining_kwh: float | None = None
    delivered_kwh: float | None = None
    #: `manual_kwh` only: the wall energy the battery has room for, when known, and whether the need was
    #: capped at it (the car ends that charge itself when it is full).
    room_kwh: float | None = None
    room_limited: bool = False
    #: The room is none on a level read just now (`_EnergyResolution.room_full_read_at`).
    room_full_read_at: datetime | None = None
    #: `manual_kwh` under "Fill" only: `battery` (the need is the room) or `unknown_room` (the stored amount
    #: stands, since no room is known); `None` otherwise.
    fill: str | None = None
    #: The battery size learned from charging the need was worked out with, since nobody states one
    #: (`_EnergyResolution.learned_capacity_kwh`); `None` otherwise.
    learned_capacity_kwh: float | None = None
    #: A target planned while the car's level cannot be read (`_EnergyResolution.soc_basis`): `estimate`,
    #: `last_known` or `full_charge`, the level it was planned from and when that level was read; `None` while the
    #: level reads.
    soc_basis: str | None = None
    soc_basis_percent: float | None = None
    soc_basis_read_at: datetime | None = None
    #: The departure instant this calculation planned for, or `None` without one: a plan carries it, so
    #: a top-off past its last window never runs beyond it (`execution/top_off.py`).
    departure_at: datetime | None = None
    #: A target plan short of its departure (`PlanResult.short_of_deadline`): the state of charge the car
    #: is expected to reach by then, from the live reading, the planned energy and the charging
    #: efficiency; `None` for a manual need or a plan that is not short.
    expected_soc_percent: float | None = None
    #: The price entry's revision this calculation priced with (`price_source.PriceSource.plan_revision`), or
    #: `None` when the charger's own settings are its price source. A change of it is news, and it enters the
    #: application's identity, so a fee change on the price entry replans and reinstalls.
    price_revision: str | None = None
    #: The catch-up after a missed departure (`execution/catch_up.py`) while it runs (the proposal is its plan) or
    #: after it ended short of the need, until the unplug; `None` otherwise.
    catch_up: CatchUp | None = None
    #: The car a target is planned for, resolved as the planner reads it (`resolve_target_vehicle`: the stored car
    #: while it is a candidate, else the only one); `None` without a target or with no car resolving. The plan and
    #: its identity are built for it (`execution/auto_execution.target_vehicle_id`), so the charger reads the level,
    #: the limit and the raise of the car the plan was made for, not of a stored car that is gone.
    vehicle_id: str | None = None

    def meaningful_key(self) -> tuple[Any, ...]:
        """What a listener hears about, and is not told twice.

        Excludes `calculated_at` and `attempt`: an equal proposal from the same prices is not news.
        Includes the plan's periods and slots, since equal cost at different hours must notify.
        """
        return (
            self.state,
            self.reason,
            self.settings_revision,
            self.price_revision,
            self.area_id,
            self.missing,
            self.price_state,
            self.price_identity,
            self.today,
            self.tomorrow,
            self.priced_slots,
            self.unpriced_slots,
            self.unpriced,
            self.applied,
            self.in_process,
            self.execution,
            self.applied_identity,
            self.pending_identity,
            self.last_error_code,
            self.price_wait,
            self.publication_at,
            self.must_buy_kwh,
            None if self.history is None else (self.history.outcome, self.history.percent, self.history.weekday),
            self.wait_rule,
            self.energy_basis,
            None if self.remaining_kwh is None else round(self.remaining_kwh, 1),
            None if self.room_kwh is None else round(self.room_kwh, 1),
            self.room_limited,
            self.room_full_read_at is not None,
            self.fill,
            None if self.learned_capacity_kwh is None else round(self.learned_capacity_kwh),
            self.soc_basis,
            None if self.soc_basis_percent is None else round(self.soc_basis_percent),
            None if self.proposal is None else self._proposal_key(self.proposal),
            None if self.catch_up is None else self.catch_up.as_dict(),
            self.vehicle_id,
        )

    @staticmethod
    def _proposal_key(proposal: PlanResult) -> tuple[Any, ...]:
        """A compact deterministic identity for one plan, for change detection.

        Money and slot count are not enough on their own: a plan that moved an hour can cost the same.
        """
        return (
            proposal.reason,
            proposal.slots_needed,
            proposal.estimated_cost,
            tuple((start.isoformat(), end.isoformat()) for start, end in proposal.periods),
            tuple(
                (slot.start.isoformat(), slot.end.isoformat(), slot.unpriced, slot.source)
                for slot in proposal.slots
            ),
        )


#: Stable code reported for a committed-but-unreconciled write; exposed as an attribute so callers never match on a message.
SETTINGS_RECONCILE_FAILED_CODE: Final = "spotnav_settings_reconcile_failed"


class SettingsReconcileError(HomeAssistantError):
    """A settings write that committed and whose reconcile then failed.

    Raised by `AutoPlannerController.async_apply_settings()`. `settings` is the exact committed
    record, captured before reconcile ran. No rollback: it would add a second revision and a second
    chance to fail. The message is a stable sentence because HA surfaces its text to the user.
    """

    code = SETTINGS_RECONCILE_FAILED_CODE

    def __init__(self, settings: AutoSettings) -> None:
        super().__init__(
            "The settings were saved, but applying them failed. Check the charger and retry."
        )
        self.settings = settings


class AutoPlannerController:
    """One charger entry's Auto preview: settings in, a proposal out.

    Subscribes to the refresh manager only while the mode is `auto_price` and an area is chosen.
    Recalculations are generation-guarded, so a callback after an area change, unload or shutdown
    is inert.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        store: AutoSettingsStore,
        manager: PriceRefreshManager,
        *,
        executor: AutoExecutor | None = None,
        vehicle_reader: Callable[[str], LiveVehicleFacts | None] | None = None,
        consumption_reader: Callable[[str], float | None] | None = None,
        observation: MarketObservation | None = None,
        now: Callable[[], datetime] | None = None,
        vehicle_update: Callable[[str, bool], None] | None = None,
        reading_wake: Callable[[str, str], Coroutine[Any, Any, None]] | None = None,
        learned: LearnedPowerStore | None = None,
        learned_energy: LearnedEnergyStore | None = None,
    ) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._store = store
        self._manager = manager
        # The charger's display subscription, if any: it follows the area whatever the mode, and a
        # settings change is reconciled here. `None` for a controller used on its own (tests).
        self._observation = observation
        # Live-state seam. `None` makes target-SoC mode report a named incomplete state.
        self._vehicle_reader = vehicle_reader
        # The planned vehicle's consumption; `None` means the default.
        self._consumption_reader = consumption_reader
        # Told while a target waits for the car's new level (`_vehicle_update_wait`): the vehicle, and
        # whether to ask the car for a reading (once per charge). `None` asks nothing.
        self._vehicle_update = vehicle_update
        # The last charge the car was asked about, so it is asked once.
        self._update_asked_for: str | None = None
        # Asks the car for its level, with a wake when it is turned on (`no_draw_wake.py`): the vehicle and the
        # occasion. The occasion last asked for (once per plug-in), the one a look found due, and whether a reading
        # so asked is awaited (the notifier tells no stop or risk on the stale level meanwhile).
        self._reading_wake = reading_wake
        self._no_draw_asked: str | None = None
        self._no_draw_due: tuple[str, str] | None = None
        self._reading_awaited = False
        self._now: Callable[[], datetime] = now if now is not None else dt_util.utcnow
        # The one appointment kept with the clock: the latest safe start of a plan waiting for prices,
        # made through the manager's scheduler so tests can drive time.
        self._wake_cancel: Callable[[], None] | None = None
        # The departure's own appointment (`_arm_departure`), the settling plug-in or unplug
        # (`note_connection`) and the energy register watched while a manual need counts on it.
        self._departure_cancel: Callable[[], None] | None = None
        self._connection_cancel: Callable[[], None] | None = None
        self._plug_in_pending = False
        self._energy_cancel: Callable[[], None] | None = None
        self._energy_watched: str | None = None
        # The count the register watcher keeps between calculations (`_baseline`), and the epoch whose
        # delivered energy was acted on (`_energy_met_done`).
        self._live_baseline: EnergyBaseline | None = None
        self._sessions_cancel: Callable[[], None] | None = None
        self._energy_met_done: str | None = None
        # When the believed count was last written, and the one appointment to write it again.
        self._count_saved_at: datetime | None = None
        self._count_save_cancel: Callable[[], None] | None = None
        # The epoch and since when a met need's count has stood clearly below the request.
        self._reopen_since: tuple[str, datetime] | None = None
        # Since when this process has seen the register unread (cleared by a reading), whether a reading
        # that came back has asked for its one replan, and the appointment that says so at the end of
        # the grace (`UNREAD_NOTICE_GRACE_S`).
        self._register_unread_since: datetime | None = None
        self._reading_replan_asked = False
        self._unread_notice_cancel: Callable[[], None] | None = None
        # The last unexpected preview failure, as (error, request without its clock): a repeat of it is
        # logged at DEBUG, so a failure that every site update hits does not flood the log.
        self._last_failure: tuple[str, str, PlanRequest] | None = None
        # The plan under the site's soft demand ceiling, in shadow (`car_demand.py`): its facts for the diagnostics,
        # and what was last written to the site's change log (written again only when it changes).
        self._demand_shadow: dict[str, Any] | None = None
        self._demand_logged: tuple[Any, ...] | None = None
        # When the shadow was last made, from which plan in force and which ceiling (`_plan_demand_shadow`).
        self._demand_made: tuple[datetime, tuple[Any, ...], tuple[Any, ...]] | None = None
        # The plan in force was made under the site's soft level (`_plan_under_soft_level`): the site's live hold may
        # then hold this car for it (`ImportTargetHold._car_plan_counts_on_soft`).
        self.planned_under_soft = False
        # A failure of that plan was told at WARNING once for this charger; later ones at DEBUG.
        self._soft_level_warned = False

        self._listeners: list[Callable[[AutoSnapshot], None]] = []
        self._unsubscribe: Callable[[], None] | None = None
        self._subscribed_area: str | None = None
        # The price source (`pricing/price_source.py`) the subscription and observation were last matched to, as
        # (entry id, area, revision); a price entry's change that moves it reconciles again. The listener for those
        # changes, and the price revision the calculation in progress prices with.
        self._source_key: tuple[str | None, str, str] | None = None
        self._remove_source_listener: Callable[[], None] | None = None
        self._price_revision: str | None = None
        # Which subscription a price notification belongs to. Not `_generation`: a settings write moves
        # that and keeps an unchanged area's subscription, which would then be heard as stale for good.
        self._subscription = 0
        self._generation = 0
        self._shutdown = False
        self._snapshot: AutoSnapshot | None = None
        self._last_key: tuple[Any, ...] | None = None
        # The per-charger execution boundary, injected. `None` means calculate only.
        self._executor: AutoExecutor | None = executor
        # Attempt id of the calculation behind `self._snapshot`; a newer attempt makes older ones inert.
        self._attempt = 0
        # The power the car really draws, learned from the plan's own clean minutes (`planning/learned_power.py`),
        # and the once-a-minute look at an open window that feeds it and plans again when the charge falls behind
        # (`planning/plan_watch.py`), with its one appointment and when that is due.
        self._learned = learned
        self._sampler = None if learned is None else PowerSampler(learned)
        self._watch = PlanWatch()
        # The car taking clearly less than it is given, noticed within minutes of a window's charge
        # (`planning/car_limit.py`), and when that last planned again.
        self._limit_watch = CarLimitWatch()
        self._limit_replanned_at: datetime | None = None
        # The wall energy one percent of the car's battery takes, learned at the same look
        # (`planning/learned_energy.py`).
        self._learned_energy = learned_energy
        self._energy_sampler = None if learned_energy is None else EnergySampler(learned_energy)
        self._watch_cancel: Callable[[], None] | None = None
        self._watch_due: datetime | None = None
        # The departure calendar (`planning/calendar_departure.py`), read here; the appointment to read it again,
        # and what the last calculation made of it (`calendar_status`).
        self._calendar = CalendarReader(hass, self._now)
        self._calendar_cancel: Callable[[], None] | None = None
        #: The calendar reads in flight (`_start_calendar_read`), cancelled at the shutdown.
        self._calendar_tasks: set[asyncio.Task[None]] = set()
        self._calendar_status: dict[str, Any] | None = None
        # A catch-up whose energy is delivered is being ended (`_on_energy_reading`): one task at a time.
        self._catch_up_ending = False
        # The departure the appointment is armed for until its catch-up is decided (`_arm_departure`): a calculation
        # that runs after it passed but before the appointment fires decides it first (`_catch_up_departure_passed`).
        self._departure_pending: datetime | None = None

    async def async_start(self) -> AutoSnapshot:
        """Bring the controller in line with the stored settings, once."""
        settings = self._matched_source(self._store.settings(self._entry_id))
        self._remove_source_listener = async_dispatcher_connect(
            self._hass, SIGNAL_PRICE_SOURCES, self._on_price_sources
        )
        if settings.area_id:
            await self._subscribe_for(settings)
        # The display need joins after the calculation subscription (the preview is the primary consumer).
        await self._reconcile_observation(settings)
        self._publish(await self._calculate(settings))
        return self.snapshot()

    def _source(self) -> PriceSource | None:
        """The electricity price entry this charger prices with, or `None` for its own settings."""
        return entry_source_for(self._hass, self._entry_id)

    def _effective(self, settings: AutoSettings) -> AutoSettings:
        """[settings] with the price source's area and fees, and the departure calendar's departure: what every
        price reading here plans with. Takes the stored record (applying the calendar twice is not the same)."""
        return self._with_calendar(with_source(settings, self._source()))

    def _with_calendar(self, settings: AutoSettings, *, record: bool = False) -> AutoSettings:
        """[settings] with the departure the calendar makes the plan's, from the events last read
        (`planning/calendar_departure.py`); unchanged when it makes none.

        Precedence: the departure switch off or a guest car, nothing (the calendar is not read); a one-off date the
        person chose that is still ahead wins, except when the calendar alone decides (`departure_calendar_only`:
        then a date left over from before is ignored); else the calendar's departure (a day's first event replaces the daily
        departure on its day) as a dated departure, with the event's target where it fits the charger's driver; a
        calendar that cannot be read leaves the daily departure, also when the calendar alone decides (safer than
        none). With `departure_calendar_only` and no event ahead there is no departure: the plan is made as with the
        departure switched off (`no_event`). `record` keeps what was made of it for `calendar_status`.
        """
        entity_id = settings.departure_calendar
        if entity_id is None:
            if record:
                self._calendar_status = None
            return self._with_later_departure(settings)
        status: dict[str, Any] = {"entity_id": entity_id, "state": "off"}
        if settings.departure_calendar_only and settings.departure_date is not None:
            # The calendar alone decides: a chosen date no longer goes first (writes clear it; this covers one stored
            # before the switch was ticked).
            settings = replace(settings, departure_date=None)
        updated = settings
        entry = None if not settings.area_id else self._manager.catalogue_snapshot().area(settings.area_id)
        now = self._now()
        if not settings.departure_enabled or is_guest(settings) or entry is None:
            pass
        elif settings.departure_date is not None and self._effective_departure_date(settings, entry, now) == (
            settings.departure_date
        ):
            status["state"] = "date"
        else:
            events = self._calendar.events(entity_id)
            if events is None:
                status["state"] = "unavailable"
            else:
                only = settings.departure_calendar_only
                found = calendar_departure(
                    events,
                    now=now,
                    tz=entry.tz,
                    daily=settings.departure,
                    weekdays=settings.departure_weekdays,
                    calendar_only=only,
                )
                if found is None and only:
                    status["state"] = "no_event"
                    updated = replace(settings, departure_enabled=False, departure_date=None)
                elif found is None:
                    status["state"] = "daily"
                else:
                    updated, applied = self._calendar_overlay(settings, found)
                    status.update(_calendar_used(found, applied))
        if record:
            self._calendar_status = status
        return self._with_later_departure(updated)

    def _later_departure(self) -> tuple[datetime, datetime] | None:
        """`(departure moved, departure it moves to)` where a person chose "Later departure" on the site, else
        `None`."""
        site = site_controller_for_charger(self._hass, self._entry_id)
        return None if site is None else site.later_departure_for(self._entry_id)

    def _drop_later_departure(self) -> None:
        """Another departure was set: the site's "Later departure" for the one before ends."""
        site = site_controller_for_charger(self._hass, self._entry_id)
        if site is not None and site.later_departure_for(self._entry_id) is not None:
            site.drop_later_departure(self._entry_id)

    def _with_later_departure(self, settings: AutoSettings) -> AutoSettings:
        """[settings] planning for the later departure a person chose for this one departure ("Later departure",
        `SiteCapacityController.async_later_departure`), as a dated departure; unchanged without one, or where the
        departure it moved is no longer the one ahead (another was set; the site then ends it). Never stored: the
        departure's settings stay the person's."""
        moved = self._later_departure()
        if moved is None or not settings.departure_enabled or not settings.area_id:
            return settings
        entry = self._manager.catalogue_snapshot().area(settings.area_id)
        zone = None if entry is None else time_zones.zone(entry.tz)
        if entry is None or zone is None:
            return settings
        was, later = moved
        now = self._now()
        if later <= now:
            return settings
        ahead = self._departure_instant(settings, now, entry)
        # The departure moved, or (once it has gone by) the next one the settings make: still this plug-in's.
        if ahead is None or not (ahead == was or (was <= now and ahead > was)):
            return settings
        local = later.astimezone(zone)
        return replace(settings, departure=local.time(), departure_date=local.date())

    @staticmethod
    def _calendar_overlay(settings: AutoSettings, found: CalendarDeparture) -> tuple[AutoSettings, str | None]:
        """[settings] planning for `found`, and which of its target was used (`percent`, `kwh`, `None`)."""
        updated = replace(settings, departure=found.at, departure_date=found.day)
        target = found.target
        if target is None:
            return updated, None
        level, amount = target.level(), target.amount()
        if settings.driver == DRIVER_TARGET_SOC and level is not None:
            return replace(updated, target=replace(updated.target, target_percent=level)), "percent"
        if settings.driver == DRIVER_MANUAL_KWH and amount is not None:
            return replace(updated, requested_kwh=amount, fill_to_limit=False), "kwh"
        return updated, None

    def calendar_status(self) -> dict[str, Any] | None:
        """What the last calculation made of the departure calendar, for the dashboard (`api/dashboard.py`), or
        `None` without one: `entity_id`, `state` (`used`, `daily`, `date`, `unavailable`, `no_event` or `off`) and,
        when `used`,
        `departure` (the instant), `summary`, `all_day`, `target_percent`, `target_kwh` and `target_used`."""
        return None if self._calendar_status is None else dict(self._calendar_status)

    async def _async_read_calendar(self, settings: AutoSettings, *, force: bool = False) -> bool:
        """Read the chosen calendar when due; whether its events changed. Nothing without one, with the
        departure off or for a guest car."""
        entity_id = settings.departure_calendar
        if entity_id is None or not settings.departure_enabled or is_guest(settings):
            return False
        return await self._calendar.async_refresh(entity_id, force=force)

    def _read_calendar_soon(self, settings: AutoSettings) -> None:
        """Read the chosen calendar in the background when due, and plan again when what it answers changed: a
        calculation plans with the events last read and never waits for a calendar (a read may take up to
        `READ_TIMEOUT_S`)."""
        entity_id = settings.departure_calendar
        if self._shutdown or entity_id is None or not settings.departure_enabled or is_guest(settings):
            return
        if self._calendar.due(entity_id):
            self._start_calendar_read(self._async_calendar_read(entity_id))

    async def _async_calendar_read(self, entity_id: str) -> None:
        if await self._calendar.async_refresh(entity_id) and not self._shutdown:
            await self._on_area_changed(self._generation)

    def _start_calendar_read(self, read: Coroutine[Any, Any, None]) -> None:
        """A calendar read as a background task (it never holds up Home Assistant's start), kept to be cancelled."""
        task = self._hass.async_create_background_task(read, name=f"spotnav departure calendar {self._entry_id}")
        self._calendar_tasks.add(task)
        task.add_done_callback(self._calendar_tasks.discard)

    def _arm_calendar(self, settings: AutoSettings) -> None:
        """One appointment to read the calendar again (`calendar_reader.REFRESH_S`, sooner while the calendar does not
        exist yet), and plan again when what it makes the departure changed."""
        self._cancel_calendar()
        entity_id = settings.departure_calendar
        if self._shutdown or entity_id is None or not settings.departure_enabled:
            return
        generation = self._generation
        target = self._now() + timedelta(seconds=self._calendar.next_read_s(entity_id))

        @callback
        def due(_now: datetime) -> None:
            self._calendar_cancel = None
            if self._shutdown or generation != self._generation:
                return
            self._start_calendar_read(self._async_calendar_due(generation))

        self._calendar_cancel = self._manager.schedule_at(target, due)

    async def _async_calendar_due(self, generation: int) -> None:
        if self._shutdown or generation != self._generation:
            return
        stored = self._store.settings(self._entry_id)
        before = self._calendar_status
        await self._async_read_calendar(stored, force=True)
        self._with_calendar(with_source(stored, self._source()), record=True)
        if self._calendar_status != before:
            await self._on_area_changed(generation)
        else:
            self._arm_calendar(stored)

    def _cancel_calendar(self) -> None:
        if self._calendar_cancel is not None:
            self._calendar_cancel()
            self._calendar_cancel = None

    @staticmethod
    def _key_of(source: PriceSource | None) -> tuple[str | None, str, str] | None:
        return None if source is None else (source.entry_id, source.area_id, source.revision)

    def _matched_source(self, settings: AutoSettings) -> AutoSettings:
        """`_effective`, remembering the source the subscription is about to be matched to."""
        source = self._source()
        self._source_key = self._key_of(source)
        return with_source(settings, source)

    @callback
    def _on_price_sources(self, _entry_id: str) -> None:
        """An electricity price entry was added, changed or removed: reconcile when this charger's source moved
        (another entry, another area, other fees). A change to an entry this charger does not use is nothing."""
        if self._shutdown:
            return
        if self._key_of(self._source()) == self._source_key:
            return
        self._hass.async_create_task(self._async_source_moved())

    async def _async_source_moved(self) -> None:
        if self._shutdown:
            return
        await self._reconcile(self._store.settings(self._entry_id))

    async def async_shutdown(self) -> None:
        """Stop for good: no more subscription, no more calculation, no more delivery."""
        self._shutdown = True
        self._generation += 1
        if self._remove_source_listener is not None:
            self._remove_source_listener()
            self._remove_source_listener = None
        self._drop_subscription()
        self._cancel_wake()
        self._cancel_departure()
        self._cancel_calendar()
        for task in list(self._calendar_tasks):
            task.cancel()
        self._cancel_connection()
        self._drop_energy_watch()
        self._cancel_unread_notice()
        self._cancel_watch()
        if self._count_save_cancel is not None:
            self._count_save_cancel()
            self._count_save_cancel = None
        # Forced: shutdown takes a new attempt, so the gate would otherwise drop the stopped state.
        self._publish(await self._state_only("planning_unavailable", "shutdown"), force=True)
        self._listeners.clear()

    def add_listener(self, listener: Callable[[AutoSnapshot], None]) -> Callable[[], None]:
        """A listener for meaningful snapshot changes; the returned handle is idempotent."""
        self._listeners.append(listener)
        if self._snapshot is not None:
            self._deliver(listener, self._snapshot)

        def remove() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return remove

    def snapshot(self) -> AutoSnapshot:
        """The current immutable snapshot, so a caller never waits for a change to read one."""
        if self._snapshot is None:
            settings = self._effective(self._store.settings(self._entry_id))
            return self._fresh_snapshot(
                settings,
                "incomplete_settings",
                "settings_missing",
                missing=settings.missing_for_auto(),
            )
        return self._snapshot

    @property
    def entry_id(self) -> str:
        return self._entry_id

    async def async_apply_settings(
        self,
        *,
        mutate: Callable[[AutoSettings], AutoSettings] | None = None,
        expected_revision: int | None = None,
    ) -> AutoSnapshot:
        """The one way a caller changes Auto settings: write them, then reconcile."""
        if mutate is not None:
            mutate = self._with_departure_date_guard(mutate)
        before = self._store.settings(self._entry_id)
        try:
            if self._executor is not None:
                # Through the executor: the attempt moves before the write so in-flight work cannot
                # act on settings being replaced.
                settings = await self._executor.async_update_settings(
                    mutate=mutate, expected_revision=expected_revision
                )
            else:
                settings = await self._store.async_update(
                    self._entry_id, mutate=mutate, expected_revision=expected_revision, confirm=True
                )
        except AutoSettingsError as err:
            # A refused edit is not a new state: keep the previous snapshot and add the refusal and
            # the current execution facts.
            current = self._store.settings(self._entry_id)
            execution, applied_identity, pending_identity, latest = self._execution_facts()
            snapshot = replace(
                self.snapshot(),
                attempt=latest,
                execution=execution,
                applied_identity=applied_identity,
                pending_identity=pending_identity,
                settings_revision=current.revision,
                last_error_code=err.code,
            )
            self._publish(snapshot, force=True)
            raise
        # The write returned, so `settings` is durable. Anything raised from here is post-commit
        # (including an `AutoSettingsError` from calculation code); no rollback, see the exception.
        committed = settings
        if _departure_fields(before) != _departure_fields(committed):
            # Another departure set: a "Later departure" for the one before no longer holds.
            self._drop_later_departure()
        try:
            await self._reconcile(committed)
        except Exception as err:  # noqa: BLE001 - the boundary must classify every failure
            _LOGGER.error(
                "Auto settings committed at revision %s but reconcile failed (%s)",
                committed.revision,
                type(err).__name__,
            )
            raise SettingsReconcileError(committed) from None
        return self.snapshot()

    def proposed_settings(self, mutate: Callable[[AutoSettings], AutoSettings]) -> AutoSettings:
        """The record a write of `mutate` would store now, judged as `async_apply_settings` and the store judge it
        (the departure date's guard, the final validation, the next revision), and stored nowhere. A refusal
        raises the same `AutoSettingsError` the write would."""
        current = self._store.settings(self._entry_id)
        updated = self._with_departure_date_guard(mutate)(current).validated()
        return replace(updated, revision=current.revision + 1)

    async def async_preview(self, settings: AutoSettings) -> AutoSnapshot:
        """The snapshot a calculation on `settings` would make now, with nothing kept and nothing told.

        The same calculation as a write's (`_compute_plan`, its price source's area and fees, the learned power,
        the count of a manual need), run with `preview`: no attempt is claimed, nothing is published, persisted,
        armed or applied, no listener hears of it and the charger and the car are asked nothing. So a person can
        see what a Save would plan before saving it (`api/plan_preview.py`).
        """
        await self._async_read_calendar(settings)
        settings = self._effective(settings)
        if self._shutdown:
            return self._fresh_snapshot(settings, "planning_unavailable", "shutdown", self._now())
        energy: dict[str, Any] = {}
        snapshot = await self._compute_plan(settings, self._attempt, energy, preview=True)
        return replace(snapshot, **energy) if energy else snapshot

    def _area_zone(self, settings: AutoSettings) -> Any:
        """The zone the departure date is read in: the chosen area's, else the installation's own.

        From the held catalogue, not the subscription: a write that moves the area is judged in the new
        area's zone before anything is subscribed to it. The area is the price source's (`_effective`).
        """
        settings = self._effective(settings)
        entry = None if not settings.area_id else self._manager.catalogue_snapshot().area(settings.area_id)
        zone = None if entry is None else time_zones.zone(entry.tz)
        return zone if zone is not None else dt_util.get_default_time_zone()

    def _with_departure_date_guard(
        self, mutate: Callable[[AutoSettings], AutoSettings]
    ) -> Callable[[AutoSettings], AutoSettings]:
        """Judge `departure_date` against today in the area's zone, at every write, whichever transport.

        * a date newly set must not be in the past and at most 7 days ahead (`invalid_departure`);
        * with the calendar alone deciding, the date is cleared;
        * a stored date that has gone by and is carried through unchanged is cleared by this write: it
          was already ignored by planning, and the write is the first chance to forget it.
        """

        def guarded(current: AutoSettings) -> AutoSettings:
            updated = mutate(current)
            if updated.departure_calendar_only and updated.departure_calendar is not None:
                # The calendar alone decides: no one-off date is kept to steer the plan behind its back, whichever
                # transport wrote it (the card, the settings API, the date entity, the app's full write).
                updated = replace(updated, departure_date=None)
            chosen = updated.departure_date
            if chosen is None:
                return updated
            today = self._now().astimezone(self._area_zone(updated)).date()
            if chosen < today:
                if chosen == current.departure_date:
                    return replace(updated, departure_date=None)
                raise AutoSettingsError("invalid_departure", "departure_date is in the past")
            if chosen > today + timedelta(days=MAX_DEPARTURE_DAYS_AHEAD):
                raise AutoSettingsError(
                    "invalid_departure",
                    f"departure_date is more than {MAX_DEPARTURE_DAYS_AHEAD} days ahead",
                )
            return updated

        return guarded

    def _effective_departure_date(
        self, settings: AutoSettings, entry: AreaEntry, calculated_at: datetime
    ) -> date | None:
        """The date planning honours: the stored one while its deadline is still ahead, else none.

        A date that has gone by (or whose deadline is not after `calculated_at`) is ignored, so the
        departure reads as the daily one, until a write clears it. Also none without a departure.

        Without a chosen date, a daily departure that leaves some weekdays out takes the date of its next
        occurrence on a weekday that is in the set, when that is not simply the next occurrence: the plan
        then runs to that day, exactly as it does to a date the person chose.

        A guest car leaves at the next occurrence of the time: the household's date and weekdays are not its own
        (the Plan dialog does not show them for a guest).
        """
        if not settings.departure_enabled or is_guest(settings):
            return None
        zone = time_zones.zone(entry.tz)
        if zone is None:
            return None
        chosen = settings.departure_date
        if chosen is None:
            return self._next_departure_weekday(settings, entry.tz, calculated_at)
        deadline = local_instant(chosen, settings.departure, zone)
        if deadline.astimezone(timezone.utc) <= calculated_at.astimezone(timezone.utc):
            return self._next_departure_weekday(settings, entry.tz, calculated_at)
        return chosen

    @staticmethod
    def _next_departure_weekday(settings: AutoSettings, tz: str, calculated_at: datetime) -> date | None:
        """The date of the next departure on an allowed weekday, or `None` when the next occurrence is
        already on one (the ordinary daily departure) or every weekday is allowed."""
        if len(settings.departure_weekdays) >= 7:
            return None
        zone = time_zones.zone(tz)
        if zone is None:
            return None
        day = resolve_departure(calculated_at, tz, settings.departure, calculated_at).astimezone(zone).date()
        if day.isoweekday() in settings.departure_weekdays:
            return None
        while day.isoweekday() not in settings.departure_weekdays:
            day += timedelta(days=1)
        return day

    async def async_pause(self, choice: PauseChoice = PAUSE_UNTIL_RESUMED) -> AutoSnapshot:
        """Pause automatic execution for this charger, and keep calculating.

        A paused charger still publishes proposals but applies none. Only a plan Auto installed is
        stopped and cleared. The executor resolves `choice` to an instant and raises
        `AutoSettingsError("invalid_pause")` before storing anything if it cannot.
        """
        if self._executor is not None:
            await self._executor.async_pause(choice)
            # A person's pause ends a catch-up after a missed departure for good: a Resume does not start it again.
            await self._async_end_catch_up(need_met=False)
        snapshot = await self._calculate(self._store.settings(self._entry_id))
        self._publish(snapshot, force=True)
        return self.snapshot()

    async def async_resume(self) -> AutoSnapshot:
        """Resume execution: recalculate, and let the boundary apply the latest proposal."""
        if self._executor is not None:
            await self._executor.async_resume()
        return await self._recalculate_after_resume()

    async def _recalculate_after_resume(self) -> AutoSnapshot:
        """A person's Resume: recalculate, then settle a charge the Resume handed to the plan while no plan came of
        the calculation (prices missing, the need already met). With no plan in force, the plan's charge is stopped
        as the plan's stray (`ChargingController.async_stop_stray_without_plan`), with no notice. Logged, never
        raised: the resume is committed either way."""
        snapshot = await self.async_recalculate()
        if self._executor is None or self._shutdown:
            return snapshot
        try:
            await self._executor.controller.async_stop_stray_without_plan()
        except Exception as err:  # noqa: BLE001 - the resume is committed; the stop is the plan's next decision
            _LOGGER.warning(
                "Stopping a resumed charge with no plan to run it failed: %s", type(err).__name__
            )
        return snapshot

    async def async_manual_action(
        self, action: str, choice: PauseChoice | None = None
    ) -> ControlDecision:
        """The admission boundary for a card's immediate action: admit, effect, then reconcile.

        The executor decides and performs under its own lock, so two requests admitted against one
        state cannot both take effect. This layer then recalculates (stop) or reconciles (resume);
        a failure there is reported as `AutoControlCommitted`, never as a refusal and never by
        restoring a cleared pause. A manual `start` reconciles nothing on purpose: the next Auto
        event may take the charge over.
        """
        if self._executor is None:
            raise AutoControlRefused(
                EXECUTION_ACTION_UNAVAILABLE, "this charger has no execution boundary"
            )
        decision = await self._executor.async_manual_action(action, choice)
        if action != ACTION_RESUME:
            # A person's Start, Stop or pause ends a catch-up after a missed departure for good.
            await self._async_end_catch_up(need_met=False)
        try:
            if action == ACTION_STOP:
                snapshot = await self._calculate(self._store.settings(self._entry_id))
                self._publish(snapshot, force=True)
            elif action == ACTION_RESUME:
                await self._recalculate_after_resume()
        except AutoControlError:
            raise
        except Exception as err:  # noqa: BLE001 - the effect is committed; report it, never undo it
            _LOGGER.error(
                "A manual %s committed but its reconcile failed (%s)", action, type(err).__name__
            )
            await self._executor.async_note_reconcile_failed()
            raise AutoControlCommitted(EXECUTION_RECONCILE_FAILED) from None
        return decision

    async def async_settings_seeded(self) -> AutoSnapshot:
        """First-run defaults were just stored: subscribe to their area and calculate again."""
        if self._shutdown:
            return self.snapshot()
        await self._reconcile(self._store.settings(self._entry_id))
        return self.snapshot()

    async def async_recalculate(self) -> AutoSnapshot:
        """Recalculate from the settings and prices on hand.

        A shut-down preview returns its final snapshot instead of a proposal nobody can act on.
        """
        if self._shutdown:
            return self.snapshot()
        settings = self._store.settings(self._entry_id)
        self._publish(await self._calculate(settings))
        return self.snapshot()

    async def async_note_execution_change(self) -> AutoSnapshot:
        """Execution changed the facts the snapshot reports: publish again, without recalculating.

        Only the execution facts are re-read (prices have not moved), which also covers a change at a
        window boundary where no price notification arrives. Publishes only when something changed.
        """
        current = self._snapshot
        if current is None:
            return self.snapshot()
        execution, applied_identity, pending_identity, latest = self._execution_facts()
        if (execution, applied_identity, pending_identity) == (
            current.execution,
            current.applied_identity,
            current.pending_identity,
        ):
            return current
        updated = replace(
            current,
            attempt=latest,
            execution=execution,
            applied_identity=applied_identity,
            pending_identity=pending_identity,
        )
        self._publish(updated, force=True)
        return self.snapshot()

    async def _reconcile(self, settings: AutoSettings) -> None:
        """Match the subscription to the settings and their price source, then recalculate."""
        settings = self._matched_source(settings)
        self._generation += 1
        if settings.area_id:
            await self._subscribe_for(settings)
        else:
            self._drop_subscription()
        await self._reconcile_observation(settings)
        self._publish(await self._calculate(settings))

    async def _reconcile_observation(self, settings: AutoSettings) -> None:
        """Move the entry's display subscription to the area these settings name.

        The graph belongs to the market whatever the strategy; see `market_observation`.
        """
        if self._observation is None:
            return
        await self._observation.async_reconcile(settings)

    async def _subscribe_for(self, settings: AutoSettings) -> None:
        """Subscribe once for this entry's area, or move the subscription atomically."""
        if self._shutdown or settings.area_id is None:
            return
        if self._subscribed_area == settings.area_id:
            return
        self._drop_subscription()
        self._subscription += 1
        subscription = self._subscription
        owner = f"{OWNER_PREFIX}{self._entry_id}"

        @callback
        def on_area_snapshot(_area_snapshot: Any) -> None:
            # The manager calls listeners synchronously; the calculation is a coroutine, so make it a task.
            self._hass.async_create_task(self._on_prices_changed(subscription))

        self._unsubscribe = await self._manager.async_subscribe(
            owner_id=owner, area_id=settings.area_id, listener=on_area_snapshot
        )
        self._subscribed_area = settings.area_id

    def _drop_subscription(self) -> None:
        if self._unsubscribe is not None:
            self._unsubscribe()
        self._unsubscribe = None
        self._subscribed_area = None
        self._subscription += 1

    async def _on_prices_changed(self, subscription: int) -> None:
        """The subscribed area's prices changed (tomorrow's arrived, say): recalculate, unless the
        notification belongs to a subscription since dropped or moved.

        Judged by the subscription alone, whatever else is going on (a car plugged in or not).
        """
        if self._shutdown or subscription != self._subscription:
            return
        await self._on_area_changed(self._generation)

    async def _on_area_changed(self, generation: int) -> None:
        """A shared price snapshot changed: recalculate, unless this callback is stale.

        Also settles an expired pause whose appointment never fired (restart, busy scheduler), so the
        recalculation applies through the ordinary path. Idempotent.
        """
        if self._shutdown or generation != self._generation:
            return
        if self._executor is not None:
            await self._executor.async_settle_pause()
        self._publish(await self._calculate(self._store.settings(self._entry_id)))

    async def _calculate(self, settings: AutoSettings) -> AutoSnapshot:
        """One calculation; every outcome, executable or not, reaches the execution boundary.

        The attempt is claimed first (a newer one makes this inert wherever it lands). A result that
        cannot be installed is still handed over so it can supersede a change waiting for a window
        boundary.
        """
        if self._shutdown:
            # Shutdown is terminal: no calculation, and therefore nothing that could apply.
            return await self._state_only("planning_unavailable", "shutdown")
        self._attempt = (
            self._executor.begin_attempt() if self._executor is not None else self._attempt + 1
        )
        attempt = self._attempt
        # The price source's area and fees, read once per calculation: everything below plans with them.
        source = self._source()
        self._read_calendar_soon(settings)
        settings = self._with_calendar(with_source(settings, source), record=True)
        self._price_revision = None if source is None else source.plan_revision
        self._lapse_target_stop(settings)
        await self._catch_up_departure_passed()
        snapshot = await self._compute(settings, attempt)
        if (self._shutdown or attempt != self._attempt) and self._snapshot is not None:
            # A newer calculation (or the shutdown) began while this one planned in the executor: its answer is the
            # one that counts, and this one is dropped.
            return self._snapshot
        await self._apply(settings, snapshot, attempt)
        self._arm_watch()
        return self._republish_execution(snapshot)

    def _lapse_target_stop(self, settings: AutoSettings) -> None:
        """Let the controller end a target stop's record that no longer describes the car the charger plans for:
        another car, a target raised above the stop level, or a level read after the stop below the target
        (`ChargingController.lapse_target_stop`). Every change of these plans again, so this is where it is seen."""
        controller = None if self._executor is None else self._executor.controller
        if controller is None or controller.target_stop_record is None:
            return
        facts = None if self._vehicle_reader is None else self._vehicle_reader(settings.target.vehicle_id or "")
        controller.lapse_target_stop(
            vehicle_id=None if facts is None else facts.vehicle_id or None,
            target_percent=settings.target.target_percent if settings.driver == DRIVER_TARGET_SOC else None,
            soc_percent=None if facts is None else facts.soc_percent,
            soc_age_s=None if facts is None else facts.soc_age_s,
        )

    async def _compute(self, settings: AutoSettings, attempt: int) -> AutoSnapshot:
        """`_compute_plan`, with how a manual need was counted stamped on whatever it returns, and the
        departure's own appointment armed (the instant it passes, the next occurrence is planned).
        """
        energy: dict[str, Any] = {}
        # Armed (and the register read once) first, so a reading nobody saw (Home Assistant was down, the
        # entry reloaded) is in the count this calculation uses.
        self._arm_energy_watch(settings)
        snapshot = await self._compute_plan(settings, attempt, energy)
        self._arm_departure(settings)
        self._arm_calendar(settings)
        self._arm_charge_watch()
        return replace(snapshot, **energy) if energy else snapshot

    async def _compute_plan(
        self, settings: AutoSettings, attempt: int, energy: dict[str, Any], *, preview: bool = False
    ) -> AutoSnapshot:
        """Settings and prices in, one snapshot out.

        Order follows dependency: authority, inputs Auto cannot guess, prices, plan. Every failure
        becomes a stable state and reason. Nothing here reaches a charger; applying is `_apply`.

        `preview` (`async_preview`) calculates the same snapshot and keeps nothing: no appointment is armed or
        cancelled, no count or proposal is saved, no hybrid state is recorded and the car is not asked for a
        reading.
        """
        calculated_at = self._now()
        # Any earlier appointment is void: this calculation re-arms one only if it needs it.
        if not preview:
            self._cancel_wake()
        if settings.strategy != STRATEGY_HYBRID and not preview:
            # Cleared for every non-hybrid strategy on every path below, so a charger not on `hybrid`
            # reads as "nothing observed" (`hybrid_execution.clear_hybrid_state`).
            hybrid_execution.clear_hybrid_state(self._hass, self._entry_id)
        if settings.strategy == STRATEGY_SOLAR:
            # The price planner stands down for `solar`: no price check, no plan, no persisted proposal.
            # `_apply` still runs, and `AutoExecutor.async_reconcile` clears an Auto-owned plan under its
            # own lock.
            #
            # Price documents are still read, for the snapshot's metadata only: otherwise `price_identity`
            # would be `None` and a later switch back to `cheapest` would be judged against a stale
            # identity by `AutoExecutor._prices_still_live` and held back.
            area_snapshot = None if not settings.area_id else self._manager.area_snapshot(settings.area_id)
            entry = None if area_snapshot is None else area_snapshot.catalogue
            # `solar_execution_unavailable` only for a site that structurally cannot run solar
            # (`site_supports_solar`); otherwise a `SolarExecutionCoordinator` is live for this charger.
            solar_reason: AutoReason = (
                "solar_running" if site_supports_solar(self._hass, self._entry_id) else "solar_execution_unavailable"
            )
            if not preview and self._store.catch_up(self._entry_id) is not None:
                # The sun's strategy has no departure to catch up with.
                await self._store.async_update(self._entry_id, clear_catch_up=True)
            return self._fresh_snapshot(
                settings,
                "planning_unavailable",
                solar_reason,
                calculated_at,
                entry=entry,
                price_snapshot=area_snapshot,
            )
        missing = settings.missing_for_auto()
        if missing:
            return self._fresh_snapshot(settings, "incomplete_settings", "settings_missing", calculated_at, missing=missing)
        assert settings.area_id is not None  # `missing_for_auto` proved it

        area_snapshot = self._manager.area_snapshot(settings.area_id)
        if area_snapshot is None or area_snapshot.catalogue is None:
            return self._fresh_snapshot(settings, "waiting_for_prices", "no_prices_yet", calculated_at)
        entry = area_snapshot.catalogue

        departure_at = self._departure_instant(settings, calculated_at, entry)
        if departure_at is not None:
            energy["departure_at"] = departure_at
        fiscal = self._fiscal_for(settings, entry, holiday_dates(self._hass))
        if fiscal is None:
            return self._fresh_snapshot(
                settings,
                "incomplete_settings",
                "fiscal_value_missing",
                calculated_at,
                entry=entry,
                price_snapshot=area_snapshot,
            )

        resolved = await self._energy_for(settings, calculated_at, entry, area_snapshot, preview=preview)
        if not preview and self._store.catch_up(self._entry_id) is not None:
            caught = await self._catch_up_snapshot(
                settings, resolved, calculated_at, entry, area_snapshot, fiscal, attempt, energy
            )
            if caught is not None:
                return caught
        if isinstance(resolved, AutoSnapshot):
            return resolved
        energy_kwh = resolved.kwh
        delivered_energy_trustworthy = resolved.delivered_energy_trustworthy
        if resolved.basis is not None:
            energy.update(
                energy_basis=resolved.basis,
                # The need as counted, before any cap at the battery's room.
                remaining_kwh=resolved.kwh if resolved.uncapped_kwh is None else resolved.uncapped_kwh,
                delivered_kwh=resolved.delivered_kwh,
                room_kwh=resolved.room_kwh,
                room_limited=resolved.room_limited,
                room_full_read_at=resolved.room_full_read_at,
                fill=resolved.fill,
            )
        if resolved.learned_capacity_kwh is not None:
            energy["learned_capacity_kwh"] = resolved.learned_capacity_kwh
        if resolved.soc_basis is not None:
            energy.update(
                soc_basis=resolved.soc_basis,
                soc_basis_percent=resolved.soc_basis_percent,
                soc_basis_read_at=resolved.soc_basis_read_at,
            )

        if energy_kwh <= price_wait.EPSILON_KWH:
            # A manual need fully delivered: answered like `target_soc`'s `already_at_target`, since
            # `calculate_plan` refuses a non-positive `requested_kwh`. A normal state, not a failure.
            if settings.strategy == STRATEGY_HYBRID and not preview:
                hybrid_execution.record_satisfied_state(self._hass, self._entry_id)
            return self._fresh_snapshot(
                settings, "nothing_to_charge", "already_at_target", calculated_at,
                entry=entry, price_snapshot=area_snapshot,
            )

        gated = self._price_data_gate(settings, area_snapshot, calculated_at, entry)
        if gated is not None:
            return gated

        documents = tuple(
            snapshot.document
            for snapshot in (area_snapshot.today_snapshot, area_snapshot.tomorrow_snapshot)
            if snapshot.document is not None
        )
        if not documents:  # pragma: no cover - the gate covers every documented day state
            return self._fresh_snapshot(
                settings, "waiting_for_prices", "no_prices_yet", calculated_at,
                entry=entry, price_snapshot=area_snapshot,
            )

        if settings.strategy == STRATEGY_HYBRID:
            # Plan `grid_kwh` instead of the full need, over the same inputs the cheapest planner uses;
            # `energy_kwh` is the remaining need `_energy_for` produced, never a second accounting.
            hybrid_outcome = await hybrid_execution.async_plan_hybrid(
                self._hass,
                self._entry_id,
                settings,
                documents=documents,
                tz=entry.tz,
                currency=entry.currency,
                fiscal=fiscal,
                now=calculated_at,
                remaining_need_kwh=energy_kwh,
                delivered_energy_trustworthy=delivered_energy_trustworthy,
                remember=not preview,
            )
            if not preview:
                plan_window_active = (
                    False if self._executor is None else self._executor.controller.plan_window_active_now
                )
                hybrid_execution.record_hybrid_state(
                    self._hass, self._entry_id, hybrid_outcome, plan_window_active=plan_window_active
                )
            energy_kwh = hybrid_outcome.result.grid_kwh
            if energy_kwh <= price_wait.EPSILON_KWH:
                # The sun is credited with the whole need: no grid energy to place, and the planner
                # refuses a non-positive amount (`invalid_energy`). A normal state, not a failure.
                return self._fresh_snapshot(
                    settings, "nothing_to_charge", "solar_covers_need", calculated_at,
                    entry=entry, price_snapshot=area_snapshot,
                )

        plan_request = PlanRequest(
            area_id=entry.id,
            timezone=entry.tz,
            currency=entry.currency,
            major_unit=entry.major_unit,
            minor_unit=entry.minor_unit,
            documents=documents,
            now=calculated_at,
            phases=effective_phases(self._hass, self._entry_id),
            amps=settings.amps if settings.amps is not None else 0,
            requested_kwh=energy_kwh,
            consumption_kwh_per_10km=self._consumption_for(settings),
            fiscal=fiscal,
            max_periods=settings.max_periods,
            departure=settings.departure if settings.departure_enabled else None,
            departure_date=self._effective_departure_date(settings, entry, calculated_at),
            voltage_between_phases_v=voltage_between_phases_v(self._hass, self._entry_id),
            power_cap_kw=self._plan_power_cap_kw(settings),
            power_cap_kw_by_hour=self._plan_power_caps_by_hour(settings),
            # Under hybrid the grid's part may be less than the need: its end is counted as slow, on the safe side.
            taper_kwh=min(resolved.taper_kwh, energy_kwh),
            # A guest car with no departure is charged within `GUEST_WITHIN`, not the whole horizon.
            window_end=(
                calculated_at + GUEST_WITHIN if is_guest(settings) and not settings.departure_enabled else None
            ),
        )
        wait_facts: dict[str, Any] = {}
        try:
            result = await self._plan_in_executor(plan_request)
            if result.reason == "insufficient_price_horizon":
                waited = None
                if plan_request.departure is not None:
                    waited = await self._plan_departure_by_history(
                        plan_request, result, entry, calculated_at, preview=preview
                    )
                if waited is None:
                    waited = await self._plan_while_prices_are_missing(
                        plan_request, result, entry, calculated_at, preview=preview
                    )
                if waited is not None:
                    result, wait_facts, early = waited
                    if early is not None:
                        return self._fresh_snapshot(
                            settings, early[0], early[1], calculated_at,
                            entry=entry, price_snapshot=area_snapshot, proposal=result,
                            planned_vehicle_id=resolved.vehicle_id, **wait_facts,
                        )
        except PlannerInputError as err:
            # Validated inputs: anything the planner still refuses is a named state, never a crash.
            return self._fresh_snapshot(
                settings, "planning_unavailable", self._map_planner_code(err.code), calculated_at,
                entry=entry, price_snapshot=area_snapshot, error_code=err.code,
            )
        except Exception as err:  # noqa: BLE001 - unexpected, and never fatal to the entry
            failure = (type(err).__name__, str(err), replace(plan_request, now=_FAILURE_CLOCK))
            log = _LOGGER.debug if preview or failure == self._last_failure else _LOGGER.warning
            if not preview:
                self._last_failure = failure
            log("Auto preview calculation failed: %s: %s", failure[0], failure[1])
            return self._fresh_snapshot(
                settings, "error", "unexpected_failure", calculated_at,
                entry=entry, price_snapshot=area_snapshot,
            )
        if not preview:
            self._last_failure = None
        result, under_facts = await self._plan_under_soft_level(plan_request, result, preview=preview)

        if not result.has_plan:
            return self._fresh_snapshot(
                settings, "planning_unavailable", self._map_planner_code(result.reason or ""), calculated_at,
                entry=entry, price_snapshot=area_snapshot, proposal=result,
            )
        if self._stops_at_need(settings, resolved, result, energy_kwh):
            # The count ends the charge at the need: the plan says the need and its share of the last slot.
            result = ending_at_need(result)
        state: AutoState = "proposal_unpriced" if result.unpriced else "proposal_ready"
        reason: AutoReason = "unpriced" if result.unpriced else "ready"
        if wait_facts.get("price_wait_action") == "buy_now":
            reason = "buying_before_publication"
        elif wait_facts.get("price_wait_action") == "guarantee":
            reason = "charging_without_prices"
        snapshot = self._fresh_snapshot(
            settings, state, reason, calculated_at, entry=entry, price_snapshot=area_snapshot,
            proposal=result, attempt=attempt, planned_vehicle_id=resolved.vehicle_id, **wait_facts,
        )
        if result.short_of_deadline:
            # Best effort: the departure leaves too little time for the need, so every slot up to it is
            # planned and charged. A warning, not a refusal; the status says what the car will reach.
            snapshot = replace(snapshot, expected_soc_percent=expected_soc_percent(resolved, result.delivered_kwh))
        if not preview and not await self._persist_proposal(settings, snapshot):
            # A proposal whose summary could not be saved is shown with a stable code and installed by
            # nobody. The code is the fact; the exception text is not.
            failed = replace(snapshot, last_error_code="proposal_not_saved")
            self._publish(failed, force=True)
            return failed
        if not preview:
            if under_facts is None:
                await self._plan_demand_shadow(plan_request, result)
            else:
                self._demand_shadow = under_facts
        return snapshot

    async def _catch_up_snapshot(
        self,
        settings: AutoSettings,
        resolved: _EnergyResolution | AutoSnapshot,
        calculated_at: datetime,
        entry: AreaEntry,
        area_snapshot: Any,
        fiscal: FiscalChoice,
        attempt: int,
        energy: dict[str, Any],
    ) -> AutoSnapshot | None:
        """While a catch-up after a missed departure runs (`execution/catch_up.py`), its plan: one period from the
        departure to its end at the charge's full current, whatever the price; `None` when none runs, and the plan for
        the next departure is made as ever. Settled first (`_settle_catch_up`): its ends are seen here. One that ended
        short of the need stays in `energy` for the status until the unplug."""
        record = await self._settle_catch_up(settings, resolved, calculated_at)
        if record is None:
            return None
        if not record.running(calculated_at):
            energy["catch_up"] = record
            return None
        if settings.amps is None:
            return None
        documents = tuple(
            day.document
            for day in (area_snapshot.today_snapshot, area_snapshot.tomorrow_snapshot)
            if day.document is not None
        )
        power = capped_power_kw(
            settings.amps,
            effective_phases(self._hass, self._entry_id),
            voltage_between_phases_v(self._hass, self._entry_id),
            self._plan_power_cap_kw(settings),
        )
        proposal = catch_up_rules.plan_result(
            record,
            now=calculated_at,
            documents=documents,
            area_id=entry.id,
            tz=entry.tz,
            currency=entry.currency,
            major_unit=entry.major_unit,
            minor_unit=entry.minor_unit,
            fiscal=fiscal,
            power_kw=power,
            consumption_kwh_per_10km=self._consumption_for(settings),
        )
        snapshot = self._fresh_snapshot(
            settings,
            "proposal_unpriced" if proposal.unpriced else "proposal_ready",
            "unpriced" if proposal.unpriced else "ready",
            calculated_at,
            entry=entry,
            price_snapshot=area_snapshot,
            proposal=proposal,
            attempt=attempt,
            planned_vehicle_id=resolved.vehicle_id if isinstance(resolved, _EnergyResolution) else None,
        )
        # The plan's deadline is the catch-up's own end: a top-off after its period never runs past it.
        energy["departure_at"] = record.until
        energy["catch_up"] = record
        if isinstance(resolved, _EnergyResolution) and resolved.basis is not None:
            # The next departure's count, as ever: what it delivers counts toward the catch-up and the next departure
            # alike. The battery's room stays out: it is not what the catch-up's plan is for.
            energy.update(
                energy_basis=resolved.basis,
                remaining_kwh=resolved.kwh if resolved.uncapped_kwh is None else resolved.uncapped_kwh,
                delivered_kwh=resolved.delivered_kwh,
            )
        # Its end, planned again: the plan for the next departure takes over then.
        self._arm_wake(record.end)
        if not await self._persist_proposal(settings, snapshot):
            failed = replace(snapshot, last_error_code="proposal_not_saved")
            self._publish(failed, force=True)
            return failed
        return snapshot

    async def _settle_catch_up(
        self, settings: AutoSettings, resolved: _EnergyResolution | AutoSnapshot, now: datetime
    ) -> CatchUp | None:
        """The saved catch-up as it stands now, ended where one of its ends has come: the car unplugged, a person's
        pause or Stop (Auto paused), its need met (the target reached by the plan's rule, a target's stop since the
        departure, or the energy delivered by the count), or its end. One that reaches its end short of the need is kept
        as ended short (the status says so) until the unplug, the need reads met or another departure passes; every
        other end drops it. Saved when it changed."""
        record = self._store.catch_up(self._entry_id)
        if record is None:
            return None
        controller = None if self._executor is None else self._executor.controller
        drop = controller is None or controller.known_connected is False
        met = False if drop else self._catch_up_met(record, settings, resolved)
        updated: CatchUp | None = record
        if drop or met:
            updated = None
        elif record.ended is None:
            if self._store.settings(self._entry_id).pause.admitted:
                updated = None
            elif now >= record.end:
                level, delivered = self._catch_up_reached(record, settings, resolved)
                updated = (
                    None if level is None and delivered is None
                    else record.ended_short(level_percent=level, delivered_kwh=delivered)
                )
        if updated == record:
            return record
        if updated is None:
            await self._store.async_update(self._entry_id, clear_catch_up=True)
            _LOGGER.info("SpotNav charger %s: the charge after the missed departure is over", self._entry_id)
        else:
            await self._store.async_update(self._entry_id, catch_up=updated)
            _LOGGER.info(
                "SpotNav charger %s: the charge after the missed departure reached its end short of the need",
                self._entry_id,
            )
        return updated

    def _catch_up_met(
        self, record: CatchUp, settings: AutoSettings, resolved: _EnergyResolution | AutoSnapshot
    ) -> bool:
        """Whether a catch-up's need is met now: a target read reached by the plan's rule, nothing left to charge, or a
        target's stop since the departure; an energy need delivered by the count since the departure, or under "Fill"
        the car read full at its own limit."""
        if isinstance(resolved, AutoSnapshot) and resolved.state == "nothing_to_charge":
            return resolved.reason != "waiting_for_vehicle_update"
        if record.energy_need:
            if settings.driver == DRIVER_MANUAL_KWH and settings.fill_to_limit and self._car_full_under_fill(settings):
                return True
            delivered = None if isinstance(resolved, AutoSnapshot) else resolved.delivered_kwh
            if delivered is None or isinstance(resolved, AutoSnapshot) or resolved.basis != "register":
                return False
            return delivered >= record.short_kwh - catch_up_rules.EPSILON_KWH
        controller = None if self._executor is None else self._executor.controller
        stopped = None if controller is None else target_stop_time(controller.target_stop_record)
        if stopped is not None and stopped >= record.departure:
            return True
        facts = None if self._vehicle_reader is None else self._vehicle_reader(settings.target.vehicle_id or "")
        if facts is None or facts.soc_percent is None or record.target_percent is None:
            return False
        return car_ended_full_percent(
            facts.soc_percent,
            estimated=facts.soc_estimated,
            target_soc_percent=record.target_percent,
            vehicle_max_percent=self._target_ceiling(facts, record.target_percent),
        )

    def _catch_up_reached(
        self, record: CatchUp, settings: AutoSettings, resolved: _EnergyResolution | AutoSnapshot
    ) -> tuple[float | None, float | None]:
        """Where a catch-up that reached its end short of the need ended: the car's level for a target, the energy
        delivered toward the missed departure for an energy need; `(None, None)` when nothing says."""
        if record.energy_need:
            if isinstance(resolved, AutoSnapshot) or resolved.delivered_kwh is None or resolved.basis != "register":
                return None, None
            return None, record.requested_kwh - record.short_kwh + resolved.delivered_kwh
        facts = None if self._vehicle_reader is None else self._vehicle_reader(settings.target.vehicle_id or "")
        return (None if facts is None else facts.soc_percent), None

    async def _async_end_catch_up(self, *, need_met: bool) -> None:
        """End a running catch-up from outside a calculation (an unplug, a person's pause or Stop, its energy delivered):
        the record is dropped, and a delivered need ends the plan's charge as any met need does. The next calculation
        plans for the next departure."""
        record = self._store.catch_up(self._entry_id)
        if record is None or self._shutdown:
            return
        try:
            await self._store.async_update(self._entry_id, clear_catch_up=True)
        except Exception as err:  # noqa: BLE001 - the next calculation settles it again
            _LOGGER.warning("Ending the charge after a missed departure failed: %s", type(err).__name__)
            return
        _LOGGER.info("SpotNav charger %s: the charge after the missed departure is over", self._entry_id)
        if need_met and self._executor is not None and self._executor.applied is not None:
            try:
                await self._executor.async_end_plan_need_met()
            except Exception as err:  # noqa: BLE001 - reported; the next calculation ends it
                _LOGGER.warning("Ending a plan whose energy is delivered failed: %s", type(err).__name__)

    async def _async_catch_up_delivered(self) -> None:
        try:
            await self._async_end_catch_up(need_met=True)
            await self.async_recalculate()
        finally:
            self._catch_up_ending = False

    async def _plan_under_soft_level(
        self, request: PlanRequest, result: PlanResult, *, preview: bool
    ) -> tuple[PlanResult, dict[str, Any] | None]:
        """Where the site's don't add acts (`SiteDemandCeiling.acting`), the plan in force is the car's plan under the
        soft level (`car_demand.plan_under_ceiling`, plan power_tariff_3_1_design §5 item 4): per hour the room under
        S_h less the house's expected load and the other cars' plans, the least raise of the ceiling where it would
        miss its departure. The unpriced plan becomes the shadow (`_demand_shadow`, `in_force` its figures). `(result,
        None)` as it was where don't add does not act, no hour is priced, or the plan fails; never raises."""
        if not preview:
            self.planned_under_soft = False
        if not result.has_plan or result.unpriced:
            return result, None
        try:
            planned, facts = await self._plan_under_soft_level_unguarded(request, result, preview=preview)
        except Exception:  # noqa: BLE001 - the plan without the ceiling stands
            if not self._soft_level_warned:
                self._soft_level_warned = True
                _LOGGER.warning(
                    "SpotNav charger %s: the car's plan under the soft level failed; the plan without the demand"
                    " charge stands", self._entry_id, exc_info=True,
                )
            else:
                _LOGGER.debug("SpotNav car plan under the soft level failed", exc_info=True)
            if not preview:
                self.planned_under_soft = False
            return result, None
        return planned, facts

    async def _plan_under_soft_level_unguarded(
        self, request: PlanRequest, result: PlanResult, *, preview: bool
    ) -> tuple[PlanResult, dict[str, Any] | None]:
        """`_plan_under_soft_level` without its guard: may raise."""
        site = site_controller_for_charger(self._hass, self._entry_id)
        ceiling = None if site is None else getattr(site, "demand_ceiling", None)
        if site is None or ceiling is None or not getattr(ceiling, "acting", False):
            return result, None
        inputs = ceiling.car_inputs(self._entry_id, request.now)
        if inputs is None:
            return result, None
        under = await self._hass.async_add_executor_job(
            plan_under_ceiling, request, inputs, site.plan_minimum_kw(self._entry_id)
        )
        if under is None or not under.result.has_plan or under.result.per_hour_caps_dropped:
            return result, None
        if under.result.short_of_deadline and not result.short_of_deadline:
            # Never a plan that misses a departure the plan without the ceiling meets.
            return result, None
        facts = {**shadow_facts(under, result, inputs), "made_at": request.now.isoformat(), "acting": True}
        if not preview:
            key = (tuple(map(tuple, facts["periods"])), facts["raise_kw"], facts["demand_cost"], "acting")
            if key != self._demand_logged:
                self._demand_logged = key
                site._log_target(self._entry_id, "demand_car", **facts)  # noqa: SLF001 - the site's own debug log
            self.planned_under_soft = True
        return under.result, facts

    async def _plan_demand_shadow(self, request: PlanRequest, result: PlanResult) -> None:
        """Plan the car once more under the site's soft demand ceiling, in shadow (`car_demand.py`, plan
        v3_power_tariff step 6): kept for the diagnostics and written to the site's change log when it changes. The
        plan in force is not touched; nothing here raises.

        Its up to `2 + car_demand.RAISE_STEPS` planner runs are made again only when the plan in force or its ceiling
        moved, and while only the ceiling moved at most once per `DEMAND_SHADOW_MIN_AGE`; unchanged, it is kept up to
        `DEMAND_SHADOW_MAX_AGE`."""
        site = site_controller_for_charger(self._hass, self._entry_id)
        ceiling = None if site is None else getattr(site, "demand_ceiling", None)
        if site is None or ceiling is None:
            self._demand_shadow = self._demand_made = None
            return
        plan_key = (result.periods, result.delivered_kwh, request.departure, request.departure_date)
        made = self._demand_made
        if made is not None and made[1] == plan_key and request.now - made[0] < DEMAND_SHADOW_MIN_AGE:
            return
        inputs = ceiling.car_inputs(self._entry_id, request.now)
        if inputs is None:
            self._demand_shadow = self._demand_made = None
            return
        inputs_key = _ceiling_key(inputs)
        if made is not None and made[1:] == (plan_key, inputs_key) and request.now - made[0] < DEMAND_SHADOW_MAX_AGE:
            return
        self._demand_made = (request.now, plan_key, inputs_key)
        try:
            shadow = await self._hass.async_add_executor_job(
                plan_under_ceiling, request, inputs, site.plan_minimum_kw(self._entry_id)
            )
            facts = None if shadow is None else shadow_facts(shadow, result, inputs)
        except Exception:  # noqa: BLE001 - a shadow plan never disturbs the plan in force
            _LOGGER.debug("SpotNav car plan under the demand ceiling failed", exc_info=True)
            self._demand_shadow = {"reason": "failed"}
            return
        if facts is None:
            self._demand_shadow = None
            return
        self._demand_shadow = {**facts, "made_at": request.now.isoformat()}
        key = (
            tuple(map(tuple, facts["periods"])),
            facts["raise_kw"],
            facts["demand_cost"],
            facts["in_force"]["demand_cost"],
        )
        if key != self._demand_logged:
            self._demand_logged = key
            site._log_target(self._entry_id, "demand_car", **facts)  # noqa: SLF001 - the site's own debug log

    def daily_departure(self) -> time | None:
        """The daily departure set for this charger's car (area-local wall time), `None` without one or with a
        dated one."""
        settings = self._store.settings(self._entry_id)
        if not settings.departure_enabled or settings.departure_date is not None:
            return None
        return settings.departure

    async def _plan_in_executor(self, request: PlanRequest) -> PlanResult:
        """`calculate_plan` in the executor: a search with per-hour caps can take a noticeable part of a second."""
        return await self._hass.async_add_executor_job(calculate_plan, request)

    def _stops_at_need(
        self, settings: AutoSettings, resolved: _EnergyResolution, result: PlanResult, need_kwh: float
    ) -> bool:
        """Whether this plan's charge stops once its need is delivered (`_on_energy_reading`): a manual kWh need
        counted with an energy register (the charger's own, or the energy integrated from a power sensor), planned
        whole by the cheapest strategy. Not a target (the level stops it), not hybrid (part of the need is
        the sun's), not a need the car ends itself when full (`room_limited`), not one counted from a power sensor
        that reports nothing, and not a purchase of only the part that cannot wait for prices (`must_buy_kwh`),
        which the count does not end."""
        return (
            settings.driver != DRIVER_TARGET_SOC
            and settings.strategy != STRATEGY_HYBRID
            and not resolved.room_limited
            and self._energy_register_entity_id() is not None
            and self._executor is not None
            and self._executor.controller.energy_count_reports()
            and abs(result.requested_kwh - need_kwh) <= price_wait.EPSILON_KWH
        )

    async def _plan_while_prices_are_missing(
        self,
        request: PlanRequest,
        refusal: PlanResult,
        entry: AreaEntry,
        calculated_at: datetime,
        *,
        preview: bool = False,
    ) -> tuple[PlanResult, dict[str, Any], tuple[AutoState, AutoReason] | None] | None:
        """The window needs prices nobody has published yet: wait, buy what cannot wait, or charge.

        `None` when the price gap is not the problem. Otherwise `(result, facts, early)`: `early` is a
        `(state, reason)` for the wait (no plan), or `None` when `result` is a plan to install.
        The decision is `price_wait.decide`; this feeds it and arms the wake-up.
        """
        gap = price_gap(request)
        if gap is None:
            return None
        publication_at = expected_publication(entry, gap.missing_from)
        if gap.short:
            # The need does not fit before the departure at all: nothing is waited for or picked by
            # price, every slot up to the departure is charged now (best effort).
            return (
                plan_unpriced(request),
                {
                    "wait_rule": "implicit",
                    "price_wait_action": "guarantee",
                    "publication_at": publication_at,
                    "must_buy_kwh": request.requested_kwh,
                },
                None,
            )
        max_kw = request.planned_kw
        decision = price_wait.decide(
            now=calculated_at,
            deadline=gap.deadline,
            need_kwh=request.full_power_kwh,
            max_charge_kw=max_kw,
            known=tuple(
                price_wait.KnownInterval(
                    start=slot.start,
                    end=slot.start + timedelta(minutes=15),
                    price=slot.local_major_per_kwh,
                )
                for slot in gap.known
            ),
            publication_at=publication_at,
        )
        # A replan is also owed when the guarantee falls due (the latest safe start less one slot).
        if not preview:
            self._arm_wake(decision.act_by)
        facts: dict[str, Any] = {
            "wait_rule": "implicit",
            "price_wait_action": {"wait": "waiting", "buy_now": "buy_now", "guarantee": "guarantee"}[
                decision.action
            ],
            "publication_at": decision.publication_at,
            "must_buy_kwh": decision.must_buy_kwh,
        }
        if decision.action == "wait":
            return (refusal, facts, ("waiting_for_publication", "publication_pending"))
        if decision.action == "buy_now":
            bought = await self._plan_in_executor(
                replace(request.first_part(decision.must_buy_kwh), window_end=decision.window_end)
            )
            if bought.has_plan:
                return (bought, facts, None)
            # The cheapest known slots could not even hold the purchase (period limit or a hole):
            # falling back to charging now keeps the deadline, which is the one promise.
            facts["price_wait_action"] = "guarantee"
            facts["must_buy_kwh"] = request.requested_kwh
        return (plan_unpriced(request), facts, None)

    async def _plan_departure_by_history(
        self,
        request: PlanRequest,
        refusal: PlanResult,
        entry: AreaEntry,
        calculated_at: datetime,
        *,
        preview: bool = False,
    ) -> tuple[PlanResult, dict[str, Any], tuple[AutoState, AutoReason] | None] | None:
        """A departure (dated or daily) whose window runs past the last published price.

        A daily departure takes this path too (its deadline tomorrow morning is partly unpriced before the
        afternoon publication), but only with a usable profile: without one it returns `None` and the
        implicit rule (`_plan_while_prices_are_missing`) decides exactly as it always did. A dated departure
        without a profile plans on `known`.

        Same answer shape as `_plan_while_prices_are_missing`, which this falls back to (`None`) whenever the
        published intervals cannot hold the whole need. Otherwise:

        1. `known`: the cheapest placement of the whole need in published intervals.
        2. With a usable history profile, `history_wait.evaluate` weighs it against what the unpublished hours
           usually cost. A clear saving (beyond one standard deviation) argues for waiting, and then
           `price_wait.decide` judges whether that is safe: nothing is planned (`wait`) or only what cannot
           wait is bought (`buy_now`), exactly the daily rule.
        3. Everything else (no profile, no clear saving, waiting not safe) installs `known`. Prices only ever
           add intervals, so the next publication can only improve it, and every publication replans.
        """
        gap = price_gap(request)
        if gap is None:
            return None
        known = await self._plan_in_executor(replace(request, window_end=gap.missing_from))
        if not known.has_plan:
            return None
        profile = await self._manager.async_profile(request.area_id)
        decision = history_wait.evaluate(request, gap, known, profile)
        if request.departure_date is None:
            return await self._daily_by_history(request, refusal, entry, calculated_at, known, decision, preview=preview)
        facts: dict[str, Any] = {"history": decision, "wait_rule": "history"}
        if decision.outcome != "wait":
            return (known, facts, None)

        waited = price_wait.decide(
            now=calculated_at,
            deadline=gap.deadline,
            need_kwh=request.full_power_kwh,
            max_charge_kw=request.planned_kw,
            known=tuple(
                price_wait.KnownInterval(
                    start=slot.start,
                    end=slot.start + timedelta(minutes=15),
                    price=slot.local_major_per_kwh,
                )
                for slot in gap.known
            ),
            publication_at=expected_publication(entry, gap.missing_from),
        )
        if waited.action == "guarantee":
            # Waiting would miss the deadline: the published plan stands, the price given up is only the hope.
            return (known, {"history": history_wait.unsafe(decision), "wait_rule": "history"}, None)
        # A replan is also owed when waiting stops being safe (the latest safe start less one slot).
        if not preview:
            self._arm_wake(waited.act_by)
        facts.update(
            price_wait_action="waiting" if waited.action == "wait" else "buy_now",
            publication_at=waited.publication_at,
            must_buy_kwh=waited.must_buy_kwh,
        )
        if waited.action == "wait":
            return (refusal, facts, ("waiting_for_publication", "waiting_for_history"))
        bought = await self._plan_in_executor(
            replace(request.first_part(waited.must_buy_kwh), window_end=waited.window_end)
        )
        if bought.has_plan:
            return (bought, facts, None)
        # The cheapest published slots could not hold even the part that cannot wait: install the whole plan.
        return (known, {"history": history_wait.unsafe(decision), "wait_rule": "history"}, None)

    async def _daily_by_history(
        self,
        request: PlanRequest,
        refusal: PlanResult,
        entry: AreaEntry,
        calculated_at: datetime,
        known: PlanResult,
        decision: history_wait.HistoryDecision,
        *,
        preview: bool = False,
    ) -> tuple[PlanResult, dict[str, Any], tuple[AutoState, AutoReason] | None] | None:
        """A daily departure: the implicit rule stands unless history says something definite.

        Waiting for the publication is nearly free, so history may only (1) explain a wait the implicit rule
        makes anyway (the unpublished hours are clearly cheaper), or (2) end it: the published hours are
        clearly cheaper than the expected unpublished ones, so the published plan is installed. Anything
        else (flat, no profile) returns `None`: the implicit rule, bit for bit.
        """
        if decision.known_cheaper:
            return (known, {"history": decision, "wait_rule": "history"}, None)
        if decision.outcome != "wait":
            return None
        implicit = await self._plan_while_prices_are_missing(request, refusal, entry, calculated_at, preview=preview)
        if implicit is None:
            return None
        result, facts, early = implicit
        if early is not None and early[1] == "publication_pending":
            facts = {**facts, "history": decision, "wait_rule": "history"}
            return (result, facts, ("waiting_for_publication", "waiting_for_history"))
        return implicit

    def _arm_wake(self, when: datetime) -> None:
        """Replan at `when` (the latest safe start), replacing any earlier appointment."""
        self._cancel_wake()
        if self._shutdown:
            return
        generation = self._generation
        target = when.astimezone(timezone.utc) + timedelta(seconds=1)
        if target <= self._now():
            return  # already due: this very calculation is the one that acts on it

        @callback
        def wake(_now: datetime) -> None:
            # A plain callback, with the calculation as a task, as in `_subscribe_for`.
            self._wake_cancel = None
            self._hass.async_create_task(self._on_area_changed(generation))

        self._wake_cancel = self._manager.schedule_at(target, wake)

    def _cancel_wake(self) -> None:
        if self._wake_cancel is not None:
            self._wake_cancel()
            self._wake_cancel = None

    def _wiring(self, settings: AutoSettings) -> Wiring | None:
        """What a learned power is valid for now: the charge's phases, the voltage between phases and the current."""
        if not settings.amps:
            return None
        return Wiring(
            phases=effective_phases(self._hass, self._entry_id),
            voltage_v=voltage_between_phases_v(self._hass, self._entry_id),
            amps=settings.amps,
        )

    def _learned_power(self, settings: AutoSettings) -> LearnedPower:
        """What is learned of the power of the car this charger plans for (else of the charger), on today's wiring:
        bounded to [the power at the least current, the planned power], and `cap_kw` only once trusted."""
        vehicle_id = resolved_vehicle_id(self._hass, self._entry_id)
        subject = subject_for(vehicle_id)
        wiring = self._wiring(settings)
        if self._learned is None or wiring is None or is_guest(settings):
            # Nothing is known of a guest car: not the charger's either, which was learned of the household's.
            return LearnedPower(subject=subject, kw=None, minutes=0.0, sessions=0, trusted=False)
        low_kw, high_kw = self._power_bounds(settings, wiring, vehicle_id)
        return self._learned.power(subject, wiring, low_kw, high_kw)

    def _power_bounds(self, settings: AutoSettings, wiring: Wiring, vehicle_id: str | None) -> tuple[float, float]:
        """What a learned power is bounded to: the power at the charger's least current, and the planned power."""
        high_kw, low_w = hybrid_execution.charge_power_limits(self._hass, self._entry_id, settings)
        low_kw = low_w / 1000.0
        if wiring.phases == 3 and (vehicle_id is None or stored_properties(self._hass, vehicle_id).onboard_phases is None):
            # The car's onboard phases are not known (planning takes three until told): a one-phase car on three-phase
            # wiring draws the least current on one phase, so the floor is that.
            low_kw /= 3
        return low_kw, high_kw

    def _session_limit_kw(self, settings: AutoSettings) -> float | None:
        """The car's own limit seen in the plug-in in progress (`planning/car_limit.py`), bounded as a learned power
        is, or `None`."""
        wiring = self._wiring(settings)
        if self._learned is None or self._executor is None or wiring is None or is_guest(settings):
            return None
        vehicle_id = resolved_vehicle_id(self._hass, self._entry_id)
        controller = self._executor.controller
        plan = controller.plan
        now = self._now()
        # The same day the limit was kept under (`_check_car_limit`: the open window's start), so a window that
        # runs past midnight finds it for a charger that reports no plug-in.
        at = next((start for start, end in plan.windows if start <= now < end), now) if plan is not None else now
        session = self._learning_session(controller, plan, at)
        low_kw, high_kw = self._power_bounds(settings, wiring, vehicle_id)
        return self._learned.session_limit_kw(subject_for(vehicle_id), wiring, session, low_kw, high_kw)

    def import_target_shortfall_kwh(self) -> float:
        """How far the running window is behind its plan (`PlanWatch.shortfall_kwh`): what a hold made the car miss of
        it so far, which the site's import target counts beside what the plan still expects."""
        return self._watch.shortfall_kwh()

    def _plan_power_cap_kw(self, settings: AutoSettings) -> float | None:
        """The most power a plan counts on: what is learned of the car (`_learned_power`), or the car's own limit seen
        in this plug-in when there is one (`_session_limit_kw`: what it draws now, never less), and no more than the
        site's import target leaves it (`SiteCapacityController.import_target_plan_kw`), so a held hour is planned as
        held and the plan buys the hours it needs for that instead of finding out at each window's end."""
        learned = self._learned_power(settings).cap_kw
        now_limit = self._session_limit_kw(settings)
        if now_limit is not None:
            learned = now_limit
        site = site_controller_for_charger(self._hass, self._entry_id)
        target = None if site is None else site.import_target_plan_kw(self._entry_id)
        if target is None:
            return learned
        return target if learned is None else min(learned, target)

    def _plan_power_caps_by_hour(self, settings: AutoSettings) -> dict[datetime, float] | None:
        """Per hour, what `_plan_power_cap_kw` is with the house's expected load in that hour
        (`SiteCapacityController.import_target_plan_kw_by_hour`): the import target's per hour, and no more than what is
        learned of the car. `None` without a forecast or a target that holds this charger's plan: the plan then counts
        on `_plan_power_cap_kw` in every hour, as before."""
        site = site_controller_for_charger(self._hass, self._entry_id)
        by_hour = None if site is None else site.import_target_plan_kw_by_hour(self._entry_id)
        if not by_hour:
            return None
        learned = self._learned_power(settings).cap_kw
        return {start: kw if learned is None else min(learned, kw) for start, kw in by_hour.items()}

    def plan_watch_facts(self) -> dict[str, Any]:
        """The diagnostics' view: the last behind-plan check and the learned power the plan counts on."""
        settings = self._effective(self._store.settings(self._entry_id))
        check = self._watch.last_check
        learned = self._learned_power(settings)
        # Read without a reading of the car's level (which would move the estimate's anchor): the planned car and
        # its battery size only.
        vehicle_id = resolved_vehicle_id(self._hass, self._entry_id)
        data = charger_data(self._hass, self._entry_id)
        reader = None if data is None else data.soc_reader
        capacity = None if reader is None or vehicle_id is None else reader.capacity_kwh(vehicle_id)
        energy = self.learned_energy(vehicle_id, capacity)
        anchor = None if self._learned_energy is None else self._learned_energy.anchor
        session_limit = self._session_limit_kw(settings)
        measure = self._limit_watch.last_measure
        return {
            "behind_check": None if check is None else check.as_dict(),
            "learned_power": {**learned.as_dict(), "planned_with": learned.cap_kw is not None},
            "car_limit": {
                "session_kw": None if session_limit is None else round(session_limit, 3),
                "last_measure": None if measure is None else measure.as_dict(),
            },
            "learned_energy": {
                **energy.as_dict(),
                # The need counts on it: trusted, for a target (a fixed amount is never changed by it).
                "used": energy.trusted and settings.driver == DRIVER_TARGET_SOC,
                # The battery size it stands in for while nobody states one (`learned_energy.learned_capacity_kwh`).
                "learned_capacity_kwh": (
                    None if (size := learned_capacity_kwh(energy, capacity)) is None else round(size, 1)
                ),
                "stretch_start": None if anchor is None else {
                    "soc_percent": anchor.soc_percent, "at": anchor.at.isoformat(), "kwh": round(anchor.kwh, 3),
                },
            },
            # The plan under the site's soft demand ceiling, in shadow (`car_demand.py`).
            "demand_shadow": self._demand_shadow,
        }

    def _learned_energy_for(self, facts: LiveVehicleFacts | None, *, drop: bool = False) -> LearnedEnergy:
        """What is learned of the wall kWh per percent of the car the level is read from, when that is the car this
        charger plans for (`learned_energy.py`); nothing otherwise."""
        if facts is None:
            return NOTHING_LEARNED
        return self.learned_energy(facts.vehicle_id, facts.reported_capacity_kwh, drop=drop)

    def learned_energy(
        self, vehicle_id: str | None, capacity_kwh: float | None, *, drop: bool = False
    ) -> LearnedEnergy:
        """What is learned of `vehicle_id`'s wall kWh per percent at this charger, checked against `capacity_kwh`,
        when it is the car this charger plans for; nothing otherwise. The dashboard reads the same figure
        (`learned_energy.target_need`)."""
        if self._learned_energy is None or not vehicle_id:
            return NOTHING_LEARNED
        if vehicle_id != resolved_vehicle_id(self._hass, self._entry_id):
            return NOTHING_LEARNED
        return self._learned_energy.learned(vehicle_id, capacity_kwh, drop=drop)

    def learned_battery_kwh(self, vehicle_id: str | None) -> float | None:
        """The battery size learned for `vehicle_id` at this charger, for when nobody states one
        (`learned_energy.learned_capacity_kwh`): the settings' hint, whichever car this charger plans for."""
        if self._learned_energy is None or not vehicle_id:
            return None
        return learned_capacity_kwh(self._learned_energy.learned(vehicle_id, None), None)

    def _arm_watch(self) -> None:
        """Keep the one appointment to look at the plan's windows (`plan_watch.next_check_at`): an earlier one is
        kept, so calculations that come often never push the check away."""
        if self._shutdown or self._executor is None:
            return
        plan = self._executor.controller.plan
        try:
            windows = plan.windows if plan is not None and plan.auto_owned else []
        except (TypeError, ValueError):
            windows = []
        now = self._now()
        when = next_check_at(now, self._watch, windows)
        if when is None:
            return
        if self._watch_cancel is not None and self._watch_due is not None and now < self._watch_due <= when:
            return
        self._cancel_watch()
        self._watch_due = when
        self._watch_cancel = self._manager.schedule_at(when, self._on_watch_due)

    def _create_entry_task(self, target: Coroutine[Any, Any, Any], name: str) -> None:
        """Run `target` as a task of this charger's config entry (waited for on unload), else of Home Assistant."""
        entry = self._hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            self._hass.async_create_task(target, name)
        else:
            entry.async_create_task(self._hass, target, name)

    def _cancel_watch(self) -> None:
        if self._watch_cancel is not None:
            self._watch_cancel()
        self._watch_cancel = None
        self._watch_due = None

    @callback
    def _on_watch_due(self, _now: datetime) -> None:
        self._watch_cancel = None
        self._watch_due = None
        if self._shutdown:
            return
        decision = None
        self._no_draw_due = None
        try:
            decision = self._check_plan()
        except Exception:  # noqa: BLE001 - a look at the plan is a convenience, never a failure
            _LOGGER.debug("Checking the plan's progress failed", exc_info=True)
        due = self._take_no_draw_due()
        if due is not None and decision != DECISION_CAR_LIMIT:
            # The window drew nothing on a level read before it: the car is asked for its level first, and the plan
            # is made again with what it reads (in place of a behind-plan replan of this look).
            vehicle_id, occasion = due
            self._no_draw_asked = occasion
            self._reading_awaited = True
            _LOGGER.info(
                "SpotNav charger %s: the car drew nothing in the plan's window on a level read before it: asking it "
                "for its level before planning again",
                self._entry_id,
            )
            # In the background: a wake may take minutes, and nothing waits for it (Home Assistant's own unload
            # cancels it).
            entry = self._hass.config_entries.async_get_entry(self._entry_id)
            target = self._async_read_then_replan(vehicle_id, occasion)
            if entry is None:
                self._hass.async_create_background_task(target, "no-draw reading")
            else:
                entry.async_create_background_task(self._hass, target, "no-draw reading")
            decision = None
        if decision == DECISION_CAR_LIMIT:
            measure = self._limit_watch.last_measure
            _LOGGER.info(
                "SpotNav charger %s: the car takes %s kW where %s kW is offered: planning again with what it takes",
                self._entry_id,
                None if measure is None else round(measure.drawn_kw, 2),
                None if measure is None else round(measure.offered_kw, 2),
            )
            self._create_entry_task(self._async_replan_behind(rebase=True), "car limit replan")
        elif decision is not None:
            check = self._watch.last_check
            # Said once per window; a car that keeps falling behind is not news each time.
            tell = check is None or self._watch.tell((check.window_start, check.window_end))
            (_LOGGER.info if tell else _LOGGER.debug)(
                "SpotNav charger %s: the charge is behind its plan (%s kWh of %s expected): planning again%s",
                self._entry_id,
                None if check is None or check.delivered_kwh is None else round(check.delivered_kwh, 2),
                None if check is None else round(check.expected_kwh, 2),
                " after the window" if decision == DECISION_END_REPLAN else "",
            )
            self._create_entry_task(self._async_replan_behind(), "behind-plan replan")
        self._arm_watch()

    def _take_no_draw_due(self) -> tuple[str, str] | None:
        """The car and occasion the last look found due for a reading (`_look_for_no_draw`), taken once."""
        due, self._no_draw_due = self._no_draw_due, None
        return due

    @property
    def reading_awaited(self) -> bool:
        """Whether the car was asked for its level after a window it drew nothing in, and the plan made again with
        it has not yet been calculated (`no_draw_wake.py`)."""
        return self._reading_awaited

    async def _async_read_then_replan(self, vehicle_id: str, occasion: str) -> None:
        """Ask the car for its level (a wake when it may be, `vehicle_refresh.async_ask_vehicle_update`), then plan
        again with what was read, and tell the listeners the wait is over."""
        try:
            # Never raises (`async_ask_vehicle_update`): a re-read or a wake that fails is only noted.
            if self._reading_wake is not None:
                await self._reading_wake(vehicle_id, occasion)
        finally:
            self._reading_awaited = False
        if self._shutdown:
            return
        await self._async_replan_behind()
        # The notifier held a stop or a risk on the stale level meanwhile: it looks again, whatever the plan became.
        if self._snapshot is not None:
            for listener in list(self._listeners):
                self._deliver(listener, self._snapshot)

    async def _async_replan_behind(self, *, rebase: bool = False) -> None:
        """Plan the rest again for a charge behind its plan, and tell the watch whether that moved the windows (one
        that moved nothing waits longer before the next). `rebase`: the plan was made again with the power the car
        takes, and the window in progress is judged against that from now on."""
        before = self._proposal_periods()
        await self.async_recalculate()
        self._watch.note_replan_result(self._proposal_periods() != before)
        proposal = None if self._snapshot is None else self._snapshot.proposal
        if rebase and proposal is not None and proposal.has_plan and proposal.power_kw > 0:
            self._watch.rebase(proposal.power_kw, proposal.need_met_at)

    def _proposal_periods(self) -> tuple[tuple[datetime, datetime], ...] | None:
        proposal = None if self._snapshot is None else self._snapshot.proposal
        return None if proposal is None or not proposal.has_plan else tuple(proposal.periods)

    def _check_plan(self) -> str | None:
        """One look at the installed plan: the behind-plan rule (`PlanWatch`) and one sample for the learned power."""
        assert self._executor is not None
        controller = self._executor.controller
        settings = self._effective(self._store.settings(self._entry_id))
        now = self._now()
        plan = controller.plan
        window: tuple[datetime, datetime] | None = None
        if (
            plan is not None
            and plan.auto_owned
            and settings.strategy != STRATEGY_SOLAR
            and not self._executor.paused
        ):
            window = next(((start, end) for start, end in plan.windows if start <= now < end), None)
        reading = self._read_energy_register()
        entity_id = self._energy_register_entity_id()
        state = None if entity_id is None else self._hass.states.get(entity_id)
        # When the register last posted: a changed value, or the same one written again.
        reading_at = None if state is None or reading is None else max(state.last_changed, state.last_reported)
        amps = plan.amps if plan is not None else settings.amps or 0
        held = self._held_by_spotnav(controller, amps)
        car_ended_at = controller.car_ended_at
        car_ended = window is not None and car_ended_at is not None and car_ended_at >= window[0]
        learned = self._learned_power(settings)
        # The car's facts, read once for this look (the learned power's taper and the learned energy).
        facts = None if self._vehicle_reader is None else self._vehicle_reader(settings.target.vehicle_id or "")
        wiring = self._wiring(settings)
        planned_kw = power_kw(amps, wiring.phases, wiring.voltage_v) if wiring is not None and amps else 0.0
        power = planned_kw if learned.cap_kw is None else min(planned_kw, learned.cap_kw)
        need_met_at = None
        proposal = None if self._snapshot is None else self._snapshot.proposal
        if proposal is not None and proposal.has_plan and proposal.power_kw > 0:
            # The window's own power when the plan counts on a power per hour (`PlanResult.window_power_kw`).
            power = proposal.power_kw if window is None else proposal.window_power_kw(*window)
            need_met_at = proposal.need_met_at
        decision = self._watch.check(
            now,
            WindowFacts(
                window=window,
                power_kw=power,
                need_met_at=need_met_at,
                reading_kwh=reading,
                reading_at=reading_at,
                held=held,
                car_ended=car_ended,
                charging=controller.charging and not self._car_ending(controller),
            ),
        )
        guest = is_guest(settings)
        if self._sampler is not None:
            clean = (
                not guest
                and window is not None
                and held is None
                and not car_ended
                and reading is not None
                and wiring is not None
                and amps == settings.amps
                and controller.plan_expects_charge
                and controller.charging
                and not self._car_ending(controller)
                and (now - window[0]).total_seconds() >= START_GRACE_S
                and self._at_planned_current(controller, amps)
                and not self._tapering(facts)
            )
            sample = None
            if clean:
                assert reading is not None and wiring is not None
                session = self._learning_session(controller, plan, window[0])
                sample = PowerSample(
                    at=now, kwh=reading, session=session, subject=learned.subject, wiring=wiring, posted_at=reading_at
                )
            self._sampler.sample(sample, planned_kw)
        if self._learned is not None:
            try:
                limit = self._check_car_limit(
                    controller, settings, now, window, reading, reading_at, facts, car_ended, held, learned.subject
                )
            except Exception:  # noqa: BLE001 - a car limit is a convenience, never worth the behind-plan decision
                _LOGGER.debug("Watching the car's own limit failed", exc_info=True)
                limit = None
            # A car limit plans with the power it takes: before a behind-plan replan, which would plan with the same.
            # It may stand in for an end-of-window replan of the same look: that one replans too, so all it gives up
            # is its log line (`PlanWatch.tell`), which the car limit's own line replaces.
            decision = limit or decision
        if self._energy_sampler is not None and not guest:
            # Nothing is learned of a guest car (`vehicles/guest.py`).
            try:
                self._sample_energy(controller, facts, now, reading, reading_at)
            except Exception:  # noqa: BLE001 - learning is a convenience, never worth the behind-plan decision
                _LOGGER.debug("Learning the energy per percent failed", exc_info=True)
        self._look_for_no_draw(controller, settings, now, facts)
        return decision

    def _look_for_no_draw(
        self, controller: Any, settings: AutoSettings, now: datetime, facts: LiveVehicleFacts | None
    ) -> None:
        """Whether this look found a window the car drew nothing in on a level read before it (`no_draw_wake.py`),
        once per plug-in: kept in `_no_draw_due` for the watch's caller."""
        if self._reading_wake is None or self._reading_awaited or is_guest(settings):
            return
        if facts is None or not facts.vehicle_id:
            return
        read_at = None if facts.soc_age_s is None else now - timedelta(seconds=facts.soc_age_s)
        occasion = no_draw_occasion(
            self._watch.last_check,
            now,
            connected=controller.adapter.vehicle_connected(),
            charging=bool(controller.charging),
            plugged_in_at=controller.plugged_in_at,
            level_read_at=None if facts.soc_percent is None else read_at,
        )
        if occasion is not None and occasion != self._no_draw_asked:
            self._no_draw_due = (facts.vehicle_id, occasion)

    def _sample_energy(
        self,
        controller: Any,
        facts: LiveVehicleFacts | None,
        now: datetime,
        reading: float | None,
        reading_at: datetime | None,
    ) -> None:
        """One look for the learned wall kWh per percent (`learned_energy.py`): the car this charger plans for and
        its level, the plug-in, and the count."""
        assert self._energy_sampler is not None
        # The plug-in: the last one the charger saw (kept across a restart, so a restart keeps the stretch), else the
        # one it counts from; none while the charger says the car is unplugged, which ends the stretch.
        plugged_in = None if controller.known_connected is False else (
            controller.plugged_in_at or controller.plugged_in_for_count
        )
        self._energy_sampler.observe(
            now,
            vehicle_id=None if facts is None else facts.vehicle_id or None,
            session=None if plugged_in is None else f"plug_in:{plugged_in.isoformat()}",
            soc=SocSeen(
                soc_percent=None if facts is None else facts.soc_percent,
                age_s=None if facts is None else facts.soc_age_s,
                estimated=facts is not None and facts.soc_estimated,
                source=None if facts is None else facts.soc_source,
            ),
            register_kwh=reading,
            register_posted_at=reading_at,
            capacity_kwh=None if facts is None else facts.reported_capacity_kwh,
            charging=bool(controller.charging),
        )

    @staticmethod
    def _car_ending(controller: Any) -> bool:
        """The car is not taking the current, or is about to be judged as ending the charge (`charge_progress`)."""
        progress = controller.charge_progress
        return progress.state == STATE_VEHICLE_NOT_REQUESTING_CURRENT or progress.reason in _ENDING_REASONS

    @staticmethod
    def _learning_session(controller: Any, plan: Any, at: datetime) -> str:
        """Which plug-in a clean minute belongs to: the last plug-in the charger saw (kept across a restart), else the
        departure the plan is for, else the day of `at` (the window's start; a charger that cannot report a
        plug-in)."""
        since = controller.plugged_in_at or controller.plugged_in_for_count
        if since is not None:
            return f"plug_in:{since.isoformat()}"
        if plan is not None and plan.departure:
            return f"departure:{plan.departure}"
        return f"day:{at.date().isoformat()}"

    def _check_car_limit(
        self,
        controller: Any,
        settings: AutoSettings,
        now: datetime,
        window: tuple[datetime, datetime] | None,
        reading: float | None,
        reading_at: datetime | None,
        facts: LiveVehicleFacts | None,
        car_ended: bool,
        held: str | None,
        subject: str,
    ) -> str | None:
        """One look for the car's own limit (`planning/car_limit.py`): measured while a window of the plan charges,
        kept with the plug-in in the learned store, and `DECISION_CAR_LIMIT` when the plan counts on clearly more
        than the car takes."""
        assert self._learned is not None
        plan = controller.plan
        wiring = self._wiring(settings)
        limit_facts = None
        offered = None if plan is None else self._offered_amps(controller, plan.amps, held)
        if (
            offered
            # Only at the plan's own current: a current held back (load balancing, the import target, the sun) is
            # never measured, so a hold cannot become the car's limit, for this plug-in or the next.
            and held in (None, "balancing_limit")
            and offered >= plan.amps
            and self._above_least_current(settings, plan.amps)
            and window is not None
            and wiring is not None
            and reading is not None
            and not is_guest(settings)
            and not car_ended
            and plan.amps == settings.amps
            and controller.plan_expects_charge
            and controller.charging
            and not self._car_ending(controller)
            and not self._tapering(facts)
            and not controller.phase_switch_settling
            and controller.switched_phases is None
        ):
            limit_facts = LimitFacts(
                session=self._learning_session(controller, plan, window[0]),
                offered_kw=power_kw(offered, wiring.phases, wiring.voltage_v),
                written_at=self._current_written_at(controller),
                reading_kwh=reading,
                reading_at=reading_at,
            )
        seen = self._limit_watch.check(now, limit_facts)
        if seen is None or limit_facts is None or wiring is None:
            return None
        kw, minutes = seen
        self._learned.set_limit(subject, wiring, limit_facts.session, kw, minutes)
        cap = self._plan_power_cap_kw(settings)
        proposal = None if self._snapshot is None else self._snapshot.proposal
        if cap is None or proposal is None or not proposal.has_plan or proposal.power_kw <= 0:
            return None
        if cap >= _CAR_LIMIT_REPLAN_SHARE * proposal.power_kw:
            return None  # the plan already counts on about what the car takes
        if self._limit_replanned_at is not None and (now - self._limit_replanned_at).total_seconds() < REPLAN_EVERY_S:
            return None
        self._limit_replanned_at = now
        return DECISION_CAR_LIMIT

    def _above_least_current(self, settings: AutoSettings, amps: int) -> bool:
        """`amps` at least `_CAR_LIMIT_MIN_MARGIN_A` above the charger's least current (`charge_power_limits`)."""
        _high_kw, low_w = hybrid_execution.charge_power_limits(self._hass, self._entry_id, settings)
        phases = effective_phases(self._hass, self._entry_id)
        per_amp_w = power_kw(1, phases, voltage_between_phases_v(self._hass, self._entry_id)) * 1000.0
        return per_amp_w > 0 and amps >= low_w / per_amp_w + _CAR_LIMIT_MIN_MARGIN_A - 1e-6

    def _offered_amps(self, controller: Any, amps: int, held: str | None) -> float | None:
        """The current in force on the charger: its current-limit entity's, else the last one assigned to it, else the
        plan's for a charger whose current is not set; never above what load balancing or the import target holds it
        to (a held current is not the car's limit). `None`: not known, or held in a way no current says (a pause, the
        import target with no current, a phase switch)."""
        site = site_controller_for_charger(self._hass, self._entry_id)
        limit_a = None if site is None else site.load_balancing_limit(self._entry_id)[0]
        if limit_a is None and held in ("balancing", "phases", HELD_IMPORT_TARGET):
            return None
        setpoint = controller.setpoint_current_a
        if setpoint is not None:
            offered: float | None = setpoint
        elif not controller.adapter.capabilities.set_current:
            offered = amps
        else:
            offered = controller.adapter.last_current_a
        if offered is None or limit_a is None:
            return offered
        return min(offered, limit_a)

    def _current_written_at(self, controller: Any) -> datetime | None:
        """When the current in force last changed: the later of the last assignment and the current-limit entity's
        last change (a current written and written back between two looks moves it)."""
        times = [controller.adapter.last_current_at]
        entity_id = controller.current_limit
        state = None if not entity_id else self._hass.states.get(entity_id)
        if state is not None:
            times.append(state.last_changed)
        known = [at for at in times if at is not None]
        return max(known) if known else None

    def _held_by_spotnav(self, controller: Any, amps: int) -> str | None:
        """Why SpotNav itself holds this charge's current back now, or `None`: the site's import target holding or
        pausing it (`import_target`), load balancing pausing it or limiting its current (a battery's band included), a
        phase switch, or a current written below the plan's (the sun)."""
        site = site_controller_for_charger(self._hass, self._entry_id)
        if site is not None and site.import_target_holds(self._entry_id):
            return HELD_IMPORT_TARGET
        if controller.paused_by_balancing or controller.start_held_by_balancing:
            return "balancing"
        if site is not None and site.load_balancing_limit(self._entry_id)[0] is not None:
            return "balancing_limit"
        if controller.phase_switch_settling or controller.switched_phases is not None:
            return "phases"
        setpoint = controller.setpoint_current_a
        requested = controller.requested_current_a
        if (setpoint is not None and setpoint < amps) or (requested is not None and requested < amps):
            return "current"
        return None

    @staticmethod
    def _at_planned_current(controller: Any, amps: int) -> bool:
        """The charger set to the plan's current, and SpotNav asking for it (a charger whose current cannot be set
        runs at whatever it runs at)."""
        setpoint = controller.setpoint_current_a
        requested = controller.requested_current_a
        if requested is not None and requested != amps:
            return False
        if setpoint is None:
            return not controller.adapter.capabilities.set_current
        return setpoint == amps

    @staticmethod
    def _tapering(facts: LiveVehicleFacts | None) -> bool:
        """The car's known level is where a car tapers by itself (`TAPER_PERCENT`)."""
        return facts is not None and facts.soc_percent is not None and facts.soc_percent >= TAPER_PERCENT

    def _republish_execution(self, snapshot: AutoSnapshot) -> AutoSnapshot:
        """Publish again when execution changed the facts this snapshot was built with.

        The snapshot is built before the proposal reaches the boundary, so installing (or failing to)
        changes its execution facts. `applied` is recomputed here: it says whether this proposal is
        the plan in force per `materially_applied`, not identity equality, so an equivalent
        recalculation is not reported as merely proposed. Published only when something changed.
        """
        execution, applied_identity, pending_identity, _latest = self._execution_facts()
        application = application_for(
            self._effective(self._store.settings(self._entry_id)), snapshot, effective_phases(self._hass, self._entry_id)
        )
        proposal_identity = None if application is None else application.identity
        applied = (
            self._executor is not None
            and self._executor.materially_applied(application)
        )
        if (execution, applied_identity, pending_identity, applied, proposal_identity) == (
            snapshot.execution,
            snapshot.applied_identity,
            snapshot.pending_identity,
            snapshot.applied,
            snapshot.proposal_identity,
        ):
            return snapshot
        updated = replace(
            snapshot,
            execution=execution,
            applied_identity=applied_identity,
            pending_identity=pending_identity,
            applied=applied,
            proposal_identity=proposal_identity,
        )
        self._publish(updated)
        return updated

    def _price_data_gate(
        self, settings: AutoSettings, area_snapshot: Any, calculated_at: datetime, entry: AreaEntry
    ) -> AutoSnapshot | None:
        """Whether the prices on hand may be used at all, before anything is calculated.

        * `invalid` today: nothing to calculate from, `price_data_invalid`.
        * `stale` or `unavailable`: a proposal calculated in this process is preserved as it stands.
          Otherwise: `no_published_prices` when a valid index does not list today; `price_data_stale`
          after a completed attempt or when stale; `waiting_for_prices` when nothing was ever asked.
        * `loading` with no document: `waiting_for_prices`.

        Tomorrow's state has no say: the planner names a missing horizon itself.
        """
        today_state = area_snapshot.today_state
        if today_state == "invalid":
            return self._fresh_snapshot(
                settings, "planning_unavailable", "price_data_invalid", calculated_at,
                entry=entry, price_snapshot=area_snapshot, error_code="invalid_contract",
            )
        if today_state in ("stale", "unavailable"):
            preserved = self._preserved_snapshot(settings)
            if preserved is not None:
                return preserved
            if today_state == "unavailable" and area_snapshot.today_authority == "not_listed":
                # The provider says today is not published: a fact about the source, not a wait.
                return self._fresh_snapshot(
                    settings, "planning_unavailable", "no_published_prices", calculated_at,
                    entry=entry, price_snapshot=area_snapshot,
                )
            if today_state == "stale" or area_snapshot.today_snapshot.attempt_error is not None:
                # Stale, or asked and not answered: there is no usable data now.
                return self._fresh_snapshot(
                    settings, "price_data_stale", "price_data_stale", calculated_at,
                    entry=entry, price_snapshot=area_snapshot,
                )
            # No completed attempt and nothing held: waiting for first prices, not stale.
            return self._fresh_snapshot(
                settings, "waiting_for_prices", "no_prices_yet", calculated_at,
                entry=entry, price_snapshot=area_snapshot,
            )
        if today_state == "loading" and area_snapshot.today_snapshot.document is None:
            return self._fresh_snapshot(
                settings, "waiting_for_prices", "no_prices_yet", calculated_at,
                entry=entry, price_snapshot=area_snapshot,
            )
        return None

    def _preserved_snapshot(self, settings: AutoSettings) -> AutoSnapshot | None:
        """The last proposal this process calculated, kept as it was, or `None`.

        A summary restored from the store is never returned. State becomes `price_data_stale` while the
        proposal, price identity and calculation time stay unchanged, so stale data never looks fresh.
        """
        previous = self._snapshot
        if previous is None or previous.proposal is None or not previous.in_process:
            return None
        execution, applied_identity, pending_identity, _latest = self._execution_facts()
        return replace(
            previous,
            state="price_data_stale",
            reason="price_data_stale",
            settings_revision=settings.revision,
            generation=self._generation,
            missing=(),
            # Attempt and execution facts are current, so a reader sees the charger's state beside the kept proposal.
            attempt=self._attempt,
            execution=execution,
            applied_identity=applied_identity,
            pending_identity=pending_identity,
            last_error_code=None,
        )

    @staticmethod
    def _map_planner_code(code: str) -> AutoReason:
        mapping: dict[str, AutoReason] = {
            "no_published_prices": "no_published_prices",
            "insufficient_price_horizon": "insufficient_price_horizon",
            "deadline_too_short": "deadline_too_short",
            "missing_fx_rate": "missing_fx_rate",
        }
        reason = mapping.get(code)
        if reason is None:
            # Validated inputs the planner still refused: a bug to find, so it is named in the log.
            _LOGGER.warning("Auto planning refused its inputs with planner code %s", code)
            return "unexpected_failure"
        return reason

    @staticmethod
    def _fiscal_for(
        settings: AutoSettings, entry: AreaEntry, holidays: frozenset[date] = frozenset()
    ) -> FiscalChoice | None:
        """What the fiscal figures resolve to, or `None` when one cannot be resolved.

        Per component: an explicit override wins, else the area's catalogue suggestion, else the
        setting is incomplete. A catalogue value of zero is a value; an absent one is not. A component
        the published price already includes (contract v2's `included`) is off whatever is stored:
        the price holds it, so nothing is added for it a second time.
        """
        overrides = settings.override_for(entry.id)
        sentinel = object()

        def resolve(override: Any, suggestion: float | None, included: bool) -> Any:
            if included or not override.enabled:
                return None
            if override.value is not None:
                return override.value
            return suggestion if suggestion is not None else sentinel

        locked = {component: component_included(entry, component) for component in ("vat", "tax", "transfer")}
        vat = resolve(overrides.vat, entry.vat_percent, locked["vat"])
        tax = resolve(overrides.tax, entry.suggested_tax, locked["tax"])
        transfer = resolve(overrides.transfer, entry.suggested_grid_fee, locked["transfer"])
        if sentinel in (vat, tax, transfer):
            return None
        grid = AutoPlannerController._grid_tariff_for(overrides.grid_tariff, entry, locked["transfer"], holidays)
        supplier = AutoPlannerController._supplier_fees_for(overrides.grid_tariff)
        if grid is None or supplier is None:
            return None
        return FiscalChoice(
            tax_enabled=overrides.tax.enabled and not locked["tax"],
            tax_minor_per_kwh=tax,
            transfer_enabled=overrides.transfer.enabled and not locked["transfer"],
            transfer_minor_per_kwh=transfer,
            vat_enabled=overrides.vat.enabled and not locked["vat"],
            vat_percent=vat,
            spot_price=not entry.included,
            **grid,
            **supplier,
        ).validated()

    @staticmethod
    def _supplier_fees_for(tariff: GridTariff | None) -> dict[str, Any] | None:
        """The price entry's supplier markup and what a sold kWh earns beyond spot as `FiscalChoice` fields, or `None`
        when one is on without its figure. Never locked: no area's published price holds either."""
        if tariff is None:
            return {}
        fields: dict[str, Any] = {}
        for fee in (tariff.supplier_markup, tariff.sell_adjustment):
            if fee.enabled and fee.value is None:
                return None
        if tariff.supplier_markup.enabled:
            fields.update(markup_enabled=True, markup_minor_per_kwh=tariff.supplier_markup.value)
        if tariff.sell_adjustment.enabled:
            fields.update(sell_adjustment_minor_per_kwh=tariff.sell_adjustment.value)
        if tariff.sell_fixed.enabled:
            if tariff.sell_fixed.value is None:
                return None
            fields.update(sell_fixed_minor_per_kwh=tariff.sell_fixed.value)
        return fields

    @staticmethod
    def _grid_tariff_for(
        tariff: GridTariff | None, entry: AreaEntry, included: bool, holidays: frozenset[date] = frozenset()
    ) -> dict[str, Any] | None:
        """The price entry's grid tariff as `FiscalChoice` fields, or `None` when it cannot be resolved.

        Nothing without a tariff, and nothing while the area's published price already includes the grid fee
        (locked like the transfer fee). A fee that is on needs its own figure (no area suggests one); the
        high-load fee also needs its window, which takes the area's zone and the installation's public holidays
        (`site/holidays.py`), as do the fee bands. A window kept while its fee is off prices nothing and is left out.
        """
        if tariff is None or included:
            return {}
        fields: dict[str, Any] = {}
        if tariff.transfer_percent.enabled:
            if tariff.transfer_percent.value is None:
                return None
            fields.update(transfer_percent_enabled=True, transfer_percent=tariff.transfer_percent.value)
        if tariff.transfer_high.enabled:
            window = tariff.high_load_window
            if tariff.transfer_high.value is None or window is None or time_zones.zone(entry.tz) is None:
                return None
            fields.update(
                transfer_high_enabled=True,
                transfer_high_minor_per_kwh=tariff.transfer_high.value,
                high_load_window=replace(window, tz=entry.tz, holidays=holidays),
            )
        if tariff.fee_bands is not None:
            if time_zones.zone(entry.tz) is None:
                return None
            fields.update(fee_bands=replace(tariff.fee_bands, tz=entry.tz, holidays=holidays))
        return fields

    def _consumption_for(self, settings: AutoSettings) -> float:
        """kWh per 10 km for the distance estimate: the planned vehicle's, else the default."""
        if self._consumption_reader is not None:
            reported = self._consumption_reader(settings.target.vehicle_id or "")
            if reported is not None and reported > 0:
                return reported
        return DEFAULT_CONSUMPTION_KWH_PER_10KM

    async def _energy_for(
        self,
        settings: AutoSettings,
        calculated_at: datetime,
        entry: AreaEntry,
        price_snapshot: Any,
        *,
        preview: bool = False,
    ) -> _EnergyResolution | AutoSnapshot:
        """The energy the plan should deliver: the manual figure (less energy already delivered toward
        the current departure, when trustworthy) or what a target needs from live state of charge."""
        if settings.driver != DRIVER_TARGET_SOC:
            return self._capped_by_room(
                settings, await self._manual_kwh_remaining(settings, calculated_at, entry, preview=preview)
            )
        facts = None if self._vehicle_reader is None else self._vehicle_reader(settings.target.vehicle_id or "")
        if facts is None or not facts.vehicle_id:
            # No car resolves for the target (the chosen one is gone, or several are left to choose between):
            # choosing it in Settings is what plans it.
            return self._fresh_snapshot(
                settings, "incomplete_settings", "target_soc_unknown", calculated_at,
                missing=("vehicle",), entry=entry, price_snapshot=price_snapshot,
            )
        live_soc, basis = self._soc_basis(facts, calculated_at)
        capacity = None
        if facts.reported_capacity_kwh is not None:
            capacity = facts.reported_capacity_kwh
        planned_from = self._planned_from_floor(settings, facts, live_soc, calculated_at)
        # Energy the wall must deliver: battery need divided by charging efficiency
        # (`soc_estimate.CHARGE_EFFICIENCY`), or, once trusted, the car's learned wall kWh per percent
        # (`learned_energy.py`), given as the battery size that takes it at that efficiency.
        # The need drops samples a changed battery size no longer fits; every other read only looks. Without a
        # battery size the learned one stands in (`learned_energy.learned_capacity_kwh`).
        learned = self._learned_energy_for(facts, drop=True)
        learned_capacity = learned_capacity_kwh(learned, capacity)
        reason, wall_kwh = target_need(
            learned,
            soc_percent=planned_from,
            capacity_kwh=capacity,
            target_percent=settings.target.target_percent,
            vehicle_max_percent=None if facts is None else self._target_ceiling(facts, settings.target.target_percent),
        )
        if reason == "unknown_capacity":
            return self._fresh_snapshot(
                settings, "incomplete_settings", "target_capacity_unknown", calculated_at,
                missing=("capacity",), entry=entry, price_snapshot=price_snapshot,
            )
        if reason == "already_at_target":
            # The car needs nothing, so `async_plan_hybrid` is never reached: record the `satisfied`
            # result it would produce so the solar coordinator sees the need is gone. The answer names the car it is
            # about: a plan made for another car is cleared by it (`auto_execution.met_for_another_need`), one made for
            # this car is not.
            if settings.strategy == STRATEGY_HYBRID and not preview:
                hybrid_execution.record_satisfied_state(self._hass, self._entry_id)
            return self._fresh_snapshot(
                settings, "nothing_to_charge", "already_at_target", calculated_at,
                entry=entry, price_snapshot=price_snapshot, planned_vehicle_id=facts.vehicle_id,
            )
        if wall_kwh is not None and basis is None:
            # Only on a level read now: the wait is for the car's next report after a charge.
            waiting = self._vehicle_update_wait(
                settings, facts, wall_kwh, calculated_at, entry, price_snapshot, preview=preview
            )
            if waiting is not None:
                return waiting
        kwh = wall_kwh if wall_kwh is not None else settings.requested_kwh
        taper_kwh = 0.0
        if wall_kwh is not None and (basis is None or basis[0] != SOC_BASIS_FULL_CHARGE):
            # The part above where a car slows down by itself, on the same count as the need: only on a level
            # that was read (a full charge from empty is no level).
            taper_reason, above = target_need(
                learned,
                soc_percent=max(planned_from, TAPER_PERCENT),
                capacity_kwh=capacity,
                target_percent=settings.target.target_percent,
                vehicle_max_percent=self._target_ceiling(facts, settings.target.target_percent),
            )
            if taper_reason == "ok" and above is not None:
                taper_kwh = min(above, kwh)
        # Always trustworthy: live state of charge already reflects everything delivered.
        return _EnergyResolution(
            taper_kwh=taper_kwh,
            kwh=kwh, delivered_energy_trustworthy=True, soc_percent=live_soc, capacity_kwh=capacity,
            kwh_per_percent=learned.kwh_per_percent_for(capacity), learned_capacity_kwh=learned_capacity,
            soc_basis=None if basis is None else basis[0],
            soc_basis_percent=None if basis is None or basis[0] == SOC_BASIS_FULL_CHARGE else live_soc,
            soc_basis_read_at=None if basis is None else basis[1],
            vehicle_id=facts.vehicle_id,
        )

    @staticmethod
    def _soc_basis(
        facts: LiveVehicleFacts, now: datetime
    ) -> tuple[float, tuple[str, datetime | None] | None]:
        """The level a target is planned from, and, while the car's level cannot be read now, what it is
        (`SOC_BASIS_*`) with when that level was read.

        A level read now (or an estimate carried from one while the car's sensor still reads) plans as it is, with
        no basis. While the sensor reads nothing: the estimate from the last reading and the energy delivered since
        (the one the target stop uses), else the last reading this charger holds while it is under
        `LAST_KNOWN_MAX_AGE` old, else a full charge from empty to the target. A full charge is the most energy the target can ask for: the car is never left short by a level
        nobody could read, and it ends the charge itself when full. Never a refusal: nothing in Settings fixes an
        unreadable level (docs/target-soc.md).
        """
        live = facts.soc_percent
        if live is not None:
            if not (facts.soc_unreadable and facts.soc_estimated):
                return live, None
            read_at = None
            if facts.soc_age_s is not None:
                read_at = now - timedelta(seconds=facts.soc_age_s)
            return live, (SOC_BASIS_ESTIMATE, read_at)
        if (
            facts.last_known_percent is not None
            and facts.last_known_at is not None
            and now - facts.last_known_at < LAST_KNOWN_MAX_AGE
        ):
            return facts.last_known_percent, (SOC_BASIS_LAST_KNOWN, facts.last_known_at)
        return 0.0, (SOC_BASIS_FULL_CHARGE, None)

    def _planned_from_floor(
        self, settings: AutoSettings, facts: LiveVehicleFacts | None, live_soc: float, calculated_at: datetime
    ) -> float:
        """The level a target's plan starts from: the car's own, or its minimum charge level while the car is known
        to be below it (`min_soc_floor.py` charges it there at once), so the plan is for the rest of the need."""
        if facts is None or facts.min_percent is None:
            return live_soc
        floor = effective_floor(
            facts.min_percent, target_percent=settings.target.target_percent, vehicle_max_percent=facts.max_percent
        )
        controller = None if self._executor is None else self._executor.controller
        known = known_soc(
            soc_percent=live_soc,
            estimated=facts.soc_estimated,
            age_s=facts.soc_age_s,
            plugged_in_at=None if controller is None else controller.plugged_in_for_count,
            now=calculated_at,
            floor_percent=floor,
        )
        if floor is None or known is None or known >= floor:
            return live_soc
        return floor

    def _vehicle_update_wait(
        self,
        settings: AutoSettings,
        facts: LiveVehicleFacts,
        need_kwh: float,
        calculated_at: datetime,
        entry: AreaEntry,
        price_snapshot: Any,
        *,
        preview: bool = False,
    ) -> AutoSnapshot | None:
        """`nothing_to_charge`/`waiting_for_vehicle_update` when the charge just ended delivered, by
        measurement, at least the need worked out from a reading older than it (`vehicle_update_wait`), else
        `None` (plan as before). While it waits the car is asked for a reading once per charge, a newer
        reading plans again at once, and with a departure the plan is made again when the need would only
        just still fit."""
        if self._executor is None:
            return None
        store = domain_data(self._hass).session_store
        if store is None:
            return None
        sessions = [*store.closed_raw(self._entry_id)]
        open_session = store.open_raw(self._entry_id)
        if open_session is not None:
            sessions.append(open_session)
        controller = self._executor.controller
        plan = controller.plan
        try:
            window_ahead = plan is not None and any(end > calculated_at for _start, end in plan.windows)
        except (TypeError, ValueError):
            window_ahead = True
        departure_at = self._departure_instant(settings, calculated_at, entry)
        power = None
        if settings.amps:
            power = power_kw(
                settings.amps,
                effective_phases(self._hass, self._entry_id),
                voltage_between_phases_v(self._hass, self._entry_id),
            )
            cap = self._plan_power_cap_kw(settings)
            power = power if cap is None else min(power, cap)
        vehicle_id = facts.vehicle_id or None
        decision = vehicle_update_wait.decide_vehicle_update_wait(
            need_kwh=need_kwh,
            reading_age_s=facts.soc_age_s,
            estimated=facts.soc_estimated,
            sessions=sessions,
            plugged_in_at=controller.plugged_in_for_count,
            connected=controller.adapter.vehicle_connected(),
            charging=controller.charging,
            window_ahead=window_ahead,
            departure_at=departure_at,
            power_kw=power,
            vehicle_id=vehicle_id,
            now=calculated_at,
            car_ended_at=controller.car_ended_at,
            car_full=car_ended_full_percent(
                facts.soc_percent,
                estimated=facts.soc_estimated,
                target_soc_percent=settings.target.target_percent,
                vehicle_max_percent=self._target_ceiling(facts, settings.target.target_percent),
            ),
            car_awaits_level=controller.car_ended_waits_for(
                target_percent=settings.target.target_percent, vehicle_id=vehicle_id
            ),
        )
        if not decision.wait:
            return None
        if decision.delivery is None and decision.reason != "car_ended":
            return None
        if not preview:
            self._wait_for_vehicle_update(settings, facts, decision, need_kwh, controller)
        return self._fresh_snapshot(
            settings, "nothing_to_charge", "waiting_for_vehicle_update", calculated_at,
            entry=entry, price_snapshot=price_snapshot,
        )

    def _wait_for_vehicle_update(
        self,
        settings: AutoSettings,
        facts: LiveVehicleFacts,
        decision: vehicle_update_wait.WaitDecision,
        need_kwh: float,
        controller: Any,
    ) -> None:
        """What a wait for the car's new level does: the replan appointment, the car asked once per charge, and
        hybrid told the need is gone."""
        if decision.replan_at is not None:
            self._arm_wake(decision.replan_at)
        if decision.delivery is not None:
            charge = decision.delivery.last_session_id
            ask = charge != self._update_asked_for
            if ask:
                _LOGGER.info(
                    "SpotNav charger %s: %.2f kWh measured since the car last reported %.0f %%, at least the "
                    "%.2f kWh it needed; waiting for its new level before planning again",
                    self._entry_id, decision.delivery.kwh, facts.soc_percent or 0.0, need_kwh,
                )
        else:
            # The car ended the charge (with the estimate at full, or short of the target on a level nobody read
            # then): asked once per time it ended one.
            ended_at = controller.car_ended_at
            charge = f"car_ended:{None if ended_at is None else ended_at.isoformat()}"
            ask = charge != self._update_asked_for
            if ask:
                _LOGGER.info(
                    "SpotNav charger %s: the car ended the charge at %s %.0f %%; waiting for its new level before "
                    "planning again",
                    self._entry_id, "an estimated" if facts.soc_estimated else "a reading of", facts.soc_percent or 0.0,
                )
        if ask:
            self._update_asked_for = charge
        if self._vehicle_update is not None and facts.vehicle_id:
            self._vehicle_update(facts.vehicle_id, ask)
        if settings.strategy == STRATEGY_HYBRID:
            # As for a reached target: no grid energy and no sun is wanted for a need already delivered.
            hybrid_execution.record_satisfied_state(self._hass, self._entry_id)

    def _capped_by_room(self, settings: AutoSettings, resolution: _EnergyResolution) -> _EnergyResolution:
        """A manual need no larger than the battery has room for.

        With a level (a reading or an estimate) and a battery size, the room is the wall energy to the
        car's own charge limit (else 100 %): `capacity x (ceiling - soc) / 100 / efficiency`. A need at or
        above it is capped there and marked `room_limited`: the car ends that charge when it is full, so
        nothing of ours stops it first. Without either fact the need stands as counted.

        Under "Fill" (`fill_to_limit`) the need is the room itself, marked `room_limited` the same way; without a
        room the counted need stands, marked `unknown_room` so the status can say so.

        Without a battery size from a setting, the car's integration or its profile, the one learned from charging
        stands in (`learned_energy.learned_capacity_kwh`), and the resolution says so when the need came from it.
        """
        facts = None if self._vehicle_reader is None else self._vehicle_reader(settings.target.vehicle_id or "")
        if facts is None:
            return replace(resolution, fill="unknown_room") if settings.fill_to_limit else resolution
        capacity = facts.reported_capacity_kwh
        learned = learned_capacity_kwh(self._learned_energy_for(facts), capacity) if capacity is None else None
        room = battery_room_kwh(
            soc_percent=facts.soc_percent,
            capacity_kwh=capacity if learned is None else learned,
            vehicle_max_percent=facts.max_percent,
        )
        full_read_at = (
            self._now() - timedelta(seconds=max(0.0, facts.soc_age_s))
            if room is not None
            and room <= price_wait.EPSILON_KWH
            and not facts.soc_estimated
            and not facts.soc_unreadable
            and facts.soc_age_s is not None
            and facts.soc_age_s <= SOC_FRESH_MAX_AGE_S
            else None
        )
        if settings.fill_to_limit:
            if room is None:
                return replace(resolution, fill="unknown_room")
            # "Fill": the room is the need, whatever was counted against the stored amount; the live level
            # already reflects what was delivered.
            return replace(
                resolution, kwh=room, room_kwh=room, room_limited=True, room_full_read_at=full_read_at, uncapped_kwh=None,
                fill="battery",
                delivered_energy_trustworthy=True, learned_capacity_kwh=learned,
            )
        if room is None:
            return resolution
        if resolution.kwh <= 0 or resolution.kwh < room:
            return replace(resolution, room_kwh=room)
        return replace(
            resolution, kwh=room, room_kwh=room, room_limited=True, room_full_read_at=full_read_at,
            uncapped_kwh=resolution.kwh,
            learned_capacity_kwh=learned,
        )

    def _departure_key(self, settings: AutoSettings, calculated_at: datetime, entry: AreaEntry) -> str:
        """A stable name for which departure occurrence this is, for `_manual_kwh_remaining`'s reset rule.

        The key changes when the departure changes or its occurrence passes. It reuses
        `planner.resolve_departure` anchored on `calculated_at`, independent of price data; a
        one-slot disagreement near a boundary is immaterial for an epoch marker. With no deadline the
        need is counted per plug-in (`plugin:` and the instant the charger saw the vehicle arrive); a
        charger that has never reported one keeps the fixed epoch.
        """
        if not settings.departure_enabled:
            plugged_in_at = self._plugged_in_at()
            if plugged_in_at is not None:
                return f"plugin:{plugged_in_at.astimezone(timezone.utc).isoformat()}"
            # A charger that cannot report a plug-in: once the need was met, the next charge that begins
            # starts a new count (`charge:` and its start).
            stored = self._baseline()
            if stored is None:
                return "no_deadline"
            begun = None if stored.met_at is None else self._charge_begun_after(stored.met_at)
            if begun is not None:
                return f"charge:{begun.astimezone(timezone.utc).isoformat()}"
            return stored.departure_key if stored.departure_key.startswith(("charge:", "no_deadline")) else "no_deadline"
        instant = self._departure_instant(settings, calculated_at, entry)
        return "no_deadline" if instant is None else instant.isoformat()

    def _departure_instant(
        self, settings: AutoSettings, calculated_at: datetime, entry: AreaEntry
    ) -> datetime | None:
        """The departure the plan is for now (the chosen date's, else the next occurrence), or `None`
        without a departure."""
        if not settings.departure_enabled:
            return None
        dated = self._effective_departure_date(settings, entry, calculated_at)
        if dated is not None:
            zone = time_zones.zone(entry.tz)
            if zone is None:
                return None
            return local_instant(dated, settings.departure, zone)
        return resolve_departure(calculated_at, entry.tz, settings.departure, calculated_at)

    def _charge_begun_after(self, since: datetime) -> datetime | None:
        """The start of the latest recorded charge that began after `since`, or `None`. Only a charge the
        charger began by itself (a car that came back) is a new need: one a person, the sun or the plan's
        own window started is not."""
        store = domain_data(self._hass).session_store
        if store is None:
            return None
        sessions = [*store.closed_raw(self._entry_id)]
        open_session = store.open_raw(self._entry_id)
        if open_session is not None:
            sessions.append(open_session)
        starts = [
            session.start
            for session in sessions
            if session.start > since and session.started_by == STARTED_OTHER
        ]
        return max(starts, default=None)

    def _epoch_start(self, departure_key: str, calculated_at: datetime) -> datetime:
        """When a new count began: the plug-in or the charge its key names, else now."""
        for prefix in ("plugin:", "charge:"):
            if departure_key.startswith(prefix):
                parsed = dt_util.parse_datetime(departure_key[len(prefix):])
                if parsed is not None and parsed.tzinfo is not None:
                    return parsed
        return calculated_at

    def _plugged_in_at(self) -> datetime | None:
        """When the charger last saw a vehicle plugged in, or `None` (no executor, or never seen)."""
        if self._executor is None:
            return None
        return self._executor.controller.plugged_in_at

    def _arm_departure(self, settings: AutoSettings) -> None:
        """One appointment at the departure the plan is for: when it passes, a car still short of it is caught up
        (`_async_start_catch_up`), and the next occurrence is planned (and its energy counted afresh) without waiting
        for the next price."""
        self._cancel_departure()
        self._departure_pending = None
        if self._shutdown or not settings.departure_enabled or not settings.area_id:
            return
        entry = self._manager.catalogue_snapshot().area(settings.area_id)
        if entry is None:
            return
        try:
            instant = self._departure_instant(settings, self._now(), entry)
        except Exception:  # noqa: BLE001 - an appointment is a convenience, never a failure
            _LOGGER.debug("Resolving the departure appointment failed", exc_info=True)
            return
        if instant is None:
            return
        target = instant.astimezone(timezone.utc) + timedelta(seconds=1)
        generation = self._generation
        self._departure_pending = instant

        @callback
        def departed(_now: datetime) -> None:
            self._departure_cancel = None
            if self._shutdown or generation != self._generation:
                return
            if self._now() < target:
                # Early (a scheduler that fired ahead of time): wait for the instant itself.
                self._departure_cancel = self._manager.schedule_at(target, departed)
                return
            if self._departure_pending != instant:
                # A calculation since the departure has decided its catch-up already (`_catch_up_departure_passed`).
                self._hass.async_create_task(self._on_area_changed(generation))
                return
            self._departure_pending = None
            self._hass.async_create_task(self._async_departure_passed(generation, instant))

        self._departure_cancel = self._manager.schedule_at(target, departed)

    async def _async_departure_passed(self, generation: int, departure: datetime) -> None:
        """The departure the plan was for has passed: decide its catch-up, then plan again."""
        if self._shutdown or generation != self._generation:
            return
        try:
            await self._async_start_catch_up(departure)
        except Exception as err:  # noqa: BLE001 - the replan below still runs; a catch-up is never a failure
            _LOGGER.warning("Deciding the charge after a missed departure failed: %s", type(err).__name__)
        await self._on_area_changed(generation)

    async def _catch_up_departure_passed(self) -> None:
        """A calculation that runs after the armed departure passed but before its appointment fired (another event in
        the same second, or timers that fire together) decides that departure's catch-up first: arming the next
        departure would otherwise drop it."""
        passed = self._departure_pending
        if passed is None or self._now() < passed.astimezone(timezone.utc) + timedelta(seconds=1):
            return
        self._departure_pending = None
        try:
            await self._async_start_catch_up(passed)
        except Exception as err:  # noqa: BLE001 - the calculation still runs; a catch-up is never a failure
            _LOGGER.warning("Deciding the charge after a missed departure failed: %s", type(err).__name__)

    async def _async_start_catch_up(self, departure: datetime) -> None:
        """Start the catch-up after `departure` (`execution/catch_up.py`) when the plan in force was for it and had a
        need for it that is not met, the car is still plugged in, Auto is not paused (a person's Stop or Start pauses
        it) and no charge a person started runs. Only this appointment starts one: a restart never does.

        The need is the plan's: its target, met by the rule that ends a plan as reached (a reading within 1 percentage
        point, an estimate within 3), or its requested energy, met once the count has delivered it. Under "Fill" the
        need is the car's room from its live level, met when the car reads full at its own limit (else 100 %) by that
        same rule; only without a level does the count's room decide. A need nothing can judge (no level, no count)
        starts nothing."""
        executor = self._executor
        snapshot = self._snapshot
        if executor is None or snapshot is None or self._shutdown:
            return
        stored = self._store.settings(self._entry_id)
        settings = self._effective(stored)
        if settings.strategy == STRATEGY_SOLAR or settings.amps is None:
            return
        controller = executor.controller
        planned = (
            snapshot.departure_at is not None
            and snapshot.departure_at == departure
            and snapshot.state in ("proposal_ready", "proposal_unpriced")
            and snapshot.proposal is not None
        )
        now = self._now()
        until = departure.astimezone(timezone.utc) + catch_up_rules.LIMIT
        met: bool | None = None
        target: float | None = None
        level: float | None = None
        requested = short = 0.0
        if planned and settings.driver == DRIVER_TARGET_SOC:
            plan = controller.plan
            target = (
                plan.target_soc_percent
                if plan is not None and plan.target_soc_percent is not None
                else settings.target.target_percent
            )
            facts = None if self._vehicle_reader is None else self._vehicle_reader(settings.target.vehicle_id or "")
            level = None if facts is None else facts.soc_percent
            if target is not None and level is not None and facts is not None:
                met = car_ended_full_percent(
                    level, estimated=facts.soc_estimated, target_soc_percent=target, vehicle_max_percent=self._target_ceiling(facts, target)
                )
            requested = short = max(0.0, snapshot.proposal.requested_kwh if snapshot.proposal is not None else 0.0)
        elif planned:
            counted = self._departure_count(departure, snapshot)
            if counted is not None:
                requested, delivered = counted
                short = max(0.0, requested - delivered)
                met = short <= catch_up_rules.EPSILON_KWH
            if snapshot.fill == "battery":
                full = self._car_full_under_fill(settings)
                if full is not None:
                    met = full
        if not catch_up_rules.starts(
            planned=planned,
            met=met,
            plugged_in=controller.known_connected,
            paused=stored.pause.admitted,
            person_charging=controller.charging and controller.charge_origin == "other",
        ):
            if self._store.catch_up(self._entry_id) is not None:
                # Another departure passed: what an earlier one left is over.
                await self._store.async_update(self._entry_id, clear_catch_up=True)
            return
        end = until
        if target is None and not (self._energy_register_entity_id() is not None and controller.energy_count_reports()):
            # Nothing counts the energy as it goes: the period holds what is missing at the planned power.
            power = capped_power_kw(
                settings.amps,
                effective_phases(self._hass, self._entry_id),
                voltage_between_phases_v(self._hass, self._entry_id),
                self._plan_power_cap_kw(settings),
            )
            end = catch_up_rules.energy_end(departure.astimezone(timezone.utc), until, short, power)
        record = CatchUp(
            departure=departure.astimezone(timezone.utc),
            until=until,
            end=end,
            requested_kwh=requested,
            short_kwh=short,
            target_percent=target,
            level_percent=level,
        )
        if not record.running(now):
            return
        await self._store.async_update(self._entry_id, catch_up=record)
        _LOGGER.info(
            "SpotNav charger %s: the departure passed short of the need (%s); charging on until %s at the latest",
            self._entry_id,
            f"{level:.0f} % of {target:.0f} %" if target is not None and level is not None
            else f"{short:.1f} of {requested:.1f} kWh missing",
            end.isoformat(),
        )

    def _departure_count(self, departure: datetime, snapshot: AutoSnapshot) -> tuple[float, float] | None:
        """An energy need's request for `departure` and what was delivered toward it, as the count for that departure
        says (its energy register, else the charger's recorded sessions when it has no register); `None` when nothing
        counts it. Under "Fill" the need is the car's room from its live level, whatever the count says of the stored
        amount."""
        baseline = self._baseline()
        if baseline is None or baseline.departure_key != departure.isoformat():
            return None
        if snapshot.remaining_kwh is None:
            return None
        requested = snapshot.remaining_kwh + (snapshot.delivered_kwh or 0.0)
        if snapshot.fill == "battery":
            # "Fill": the need is the car's room, from its live level, whatever the count says of the stored amount
            # (its `met_at` is set once that amount went in, with the car still short of its limit).
            return requested, snapshot.delivered_kwh or 0.0
        if baseline.met_at is not None:
            return requested, requested
        if baseline.register_kwh is not None and baseline.last_register_kwh is not None:
            return requested, counted_kwh(baseline)
        if self._energy_register_entity_id() is None and baseline.started_at is not None:
            sessions = self._session_energy_since(baseline.started_at)
            if sessions is not None:
                return requested, sessions
        return None

    def _car_full_under_fill(self, settings: AutoSettings) -> bool | None:
        """Under "Fill": whether the car reads full at its own limit (else 100 %), by the rule that ends a plan as
        reached; `None` without a level."""
        facts = None if self._vehicle_reader is None else self._vehicle_reader(settings.target.vehicle_id or "")
        if facts is None or facts.soc_percent is None:
            return None
        return car_ended_full_percent(
            facts.soc_percent, estimated=facts.soc_estimated, target_soc_percent=None,
            vehicle_max_percent=facts.max_percent,
        )

    def _target_ceiling(self, facts: LiveVehicleFacts, target_percent: float | None) -> float | None:
        """The limit `target_percent` is planned to: the car's own, or, for a target above it, the target while the
        charger can still raise the car's limit to it in this plug-in (`ChargingController.limit_raise_max`)."""
        controller = None if self._executor is None else self._executor.controller
        raise_max = None if controller is None else controller.limit_raise_max(facts.vehicle_id or None, target_percent)
        return ceiling_for(facts.max_percent, target_percent, raise_max)

    def _cancel_departure(self) -> None:
        if self._departure_cancel is not None:
            self._departure_cancel()
            self._departure_cancel = None

    @callback
    def note_connection(self, event: str) -> bool:
        """The charger saw a vehicle plugged in or unplugged: plan again shortly (a status that settles
        through a few values is one event), and after a plug-in start the plan's window open now.

        Returns whether the start after a plug-in is taken care of here (an executor that can run it).
        """
        if self._shutdown:
            return False
        self._cancel_connection()
        if event == CONNECTION_PLUGGED_IN:
            self._plug_in_pending = True
        elif event == CONNECTION_UNPLUGGED and self._store.catch_up(self._entry_id) is not None:
            # The car left: a catch-up after its missed departure is over, at once.
            self._hass.async_create_task(self._async_end_catch_up(need_met=False))

        @callback
        def settled(_now: datetime) -> None:
            self._connection_cancel = None
            if self._shutdown:
                return
            plug_in = self._plug_in_pending
            self._plug_in_pending = False
            self._hass.async_create_task(self._async_replan_for_connection(plug_in))

        self._connection_cancel = self._manager.schedule_at(
            self._now() + timedelta(seconds=CONNECTION_DEBOUNCE_S), settled
        )
        return self._executor is not None

    def _cancel_connection(self) -> None:
        if self._connection_cancel is not None:
            self._connection_cancel()
            self._connection_cancel = None

    async def _async_replan_for_connection(self, plug_in: bool) -> None:
        """Plan again for the vehicle that arrived or left; after a plug-in, start an open window."""
        if self._shutdown:
            return
        try:
            if self._executor is not None:
                await self._executor.async_settle_pause()
            self._publish(await self._calculate(self._store.settings(self._entry_id)))
        except Exception as err:  # noqa: BLE001 - a replan is retried by the next event
            _LOGGER.warning("Replanning after a plug-in or unplug failed: %s", type(err).__name__)
        if plug_in and self._executor is not None and not self._shutdown:
            try:
                await self._executor.async_start_on_plug_in()
            except Exception as err:  # noqa: BLE001 - reported; the window's own timers still run
                _LOGGER.warning("Starting a window after a plug-in failed: %s", type(err).__name__)

    def _arm_energy_watch(self, settings: AutoSettings) -> None:
        """Watch the energy register while a `manual_kwh` need is counted against it, so the charge
        stops when the energy is delivered (`_on_energy_reading`), as a target stops at its state of
        charge."""
        entity_id = None if settings.driver == DRIVER_TARGET_SOC else self._energy_register_entity_id()
        if entity_id == self._energy_watched:
            return
        self._drop_energy_watch()
        if entity_id is None or self._shutdown:
            return
        self._energy_watched = entity_id
        self._energy_cancel = async_track_state_change_event(
            self._hass, [entity_id], self._on_energy_reading
        )
        # What the register says now was never seen: judged like any reading (a jump the charging time
        # cannot explain waits for a later, different one).
        self._on_energy_reading()

    def _drop_energy_watch(self) -> None:
        if self._energy_cancel is not None:
            self._energy_cancel()
        self._energy_cancel = None
        self._energy_watched = None
        if self._sessions_cancel is not None:
            self._sessions_cancel()
        self._sessions_cancel = None

    def _arm_charge_watch(self) -> None:
        """Hear of recorded charges, once: on a charger that cannot report a plug-in, a charge that
        begins after a met need starts a new count without a departure (`_departure_key`)."""
        if self._sessions_cancel is not None or self._shutdown or self._executor is None:
            return
        store = domain_data(self._hass).session_store
        if store is None:
            return
        self._sessions_cancel = store.add_listener(self._entry_id, self._on_sessions_changed)

    @callback
    def _on_sessions_changed(self) -> None:
        if self._shutdown or self._plugged_in_at() is not None:
            return
        settings = self._store.settings(self._entry_id)
        if settings.driver == DRIVER_TARGET_SOC or settings.departure_enabled:
            return
        stored = self._baseline()
        if stored is None or stored.met_at is None:
            return
        begun = self._charge_begun_after(stored.met_at)
        if begun is None or stored.departure_key == f"charge:{begun.astimezone(timezone.utc).isoformat()}":
            return
        self.note_connection(CHARGE_BEGUN)

    @callback
    def _on_energy_reading(self, event: Any = None) -> None:
        """A new register reading, taken into the count (`advance_register`): the one place the count
        moves. When the manual need is delivered by a believed count, Auto's plan ends at once
        (`AutoExecutor.async_end_plan_need_met`), whatever state the planner is in, and the planner is
        asked once to say so; when a later reading shows that count was false, the need is open again
        and the planner replans.
        """
        if self._shutdown or self._executor is None:
            return
        # The amount the plan is for: an event's own amount where the calendar gives one.
        settings = self._effective(self._store.settings(self._entry_id))
        if settings.driver == DRIVER_TARGET_SOC:
            return
        stored = self._baseline()
        reading = self._read_energy_register()
        self._note_register_read(reading)
        if stored is not None:
            followed = self._follow_register(stored, reading)
            if followed != stored:
                # Saved when the task runs, as the count stands then: a calculation that saved a newer count
                # meanwhile is never overwritten by this one.
                self._hass.async_create_task(self._save_live_baseline())
            stored = followed
        if stored is None or reading is None or stored.register_kwh is None:
            return
        entity_id = self._energy_register_entity_id()
        state = None if entity_id is None else self._hass.states.get(entity_id)
        # When the reading itself changed, whichever way it reached us: a state read again is no new
        # reading.
        changed_at = None if state is None else state.last_changed
        step = self._advance(stored, reading, changed_at)
        if step.baseline != stored:
            self._live_baseline = step.baseline
            if _structural(stored, step.baseline):
                self._hass.async_create_task(self._save_baseline(step.baseline))
            else:
                self._save_count_soon()
        if not step.accepted:
            return
        key = step.baseline.departure_key
        catch_up = self._store.catch_up(self._entry_id)
        if (
            catch_up is not None
            and catch_up.running(self._now())
            and catch_up.energy_need
            and key != catch_up.departure.isoformat()
            and step.baseline.started_at is not None
            and step.baseline.started_at >= catch_up.departure
            and step.delivered_kwh >= catch_up.short_kwh - catch_up_rules.EPSILON_KWH
            and not self._catch_up_ending
        ):
            # What the missed departure still needed is delivered (counted from the departure): the catch-up ends as
            # any met need does, and the plan for the next departure takes over.
            self._catch_up_ending = True
            self._hass.async_create_task(self._async_catch_up_delivered())
        met = self._energy_met_done == key or step.baseline.met_at is not None
        if step.delivered_kwh < settings.requested_kwh:
            if not met:
                return
            if step.delivered_kwh > settings.requested_kwh - REOPEN_BELOW_KWH:
                # A count that wavers at the request: still met.
                self._reopen_since = None
                return
            now = self._now()
            if self._reopen_since is None or self._reopen_since[0] != key:
                self._reopen_since = (key, now)
                return
            if (now - self._reopen_since[1]).total_seconds() < REOPEN_HOLD_S:
                return
            # The count that said the need was delivered proved false, and has held lower: open again.
            self._reopen_since = None
            self._energy_met_done = None
            reopened = replace(step.baseline, met_at=None, met_requested_kwh=None)
            self._live_baseline = reopened
            self._hass.async_create_task(self._async_need_reopened(reopened))
            return
        self._reopen_since = None
        if self._energy_met_done == key:
            return
        self._energy_met_done = key
        self._hass.async_create_task(self._async_energy_met(step.baseline))

    def _note_register_read(self, reading: float | None) -> None:
        """What the register says now, as the unread grace and the replan on its return see it.

        Unread: the grace counts from the first time this process saw it so (so from this controller's
        start at the latest), and the next reading may ask for a replan again. Read: a need counted
        without it (`_UNREAD_BASES`) is planned again, once per return, so the plan and the status follow
        the register at once rather than at the next price event; a replan that still cannot read it
        asks for nothing more.
        """
        if reading is None:
            if self._register_unread_since is None:
                self._register_unread_since = self._now()
            self._reading_replan_asked = False
            return
        self._register_unread_since = None
        self._cancel_unread_notice()
        snapshot = self._snapshot
        if (
            self._reading_replan_asked
            or self._shutdown
            or snapshot is None
            or snapshot.energy_basis not in _UNREAD_BASES
        ):
            return
        self._reading_replan_asked = True
        self._hass.async_create_task(self.async_recalculate())

    def _arm_unread_notice(self, when: datetime) -> None:
        """Plan again at `when`, the end of the unread grace, so the notice appears then on its own."""
        if self._shutdown:
            return
        self._cancel_unread_notice()

        @callback
        def due(_now: datetime) -> None:
            self._unread_notice_cancel = None
            if not self._shutdown:
                self._hass.async_create_task(self.async_recalculate())

        self._unread_notice_cancel = self._manager.schedule_at(when, due)

    def _cancel_unread_notice(self) -> None:
        if self._unread_notice_cancel is not None:
            self._unread_notice_cancel()
            self._unread_notice_cancel = None

    def _save_count_soon(self) -> None:
        """Keep the believed count on disk, at most once a minute: a restart must find the reading (and
        the charge clock) the next one is judged against."""
        if self._count_save_cancel is not None or self._shutdown:
            return
        now = self._now()
        due = None if self._count_saved_at is None else self._count_saved_at + timedelta(seconds=COUNT_SAVE_S)
        if due is None or due <= now:
            self._count_saved_at = now
            if self._live_baseline is not None:
                self._hass.async_create_task(self._save_baseline(self._live_baseline))
            return

        @callback
        def save(_now: datetime) -> None:
            self._count_save_cancel = None
            if self._shutdown or self._live_baseline is None:
                return
            self._count_saved_at = self._now()
            self._hass.async_create_task(self._save_baseline(self._live_baseline))

        self._count_save_cancel = self._manager.schedule_at(due, save)

    async def _async_need_reopened(self, baseline: EnergyBaseline) -> None:
        await self._save_baseline(baseline)
        await self.async_recalculate()

    async def _async_energy_met(self, baseline: EnergyBaseline) -> None:
        """End the plan whose energy is delivered, then plan again once to say so."""
        if baseline.met_at is None:
            met = replace(
                baseline,
                met_at=self._now(),
                met_requested_kwh=self._effective(self._store.settings(self._entry_id)).requested_kwh,
            )
            self._live_baseline = met
            await self._save_baseline(met)
        if self._executor is not None and self._executor.applied is not None:
            try:
                await self._executor.async_end_plan_need_met()
            except Exception as err:  # noqa: BLE001 - reported; the next calculation ends it
                _LOGGER.warning("Ending a plan whose energy is delivered failed: %s", type(err).__name__)
        if self._executor is not None and is_guest(self._store.settings(self._entry_id)):
            # A guest car's amount is delivered: the charger is held until it is unplugged (`core/ownership.py`).
            try:
                await self._executor.async_guest_met(True)
            except Exception as err:  # noqa: BLE001 - reported; the next delivered reading tries again
                self._energy_met_done = None
                _LOGGER.warning("Holding a guest car's charger after its amount failed: %s", type(err).__name__)
        await self.async_recalculate()

    def _baseline(self) -> EnergyBaseline | None:
        """The count in force: the one the register watcher keeps in memory, else the stored one."""
        stored = self._store.energy_baseline(self._entry_id)
        live = self._live_baseline
        if live is not None and stored is not None and live.departure_key == stored.departure_key:
            return live
        return stored

    def _follow_register(
        self, stored: EnergyBaseline, reading: float | None, *, remember: bool = True
    ) -> EnergyBaseline:
        """`follow_register` to this charger's register now. The caller saves a baseline that moved (see
        `_save_followed`), in order with whatever it saves after it. `remember=False` (a preview) only says
        where the count would go."""
        entity_id = self._energy_register_entity_id()
        followed = follow_register(stored, entity_id, reading, self._now(), charged_s=self._charged_s())
        if followed != stored and remember:
            if stored.register_entity is not None:
                _LOGGER.info(
                    "The energy register changed from %s to %s while a need was counted: %.3f kWh counted are "
                    "kept and the count goes on from the new register",
                    stored.register_entity, entity_id, followed.carried_kwh,
                )
            self._live_baseline = followed
        return followed

    def _charged_s(self) -> float:
        """The charger's charge clock now (`ChargingController.charging_seconds`), 0 without one."""
        return 0.0 if self._executor is None else self._executor.controller.charging_seconds()

    def _advance(self, baseline: EnergyBaseline, reading: float, changed_at: datetime | None = None) -> RegisterStep:
        controller = None if self._executor is None else self._executor.controller
        max_a = 32 if controller is None else int(controller.current_range()["max_a"])
        return advance_register(
            baseline,
            reading,
            self._now(),
            # Generous: a charger's stated range can be the everyday 32 A while it delivers 43 kW.
            max_kw=power_kw(max(max_a, CEILING_A), 3),
            plugged_in_at=None if controller is None else controller.plugged_in_at,
            charged_s=self._charged_s(),
            changed_at=changed_at,
        )

    def _energy_register_entity_id(self) -> str | None:
        """The entity this charger's cumulative energy register is read from, or `None`.

        Resolved once by `ChargingController.energy_register_entity_id`; this module never reaches a
        charger's protocol directly. No executor means no register.
        """
        if self._executor is None:
            return None
        return self._executor.controller.energy_register_entity_id

    def _read_energy_register(self) -> float | None:
        """The charger's cumulative energy register in kWh, or `None` when not configured, not
        readable, or not a numeric energy meter with `state_class: total_increasing` (never guessed).
        """
        return read_energy_register_kwh(self._hass, self._energy_register_entity_id())

    async def _manual_kwh_remaining(
        self, settings: AutoSettings, calculated_at: datetime, entry: AreaEntry, *, preview: bool = False
    ) -> _EnergyResolution:
        """`manual_kwh`'s remaining need: `requested_kwh` less energy delivered toward the current
        departure occurrence (or, with no departure, the current plug-in) since a baseline was recorded
        for it.

        The baseline (`AutoSettingsStore.energy_baseline`) is a register reading captured once per
        epoch and persisted, so a restart does not re-buy delivered energy; `cheapest` and `hybrid`
        share this accounting. A capturing call subtracts nothing.

        * A register that falls back to about zero counts again from zero (one that counts per plug-in,
          or a reset): what it counted before is carried. One that falls elsewhere (a meter replaced)
          carries what it counted and starts again from its new reading.
        * Without a reading, a partial charge is never bought again in full: the last remainder the
          register vouched for is kept (`kept`, `kept_recent` for the first `UNREAD_NOTICE_GRACE_S` this
          process sees it unread); with no register at all, the charger's recorded sessions since the
          epoch began are counted (`sessions`); only with neither is the whole request planned. A count
          that began without a reading and reads now counts on from now (`rebased`). None of these is
          trustworthy enough for `hybrid` to credit forecast sun.

        `preview` counts the same and keeps nothing: no count is saved or remembered, and no appointment made.
        """
        save = self._save_baseline if not preview else _keep_nothing
        requested = settings.requested_kwh
        departure_key = self._departure_key(settings, calculated_at, entry)
        stored = self._baseline()
        current_reading = self._read_energy_register()

        if stored is None or stored.departure_key != departure_key:
            # A fresh epoch: the current reading (or None) is the new starting point.
            if not preview:
                self._energy_met_done = None
            await save(
                EnergyBaseline(
                    register_kwh=current_reading,
                    register_entity=self._energy_register_entity_id(),
                    departure_key=departure_key,
                    started_at=self._epoch_start(departure_key, calculated_at),
                    last_register_kwh=current_reading,
                    last_register_at=None if current_reading is None else calculated_at,
                    charge_mark_s=self._charged_s(),
                    remaining_kwh=requested if current_reading is not None else None,
                    delivered_kwh=0.0 if current_reading is not None else None,
                )
            )
            return _EnergyResolution(
                kwh=requested,
                delivered_energy_trustworthy=current_reading is not None,
                basis="register" if current_reading is not None else "requested",
                delivered_kwh=0.0 if current_reading is not None else None,
            )

        followed = self._follow_register(stored, current_reading, remember=not preview)
        if followed != stored:
            # Awaited, so a later save in this calculation is never overwritten by it.
            await save(followed)
        stored = followed
        if current_reading is None:
            if not preview:
                self._note_register_read(None)
            unread = self._unread_remainder(settings, stored, departure_key)
            # A preview notes nothing: unread since now, as the calculation's own note would have it.
            since = self._register_unread_since if self._register_unread_since is not None or not preview else calculated_at
            if (
                unread.basis == "kept"
                and since is not None
                and self._energy_register_entity_id() is not None
                and (stored.register_kwh is not None or stored.last_register_kwh is not None)
            ):
                # A register that was read, unread only briefly: planned on what it vouched for, quietly,
                # until the grace ends; then the notice shows, without waiting for a price event.
                ends = since + timedelta(seconds=UNREAD_NOTICE_GRACE_S)
                if calculated_at < ends:
                    if not preview:
                        self._arm_unread_notice(ends)
                    return replace(unread, basis="kept_recent")
            return unread

        if stored.register_kwh is None:
            # The register had no reading when this epoch began: count from now. What it vouched for
            # before is kept; anything else delivered meanwhile cannot be told.
            await save(
                replace(
                    stored,
                    register_kwh=current_reading,
                    last_register_kwh=current_reading,
                    last_register_at=calculated_at,
                    charge_mark_s=self._charged_s(),
                )
            )
            rebased = self._unread_remainder(settings, stored, departure_key)
            # Readable now, so not a meter that cannot be read: the same need, still not trustworthy
            # enough for `hybrid` to credit forecast sun.
            if rebased.basis in ("kept", "sessions"):
                return replace(rebased, basis="rebased")
            return rebased

        if stored.last_register_kwh is None:
            # A record from before readings were judged one by one: its count is the register now, as it
            # always was, and from here on the watcher judges each reading.
            stored = replace(
                stored, last_register_kwh=current_reading, last_register_at=calculated_at,
                charge_mark_s=self._charged_s(),
            )
        # The register watcher alone moves the count (`_on_energy_reading`): a calculation reads what it
        # counted, never the register itself, so a reading it did not believe is not believed by being
        # read again.
        delivered = counted_kwh(stored)
        remaining = max(0.0, requested - delivered)
        met_at = stored.met_at
        met_requested = stored.met_requested_kwh
        if met_at is not None:
            raised = requested > (met_requested if met_requested is not None else delivered) + 1e-6
            if raised and remaining > 0:
                # More is asked for than was delivered: the remainder is the need, and the count goes on.
                met_at = met_requested = None
                if not preview:
                    self._energy_met_done = None
            else:
                # Met stays met: only the register watcher opens it again, on a count that proved false
                # and held lower (`_on_energy_reading`), never on a count wavering at the request.
                remaining = 0.0
        elif remaining <= 0:
            met_at, met_requested = calculated_at, requested
        updated = replace(
            stored,
            remaining_kwh=round(remaining, 6),
            delivered_kwh=round(delivered, 6),
            met_at=met_at,
            met_requested_kwh=met_requested,
        )
        if updated != stored:
            await save(updated)
        return _EnergyResolution(
            kwh=remaining,
            # Untrustworthy only while a reading is in doubt: a rise rejected, or a drop pending (both clear
            # once it resolves, whether the register started again or came back).
            delivered_energy_trustworthy=stored.rejected_kwh is None and stored.pending_drop_at is None,
            basis="register",
            delivered_kwh=delivered,
        )

    async def _save_live_baseline(self) -> None:
        """Save the count in force when this runs (`_live_baseline`), not the one there was when it was asked for."""
        if self._live_baseline is not None and not self._shutdown:
            await self._save_baseline(self._live_baseline)

    async def _save_baseline(self, baseline: EnergyBaseline) -> None:
        self._live_baseline = baseline
        self._count_saved_at = self._now()
        await self._store.async_update(self._entry_id, energy_baseline=baseline)

    def _unread_remainder(
        self, settings: AutoSettings, stored: EnergyBaseline, departure_key: str
    ) -> _EnergyResolution:
        """The need while the register cannot be read: the remainder it last vouched for, else what the
        charger's recorded sessions delivered since the epoch began, else the whole request."""
        requested = settings.requested_kwh
        if stored.delivered_kwh is not None or stored.remaining_kwh is not None:
            # What the register last vouched for was delivered: the request as it stands now, less that.
            if stored.delivered_kwh is not None:
                delivered_kept = stored.delivered_kwh
                remaining = max(0.0, requested - delivered_kept)
            else:  # a record from before the delivered energy was kept
                remaining = min(requested, stored.remaining_kwh or 0.0)
                delivered_kept = max(0.0, requested - remaining)
            return _EnergyResolution(
                kwh=remaining, delivered_energy_trustworthy=False, basis="kept", delivered_kwh=delivered_kept,
            )
        delivered = None
        if not departure_key.startswith("no_deadline") and stored.started_at is not None:
            # A bounded epoch only: counting sessions over a fixed epoch would end the need for good.
            delivered = self._session_energy_since(stored.started_at)
        if delivered is not None and delivered > 0:
            return _EnergyResolution(
                kwh=max(0.0, requested - delivered), delivered_energy_trustworthy=False,
                basis="sessions", delivered_kwh=delivered,
            )
        return _EnergyResolution(kwh=requested, delivered_energy_trustworthy=False, basis="requested")

    def _session_energy_since(self, since: datetime) -> float | None:
        """The energy this charger's recorded sessions delivered since `since` (closed and open), or
        `None` when nothing records sessions."""
        store = domain_data(self._hass).session_store
        if store is None:
            return None
        sessions = [*store.closed_raw(self._entry_id)]
        open_session = store.open_raw(self._entry_id)
        if open_session is not None:
            sessions.append(open_session)
        return sum(
            session.energy_kwh for session in sessions if session.start >= since and session.energy_kwh > 0
        )

    def _execution_facts(self) -> tuple[str, str | None, str | None, int]:
        """What the charger is doing, and which application is installed.

        Without an executor: `not_applied`, nothing installed, nothing pending.
        """
        if self._executor is None:
            return (EXECUTION_NOT_APPLIED, None, None, self._attempt)
        return (
            self._executor.execution_state(),
            None if self._executor.applied is None else self._executor.applied.identity,
            None if self._executor.pending is None else self._executor.pending.identity,
            self._executor.attempt,
        )

    def _fresh_snapshot(
        self,
        settings: AutoSettings,
        state: AutoState,
        reason: AutoReason,
        calculated_at: datetime | None = None,
        *,
        entry: AreaEntry | None = None,
        price_snapshot: Any = None,
        proposal: PlanResult | None = None,
        missing: tuple[str, ...] = (),
        error_code: str | None = None,
        attempt: int | None = None,
        price_wait_action: str | None = None,
        publication_at: datetime | None = None,
        must_buy_kwh: float | None = None,
        history: history_wait.HistoryDecision | None = None,
        wait_rule: str | None = None,
        planned_vehicle_id: str | None = None,
    ) -> AutoSnapshot:
        """Build one immutable snapshot from the settings and whatever is known. `planned_vehicle_id` is the car a
        proposal's need was worked out for (`_EnergyResolution.vehicle_id`); without one the car is resolved here."""
        execution, applied_identity, pending_identity, latest_attempt = self._execution_facts()
        area_snapshot = price_snapshot
        fetched_at = None if area_snapshot is None else area_snapshot.fetched_at
        today = None if area_snapshot is None else area_snapshot.today.isoformat()
        tomorrow = None if area_snapshot is None else area_snapshot.tomorrow.isoformat()
        identity = None
        if area_snapshot is not None:
            stamp = None if fetched_at is None else fetched_at.isoformat()
            identity = f"{today}/{tomorrow}|{stamp or '-'}"
        return AutoSnapshot(
            state=state,
            reason=reason,
            settings_revision=settings.revision,
            generation=self._generation,
            calculated_at=calculated_at,
            area_id=entry.id if entry is not None else settings.area_id,
            currency=None if entry is None else entry.currency,
            major_unit=None if entry is None else entry.major_unit,
            minor_unit=None if entry is None else entry.minor_unit,
            timezone=None if entry is None else entry.tz,
            missing=missing,
            price_state=None if area_snapshot is None else area_snapshot.state,
            price_identity=identity,
            today=today,
            tomorrow=tomorrow,
            proposal=proposal,
            priced_slots=0 if proposal is None else proposal.priced_slots,
            unpriced_slots=0 if proposal is None else proposal.unpriced_slots,
            unpriced=False if proposal is None else proposal.unpriced,
            applied=False,
            in_process=proposal is not None,
            attempt=self._attempt if attempt is None else attempt,
            execution=execution,
            applied_identity=applied_identity,
            pending_identity=pending_identity,
            last_error_code=error_code,
            price_wait=price_wait_action,
            publication_at=publication_at,
            must_buy_kwh=must_buy_kwh,
            history=history,
            wait_rule=wait_rule,
            price_revision=self._price_revision,
            vehicle_id=self._target_vehicle(settings, planned_vehicle_id),
        )

    def _target_vehicle(self, settings: AutoSettings, planned: str | None = None) -> str | None:
        """The car a target is planned for (`AutoSnapshot.vehicle_id`): `planned`, the car the proposal's need was
        worked out for, else resolved as `live_vehicle_facts` resolves it; `None` for a plan of kWh, without a target
        percentage or with no car resolving."""
        if settings.driver != DRIVER_TARGET_SOC or settings.target.target_percent is None:
            return None
        if planned:
            return planned
        return resolve_target_vehicle(self._hass, settings.target.vehicle_id or None, settings.vehicle_ids)[0]

    async def _state_only(self, state: AutoState, reason: AutoReason) -> AutoSnapshot:
        """A snapshot for a state that needs no calculation.

        Carries the latest attempt rather than a calculation's own, describing the world as it is now.
        """
        execution, _applied, _pending, latest_attempt = self._execution_facts()
        return self._fresh_snapshot(
            self._effective(self._store.settings(self._entry_id)),
            state,
            reason,
            self._now(),
            attempt=latest_attempt,
        )

    def _publish(self, snapshot: AutoSnapshot, *, force: bool = False) -> None:
        """Store the snapshot, and tell listeners when it means something new.

        A snapshot from an older attempt than the boundary's latest is dropped. `force` is for states
        not about a calculation (a refusal, a shutdown).
        """
        if not force and self._executor is not None and not self._executor.current(snapshot.attempt):
            return
        self._snapshot = snapshot
        key = snapshot.meaningful_key()
        if not force and key == self._last_key:
            return
        self._last_key = key
        for listener in list(self._listeners):
            self._deliver(listener, snapshot)

    @staticmethod
    def _deliver(listener: Callable[[AutoSnapshot], None], snapshot: AutoSnapshot) -> None:
        """One listener failing is logged and must not stop the others."""
        try:
            listener(snapshot)
        except Exception as err:  # noqa: BLE001 - one listener must not stop the rest
            _LOGGER.warning("An Auto listener failed: %s", type(err).__name__)

    async def _apply(self, settings: AutoSettings, snapshot: AutoSnapshot, attempt: int) -> None:
        """Hand one usable proposal to the execution boundary, if the calculation still counts.

        The boundary re-checks attempt, settings, pause and live price identity inside its own lock.
        A failure in execution never breaks the preview.
        """
        if self._executor is None or not self._executor.current(attempt):
            return
        try:
            await self._executor.async_reconcile(settings, snapshot, attempt=attempt)
        except Exception as err:  # noqa: BLE001 - execution never breaks the preview
            _LOGGER.warning("An Auto application attempt failed: %s", type(err).__name__)

    async def _persist_proposal(self, settings: AutoSettings, snapshot: AutoSnapshot) -> bool:
        """Persist the summary of a proposal, for restart diagnostics only.

        Counts, timestamps, money and period starts; never intervals, documents or a live SoC. On
        reload it is historical and `applied` stays `False`.

        Returns whether the summary is durably stored (`True` when there was nothing to store). The
        failure is caught here because this runs in callbacks and tasks, and no exception text is logged.
        """
        proposal = snapshot.proposal
        if proposal is None or snapshot.calculated_at is None:
            return True
        stored = StoredProposal(
            calculated_at=snapshot.calculated_at,
            state=snapshot.state,
            reason=snapshot.reason,
            settings_revision=settings.revision,
            area_id=snapshot.area_id or "",
            slots_needed=proposal.slots_needed,
            priced_slots=proposal.priced_slots,
            unpriced_slots=proposal.unpriced_slots,
            delivered_kwh=proposal.delivered_kwh,
            estimated_cost=proposal.estimated_cost,
            distance_mil=proposal.distance_mil,
            period_starts=tuple(start.isoformat() for start, _ in proposal.periods),
            period_ends=tuple(end.isoformat() for _, end in proposal.periods),
            price_identity=snapshot.price_identity,
            unpriced=proposal.unpriced,
        )
        try:
            await self._store.async_update(self._entry_id, proposal=stored)
        except Exception as err:  # noqa: BLE001 - becomes a stable, redacted code
            _LOGGER.warning("Storing an Auto proposal summary failed: %s", type(err).__name__)
            return False
        return True


#: The settings' fiscal components and the names contract v2's `included` uses for them.
INCLUDED_NAME: Final = {"vat": "vat", "tax": "tax", "transfer": "grid_fee"}


async def _keep_nothing(_baseline: EnergyBaseline) -> None:
    """A preview's save of the count: nothing is kept."""


def expected_publication(entry: AreaEntry, missing_from: datetime) -> datetime:
    """When the prices from `missing_from` on are expected (aware UTC, margin included).

    The publication that fills a gap is the market day's (a London evening hour is the next Paris file),
    at the area's own stated time in its own zone (`publication`, 13:00 Brussels when unstated).
    """
    missing_day = missing_from.astimezone(time_zones.require_zone(entry.market_tz)).date()
    return price_wait.expected_publication_at(
        missing_day, zone=time_zones.require_zone(entry.publication.tz), local_time=entry.publication.local_time
    )


def component_included(entry: AreaEntry | None, component: str) -> bool:
    """Whether the area's published price already contains a fiscal component (`vat`, `tax`, `transfer`)."""
    return entry is not None and entry.includes(INCLUDED_NAME[component])


def fiscal_choice_for(
    settings: AutoSettings, entry: AreaEntry, holidays: frozenset[date] = frozenset()
) -> FiscalChoice | None:
    """What the fiscal figures resolve to for one area, or `None` when one cannot resolve.

    Exposes `AutoPlannerController._fiscal_for` so anything showing a price (the dashboard contract)
    prices it exactly as the plan did.
    """
    return AutoPlannerController._fiscal_for(settings, entry, holidays)


async def async_remove_auto_state(hass: HomeAssistant, entry_id: str) -> None:
    """An entry was deleted for good: remove its own Auto settings and proposal."""
    store = domain_data(hass).auto_store
    if store is not None:
        await store.async_remove(entry_id)


def _structural(before: EnergyBaseline, after: EnergyBaseline) -> bool:
    """Whether a reading changed more than the last reading itself: a drop pending or accepted, a
    register that started again. Only these are saved between calculations."""
    keep = ("last_register_kwh", "last_register_at", "previous_register_kwh", "charge_mark_s")
    return any(
        getattr(before, name) != getattr(after, name)
        for name in before.__dataclass_fields__
        if name not in keep
    )


def _ceiling_key(inputs: CarCeiling) -> tuple[Any, ...]:
    """What the car's plan under the demand ceiling is made from, comparable (kW to the watt)."""
    return (
        tuple(sorted((start, round(c.kw, 3), round(c.price, 3)) for start, c in inputs.ceilings.items())),
        tuple(sorted((start, round(kw, 3)) for start, kw in inputs.house_kw.items())),
        tuple(sorted((start, round(kw, 3)) for start, kw in inputs.others_kw.items())),
        inputs.tz,
    )
