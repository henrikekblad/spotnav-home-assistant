"""Home Assistant-facing site-capacity controller.

Reads the configured measurement entities and each associated charger's commanded state, normalizes
them through `site/site_capacity.py` and exposes the result to entities. The only write path is
`_async_apply_active_control`, which runs only when both `ACTIVE_CONTROL_READY` and this site's
`CONF_ACTIVE_CONTROL_ENABLED` option are set, and re-checks live measurements before each write.
With the option unset (the default) no charger service is ever called.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from typing import Any, cast, Literal

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import callback, Event, EventStateChangedData, EventStateReportedData, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.event import (
    async_call_later,
    async_track_state_change_event,
    async_track_state_report_event,
    async_track_time_interval,
)
from homeassistant.util import dt as dt_util

from ...const import (
    DOMAIN,
    SINGLE_PHASE_SITE_CONFLICT_ISSUE,
    CONF_CHARGER_PRIORITY,
    DEFAULT_CHARGER_PRIORITY,
    CONF_ACTIVE_CONTROL_ENABLED,
    CONF_BATTERY_AGGREGATE_POWER_ENTITY,
    CONF_HEAT,
    CONF_METER_BELONGS,
    CONF_HEAT_METER_ENTITY,
    CONF_BATTERY_DISCHARGE_POWER_ENTITY,
    CONF_BATTERY_PER_PHASE_SOURCE,
    CONF_BATTERY_POWER_INVERTED,
    CONF_CHARGER_ENTRY_IDS,
    CONF_DERIVED_ENTITIES,
    CONF_DIRECT_ENTITIES,
    CONF_GRID_POWER_INVERTED,
    CONF_GRID_POWER_SOURCE,
    CONF_MAIN_FUSE_A,
    CONF_MAX_AGE_S,
    CONF_MEASURED_CURRENT_SOURCE,
    CONF_MEASUREMENT_MODE,
    CONF_PHASE_WIRING,
    CONF_SITE_CURRENT_SIGNED,
    CONF_SITE_CURRENT_SOURCE,
    CONF_YIELD_STEPPING_ENABLED,
    DEFAULT_MAX_AGE_S,
    DEFAULT_MIN_CURRENT_A,
    REGULATOR_DEADBAND_A,
    REGULATOR_DWELL_S,
    yield_ceiling_a,
    DEFAULT_YIELD_STEPPING_ENABLED,
    MEASUREMENT_MODE_DERIVED,
    MEASUREMENT_MODE_DIRECT,
    SITE_RECOMPUTE_INTERVAL_S,
    SOLAR_PRIORITY_BATTERY_FIRST,
    SOLAR_PRIORITY_CAR_FIRST,
)
from ...heat.config import read_config as read_heat_config
from ..house_loads import BELONG_HEAT, stored_belongs
from ..phase_peaks import SAMPLE_S as PHASE_PEAKS_SAMPLE_S, SitePhasePeaks
from ..decision_recorder import DecisionRecorder
from ..site_history import SAMPLE_INTERVAL_S as HISTORY_SAMPLE_INTERVAL_S, SiteHistory
from ..demand_tracker import HOUR_S, SiteDemand, TargetMark
from ..house_forecast import SiteHouseForecast
from ..sun_review import SiteSunReview
from ..overload_episodes import OverloadEpisodes
from ...pricing.period_prices import period_price_slots
from ..demand_ceiling import SiteDemandCeiling
from ..priority import charger_rank, solar_priority
from ..shed_order import ShedOrder
from ..import_target import (
    ACTION_HELD,
    ACTION_PAUSED,
    ACTION_UNHELD,
    effective_target,
    EffectiveTarget,
    held_level_kw,
    HourBudget,
    member_w,
    stored_import_target_kw,
    TargetShare,
)
from ...execution.controller import (
    ChargingController,
    CurrentRestore,
    REGULATED_FLOORED,
    REGULATED_STOPPED,
    RegulatedWrite,
    RESTORE_FAILED,
    RESTORE_NOT_NEEDED,
    RESTORE_RESTORED,
)
from ...execution.chargers.base import WRITE_SESSION_START, WRITE_SOLAR
from ...execution.switched_current import measured_amps
from ...execution.yield_stepping import YieldConfig, YieldObservation, YieldStepper, YieldVerdict
from ...core.electric import PHASE_V, site_fuse_kw, site_phase_count, stored_safety_margin_a
from ...planning.grid_voltage import stored_voltage_between_phases_v
from ..does_not_fit import site_does_not_fit
from ..not_ready import site_not_ready
from ...planning.auto_settings import (
    IF_NOT_READY_ASK,
    IF_NOT_READY_HOLD,
    IF_NOT_READY_RELEASE,
    MANUAL_START,
    MANUAL_STOP,
    STRATEGY_HYBRID,
    STRATEGY_SOLAR,
)
from ...runtime import charger_data, controller_for, domain_data, preview_for
from ...util import amps_at_floor
from ...vehicles.capability import build_capability_snapshot, SiteCapabilitySnapshot
from ...battery.control import BatteryControl
from ...hardware_test import HardwareTest
from ...battery.runtime import BatteryShadow
from ...loads.runtime import SwitchLoadShadow
from ..measurement_problem import measurement_problem, MeasurementProblem, UNHEALTHY_STATES
from ..meter_cadence import ReportCadence, solar_liveness
from ..site_detection import (
    DEAD_PHASE_BELOW_V,
    DEAD_PHASE_HOLD_S,
    DEAD_PHASE_IDLE_A,
    DEAD_PHASE_IDLE_W,
    LIVE_PHASE_A,
    PHASE_CONFLICT_HOLD_S,
)
from ..site_detection import UPDATE_BEHAVIOUR
from ..solar_capability import solar_capability
from ..charger_test_hold import ChargerTestHold
from ...heat.control import HeatControl
from ...heat.water_heater_control import WaterHeaterControl
from ...pool.control import PoolSpaControl
from ...heat.zones_control import ZonesControl
from ...pool.runtime import PoolSpaShadow
from ...heat.runtime import HeatShadow
from ..solar_correction_shadow import SiteSolarCorrection
from ..solar_shadow import SiteSolarShadow
from ..measurement_source import (
    combine_power_pair,
    grid_power_source_from_dict,
    negative_phases,
    PhaseMeasurementSource,
    read_phase_measurement,
    source_from_dict,
)
from ..battery_probe import (
    BatteryProbe,
    car_minimum_power_w,
    held_band_a,
    PROBE_IDLE_BELOW_A,
    within_held_band,
)
from ..regulator_damping import DampingDecision, RegulatorDamper
from ..step_guard import CATCH_UP_S, charger_above_written, StepGuard
from ..regulator import (
    rate_limit_margin_a,
    allocate_regulator_decisions,
    applyability_failure,
    ApplyabilityFailure,
    classify_direction,
    confirmed_direction,
    DEFAULT_HELP_MARGIN_FACTOR,
    DEFAULT_MIN_CONSECUTIVE_CONFIRMATIONS,
    DEFAULT_ZERO_MARGIN_W,
    direction_phases,
    DirectionClass,
    magnitude_decision,
    magnitude_overload_lowering,
    MAGNITUDE_RAISE_REASON,
    is_import_overload,
    measurement_lost,
    MEASUREMENT_LOST_GRACE_S,
    MEASUREMENT_LOST_REASON,
    RegulatorDecision,
)
from ..current_sign import CurrentSignCheck
from ..grid_sign import (
    Change as GridSignChange,
    GridSignCheck,
    KIND_CURRENT as GRID_SIGN_CURRENT,
    KIND_POWER as GRID_SIGN_POWER,
    Reading as GridSignReading,
    Sample as GridSignSample,
)
from ..auto_phase import AutoPhaseTracker, drawn_phase
from ..site_capacity import (
    ACTIVE_CONTROL_READY,
    BatteryYieldEstimate,
    calculate_site_capacity,
    ChargerRequest,
    classify_apparent_power,
    classify_current,
    classify_phase_liveness,
    classify_power,
    classify_signed_current,
    classify_voltage,
    DerivedPhaseInput,
    DerivedPhaseMeasurement,
    DirectPhaseMeasurement,
    implausible_power,
    PhaseBasis,
    PhaseName,
    PHASES,
    phases_of,
    PhaseValue,
    resolve_worst_case_phases,
    SiteCalculationConfig,
    SiteCapacityResult,
)
from ..site_membership import find_site_membership_conflicts, SiteMembershipConflict


# Rolling window per phase for consecutive-direction confirmation; longer than
# DEFAULT_MIN_CONSECUTIVE_CONFIRMATIONS so one bad reading ages out.
_DIRECTION_HISTORY_LENGTH = 10

# Decisions kept per site for diagnostics and the debug bundle (oldest dropped first).
DECISION_LOG_LENGTH = 200

#: How long (seconds) a start on its way holds its share of the site's margin for other starts, when the
#: charger's own current has not shown it drawing by then (`SiteCapacityController.reserve_start`): longer
#: than a slow charger takes to answer a Start and a meter to report the draw.
START_RESERVATION_S = 120.0

#: How long (seconds) a charger just started (a start of ours sent, or the charger seen charging) may be credited
#: with the draw the site meter shows, while its own current still reads nothing (`_credited_measurements`). A
#: charger's own reading lags (OCPP meter values come every so often) while the site meter shows the car within
#: seconds; without the credit the car reads as house load and the regulator pauses its own start. Longer than the
#: charger has to acknowledge the start (`START_ACK_TIMEOUT_S`, 30 s) and a usual meter-value interval after it;
#: shorter than the start's reservation (`START_RESERVATION_S`). After it the charger's reading counts alone again.
START_CREDIT_S = 90.0
# A switch-only charger's site step (`_learn_switched_currents`) is learned only from an edge seen within this long
# of the start or stop SpotNav sent.
SWITCH_EDGE_COMMAND_S = 60.0
# The most a site step may show where neither a current setting nor the main fuse bounds it.
SWITCHED_FALLBACK_MAXIMUM_A = 32.0


#: How far (amps) a decision on a credited reading may go above what is credited on a phase and still stand: the
#: credit is the site meter's rise, which carries the house's own flicker. A decision that would raise the charger
#: further rests on the credit for an increase, which it never may (`allocate_regulator_decisions`): the decision on
#: the charger's own reading is taken instead.
START_CREDIT_RAISE_TOLERANCE_A = 1.0


@dataclass(frozen=True, slots=True)
class StartCredit:
    """A charger just started: the amps it was given, when (`_yield_now` seconds), the site's current per phase
    just before, so only what the site rose by since is credited, and what every other charger drew per phase
    then (its own reading or its credit), so a rise that is theirs is not credited to this one too. `seq` orders
    starts of the same moment. `battery_w` is the home battery's power (W, positive while it charges) with that
    baseline, on a fresh reading, else `None`, and `battery_phase_a` its current per phase (A, positive while it
    charges) where the site reads it per phase, else `None`: what the battery stopped drawing since hides as much of
    the car's draw from the site's rise."""

    amps: float
    since: float
    baseline_a: Mapping[PhaseName, float | None]
    others_a: Mapping[str, Mapping[PhaseName, float]]
    seq: int
    battery_w: float | None = None
    battery_phase_a: Mapping[PhaseName, float] | None = None


@dataclass(frozen=True, slots=True)
class RaiseCredit:
    """A raise the regulator wrote to a charger already drawing: when (epoch seconds, as `_written_at`), every current
    written to the charger since, by any path, with when (`writes`, oldest first, the raise itself first), the site's
    current and the charger's own reading per phase just before the raise, and what every other charger drew per phase
    then, so only what the site rose by since, and not on their account, may be the car's
    (`_raise_credited_measurements`)."""

    at: float
    writes: tuple[tuple[float, float], ...]
    baseline_a: Mapping[PhaseName, float | None]
    delivered_a: Mapping[PhaseName, float]
    others_a: Mapping[str, Mapping[PhaseName, float]]


#: How far (amps) the site's rise on a raised charger's phases may be from the step written and still be the car's
#: (`_raise_credited_measurements`): a car draws a little either side of what it is set to, and the site meter carries
#: the house's flicker. A rise further from the step is something else (a load that came on with it, a car that did not
#: take it) and is never credited.
RAISE_CREDIT_STEP_TOLERANCE_A = 1.0
#: How long (s) after a lowering (or a pause) written to a charger with a raise credit the car is given to come down,
#: about one site reading: a car takes a few seconds to ramp, so a site reading taken within this of the write may still
#: show it at the higher current. Only a site reading taken more than this after the write counts the lower current as
#: on the charger (`_raise_credit_in_force`), and only such a reading that is still over the limit ends the credit
#: (`_raise_credited_measurements`).
RAISE_CREDIT_LOWERING_SETTLE_S = 5.0


#: How many resumes of a charge balancing paused (`_async_maybe_resume_paused_charge`) may go out in any
#: `RESUME_WINDOW_S`, and how long (seconds) no resume goes out once one more would be due within it. A load that
#: comes and goes would otherwise cycle the relays as often as the dwell allows; with two resumes in ten minutes the
#: charger is paused at most three times in them, as Peblar allows (`PAUSE_WINDOW_S`, three pauses), like the battery
#: probe's own back-off. The charge's next window, a person's Start or solar still start it as before.
RESUME_LIMIT = 2
RESUME_WINDOW_S = 600.0
RESUME_BACKOFF_S = 900.0

#: How long (seconds) shutdown and turning active control off wait for the apply passes and the chargers'
#: operations they cancel to end.
RETIRE_TIMEOUT_S = 5.0

#: Where each site's shutdown in progress is kept, per entry id (`async_wait_for_shutdown`): a site set up again (a
#: reload, a retried setup) or removed waits for the copy before it to have handed back and saved, so two copies
#: never write to the plant at once and the old one never saves over the new one's stores.
SHUTDOWNS_KEY = f"{DOMAIN}_site_shutdowns"

# Battery charge power (W) from which the battery counts as charging for the limit explanation, and
# the remaining fuse margin (A) at or below which the site counts as sitting at its limit.
LIMIT_BATTERY_CHARGING_W = 300.0
LIMIT_AT_FUSE_MARGIN_A = 2.0

#: Why load balancing holds a car below what it asked for, where known.
LIMIT_CAUSE_BATTERY_SHARES_FUSE = "battery_shares_fuse"
LIMIT_CAUSE_HOUSE_CONSUMPTION = "house_consumption"
#: The site's measurement is lost and the car is held at its minimum until it is back (`_async_step_to_minimum`).
LIMIT_CAUSE_MEASUREMENT_LOST = "measurement_lost"
#: The site's import target holds the car below what the fuse allows (`_hold_to_import_target`), or paused it until
#: the next clock hour (`balancing_pause`).
LIMIT_CAUSE_IMPORT_TARGET = "import_target"
#: The import target's two decisions (`site/regulator.py`): a lowering, never an overload's.
REASON_IMPORT_TARGET_HELD = "import_target_held"
REASON_IMPORT_TARGET_PAUSED = "import_target_paused"
IMPORT_TARGET_REASONS = frozenset({REASON_IMPORT_TARGET_HELD, REASON_IMPORT_TARGET_PAUSED})
#: Why the import target is not applied besides the hour itself (`site/import_target.py` names the rest).
TARGET_NOT_APPLIED_LOAD_BALANCING_OFF = "load_balancing_off"
TARGET_NOT_APPLIED_BATTERY_UNKNOWN = "battery_unknown"
#: No import target is set and the price's power level does not hold in the running hour: nothing to hold to.
TARGET_NOT_APPLIED_OUTSIDE_LEVEL = "outside_power_level"
#: How many hours ahead a plan is capped in the power level's hours when there is no house forecast
#: (`import_target_plan_kw_by_hour`).
PLAN_LEVEL_HOURS = 48
#: Why a person's set-aside was refused (`async_release_import_target`).
ERROR_NO_IMPORT_TARGET = "spotnav_no_import_target"
#: What a set-aside with no departure ahead (a person's Start, a plan without one) is kept as, followed by "/" and the
#: moment it was given (`_unplug_release_since`): until the car is unplugged, the car ends the charge by itself, or the
#: next local noon, whichever comes first, so a release always ends by then, even on a charger that never reports a plug state.
RELEASED_UNTIL_UNPLUG = "until_unplug"
#: The local hour an until-unplug set-aside ends at the latest, at least `RELEASED_UNTIL_UNPLUG_LEAST` after it was
#: given: one given at 11:59 lasts to the next day's noon.
RELEASED_UNTIL_UNPLUG_LATEST_HOUR = 12
RELEASED_UNTIL_UNPLUG_LEAST = timedelta(hours=6)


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
ERROR_STALE_DEPARTURE = "spotnav_stale_departure"
#: "Take what fits" asked for a charge with no plan's departure ahead (`async_take_what_fits`).
ERROR_NO_DEPARTURE = "spotnav_no_departure"
#: The one choice a person may make for one departure only (`async_take_what_fits`).
ACKNOWLEDGED_TAKES_WHAT_FITS = "takes_what_fits"
#: "Later departure" asked where no later departure fits within the prices held (`async_later_departure`).
ERROR_NO_LATER_DEPARTURE = "spotnav_no_later_departure"
#: The target's own code failed (`_compute_regulator_decisions`): the fuse's decisions went as they were.
TARGET_NOT_APPLIED_ERROR = "error"
#: Why the target could not hold a charger it would hold (`import_target_snapshot`'s `inert`): a phase it draws on has
#: no fresh signed reading or none of the charger's own, or a lowering would turn a phase from import to export.
TARGET_INERT_NOT_JUDGED = "phase_cannot_be_judged"
TARGET_INERT_EXPORTING = "phase_exporting"
#: How many of the house's last measured hours a plan under the import target takes its typical load from
#: (`import_target_plan_kw`).
TARGET_HOUSE_HOURS = 24
#: What a charger's minute row says the import target does to it (`import_target_charger_row`).
TARGET_ROW_ACTIONS = {ACTION_UNHELD: "exempt"}
#: The regulator kept a charger where it was rather than raise it on a phase whose active power sits still
#: (`regulator._decide_phase`'s `held_still`); no yield step, probe or resume raises it either.
REASON_HELD_STILL_NO_RAISE = "held_still_no_raise"
#: Where a release of the import target came from (`async_release_import_target`'s `source`, in the change log).
RELEASE_SOURCE_PLAN = "plan"
#: Why a release ended (`_release_end`, in the change log).
RELEASE_END_DEPARTURE_PASSED = "departure_passed"
RELEASE_END_UNPLUGGED = "unplugged"
RELEASE_END_CHARGE_ENDED = "charge_ended"
RELEASE_END_NOON = "noon"
RELEASE_END_DEPARTURE_CHANGED = "departure_changed"
RELEASE_END_TARGET_REMOVED = "target_removed"
#: The import target's state as the change log tells its transitions: off (no target), applied, or why not.
TARGET_STATE_OFF = "off"
TARGET_STATE_APPLIED = "applied"

#: How far (amps) above its minimum a charger's own fresh reading must be for a charger whose current the site does
#: not know to count as drawing above it, once the site's measurement is lost: a car at its minimum reads a little
#: either side of it.
MEASUREMENT_LOST_ABOVE_MINIMUM_A = 1.0

#: How far back (seconds) a rise of the home battery's power counts (`_battery_takes_the_fuse`): a battery that
#: begins its own grid charge at a quarter-hour's boundary reads a few hundred watts at first and its full power
#: seconds later.
BATTERY_RISE_WINDOW_S = 60.0

#: The regulator decision a charger whose own reading is too old to decide on gets (`site/regulator.py`). An OCPP
#: charger sends no meter values while no transaction runs, so a charger load balancing stopped reads its last value,
#: unchanged and unreported, for as long as it is stopped.
REASON_CHARGER_MEASUREMENT_UNUSABLE = "charger_measurement_unusable"
REASON_MAGNITUDE_LOWERING = "lowering_overload_on_current_magnitude_direction_unknown"
# The regulator's raise of a charge on a phase whose direction is not known, within the room the measured |I| leaves
# (`regulator.magnitude_decision`): written on its own path (`_async_apply_magnitude_raise`), which needs no signed
# power, with the step guard's margin and the damper's deadband and dwell as any raise.
REASON_MAGNITUDE_RAISE = MAGNITUDE_RAISE_REASON
# The regulator's reasons for deciding nothing on a charger because a phase's direction is not known: an overload by
# |I| still lowers it (`magnitude_overload_lowering`), a charge below its request is raised within the room |I| leaves
# (`magnitude_decision`), and a charge that lowering paused is still resumed.
DIRECTION_UNKNOWN_REASONS = frozenset({"phase_direction_unknown", "phase_direction_unknown_at_charge_start"})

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


#: The regulator writes kept per charger, newest last, to tell which of them a site reading may already show
#: (`_written_at_reading`).
_WRITES_KEPT = 4

#: How long (s) one site calculation stands for the same readings (`SiteCapacityController._calculate`). A reading's
#: age is taken when it is calculated, so a result is reused only within this, and only while no reading changed.
CALCULATION_REUSE_S = 1.0


@dataclass(frozen=True, slots=True)
class BalancingPauseState:
    """A charge load balancing holds back, as the status says it: when it is tried again (`None`: as soon as there
    is room, with no time to name) and why there is no room (`LIMIT_CAUSE_*`)."""

    retry_at: datetime | None
    cause: str


@dataclass(frozen=True, slots=True)
class ImportTargetStatus:
    """What the site's import target does to one charger now (`SiteCapacityController.import_target_status`): the
    target and the hour's mean so far (kW); the amps it holds the charger to (`None`: not held); the end of the hour
    it is paused to (`None`: not paused by it); the departure it is set aside for (`None`: not); and whether the
    house alone ends the hour above the target."""

    target_kw: float
    #: The import target as set; below `target_kw` where the month's free level lifts it this hour.
    set_kw: float
    hour_kw: float
    held_a: float | None
    paused_until: datetime | None
    released_for: str | None
    house_over: bool
    #: Whether the plan's own choice set it aside (`released_for` then says until when), not a person's press.
    released_automatically: bool = False
    #: The departure the charge will miss under the target, and by how much (`TargetRisk`), else `None`.
    at_risk: TargetRisk | None = None
    #: What a release would mean, for the card's confirmation: until when it would last (the plan's departure ahead,
    #: `None`: until the car is unplugged), and the hour's import it may reach (kW, whole: the house's typical load and
    #: the charge's full power at its setting; `None` when not known).
    release_until: str | None = None
    release_peak_kw: float | None = None


@dataclass(frozen=True, slots=True)
class TargetRisk:
    """A plan's departure the import target makes it miss (`SiteCapacityController._hold_to_import_target`): the
    departure (ISO), the energy (kWh) the held power leaves short of it, and the target."""

    departure: str
    missing_kwh: float
    target_kw: float
    #: The plan's `if_not_ready`: `ask` is told and offered "Release the import target for this charge", `hold` only said, `release` set aside.
    choice: str = IF_NOT_READY_ASK
    #: The import target as set, below `target_kw` where the month's peak lifts the running hour (`None`: the same).
    set_kw: float | None = None
    #: What the plan still needs by the departure (kWh), of which `missing_kwh` does not fit (`None`: not known).
    need_kwh: float | None = None
    #: The earliest whole hour after the departure (ISO) by which it all fits under the same ceiling within the prices
    #: held (`import_target.later_departure`), `None` where none does: what "Later departure" moves it to.
    later_departure: str | None = None

#: Decision-log details of the battery-on-the-fuse handling (`site/battery_probe.py`).
DETAIL_HELD_BATTERY_AT_LIMIT = "held_battery_at_limit"
#: Decision-log detail of a proposal held because a meter load balancing reads updates too seldom
#: (`site/meter_cadence.py`).
DETAIL_HELD_METER_TOO_SLOW = "meter_too_slow"

_LOGGER = logging.getLogger(__name__)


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


#: Stable codes of the active-control transitions that are not a charger's own restore code.
RESTORE_CHARGER_NOT_LOADED = "charger_not_loaded"
RESTORE_MEMBERSHIP_CONFLICT = "membership_conflict"

ENABLE_ENABLED = "enabled"
ENABLE_ALREADY = "already_enabled"
ENABLE_UNAVAILABLE = "active_control_unavailable"


class SiteControllerClosed(Exception):
    """The controller was shut down (its entry unloaded or reloading): it accepts no transition."""


@dataclass(frozen=True, slots=True)
class ChargerRestoreReport:
    """One member charger's part of an off transition."""

    charger_entry_id: str
    restore: CurrentRestore


@dataclass(frozen=True, slots=True)
class RestoreReport:
    """What disabling active control did about currents balancing may have lowered.

    `outcome` is `failed` if any charger's restore failed, else `restored` if any was written and
    confirmed, else `not_needed`. Never `restored` while a charger is still unrestored.
    """

    outcome: str
    chargers: tuple[ChargerRestoreReport, ...]


@dataclass(frozen=True, slots=True)
class SiteEvaluation:
    """What the site's sensors read besides `result`, computed once per evaluation in `_recompute`.

    Building these (the capability snapshot re-reads every measurement and charger; the measured
    currents and the grid power read states) per entity and per state write made a sensor update
    slow, so the entities read this and never recompute.
    """

    capability: SiteCapabilitySnapshot
    charger_measured_current: Mapping[str, DirectPhaseMeasurement | None]
    grid_power: dict[str, Any]


ChargerRouteKind = Literal[
    "held",
    "switch_only",
    "battery_probe",
    "step_to_minimum",
    "resume_direction_unknown",
    "resume_or_probe_unusable",
    "no_proposal",
    "magnitude_lowering",
    "magnitude_raise",
    "regulate",
]


@dataclass(frozen=True, slots=True)
class ChargerRoute:
    """Which path one charger's step takes (`SiteCapacityController._charger_route`), decided before anything is
    awaited; `regulate` is the regulator's own current, decided by `_regulation_start` and `_decide_regulated_step`.
    `detail`/`detail_phase` name a hold, `probe` the running battery probe, `lost` how the measurement is lost."""

    kind: ChargerRouteKind
    detail: str | None = None
    detail_phase: PhaseName | None = None
    probe: Any = None
    lost: ApplyabilityFailure | None = None


@dataclass(frozen=True, slots=True)
class RegulationStart:
    """A regulated step as it stands before the resume and the battery probe are awaited
    (`SiteCapacityController._regulation_start`): the decision with an overload's proposal capped at what was
    written, what is taken to be on the charger (`previous_setpoint`), what was written (`written_a`), and whether a
    lowering is due."""

    decision: RegulatorDecision
    proposed: float
    damper: RegulatorDamper
    previous_setpoint: float | None
    written_a: float | None
    overload: bool
    lowering_due: bool


RegulatedStepKind = Literal["held", "must_lower", "write", "stopped"]


def regulated_setpoint(current_a: float, floor_a: float) -> int | float:
    """The damped current as the regulator writes it. An AC charger's (floor 6 A): rounded to the nearest ampere, as
    ever. A charger whose floor is below 6 A (a DC charger, `execution/chargers/sigenergy.py`): rounded down, never
    above the damped current (a yield step from a fractional floor, 3.77 + 2 = 5.77 A at 230 V, would otherwise be
    written as 6 A, past the stepper's licence), and its floor as it is, never rounded down to a whole ampere into a
    pause."""
    if floor_a < DEFAULT_MIN_CURRENT_A:
        return amps_at_floor(current_a + 1e-9, floor_a)
    return amps_at_floor(current_a, floor_a, rounding=round)


@dataclass(frozen=True, slots=True)
class RegulatedStep:
    """What a regulated step does (`SiteCapacityController._decide_regulated_step`), carried out by
    `_async_take_regulated_step`: a hold (logged, with what was written given back to the damper first when
    `restore_written_a` is set and differs), a must-lower to `target_a`, a write of `setpoint` under `damping`, or
    nothing because active control was turned off or the site closed (`stopped`)."""

    kind: RegulatedStepKind
    decision: RegulatorDecision
    yield_verdict: YieldVerdict | None = None
    detail: str | None = None
    restore_written_a: float | None = None
    target_a: float | None = None
    damping: DampingDecision | None = None
    setpoint: int | float | None = None
    site_read_at: float | None = None
    phases_read_at: Mapping[PhaseName, float | None] | None = None


def _phase_count(site: Any) -> int | None:
    """A site controller's phase count (`SiteCapacityController.site_phases`), `None` for a stand-in without one."""
    phases = getattr(site, "site_phases", None)
    return len(phases) if isinstance(phases, tuple) and phases else None


class SiteCapacityController:
    """Computes and exposes the site capacity snapshot and, when opted in, applies active control.

    `membership_conflicts` is computed live: a charger shared with another site entry blocks the
    apply step (the regulator calculation continues), so a charger of doubtful ownership is never
    written from here, but for an import overload's lowering.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str, config: dict[str, Any]) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self.config = config
        # The last site calculation, the readings it was made from and when (`_calculate`).
        self._calculation: tuple[tuple[Any, ...], datetime, SiteCapacityResult] | None = None
        self._reading_entities: tuple[str, ...] | None = None
        # A recompute queued for the next turn of the event loop (`_schedule_recompute`).
        self._recompute_pending = False
        self._timer_cancel: Callable[[], None] | None = None
        self._state_listener_cancel: Callable[[], None] | None = None
        self._controller_listener_cancels: list[Callable[[], None]] = []
        # The chargers' start caps: kept past `_halt` until the hand-back has ended (`release_start_caps`).
        self._start_cap_cancels: list[Callable[[], None]] = []
        self._listeners: set[Callable[[], None]] = set()
        # A solar coordinator's re-render is on its way to the listeners (`notify_solar_surplus_changed`).
        self._rerendering = False
        # The latest active-control apply pass, and whether one was created and has not begun yet (two
        # recomputes in one tick make one pass). A pass only decides and spawns: each charger's step runs as
        # that charger's own task (`_charger_ops`), so a pass never waits for a charger's slow command before
        # the next pass may run.
        self._apply_task: asyncio.Task[None] | None = None
        self._apply_pending = False
        # Every pass still running (awaiting the steps it spawned), for shutdown and disable.
        self._apply_passes: set[asyncio.Task[None]] = set()
        # The one operation in flight per charger (a write, a resume, a probe's start or pass): a pass skips
        # a charger while its previous operation runs, and runs again when that one returns
        # (`_skipped_while_busy`), so a newer decision (a lowering one above all) goes out at once.
        self._charger_ops: dict[str, asyncio.Task[None]] = {}
        self._skipped_while_busy: set[str] = set()
        # Switch-only pauses that could not be sent in a pass, with the phases they were to free: the pass that
        # sent them pauses the chargers it held at their minimum on those phases instead (`_async_pause_fallbacks`).
        self._failed_switched_pauses: list[tuple[str, frozenset[PhaseName]]] = []
        # Serialises active-control transitions for this instance; a transition on a closed (shut-
        # down) controller is refused.
        self.transition_lock = asyncio.Lock()
        self._closed = False
        # The one shutdown (`async_shutdown`): every caller awaits the same task.
        self._shutdown_task: asyncio.Task[None] | None = None
        # The back-fill from Home Assistant's statistics while it runs (`async_start_backfill`), cancelled at shutdown.
        self._backfill_task: asyncio.Task[None] | None = None
        # Per-charger damping state (`site/regulator_damping.py`).
        self._dampers: dict[str, RegulatorDamper] = {}
        # Per-charger step guard (`site/step_guard.py`): no step to the edge, no cut on a stale reading.
        self._step_guards: dict[str, StepGuard] = {}
        # Per-charger yield steppers, created lazily; an options change reloads the entry and builds
        # a fresh controller.
        self._yield_steppers: dict[str, YieldStepper] = {}
        # Latest yield verdict per charger, for the diagnostic attribute only; never read back into
        # a decision.
        self._yield_stepping_last: dict[str, dict[str, Any]] = {}
        # Per-charger battery probes (`site/battery_probe.py`), created lazily, and the one timer
        # that re-evaluates a running probe when its window ends.
        self._battery_probes: dict[str, BatteryProbe] = {}
        # When a paused charge first had headroom for its minimum again (for the resume's dwell).
        self._resume_ready_since: dict[str, float] = {}
        # When each charger's paused charge was last resumed (within `RESUME_WINDOW_S`), and until when no resume
        # goes out after it was resumed `RESUME_LIMIT` times in it.
        self._resume_times: dict[str, deque[float]] = {}
        self._resume_backoff_until: dict[str, float] = {}
        self._probe_timer_cancel: Callable[[], None] | None = None
        # When (`_yield_now`) the probe timer is armed for, and every probe check still due.
        self._probe_timer_due: float | None = None
        self._probe_checks_due: set[float] = set()
        # The probe's start and passes (`site/battery_probe_runner.py`): it keeps its state here, above.
        from ..battery_probe_runner import BatteryProbeRunner  # noqa: PLC0415 - it imports us

        self._battery_probe_runner = BatteryProbeRunner(self)
        # Last logged yield-stepping signature per charger (logged once per change).
        self._logged_yield_stepping: dict[str, tuple[Any, ...]] = {}
        # Clock for `YieldObservation.now`, in seconds. Monotonic so a wall-clock step cannot freeze
        # the stepper; replaceable in tests.
        self._yield_now: Callable[[], float] = time.monotonic
        # A derived site's L2 and L3 read as having no supply (`_dead_other_phases`): since when (`_yield_now`
        # seconds) they have read so without a break, whether they have done so for `DEAD_PHASE_HOLD_S` once, and
        # whether either was ever seen live since the start (then the site stays three-phase until a restart).
        self._dead_phases_since: float | None = None
        self._dead_phases_held = False
        self._other_phase_seen_live = False
        # When (UTC) the hold above was taken (logged once then), for the diagnostics; and the site's phases as the
        # last recompute judged them (`site_phases`), `None` until the first.
        self._dead_phases_held_at: datetime | None = None
        self._site_phases: tuple[PhaseName, ...] | None = None
        # A site set up as single-phase whose charger draws on more than one phase (`_single_phase_conflict`): since
        # when (`_yield_now`) one has read so without a break, the charger it stands for once it has for
        # `PHASE_CONFLICT_HOLD_S` (it then stands until the site's settings change), the settings it was judged on,
        # and whether its Repairs issue is raised.
        self._phase_conflict_since: float | None = None
        self._phase_conflict_charger: str | None = None
        self._phase_conflict_config: str | None = None
        self._phase_conflict_issue_raised = False
        # Each "Automatic" single-phase charger's followed phase (`site/auto_phase.py`), by `_yield_now`.
        self._auto_phases: dict[str, AutoPhaseTracker] = {}
        # Starts on their way, per charger: the amps a start was given, the phases it draws from, and until
        # when (`_yield_now` seconds) the reservation holds. What another start may take is the measured
        # margin less what these have not drawn yet (`start_allowance_a`). A charger whose own current cannot
        # be read holds its whole share until it can or the time is up: a fall of the site's margin may be
        # another load, and counting a start twice is the safe side.
        self._start_reservations: dict[str, tuple[float, tuple[PhaseName, ...], float]] = {}
        # On a direct site, where the sun and active control may each write a charger of their own: the sun's
        # writes and active control's raises, held the same way until the charger draws them or
        # `START_RESERVATION_S` pass, so neither writer is given the room the other has just given away
        # (`_reserved_by_others_a`, `_solar_reserved_a`). What a charger already draws is in the site's reading.
        self._solar_write_reservations: dict[str, tuple[float, tuple[PhaseName, ...], float]] = {}
        self._regulator_write_reservations: dict[str, tuple[float, tuple[PhaseName, ...], float]] = {}
        # Chargers just started, credited with the draw the site shows while their own reading lags
        # (`_credited_measurements`); what was credited per phase on the last decision; and whether each charger was
        # seen charging at the last recompute (a charger seen on by itself is credited as a start of ours is).
        self._start_credits: dict[str, StartCredit] = {}
        self._credited_a: dict[str, dict[PhaseName, float]] = {}
        self._start_credit_seq = 0
        # The home battery's power (W) and its current per phase on fresh readings at the last recompute
        # (`_battery_reading`), the baseline of a start seen then.
        self._recompute_battery: tuple[float | None, dict[PhaseName, float] | None] = (None, None)
        # The regulator's last raise of a charger already drawing, credited the same way until the charger's own
        # reading has had the time to show it (`_raise_credited_measurements`), and what it credited per phase on the
        # last decision.
        self._raise_credits: dict[str, RaiseCredit] = {}
        self._raise_credited_a: dict[str, dict[PhaseName, float]] = {}
        self._seen_charging: dict[str, bool] = {}
        # A switch-only charger with no reading of its own (`_learn_switched_currents`): whether it was seen charging,
        # and the site's phase currents net of the other chargers' own readings on the last recompute.
        self._switched_seen_charging: dict[str, bool] = {}
        self._switched_net_site: dict[str, dict[PhaseName, float | None]] = {}
        # The home battery's power on recent recomputes (`_yield_now` seconds, W), for a rise toward a charge.
        self._battery_samples: deque[tuple[float, float]] = deque()
        # The regulator's own writes per charger (`_async_write_regulated`): when (wall clock), the current written
        # and the one in force before it (`None` when not known), newest last.
        self._regulated_writes: dict[str, deque[tuple[datetime, float, float | None]]] = {}
        # When (epoch seconds) a current last went to each charger by any path the site knows of: its regulator, a
        # resume or probe, or a write it was told of (`note_charger_write`). An overload trusts the charger's own
        # reading over the damper's memory only on a reading taken after that (`charger_above_written`).
        self._written_at: dict[str, float] = {}
        # Last logged apply outcome per charger, so a line is emitted per change rather than per
        # recompute.
        self._logged_apply_outcomes: dict[str, tuple[Any, ...]] = {}
        # Bounded in-memory log of what the regulator did, newest last; read through
        # `regulator_decision_log` by the diagnostics and the debug bundle, never by a decision.
        self._decision_log: deque[dict[str, Any]] = deque(maxlen=DECISION_LOG_LENGTH)
        # The last 24 hours, one row a minute (`site/site_history.py`), for the debug bundle only.
        self._history = SiteHistory(hass, entry_id)
        # Per clock hour what each load's plan said at the hour's start, what ran and why (`site/decision_recorder.py`),
        # for the Plan tab's past days.
        self.decision_history = DecisionRecorder(hass, entry_id)
        self._history_cancel: Callable[[], None] | None = None
        # The house's own current per phase, its hourly peaks of the last weeks (`site/phase_peaks.py`), for the home
        # battery's grid charge cap; sampled every `PHASE_PEAKS_SAMPLE_S` from what the site already holds.
        self.phase_peaks = SitePhasePeaks(hass, entry_id)
        self._phase_peaks_cancel: Callable[[], None] | None = None
        # Each clock hour's mean import, for a demand charge and the import target (`site/demand_tracker.py`). Its
        # clock is the electricity price's area's (`_demand_zone`), resolved again at most every
        # `_DEMAND_ZONE_TTL_S`. Only the import target reads it for a decision (`_hold_to_import_target`).
        self.demand = SiteDemand(hass, entry_id, _home_zone(hass))
        # The house's expected load hour by hour (`site/house_forecast.py`), refreshed when an hour completes: shown
        # (the site state sensor's `forecast`, the diagnostics), counted on by a plan under the import target (its net
        # import forecast, `plan_kw_by_hour`) and by the battery plan (the house's whole load on a battery site).
        # The soft ceiling under the demand charge, in shadow (`site/demand_ceiling.py`): worked out from the month's
        # peaks and the house forecast as they move, shown and logged, read by no plan yet.
        self.demand_ceiling = SiteDemandCeiling(self)
        self.house_forecast = SiteHouseForecast(
            hass,
            entry_id,
            self.demand,
            flat_kw=self._typical_house_kw,
            has_battery=self.has_battery_reading,
            heat_setting=self._heat_meter_setting,
            heat_zones=self._heat_zones,
            heat_moved=self._heat_moved_meters,
            outdoor_setting=self._heat_outdoor_sensor,
        )
        # A broken statistic hour of a heat zone stays out of the heat split's learning.
        self.house_forecast.heat.cap_kw = self._main_fuse_kw
        # The cars' energy per hour, for the whole load's hours filled from the statistics: set by the integration's
        # setup (`__init__.py`, `api/house.async_car_kwh_by_hour`), since the site never imports the API.
        # The sun's value per quarter hour on a site without a home battery, reviewed each night (`site/sun_review.py`):
        # the house card's Earnings tab and Money section. Shown only.
        self.sun_review = SiteSunReview(
            hass,
            entry_id,
            self.demand,
            has_battery=lambda: self.battery_shadow.facts.battery_entity_id is not None,
            prices=lambda period: period_price_slots(hass, entry_id, period),
        )
        # The fuse's overload episodes for the year's review (`site/overload_episodes.py`): counted only, never read
        # by a decision; the year review sets its listener (`year_review/runtime.py`).
        self.overload_episodes = OverloadEpisodes()
        self._demand_zone: tuple[float, str] | None = None
        # The import target (`_hold_to_import_target`), as of the last recompute: the hour's budget (`None` while not
        # applied, and why), what it does to each charger, and which chargers' decisions it lowered. Per charger the
        # hour the target paused it in (it stays paused until the next) and the departure it set the target aside
        # for. Not persisted: after a restart the hour's budget decides again from the hour the tracker kept.
        self._target_budget: HourBudget | None = None
        # The level the hold keeps the running hour under (`ImportTargetHold._effective_import_target`), as of the
        # last recompute, with the key it was worked out for (the month's peaks change only when an hour completes).
        # The running hour's hold only: plans and the later hours of the departure's check count on the target as set.
        self._target_effective: EffectiveTarget | None = None
        self._target_effective_key: tuple[Any, ...] | None = None
        self._target_not_applied: str | None = None
        self._target_shares: dict[str, TargetShare] = {}
        self._target_lowered: set[str] = set()
        self._target_raise_lock: dict[str, float] = {}
        # Each member's wait for its next current write as the last share saw it (diagnostics only).
        self._target_write_wait: dict[str, float] = {}
        # Why the target paused a charger this hour, where a rule beyond the share decided (`slow_charger`): the
        # pause's hour and reason, for the diagnostics and the change log.
        self._target_pause_reasons: dict[str, tuple[datetime, str]] = {}
        # The amps the target last held each charger to this hour (the lock in the hour's last minutes keeps no more),
        # the chargers the lock alone kept from a raise, and the chargers the target could not hold, and why.
        self._target_last_cap: dict[str, tuple[datetime, float]] = {}
        self._target_locked: set[str] = set()
        self._target_inert: dict[str, str] = {}
        # The chargers the target lowered this pass, but not as far as their share: the floor stopped it.
        self._target_floor_limited: set[str] = set()
        self._target_failed_logged = False
        self._target_paused_hour: dict[str, datetime] = {}
        self._target_pause_pending: dict[str, datetime] = {}
        # Per charger the departure (ISO) a person set the import target aside until (`async_release_import_target`),
        # kept in the site's store so a restart keeps it; and the departures the target makes a plan miss.
        self._target_released: dict[str, str] = {}
        self._target_release_store: Store[dict[str, Any]] = Store(
            hass, 1, f"{DOMAIN}.import_target_release.{entry_id}"
        )
        self._target_risk: dict[str, TargetRisk] = {}
        # Per charger the departure (ISO, as the plan has it) a person chose "Take what fits" for
        # (`async_take_what_fits`): that departure alone is held as `if_not_ready` `hold` would (said, never told),
        # whatever the lasting `if_not_ready`. Kept beside the set-asides, ended by the same rules (`_prune_released`).
        self._target_acknowledged: dict[str, str] = {}
        # Per charger a person's "Later departure" (`async_later_departure`): `(departure moved, departure it moves
        # to)`, as instants. The charger's plan is made for the later one in place of the one moved
        # (`later_departure_for`), for this departure only; kept beside the set-asides, ended at the later departure,
        # an unplug, or another departure (`_prune_released`, `drop_later_departure`).
        self._target_later: dict[str, tuple[datetime, datetime]] = {}
        # The departures a plan's own choice (`if_not_ready` `release`) sets the target aside for, while holding
        # would miss them: decided again on every recompute, never stored.
        self._target_auto_released: dict[str, str] = {}
        # The import target's change log lives with the minute rows (`SiteHistory.note_target`), kept 24 hours across
        # restarts; the state it last told (`_note_target_state`).
        self._target_logged_state: str | None = None
        self._target_noticed: dict[str, tuple[str, float]] = {}
        # The hold itself (`site/import_target_hold.py`): it keeps its state here, above.
        from ..import_target_hold import ImportTargetHold  # noqa: PLC0415 - it imports us

        self._import_target_hold = ImportTargetHold(self)
        # One shed order under the hold's ceiling (`site/shed_order.py`): battery, water heater, car, heat; run by the
        # hold on its own projection, kept in memory only.
        # Nothing is shed for a while after a start: what ended before it is not known (`ShedOrder`).
        self.shed_order = ShedOrder(started_at=dt_util.utcnow())
        # Logging-only memory of the last conflict list; `membership_conflicts` itself is always
        # live.
        self._last_logged_conflicts: list[SiteMembershipConflict] = self.membership_conflicts
        # Per-phase rolling direction classifications for the regulator's confirmation
        # requirement. Not persisted: an empty history means nothing is confirmed yet.
        self._direction_history: dict[PhaseName, deque[DirectionClass | None]] = {
            phase: deque(maxlen=_DIRECTION_HISTORY_LENGTH) for phase in PHASES
        }
        # Last seen `last_reported` of each phase's active-power entity, to detect a genuinely new
        # report (see `_update_direction_history`). `None` means not observed or unavailable.
        self._last_seen_active_power_report_at: dict[PhaseName, datetime | None] = {
            phase: None for phase in PHASES
        }
        # A direct site's signed current, confirmed per phase against the meter's total before its sign is
        # taken as the phase's direction (`site/current_sign.py`). Not persisted.
        self._current_sign = CurrentSignCheck(
            zero_margin_w=DEFAULT_ZERO_MARGIN_W, min_agreements=DEFAULT_MIN_CONSECUTIVE_CONFIRMATIONS
        )
        # On a direct site, per charger in a charge: whether its direction was known when the charge started,
        # which keeps the charge's current writer (active control or the sun) until it ends
        # (`_update_charge_writers`). Not persisted: a charge found running after a restart starts unknown.
        self._direction_at_charge_start: dict[str, bool] = {}
        # How often each measurement entity reports (`site/meter_cadence.py`): fed from every state
        # write Home Assistant reports, changed or not, and sampled on each recompute.
        self._cadence = ReportCadence()
        self._report_listener_cancel: Callable[[], None] | None = None
        # Per charger load balancing governs, since when (`_yield_now`) the site's measurement has been lost on a
        # phase it may draw on (`_update_measurement_lost`); and how often, and when last (wall clock), a charger was
        # stepped to its minimum for it (`measurement_lost_snapshot`).
        self._measurement_lost_since: dict[str, float] = {}
        self._measurement_lost_stepped: set[str] = set()
        self._measurement_lost_steps = 0
        self._measurement_lost_last_step_at: datetime | None = None
        # Since when (`_yield_now`) the site's measurement has been unhealthy at all (`UNHEALTHY_STATES`), whichever
        # charger it concerns; the status line waits on it (`lasting_measurement_problem`).
        self._measurement_unhealthy_since: float | None = None
        # Whether the grid reading's sign looks set the wrong way, from what the chargers' own steps do to it
        # (`site/grid_sign.py`). Only ever a warning: no setting is changed here. The tally is kept in the site's
        # store, so a restart keeps it, and dropped once the setting it was counted under is changed.
        self._grid_sign = GridSignCheck(self._grid_sign_flags())
        self._grid_sign_store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.grid_sign.{entry_id}")
        # A changed tally not yet written: written at the latest when the site shuts down (a reload, a restart).
        self._grid_sign_unsaved = False
        # The site's home battery in shadow (`battery/runtime.py`): its facts and what SpotNav would do with it,
        # logged and never written.
        self.battery_shadow = BatteryShadow(hass, self)
        # SpotNav's battery and export-limit control (`battery/control/`): behind the site's gate (`battery/gate.py`,
        # off and "shadow only" by default), fed by the battery plan's running slot and the hold for the car. Started
        # in the background after the shadow (its restore may wait for the battery's integration); shut down first.
        self.battery_control = BatteryControl(hass, self)
        # A switched load on the site (a water heater) run in the cheapest hours, in shadow (`loads/runtime.py`):
        # logged and never switched. Idle unless the site's options name one.
        self.switch_load = SwitchLoadShadow(hass, self)
        # The sun's forecast corrected per site in shadow (`site/solar_correction_shadow.py`): logged and reviewed
        # beside the raw one, read by nothing that plans.
        self.solar_correction = SiteSolarCorrection(hass, self)
        # The own solar forecast and the sun-position correction in shadow (`site/solar_shadow.py`): logged and
        # reviewed beside the forecast the plans use, read by nothing that plans.
        self.solar_shadow = SiteSolarShadow(hass, self)
        # The heat pump's relay known to the plan and SpotNav's own heat plan in shadow (`heat/runtime.py`): the
        # relay's lowered hours change what the plans count on; nothing is ever written to a heating device.
        self.heat_shadow = HeatShadow(hass, self)
        self.house_forecast.heat_delta = self.heat_shadow.forecast_delta
        # SpotNav's own switching of that relay (`heat/control.py`), behind the heat settings' opt-in (off by
        # default) and a check that the pump answers it; every exit opens the relay. Shut down first beside the battery.
        self.heat_control = HeatControl(hass, self.heat_shadow)
        self.heat_shadow.control = self.heat_control
        # SpotNav setting the zones' thermostats (`heat/zones_control.py`), each behind its own opt-in, kept in the heat
        # control's store; every exit writes the person's own setpoint back.
        self.zones_control = ZonesControl(hass, self.heat_shadow, self.heat_control)
        # SpotNav switching a plain water heater (`heat/water_heater_control.py`) behind its opt-in, legionella first;
        # every exit turns it on.
        self.water_heater_control = WaterHeaterControl(hass, self.heat_shadow, self.heat_control)
        # The pool and the spa in shadow (`pool/runtime.py`): read, planned and logged; nothing is written to them.
        self.pool_spa = PoolSpaShadow(hass, self)
        # SpotNav setting the pool's circulation and heat pump, the spa and the sauna (`pool/control.py`), each behind
        # its own opt-in; every exit writes the person's values back where SpotNav's still read.
        self.pool_spa_control = PoolSpaControl(hass, self)
        # The site's combined "not ready in time" notice and the pool's season notice (`notifications/site_notice.py`).
        from ...notifications.site_notice import SiteNotice  # noqa: PLC0415 - the notifier imports the planner

        self.site_notice = SiteNotice(
            hass,
            entry_id,
            site=self,
            notifier_of=self._notifier_of,
            recheck=self._tell_target_risk,
        )
        # A person's hardware test of the battery and the heat path (`hardware_test.py`), through their own engines;
        # never on a timer. Shut down first, before the battery and the heat control.
        self.hardware_test = HardwareTest(hass, self)
        # The test's hold of the site's chargers (`site/charger_test_hold.py`): no start while it runs.
        self.charger_test_hold = ChargerTestHold(self)
        self.result: SiteCapacityResult = self._calculate()
        self._update_direction_history()
        # One regulator decision per associated charger (`site/regulator.py`); acting on them is
        # `_async_apply_active_control`'s job.
        self.regulator_decisions: dict[str, RegulatorDecision] = (
            self._compute_regulator_decisions()
        )
        self.evaluation: SiteEvaluation = self._build_evaluation()

    def _build_evaluation(self) -> SiteEvaluation:
        """The derived reads the site's entities show, taken once per evaluation (see `SiteEvaluation`)."""
        charger_entry_ids: list[str] = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        return SiteEvaluation(
            capability=self.capability_snapshot,
            charger_measured_current={
                charger_entry_id: self.charger_measured_current(charger_entry_id)
                for charger_entry_id in charger_entry_ids
            },
            grid_power=self.grid_power_snapshot(),
        )

    @property
    def membership_conflicts(self) -> list[SiteMembershipConflict]:
        """Computed fresh on every read, so a sibling site's change is visible without waiting for a
        recompute.
        """
        return self._check_membership()

    async def async_initialize(self) -> None:
        """Recompute once, then on a periodic timer, tracked-entity state changes (once per turn of the event
        loop, `_schedule_recompute`) and each charger controller's listener (a requested-current change need not
        change any HA state; at once, in step with the charger's own commands).
        """
        self._recompute()
        self._timer_cancel = async_track_time_interval(
            self.hass,
            self._async_periodic_recompute,
            timedelta(seconds=SITE_RECOMPUTE_INTERVAL_S),
        )
        tracked_entity_ids = self._tracked_entity_ids()
        if tracked_entity_ids:
            self._state_listener_cancel = async_track_state_change_event(
                self.hass, tracked_entity_ids, self._async_state_changed
            )
        cadence_entity_ids = self.cadence_entity_ids()
        if cadence_entity_ids:
            self._report_listener_cancel = async_track_state_report_event(
                self.hass, cadence_entity_ids, self._async_state_reported
            )
        self._register_controller_listeners()
        await self.demand.async_load()
        await self.house_forecast.async_load()
        await self.sun_review.async_load()
        await self._async_load_released()
        await self._async_load_grid_sign()
        await self.battery_shadow.async_start()
        # Never awaited here: a restore after a restart may wait up to two minutes for the battery's integration.
        self.battery_control.async_launch(self.hass.config_entries.async_get_entry(self.entry_id))
        await self.switch_load.async_start()
        await self.solar_correction.async_start()
        await self.solar_shadow.async_start()
        await self.heat_shadow.async_start()
        await self.heat_control.async_start()
        await self.zones_control.async_start()
        await self.water_heater_control.async_start()
        await self.site_notice.async_load()
        self.site_notice.async_start()
        await self.pool_spa.async_start()
        await self.pool_spa_control.async_start()
        await self.hardware_test.async_load()
        # An OCPP charger a hardware test left out of service when Home Assistant stopped: set back to operative.
        await self.charger_test_hold.async_load()
        await self._history.async_load()
        await self.decision_history.async_load()
        self._history_cancel = async_track_time_interval(
            self.hass, self._async_sample_history, timedelta(seconds=HISTORY_SAMPLE_INTERVAL_S)
        )
        await self.phase_peaks.async_load(dt_util.utcnow().timestamp())
        self._phase_peaks_cancel = async_track_time_interval(
            self.hass, self._async_sample_phase_peaks, timedelta(seconds=PHASE_PEAKS_SAMPLE_S)
        )
        # The days before the marks kept, from the recorder's history: in the background, cancelled at the unload.
        self.phase_peaks.start_backfill(self)

    @callback
    def _async_sample_history(self, _now: datetime) -> None:
        self._history.sample(self)
        self.decision_history.sample(self)

    @callback
    def _async_sample_phase_peaks(self, _now: datetime) -> None:
        self.phase_peaks.sample(self, dt_util.utcnow().timestamp())

    @property
    def history_samples(self) -> dict[str, Any]:
        """The last 24 hours' minute rows, the site's and each member charger's (`site/site_history.py`)."""
        return self._history.samples

    async def async_shutdown(self, deadline: float | None = None) -> None:
        """Shut the site down, once: every caller (the entry's unload, Home Assistant's stop, a failed setup's
        clean-up) awaits the same run, kept per entry (`async_wait_for_shutdown`) and not cancelled with its caller.

        The order: every timer, listener and part that could act stops first (`_halt`), and the apply passes end;
        then the hardware test, the home battery and the heat path are handed back, each within its own bounds and,
        when given, by `deadline` (the event loop's clock: Home Assistant's stop); then every part saves and closes.
        What a hand-back cut short still holds stays stored and is handed back at the next start."""
        task = self._shutdown_task
        if task is None:
            task = self.hass.async_create_background_task(
                self._async_shutdown(deadline), f"spotnav site shutdown {self.entry_id}"
            )
            self._shutdown_task = task
            shutdowns = _shutdowns(self.hass)
            shutdowns[self.entry_id] = task

            def _forget(done: asyncio.Task[None]) -> None:
                if shutdowns.get(self.entry_id) is done:
                    del shutdowns[self.entry_id]

            task.add_done_callback(_forget)
        try:
            await asyncio.shield(task)
        except Exception:
            # A hand-back that failed is over all the same: the caps must not point at a site that is gone. A
            # waiter that is cancelled (not an Exception) lets go of nothing: the shielded hand-back still runs.
            if deadline is None:
                self.release_start_caps()
            raise
        if deadline is None:
            # The chargers stay live while the site hands back: until then a start, a resend or a session's write
            # is still capped by the site. At Home Assistant's stop (`deadline`) nothing unloads and the chargers
            # run on until the end, so the cap stays; the entry's unload after it lets go.
            self.release_start_caps()

    @callback
    def release_start_caps(self) -> None:
        """Let go of the chargers' start caps, once the site has handed back. Idempotent."""
        for cancel in self._start_cap_cancels:
            cancel()
        self._start_cap_cancels.clear()

    async def _async_shutdown(self, deadline: float | None) -> None:
        self._halt()
        await self._async_retire_operations()
        cut = await self._async_hand_back(deadline)
        if cut:
            await self._async_keep_after_cut()
        await self._async_cancel_backfill()
        parts: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
            ("history", self._history.async_close),
            ("decision history", self.decision_history.async_close),
            ("phase peaks", self.phase_peaks.async_close),
            ("demand", self.demand.async_close),
            ("battery", self.battery_shadow.async_shutdown),
            ("switched load", self.switch_load.async_shutdown),
            ("house forecast", self.house_forecast.async_close),
            ("sun review", self.sun_review.async_close),
            ("solar correction", self.solar_correction.async_shutdown),
            ("solar shadow", self.solar_shadow.async_shutdown),
            ("heat shadow", self.heat_shadow.async_shutdown),
            ("pool and spa", self.pool_spa.async_shutdown),
            ("grid sign", self._async_save_grid_sign),
            ("charger test hold", self.charger_test_hold.async_close),
        )
        for name, close in parts:
            try:
                await close()
            except Exception:  # noqa: BLE001 - one part's failure must not leave the others running
                _LOGGER.warning("SpotNav site: closing the %s failed", name, exc_info=True)

    @callback
    def _halt(self) -> None:
        """Nothing new starts from here: the site's timers and listeners end, and every part that runs on a timer
        stops (the battery plan, a live hot-water boost, the switched load, the shadows; the battery control's
        looks). The heat control keeps looking until the hardware test is handed back (`_async_hand_back`). The
        chargers' start caps stay until the hand-back has ended (`release_start_caps`)."""
        self._closed = True
        self._sync_phase_conflict_issue()
        self._cancel_probe_timer()
        for name in ("_history_cancel", "_phase_peaks_cancel", "_timer_cancel", "_state_listener_cancel",
                     "_report_listener_cancel"):
            cancel = getattr(self, name)
            if cancel is not None:
                cancel()
                setattr(self, name, None)
        for cancel in self._controller_listener_cancels:
            cancel()
        self._controller_listener_cancels.clear()
        if self._backfill_task is not None and not self._backfill_task.done():
            self._backfill_task.cancel()
        halts: tuple[tuple[str, Callable[[], None]], ...] = (
            ("battery control", self.battery_control.halt),
            ("battery", self.battery_shadow.halt),
            ("switched load", self.switch_load.halt),
            ("solar correction", self.solar_correction.halt),
            ("solar shadow", self.solar_shadow.halt),
            ("heat shadow", self.heat_shadow.halt),
            ("zones", self.zones_control.halt),
            ("water heater", self.water_heater_control.halt),
            ("pool and spa", self.pool_spa.halt),
            ("pool and spa control", self.pool_spa_control.halt),
            ("combined notice", self.site_notice.async_shutdown),
            ("house forecast", self.house_forecast.halt),
            ("sun review", self.sun_review.halt),
        )
        for name, halt in halts:
            try:
                halt()
            except Exception:  # noqa: BLE001 - one part's failure must not leave the others running
                _LOGGER.warning("SpotNav site: stopping the %s failed", name, exc_info=True)

    async def _async_hand_back(self, deadline: float | None) -> bool:
        """The hardware test, then the home battery and the export limit, then the heat path, handed back; each
        bounded by itself and by `deadline` when given. `True` when the deadline cut it short."""
        steps: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
            ("ending the hardware test", self.hardware_test.async_shutdown),
            ("handing the battery back", self._async_battery_hand_back),
            ("handing the heat back", self._async_heat_hand_back),
        )
        loop = asyncio.get_running_loop()
        for name, step in steps:
            if deadline is not None and loop.time() >= deadline:
                return True
            try:
                async with asyncio.timeout_at(deadline):
                    await step()
            except TimeoutError:
                return True
            except Exception:  # noqa: BLE001 - the rest is still handed back; what is held stays stored
                _LOGGER.warning("SpotNav site: %s failed", name, exc_info=True)
        return False

    async def _async_battery_hand_back(self) -> None:
        # The test is over: the heat control's own looks end too, so nothing of it writes during the battery's
        # hand-back (its shutdown, next, opens what it holds).
        self.heat_control.halt()
        await self.battery_control.async_shutdown()

    async def _async_heat_hand_back(self) -> None:
        """The heat relay opened, the water heater turned on and the zones set back, side by side: each writes to its
        own entities, and a switch or a thermostat that does not answer must not use up the time the others have
        (Home Assistant's stop gives the whole hand-back one deadline; the relay's opening waits for nothing new).
        The heat control's store, which keeps all three, is saved once more when they have ended: the heat control's
        own shutdown saves it, maybe before the other two were done."""
        steps: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
            ("opening the heat relay", self.heat_control.async_shutdown),
            ("turning the water heater on", self.water_heater_control.async_shutdown),
            ("setting the zones back", self.zones_control.async_shutdown),
            ("handing the pool, the spa and the sauna back", self.pool_spa_control.async_shutdown),
        )
        results = await asyncio.gather(*(step() for _name, step in steps), return_exceptions=True)
        for (name, _step), result in zip(steps, results, strict=True):
            if isinstance(result, Exception):
                _LOGGER.warning("SpotNav site: %s failed", name, exc_info=result)
        await self.heat_control.async_save()

    async def _async_keep_after_cut(self) -> None:
        """The hand-back was cut short (Home Assistant's stop ran out of time): what is still held is saved as it
        stands and logged; the next start hands it back."""
        self.heat_control.halt()
        _LOGGER.warning(
            "SpotNav site %s: the hand-back did not finish by the stop's deadline; left for the next start: hardware"
            " test running %s, home battery or export limit held %s, heat relay held %s, raise held %s, a zone held %s,"
            " water heater held off %s, the pool, spa or sauna held %s",
            self.entry_id,
            self.hardware_test.running,
            self.battery_control.holds_anything(),
            self.heat_control.held,
            self.heat_control.raised,
            self.zones_control.holds_any(),
            self.water_heater_control.held_off,
            self.pool_spa_control.holds_any(),
        )
        for name, save in (("battery control", self.battery_control.async_save),
                           ("heat control", self.heat_control.async_save)):
            try:
                await save()
            except Exception:  # noqa: BLE001 - what was stored before stands
                _LOGGER.warning("SpotNav site: saving the %s failed", name, exc_info=True)

    async def _async_cancel_backfill(self) -> None:
        """A back-fill still reading the statistics ends before the demand's stores close: it never files into a
        closed store, nor runs on beside the next controller's after a reload. One cancelled files nothing and
        leaves no marker, so the next controller runs it again."""
        task, self._backfill_task = self._backfill_task, None
        if task is None or task.done():
            return
        task.cancel()
        await asyncio.wait((task,), timeout=RETIRE_TIMEOUT_S)

    async def _async_save_grid_sign(self) -> None:
        if self._grid_sign_unsaved:
            self._grid_sign_unsaved = False
            await self._grid_sign_store.async_save(self._grid_sign.as_dict())

    async def _async_retire_operations(self) -> None:
        """Cancel every apply pass and every charger's operation in flight, and wait for them to end (at most
        `RETIRE_TIMEOUT_S`): nothing this controller decided reaches a charger afterwards. A cancelled
        command may already have left; what the charger then carries is for the next reader to see."""
        self._apply_task = None
        self._apply_pending = False
        self._skipped_while_busy.clear()
        tasks = [task for task in (*self._apply_passes, *self._charger_ops.values()) if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            _done, pending = await asyncio.wait(tasks, timeout=RETIRE_TIMEOUT_S)
            if pending:
                _LOGGER.warning(
                    "SpotNav site %s: %s charger operation(s) did not end within %ss of being cancelled",
                    self.entry_id,
                    len(pending),
                    RETIRE_TIMEOUT_S,
                )
            for task in tasks:
                if task.done() and not task.cancelled() and task.exception() is not None:
                    _LOGGER.debug("Retired active-control operation had failed", exc_info=task.exception())
        self._charger_ops.clear()

    def _register_controller_listeners(self) -> None:
        """Subscribe to each associated charger controller once per controller lifetime; unloaded or
        removed chargers are skipped.
        """
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            charger_controller = controller_for(self.hass, charger_entry_id)
            if charger_controller is not None:
                self._controller_listener_cancels.append(
                    charger_controller.add_listener(self._on_charger_controller_changed)
                )
                charger_controller.set_start_cap(
                    lambda charger_entry_id=charger_entry_id: self.start_allowance_a(charger_entry_id),
                    reserve=lambda amps, charger_entry_id=charger_entry_id: self.reserve_start(
                        charger_entry_id, amps
                    ),
                    record=lambda amps, reason, charger_entry_id=charger_entry_id: self.note_charger_write(
                        charger_entry_id, amps, reason
                    ),
                )
                self._start_cap_cancels.append(
                    lambda controller=charger_controller: controller.set_start_cap(None)
                )
                set_test_hold = getattr(charger_controller, "set_test_hold", None)
                if set_test_hold is not None:
                    set_test_hold(
                        lambda charger_entry_id=charger_entry_id: self.charger_test_hold.holds(charger_entry_id),
                        refused=lambda charger_entry_id=charger_entry_id: self.charger_test_hold.note_refused(
                            charger_entry_id
                        ),
                    )
                    self._start_cap_cancels.append(lambda set_test_hold=set_test_hold: set_test_hold(None))

    @callback
    def _on_charger_controller_changed(self) -> None:
        self._recompute()

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _notify(self) -> None:
        for listener in self._listeners:
            listener()

    @callback
    def notify_solar_surplus_changed(self) -> None:
        """Re-render this site's listeners now; called by `SolarExecutionCoordinator`.

        A solar verdict is applied asynchronously, after this controller's own `_notify()` for the
        tick, so the sensor would otherwise show the previous snapshot. It carries no new reading:
        while it runs `rerendering` says so, and no solar coordinator evaluates again for it (one
        charger's re-render would otherwise make the next one's evaluation, and that one's the first's).
        """
        self._rerendering = True
        try:
            self._notify()
        finally:
            self._rerendering = False

    @property
    def rerendering(self) -> bool:
        """Whether the listeners are being told of a solar re-render (`notify_solar_surplus_changed`), not of a
        recompute."""
        return self._rerendering

    @callback
    def _async_periodic_recompute(self, _now: Any) -> None:
        self._recompute()

    @callback
    def _async_state_changed(self, _event: Event[EventStateChangedData]) -> None:
        self._schedule_recompute()

    @callback
    def _schedule_recompute(self) -> None:
        """Recompute once for every change in this turn of the event loop: a meter that writes its phases one entity
        at a time, and the chargers that tell the site of each of their own changes, would otherwise recompute (and
        queue an apply pass on) every partial state. The recompute runs at the next turn (`call_soon`), so it sees
        every change of this one.

        While the site is over its limit on an import (`_import_overload_now`) a change is recomputed at once, as
        before: an overload's lowering waits for nothing, not even the rest of the loop's turn."""
        if self._closed:
            return
        if self._import_overload_now():
            self._recompute()
            return
        if self._recompute_pending:
            return
        self._recompute_pending = True
        self.hass.loop.call_soon(self._run_scheduled_recompute)

    @callback
    def _run_scheduled_recompute(self) -> None:
        self._recompute_pending = False
        if not self._closed:
            self._recompute()

    def _count_overload_episode(self) -> None:
        """Tell the overload episodes' counter whether this recompute lowers for an overload with the site's active
        control on (`site/overload_episodes.py`). A count only: it never raises into the recompute."""
        try:
            self.overload_episodes.observe(
                dt_util.utcnow(), self._active_control_allowed() and self._import_overload_now()
            )
        except Exception:  # noqa: BLE001 - a count must never disturb the regulator
            _LOGGER.debug("SpotNav site %s: an overload episode could not be counted", self.entry_id, exc_info=True)

    def _import_overload_now(self) -> bool:
        """Whether the last recompute found an import overload: a decision that must lower (`_must_lower`)."""
        return any(_must_lower(decision) for decision in self.regulator_decisions.values())

    @callback
    def _async_state_reported(self, event: Event[EventStateReportedData]) -> None:
        """A write that changed nothing: only its instant is noted, for the meter's cadence."""
        new_state = event.data.get("new_state")
        if new_state is not None:
            self._cadence.observe(event.data["entity_id"], getattr(new_state, "last_reported", None))

    def _observe_reports(self) -> None:
        for entity_id in self.cadence_entity_ids():
            state = self.hass.states.get(entity_id)
            if state is not None:
                self._cadence.observe(entity_id, getattr(state, "last_reported", None) or state.last_updated)

    def load_balancing_entity_ids(self) -> list[str]:
        """The entities load balancing reads the site's phases from: the direct source's, or every
        per-phase entity of a derived site."""
        entity_ids: set[str] = set()
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        if mode == MEASUREMENT_MODE_DIRECT:
            site_source = self._resolve_site_current_source()
            if site_source is not None:
                entity_ids.update(_source_entity_ids(site_source))
        elif mode == MEASUREMENT_MODE_DERIVED:
            for phase_entities in (self.config.get(CONF_DERIVED_ENTITIES) or {}).values():
                entity_ids.update(value for value in (phase_entities or {}).values() if value)
        return sorted(entity_ids)

    def cadence_entity_ids(self) -> list[str]:
        """The measurement entities whose update interval is watched: load balancing's, the total grid
        power's and the home battery's."""
        entity_ids = set(self.load_balancing_entity_ids())
        grid_total = grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE))
        if grid_total is not None:
            entity_ids.update(grid_total.entity_ids)
        entity_ids.update(self.battery_entity_ids())
        return sorted(entity_ids)

    def battery_entity_ids(self) -> list[str]:
        return [
            entity_id
            for entity_id in (
                self.config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY),
                self.config.get(CONF_BATTERY_DISCHARGE_POWER_ENTITY),
            )
            if entity_id
        ]

    def report_interval_s(self, entity_id: str) -> float | None:
        """The median interval between `entity_id`'s reports, once enough are seen."""
        return self._cadence.interval_s(entity_id)

    @property
    def slow_meters(self) -> dict[str, float]:
        """The measurement entities that update too seldom for load balancing, with their interval."""
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        return self._cadence.slow(self.cadence_entity_ids(), max_age_s)

    @property
    def load_balancing_slow_meters(self) -> dict[str, float]:
        """The entities load balancing reads that update too seldom for it: it is held while any is."""
        lb = set(self.load_balancing_entity_ids())
        return {entity_id: interval for entity_id, interval in self.slow_meters.items() if entity_id in lb}

    def _change_only_alive(self, entity_id: str) -> bool:
        """Whether `entity_id` is from an integration that writes only on change, is available, and its
        integration's entry is loaded: silent, but not dead."""
        state = self.hass.states.get(entity_id)
        if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
            return False
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None:
            return False
        behaviour = UPDATE_BEHAVIOUR.get(entry.platform)
        if behaviour is None or not behaviour.on_change_only:
            return False
        config_entry = (
            self.hass.config_entries.async_get_entry(entry.config_entry_id) if entry.config_entry_id else None
        )
        return config_entry is not None and config_entry.state is ConfigEntryState.LOADED

    def solar_accepts(self, value: PhaseValue | None, entity_ids: list[str]) -> bool:
        """Whether solar may use `value`, read from `entity_ids`: usable, and live by solar's age limit
        for the slowest of them (`site/meter_cadence.py`)."""
        if value is None or value.problem is not None or value.value is None or not entity_ids:
            return False
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        intervals = [self._cadence.interval_s(entity_id) for entity_id in entity_ids]
        known = [interval for interval in intervals if interval is not None]
        liveness = solar_liveness(
            value.age_s,
            value.report_age_s,
            max_age_s=max_age_s,
            # The slowest half decides, and only when every half's interval is known.
            interval_s=max(known) if len(known) == len(entity_ids) else None,
            change_only_alive=all(self._change_only_alive(entity_id) for entity_id in entity_ids),
        )
        return liveness in ("fresh", "confirmed_unchanged") and value.age_s is not None

    def _tracked_entity_ids(self) -> list[str]:
        """Entities whose state change triggers a recompute: the site's measurement entities for its
        mode, plus each charger's charge-control and current-limit entities. Computed once; config
        changes reload the entry.
        """
        entity_ids: set[str] = set()
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        if mode == MEASUREMENT_MODE_DIRECT:
            site_source = self._resolve_site_current_source()
            if site_source is not None:
                entity_ids.update(_source_entity_ids(site_source))
        elif mode == MEASUREMENT_MODE_DERIVED:
            for phase_entities in (self.config.get(CONF_DERIVED_ENTITIES) or {}).values():
                entity_ids.update((phase_entities or {}).values())
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            charger_controller = controller_for(self.hass, charger_entry_id)
            if charger_controller is not None:
                entity_ids.add(charger_controller.charge_control)
                if charger_controller.current_limit:
                    entity_ids.add(charger_controller.current_limit)
            measured_source = source_from_dict(
                (phase_wiring.get(charger_entry_id) or {}).get(CONF_MEASURED_CURRENT_SOURCE)
            )
            if measured_source is not None:
                entity_ids.update(_source_entity_ids(measured_source))
        grid_total = grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE))
        if grid_total is not None:
            entity_ids.update(grid_total.entity_ids)
        battery_source = source_from_dict(self.config.get(CONF_BATTERY_PER_PHASE_SOURCE))
        if battery_source is not None:
            entity_ids.update(_source_entity_ids(battery_source))
        for battery_key in (CONF_BATTERY_AGGREGATE_POWER_ENTITY, CONF_BATTERY_DISCHARGE_POWER_ENTITY):
            battery_entity_id = self.config.get(battery_key)
            if battery_entity_id:
                entity_ids.add(battery_entity_id)
        return sorted(entity_ids)

    def _check_membership(self) -> list[SiteMembershipConflict]:
        charger_entry_ids = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        return find_site_membership_conflicts(
            self.hass, charger_entry_ids=charger_entry_ids, exclude_entry_id=self.entry_id
        )

    def _recompute(self, *, schedule_apply: bool = True) -> None:
        previous = self.result
        previous_conflicts = self._last_logged_conflicts
        current_conflicts = self.membership_conflicts
        self._observe_reports()
        # The site's phases judged once a recompute, the dead phases' hold moved on here only.
        self._site_phases = self._judge_site_phases()
        self.result = self._calculate()
        self._observe_demand()
        self._sample_battery()
        previous_battery = self._recompute_battery
        self._recompute_battery = self._battery_reading()
        self._observe_charger_starts(previous, previous_battery)
        try:
            self._learn_switched_currents()
        except Exception:  # noqa: BLE001 - learning is optional: it never holds back a decision or a lowering
            _LOGGER.exception("SpotNav site %s: learning a switched current failed", self.entry_id)
        try:
            self._observe_grid_sign()
        except Exception:  # noqa: BLE001 - a warning only: it never holds back a decision or a lowering
            _LOGGER.exception("SpotNav site %s: checking the grid meter's sign failed", self.entry_id)
        self._update_direction_history()
        self._update_measurement_lost()
        self._sync_phase_conflict_issue()
        previous_decisions = self.regulator_decisions
        self.regulator_decisions = self._compute_regulator_decisions()
        _log_transitions(self.entry_id, previous, self.result)
        _log_membership_conflicts(self.entry_id, previous_conflicts, current_conflicts)
        _log_regulator_decisions(
            self.entry_id, previous_decisions, self.regulator_decisions
        )
        self._count_overload_episode()
        self._last_logged_conflicts = current_conflicts
        self.evaluation = self._build_evaluation()
        # The only path from a regulator decision to a charger command: queued, never awaited
        # (`_recompute` is a sync callback), and only when both gates hold.
        if schedule_apply and self._active_control_allowed():
            self._schedule_apply_active_control()
        self._notify()

    def _observe_demand(self) -> None:
        """Give the hour tracker this recompute's net grid power and the chargers' draw (at most every few seconds).
        A measurement only: it never raises into the recompute and nothing here decides anything (the import target
        reads the hour it keeps, `_hold_to_import_target`)."""
        if not self.demand.due():
            return
        try:
            from ...execution.solar_execution import site_car_w, site_net_grid_w  # noqa: PLC0415 - it imports us
            from ...pricing.price_source import site_demand_components, site_power_level  # noqa: PLC0415 - it imports the planner

            grid_w = site_net_grid_w(self)
            car_w = None if grid_w is None else site_car_w(self.hass, self, idle_unread_as_zero=True)
            # A battery's discharge is kept beside the hour for an import target under `battery_first` only; its
            # signed power on every site that reads one, for the house's whole load (`site/house_forecast.py`), and
            # 0 on a site without one (`grid - car` is then the house less the sun).
            discharge_w = self._battery_first_discharge()[1]
            battery_set, battery_w = self._battery_live_w()
            if battery_w is not None:
                # On the AC side, the meter's: a battery read at the battery (DC) leaves the inverter's loss out of
                # the house (`battery/conversion_loss.py`).
                battery_w = self._battery_ac_w(battery_w, grid_w)
            self.demand.observe(
                grid_w,
                car_w,
                self.demand_zone(),
                discharge_w,
                target=self._target_mark(),
                components=lambda: site_demand_components(self.hass, self.entry_id),
                outdoor_c=self.house_forecast.outdoor_c(),
                battery_w=battery_w if battery_set else 0.0,
                power_level=lambda: site_power_level(self.hass, self.entry_id),
            )
            self.house_forecast.tick()
            self.sun_review.tick()
            self.demand_ceiling.refresh(self.demand.now())
        except Exception:  # noqa: BLE001 - a measurement must never disturb the site
            _LOGGER.debug("SpotNav site %s: the hour's import could not be measured", self.entry_id, exc_info=True)
        if self.demand.backfill_due():
            self.async_start_backfill()

    @callback
    def async_start_backfill(self) -> bool:
        """Read the hours before SpotNav measured from Home Assistant's statistics, once, in the background
        (`SiteDemand.async_backfill`): only when the recorder runs. Whether it started. Changes nothing a charger is
        told now: an imported hour is shown and counted in the month's peaks, and in the import target's lift only
        when it is a running month's hour shown complete by the 5-minute statistics."""
        from homeassistant.core import CoreState  # noqa: PLC0415 - kept beside its only use

        from ..hour_statistics import recorder_ready, RecorderReader, site_series  # noqa: PLC0415

        if self._closed or self.hass.state is not CoreState.running or not recorder_ready(self.hass):
            return False
        from ...pricing.price_source import site_demand_components  # noqa: PLC0415 - it imports the planner

        try:
            series = site_series(self.hass, self.config)
            components = site_demand_components(self.hass, self.entry_id)
        except Exception:  # noqa: BLE001 - a back-fill must never disturb the site
            _LOGGER.debug("SpotNav site %s: the statistics' sources could not be read", self.entry_id, exc_info=True)
            return False
        # Marked as running at once, so the next recompute does not start another.
        self.demand._backfill_running = True  # noqa: SLF001 - the demand's own flag, set before the task runs

        async def run() -> None:
            self.demand._backfill_running = False  # noqa: SLF001 - async_backfill sets it again
            await self.demand.async_backfill(RecorderReader(self.hass), series, components)

        self._backfill_task = self.hass.async_create_background_task(run(), f"spotnav_site_backfill_{self.entry_id}")
        return True

    def _target_mark(self) -> TargetMark | None:
        """What the import target did this hour as of its last decision (held a charger's current down, or paused a
        charger), for the power view's marks; `None` while it holds nothing."""
        budget = self._target_budget
        if budget is None:
            return None
        held = bool(self._target_lowered or self._target_locked)
        paused = any(hour == budget.hour_start for hour in self._target_paused_hour.values())
        if not (held or paused):
            return None
        return TargetMark(hour_start=budget.hour_start, held=held, paused=paused)

    def demand_zone(self) -> str:
        """The clock the site's hours and months are on: its electricity price's area's, else Home Assistant's."""
        now = time.monotonic()
        if self._demand_zone is not None and now - self._demand_zone[0] < _DEMAND_ZONE_TTL_S:
            return self._demand_zone[1]
        zone = _home_zone(self.hass)
        try:
            from ...pricing.price_source import site_price_source  # noqa: PLC0415 - it imports the planner

            source = site_price_source(self.hass, self.entry_id)
            if source is not None and source.area is not None and source.area.tz:
                zone = source.area.tz
        except Exception:  # noqa: BLE001 - Home Assistant's own zone is the fallback
            _LOGGER.debug("SpotNav site %s: no price area for the hour's clock", self.entry_id, exc_info=True)
        self._demand_zone = (now, zone)
        return zone

    @staticmethod
    def _is_commandable_charger(charger_controller: object) -> bool:
        """The predicate active control gates each write on.

        Commandable means a loaded `ChargingController` that opted in to a way of setting its
        current (`ChargingController.is_commandable`: OCPP's `ChangeConfiguration`, or an adapter
        that can set one). `capability_snapshot` reports the same notion as `active_available`, so
        the two must agree. Not the same as `charger_has_current_control`, which only says a
        current-limit entity exists.
        """
        return charger_controller is not None and charger_controller.is_commandable

    @staticmethod
    def _write_margin_a(charger_controller: object) -> float:
        """The room a write to this charger keeps free below the fuse (`regulator.rate_limit_margin_a`): a charger
        that takes the next current write only after its policy's interval cannot be lowered in it, once it was
        stopped for that within the last week. Only a charger whose current SpotNav sets (`is_commandable`)."""
        if charger_controller is None or getattr(charger_controller, "is_commandable", False) is not True:
            return 0.0
        adapter = getattr(charger_controller, "adapter", None)
        policy = getattr(adapter, "policy", None)
        interval = getattr(policy, "min_interval_s", None)
        if not isinstance(interval, (int, float)) or isinstance(interval, bool):
            return 0.0
        confirms = getattr(getattr(adapter, "current", None), "confirms_must_lower", False) is True
        last_stop = getattr(charger_controller, "rate_limited_stop_at", None)
        return rate_limit_margin_a(
            float(interval),
            last_stop_at=last_stop if isinstance(last_stop, datetime) else None,
            now=dt_util.utcnow(),
            confirms_must_lower=confirms,
            phase_v=PHASE_V,
        )

    @staticmethod
    def _is_switch_only_charger(charger_controller: object) -> bool:
        """A loaded charger SpotNav can start and stop but whose current it cannot set
        (`ChargingController.is_switch_only`): load balancing pauses and resumes it whole, at its switched current."""
        return charger_controller is not None and getattr(charger_controller, "is_switch_only", False) is True

    def _is_governed_charger(self, charger_controller: object) -> bool:
        """Whether active control acts on this charger at all: one whose current it sets, or one it can only pause."""
        return self._is_commandable_charger(charger_controller) or self._is_switch_only_charger(charger_controller)

    def _log_active_control_outcome(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        *,
        outcome: Literal["wrote", "held"],
        detail: str | None = None,
        detail_phase: PhaseName | None = None,
        setpoint: int | None = None,
        previous_setpoint: int | None = None,
        yield_verdict: YieldVerdict | None = None,
    ) -> None:
        """Log one line per charger per change, not per pass: a write at INFO, a held decision at DEBUG.

        The signature is the whole logged content, so an identical outcome is logged once. Every decision is also
        kept in the decision record (`_record_decision`); `detail` names the check that stopped a held one.
        """
        signature: tuple[Any, ...] = (
            outcome,
            detail,
            detail_phase,
            setpoint,
            previous_setpoint,
            decision.proposed_current_a,
            decision.reason,
            None if yield_verdict is None else yield_verdict.reason,
        )
        if self._logged_apply_outcomes.get(charger_entry_id) == signature:
            return
        self._logged_apply_outcomes[charger_entry_id] = signature
        self._record_decision(
            charger_entry_id,
            decision,
            outcome=outcome,
            detail=detail,
            detail_phase=detail_phase,
            setpoint=setpoint,
            previous_setpoint=previous_setpoint,
            yield_verdict=yield_verdict,
        )
        was = "none this session" if previous_setpoint is None else f"{previous_setpoint}A"
        if outcome == "wrote":
            _LOGGER.info(
                "SpotNav site %s active control: charger %s set to %sA (previous %s) "
                "damping=%s reason=%s limiting_phase=%s",
                self.entry_id,
                charger_entry_id,
                setpoint,
                was,
                detail,
                decision.reason,
                decision.limiting_phase,
            )
            return
        # A held decision is in the decision record already (`_record_decision`), and its proposal changes with every
        # reading, so a new signature can come at each look: debug, not info.
        _LOGGER.debug(
            "SpotNav site %s active control: charger %s held at %s, would have written "
            "%sA -- stopped_by=%s%s reason=%s",
            self.entry_id,
            charger_entry_id,
            was,
            decision.proposed_current_a,
            detail,
            f" phase={detail_phase}" if detail_phase is not None else "",
            decision.reason,
        )

    def _record_decision(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        *,
        outcome: str,
        detail: str | None,
        detail_phase: PhaseName | None,
        setpoint: int | None,
        previous_setpoint: int | None,
        yield_verdict: YieldVerdict | None,
    ) -> None:
        """Append one entry to the decision log: when, from and to amps, why, which phase limited,
        the battery's power and the measured currents. Plain values only, so it serialises as is.
        """
        damper = self._dampers.get(charger_entry_id)
        last_written = None if damper is None else damper.last_written_a
        from_a = previous_setpoint if previous_setpoint is not None else (
            None if last_written is None else round(last_written)
        )
        battery = self.battery_aggregate_power()
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(
            charger_entry_id
        ) or {}
        delivered = self._read_charger_measured_current(wiring)
        requested = next(
            (basis.requested_current_a for basis in decision.basis.values()), None
        )
        entry: dict[str, Any] = {
            "time": dt_util.utcnow().isoformat(),
            "charger_id": charger_entry_id,
            "outcome": outcome,
            "from_a": from_a,
            "to_a": setpoint,
            "proposed_a": decision.proposed_current_a,
            "requested_a": requested,
            "reason": decision.reason,
            "detail": detail,
            "yield_reason": None if yield_verdict is None else yield_verdict.reason,
            "yield_state": None if yield_verdict is None else yield_verdict.state,
            "limiting_phase": detail_phase or decision.limiting_phase,
            "battery_power_w": None if battery is None else battery.value,
            "site_current_a": dict(self.result.measured_phase_current_a),
            # The battery's held band per phase on that reading, wider on a low measured voltage (`_held_bands_a`).
            "held_band_a": {phase: round(band, 3) for phase, band in self._held_bands_a(self.result).items()},
            "charger_current_a": (
                None
                if delivered is None
                else {phase: delivered.get(phase).value for phase in PHASES}
            ),
            # What a charger just started was credited with while its own reading lagged (`START_CREDIT_S`).
            "start_credit_a": dict(self._credited_a.get(charger_entry_id) or {}) or None,
            # What a charger was credited with after a raise its own reading did not show yet.
            "raise_credit_a": dict(self._raise_credited_a.get(charger_entry_id) or {}) or None,
        }
        self._decision_log.append(entry)
        # The charger's plug-in keeps it too, across restarts (`debug_day.ChargerDay`).
        data = charger_data(self.hass, charger_entry_id)
        day = None if data is None else data.debug_day
        if day is not None:
            day.note_regulator(entry)

    @property
    def regulator_decision_log(self) -> list[dict[str, Any]]:
        """A copy of this site's bounded decision log, oldest first. Generic on purpose: a list of
        plain dicts that any bundle or diagnostic can include as it is.
        """
        return [dict(entry) for entry in self._decision_log]

    def charger_allowed_a(self, charger_entry_id: str) -> float | None:
        """What this charger may draw per phase if nothing writes it again (A): what load balancing last wrote to it,
        else what SpotNav asked of it or its current limit reads (`resolve_current`); `None` when neither is known.
        A charger keeps its last current when Home Assistant stops (the home battery's HA-down grid charge cap)."""
        damper = self._dampers.get(charger_entry_id)
        if damper is not None and damper.last_written_a is not None:
            return float(damper.last_written_a)
        charger = controller_for(self.hass, charger_entry_id)
        amps = None if charger is None else charger.resolve_current().amps
        return None if amps is None else float(amps)

    def load_balancing_limit(self, charger_entry_id: str) -> tuple[float | None, str | None]:
        """`(limit_a, cause)` while active control holds this charger below what it asked for, else
        `(None, None)`. `limit_a` is the current it was last given; `cause` is the battery sharing
        the fuse, house consumption, the site's measurement lost (`limit_a` is then the charger's minimum), the
        site's import target (`_hold_to_import_target`), or `None` when it is not known.
        """
        decision = self.regulator_decisions.get(charger_entry_id)
        damper = self._dampers.get(charger_entry_id)
        if decision is None or damper is None or not self._active_control_allowed():
            return None, None
        if self._is_switch_only_charger(controller_for(self.hass, charger_entry_id)):
            # Nothing is ever applied to its current: it runs whole or is paused (`balancing_pause`).
            return None, None
        if self._measurement_lost_due(charger_entry_id, self.result) is not None:
            # Held at its minimum until the measurement is back, whatever it asked for.
            return self._minimum_setpoint(charger_entry_id), LIMIT_CAUSE_MEASUREMENT_LOST
        assigned = damper.last_written_a
        share = self._target_shares.get(charger_entry_id)
        if (
            charger_entry_id in self._target_lowered
            and share is not None
            and share.action == ACTION_HELD
            and share.cap_a is not None
            and assigned is not None
            and self._minimum_setpoint(charger_entry_id) - 1e-9 <= assigned <= share.cap_a + 0.5
        ):
            # The import target, not the fuse, holds it: the hour's budget leaves it no more.
            return assigned, LIMIT_CAUSE_IMPORT_TARGET
        requested = next((basis.requested_current_a for basis in decision.basis.values()), None)
        if assigned is None or requested is None or assigned >= requested - 0.5:
            return None, None
        margins = [
            self.result.measured_margin_a.get(phase) for phase in decision.basis
        ]
        usable = [margin for margin in margins if margin is not None]
        if not usable or min(usable) > LIMIT_AT_FUSE_MARGIN_A:
            return assigned, None
        battery = self.battery_aggregate_power()
        battery_charging = (
            battery is not None
            and battery.value is not None
            and battery.problem is None
            and battery.value >= LIMIT_BATTERY_CHARGING_W
        )
        return assigned, (
            LIMIT_CAUSE_BATTERY_SHARES_FUSE if battery_charging else LIMIT_CAUSE_HOUSE_CONSUMPTION
        )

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
        )

    def _drawn_a(
        self, requests: list[ChargerRequest], *, credited: bool = True
    ) -> dict[str, dict[PhaseName, float]]:
        """What each charger draws per phase: its own reading, or (with `credited`) what its start or its last raise
        was credited with on the last decision where that is more."""
        drawn: dict[str, dict[PhaseName, float]] = {}
        for request in requests:
            measured = request.measured_current_a
            charger_entry_id = request.charger_entry_id
            credits = (
                [self._credited_a.get(charger_entry_id) or {}, self._raise_credited_a.get(charger_entry_id) or {}]
                if credited
                else []
            )
            drawn[charger_entry_id] = {
                phase: max(
                    [
                        0.0 if measured is None else (measured.get(phase).value or 0.0),
                        *(credit.get(phase, 0.0) for credit in credits),
                    ]
                )
                for phase in (request.phases_used() or ())
            }
        return drawn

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
                if charger_controller is None or not charger_controller.start_pending:
                    self._end_start_credit(charger_entry_id)
                continue
            if was is False and charger_entry_id not in self._start_credits:
                amps = charger_controller.resolve_current().amps
                if amps is not None and amps > 0:
                    self._begin_start_credit(
                        charger_entry_id, amps, previous.measured_phase_current_a, previous_battery
                    )

    def _credited_measurements(
        self, requests: list[ChargerRequest], site_a: Mapping[PhaseName, float | None]
    ) -> dict[str, DirectPhaseMeasurement]:
        """Each charger just started credited with the draw the site shows it took, where that is more than its own
        reading; the chargers not credited are left out.

        While a start credit holds (`START_CREDIT_S`) and the charger's own reading still shows it drawing nothing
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
            if now - credit.since > START_CREDIT_S:
                self._end_start_credit(charger_entry_id)
                continue
            values = {phase: measured.get(phase) for phase in phases}
            if any(value.value is not None and value.value >= PROBE_IDLE_BELOW_A for value in values.values()):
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
            theirs_by_phase = {
                phase: sum(
                    max(0.0, draw.get(phase, 0.0) - credit.others_a.get(other, {}).get(phase, 0.0))
                    for other, draw in drawn.items()
                    if other != charger_entry_id
                )
                for phase in PHASES
            }
            battery_bound = self._battery_fall_credit(
                credit, battery_now, site_a, theirs_by_phase, tuple(values), self.site_phases
            )
            for phase, value in values.items():
                if value.value is None or value.problem is not None:
                    continue
                # What the regulator last wrote, as far as this phase's reading can show it: a reading taken before
                # that write still shows the current before it (`_written_at_reading`).
                in_force = self._written_at_reading(charger_entry_id, written, self._reading_at(phase))
                cap = max(0.0, min(given + ([in_force] if in_force is not None and in_force > 0 else [])))
                now_a = site_a.get(phase)
                before_a = credit.baseline_a.get(phase)
                if now_a is None or before_a is None:
                    continue
                rise = now_a - before_a - theirs_by_phase[phase]
                if battery_bound is not None and phase in battery_bound:
                    rise = battery_bound[phase]
                amps = min(cap, max(0.0, rise))
                # A rise below what counts as drawing is the house's flicker, not a car.
                if amps >= PROBE_IDLE_BELOW_A and amps > value.value:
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
        before_w, before_phase = credit.battery_w, credit.battery_phase_a
        now_w, now_phase = battery_now
        if before_w is None or now_w is None:
            return None
        rises: dict[PhaseName, float] = {}
        for phase in site_phases:
            now_a, before_a = site_a.get(phase), credit.baseline_a.get(phase)
            if now_a is None or before_a is None:
                return None
            rises[phase] = now_a - before_a - theirs_by_phase.get(phase, 0.0)
        if before_phase is not None and now_phase is not None:
            return {phase: rises[phase] + before_phase[phase] - now_phase[phase] for phase in car_phases}
        fall_a = (before_w - now_w) / PHASE_V
        shared = (sum(rises.values()) + fall_a) / len(car_phases)
        return {phase: min(rises[phase] + max(0.0, fall_a), shared) for phase in car_phases}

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
        if measured is None or not phases or len(phases) < 2:
            return
        delivered: dict[PhaseName, float] = {}
        for phase in phases:
            value = measured.get(phase)
            if value.value is None or value.problem is not None or value.value < PROBE_IDLE_BELOW_A:
                return
            delivered[phase] = value.value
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
        amps = None if damper is None else damper.last_written_a
        if amps is None:
            return None
        last_at, last_amps = credit.writes[-1]
        written_at = self._written_at.get(charger_entry_id)
        if written_at is not None and written_at > last_at:
            credit = replace(credit, writes=(*credit.writes, (written_at, float(amps))))
        elif amps != last_amps:
            credit = replace(credit, writes=(*credit.writes, (max(now, last_at), float(amps))))
        self._raise_credits[charger_entry_id] = credit
        return credit

    @staticmethod
    def _raise_credit_in_force(credit: RaiseCredit, reading_at: float) -> float | None:
        """What was on the charger, by the credit's writes, when a site reading was taken at `reading_at`, `None` before
        the raise. A raise counts on a reading taken after it (one of the same moment is not in it yet); a lowering or a
        pause only on one taken more than `RAISE_CREDIT_LOWERING_SETTLE_S` after it, the car having had the time to come
        down: until then the current before it stays in force, as the site still shows it."""
        in_force: float | None = None
        for at, amps in credit.writes:
            lowering = in_force is not None and amps < in_force
            if (reading_at - at > RAISE_CREDIT_LOWERING_SETTLE_S) if lowering else (at < reading_at):
                in_force = amps
        return in_force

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
            if any(
                value.value is None
                or value.problem is not None
                or value.value < PROBE_IDLE_BELOW_A
                or value.age_s is None
                or credit.delivered_a.get(phase) is None
                or now - min(value.age_s, value.age_s if value.report_age_s is None else value.report_age_s)
                >= credit.at + CATCH_UP_S
                for phase, value in values.items()
            ):
                # The charger's own reading has had the time to show the raise (or shows nothing to go by): it counts
                # alone from now on.
                self._end_raise_credit(charger_entry_id)
                continue
            lowered_at = next(
                (
                    at
                    for index, (at, amps) in reversed(list(enumerate(credit.writes)))
                    if index > 0 and amps < max(earlier for _, earlier in credit.writes[:index])
                ),
                None,
            )
            if lowered_at is not None and any(
                reading_at[phase] - lowered_at > RAISE_CREDIT_LOWERING_SETTLE_S
                and (margins.get(phase) is not None and margins[phase] < 0.0)
                for phase in phases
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
                theirs = sum(
                    max(0.0, draw.get(phase, 0.0) - credit.others_a.get(other, {}).get(phase, 0.0))
                    for other, draw in drawn.items()
                    if other != charger_entry_id
                )
                rises[phase] = now_a - before_a - theirs
            matches = (
                # More than one raise open: which rise is whose is not known, so none is credited.
                len(open_credits) == 1
                and len(steps) == len(values)
                and all(step >= PROBE_IDLE_BELOW_A for step in steps.values())
                and all(rises[phase] >= steps[phase] - RAISE_CREDIT_STEP_TOLERANCE_A for phase in steps)
                and min(rises[phase] - steps[phase] for phase in steps) <= RAISE_CREDIT_STEP_TOLERANCE_A
            )
            replaced: dict[PhaseName, PhaseValue] = {}
            if matches:
                for phase, value in values.items():
                    amps = credit.delivered_a[phase] + min(steps[phase], max(0.0, rises[phase]))
                    if value.value is not None and amps > value.value:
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
        if written is None or not writes or reading_at is None:
            return written
        at, amps, before = writes[-1]
        if amps != written or at <= reading_at:
            return written
        return before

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
            None if self._direction_known_for(charger_entry_id) else self._damper_for(charger_entry_id).last_written_a
        )
        allowances: list[float] = []
        for phase in phases:
            margin = fresh.measured_margin_a.get(phase)
            if margin is None:
                return None
            own = 0.0 if delivered is None else (delivered.get(phase).value or 0.0)
            if written is not None:
                own = min(own, written)
            allowances.append(margin + own - reserved.get(phase, 0.0))
        allowance = max(0.0, min(allowances))
        minimum = self._min_current_a(charger_entry_id)
        if allowance >= minimum and self._battery_takes_the_fuse():
            # The battery fills the fuse as the car starts: the car goes in at its minimum, so the battery has a car
            # it can give way to rather than a full one on top of it, and yield stepping raises it from there. A DC
            # charger's start needs its floor and `EVDC_START_MARGIN_A` (`ChargingController.start_needs_a`): that much
            # is offered where the room has it, never more than the room, and the start still writes only the floor
            # (`util.amps_at_floor`). For an AC charger the need is its minimum: exactly as before.
            return min(allowance, max(minimum, self._start_needs_a(charger_entry_id)))
        return allowance

    def _start_needs_a(self, charger_entry_id: str) -> float:
        """The least allowance a start of a charger whose floor is below 6 A (a DC charger) goes out at
        (`ChargingController.start_needs_a`); 0 for any other charger, so its minimum stands as before."""
        charger = controller_for(self.hass, charger_entry_id)
        if charger is None:
            return 0.0
        floor = getattr(charger, "min_current_a", None)
        need = getattr(charger, "start_needs_a", None)
        if not all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in (floor, need)):
            return 0.0
        return float(need) if floor < DEFAULT_MIN_CURRENT_A else 0.0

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
            charger_entry_id, amps, self._calculate().measured_phase_current_a, self._battery_reading()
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
            for other, (_amps, _phases, until) in list(table.items()):
                if now >= until:
                    del table[other]
        if not any(tables):
            return {}
        requests = {r.charger_entry_id: r for r in self._build_requests(credit=False)}
        reserved: dict[PhaseName, float] = {}
        for table in tables:
            for other, (amps, phases, _until) in table.items():
                if other == exclude:
                    continue
                delivered = None if other not in requests else requests[other].measured_current_a
                for phase in phases:
                    drawn = 0.0 if delivered is None else (delivered.get(phase).value or 0.0)
                    reserved[phase] = reserved.get(phase, 0.0) + max(0.0, amps - drawn)
        return reserved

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

    def active_control_writes(self, charger_entry_id: str) -> bool:
        """Whether the active-control pass writes this charger's requested current at all: active control on, a
        site that knows the direction on every phase the charger may draw on (a derived site, or a direct one whose
        signed current is confirmed there; the regulator decides nothing elsewhere, `phase_direction_unknown`), its
        own measured current configured, and a charger it can command. An "Automatic" single-phase charger counts: the regulator
        reckons it on its followed or worst phase. Wherever it does not, the sun writes its own current
        (`execution/solar_execution.py`); wherever it does, it stays the only writer. On a direct site the direction
        is the one the charge started with (`_update_charge_writers`), so the writer does not change mid-charge.
        Whoever writes, a charge on a phase whose direction is not known is still lowered on an overload by |I| and
        raised again within the room |I| leaves, never above its request (`regulator.magnitude_decision`): that
        path judges the fuse on the magnitude alone and writes nothing the writer did not ask for.
        """
        if not self._active_control_allowed():
            return False
        if not self._writer_direction_known(charger_entry_id):
            return False
        wiring = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        if source_from_dict(wiring.get(CONF_MEASURED_CURRENT_SOURCE)) is None:
            return False
        return self._is_commandable_charger(controller_for(self.hass, charger_entry_id))

    def _writer_direction_known(self, charger_entry_id: str) -> bool:
        """`_direction_known_for`, except on a direct site in a charge, where it is what it was when the charge
        started."""
        held = self._direction_at_charge_start.get(charger_entry_id)
        if held is not None and self._in_charge(charger_entry_id):
            return held
        return self._direction_known_for(charger_entry_id)

    def _in_charge(self, charger_entry_id: str) -> bool:
        """Whether this charger is in a charge: charging, a start of ours on its way, or paused by load balancing
        (the charge goes on once there is room). Ends when the charger stops or the car is unplugged."""
        charger_controller = controller_for(self.hass, charger_entry_id)
        if charger_controller is None:
            return False
        return bool(
            charger_controller.charging or charger_controller.start_pending or charger_controller.paused_by_balancing
        )

    def _update_charge_writers(self) -> None:
        """On a direct site, note for each charger whose charge just started whether its direction is known now,
        and forget it for a charger no longer in a charge. A charge that started with the sun writing its current
        keeps the sun as its writer, and the regulator's full rules off it, even once its phases are confirmed; one
        that started with active control keeps active control, which falls back to the magnitude's rules if a
        confirmation is withdrawn (a lowering on an overload by |I|, a raise within the room |I| leaves) rather
        than handing the charge to the sun."""
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DIRECT:
            self._direction_at_charge_start.clear()
            return
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            if not self._in_charge(charger_entry_id):
                self._direction_at_charge_start.pop(charger_entry_id, None)
            elif charger_entry_id not in self._direction_at_charge_start:
                self._direction_at_charge_start[charger_entry_id] = self._direction_known_for(charger_entry_id)

    def _direction_known_for(self, charger_entry_id: str) -> bool:
        """Whether the latest result knows the direction on every phase this charger may draw on
        (`regulator.direction_phases`), as the regulator requires before deciding on it."""
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        if mode == MEASUREMENT_MODE_DERIVED:
            return True
        if mode != MEASUREMENT_MODE_DIRECT:
            return False
        request = next(
            (request for request in self._build_requests() if request.charger_entry_id == charger_entry_id), None
        )
        if request is None:
            return False
        sources = self.result.phase_direction_source
        return all(sources.get(phase) for phase in direction_phases(request))

    def _active_control_allowed(self) -> bool:
        """Both gates: the compile-time `ACTIVE_CONTROL_READY` and this site's
        `CONF_ACTIVE_CONTROL_ENABLED` option (off by default). They are independent so neither alone
        can move a charger.
        """
        return bool(ACTIVE_CONTROL_READY) and bool(
            self.config.get(CONF_ACTIVE_CONTROL_ENABLED, False)
        )

    def _schedule_apply_active_control(self) -> None:
        """Queue one apply pass unless one is queued and has not begun (it reads the latest decisions when it
        does). A pass that is waiting for its chargers' operations holds no other pass back: a charger whose
        operation still runs is skipped, and looked at again when that operation returns.
        """
        if self._closed or self._apply_pending:
            return
        self._apply_pending = True
        task = self.hass.async_create_task(
            self._async_apply_active_control(), f"spotnav site {self.entry_id} apply pass"
        )
        self._apply_task = task
        self._apply_passes.add(task)
        task.add_done_callback(self._apply_passes.discard)

    async def _async_apply_active_control(self) -> None:
        """Write this recompute's decisions to the chargers that opted in.

        The only place a regulator decision becomes a charger command; gated by
        `_active_control_allowed`. Per charger, in decision order:

        1. skip a charger that is not commandable (`_is_commandable_charger`);
        2. skip a decision with no proposed current (a refusal is never a silent keep);
        3. hold unless `applyability_failure` passes on freshly re-read measurements;
        4. if yield stepping is enabled, consult the `YieldStepper`:
           "hold" writes nothing, "write" replaces the proposal, "passthrough" keeps it (all pass
           `urgent` on);
        5. let the charger's `RegulatorDamper` decide between write and hold;
        6. round to whole amps (debug-logged when it changes the value) and call the charger's
           `_async_assign_current`.

        An import overload (`is_import_overload`: `MUST_LOWER_REASONS`, or the pause an overload was legalised to) passes every gate that is not about safety: a membership
        conflict, a slow meter, a resume or probe about to start, the step guard's holds, yield stepping's holds
        and steps, the band of a battery at the limit and the damper. Steps 1 and 3 still apply, a running battery
        probe still judges its car, and the lowering is written at once (`_async_apply_must_lower`), unless the
        battery's yield is verified on the site and the site is below the yield ceiling (the stepper then judges
        it as in 4).

        Outcomes are logged once per change (`_log_active_control_outcome`). This method knows
        nothing about why a decision says what it says; that is `site/regulator.py`.
        """
        self._apply_pending = False
        if not self._active_control_allowed() or self._closed:
            return
        decisions = dict(self.regulator_decisions)
        # A charger of doubtful ownership is not regulated, and nothing is regulated on a meter load balancing
        # reads that is fresh only now and then. Neither holds an import overload's lowering: less current is
        # safe whoever owns the charger, and the lowering is still re-checked on the fresh readings below.
        # Held proposals are still logged.
        held_detail: str | None = None
        if self.membership_conflicts:
            held_detail = "membership_conflict"
        elif self.load_balancing_slow_meters:
            held_detail = DETAIL_HELD_METER_TOO_SLOW
        if held_detail is not None:
            for charger_entry_id, decision in decisions.items():
                if decision.proposed_current_a is not None and not _must_lower(decision):
                    self._log_active_control_outcome(
                        charger_entry_id, decision, outcome="held", detail=held_detail
                    )
            decisions = {
                charger_entry_id: decision
                for charger_entry_id, decision in decisions.items()
                if _must_lower(decision)
            }
            if not decisions:
                return
        fresh = self._calculate()
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        margin_by_charger = self._most_restrictive_margin_by_charger(fresh)
        # Each charger's step runs as its own task: one charger's slow service call (a write, a resume's or a
        # probe's start through a cloud that takes its time to answer) never holds another charger's
        # must-lower write, in this pass or the next. Steps start in decision order; one step per charger.
        spawned: list[asyncio.Task[None]] = []
        for charger_entry_id, decision in decisions.items():
            if not self._active_control_allowed():
                break
            running = self._charger_ops.get(charger_entry_id)
            if running is not None and not running.done():
                # Its previous operation still runs: decided again as soon as that returns.
                self._skipped_while_busy.add(charger_entry_id)
                _LOGGER.debug(
                    "SpotNav site %s active control: charger %s skipped this pass, its previous command runs",
                    self.entry_id,
                    charger_entry_id,
                )
                continue
            task = self.hass.async_create_task(
                self._async_charger_step(charger_entry_id, decision, fresh, max_age_s, margin_by_charger),
                f"spotnav site {self.entry_id} step for {charger_entry_id}",
            )
            self._charger_ops[charger_entry_id] = task
            task.add_done_callback(
                lambda done, charger_entry_id=charger_entry_id: self._on_charger_op_done(charger_entry_id, done)
            )
            spawned.append(task)
        if not spawned:
            return
        # Awaited so that whoever awaits this pass sees its steps through; no later pass waits for it.
        try:
            await asyncio.wait(spawned)
        except asyncio.CancelledError:
            # A retired pass takes its steps with it: none is left running unowned.
            for task in spawned:
                task.cancel()
            raise
        await self._async_pause_fallbacks(decisions, fresh, max_age_s, margin_by_charger)

    async def _async_pause_fallbacks(
        self,
        decisions: Mapping[str, RegulatorDecision],
        fresh: SiteCapacityResult,
        max_age_s: float,
        margin_by_charger: dict[str, float | None],
    ) -> None:
        """A switch-only charger's pause that could not be sent in this pass: the chargers this pass held at their
        minimum for it (`RegulatorDecision.pause_if_switched_pause_fails`) on a phase it shares are paused instead,
        in this same pass. Their lowering to the minimum already went out; this only follows a failed command."""
        if not self._failed_switched_pauses:
            return
        failed = self._failed_switched_pauses
        self._failed_switched_pauses = []
        phases: set[PhaseName] = set()
        for _charger_entry_id, freed in failed:
            phases.update(freed)
        steps: list[asyncio.Task[None]] = []
        for charger_entry_id, decision in decisions.items():
            if not decision.pause_if_switched_pause_fails or not phases.intersection(decision.basis):
                continue
            if not self._active_control_allowed():
                break
            running = self._charger_ops.get(charger_entry_id)
            if running is not None and not running.done():
                continue
            pause = replace(
                decision,
                proposed_current_a=0.0,
                reason="paused_safe_current_below_charger_minimum",
                pause_if_switched_pause_fails=False,
            )
            _LOGGER.warning(
                "SpotNav site %s active control: a switch-only charger could not be paused; charger %s is paused instead",
                self.entry_id,
                charger_entry_id,
            )
            task = self.hass.async_create_task(
                self._async_charger_step(charger_entry_id, pause, fresh, max_age_s, margin_by_charger),
                f"spotnav site {self.entry_id} fallback pause for {charger_entry_id}",
            )
            self._charger_ops[charger_entry_id] = task
            task.add_done_callback(
                lambda done, charger_entry_id=charger_entry_id: self._on_charger_op_done(charger_entry_id, done)
            )
            steps.append(task)
        if steps:
            await asyncio.wait(steps)

    async def _async_charger_step(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
        margin_by_charger: dict[str, float | None],
    ) -> None:
        """One charger's step of a pass, as that charger's own task; its failure is its own."""
        try:
            await self._async_apply_to_charger(charger_entry_id, decision, fresh, max_age_s, margin_by_charger)
        except Exception:  # noqa: BLE001 - one charger's failure must not cost the others their writes
            self._log_charger_pass_failure(charger_entry_id)

    def _on_charger_op_done(self, charger_entry_id: str, task: asyncio.Task[None]) -> None:
        """A charger's operation ended: forget it, and if a pass skipped the charger meanwhile, decide again now
        on the latest decisions (a lower current that came up meanwhile goes out at once)."""
        if self._charger_ops.get(charger_entry_id) is task:
            del self._charger_ops[charger_entry_id]
        if charger_entry_id in self._skipped_while_busy:
            self._skipped_while_busy.discard(charger_entry_id)
            if not self._closed and not task.cancelled():
                self._schedule_apply_active_control()

    def _log_charger_pass_failure(self, charger_entry_id: str) -> None:
        _LOGGER.exception(
            "SpotNav site %s active control: charger %s failed; the pass goes on with the others",
            self.entry_id,
            charger_entry_id,
        )

    def _held_while_phases_settle(
        self, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision
    ) -> bool:
        """Whether this pass decides nothing on a charger whose phase switch settles (`ChargingController.
        phase_switch_settling`): no raise, no resume, no probe on a charge the charger itself interrupts. A
        must-lower (an import overload) and any lowering still act: a phase switch never holds back the fuse's
        protection."""
        if getattr(charger_controller, "phase_switch_settling", False) is not True:
            return False
        if is_import_overload(decision) or decision.reason == REASON_MAGNITUDE_LOWERING:
            return False
        proposed = decision.proposed_current_a
        previous = self._damper_for(charger_entry_id).last_written_a
        return proposed is None or previous is None or proposed >= previous

    async def _async_apply_to_charger(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
        margin_by_charger: dict[str, float | None],
    ) -> bool:
        """One charger's step of `_async_apply_active_control`, run as that charger's operation
        (`_async_charger_step`). `False` when active control was turned off meanwhile.

        Decide and write alternate in a fixed order, and nothing is decided across an await: the path is chosen
        (`_charger_route`) and taken (`_async_take_route`); a regulated step is prepared (`_regulation_start`), the
        resume and the battery probe are tried (awaited), and only then its current is decided
        (`_decide_regulated_step`) and written (`_async_take_regulated_step`)."""
        # Re-checked per charger: a pass admitted while active control was on must not
        # keep writing after it was turned off (see `async_disable_active_control`).
        if not self._active_control_allowed():
            return False
        charger_controller = controller_for(self.hass, charger_entry_id)
        route = self._charger_route(charger_entry_id, charger_controller, decision, fresh, max_age_s)
        if route.kind != "regulate":
            await self._async_take_route(
                route, charger_entry_id, charger_controller, decision, fresh, max_age_s, margin_by_charger
            )
            return True
        start = self._regulation_start(charger_entry_id, charger_controller, decision)
        # A grid-charging battery that may give way to the car: start the car at its minimum as
        # a probe (only where nothing else would start it; see `site/battery_probe.py`). Never in place of a
        # lowering that is due; a charger the overload has already stopped may still be resumed or probed.
        if not start.lowering_due and await self._async_maybe_resume_paused_charge(
            charger_entry_id, charger_controller, start.decision, fresh, start.damper, start.previous_setpoint
        ):
            return True
        if not start.lowering_due and await self._async_maybe_start_battery_probe(
            charger_entry_id, charger_controller, start.decision, fresh, start.damper, start.previous_setpoint
        ):
            return True
        step = self._decide_regulated_step(charger_entry_id, charger_controller, start, fresh, margin_by_charger)
        return await self._async_take_regulated_step(
            charger_entry_id, charger_controller, start, step, fresh, margin_by_charger
        )

    def _charger_route(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
    ) -> ChargerRoute:
        """Which path this charger's step takes, the first that applies: a charger whose current is not set (a
        switch-only one, else held), a running battery probe, a lost measurement, a phase switch settling, no
        proposal, a decision on the current's magnitude, the fresh readings re-checked; else the regulator's own
        current (`regulate`). Nothing is awaited here."""
        if not self._is_commandable_charger(charger_controller):
            if self._is_switch_only_charger(charger_controller):
                return ChargerRoute("switch_only")
            return ChargerRoute(
                "held",
                detail=(
                    "charger_not_commandable"
                    if charger_controller is not None
                    else "charger_not_loaded"
                ),
            )
        probe = self._battery_probes.get(charger_entry_id)
        if probe is not None and probe.probing:
            # A battery probe is running (or its stop is not confirmed yet): it alone judges
            # this charger until it is over, on the freshly read measurements. It is a safety judge of its
            # own, an import overload included: bounded by the fuse (`PROBE_MAX_FUSE_FACTOR`), by what the car
            # can explain and by its window, and ended by a hard stop (`_async_battery_probe_pass`).
            return ChargerRoute("battery_probe", probe=probe)
        lost = self._measurement_lost_due(charger_entry_id, fresh)
        if lost is not None and self._draws_above_minimum(charger_entry_id, charger_controller):
            return ChargerRoute("step_to_minimum", lost=lost)
        if self._held_while_phases_settle(charger_entry_id, charger_controller, decision):
            return ChargerRoute("held", detail="phase_switch_settling")
        if decision.proposed_current_a is None:
            if decision.reason in DIRECTION_UNKNOWN_REASONS and charger_controller.paused_by_balancing:
                return ChargerRoute("resume_direction_unknown")
            if decision.reason == REASON_CHARGER_MEASUREMENT_UNUSABLE and charger_controller.paused_by_balancing:
                return ChargerRoute("resume_or_probe_unusable")
            return ChargerRoute("no_proposal")
        if decision.reason == REASON_MAGNITUDE_LOWERING:
            return ChargerRoute("magnitude_lowering")
        if decision.reason == REASON_MAGNITUDE_RAISE:
            return ChargerRoute("magnitude_raise")
        failure = applyability_failure(
            decision=decision,
            signed_active_power_w=fresh.phase_signed_active_power_w,
            signed_active_power_age_s=fresh.phase_signed_active_power_age_s,
            signed_active_power_reason=fresh.phase_signed_active_power_reason,
            max_age_s=max_age_s,
            zero_margin_w=DEFAULT_ZERO_MARGIN_W,
        )
        if failure is not None:
            return ChargerRoute("held", detail=failure.kind, detail_phase=failure.phase)
        return ChargerRoute("regulate")

    async def _async_take_route(
        self,
        route: ChargerRoute,
        charger_entry_id: str,
        charger_controller: Any,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
        margin_by_charger: dict[str, float | None],
    ) -> None:
        """Take a path `_charger_route` chose, other than `regulate`: log a hold, or hand the charger to the
        path's own step."""
        kind = route.kind
        if kind == "held":
            self._log_active_control_outcome(
                charger_entry_id, decision, outcome="held", detail=route.detail, detail_phase=route.detail_phase
            )
        elif kind == "switch_only":
            await self._async_apply_to_switch_only(charger_entry_id, charger_controller, decision, fresh, max_age_s)
        elif kind == "battery_probe":
            await self._async_battery_probe_pass(
                charger_entry_id, charger_controller, decision, fresh, route.probe
            )
        elif kind == "step_to_minimum":
            await self._async_step_to_minimum(charger_entry_id, charger_controller, decision, route.lost)
        elif kind == "resume_direction_unknown":
            # A charge an overload by |I| paused on a phase whose direction is not known: resumed as any balancing
            # pause is, within the room |I| leaves (a start needs no direction), never probed.
            damper = self._damper_for(charger_entry_id)
            await self._async_maybe_resume_paused_charge(
                charger_entry_id, charger_controller, decision, fresh, damper, damper.last_written_a
            )
        elif kind == "resume_or_probe_unusable":
            # A charger load balancing stopped is off by its own control, and an OCPP charger sends no meter
            # values then: its reading grows too old to decide a current on, but a stopped charger draws
            # nothing, and the resume and the probe judge the site's own readings. Without this the charge it
            # holds back is never tried again (the night of 2026-10-09).
            damper = self._damper_for(charger_entry_id)
            if not await self._async_maybe_resume_paused_charge(
                charger_entry_id, charger_controller, decision, fresh, damper, damper.last_written_a
            ):
                await self._async_maybe_start_battery_probe(
                    charger_entry_id, charger_controller, decision, fresh, damper, damper.last_written_a
                )
        elif kind == "magnitude_lowering":
            await self._async_apply_magnitude_lowering(charger_entry_id, charger_controller, decision, fresh, max_age_s)
        elif kind == "magnitude_raise":
            await self._async_apply_magnitude_raise(
                charger_entry_id, charger_controller, decision, fresh, max_age_s, margin_by_charger.get(charger_entry_id)
            )

    def _regulation_start(
        self, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision
    ) -> RegulationStart:
        """A regulated step up to the resume and the battery probe: what was written, what is on the charger, the
        overload's proposal capped at what was written, and whether a lowering is due."""
        # `_charger_route` routes a decision without a proposal elsewhere.
        proposed = cast(float, decision.proposed_current_a)
        # Damping decides write or hold; consulted every pass so a pending value's dwell
        # advances.
        damper = self._damper_for(charger_entry_id)
        # Captured before `consider`, which advances this charger's own
        # Captured before `consider` advances the damper; also the yield stepper's `assigned_a`
        # (the value last written).
        previous_setpoint = damper.last_written_a
        min_current_a = self._min_current_a(charger_entry_id)
        previous_setpoint = self._forget_pause_when_charging(
            damper, charger_controller, previous_setpoint, min_current_a, proposed
        )

        # What was written, before an overload takes a reading above it for what is on the charger.
        written_a = previous_setpoint
        if is_import_overload(decision):
            on_charger = self._overload_from_charger(
                charger_entry_id, charger_controller, decision, damper, previous_setpoint, min_current_a
            )
            if on_charger is not None and previous_setpoint is not None:
                # The proposal never goes above what was written on that account.
                if proposed > previous_setpoint:
                    proposed = previous_setpoint
                    decision = replace(decision, proposed_current_a=proposed)
                previous_setpoint = on_charger

        # An import overload (`is_import_overload`, its pause included): from here on no gate that is not about safety holds its lowering.
        # It ends in a write of a lower current (or, refused, the charger's safety stop), unless what is on the
        # charger is already at or below the proposal (`_async_apply_must_lower`).
        overload = is_import_overload(decision)
        lowering_due = overload and (previous_setpoint is None or proposed < previous_setpoint)
        return RegulationStart(
            decision=decision,
            proposed=proposed,
            damper=damper,
            previous_setpoint=previous_setpoint,
            written_a=written_a,
            overload=overload,
            lowering_due=lowering_due,
        )

    def _decide_regulated_step(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        start: RegulationStart,
        fresh: SiteCapacityResult,
        margin_by_charger: dict[str, float | None],
    ) -> RegulatedStep:
        """What a regulated step does once the resume and the probe have passed: the proposal guarded
        (`_guarded_proposal`), the yield stepper consulted (`_regulated_yield_verdict`), and then an overload's
        lowering (`_overload_step`) or the damper's write or hold (`_damped_step`). Nothing is awaited; the damper's
        and the stepper's bookkeeping advance as they are consulted."""
        decision = start.decision
        proposed = start.proposed
        previous_setpoint = start.previous_setpoint
        minimum = self._min_current_a(charger_entry_id)
        if (
            not start.lowering_due
            and previous_setpoint is not None
            and previous_setpoint < minimum
            and proposed > previous_setpoint
            and charger_controller.paused_by_balancing
        ):
            # A charge load balancing paused is given back by the resume or the probe above, with their margin and
            # dwell, never by a raise of the regulator's: the charger is stopped, and a current written to it would
            # stand for one on it (the damper's), which no resume follows any more. The raise comes from the stopped
            # charger's last reading (an OCPP charger sends none without a transaction), the car's draw from before
            # the pause, which the regulator keeps "unchanged" once the overload is gone.
            return RegulatedStep("held", decision, detail="paused_by_balancing")
        decision, proposed, site_read_at, phases_read_at = self._guarded_proposal(
            charger_entry_id, start, decision, proposed, minimum, fresh, margin_by_charger
        )
        yield_verdict = self._regulated_yield_verdict(charger_entry_id, decision, fresh, previous_setpoint)
        if start.overload and not (
            yield_verdict is not None
            and (yield_verdict.yield_verified or yield_verdict.battery_share_step)
            and yield_verdict.reason != "passthrough_ceiling"
        ):
            return self._overload_step(
                charger_entry_id,
                charger_controller,
                start,
                decision,
                proposed,
                yield_verdict,
                fresh,
                site_read_at,
                phases_read_at,
            )
        return self._damped_step(
            charger_entry_id,
            charger_controller,
            start,
            decision,
            proposed,
            yield_verdict,
            fresh,
            margin_by_charger,
            site_read_at,
        )

    def _guarded_proposal(
        self,
        charger_entry_id: str,
        start: RegulationStart,
        decision: RegulatorDecision,
        proposed: float,
        minimum: float,
        fresh: SiteCapacityResult,
        margin_by_charger: dict[str, float | None],
    ) -> tuple[RegulatorDecision, float, float | None, dict[PhaseName, float | None]]:
        """The proposal after the first word on a charge with the battery filling the fuse and after the step
        guard, with the readings it was guarded on: `(decision, proposed, site_read_at, phases_read_at)`."""
        previous_setpoint = start.previous_setpoint
        if (
            previous_setpoint is None
            and proposed > minimum
            and not self._car_draws(charger_entry_id, decision)
            and self._battery_takes_the_fuse()
        ):
            # The first word on a charge that starts with its current not known here (a start, a charger that began
            # by itself): with the battery filling the fuse it is the car's minimum, never the whole request on a
            # basis yield stepping has not had yet. A lowering only, and never of a car already drawing; the stepper
            # raises it on what the battery gives up.
            decision = replace(decision, proposed_current_a=minimum)
            proposed = minimum

        # No step to the very edge, no cut on a charger reading that cannot show the last step yet, one cut per
        # site reading (`site/step_guard.py`). A real overload passes through untouched, but it too is cut once per
        # reading of the phase that limits it (`_async_apply_must_lower`), so that reading's own time is the one kept.
        site_read_at = self._phase_read_at(fresh, decision.limiting_phase)
        phases_read_at = self._phases_read_at(fresh)
        guarded = self._step_guard_for(charger_entry_id).guard(
            now=dt_util.utcnow().timestamp(),
            proposed_a=proposed,
            previous_a=previous_setpoint,
            requested_a=next((basis.requested_current_a for basis in decision.basis.values()), None),
            margin_a=margin_by_charger.get(charger_entry_id),
            charger_read_at=self._charger_read_at(decision),
            site_read_at=site_read_at,
            min_current_a=self._min_current_a(charger_entry_id),
        )
        if (
            guarded.rule is not None
            and guarded.proposed_a != proposed
            # An overload takes the guard's gentler lowering (a trimmed overshoot), never its hold.
            and not (start.overload and (previous_setpoint is None or guarded.proposed_a >= previous_setpoint))
        ):
            _LOGGER.debug(
                "SpotNav site %s active control: charger %s proposal %sA taken as %sA (%s)",
                self.entry_id,
                charger_entry_id,
                proposed,
                guarded.proposed_a,
                guarded.rule,
            )
            decision = replace(decision, proposed_current_a=guarded.proposed_a)
            proposed = guarded.proposed_a
        return decision, proposed, site_read_at, phases_read_at

    def _regulated_yield_verdict(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        previous_setpoint: float | None,
    ) -> YieldVerdict | None:
        """The yield stepper's verdict on this step, recorded and logged; `None` with yield stepping off."""
        # Yield-verified stepping, only when enabled.
        yield_verdict: YieldVerdict | None = None
        if bool(self.config.get(CONF_YIELD_STEPPING_ENABLED, DEFAULT_YIELD_STEPPING_ENABLED)):
            yield_verdict = self._consult_yield_stepper(
                charger_entry_id=charger_entry_id,
                decision=decision,
                fresh=fresh,
                assigned_a=previous_setpoint,
            )
            self._record_yield_stepping_verdict(charger_entry_id, yield_verdict)
            self._log_yield_stepping_transition(charger_entry_id, yield_verdict, fresh)
            yield_verdict = self._yield_verdict_under_target(
                charger_entry_id, decision, yield_verdict, previous_setpoint
            )
            if (
                decision.reason == REASON_HELD_STILL_NO_RAISE
                and yield_verdict is not None
                and yield_verdict.action == "write"
                and yield_verdict.current_a is not None
                and (previous_setpoint is None or yield_verdict.current_a > previous_setpoint)
            ):
                # A still phase is trusted for holding and lowering, never for raising: not the stepper's step or
                # probe either (its readings of the phase come from the same still power).
                yield_verdict = replace(yield_verdict, action="hold", current_a=None, reason=REASON_HELD_STILL_NO_RAISE)
        return yield_verdict

    def _overload_step(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        start: RegulationStart,
        decision: RegulatorDecision,
        proposed: float,
        yield_verdict: YieldVerdict | None,
        fresh: SiteCapacityResult,
        site_read_at: float | None,
        phases_read_at: dict[PhaseName, float | None],
    ) -> RegulatedStep:
        """An import overload the stepper does not judge: its lowering (`must_lower`), or the battery's band holding
        it."""
        previous_setpoint = start.previous_setpoint
        # The stepper is still fed the observation (its bookkeeping follows the site), but only its own lowering
        # is taken from it; a hold, a step up or a passthrough leaves the overload's proposal as it is. The
        # exceptions are a battery whose yield is verified on this site, below the yield ceiling (the stepper's
        # hard ceiling, `yield_ceiling_a`), and a step into the battery's share within its allowance over the
        # limit, which is how that yield gets verified on a battery holding the grid at the fuse: the stepper
        # judges that overload, and takes the step back unless the battery gives way.
        stepped = (
            yield_verdict.current_a
            if yield_verdict is not None
            and yield_verdict.action == "write"
            and yield_verdict.current_a is not None
            and previous_setpoint is not None
            and yield_verdict.current_a < previous_setpoint
            else None
        )
        # The stepper's own lowering (a step taken back) never goes above the overload's: the lower one is written.
        target_a = proposed if stepped is None else (stepped if proposed is None else min(stepped, proposed))
        if self._lowering_held_by_battery(
            charger_entry_id, charger_controller, decision, fresh, previous_setpoint, target_a
        ):
            # Within the band, the battery's own regulation: the car keeps its current (the fuse still holds as
            # the ceiling of every step until the battery is seen to give way). Nothing is lowered, so what is
            # on the charger is what was written: a reading above it that the overload took for the charger's
            # (an OCPP meter value half a minute behind a cut) must not stand for it, or the next raise to the
            # plan's current would be lost in the deadband.
            return RegulatedStep(
                "held",
                decision,
                yield_verdict=yield_verdict,
                detail=DETAIL_HELD_BATTERY_AT_LIMIT,
                restore_written_a=start.written_a,
            )
        return RegulatedStep(
            "must_lower",
            decision,
            yield_verdict=yield_verdict,
            target_a=target_a,
            site_read_at=site_read_at,
            phases_read_at=phases_read_at,
        )

    def _damped_step(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        start: RegulationStart,
        decision: RegulatorDecision,
        proposed: float,
        yield_verdict: YieldVerdict | None,
        fresh: SiteCapacityResult,
        margin_by_charger: dict[str, float | None],
        site_read_at: float | None,
    ) -> RegulatedStep:
        """Any other regulated step: the stepper's hold, the battery's band, or the damper's write or hold."""
        damper = start.damper
        previous_setpoint = start.previous_setpoint
        overload = start.overload
        if yield_verdict is not None and yield_verdict.action == "hold":
            # A hold carries no current: skip the damper and write nothing.
            return RegulatedStep(
                "held", decision, yield_verdict=yield_verdict, detail=f"yield_stepping_{yield_verdict.reason}"
            )

        if (
            not overload
            and not self._target_lowering(decision, previous_setpoint)
            and yield_verdict is not None
            and yield_verdict.action == "passthrough"
            and (
                (
                    yield_verdict.reason != "passthrough_ceiling"
                    and self._battery_holds_grid_at_limit(
                        decision, fresh, charger_controller, charger_entry_id, previous_setpoint
                    )
                )
                # A grid read at exactly the limit is the unverified ceiling's hit, not an overload: held the same
                # way as an overload within the band.
                or self._lowering_held_by_battery(
                    charger_entry_id, charger_controller, decision, fresh, previous_setpoint, proposed
                )
            )
        ):
            # The battery regulating the grid to the limit, not an overload: the car is not
            # stepped down for it. Anything above the band never gets here.
            return RegulatedStep(
                "held", decision, yield_verdict=yield_verdict, detail=DETAIL_HELD_BATTERY_AT_LIMIT
            )

        # An overload the stepper judges (a verified battery below the yield ceiling) is never held for the dwell:
        # urgency only ever hastens a reduction. The import target's lowering to a current is not held either: an amp's
        # lowering kept back by the deadband would be drawn to the hour's end, past the target. Its pause still waits
        # for the dwell, as every pause does: a pause decided in the hour's last seconds is then never sent.
        target_lowering = (
            self._target_lowering(decision, previous_setpoint) and decision.reason == REASON_IMPORT_TARGET_HELD
        )
        if yield_verdict is not None and yield_verdict.action == "write":
            # The stepper's own current replaces the raw proposal; `urgent` lets a revert skip
            # deadband and dwell.
            damping = damper.consider(
                proposed_current_a=yield_verdict.current_a,
                margin_a=margin_by_charger.get(charger_entry_id),
                urgent=yield_verdict.urgent or overload or target_lowering,
                # A step sized from a battery that was verified to give way is paced by the
                # stepper's own settle time and gap, not by the dwell.
                verified_step=(
                    yield_verdict.battery_credit_a is not None
                    or yield_verdict.reason == "down_step_absorbed_by_battery"
                ),
                # The last step to the request may be smaller than the deadband; it still waits
                # for the dwell.
                reaches_request=yield_verdict.reaches_request
                or self._restores_target_lowering(charger_entry_id, yield_verdict.current_a, previous_setpoint),
            )
        else:
            # Passthrough: the raw proposal, urgent only if the stepper says so. A raise that gives back the target's
            # own lowering this hour is not swallowed by the deadband (it still waits for the dwell), or a 1 A lowering
            # written at once would never come back within the hour.
            damping = damper.consider(
                proposed_current_a=proposed,
                margin_a=margin_by_charger.get(charger_entry_id),
                urgent=(yield_verdict.urgent if yield_verdict is not None else False) or overload or target_lowering,
                reaches_request=self._restores_target_lowering(charger_entry_id, proposed, previous_setpoint),
            )
        if not damping.write or damping.current_a is None:
            return RegulatedStep(
                "held", decision, yield_verdict=yield_verdict, detail=f"damping_{damping.reason}"
            )
        setpoint = regulated_setpoint(damping.current_a, self._charger_floor_a(charger_entry_id))
        if setpoint != damping.current_a:
            _LOGGER.debug(
                "SpotNav site %s active control: charger %s proposal %sA is "
                "rounded to %sA before writing",
                self.entry_id,
                charger_entry_id,
                damping.current_a,
                setpoint,
            )
        # Last synchronous check before the write; nothing awaits between here and the charger's
        # lock.
        if not self._active_control_allowed() or self._closed:
            return RegulatedStep("stopped", decision)
        return RegulatedStep(
            "write",
            decision,
            yield_verdict=yield_verdict,
            damping=damping,
            setpoint=setpoint,
            site_read_at=site_read_at,
        )

    async def _async_take_regulated_step(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        start: RegulationStart,
        step: RegulatedStep,
        fresh: SiteCapacityResult,
        margin_by_charger: dict[str, float | None],
    ) -> bool:
        """Carry out what `_decide_regulated_step` decided, at once (nothing is awaited before the write itself):
        log a hold, or write the must-lower or the damped setpoint. `False` when active control was turned off."""
        damper = start.damper
        if step.kind == "held":
            restore = step.restore_written_a
            if restore is not None and damper.last_written_a != restore:
                damper.forget_write(restore)
            self._log_active_control_outcome(
                charger_entry_id,
                step.decision,
                outcome="held",
                detail=step.detail,
                yield_verdict=step.yield_verdict,
            )
            return True
        if step.kind == "stopped":
            return False
        if step.kind == "must_lower":
            return await self._async_apply_must_lower(
                charger_entry_id,
                charger_controller,
                step.decision,
                damper,
                cast(float, step.target_a),
                start.previous_setpoint,
                margin_by_charger.get(charger_entry_id),
                step.yield_verdict,
                step.site_read_at,
                written_a=start.written_a,
                fresh=fresh,
                phases_read_at=cast(Mapping[PhaseName, float | None], step.phases_read_at),
            )
        await self._async_write_regulated(
            charger_entry_id,
            charger_controller,
            step.decision,
            damper,
            cast(DampingDecision, step.damping),
            cast(int, step.setpoint),
            start.previous_setpoint,
            step.yield_verdict,
            site_read_at=step.site_read_at,
        )
        return True

    async def _async_apply_to_switch_only(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
    ) -> None:
        """One switch-only charger's step (`ChargingController.is_switch_only`): its current cannot be set, so there is
        nothing to lower, to step to its minimum or to probe with. Two actions only:

        * an import overload (`is_import_overload`, `decide_switched_load`'s pause) still shown on the freshly read
          measurements pauses the charge at once, through the regulator's own pause (`_async_write_regulated` with
          0 A: `ChargingController.async_apply_regulated_current`, a balancing pause the core sees as any other);
        * a charge balancing paused (or whose start it held back) is resumed by `_async_maybe_resume_paused_charge`
          once every phase has room for its whole switched current plus the usual margin, for the dwell.

        A lost site measurement does nothing here: the charger cannot be lowered, and pausing it on no evidence of
        an overload would stop charges on every meter hiccup, as for a charger already at its minimum.
        """
        damper = self._damper_for(charger_entry_id)
        if decision.reason == REASON_MAGNITUDE_LOWERING and decision.proposed_current_a is not None:
            # A charge whose direction was lost mid-charge on a direct site, over the limit by |I|: paused while the
            # fresh reading still shows it (as `_async_apply_magnitude_lowering` lowers a charger whose current is set).
            request = next(
                (r for r in self._build_requests(credit=False) if r.charger_entry_id == charger_entry_id), None
            )
            again = (
                None
                if request is None or fresh.state != "observing"
                else magnitude_overload_lowering(site_result=fresh, request=request, max_age_s=max_age_s)
            )
            if again is None or again.proposed_current_a is None:
                self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="overload_over")
                return
            await self._async_pause_switch_only(charger_entry_id, charger_controller, decision, damper)
            return
        if is_import_overload(decision) and decision.proposed_current_a is not None:
            failure = applyability_failure(
                decision=decision,
                signed_active_power_w=fresh.phase_signed_active_power_w,
                signed_active_power_age_s=fresh.phase_signed_active_power_age_s,
                signed_active_power_reason=fresh.phase_signed_active_power_reason,
                max_age_s=max_age_s,
                zero_margin_w=DEFAULT_ZERO_MARGIN_W,
            )
            if failure is not None:
                self._log_active_control_outcome(
                    charger_entry_id, decision, outcome="held", detail=failure.kind, detail_phase=failure.phase
                )
                return
            await self._async_pause_switch_only(charger_entry_id, charger_controller, decision, damper)
            return
        if decision.reason == REASON_IMPORT_TARGET_PAUSED and decision.proposed_current_a == 0.0:
            # The import target: its whole switched power no longer fits the hour. Paused on the fresh readings
            # (`_hold_to_import_target` judged that the pause keeps every phase it draws on an import).
            failure = applyability_failure(
                decision=decision,
                signed_active_power_w=fresh.phase_signed_active_power_w,
                signed_active_power_age_s=fresh.phase_signed_active_power_age_s,
                signed_active_power_reason=fresh.phase_signed_active_power_reason,
                max_age_s=max_age_s,
                zero_margin_w=DEFAULT_ZERO_MARGIN_W,
            )
            if failure is not None:
                self._log_active_control_outcome(
                    charger_entry_id, decision, outcome="held", detail=failure.kind, detail_phase=failure.phase
                )
                return
            await self._async_pause_switch_only(charger_entry_id, charger_controller, decision, damper)
            return
        if charger_controller.paused_by_balancing:
            await self._async_maybe_resume_paused_charge(
                charger_entry_id, charger_controller, decision, fresh, damper, damper.last_written_a
            )
            return
        self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="switch_only_kept")

    async def _async_pause_switch_only(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        damper: RegulatorDamper,
    ) -> None:
        """Pause a switch-only charger in a charge, through the regulator's own pause. A pause of ours still settling
        (the charger has not answered it yet) is not sent again, as for a charger whose current is set; once it has
        had its time, a charger still charging is paused again."""
        if not (charger_controller.charging or charger_controller.start_pending):
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="not_charging")
            return
        previous = damper.last_written_a
        if previous is not None and previous < DEFAULT_MIN_CURRENT_A:
            if charger_controller.stop_settling:
                self._log_active_control_outcome(
                    charger_entry_id, decision, outcome="held", detail="overload_already_lowered"
                )
                return
            # Paused before, and charging again: what it draws is not what was last written.
            damper.forget_write(None)
            previous = None
        if not self._active_control_allowed() or self._closed:
            return
        try:
            write = await self._async_write_regulated(
                charger_entry_id,
                charger_controller,
                decision,
                damper,
                DampingDecision(True, 0.0, "urgent"),
                0,
                previous,
                None,
            )
        except Exception:
            self._failed_switched_pauses.append((charger_entry_id, frozenset(decision.basis)))
            raise
        if write.outcome != REGULATED_STOPPED:
            # Not paused (the command failed or was refused): the chargers held at their minimum for it are paused.
            self._failed_switched_pauses.append((charger_entry_id, frozenset(decision.basis)))

    async def _async_apply_must_lower(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        damper: RegulatorDamper,
        target_a: float,
        previous_setpoint: float | None,
        margin_a: float | None,
        yield_verdict: YieldVerdict | None,
        site_read_at: float | None,
        *,
        written_a: float | None = None,
        fresh: SiteCapacityResult,
        phases_read_at: Mapping[PhaseName, float | None],
    ) -> bool:
        """The end of an import overload's step (`is_import_overload`; a pause below the minimum stops the charge): `target_a` goes out at once, whole amps
        rounded down, past the damper's deadband, dwell and an unusable margin, as a must-lower write (a charger
        that cannot take it in time is stopped, `ChargingController.async_apply_regulated_current`).

        Written nothing in two cases. What is on the charger (what was last written, or the charger's own reading
        above it, `charger_above_written`) is already at or below `target_a`: there is nothing to lower, and the
        regulator lowers again from the next reading that still shows the overload. Or the cut would be a cut again
        on the reading of the limiting phase the last cut was made on (`site_read_at`, as `_phase_read_at` has it)
        while the charger's own reading shows that cut took (`StepGuard.cut_took_on_reading`, `written_a` what was
        written then): the site's meter has not reported since the cut, and reckoned against the charger's new current
        its old reading counts the house too high by the whole cut (a pause on a site 6 A over after a 9 A cut, the
        night of 2026-11-11). Held, `held_same_reading`, until the next reading of the phase, which decides as ever;
        a charger still reading above what was written is cut again at once, and so is a cut asked for while another
        phase over the limit has reported since the cut (`_cut_took_on_reading`). `phases_read_at` is when each
        phase's reading was taken, as this pass found them before anything was written."""
        setpoint = math.floor(target_a + 1e-9)
        if previous_setpoint is not None and setpoint >= previous_setpoint:
            self._log_active_control_outcome(
                charger_entry_id,
                decision,
                outcome="held",
                detail="overload_already_lowered",
                previous_setpoint=round(previous_setpoint),
                yield_verdict=yield_verdict,
            )
            return True
        if self._cut_took_on_reading(charger_entry_id, decision, written_a, site_read_at, fresh, phases_read_at):
            self._log_active_control_outcome(
                charger_entry_id,
                decision,
                outcome="held",
                detail="held_same_reading",
                previous_setpoint=None if previous_setpoint is None else round(previous_setpoint),
                yield_verdict=yield_verdict,
            )
            return True
        damping = damper.consider(proposed_current_a=float(setpoint), margin_a=margin_a, urgent=True)
        if not damping.write or damping.current_a != setpoint:
            # Only the damper's bookkeeping is kept from it: an overload is not held by the damper.
            damper.record_write(float(setpoint))
            damping = DampingDecision(True, float(setpoint), "urgent")
        if not self._active_control_allowed() or self._closed:
            return False
        write = await self._async_write_regulated(
            charger_entry_id,
            charger_controller,
            decision,
            damper,
            damping,
            setpoint,
            previous_setpoint,
            yield_verdict,
            site_read_at=site_read_at,
        )
        if write.written or write.outcome == REGULATED_STOPPED:
            # A cut, a pause included, whatever was on the charger before (a first write knows no previous value):
            # this reading made it.
            self._step_guard_for(charger_entry_id).note_cut_reading(site_read_at, phases_read_at)
        return True

    def _cut_took_on_reading(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        written_a: float | None,
        site_read_at: float | None,
        fresh: SiteCapacityResult,
        phases_read_at: Mapping[PhaseName, float | None],
    ) -> bool:
        """Whether a cut on `site_read_at` would be a cut again on the reading the last cut was made on while the
        charger's own readings, the decision's basis phase by phase, show that cut took (`StepGuard.
        cut_took_on_reading`): `written_a` is what was written then, the write's time the record of writes has.

        Never while a phase the charger draws on is over the limit (by the site's reading, or on the headroom the
        decision was made on, `RegulatorDecision.overloaded_phases`) on a reading newer than the cut's: the limiting
        phase is the one with the least room, which a stale reading inflated by the charger's old current can stay,
        and another phase's newer overload is not left to stand until that phase reports."""
        now = dt_util.utcnow().timestamp()
        over = [
            phase
            for phase in decision.basis
            if phase in decision.overloaded_phases
            or ((margin := fresh.measured_margin_a.get(phase)) is not None and margin < 0.0)
        ]
        return self._step_guard_for(charger_entry_id).cut_took_on_reading(
            site_read_at=site_read_at,
            written_a=written_a,
            readings=[
                (
                    basis.measured_current_a,
                    None if basis.measured_current_age_s is None else now - basis.measured_current_age_s,
                )
                for basis in decision.basis.values()
            ],
            written_at=self._written_at.get(charger_entry_id),
            over_read_at=[(phase, phases_read_at.get(phase)) for phase in over],
        )

    @staticmethod
    def _forget_pause_when_charging(
        damper: RegulatorDamper,
        charger_controller: ChargingController,
        previous_setpoint: float | None,
        min_current_a: float,
        proposed: float,
    ) -> float | None:
        """What was written, with a remembered pause forgotten when the charger charges again (a start, a resume, a
        person): what it is at is not known here, so the next proposal is a first write, at once (a lowering one
        above all), never the pause again. Not while a stop of ours settles: the charger still reporting the charge
        has not answered that stop yet. Paused again it is sent nothing, but the site is told again and decides again
        at once (a pass, the pause, a recompute, a pass, as fast as the loop runs, until the charger reports off). The
        pause stays remembered; once the stop has had its time, a charger still charging is paused again."""
        if (
            previous_setpoint is not None
            and previous_setpoint < min_current_a
            and (charger_controller.charging or charger_controller.start_pending)
            and not (charger_controller.stop_settling and proposed < min_current_a)
        ):
            damper.forget_write(None)
            return None
        return previous_setpoint

    def _overload_from_charger(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        damper: RegulatorDamper,
        written_a: float | None,
        min_current_a: float,
    ) -> float | None:
        """For an overload (by import, or by |I| where the direction is not known): the charger's fresh reading
        when it is a step above `written_a`, what was last written (`charger_above_written`: a limit the charger
        dropped, a current set in its own app, a write the site was not told of), else `None`. Then the damper
        takes that reading for what is on the charger and the lowering starts from there; the caller keeps its
        proposal at or below `written_a`.

        Never while a stop of ours settles (`written_a` below the minimum): the charger reads its old current until
        it answers, which is the stop on its way, not a current above the one written (the pause would otherwise be
        sent again and again)."""
        if written_a is None or (written_a < min_current_a and charger_controller.stop_settling):
            return None
        measured = [basis.measured_current_a for basis in decision.basis.values() if basis.measured_current_a is not None]
        on_charger = charger_above_written(
            written_a=written_a,
            measured_a=max(measured) if measured else None,
            charger_read_at=self._charger_read_at(decision),
            written_at=self._written_at.get(charger_entry_id),
        )
        if on_charger is None:
            return None
        # It may come again at the next look while the charger keeps drawing above what is written: debug.
        _LOGGER.debug(
            "SpotNav site %s active control: charger %s reads %.1fA, above the %sA written to it; "
            "the overload is lowered from what it draws",
            self.entry_id,
            charger_entry_id,
            on_charger,
            written_a,
        )
        damper.record_write(on_charger)
        return on_charger

    async def _async_apply_magnitude_lowering(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
    ) -> None:
        """Write a `magnitude_overload_lowering` decision: only while the fresh reading still shows the overload
        by |I|, never above it again, and never above what was last written (a lowering only), at once. One site
        reading makes one cut (`StepGuard.cut_took_on_reading`, the same rule as an import overload's,
        `_async_apply_must_lower`): the charger's own reading often shows the lowering before the site's meter does,
        and reckoned afresh from that reading against the site's unchanged overload the charger would be cut again,
        by the whole overload a second time (a 16 A car cut to 6 A by an oven was paused on the next pass). The
        reading is the over phase's own; a cut is made again on it only where the charger reads above what was
        written (the first cut did not take)."""
        request = next(
            (r for r in self._build_requests(credit=False) if r.charger_entry_id == charger_entry_id), None
        )
        again = (
            None
            if request is None or fresh.state != "observing"
            else magnitude_overload_lowering(site_result=fresh, request=request, max_age_s=max_age_s)
        )
        if again is None or again.proposed_current_a is None or decision.proposed_current_a is None:
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="overload_over")
            return
        site_read_at = self._phase_read_at(fresh, again.limiting_phase)
        phases_read_at = self._phases_read_at(fresh)
        damper = self._damper_for(charger_entry_id)
        setpoint = min(decision.proposed_current_a, again.proposed_current_a)
        # A pause remembered while the charger charges again (a person restarted it) is a first write, as for an
        # import overload: the charge is lowered, not paused again.
        previous_setpoint = self._forget_pause_when_charging(
            damper, charger_controller, damper.last_written_a, self._min_current_a(charger_entry_id), setpoint
        )
        measured = [b.measured_current_a for b in decision.basis.values() if b.measured_current_a is not None]
        ceiling = previous_setpoint if previous_setpoint is not None else (max(measured) if measured else None)
        # What was written, before a reading above it is taken for what is on the charger.
        written_a = previous_setpoint
        # A charger reading above what was written is lowered from what it draws, as an import overload is: the
        # ceiling is its reading, and the setpoint never goes above what was written (a car drawing 16 A on a
        # remembered 8 A, 3 A over, was held `not_a_lowering` at 13 A on every pass, the phase over the fuse).
        on_charger = self._overload_from_charger(
            charger_entry_id,
            charger_controller,
            decision,
            damper,
            previous_setpoint,
            self._min_current_a(charger_entry_id),
        )
        if on_charger is not None and previous_setpoint is not None:
            setpoint = min(setpoint, previous_setpoint)
            ceiling = previous_setpoint = on_charger
        if ceiling is None or setpoint >= ceiling:
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="not_a_lowering")
            return
        guard = self._step_guard_for(charger_entry_id)
        if self._cut_took_on_reading(charger_entry_id, decision, written_a, site_read_at, fresh, phases_read_at):
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="held_same_reading")
            return
        damping = damper.consider(
            proposed_current_a=setpoint,
            margin_a=fresh.measured_margin_a.get(again.limiting_phase) if again.limiting_phase else None,
            urgent=True,
        )
        if not damping.write or damping.current_a is None or damping.current_a > setpoint:
            self._log_active_control_outcome(
                charger_entry_id, decision, outcome="held", detail=f"damping_{damping.reason}"
            )
            return
        if not self._active_control_allowed() or self._closed:
            return
        write = await self._async_write_regulated(
            charger_entry_id,
            charger_controller,
            replace(decision, proposed_current_a=setpoint),
            damper,
            damping,
            amps_at_floor(setpoint, self._charger_floor_a(charger_entry_id)),
            previous_setpoint,
            None,
            site_read_at=site_read_at,
        )
        if write.written or write.outcome == REGULATED_STOPPED:
            # A cut, whatever was on the charger before (a first write knows no previous value): this reading made it.
            guard.note_cut_reading(site_read_at, phases_read_at)

    async def _async_apply_magnitude_raise(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        max_age_s: float,
        margin_a: float | None,
    ) -> None:
        """Write a `magnitude_decision` raise: a charge on a phase whose direction is not known, below its request
        with no phase over, is raised within the room the measured |I| leaves. Judged again on the fresh reading
        (`magnitude_decision` on the site's own margins, less what other chargers' starts and writes on their way have
        not drawn yet), and the step is reckoned from no more than was last written: a charger read seldom (a cloud)
        still reports the current from before a lowering, and a raise reckoned from that reading would give it that
        current straight back. Never above the proposal, the request or the fresh room, never at or below what was
        written (that is no raise), and then as any raise: the step guard stops a step short of the edge and keeps
        off a level that overshot, the damper's deadband and dwell hold it until the room has lasted (a cycling load
        such as an oven lowers at once and raises once it has stayed off), and the charger's own write policy may
        refuse it until its interval has passed."""
        request = next(
            (r for r in self._build_requests(credit=False) if r.charger_entry_id == charger_entry_id), None
        )
        phases = None if request is None else request.phases_used()
        delivered = None if request is None else request.measured_current_a
        if (
            request is None
            or not phases
            or delivered is None
            or fresh.state != "observing"
            or decision.proposed_current_a is None
            or charger_controller.paused_by_balancing
        ):
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="room_not_judged")
            return
        again = magnitude_decision(site_result=fresh, request=request, max_age_s=max_age_s)
        if again.reason != REASON_MAGNITUDE_RAISE or again.proposed_current_a is None:
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="room_gone")
            return
        damper = self._damper_for(charger_entry_id)
        # A pause remembered while the charger charges again (a person restarted it) is a first write, as everywhere.
        previous_setpoint = self._forget_pause_when_charging(
            damper, charger_controller, damper.last_written_a, self._min_current_a(charger_entry_id), again.proposed_current_a
        )
        drawn = max((delivered.get(phase).value or 0.0) for phase in phases)
        base = drawn if previous_setpoint is None else min(drawn, previous_setpoint)
        reserved = self._reserved_by_others_a(charger_entry_id)
        rooms = [fresh.measured_margin_a.get(phase) for phase in phases]
        if any(room is None for room in rooms):
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="room_not_judged")
            return
        room = min(max(0.0, room - reserved.get(phase, 0.0)) for phase, room in zip(phases, rooms))  # type: ignore[operator]
        setpoint = amps_at_floor(
            min(decision.proposed_current_a, again.proposed_current_a, base + room) + 1e-9,
            self._charger_floor_a(charger_entry_id),
        )
        if setpoint <= base or (previous_setpoint is not None and setpoint <= previous_setpoint):
            self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail="not_a_raise")
            return
        guarded = self._step_guard_for(charger_entry_id).guard(
            now=dt_util.utcnow().timestamp(),
            proposed_a=float(setpoint),
            previous_a=previous_setpoint,
            requested_a=request.requested_current_a,
            margin_a=margin_a,
            charger_read_at=self._charger_read_at(decision),
            site_read_at=None,
            min_current_a=self._min_current_a(charger_entry_id),
        )
        if guarded.rule is not None and guarded.proposed_a != setpoint:
            _LOGGER.debug(
                "SpotNav site %s active control: charger %s proposal %sA taken as %sA (%s)",
                self.entry_id,
                charger_entry_id,
                setpoint,
                guarded.proposed_a,
                guarded.rule,
            )
            setpoint = amps_at_floor(guarded.proposed_a + 1e-9, self._charger_floor_a(charger_entry_id))
            if setpoint <= base or (previous_setpoint is not None and setpoint <= previous_setpoint):
                self._log_active_control_outcome(charger_entry_id, decision, outcome="held", detail=guarded.rule)
                return
        decision = replace(decision, proposed_current_a=float(setpoint))
        damping = damper.consider(proposed_current_a=float(setpoint), margin_a=margin_a)
        if not damping.write or damping.current_a is None:
            self._log_active_control_outcome(
                charger_entry_id, decision, outcome="held", detail=f"damping_{damping.reason}"
            )
            return
        if damping.current_a > setpoint:
            # The dwell's pending value was a little above today's room: today's room decides.
            damper.record_write(float(setpoint))
            damping = DampingDecision(True, float(setpoint), damping.reason)
        if not self._active_control_allowed() or self._closed:
            return
        await self._async_write_regulated(
            charger_entry_id,
            charger_controller,
            decision,
            damper,
            damping,
            amps_at_floor(damping.current_a, self._charger_floor_a(charger_entry_id)),
            previous_setpoint,
            None,
            site_read_at=None,
        )

    # -- the site's measurement lost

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
        if self.result.state in UNHEALTHY_STATES:
            if self._measurement_unhealthy_since is None:
                self._measurement_unhealthy_since = now
        else:
            self._measurement_unhealthy_since = None
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            if self._measurement_lost_failure(charger_entry_id, self.result) is None:
                self._measurement_lost_stepped.discard(charger_entry_id)
                if self._measurement_lost_since.pop(charger_entry_id, None) is not None:
                    _LOGGER.info(
                        "SpotNav site %s load balancing: the measurement is back for charger %s; regulated again",
                        self.entry_id,
                        charger_entry_id,
                    )
            else:
                self._measurement_lost_since.setdefault(charger_entry_id, now)

    def _measurement_lost_due(self, charger_entry_id: str, result: SiteCapacityResult) -> ApplyabilityFailure | None:
        """How the measurement is lost for this charger on `result`, once it has been for `MEASUREMENT_LOST_GRACE_S`;
        else `None`."""
        since = self._measurement_lost_since.get(charger_entry_id)
        if since is None or self._yield_now() - since < MEASUREMENT_LOST_GRACE_S:
            return None
        return self._measurement_lost_failure(charger_entry_id, result)

    def _minimum_setpoint(self, charger_entry_id: str) -> int | float:
        """The charger's minimum current in whole amps, never below the floor below which a write is a pause; a DC
        charger's floor (`_charger_floor_a`) as it is, not a whole ampere."""
        minimum = self._min_current_a(charger_entry_id)
        floor = self._charger_floor_a(charger_entry_id)
        if floor < DEFAULT_MIN_CURRENT_A:
            return floor if minimum <= floor + 1e-9 else math.ceil(minimum - 1e-9)
        return max(math.ceil(minimum - 1e-9), int(DEFAULT_MIN_CURRENT_A))

    def _draws_above_minimum(self, charger_entry_id: str, charger_controller: Any) -> bool:
        """Whether this charger is in a charge at a current above its minimum: what the site last gave it, or where
        the site gave it nothing it knows of (a charge that just started), its own fresh reading, or, with none,
        taken as above (a charge at an unknown current). Never a charger that is off or paused: nothing is
        started."""
        if not (charger_controller.charging or charger_controller.start_pending):
            return False
        if charger_controller.paused_by_balancing or charger_controller.stop_settling:
            return False
        minimum = self._minimum_setpoint(charger_entry_id)
        written = self._damper_for(charger_entry_id).last_written_a
        if written is not None:
            return written > minimum
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        delivered = self._read_charger_measured_current(wiring)
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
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
        if not readings:
            return True
        return max(readings) > minimum + MEASUREMENT_LOST_ABOVE_MINIMUM_A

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

    async def _async_write_regulated(
        self,
        charger_entry_id: str,
        charger_controller: ChargingController,
        decision: RegulatorDecision,
        damper: RegulatorDamper,
        damping: DampingDecision,
        setpoint: float,
        previous_setpoint: float | None,
        yield_verdict: YieldVerdict | None,
        *,
        site_read_at: float | None = None,
    ) -> RegulatedWrite:
        """The write of one charger's regulated current and what it means for its damper and the log; returns what
        the charger's write path said."""
        # The charger's own write path owns the OCPP read-modify-write and stays best-effort; any
        # other adapter may refuse by policy, and then the fuse decides (stop or hold).
        write = await charger_controller.async_apply_regulated_current(
            setpoint,
            # The import target's urgent lowering is no fuse matter: a write the charger refuses is retried, never a stop.
            must_lower=(
                is_import_overload(decision)
                or damping.reason == "protection"
                or (damping.reason == "urgent" and not self._target_lowering(decision, previous_setpoint))
            ),
        )
        if not write.written:
            if write.outcome == REGULATED_STOPPED and decision.reason == REASON_IMPORT_TARGET_PAUSED:
                # The import target's pause went out: it holds to the hour's end from here, whatever the charger's
                # status says a moment later (`_latch_target_pauses` for one taken without this write's word).
                self._latch_target_pause(charger_entry_id)
            if write.outcome == REGULATED_STOPPED:
                # Paused (or stopped for safety): the charger is at nothing now. Remembered so the next pass
                # does not pause the stopped charger again, and the resume (`_async_maybe_resume_paused_charge`)
                # is not held back by the current it had before the pause. When: a reading the charger sent before
                # the pause shows the current before it, not a charger above the nothing written
                # (`charger_above_written`), which paused the stopped charger again on every pass until that reading
                # was too old to use (the night of 2026-11-01). Only when a stop went out, or at the first pause on
                # record: a pass that finds the stop still on its way sends nothing, and moving the time would keep
                # sliding the window in which a reading counts as the charge before the pause
                # (`_stopped_charger_reading`), so a charger that ignores the stop would never be seen drawing.
                if write.stop_sent or damper.last_written_a != 0.0:
                    self._written_at[charger_entry_id] = dt_util.utcnow().timestamp()
                damper.record_write(0.0)
            elif write.outcome == REGULATED_FLOORED:
                # The stop did not pause the charge: the charger holds it at the 6 A floor (a Peblar out of
                # pauses), and that is what is counted until a later pass pauses it.
                damper.record_write(float(DEFAULT_MIN_CURRENT_A))
            elif damper.last_written_a == damping.current_a:
                # Nothing went out: the damper must not believe it did, or the next deadband and the
                # restore would be measured against a value the charger never had. (Unless another path's
                # write was told meanwhile: that one is on the charger.)
                damper.forget_write(previous_setpoint)
            self._log_active_control_outcome(
                charger_entry_id,
                decision,
                outcome="held",
                detail=f"adapter_{write.code}" if write.outcome == "held" else write.code,
                yield_verdict=yield_verdict,
            )
            return write
        if damper.last_written_a != damping.current_a:
            # Another path's write was told to the site while this one was on its way (`note_charger_write`):
            # this write landed last, so it is what the charger carries.
            damper.record_write(float(setpoint))
        if previous_setpoint is None or setpoint > previous_setpoint:
            # A raise: the sun's own writes to other chargers are not given this room meanwhile.
            self._reserve_write(self._regulator_write_reservations, charger_entry_id, float(setpoint))
        writes = self._regulated_writes.setdefault(charger_entry_id, deque(maxlen=_WRITES_KEPT))
        written_at = dt_util.utcnow()
        self._written_at[charger_entry_id] = written_at.timestamp()
        writes.append((written_at, float(setpoint), previous_setpoint))
        if previous_setpoint is not None and setpoint > previous_setpoint:
            self._begin_raise_credit(charger_entry_id, written_at.timestamp(), float(setpoint))
        self._step_guard_for(charger_entry_id).note_write(
            now=written_at.timestamp(),
            previous_a=previous_setpoint,
            written_a=float(setpoint),
            site_read_at=site_read_at,
        )
        self._log_active_control_outcome(
            charger_entry_id,
            decision,
            outcome="wrote",
            detail=damping.reason,
            setpoint=setpoint,
            previous_setpoint=(
                None if previous_setpoint is None else round(previous_setpoint)
            ),
            yield_verdict=yield_verdict,
        )
        return write

    # -- a home battery charging from the grid as the car starts

    def _fresh_battery_w(self) -> float | None:
        """The home battery's power (W, positive while it charges) on a fresh, usable reading, else `None`."""
        battery = self.battery_aggregate_power()
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        if (
            battery is None
            or battery.value is None
            or battery.problem is not None
            or battery.age_s is None
            or battery.age_s > max_age_s
        ):
            return None
        return float(battery.value)

    def _sample_battery(self) -> None:
        """Keep the battery's power of the last `BATTERY_RISE_WINDOW_S`, for `_battery_takes_the_fuse`."""
        now = self._yield_now()
        samples = self._battery_samples
        while samples and now - samples[0][0] > BATTERY_RISE_WINDOW_S:
            samples.popleft()
        watts = self._fresh_battery_w()
        if watts is not None:
            samples.append((now, watts))

    def _battery_takes_the_fuse(self) -> bool:
        """Whether the home battery charges from the grid, or its power is rising toward a charge, so a car that
        starts now meets a fuse the battery is filling: `car_first` with yield stepping on (the battery is one that
        gives way to the car, `_battery_rules_apply`), and on a fresh reading the battery charges at least
        `LIMIT_BATTERY_CHARGING_W`, or rose by that much within `BATTERY_RISE_WINDOW_S` and now takes power. A start
        then goes in at the car's minimum (`start_allowance_a`), and so does the regulator's first word on a charge
        it knows no current of (`_async_apply_to_charger`); yield stepping raises it on what the battery gives up.
        An unread battery, or none configured, changes nothing."""
        if not self._battery_rules_apply():
            return False
        watts = self._fresh_battery_w()
        if watts is None:
            return False
        if watts >= LIMIT_BATTERY_CHARGING_W:
            return True
        lowest = min((sample for _, sample in self._battery_samples), default=watts)
        return watts > 0.0 and watts - lowest >= LIMIT_BATTERY_CHARGING_W

    def _car_draws(self, charger_entry_id: str, decision: RegulatorDecision) -> bool:
        """Whether the charger's own reading shows the car drawing on a phase of `decision`'s."""
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        delivered = self._read_charger_measured_current(wiring)
        return delivered is not None and any(
            (delivered.get(phase).value or 0.0) >= PROBE_IDLE_BELOW_A for phase in decision.basis
        )

    def _charger_floor_a(self, charger_entry_id: str) -> float:
        """The charger's own floor (`ChargingController.min_current_a`) where it is below the 6 A of an AC charger (a
        DC charger given a power, `execution/chargers/sigenergy.py`), else 6 A. Never above 6 A: a charger's floor
        only ever lowers what the site reckons as a charger's minimum.

        While the charger charges this is its running floor (`ChargingController.running_min_current_a`): for a DC
        charger whose running minimum is recorded (`sigenergy.EVDC_RUN_MIN_CONFIRMED`) the lower power it holds once
        charging, so load balancing lowers a running charge to it before it pauses, and the sun before it stops. A
        charger that does not charge reckons with its start floor, so a resume or a start still needs that."""
        charger = controller_for(self.hass, charger_entry_id)
        floor = None
        if charger is not None:
            floor = getattr(charger, "running_min_current_a", None)
            if not isinstance(floor, (int, float)) or isinstance(floor, bool):
                floor = getattr(charger, "min_current_a", None)
        if isinstance(floor, (int, float)) and not isinstance(floor, bool) and 0.0 < floor < DEFAULT_MIN_CURRENT_A:
            return float(floor)
        return DEFAULT_MIN_CURRENT_A

    def charger_min_current_a(self, charger_entry_id: str) -> float:
        """The charger's minimum current: the wiring's, else its own floor (`_charger_floor_a`: 6 A, a DC charger's
        lowest power as a current per phase, or while it charges its running minimum where that is recorded). Below it
        the regulator pauses, the sun stops and the import target's hold pauses rather than lowers."""
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        configured = wiring.get("min_current_a")
        if configured is None:
            return self._charger_floor_a(charger_entry_id)
        return float(configured)

    def _min_current_a(self, charger_entry_id: str) -> float:
        return self.charger_min_current_a(charger_entry_id)

    # -- a grid-charging battery that holds the grid at the fuse (`site/battery_probe.py`)

    def _battery_rules_apply(self) -> bool:
        """The band and the probe only exist under `car_first` with yield stepping on: with
        `battery_first` the battery has the sun and the car yields to it, as ever."""
        return bool(
            self.config.get(CONF_YIELD_STEPPING_ENABLED, DEFAULT_YIELD_STEPPING_ENABLED)
        ) and (
            solar_priority(self.config) == SOLAR_PRIORITY_CAR_FIRST
        )

    def _held_band_voltages_v(self, fresh: SiteCapacityResult) -> dict[PhaseName, float | None]:
        """Each phase's voltage the held band may widen on (`battery_probe.held_band_extra_a`): only one the site
        measures itself (derived mode, the phase's own voltage entity, never the nominal voltage that stands in for a
        missing one), on a phase whose current, derived with it, is read as it must be for headroom (fresh, or
        confirmed unchanged at a known age). `None` everywhere else, which leaves the band as it was."""
        voltages: dict[PhaseName, float | None] = {phase: None for phase in PHASES}
        if fresh.measurement_mode != MEASUREMENT_MODE_DERIVED:
            return voltages
        entities: dict[str, dict[str, str]] = self.config.get(CONF_DERIVED_ENTITIES) or {}
        for phase in PHASES:
            liveness = fresh.phase_liveness.get(phase)
            if not (entities.get(phase) or {}).get("voltage") or not (
                liveness == "fresh"
                or (liveness == "confirmed_unchanged" and fresh.phase_age_s.get(phase) is not None)
            ):
                continue
            voltages[phase] = fresh.phase_voltage_v.get(phase)
        return voltages

    def _held_bands_a(self, fresh: SiteCapacityResult) -> dict[PhaseName, float]:
        """The held band per phase on this reading (`battery_probe.held_band_a`): the limit is what is measured plus
        the uncredited margin (fuse less safety margin), the voltage `_held_band_voltages_v`'s."""
        voltages = self._held_band_voltages_v(fresh)
        bands: dict[PhaseName, float] = {}
        for phase in PHASES:
            measured = fresh.measured_phase_current_a.get(phase)
            margin = fresh.measured_margin_a.get(phase)
            bands[phase] = held_band_a(
                None if measured is None or margin is None else measured + margin, voltages[phase]
            )
        return bands

    def _battery_covers_car(
        self,
        fresh: SiteCapacityResult,
        phases: tuple[PhaseName, ...],
        min_current_a: float,
    ) -> bool:
        """Whether the battery is charging, on a fresh reading, at least as hard as the car draws at
        its minimum current over `phases`."""
        battery = self.battery_aggregate_power()
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        if (
            battery is None
            or battery.value is None
            or battery.problem is not None
            or battery.age_s is None
            or battery.age_s > max_age_s
        ):
            return False
        needed_w = car_minimum_power_w(
            min_current_a, [fresh.phase_voltage_v.get(phase) for phase in phases]
        )
        return needed_w is not None and battery.value >= needed_w

    def _battery_holds_grid_at_limit(
        self,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        charger_controller: Any,
        charger_entry_id: str,
        previous_setpoint: float | None,
    ) -> bool:
        """Whether this reduction is only the battery holding the grid at the limit: `car_first`
        with yield stepping, the decision lowers the car below what it asked for and below what it
        has, the battery charges at least as hard as the car's minimum draws and every phase reads
        within the band above the limit. Anything else (a phase above the band, a measurement
        missing, a request the person lowered) is `False`, and the reduction goes ahead as ever.
        """
        proposed = decision.proposed_current_a
        requested = next((basis.requested_current_a for basis in decision.basis.values()), None)
        if (
            not self._battery_rules_apply()
            or proposed is None
            or requested is None
            or previous_setpoint is None
            or proposed >= previous_setpoint - 1e-9
            or proposed >= requested - 1e-9
            or fresh.state != "observing"
        ):
            return False
        min_current_a = self._min_current_a(charger_entry_id)
        phases = tuple(decision.basis.keys())
        if not phases or not within_held_band(fresh.measured_margin_a, phases, self._held_bands_a(fresh)):
            return False
        return self._battery_covers_car(fresh, phases, min_current_a)

    def _lowering_held_by_battery(
        self,
        charger_entry_id: str,
        charger_controller: Any,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        previous_setpoint: float | None,
        target_a: float,
    ) -> bool:
        """Whether a lowering (an import overload's included) is only a grid-charging battery holding the grid at the
        limit, so the running car keeps its current: the band (`_battery_holds_grid_at_limit`) for an overload and for
        a grid read at the unverified ceiling. `car_first` with yield stepping,
        the car charging at its minimum or above, every phase within its band above the limit, and the battery
        charging, on a fresh reading, at least as hard as the cut would free (all of the car's minimum for a pause):
        it can take back what the car would give up, so lowering the car only fills the battery (the night of
        2026-11-01: 16 A to a pause in three and a half minutes, the battery growing to 12.5 kW). Nothing is verified
        by it: the ceiling of every step stays the fuse until a step or a probe of a paused charge sees the battery
        give way, and anything above the band is lowered at once, as ever."""
        if not self._battery_rules_apply():
            return False
        min_current_a = self._min_current_a(charger_entry_id)
        phases = tuple(decision.basis.keys())
        requested = next((basis.requested_current_a for basis in decision.basis.values()), None)
        if (
            not phases
            or previous_setpoint is None
            or previous_setpoint < min_current_a - 1e-9
            or target_a >= previous_setpoint
            # A request lowered below what the car has (a person's, the plan's) is followed, never held.
            or requested is None
            or requested < previous_setpoint - 1e-9
            or fresh.state != "observing"
            or charger_controller.charging is not True
            or not within_held_band(fresh.measured_margin_a, phases, self._held_bands_a(fresh))
        ):
            return False
        # What the battery must be able to give up, on a fresh reading: the cut, all of the car's minimum for a pause.
        cut_a = previous_setpoint - (target_a if target_a >= min_current_a else 0.0)
        battery_w = self._fresh_battery_w()
        needed_w = car_minimum_power_w(cut_a, [fresh.phase_voltage_v.get(phase) for phase in phases])
        return battery_w is not None and needed_w is not None and battery_w >= needed_w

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
        Never a plan's charge the car ended by itself (`car_ended_holds_charge`): no window starts that car
        again either, until its level is read or the wait ends otherwise.
        """
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(
            charger_entry_id
        ) or {}
        min_current_a = self._min_current_a(charger_entry_id)
        phases = tuple(decision.basis.keys())
        if not phases and decision.reason in DIRECTION_UNKNOWN_REASONS:
            # Nothing was decided on a phase whose direction is not known: the phases the charger draws on.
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
        if delivered is None or any(
            delivered.get(phase).value is None or delivered.get(phase).value >= PROBE_IDLE_BELOW_A
            for phase in phases
        ):
            return False
        margins = [fresh.measured_margin_a.get(phase) for phase in phases]
        if any(margin is None for margin in margins) or min(margins) < min_current_a + 1.0:
            self._resume_ready_since.pop(charger_entry_id, None)
            return False
        since = self._resume_ready_since.setdefault(charger_entry_id, now)
        dwell_s = REGULATOR_DWELL_S
        if now - since < dwell_s:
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

    @property
    def active_control_enabled(self) -> bool:
        """The person's opt-in as this running controller holds it -- the value every gate reads."""
        return bool(self.config.get(CONF_ACTIVE_CONTROL_ENABLED, False))

    def _reset_active_control_state(self) -> None:
        """Forget damping, yield-stepping state, its diagnostics and log memory; the observation
        side keeps running.
        """
        self._dampers.clear()
        self._step_guards.clear()
        self._yield_steppers.clear()
        self._battery_probes.clear()
        self._resume_ready_since.clear()
        self._resume_times.clear()
        self._resume_backoff_until.clear()
        self._start_credits.clear()
        self._credited_a.clear()
        self._raise_credits.clear()
        self._raise_credited_a.clear()
        self._cancel_probe_timer()
        self._yield_stepping_last.clear()
        self._logged_yield_stepping.clear()
        self._logged_apply_outcomes.clear()

    async def async_enable_active_control(self) -> str:
        """Turn active control on in place; returns `ENABLE_ENABLED`, `ENABLE_ALREADY` or
        `ENABLE_UNAVAILABLE`. Never writes to a charger.

        Requires the capability snapshot to report `active_available`. Starts from clean damping and
        yield state and an empty direction history, and recomputes without scheduling an apply pass;
        the first pass runs on the next ordinary trigger. Callers hold `transition_lock`.
        """
        if self._closed:
            raise SiteControllerClosed
        if self.active_control_enabled:
            return ENABLE_ALREADY
        if not ACTIVE_CONTROL_READY or not self.capability_snapshot.load_balancing.active_available:
            return ENABLE_UNAVAILABLE
        self._reset_active_control_state()
        for history in self._direction_history.values():
            history.clear()
        self.config[CONF_ACTIVE_CONTROL_ENABLED] = True
        self._recompute(schedule_apply=False)
        return ENABLE_ENABLED

    async def async_disable_active_control(self) -> RestoreReport:
        """Turn active control off in place and restore any current balancing lowered.

        Order: (1) flip the opt-in off so every gate refuses immediately; (2) cancel and await any
        in-flight apply pass (a write already dispatched is not assumed to have failed or succeeded;
        the restore reads the charger); (3) capture per-charger evidence of what was written, then
        drop damping and yield state; (4) restore each member charger through
        `ChargingController.async_restore_current`, one after another; (5) give back or forget a charge it held
        back (`async_release_held_charges`), which no regulator resumes any more; (6) notify listeners.

        A charger that cannot be restored is reported `failed` with a stable code; the opt-in stays
        off regardless. Callers hold `transition_lock`.
        """
        if self._closed:
            raise SiteControllerClosed
        was_enabled = self.active_control_enabled
        self.config[CONF_ACTIVE_CONTROL_ENABLED] = False
        # Every pass and every charger's operation in flight is cancelled and waited for (briefly), so no
        # write of theirs lands after the restore below.
        await self._async_retire_operations()
        evidence = {
            charger_entry_id: damper.last_written_a is not None
            for charger_entry_id, damper in self._dampers.items()
        }
        self._reset_active_control_state()
        if not was_enabled:
            # Already off: nothing could have been lowered.
            return RestoreReport(RESTORE_NOT_NEEDED, ())
        conflicted = {conflict.charger_entry_id for conflict in self.membership_conflicts}
        reports: list[ChargerRestoreReport] = []
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            lowered = evidence.get(charger_entry_id, False)
            charger_controller = controller_for(self.hass, charger_entry_id)
            if charger_controller is None:
                restore = CurrentRestore(
                    RESTORE_FAILED if lowered else RESTORE_NOT_NEEDED,
                    RESTORE_CHARGER_NOT_LOADED if lowered else None,
                    None,
                    None,
                )
            elif not self._is_commandable_charger(charger_controller):
                # Never written by the apply path, so nothing here to give back.
                restore = CurrentRestore(RESTORE_NOT_NEEDED, None, None, None)
            elif charger_entry_id in conflicted:
                # Ownership in doubt: never written to from here, restore included.
                restore = CurrentRestore(
                    RESTORE_FAILED if lowered else RESTORE_NOT_NEEDED,
                    RESTORE_MEMBERSHIP_CONFLICT if lowered else None,
                    None,
                    None,
                )
            else:
                restore = await charger_controller.async_restore_current(
                    lowered_by_balancing=lowered
                )
            reports.append(ChargerRestoreReport(charger_entry_id, restore))
            if restore.outcome != RESTORE_NOT_NEEDED:
                _LOGGER.info(
                    "SpotNav site %s active control turned off: charger %s restore %s "
                    "(from %s A to %s A, code %s)",
                    self.entry_id,
                    charger_entry_id,
                    restore.outcome,
                    restore.from_a,
                    restore.to_a,
                    restore.code,
                )
        # Load balancing governs these chargers no more, and nothing else would resume a charge it holds back.
        await async_release_held_charges(
            self.hass,
            [
                charger_entry_id
                for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []
                if charger_entry_id not in conflicted
            ],
        )
        outcomes = {report.restore.outcome for report in reports}
        if RESTORE_FAILED in outcomes:
            outcome = RESTORE_FAILED
        elif RESTORE_RESTORED in outcomes:
            outcome = RESTORE_RESTORED
        else:
            outcome = RESTORE_NOT_NEEDED
        self._notify()
        return RestoreReport(outcome, tuple(reports))

    def _step_guard_for(self, charger_entry_id: str) -> StepGuard:
        """This charger's `StepGuard`, created on first use."""
        guard = self._step_guards.get(charger_entry_id)
        if guard is None:
            guard = self._step_guards[charger_entry_id] = StepGuard()
        return guard

    @staticmethod
    def _site_read_at(fresh: SiteCapacityResult) -> float | None:
        """When the newest of the site's phase readings was taken (epoch seconds), or `None`."""
        ages = [age for age in fresh.phase_signed_active_power_age_s.values() if age is not None]
        if not ages:
            return None
        return dt_util.utcnow().timestamp() - min(ages)

    def _phase_read_at(self, fresh: SiteCapacityResult, phase: PhaseName | None) -> float | None:
        """When this phase's own reading was taken (epoch seconds): the `last_reported` of the entity it is read from
        (`_active_power_last_reported`: a direct site's current entity, a derived site's power entity), the one time
        every pass agrees on, so one reading is known again as the same one (`StepGuard.cut_on_reading`); else
        reckoned back from its age, its signed power's where the site has one, else its measured current's (a direct
        site whose currents carry no sign has no signed power); `None` unknown. Without a phase, the site's newest
        reading (`_site_read_at`)."""
        if phase is None:
            return self._site_read_at(fresh)
        reported = self._active_power_last_reported(phase)
        if reported is not None:
            return reported.timestamp()
        age = fresh.phase_signed_active_power_age_s.get(phase)
        if age is None:
            age = fresh.phase_age_s.get(phase)
        if age is None:
            return None
        return dt_util.utcnow().timestamp() - age

    def _phases_read_at(self, fresh: SiteCapacityResult) -> dict[PhaseName, float | None]:
        """When each phase's own reading was taken (`_phase_read_at`), epoch seconds."""
        return {phase: self._phase_read_at(fresh, phase) for phase in PHASES}

    @staticmethod
    def _charger_read_at(decision: RegulatorDecision) -> float | None:
        """When the oldest of the charger's own phase readings the decision used was taken, or `None`."""
        ages = [basis.measured_current_age_s for basis in decision.basis.values()]
        if not ages or any(age is None for age in ages):
            return None
        return dt_util.utcnow().timestamp() - max(ages)

    def _damper_for(self, charger_entry_id: str) -> RegulatorDamper:
        """This charger's damping state, created on first use with the fixed deadband and dwell.
        Per charger because the rule depends on that charger's own history.
        """
        damper = self._dampers.get(charger_entry_id)
        if damper is None:
            damper = RegulatorDamper(deadband_a=REGULATOR_DEADBAND_A, dwell_s=REGULATOR_DWELL_S)
            self._dampers[charger_entry_id] = damper
        return damper

    def _yield_stepper_for(self, charger_entry_id: str) -> YieldStepper:
        """This charger's `YieldStepper`, created on first use. `ceiling_a` is the fixed multiple of the
        main fuse (`yield_ceiling_a`), `min_current_a` from the charger's wiring (as for the regulator).
        """
        stepper = self._yield_steppers.get(charger_entry_id)
        if stepper is None:
            main_fuse_a = self.config.get(CONF_MAIN_FUSE_A)
            stepper = YieldStepper(
                YieldConfig(
                    ceiling_a=yield_ceiling_a(float(main_fuse_a)) if main_fuse_a is not None else 0.0,
                    # Above the fuse only on a battery whose yield is verified on this site.
                    unverified_ceiling_a=float(main_fuse_a) if main_fuse_a is not None else 0.0,
                    min_current_a=self._min_current_a(charger_entry_id),
                    real_excess_a=REGULATOR_DEADBAND_A,
                )
            )
            self._yield_steppers[charger_entry_id] = stepper
        return stepper

    def _consult_yield_stepper(
        self,
        *,
        charger_entry_id: str,
        decision: RegulatorDecision,
        fresh: SiteCapacityResult,
        assigned_a: float | None,
    ) -> YieldVerdict:
        """Feed this charger's `YieldStepper` one fresh observation and return its verdict.

        Callers have already confirmed the gates. `phases` is `decision.basis`'s keys (non-empty,
        since `applyability_failure` refuses an empty basis). `site_current_a` comes from the fresh
        calculation; `delivered_current_a` is re-read live from the charger's measured-current
        source and is `None` per phase when none is configured, so the stepper passes through.
        """
        stepper = self._yield_stepper_for(charger_entry_id)
        phases = tuple(decision.basis.keys())
        wiring: dict[str, Any] = (self.config.get(CONF_PHASE_WIRING) or {}).get(
            charger_entry_id
        ) or {}
        delivered = self._read_charger_measured_current(wiring)
        if delivered is None:
            delivered_current_a: dict[PhaseName, float | None] = {
                phase: None for phase in phases
            }
        else:
            delivered_current_a = {
                phase: delivered.get(phase).value for phase in phases
            }
        site_current_a = {phase: fresh.measured_phase_current_a.get(phase) for phase in phases}
        # Every basis entry carries the same `requested_current_a`, so any one is this charger's.
        requested_a = next(iter(decision.basis.values())).requested_current_a
        battery = self.battery_aggregate_power()
        battery_power_w = (
            battery.value if battery is not None and battery.problem is None else None
        )
        # The limit per phase: what is measured plus the uncredited margin (fuse less safety margin), and no more than
        # the import target leaves the car (`_target_ceiling_a`): the site as it is, with the car at that ceiling.
        target_a = self._target_ceiling_a(charger_entry_id)
        if target_a is not None:
            requested_a = min(requested_a, max(target_a, float(decision.proposed_current_a or 0.0)))
        limit_a: dict[PhaseName, float | None] = {}
        for phase in phases:
            measured = fresh.measured_phase_current_a.get(phase)
            margin = fresh.measured_margin_a.get(phase)
            limit_a[phase] = None if measured is None or margin is None else measured + margin
            car_a = delivered_current_a.get(phase)
            if target_a is not None and limit_a[phase] is not None and measured is not None and car_a is not None:
                limit_a[phase] = min(cast(float, limit_a[phase]), measured - car_a + target_a)
        observation = YieldObservation(
            now=self._yield_now(),
            site_current_a=site_current_a,
            delivered_current_a=delivered_current_a,
            phases=phases,
            battery_charge_a=self._battery_charge_a(fresh, phases),
            battery_power_w=battery_power_w,
            battery_fresh=self._fresh_battery_w() is not None,
            limit_a=limit_a,
            voltage_v=self._held_band_voltages_v(fresh),
            credit_allowed=(
                solar_priority(self.config) == SOLAR_PRIORITY_CAR_FIRST
            ),
        )
        return stepper.observe(decision.proposed_current_a, requested_a, assigned_a, observation)

    def _restores_target_lowering(
        self, charger_entry_id: str, proposed: float | None, previous_setpoint: float | None
    ) -> bool:
        """Whether a raise only gives back what the target itself lowered this charger by this hour: no higher than the
        most it held it to this hour (`_target_last_cap`)."""
        budget = self._target_budget
        held = self._target_last_cap.get(charger_entry_id)
        return (
            budget is not None
            and held is not None
            and held[0] == budget.hour_start
            and proposed is not None
            and previous_setpoint is not None
            and previous_setpoint < proposed <= held[1]
        )

    @staticmethod
    def _target_lowering(decision: RegulatorDecision, previous_setpoint: float | None) -> bool:
        """Whether `decision` is the import target lowering the charger below what was last written to it: a decision
        the target made that gives the charger more than it has (the fuse would give it more still) is a raise."""
        proposed = decision.proposed_current_a
        return (
            decision.reason in IMPORT_TARGET_REASONS
            and proposed is not None
            and previous_setpoint is not None
            and proposed < previous_setpoint
        )

    def _yield_verdict_under_target(
        self,
        charger_entry_id: str,
        decision: RegulatorDecision,
        verdict: YieldVerdict,
        previous_setpoint: float | None,
    ) -> YieldVerdict | None:
        """Yield stepping's verdict as the import target allows it (`None`: the raw proposal goes as it is).

        A lowering the target made (`_target_lowering`) is the target's: no hold of the stepper's keeps it back, and
        only a write of the stepper's that is lower still is taken. Otherwise a verdict is touched only where it writes
        more than the raw proposal: such a step never goes above what the target leaves the charger
        (`_target_ceiling_a`), taken at it, or not at all where that is no step up. A verdict that writes less than the
        proposal (a revert, a step back) is always kept. The fuse is untouched either way: each only gives the charger
        less than the stepper would."""
        proposed = decision.proposed_current_a
        if self._target_lowering(decision, previous_setpoint):
            if (
                verdict.action == "write"
                and verdict.current_a is not None
                and proposed is not None
                and verdict.current_a < proposed
            ):
                return verdict
            return None
        if verdict.action != "write" or verdict.current_a is None or proposed is None or verdict.current_a <= proposed:
            return verdict
        ceiling = self._target_ceiling_a(charger_entry_id)
        if ceiling is None or verdict.current_a <= ceiling:
            return verdict
        stepped = float(math.floor(ceiling))
        if stepped <= proposed or stepped < self._min_current_a(charger_entry_id):
            return None
        return replace(verdict, current_a=stepped, reaches_request=False)

    @staticmethod
    def _battery_charge_a(
        fresh: SiteCapacityResult, phases: tuple[PhaseName, ...]
    ) -> float | None:
        """The battery's charge current per phase, the smallest across the charger's phases: the
        diagnostic estimate's headroom gain over the measured margin (`site/site_capacity.py`),
        `None` when the battery is not charging or no phase has a usable estimate.
        """
        gains: list[float] = []
        for phase in phases:
            estimate = fresh.estimated_headroom_if_battery_yields_a.get(phase)
            margin = fresh.measured_margin_a.get(phase)
            if estimate is None or margin is None:
                return None
            gains.append(max(0.0, estimate - margin))
        return min(gains) if gains else None

    def _record_yield_stepping_verdict(
        self, charger_entry_id: str, verdict: YieldVerdict
    ) -> None:
        """Remember the latest verdict for the `yield_stepping` diagnostic attribute; never read
        back into a decision.
        """
        self._yield_stepping_last[charger_entry_id] = {
            "state": verdict.state,
            "y": verdict.y,
            "y_age_s": verdict.y_age_s,
            "reference_a": dict(verdict.reference_a),
            "action": verdict.action,
            "reason": verdict.reason,
            "battery_verified": verdict.battery_verified,
            "battery_credit_a": verdict.battery_credit_a,
        }

    def _log_yield_stepping_transition(
        self, charger_entry_id: str, verdict: YieldVerdict, fresh: SiteCapacityResult
    ) -> None:
        """Debug-log once per change (like `_log_active_control_outcome`). `YIELD_STEPPING` is a
        greppable token; the site current is included because `y` is defined from it.
        """
        signature: tuple[Any, ...] = (verdict.action, verdict.reason, verdict.state)
        if self._logged_yield_stepping.get(charger_entry_id) == signature:
            return
        self._logged_yield_stepping[charger_entry_id] = signature
        _LOGGER.debug(
            "YIELD_STEPPING site %s charger %s action=%s reason=%s state=%s y=%s "
            "site_current_a=%s",
            self.entry_id,
            charger_entry_id,
            verdict.action,
            verdict.reason,
            verdict.state,
            verdict.y,
            dict(fresh.measured_phase_current_a),
        )

    @property
    def yield_stepping_snapshot(self) -> dict[str, dict[str, Any]]:
        """Per-charger yield-stepping diagnostics for the site sensor's `yield_stepping` attribute.

        Present for every associated charger even when the option is off. `enabled` is read live;
        the rest is the last verdict, or "unknown" defaults if none yet.
        """
        enabled = bool(self.config.get(CONF_YIELD_STEPPING_ENABLED, DEFAULT_YIELD_STEPPING_ENABLED))
        charger_entry_ids: list[str] = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        snapshot: dict[str, dict[str, Any]] = {}
        for charger_entry_id in charger_entry_ids:
            last = self._yield_stepping_last.get(charger_entry_id)
            snapshot[charger_entry_id] = {
                "enabled": enabled,
                "state": last["state"] if last else "unknown",
                "y": last["y"] if last else None,
                "y_age_s": last["y_age_s"] if last else None,
                "reference_a": last["reference_a"] if last else {},
                "action": last["action"] if last else None,
                "reason": last["reason"] if last else None,
                "battery_verified": bool(last["battery_verified"]) if last else False,
                "battery_credit_a": last["battery_credit_a"] if last else None,
            }
        return snapshot

    @property
    def solar_surplus_snapshot(self) -> dict[str, dict[str, Any]]:
        """Per-charger solar-surplus diagnostics for the site sensor's `solar_surplus` attribute,
        present for every associated charger.

        `enabled` is read live from the settings store (the strategy is per charger, not site
        config). The rest is `SolarExecutionCoordinator`'s last state, or "unknown" defaults.
        """
        store = domain_data(self.hass).auto_store
        charger_entry_ids: list[str] = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        snapshot: dict[str, dict[str, Any]] = {}
        for charger_entry_id in charger_entry_ids:
            settings = None if store is None else store.settings(charger_entry_id)
            enabled = settings is not None and settings.strategy == STRATEGY_SOLAR
            data = charger_data(self.hass, charger_entry_id)
            state = None if data is None or data.solar is None else data.solar.state
            snapshot[charger_entry_id] = {
                "enabled": enabled,
                "state": state.state if state else "unknown",
                "action": state.action if state else None,
                "reason": state.reason if state else None,
                "requested_a": state.requested_a if state else None,
                "available_w": state.available_w if state else None,
                "available_a": state.available_a if state else None,
                # The start minimum a solar charge starts at (`SolarConfig.start_a`).
                "start_a": state.start_a if state else None,
                "net_grid_w": state.net_grid_w if state else None,
                "car_w": state.car_w if state else None,
                "battery_w": state.battery_w if state else None,
                "export_w": state.export_w if state else None,
                "priority_effective": state.priority_effective if state else None,
                # What keeps solar from a full basis (`execution/solar_execution.py`'s `SolarBasis`).
                "basis_problem": state.basis.problem if state else None,
                "basis_entity": state.basis.problem_entity if state else None,
                "charger_current": state.basis.charger_current if state else None,
                "charger_current_entity": state.basis.charger_current_entity if state else None,
                "site_incomplete_phases": list(state.basis.site_incomplete_phases) if state else [],
                # When a car that stopped charging by itself is tried again (`car_stopped`).
                "retry_at": state.retry_at.isoformat() if state and state.retry_at else None,
                # Who writes the sun's current to the charger: `active_control`, `solar` (its own write, where
                # active control does not), or `none` (a charger whose current cannot be set).
                "solar_current_writer": state.solar_current_writer if state else None,
                # The car's own limit while its target is reached and the sun fills on up to it.
                "sun_fill_limit_percent": state.sun_fill_limit_percent if state else None,
            }
        return snapshot

    @property
    def hybrid_snapshot(self) -> dict[str, dict[str, Any]]:
        """Per-charger hybrid-mode diagnostics for the site sensor's `hybrid` attribute, present for
        every associated charger.

        `enabled` is read live from the settings store (the strategy is per charger). The rest is
        `hybrid_execution.HybridChargerState`, or "unknown" defaults when the charger is not on
        hybrid or its Auto preview has not calculated yet.
        """
        store = domain_data(self.hass).auto_store
        charger_entry_ids: list[str] = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        snapshot: dict[str, dict[str, Any]] = {}
        for charger_entry_id in charger_entry_ids:
            settings = None if store is None else store.settings(charger_entry_id)
            enabled = settings is not None and settings.strategy == STRATEGY_HYBRID
            data = charger_data(self.hass, charger_entry_id)
            state = None if data is None else data.hybrid_state
            snapshot[charger_entry_id] = {
                "enabled": enabled,
                "state": state.state if state else "unknown",
                "reason": state.reason if state else None,
                "grid_kwh": state.grid_kwh if state else None,
                "credit_kwh": state.credit_kwh if state else None,
                "forecast_credit_kwh": state.forecast_credit_kwh if state else None,
                "slack_kwh": state.slack_kwh if state else None,
                "plan_window_active": state.plan_window_active if state else False,
                "forecast_sources": list(state.forecast_sources) if state else [],
                "sun_start": None if state is None or state.sun_start is None else state.sun_start.isoformat(),
                "sun_end": None if state is None or state.sun_end is None else state.sun_end.isoformat(),
            }
        return snapshot

    def _most_restrictive_margin_by_charger(
        self, result: SiteCapacityResult
    ) -> dict[str, float | None]:
        """Each charger's tightest remaining margin in amps: the minimum across its own phases.

        `None` if its wiring is unknown or no phase has a usable margin, which the damper reads as
        hold.
        """
        margins: dict[str, float | None] = {}
        for request in self._build_requests():
            phases = request.phases_used() or ()
            usable = [
                value
                for value in (result.measured_margin_a.get(phase) for phase in phases)
                if value is not None
            ]
            margins[request.charger_entry_id] = min(usable) if usable else None
        return margins

    def _calculate(self) -> SiteCapacityResult:
        """The site's figures on the latest readings, calculated once per reading: a recompute, the apply pass it
        queues, a start's allowance and its reservation all read the same readings, so the result is reused while
        no reading changed (`_readings_key`) and for at most `CALCULATION_REUSE_S`, over which a reading's age would
        drift."""
        key = (self._readings_key(), self._single_phase_conflict(), self.site_phases)
        now = dt_util.utcnow()
        cached = self._calculation
        if (
            cached is not None
            and cached[0] == key
            and 0.0 <= (now - cached[1]).total_seconds() <= CALCULATION_REUSE_S
        ):
            return cached[2]
        # The site's own figures never rest on a credit (which is read from them). An "Automatic" charger not
        # followed to a phase is reckoned on the worst phase of the figures being calculated, not the last ones.
        result = calculate_site_capacity(
            self._build_config(), self._build_requests(credit=False, resolve=False)
        )
        self._calculation = (key, now, result)
        return result

    def measurement_entity_ids(self) -> list[str]:
        """Every entity the site's measurement, its chargers' measured currents and its battery's power are read
        from, by the configuration alone (whatever their states are now): the ones `measurement_result`,
        `charger_measured_current` and `battery_live_w` read. For the house's per-phase peaks read back from the
        recorder, which fetches their history."""
        entity_ids: set[str] = set()
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        if mode == MEASUREMENT_MODE_DIRECT:
            site_source = self._resolve_site_current_source()
            if site_source is not None:
                entity_ids.update(_source_entity_ids(site_source))
        elif mode == MEASUREMENT_MODE_DERIVED:
            for phase_entities in (self.config.get(CONF_DERIVED_ENTITIES) or {}).values():
                entity_ids.update((phase_entities or {}).values())
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            measured_source = source_from_dict(
                (phase_wiring.get(charger_entry_id) or {}).get(CONF_MEASURED_CURRENT_SOURCE)
            )
            if measured_source is not None:
                entity_ids.update(_source_entity_ids(measured_source))
        battery_source = source_from_dict(self.config.get(CONF_BATTERY_PER_PHASE_SOURCE))
        if battery_source is not None:
            entity_ids.update(_source_entity_ids(battery_source))
        entity_ids.update(self.battery_entity_ids())
        return sorted(entity_id for entity_id in entity_ids if isinstance(entity_id, str) and entity_id)

    def measurement_result(self) -> SiteCapacityResult:
        """The site's measurement alone on the states it reads, no charger asking for anything: what `result` says
        of each phase's current, its direction and whether the measurement is usable, calculated afresh and kept
        nowhere. For the house's per-phase peaks read back from the recorder (`site/phase_backfill.py`), which run
        this on the states of a past moment."""
        return calculate_site_capacity(self._build_config(), ())

    def _readings_key(self) -> tuple[Any, ...]:
        """What `_calculate` reads, by its readings' timestamps: each measurement entity's state with its
        `last_updated` and `last_reported`, each charger's requested current and priority, and the phases whose
        current sign is confirmed."""
        if self._reading_entities is None:
            self._reading_entities = tuple(self._tracked_entity_ids())
        states = []
        for entity_id in self._reading_entities:
            state = self.hass.states.get(entity_id)
            states.append(
                None
                if state is None
                else (state.state, state.last_updated, getattr(state, "last_reported", None), id(state))
            )
        charger_entry_ids = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        return (
            id(self.config),
            tuple(states),
            tuple(self._charger_requested_current(charger_entry_id) for charger_entry_id in charger_entry_ids),
            tuple(self.charger_priority(charger_entry_id) for charger_entry_id in charger_entry_ids),
            self._current_sign.confirmed,
        )

    def _build_config(self) -> SiteCalculationConfig:
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        main_fuse_a = self.config.get(CONF_MAIN_FUSE_A)
        direct = self._read_direct_entities() if mode == MEASUREMENT_MODE_DIRECT else None
        derived = self._read_derived_entities() if mode == MEASUREMENT_MODE_DERIVED else None
        direct_signed = self._read_direct_signed_entities() if mode == MEASUREMENT_MODE_DIRECT else None
        return SiteCalculationConfig(
            main_fuse_a=float(main_fuse_a) if main_fuse_a is not None else None,
            safety_margin_a=stored_safety_margin_a(self.config),
            measurement_mode=mode if mode in (MEASUREMENT_MODE_DIRECT, MEASUREMENT_MODE_DERIVED) else "unavailable",
            max_age_s=float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S)),
            direct=direct,
            derived=derived,
            battery=self._read_battery_estimate(),
            direct_signed=direct_signed,
            direct_sign_confirmed=self._current_sign.confirmed if direct_signed is not None else (),
            phases=self.site_phases,
            phase_conflict=self._single_phase_conflict(),
        )

    @property
    def site_phases(self) -> tuple[PhaseName, ...]:
        """The site's phases as the last recompute judged them (`_judge_site_phases`; judged now before the first),
        read the same everywhere in between and moving nothing on."""
        phases = self._site_phases
        if phases is None:
            phases = self._site_phases = self._judge_site_phases()
        return phases

    def _judge_site_phases(self) -> tuple[PhaseName, ...]:
        """The site's phases: L1 alone on a single-phase site (its meter measures L1 alone,
        `core.electric.site_phase_count`, or a derived site's L2 and L3 have no supply, `_dead_other_phases`), else
        all three."""
        if site_phase_count(self.config) == 1 or self._dead_other_phases():
            return phases_of(1)
        return PHASES

    def dead_phases_snapshot(self) -> dict[str, Any]:
        """For the diagnostics: whether a derived site's L2 and L3 are held as without supply (`_dead_other_phases`),
        since when, whether the site runs on L1 for it now, and whether L2 or L3 was seen live since the start."""
        return {
            "held": self._dead_phases_held,
            "since": None if self._dead_phases_held_at is None else self._dead_phases_held_at.isoformat(),
            "on_l1_now": self._dead_phases_held
            and site_phase_count(self.config) != 1
            and self.site_phases == phases_of(1),
            "other_phase_seen_live": self._other_phase_seen_live,
        }

    def _dead_other_phases(self) -> bool:
        """Whether a derived site's L2 and L3 are taken to have no supply while L1 has (an integration that makes all
        three phases' entities on a single-phase supply: hass-victron on a single-phase GX), so the site runs on L1.

        The readings now must say so (`_other_phases_now`), and must have said so without a break for
        `DEAD_PHASE_HOLD_S` (at least twice the site's maximum age) once since the start: a three-phase meter that
        reads 0 on L2 and L3 for a moment (a restart with L1 read first, a failed poll written as 0, a template's
        default) is still a three-phase site, whose phases are then missing and never left unwatched. After that
        the evidence counts at once whenever it is read again. It never counts once L2 or L3 was seen live since
        the start (its voltage read, or a charger drawing on more than one phase): a supply that had three phases
        has them still, whatever its meter reads now."""
        now_s = self._yield_now()
        evidence = self._other_phases_now()
        if evidence == "live" or self._charger_on_several_phases():
            self._other_phase_seen_live = True
        if self._other_phase_seen_live:
            if self._dead_phases_held:
                _LOGGER.warning(
                    "SpotNav site %s: L2 or L3 reads live again, so the site is watched on all three phases again",
                    self.entry_id,
                )
            self._dead_phases_since = None
            self._dead_phases_held = False
            self._dead_phases_held_at = None
            return False
        if evidence != "dead":
            if not self._dead_phases_held:
                self._dead_phases_since = None
            return False
        if self._dead_phases_held:
            return True
        if self._dead_phases_since is None:
            self._dead_phases_since = now_s
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        if now_s - self._dead_phases_since >= max(DEAD_PHASE_HOLD_S, 2.0 * max_age_s):
            self._dead_phases_held = True
            self._dead_phases_held_at = dt_util.utcnow()
            _LOGGER.warning(
                "SpotNav site %s is set up with three phases, but L2 and L3 read no voltage and draw nothing: the "
                "site is held as single-phase and watched on L1 alone until L2 or L3 reads live or Home Assistant "
                "restarts",
                self.entry_id,
            )
        return self._dead_phases_held

    def _single_phase_conflict(self) -> bool:
        """Whether the site is set up as single-phase (its meter measures L1 alone, `core.electric.site_phase_count`)
        while a charger of it is measured drawing on more than one phase: the house then has phases the site does
        not watch, and a fuse on L2 or L3 could be overloaded unseen. It stands once a charger has read so without a
        break for `PHASE_CONFLICT_HOLD_S`, and from then until the site's settings change (L2 and L3 added, or the
        charger's measured current corrected): the site's measurement is unusable meanwhile (`_build_config`), so
        every charger is held as for a lost meter and nothing else is allocated on the site."""
        config_id = self._phase_settings_key()
        if self._phase_conflict_config != config_id or site_phase_count(self.config) != 1:
            self._phase_conflict_config = config_id
            self._phase_conflict_since = None
            self._phase_conflict_charger = None
            if site_phase_count(self.config) != 1:
                return False
        if self._phase_conflict_charger is not None:
            return True
        charger_entry_id = self._charger_drawing_on_several_phases()
        if charger_entry_id is None:
            self._phase_conflict_since = None
            return False
        now_s = self._yield_now()
        if self._phase_conflict_since is None:
            self._phase_conflict_since = now_s
        if now_s - self._phase_conflict_since < PHASE_CONFLICT_HOLD_S:
            return False
        self._phase_conflict_charger = charger_entry_id
        _LOGGER.warning(
            "SpotNav site %s is set up as single-phase (L1 only), but charger %s draws on more than one phase: "
            "the site's chargers are held and nothing else is allocated until L2 and L3 are added in the site's "
            "settings",
            self.entry_id,
            charger_entry_id,
        )
        return True

    def _phase_settings_key(self) -> str:
        """The settings `_single_phase_conflict` is judged on, as one comparable value: the site's measurement (its
        mode and entities, which say how many phases it has) and its chargers' wiring and measured currents."""
        return json.dumps(
            [
                self.config.get(key)
                for key in (
                    CONF_MEASUREMENT_MODE,
                    CONF_SITE_CURRENT_SOURCE,
                    CONF_DIRECT_ENTITIES,
                    CONF_DERIVED_ENTITIES,
                    CONF_PHASE_WIRING,
                    CONF_CHARGER_ENTRY_IDS,
                )
            ],
            sort_keys=True,
            default=str,
        )

    def _sync_phase_conflict_issue(self) -> None:
        """The Repairs issue of `_single_phase_conflict`: raised once while it stands, gone when it no longer does."""
        from homeassistant.helpers import issue_registry as ir  # noqa: PLC0415 - kept beside its only use

        issue_id = f"{SINGLE_PHASE_SITE_CONFLICT_ISSUE}_{self.entry_id}"
        charger_entry_id = None if self._closed else self._phase_conflict_charger
        if charger_entry_id is None:
            if self._phase_conflict_issue_raised:
                self._phase_conflict_issue_raised = False
                with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
                    ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            return
        if self._phase_conflict_issue_raised:
            return
        site = self.hass.config_entries.async_get_entry(self.entry_id)
        charger = self.hass.config_entries.async_get_entry(charger_entry_id)
        self._phase_conflict_issue_raised = True
        with contextlib.suppress(Exception):  # the issue is words only: never in a decision's way
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key=SINGLE_PHASE_SITE_CONFLICT_ISSUE,
                translation_placeholders={
                    "site": self.entry_id if site is None else site.title,
                    "charger": charger_entry_id if charger is None else charger.title,
                },
            )

    def _charger_on_several_phases(self) -> bool:
        """Whether a charger of the site reads a current (above `LIVE_PHASE_A`, fresh) on more than one of its phases
        now: the supply then has more than one phase, whatever the site's meter reads."""
        return self._charger_drawing_on_several_phases() is not None

    def _charger_drawing_on_several_phases(self) -> str | None:
        """The first charger of the site that reads a current (above `LIVE_PHASE_A`, fresh) on more than one of its
        phases now, or `None`."""
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        phase_wiring: Mapping[str, Any] = self.config.get(CONF_PHASE_WIRING) or {}
        for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []:
            wiring = phase_wiring.get(charger_entry_id) or {}
            source = source_from_dict(wiring.get(CONF_MEASURED_CURRENT_SOURCE))
            if source is None or source.kind == "power":
                # A power is spread over three phases by reckoning: it says nothing of the phases drawn on.
                continue
            measured = self._read_charger_measured_current(wiring)
            if measured is None:
                continue
            drawing = 0
            for phase in PHASES:
                value = measured.get(phase)
                if value is None or value.value is None or value.problem is not None:
                    continue
                ages = [age for age in (value.age_s, value.report_age_s) if age is not None]
                if ages and min(ages) <= max_age_s and abs(value.value) > LIVE_PHASE_A:
                    drawing += 1
            if drawing > 1:
                return str(charger_entry_id)
        return None

    def _other_phases_now(self) -> Literal["dead", "live"] | None:
        """What a derived site's readings say of L2 and L3 now. `dead`: each one's own voltage reads below
        `DEAD_PHASE_BELOW_V` and its power (and current, where read) about nothing, fresh, and L1's voltage reads
        above it. `live`: the voltage of one of them reads at or above it, fresh. `None`: neither (a phase whose
        readings are missing or unknown is no evidence: on a three-phase meter that is a phase unread, which the
        site reports and never leaves unwatched)."""
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DERIVED:
            return None
        entities: Mapping[str, Any] = self.config.get(CONF_DERIVED_ENTITIES) or {}
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))

        def reading(entity_id: Any, kind: str = "voltage") -> float | None:
            state = self._state_or_none(entity_id) if isinstance(entity_id, str) and entity_id else None
            if state is None:
                return None
            unit = state.attributes.get("unit_of_measurement")
            if kind == "voltage":
                # 0 V is the evidence looked for, which the voltage's own check refuses as no reading.
                try:
                    value: float | None = float(state.state)
                except (TypeError, ValueError):
                    return None
                problem = None if str(unit or "").strip().lower() == "v" else "invalid"
            else:
                classify = classify_power if kind == "power" else classify_current
                value, problem = classify(state.state, unit)
            if value is None or problem is not None:
                return None
            age_s = (dt_util.utcnow() - state.last_updated).total_seconds()
            reported = getattr(state, "last_reported", None)
            if reported is not None:
                age_s = min(age_s, (dt_util.utcnow() - reported).total_seconds())
            return value if math.isfinite(value) and age_s <= max_age_s else None

        others = {phase: reading((entities.get(phase) or {}).get("voltage")) for phase in ("L2", "L3")}
        if any(volts is not None and abs(volts) >= DEAD_PHASE_BELOW_V for volts in others.values()):
            return "live"
        l1_volts = reading((entities.get("L1") or {}).get("voltage"))
        if l1_volts is None or l1_volts < DEAD_PHASE_BELOW_V:
            return None
        for phase in ("L2", "L3"):
            phase_entities = entities.get(phase) or {}
            if others[phase] is None:
                return None
            for key, idle in (("power", DEAD_PHASE_IDLE_W), ("current", DEAD_PHASE_IDLE_A)):
                if not phase_entities.get(key):
                    continue
                value = reading(phase_entities.get(key), key)
                if value is None or abs(value) > idle:
                    return None
        return "dead"

    def _read_battery_estimate(self) -> BatteryYieldEstimate | None:
        """Optional diagnostic home-battery input (`site/site_capacity.py`); `None` when neither a
        per-phase source nor an aggregate power entity is configured.
        """
        per_phase_source = source_from_dict(self.config.get(CONF_BATTERY_PER_PHASE_SOURCE))
        per_phase_current = None
        if per_phase_source is not None:
            values = read_phase_measurement(self.hass, per_phase_source, classify_current)
            per_phase_current = DirectPhaseMeasurement(l1=values["L1"], l2=values["L2"], l3=values["L3"])

        aggregate_power = self.battery_aggregate_power()

        # A per-phase current magnitude alone never implies charging; it needs a fresh signed
        # direction reading. The aggregate power entity serves as that signal when both are
        # configured.
        if per_phase_current is None and aggregate_power is None:
            return None
        return BatteryYieldEstimate(
            per_phase_charge_current_a=per_phase_current,
            direction_confirmation_power_w=aggregate_power,
            aggregate_charge_power_w=aggregate_power,
        )

    def _build_requests(self, *, credit: bool = True, resolve: bool = True) -> list[ChargerRequest]:
        """One request per charger; with `credit`, a charger just started is credited with the draw the latest
        result shows it took (`_credited_measurements`).

        An "Automatic" single-phase charger (no phase chosen) is on the phase its own measured current shows it
        drawing on (`_followed_phase`), else, with `resolve`, on the phase with the least headroom in the latest
        result (`resolve_worst_case_phases`)."""
        charger_entry_ids: list[str] = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        requests: list[ChargerRequest] = []
        for order, charger_entry_id in enumerate(charger_entry_ids):
            wiring = phase_wiring.get(charger_entry_id) or {}
            phases, phase = self.reckoned_phases(charger_entry_id)
            measured = self._read_charger_measured_current(wiring)
            basis: PhaseBasis = "chosen"
            requested = self._charger_requested_current(charger_entry_id)
            min_current_a = self._min_current_a(charger_entry_id)
            charger_controller = controller_for(self.hass, charger_entry_id)
            switch_only = self._is_switch_only_charger(charger_controller)
            if switch_only:
                # Reckoned at its whole switched current, never an unknown one: it draws all of it or nothing.
                switched = float(math.ceil(charger_controller.switched_current().amps - 1e-9))
                min_current_a = switched
                if requested is None or requested > 0:
                    requested = switched
                if measured is None:
                    measured = self._switched_measurement(charger_controller, phases, phase, switched)
            if phases == 1 and phase is None:
                phase = self._followed_phase(charger_entry_id, measured)
                basis = "measured" if phase is not None else "worst_case"
            request = ChargerRequest(
                charger_entry_id=charger_entry_id,
                requested_current_a=requested,
                phases=phases,
                phase=phase,
                min_current_a=min_current_a,
                measured_current_a=measured,
                priority=self.charger_priority(charger_entry_id),
                order=order,
                phase_basis=basis,
                switch_only=switch_only,
                write_margin_a=0.0 if switch_only else self._write_margin_a(charger_controller),
            )
            requests.append(request)
        latest: SiteCapacityResult | None = getattr(self, "result", None)
        if resolve and latest is not None:
            requests = resolve_worst_case_phases(requests, latest.measured_margin_a, self.site_phases)
        if not credit:
            return requests
        return self._with_credits(requests)

    def _with_credits(self, requests: list[ChargerRequest]) -> list[ChargerRequest]:
        """`requests` (built without the credit) with a charger just started, or just raised, credited
        (`_build_requests`)."""
        site_a = self.result.measured_phase_current_a
        credited = self._credited_measurements(requests, site_a)
        credited = {**credited, **self._raise_credited_measurements(requests, site_a, credited)}
        return [
            replace(request, measured_current_a=credited[request.charger_entry_id])
            if request.charger_entry_id in credited
            else request
            for request in requests
        ]

    def _followed_phase(
        self, charger_entry_id: str, measured: DirectPhaseMeasurement | None
    ) -> PhaseName | None:
        """The phase an "Automatic" single-phase charger is followed to (`site/auto_phase.py`), or `None` for the
        worst phase: its own measured current shows it drawing on that one phase alone, the site's reading of it
        bears that out, and it has held for the settle time."""
        tracker = self._auto_phases.setdefault(charger_entry_id, AutoPhaseTracker())
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        # The first calculation has no result yet to bear a draw out: the worst phase until there is one.
        result: SiteCapacityResult | None = getattr(self, "result", None)
        drawn = drawn_phase(measured, max_age_s, None if result is None else result.measured_phase_current_a)
        charger_controller = controller_for(self.hass, charger_entry_id)
        settling = getattr(charger_controller, "phase_switch_settling", False) is True
        return tracker.observe(drawn, self._yield_now(), settling=settling)

    def reckoned_phases(self, charger_entry_id: str) -> tuple[int, PhaseName | None]:
        """The phases a charger is reckoned on and its chosen phase: its wiring, except that a three-phase charger
        the sun forced to one phase (`ChargingController.switched_phases`) is a single-phase one with no phase
        chosen ("Automatic": the phase its measured current shows, else the worst), exactly as such a charger is
        reckoned. A must-lower never waits for, and never uses, a phase switch. On a single-phase site every charger is
        a single-phase one on L1, whatever its wiring says: it can use no more phases than the site has."""
        site_phases = self.site_phases
        if len(site_phases) == 1:
            return 1, site_phases[0]
        wiring = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        phases = wiring.get("phases", 3)
        phase = wiring.get("phase")
        if phases == 3:
            charger_controller = controller_for(self.hass, charger_entry_id)
            if getattr(charger_controller, "switched_phases", None) == 1:
                return 1, None
        return phases, phase

    def charger_phase_snapshot(self) -> dict[str, dict[str, Any]]:
        """Per charger, for the diagnostics: its phases, the phase a single-phase charger is reckoned on now and
        how that was decided (`chosen`, `measured` or `worst_case`; `None` while no phase can be reckoned)."""
        snapshot: dict[str, dict[str, Any]] = {}
        for request in self._build_requests(credit=False):
            single = request.phases == 1
            snapshot[request.charger_entry_id] = {
                "phases": request.phases,
                "phase": request.phase if single else None,
                "phase_basis": request.phase_basis if not single or request.phase is not None else None,
                "automatic": single and request.phase_basis != "chosen",
            }
        return snapshot

    def followed_phase(self, charger_entry_id: str) -> PhaseName | None:
        """The phase an "Automatic" single-phase charger was last followed to by its measured current, else
        `None` (a chosen phase, three phases, or reckoned on the worst phase)."""
        tracker = self._auto_phases.get(charger_entry_id)
        return None if tracker is None else tracker.current

    def charger_priority(self, charger_entry_id: str) -> str | int:
        """The charger's place in the site's order: its row in the site's priority list (0 the top,
        `site/priority.charger_rank`) once one is stored; until then its own `CONF_CHARGER_PRIORITY` as before,
        "normal" when none is stored or its entry is gone."""
        rank = charger_rank(self.config, charger_entry_id)
        if rank is not None:
            return rank
        entry = self.hass.config_entries.async_get_entry(charger_entry_id)
        if entry is None:
            return DEFAULT_CHARGER_PRIORITY
        return str(entry.data.get(CONF_CHARGER_PRIORITY) or DEFAULT_CHARGER_PRIORITY)

    def _active_power_last_reported(self, phase: PhaseName) -> datetime | None:
        """The `last_reported` timestamp of this phase's active-power entity, read directly off
        `hass.states`.

        On a direct site it is the phase's current entity (the one entity of a source carrying all three).
        `None` when it cannot be determined: neither mode, no entity configured, no state yet, or no
        `last_reported` support.
        """
        if self.config.get(CONF_MEASUREMENT_MODE) == MEASUREMENT_MODE_DIRECT:
            entity_id = self.phase_entities().get(phase)
            state = self._state_or_none(entity_id)
            return getattr(state, "last_reported", None) if state is not None else None
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DERIVED:
            return None
        entities: dict[str, dict[str, str]] = self.config.get(CONF_DERIVED_ENTITIES) or {}
        phase_entities = entities.get(phase) or {}
        # An import/export pair reports new data whenever either half does.
        reported = [
            getattr(state, "last_reported", None)
            for state in (
                self._state_or_none(phase_entities.get("power")),
                self._state_or_none(phase_entities.get("power_export")),
            )
            if state is not None
        ]
        reported = [value for value in reported if value is not None]
        return max(reported) if reported else None

    def _update_direction_history(self) -> None:
        """Append each phase's direction classification to its history, only when a new report has
        arrived, and on a direct site feed that report to the current-sign check (`_update_current_sign`).

        Recomputes fire far more often than the entity reports (timer, charger listeners, charge-
        control changes), so counting each one would satisfy the consecutive-confirmation
        requirement through the passage of time alone. A new report is detected by comparing the
        active-power entity's own absolute `last_reported` with the last one seen: a recompute-
        relative age is fooled by irregular recompute gaps, and the combined P/Q/V age would let a
        slow Q or V sensor mask a fresh P reading. Whether the reading is usable is gated separately
        by `max_age_s`.

        If `last_reported` is unavailable the history is left as is, and the stored timestamp is
        never overwritten with `None`. A new HA report is still not proof of a new physical
        measurement, so this makes confirmation harder to satisfy by accident, not airtight.
        """
        any_new_report = False
        for phase in PHASES:
            last_reported = self._active_power_last_reported(phase)
            previous = self._last_seen_active_power_report_at.get(phase)
            is_new_report = last_reported is not None and (
                previous is None or last_reported > previous
            )
            if last_reported is not None:
                self._last_seen_active_power_report_at[phase] = last_reported
            if not is_new_report:
                continue
            any_new_report = True
            signed_w = self.result.phase_signed_active_power_w.get(phase)
            self._direction_history[phase].append(classify_direction(signed_w, DEFAULT_ZERO_MARGIN_W))
        if any_new_report:
            self._update_current_sign()

    def _update_current_sign(self) -> None:
        """Feed a direct site's new signed reading and the meter's total to `CurrentSignCheck`; only fresh,
        usable values count. Takes effect from the next calculation."""
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DIRECT:
            return
        signed = self._read_direct_signed_entities()
        if signed is None:
            return
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))

        def fresh(value: PhaseValue | None) -> float | None:
            if value is None or value.value is None or value.problem is not None:
                return None
            if value.age_s is None or value.age_s > max_age_s:
                return None
            return value.value

        self._current_sign.observe(
            {phase: fresh(signed.get(phase)) for phase in PHASES}, fresh(self.grid_total_power()), self.site_phases
        )

    def _compute_regulator_decisions(self) -> dict[str, RegulatorDecision]:
        """One regulator decision per associated charger on top of `self.result`
        (`site/regulator.py`); calls no service.

        `allocate_regulator_decisions` uses a shared remaining-headroom pool so chargers sharing a
        phase are not offered the same headroom.
        """
        config = self._build_config()
        voltage_by_phase: dict[PhaseName, float | None] = (
            {phase: config.derived.get(phase).voltage_v.value for phase in PHASES}
            if config.measurement_mode == MEASUREMENT_MODE_DERIVED and config.derived is not None
            else {
                # A direct site's signed current stands in for power at the nominal voltage it was multiplied by.
                phase: PHASE_V
                if self.result.phase_direction_source.get(phase) == "signed_current"
                else None
                for phase in PHASES
            }
        )
        confirmed_direction_by_phase: dict[PhaseName, DirectionClass | None] = {
            phase: confirmed_direction(
                list(self._direction_history[phase]), DEFAULT_MIN_CONSECUTIVE_CONFIRMATIONS
            )
            for phase in PHASES
        }
        self._update_charge_writers()
        # A charge on a phase whose direction is not known (never confirmed, lost meanwhile, or a charge that started
        # before it was), whoever started it, is decided on the measured magnitude (`regulator.magnitude_decision`):
        # lowered on an overload by |I|, raised within the room |I| leaves, never above its request. The one case this
        # does worse is a phase over the limit by export, which the car's draw was reducing; a direct site cannot
        # tell that from import, and the limit read on |I| is the fuse's own measure. A direct site's charge that
        # started without a known direction stays the sun's (or nobody's) to write: the regulator's full rules never
        # reach it, even once its phases are confirmed.
        in_charge = {
            charger_entry_id
            for charger_entry_id in (self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
            if self._in_charge(charger_entry_id)
        }
        not_ours = {
            charger_entry_id
            for charger_entry_id, known in self._direction_at_charge_start.items()
            if not known and charger_entry_id in in_charge
        }
        # Built once: the credited requests are the same requests with a start's credit applied.
        uncredited = self._build_requests(credit=False)
        credited = self._with_credits(uncredited)
        decisions = allocate_regulator_decisions(
            site_result=self.result,
            requests=credited,
            # A credited start or raise is judged on its own reading too: the credit never stands for a raise.
            own_measured_current_a={request.charger_entry_id: request.measured_current_a for request in uncredited},
            credit_raise_tolerance_a=START_CREDIT_RAISE_TOLERANCE_A,
            voltage_by_phase=voltage_by_phase,
            confirmed_direction_by_phase=confirmed_direction_by_phase,
            max_age_s=config.max_age_s,
            zero_margin_w=DEFAULT_ZERO_MARGIN_W,
            help_margin_factor=DEFAULT_HELP_MARGIN_FACTOR,
            increase_reserved_by_phase=self._solar_reserved_a() if not_ours else None,
            direction_unknown_in_charge=in_charge,
            direction_unknown_at_start=not_ours,
        )
        for request in credited:
            decision = decisions.get(request.charger_entry_id)
            if decision is not None and decision.reason == REASON_HELD_STILL_NO_RAISE:
                decisions[request.charger_entry_id] = self._held_still_kept(request, decision)
        try:
            return self._hold_to_import_target(decisions, credited, voltage_by_phase, config.max_age_s)
        except Exception:  # noqa: BLE001 - the import target never stands in the fuse's way: its decisions go as they are
            if not self._target_failed_logged:
                self._target_failed_logged = True
                _LOGGER.exception("SpotNav site %s: the import target could not be applied; nothing is held for it", self.entry_id)
            self._target_budget = None
            self._target_shares = {}
            self._target_lowered = set()
            self._target_raise_lock = {}
            self.shed_order.clear(dt_util.utcnow(), "error")
            self._target_not_applied = TARGET_NOT_APPLIED_ERROR
            self._note_target_state(TARGET_NOT_APPLIED_ERROR)
            return decisions

    def _held_still_kept(self, request: ChargerRequest, decision: RegulatorDecision) -> RegulatorDecision:
        """A raise refused on a still phase (`held_still_no_raise`) keeps what the charger was last written, never
        less: the regulator's "current" is what the car draws, which is 0 A for a charge just started (or below the
        written current while it ramps), and taking that would lower it, or pause it below its minimum. With no
        written current at or above the charger's minimum known, no decision (nothing is written, nothing paused), as
        for a phase that cannot be judged. Lowerings (an overload, the import target) still act on the kept value."""
        charger_controller = controller_for(self.hass, request.charger_entry_id)
        written = None if charger_controller is None else getattr(charger_controller.adapter, "last_current_a", None)
        if (
            isinstance(written, (int, float))
            and not isinstance(written, bool)
            and written >= request.min_current_a
            and (decision.proposed_current_a is None or written >= decision.proposed_current_a)
        ):
            return replace(decision, proposed_current_a=float(written))
        if decision.proposed_current_a is not None and decision.proposed_current_a >= request.min_current_a:
            return decision
        return replace(decision, proposed_current_a=None)

    # -- the import target (`site/import_target.py`)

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
        level_kw = level.level_kw if level is not None and level.counts(start, tz) else None
        if target_kw is None:
            return level_kw
        return target_kw if level_kw is None else min(target_kw, level_kw)

    def _heat_zones(self) -> tuple[str, ...]:
        """The climates chosen as zones in the heat settings (`heat/config.py`), read from the entry: they are written
        without a reload."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        raw = None if entry is None else entry.data.get(CONF_HEAT)
        return tuple(zone.entity_id for zone in read_heat_config(raw).zones)

    def _heat_outdoor_sensor(self) -> str | None:
        """The outdoor sensor chosen in the heat settings (`heat/config.py`; `None`: the house forecast's own), read
        from the entry: it is written without a reload."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        raw = None if entry is None else entry.data.get(CONF_HEAT)
        return read_heat_config(raw).outdoor_sensor

    def _heat_moved_meters(self) -> tuple[str, ...]:
        """The Energy dashboard devices the household moved to heat in the house pie (`CONF_METER_BELONGS`)."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        belongs = stored_belongs(None if entry is None else entry.data, CONF_METER_BELONGS)
        return tuple(stat for stat, value in belongs.items() if value == BELONG_HEAT)

    def _main_fuse_kw(self) -> float | None:
        """The main fuse's capacity (kW, three phases on the site's network or the one phase of a single-phase site,
        `site_fuse_kw`); `None` where it is not set, 0 kW where it is stored but unusable."""
        return site_fuse_kw(self.config, _phase_count(self))

    def _heat_meter_setting(self) -> str | None:
        """The heat pump meter chosen in the site settings (`None`: found by itself or none), read from the entry: it
        is written without a reload."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        value = (self.config if entry is None else entry.data).get(CONF_HEAT_METER_ENTITY)
        return value if isinstance(value, str) and value else None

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

    def _battery_live_w(self) -> tuple[bool, float | None]:
        """Whether the site reads a home battery's power, and its signed power now (W, positive while it charges),
        `None` when it cannot be read live."""
        battery = self.battery_aggregate_power()
        if battery is None:
            return False, None
        if battery.value is None or not self.solar_accepts(battery, self.battery_entity_ids()):
            return True, None
        return True, float(battery.value)

    def _battery_ac_w(self, battery_w: float, grid_w: float | None) -> float:
        """[battery_w] on the AC side (`battery/conversion_loss.py`): turned with the loss the battery plan knows where
        the battery's power is read at the battery, as read otherwise."""
        from ...battery.conversion_loss import ac_kw  # noqa: PLC0415 - the battery package imports the site

        shadow = getattr(self, "battery_shadow", None)
        facts = getattr(shadow, "facts", None)
        learned = getattr(getattr(shadow, "plan", None), "learned", None)
        if facts is None or learned is None or not getattr(facts, "power_dc", False):
            return battery_w
        grid_kw = None if grid_w is None else grid_w / 1000.0
        return ac_kw(battery_w / 1000.0, learned.conversion.loss(True), grid_kw) * 1000.0

    def battery_live_w(self) -> tuple[bool, float | None]:
        """`_battery_live_w`, for the house's per-phase peaks (`site/phase_peaks.py`)."""
        return self._battery_live_w()

    def has_battery_reading(self) -> bool:
        """Whether the site is set up with a home battery's power reading: its house load is then the house's whole
        load (`site/house_forecast.py`)."""
        return bool(self.config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY))

    def _battery_first_discharge(self) -> tuple[bool, float | None]:
        """Whether a home battery's discharge counts as import for the target (`battery_first` with a battery set),
        and its discharge now (W, positive while it discharges), `None` when it cannot be read live."""
        if solar_priority(self.config) != SOLAR_PRIORITY_BATTERY_FIRST:
            return False, None
        configured, battery_w = self._battery_live_w()
        if not configured:
            return False, None
        return True, None if battery_w is None else max(0.0, -battery_w)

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
        recent = hours[-TARGET_HOUSE_HOURS:]
        energy_kwh, span_h = sum(recent), float(len(recent))
        running = tracker.running
        if running is not None and running.house_covered_s > 0:
            energy_kwh += running.house_wh / 1000.0
            span_h += running.house_covered_s / HOUR_S
        return None if span_h <= 0 else energy_kwh / span_h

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
        departure = None if plan is None or not plan.departure else dt_util.parse_datetime(plan.departure)
        if departure is None or departure.tzinfo is None or departure <= dt_util.utcnow():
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

    # -- a person sets the import target aside until a charge's departure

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

    # -- whether the grid reading's sign looks set the wrong way (`site/grid_sign.py`)

    def _grid_sign_flags(self) -> dict[str, bool]:
        """The readings the step test checks on this site and their setting's value: the grid power (a total grid
        power, or a derived site's per-phase power, `grid_power_inverted`) and a direct site's signed phase currents
        (`site_current_signed`, only while it is on)."""
        flags: dict[str, bool] = {}
        mode = self.config.get(CONF_MEASUREMENT_MODE)
        if mode == MEASUREMENT_MODE_DERIVED or grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE)):
            flags[GRID_SIGN_POWER] = bool(self.config.get(CONF_GRID_POWER_INVERTED, False))
        if mode == MEASUREMENT_MODE_DIRECT and self.config.get(CONF_SITE_CURRENT_SIGNED):
            flags[GRID_SIGN_CURRENT] = True
        return flags

    def grid_sign_warned(self, kind: str) -> bool:
        """Whether the step test says this reading's sign (`grid_power` or `grid_current`) looks reversed."""
        return self._grid_sign.warned(kind)

    def grid_sign_flag(self, kind: str) -> bool | None:
        """The value of the setting the reading's tally was counted under; `None` when it is not tested."""
        return self._grid_sign.flag(kind)

    def grid_sign_snapshot(self) -> dict[str, Any]:
        """For the diagnostics: the tallies and the last counted step."""
        return self._grid_sign.snapshot()

    async def _async_load_grid_sign(self) -> None:
        try:
            raw = await self._grid_sign_store.async_load()
        except Exception:  # noqa: BLE001 - a warning's tally: a site never fails to start on it
            _LOGGER.debug("SpotNav site %s: the grid sign's tally could not be read", self.entry_id, exc_info=True)
            return
        changes = self._grid_sign.load(raw)
        self._grid_sign_changed(changes, save=bool(changes))

    @staticmethod
    def _fresh_reading(value: PhaseValue | None, now: float, max_age_s: float) -> GridSignReading | None:
        """A usable value with when its source last reported it, if within `max_age_s`; else `None`."""
        if value is None or value.value is None or value.problem is not None or value.age_s is None:
            return None
        age_s = value.age_s if value.report_age_s is None else min(value.age_s, value.report_age_s)
        if age_s > max_age_s:
            return None
        return GridSignReading(float(value.value), now - age_s)

    def _grid_sign_power(self, now: float, max_age_s: float) -> GridSignReading | None:
        """The grid power as the site reads it (positive = import): the meter's total, else a derived site's phases
        added up."""
        total = self.grid_total_power()
        if total is not None:
            return self._fresh_reading(total, now, max_age_s)
        powers = self.result.phase_signed_active_power_w
        ages = self.result.phase_signed_active_power_age_s
        phases = self.site_phases
        if any(powers.get(phase) is None or ages.get(phase) is None for phase in phases):
            return None
        oldest = max(cast(float, ages[phase]) for phase in phases)
        if oldest > max_age_s:
            return None
        return GridSignReading(sum(cast(float, powers[phase]) for phase in phases), now - oldest)

    def _grid_sign_current(self, now: float, max_age_s: float) -> GridSignReading | None:
        """A direct site's signed phase currents added up at the nominal voltage (positive = import as read)."""
        signed = self._read_direct_signed_entities()
        if signed is None:
            return None
        readings = [self._fresh_reading(signed.get(phase), now, max_age_s) for phase in self.site_phases]
        if any(reading is None for reading in readings):
            return None
        found = [cast(GridSignReading, reading) for reading in readings]
        return GridSignReading(
            sum(reading.value for reading in found) * PHASE_V,
            min(reading.at for reading in found),
        )

    def _grid_sign_charger(self, charger_entry_id: str, now: float, max_age_s: float) -> GridSignReading | None:
        """A member charger's own draw in watts: its measured current source on the site, else its own current
        sensors or its smart plug's power. Nothing while it is off (no charge, no start of ours on its way); `None`
        while it charges and nothing fresh measures it."""
        charger_controller = controller_for(self.hass, charger_entry_id)
        if charger_controller is None:
            return None
        if not charger_controller.charging and not charger_controller.start_pending:
            # An OCPP charger keeps its last value after a stop: off draws nothing.
            return GridSignReading(0.0, now)
        wiring = (self.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}
        delivered = self._read_charger_measured_current(wiring)
        if delivered is not None:
            readings = [self._fresh_reading(delivered.get(phase), now, max_age_s) for phase in PHASES]
            if any(reading is None for reading in readings):
                return None
            found = [cast(GridSignReading, reading) for reading in readings]
            return GridSignReading(
                sum(reading.value for reading in found) * PHASE_V,
                min(reading.at for reading in found),
            )
        phases, _phase = self.reckoned_phases(charger_entry_id)
        own = self._switched_own_reading(charger_controller, phases)
        if own is None or own[1] > max_age_s:
            return None
        return GridSignReading(own[0] * phases * PHASE_V, now - own[1])

    def _observe_grid_sign(self) -> None:
        """Give the step test this recompute's readings."""
        if not self._grid_sign_flags():
            return
        now = dt_util.utcnow().timestamp()
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        grid: dict[str, GridSignReading | None] = {}
        if self._grid_sign.flag(GRID_SIGN_POWER) is not None:
            grid[GRID_SIGN_POWER] = self._grid_sign_power(now, max_age_s)
        if self._grid_sign.flag(GRID_SIGN_CURRENT) is not None:
            grid[GRID_SIGN_CURRENT] = self._grid_sign_current(now, max_age_s)
        battery_known = bool(self.config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY))
        sample = GridSignSample(
            at=now,
            chargers={
                charger_entry_id: self._grid_sign_charger(charger_entry_id, now, max_age_s)
                for charger_entry_id in self.config.get(CONF_CHARGER_ENTRY_IDS) or []
            },
            grid=grid,
            battery=self._fresh_reading(self.battery_aggregate_power(), now, max_age_s) if battery_known else None,
            battery_known=battery_known,
        )
        counted = self._grid_sign.steps_counted
        changes = self._grid_sign.observe(sample)
        self._grid_sign_changed(changes, save=self._grid_sign.steps_counted != counted)

    def _grid_sign_changed(self, changes: list[GridSignChange], *, save: bool) -> None:
        """Log a warning raised or cleared, and keep the tally."""
        for change in changes:
            setting = "grid_power_inverted" if change.kind == GRID_SIGN_POWER else "site_current_signed"
            if change.raised:
                _LOGGER.info(
                    "SpotNav site %s: the %s's sign looks reversed (%s is %s): %d of the last counted charger steps "
                    "moved the grid the other way, %d the same way",
                    self.entry_id, change.kind.replace("_", " "), setting, self._grid_sign.flag(change.kind),
                    change.inverted, change.consistent,
                )
            elif change.cause == "setting":
                _LOGGER.info(
                    "SpotNav site %s: the %s's sign warning is cleared, %s was changed (tally was %d the other way, "
                    "%d the same way)",
                    self.entry_id, change.kind.replace("_", " "), setting, change.inverted, change.consistent,
                )
            else:
                _LOGGER.info(
                    "SpotNav site %s: the %s's sign warning is cleared: charger steps move the grid the same way "
                    "again (%d of the last counted the other way, %d the same way)",
                    self.entry_id, change.kind.replace("_", " "), change.inverted, change.consistent,
                )
        if save:
            self._grid_sign_unsaved = True
            self._grid_sign_store.async_delay_save(self._grid_sign_to_store, 5.0)

    def _grid_sign_to_store(self) -> dict[str, Any]:
        self._grid_sign_unsaved = False
        return self._grid_sign.as_dict()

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
            # Not taken yet: this recompute decides again whether the target still pauses it.

    def _target_pause_reason(self, charger_entry_id: str, budget: HourBudget | None) -> str | None:
        """Why the target paused this charger this hour, where a rule beyond the share decided (`slow_charger`)."""
        found = self._target_pause_reasons.get(charger_entry_id)
        if found is None or budget is None or found[0] != budget.hour_start:
            return None
        return found[1]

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
        not applied. All empty while no target is set."""
        budget = self._target_budget
        if budget is None:
            return [None, None, None, self._target_not_applied]
        return [round(budget.hold_kw, 3), round(budget.allowed_w), round(budget.house_w), None]

    def import_target_charger_row(self, charger_entry_id: str) -> list[Any]:
        """The import target's columns on a member charger's minute row (`site_history.TARGET_CHARGER_COLUMNS`): what
        it does to the charger (`free`, `held`, `paused`, `released`, `exempt`) and the amps it caps it at."""
        if self._target_budget is None:
            return [None, None]
        if charger_entry_id in self._target_released or charger_entry_id in self._target_auto_released:
            return ["released", None]
        share = self._target_shares.get(charger_entry_id)
        if share is None:
            return [None, None]
        return [TARGET_ROW_ACTIONS.get(share.action, share.action), share.cap_a]

    def _target_ceiling_a(self, charger_entry_id: str) -> float | None:
        """The most the import target leaves this charger now (`TargetShare.room_a`; `0.0` while it pauses it), `None`
        when it holds nothing back: no yield step and no probe goes above it."""
        share = self._target_shares.get(charger_entry_id)
        if share is None or share.action == ACTION_UNHELD:
            return None
        if share.action == ACTION_PAUSED:
            return 0.0
        locked = self._target_raise_lock.get(charger_entry_id)
        if locked is None or share.room_a is None:
            return share.room_a
        return min(share.room_a, locked)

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
        return max(minimum_kw, held_kw - house_kw)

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
                caps[start] = max(minimum_kw, held_level_kw(hold_kw) - house_kw)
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
        if share.action == ACTION_PAUSED:
            return 0.0
        cap = share.cap_a if share.action == ACTION_HELD else None
        # The hour's end raises nothing the target held above where it keeps it, and a resume is a raise.
        locked = None if share.action == ACTION_UNHELD else self._target_raise_lock.get(charger_entry_id)
        if locked is not None and locked > 0:
            cap = locked if cap is None else min(cap, locked)
        return cap

    @staticmethod
    def _release_until(charger_controller: Any) -> str | None:
        """The departure a release would last until (the plan's, while ahead), else `None`: until the unplug."""
        plan = getattr(charger_controller, "plan", None)
        departure = None if plan is None or not plan.departure else dt_util.parse_datetime(plan.departure)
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
        (not set, or not applied this hour)."""
        budget = self._target_budget
        if budget is None:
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

    def charger_measured_current(self, charger_entry_id: str) -> DirectPhaseMeasurement | None:
        """One associated charger's raw measured current, for entities and diagnostics."""
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        return self._read_charger_measured_current(phase_wiring.get(charger_entry_id) or {})

    def grid_total_power(self) -> PhaseValue | None:
        """The meter's total grid power, live: signed (positive = import) with its freshness.

        `None` only when no total is configured (`CONF_GRID_POWER_SOURCE`); a configured one always
        returns a `PhaseValue`, even if currently unusable. An import/export pair is import minus
        export, and a missing or invalid half makes the whole value missing or invalid, never zero.
        `CONF_GRID_POWER_INVERTED` negates it for an export-positive meter. A total beyond what the main
        fuse could carry on all the site's phases is invalid (`implausible_power`). Used by the solar
        executor and diagnostics, and on a direct site only to confirm the sign of its per-phase currents
        (`site/current_sign.py`); never as amps by the fuse protection, which stays per phase on the
        measured currents.
        """
        source = grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE))
        if source is None:
            return None
        total = combine_power_pair(
            self._power_phase_value(source.power),
            self._power_phase_value(source.power_export) if source.power_export else None,
            invert=bool(self.config.get(CONF_GRID_POWER_INVERTED, False)),
        )
        main_fuse_a = self.config.get(CONF_MAIN_FUSE_A)
        if total.value is not None and implausible_power(
            total.value, float(main_fuse_a) if main_fuse_a is not None else None, len(self.site_phases)
        ):
            return PhaseValue(None, total.age_s, "invalid", report_age_s=total.report_age_s)
        return total

    def grid_total_reading(self) -> tuple[float | None, str]:
        """`(watts, state)` of the meter's total grid power, signed (positive = import).

        `state` is `not_configured`, `missing`, `invalid`, `stale` or, for a usable reading, `fresh` or
        `confirmed_unchanged` (as `classify_phase_liveness` grades the phases: a value Home Assistant
        stopped updating but keeps hearing from is accepted). A meter that reports too seldom for load
        balancing, or only on change, is accepted for longer (`solar_accepts`): solar and the dashboard
        read this, never the fuse protection. Watts only for a usable reading, so a stale or missing
        total is unknown, never zero export.
        """
        total = self.grid_total_power()
        if total is None:
            return None, "not_configured"
        if total.problem == "invalid":
            return None, "invalid"
        if total.problem is not None or total.value is None:
            return None, "missing"
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        source = grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE))
        if source is not None and self.solar_accepts(total, list(source.entity_ids)):
            # Graded at the maximum age for the state's name: `fresh` within it, else accepted as
            # unchanged (a slow or change-only meter, see `site/meter_cadence.py`).
            liveness = classify_phase_liveness(total.age_s, total.report_age_s, max_age_s)
            return total.value, "fresh" if liveness == "fresh" else "confirmed_unchanged"
        return None, "stale"

    def grid_power_snapshot(self) -> dict[str, Any]:
        """The total grid power's diagnostics for the site sensor and the diagnostics dump: whether
        and where it is configured, its value and age, and the export derived from it.

        The age is the freshest of the meter's entities: the total changes whenever either half of an
        import/export pair does, and the half that sits at 0 W for hours (export at night) says nothing
        of how old the reading is."""
        source = grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE))
        total = self.grid_total_power()
        value_w, state = self.grid_total_reading()
        age_s = None if total is None else total.age_s
        if source is not None:
            ages = [
                self._power_phase_value(entity_id).age_s for entity_id in (source.power, source.power_export) if entity_id
            ]
            known = [age for age in ages if age is not None]
            if known:
                age_s = min(known)
        return {
            "configured": source is not None,
            "power_entity_id": None if source is None else source.power,
            "power_export_entity_id": None if source is None else source.power_export,
            "inverted": bool(self.config.get(CONF_GRID_POWER_INVERTED, False)),
            "state": state,
            "value_w": value_w,
            "age_s": age_s,
            "export_w": None if value_w is None else max(0.0, -value_w),
            "used_for_surplus": source is not None
            and self.config.get(CONF_MEASUREMENT_MODE) == MEASUREMENT_MODE_DIRECT,
        }

    def battery_aggregate_power(self) -> PhaseValue | None:
        """This site's `battery_aggregate_power_entity` reading, live: signed (positive = charging)
        with its freshness.

        `None` only when no aggregate entity is configured; a configured one always returns a
        `PhaseValue`, even if currently unusable. Used by the solar controller; this controller's
        own calculation goes through `_read_battery_estimate`.
        """
        aggregate_entity_id = self.config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY)
        if not aggregate_entity_id:
            return None
        discharge_entity_id = self.config.get(CONF_BATTERY_DISCHARGE_POWER_ENTITY)
        return combine_power_pair(
            self._power_phase_value(aggregate_entity_id),
            self._power_phase_value(discharge_entity_id) if discharge_entity_id else None,
            invert=bool(self.config.get(CONF_BATTERY_POWER_INVERTED, False)),
        )

    def _read_charger_measured_current(
        self, wiring: dict[str, Any]
    ) -> DirectPhaseMeasurement | None:
        """One charger's optional measured per-phase current. `None` when not configured, which is
        treated as crediting nothing. Any device can be mapped via the generic
        `PhaseMeasurementSource`.
        """
        source = source_from_dict(wiring.get(CONF_MEASURED_CURRENT_SOURCE))
        if source is None:
            return None
        if source.kind == "power":
            # A DC charger's output power is spread over three phases at the site's voltage as it is now, never at
            # the copy stored with the source (a site corrected from 230 V to 400 V would read 1.74 times too high).
            source = replace(source, voltage_between_phases_v=stored_voltage_between_phases_v(self.config))
        values = read_phase_measurement(self.hass, source, classify_current)
        return DirectPhaseMeasurement(l1=values["L1"], l2=values["L2"], l3=values["L3"])

    def _stopped_charger_reading(
        self, charger_entry_id: str, wiring: dict[str, Any]
    ) -> DirectPhaseMeasurement | None:
        """A stopped charger's own reading, as the resume and the battery probe judge whether the car draws: a phase
        read before the last write to the charger (its pause, or the probe's start) shows the current before that
        write, and one not reported for longer than the site's maximum age says nothing of now. Both read 0 A. An
        OCPP charger sends no meter values while no transaction runs, so its current reads its last value, the car's
        draw before the pause, until it charges again: 6.02 A all night on 2026-11-01, which kept the paused charge
        from ever being resumed or probed (a reading frozen at 0 A, the night of 2026-10-09, did not).

        After a pause the charger is given `CATCH_UP_S` to stop, as after any write (`charger_above_written`): a phase
        reported within that of the pause is the charge before it. An OCPP charger sends one last meter value with the
        stop, a few seconds after it and still showing the car's current (8.07 A at 10:19:05 on 2026-11-01, the pause
        at 10:19:02), and then nothing: taken as the car drawing, it held the resume back until it was too old to use,
        two minutes."""
        delivered = self._read_charger_measured_current(wiring)
        if delivered is None:
            return None
        max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
        written_at = self._written_at.get(charger_entry_id)
        if written_at is not None:
            damper = self._dampers.get(charger_entry_id)
            if damper is not None and damper.last_written_a == 0.0:
                written_at += CATCH_UP_S
        now = dt_util.utcnow().timestamp()

        def idle(value: PhaseValue) -> PhaseValue:
            if value.value is None or value.age_s is None:
                return value
            # The charger's last word on it: a value sent again unchanged after the write still holds.
            reported_age_s = value.age_s if value.report_age_s is None else min(value.age_s, value.report_age_s)
            before_write = written_at is not None and now - reported_age_s <= written_at
            # Stale as the charger's own reports say: a flat reading it keeps sending is alive.
            if before_write or reported_age_s > max_age_s:
                return replace(value, value=0.0)
            return value

        return DirectPhaseMeasurement(l1=idle(delivered.l1), l2=idle(delivered.l2), l3=idle(delivered.l3))

    # -- chargers that can only be switched on and off (`execution/switched_current.py`)

    def _switched_own_reading(self, charger_controller: Any, phases: int) -> tuple[float, float] | None:
        """`(amps, age_s)` of a switch-only charger's own draw: its current sensors' highest phase, else its smart
        plug's power over its phases at the nominal voltage; `None` with neither. The age is the oldest report of
        the entities read (taken as fresh where the charger's own path names none, an OCPP connector's)."""
        now = dt_util.utcnow()
        amps = charger_controller.measured_current_a()
        entity_ids: tuple[str, ...] = ()
        if amps is not None:
            adapter = charger_controller.adapter
            entity_ids = () if adapter.is_ocpp else tuple(getattr(adapter, "current_entity_ids", ()) or ())
        elif charger_controller.power_entity_id:
            amps, _source = measured_amps(current_a=None, power_w=charger_controller.measured_power_w(), phases=phases)
            entity_ids = (charger_controller.power_entity_id,)
        if amps is None:
            return None
        ages: list[float] = []
        for entity_id in entity_ids:
            state = self.hass.states.get(entity_id)
            if state is None:
                return None
            ages.append(max(0.0, (now - state.last_reported).total_seconds()))
        return float(amps), max(ages, default=0.0)

    def _switched_measurement(
        self, charger_controller: Any, phases: int, phase: PhaseName | None, switched_a: float
    ) -> DirectPhaseMeasurement:
        """A switch-only charger's draw per phase where the site has no measured-current source for it: its own
        reading (`_switched_own_reading`), else, with nothing that reads it, its whole switched current while it
        charges and nothing while it does not (the safe side: on, it is taken to draw all of it). A single-phase
        charger on a chosen phase draws there alone; otherwise every phase it may use carries the draw."""
        reading = self._switched_own_reading(charger_controller, phases)
        if reading is None:
            amps, age_s = (switched_a if charger_controller.charging else 0.0), 0.0
        else:
            amps, age_s = reading
        drawn = PhaseValue(amps, age_s=age_s, report_age_s=age_s)
        idle = PhaseValue(0.0, age_s=age_s, report_age_s=age_s)
        if phases == 1 and phase is not None:
            return DirectPhaseMeasurement(
                l1=drawn if phase == "L1" else idle,
                l2=drawn if phase == "L2" else idle,
                l3=drawn if phase == "L3" else idle,
            )
        return DirectPhaseMeasurement(l1=drawn, l2=drawn, l3=drawn)

    def _switched_draw_a(self, charger_controller: Any, wiring: dict[str, Any], phases: int) -> float | None:
        """A switch-only charger's own draw now, in amps (its highest phase): the site's measured-current source for
        it on a fresh reading, else its own reading; `None` when nothing measures it."""
        delivered = self._read_charger_measured_current(wiring)
        if delivered is not None:
            max_age_s = float(self.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
            values = [
                value.value
                for value in (delivered.get(p) for p in PHASES)
                if value.value is not None and value.problem is None and value.age_s is not None and value.age_s <= max_age_s
            ]
            return max(values) if values else None
        reading = self._switched_own_reading(charger_controller, phases)
        return None if reading is None else reading[0]

    def _net_site_a(self, charger_entry_id: str) -> dict[PhaseName, float | None]:
        """The site's measured phase currents less what the other chargers' own readings show them drawing."""
        net: dict[PhaseName, float | None] = dict(self.result.measured_phase_current_a)
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        for other in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            if other == charger_entry_id:
                continue
            delivered = self._read_charger_measured_current(phase_wiring.get(other) or {})
            if delivered is None:
                continue
            for phase in PHASES:
                value = delivered.get(phase).value
                if value is not None and net.get(phase) is not None:
                    net[phase] = cast(float, net[phase]) - value
        return net

    def _switched_maximum_a(self, charger_controller: Any) -> float:
        """The most a switch-only charger may be learned to draw from a site step: its current setting's upper bound
        (the current-limit entity's `max`), else the main fuse, else `SWITCHED_FALLBACK_MAXIMUM_A`."""
        entity_id = getattr(charger_controller, "current_limit", None)
        state = self.hass.states.get(entity_id) if entity_id else None
        maximum = None if state is None else state.attributes.get("max")
        if isinstance(maximum, (int, float)) and not isinstance(maximum, bool) and maximum > 0:
            return float(maximum)
        fuse = self.config.get(CONF_MAIN_FUSE_A)
        if isinstance(fuse, (int, float)) and not isinstance(fuse, bool) and fuse > 0:
            return float(fuse)
        return SWITCHED_FALLBACK_MAXIMUM_A

    def _learn_switched_currents(self) -> None:
        """Feed each switch-only charger's learner (`SwitchedCurrent`) on this recompute: its own draw while it
        charges, or, with nothing that measures it, the site's step on an edge SpotNav made (a start or stop sent
        within `SWITCH_EDGE_COMMAND_S` before the charger was seen to change), from the net site reading of the
        recompute before the edge."""
        now = self._yield_now()
        utc_now = dt_util.utcnow()
        phase_wiring: dict[str, dict[str, Any]] = self.config.get(CONF_PHASE_WIRING) or {}
        for charger_entry_id in list(self.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            charger_controller = controller_for(self.hass, charger_entry_id)
            if not self._is_switch_only_charger(charger_controller):
                self._switched_seen_charging.pop(charger_entry_id, None)
                self._switched_net_site.pop(charger_entry_id, None)
                continue
            learner = charger_controller.switched_current_learner
            phases, phase = self.reckoned_phases(charger_entry_id)
            charging = bool(charger_controller.charging)
            own = self._switched_draw_a(charger_controller, phase_wiring.get(charger_entry_id) or {}, phases)
            if own is not None:
                if charging:
                    learner.observe_draw(own)
                charger_controller.switched_current_observed()
                continue
            net = self._net_site_a(charger_entry_id)
            was = self._switched_seen_charging.get(charger_entry_id)
            before = self._switched_net_site.get(charger_entry_id)
            self._switched_seen_charging[charger_entry_id] = charging
            self._switched_net_site[charger_entry_id] = net
            wired: tuple[PhaseName, ...] = PHASES if phases == 3 else (() if phase is None else (phase,))
            command = charger_controller.last_switch_command
            if was is not None and was != charging and before is not None and wired and command is not None:
                kind = "on" if charging else "off"
                sent_s = (utc_now - command[1]).total_seconds()
                if command[0] == kind and 0.0 <= sent_s <= SWITCH_EDGE_COMMAND_S:
                    learner.begin_edge(
                        kind,
                        now=now,
                        phases=wired,
                        baseline=before,
                        maximum_a=self._switched_maximum_a(charger_controller),
                    )
            learner.observe_site(net, now=now)
            charger_controller.switched_current_observed()

    @property
    def capability_snapshot(self) -> SiteCapabilitySnapshot:
        """A capability/health snapshot for this site (`vehicles/capability.py`), built from the
        current config and requests.
        """
        charger_entry_ids: list[str] = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        charge_control_map: dict[str, bool] = {}
        current_limit_map: dict[str, bool] = {}
        for charger_entry_id in charger_entry_ids:
            charger_controller = controller_for(self.hass, charger_entry_id)
            is_loaded = charger_controller is not None
            charge_control_map[charger_entry_id] = is_loaded
            current_limit_map[charger_entry_id] = bool(
                is_loaded and charger_controller.current_limit
            )
        return build_capability_snapshot(
            config=self._build_config(),
            requests=self._build_requests(),
            charger_has_charge_control=charge_control_map,
            charger_has_current_control=current_limit_map,
            # The apply path's own predicate, not `charger_has_current_control`: a current-limit
            # entity existing is not enough to be written to. A charger it can only pause counts: active
            # control acts on it too.
            charger_is_commandable={
                charger_entry_id: self._is_governed_charger(
                    controller_for(self.hass, charger_entry_id)
                )
                for charger_entry_id in charger_entry_ids
            },
            # Reported as-is, not folded into `active_available`.
            active_control_enabled=bool(self.config.get(CONF_ACTIVE_CONTROL_ENABLED, False)),
            membership_conflict_charger_ids=[
                conflict.charger_entry_id for conflict in self.membership_conflicts
            ],
            solar=solar_capability(
                self.config.get(CONF_MEASUREMENT_MODE), self.config.get(CONF_GRID_POWER_SOURCE)
            ),
            direction_never_known=self.direction_never_known,
        )

    @property
    def direction_never_known(self) -> bool:
        """Whether this site can never know a phase's direction: a direct site without both a signed current and the
        total grid power that confirms its sign (`site/current_sign.py`). Load balancing then works on the measured
        current alone: lowered on an overload by |I|, raised within the room |I| leaves, a phase's export never
        counted as room (`regulator.magnitude_decision`)."""
        if self.config.get(CONF_MEASUREMENT_MODE) != MEASUREMENT_MODE_DIRECT:
            return False
        return not (
            self.config.get(CONF_SITE_CURRENT_SIGNED)
            and grid_power_source_from_dict(self.config.get(CONF_GRID_POWER_SOURCE)) is not None
        )

    def _charger_requested_current(self, charger_entry_id: str) -> float | None:
        """How much this charger asks to draw, for capacity purposes.

        `0.0` when it is off or not loaded; otherwise `ChargingController.balancing_current()`
        (SpotNav's request, else the current-limit entity's setpoint, else, while it charges, the
        current it is reckoned at so it is regulated: never a guessed `0.0`, and never unknown for a
        charge that runs, which the regulator would otherwise leave unregulated). `None` only from a
        charger controller that cannot say.
        """
        charger_controller = controller_for(self.hass, charger_entry_id)
        if charger_controller is None:
            return 0.0
        if not charger_controller.charging and not charger_controller.start_pending:
            # Off, and no start of ours on its way: it asks for nothing. A start the charger has not answered yet
            # asks for what it was given, or the regulator would pause the start it is waiting for.
            return 0.0
        resolved = charger_controller.balancing_current()
        return float(resolved.amps) if resolved.amps is not None else None

    def _resolve_site_current_source(self) -> PhaseMeasurementSource | None:
        """The site's current measurement source: `CONF_SITE_CURRENT_SOURCE` if stored, else adapted
        from `CONF_DIRECT_ENTITIES` (separate entities with L1/L2/L3 keys). `None` when neither is
        configured.
        """
        signed = bool(self.config.get(CONF_SITE_CURRENT_SIGNED, False))
        stored = source_from_dict(self.config.get(CONF_SITE_CURRENT_SOURCE))
        if stored is not None:
            return replace(stored, signed_current=True) if signed else stored
        entities: dict[str, str] = self.config.get(CONF_DIRECT_ENTITIES) or {}
        if not entities:
            return None
        return PhaseMeasurementSource(
            kind="separate_entities", entity_ids=dict(entities), signed_current=signed
        )

    def phase_entities(self) -> dict[PhaseName, str | None]:
        """The entity each phase's measurement is read from, for naming the one that fails: the
        phase's own sensor in direct mode, its current (else apparent, else active power) sensor in
        derived mode, the one entity of a source that carries all three phases.
        """
        found: dict[PhaseName, str | None] = {"L1": None, "L2": None, "L3": None}
        if self.config.get(CONF_MEASUREMENT_MODE) == MEASUREMENT_MODE_DERIVED:
            entities: dict[str, dict[str, str]] = self.config.get(CONF_DERIVED_ENTITIES) or {}
            for phase in found:
                phase_entities = entities.get(phase) or {}
                found[phase] = (
                    phase_entities.get("current")
                    or phase_entities.get("apparent_power")
                    or phase_entities.get("power")
                    or None
                )
            return found
        source = self._resolve_site_current_source()
        if source is None:
            return found
        for phase in found:
            if source.kind == "attributes":
                found[phase] = source.entity_id
            else:
                found[phase] = (source.entity_ids or {}).get(phase)
        return found

    @property
    def measurement_problem(self) -> MeasurementProblem | None:
        """The phases that make the site's measurement unusable right now (`site/measurement_problem.py`)."""
        if self.result.state not in UNHEALTHY_STATES:
            return None
        entities = self.phase_entities()
        named = {entity_id for entity_id in entities.values() if entity_id}
        unavailable: set[str] = set()
        platforms: dict[str, str] = {}
        registry = er.async_get(self.hass)
        for entity_id in named:
            state = self.hass.states.get(entity_id)
            if state is not None and state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                unavailable.add(entity_id)
            entry = registry.async_get(entity_id)
            if entry is not None:
                platforms[entity_id] = entry.platform
        negative: tuple[PhaseName, ...] = ()
        if self.config.get(CONF_MEASUREMENT_MODE) == MEASUREMENT_MODE_DIRECT:
            negative = negative_phases(self.hass, self._resolve_site_current_source())
        return measurement_problem(
            self.result, entities, unavailable=unavailable, platforms=platforms, negative=negative
        )

    @property
    def lasting_measurement_problem(self) -> MeasurementProblem | None:
        """`measurement_problem` for the card's status: only once the measurement has been unhealthy for
        `MEASUREMENT_LOST_GRACE_S`, the grace the regulator waits before it steps a charger down, so a meter that
        drops out for a few seconds (a Shelly reconnecting) shows nothing; at once when a phase reads a negative
        current on an unsigned site, a setting the person can change; gone as soon as the reading is back."""
        problem = self.measurement_problem
        if problem is None or problem.negative_phases:
            return problem
        since = self._measurement_unhealthy_since
        if since is None or self._yield_now() - since < MEASUREMENT_LOST_GRACE_S:
            return None
        return problem

    def _read_direct_entities(self) -> DirectPhaseMeasurement:
        source = self._resolve_site_current_source()
        if source is None:
            return DirectPhaseMeasurement(
                l1=PhaseValue(None, None, problem="missing"),
                l2=PhaseValue(None, None, problem="missing"),
                l3=PhaseValue(None, None, problem="missing"),
            )
        values = read_phase_measurement(self.hass, source, classify_current)
        return DirectPhaseMeasurement(l1=values["L1"], l2=values["L2"], l3=values["L3"])

    def _read_direct_signed_entities(self) -> DirectPhaseMeasurement | None:
        """The site's per-phase current with its sign (+ import, - export), or `None` unless the source is
        `site_current_signed`. Only a direction once `CurrentSignCheck` confirms a phase."""
        if not bool(self.config.get(CONF_SITE_CURRENT_SIGNED, False)):
            return None
        source = self._resolve_site_current_source()
        if source is None:
            return None
        values = read_phase_measurement(self.hass, replace(source, signed_current=False), classify_signed_current)
        return DirectPhaseMeasurement(l1=values["L1"], l2=values["L2"], l3=values["L3"])

    def _read_derived_entities(self) -> DerivedPhaseMeasurement:
        entities: dict[str, dict[str, str]] = self.config.get(CONF_DERIVED_ENTITIES) or {}
        invert = bool(self.config.get(CONF_GRID_POWER_INVERTED, False))
        signed_current = bool(self.config.get(CONF_SITE_CURRENT_SIGNED, False))
        nominal_phase_voltage_v = stored_voltage_between_phases_v(self.config) / math.sqrt(3)

        def build(phase: str) -> DerivedPhaseInput:
            phase_entities = entities.get(phase) or {}
            export_id = phase_entities.get("power_export")
            reactive_id = phase_entities.get("reactive_power")
            apparent_id = phase_entities.get("apparent_power")
            current_id = phase_entities.get("current")
            voltage_id = phase_entities.get("voltage")
            # A phase with its own current needs no voltage entity (a delta meter has none): the site's
            # nominal phase voltage stands in, fresh by definition.
            nominal = not voltage_id and bool(current_id)
            return DerivedPhaseInput(
                active_power_w=combine_power_pair(
                    self._power_phase_value(phase_entities.get("power")),
                    self._power_phase_value(export_id) if export_id else None,
                    invert=invert,
                ),
                # Reactive power keeps the grid meter's sign convention, like active power.
                reactive_power_var=(
                    combine_power_pair(self._power_phase_value(reactive_id), invert=invert)
                    if reactive_id
                    else None
                ),
                voltage_v=(
                    PhaseValue(nominal_phase_voltage_v, 0.0, report_age_s=0.0)
                    if nominal
                    else self._voltage_phase_value(voltage_id)
                ),
                voltage_nominal=nominal,
                apparent_power_va=(
                    self._apparent_phase_value(apparent_id) if apparent_id else None
                ),
                current_a=(
                    self._current_phase_value(current_id, signed=signed_current)
                    if current_id
                    else None
                ),
            )

        return DerivedPhaseMeasurement(l1=build("L1"), l2=build("L2"), l3=build("L3"))

    def _power_phase_value(self, entity_id: str | None) -> PhaseValue:
        state = self._state_or_none(entity_id)
        if state is None:
            return PhaseValue(None, None, problem="missing")
        value, problem = classify_power(state.state, state.attributes.get("unit_of_measurement"))
        return PhaseValue(value, self._age_s(state), problem, report_age_s=self._report_age_s(state))

    def _apparent_phase_value(self, entity_id: str | None) -> PhaseValue:
        state = self._state_or_none(entity_id)
        if state is None:
            return PhaseValue(None, None, problem="missing")
        value, problem = classify_apparent_power(
            state.state, state.attributes.get("unit_of_measurement")
        )
        return PhaseValue(value, self._age_s(state), problem, report_age_s=self._report_age_s(state))

    def _current_phase_value(self, entity_id: str | None, *, signed: bool) -> PhaseValue:
        state = self._state_or_none(entity_id)
        if state is None:
            return PhaseValue(None, None, problem="missing")
        value, problem = classify_current(
            state.state, state.attributes.get("unit_of_measurement"), signed=signed
        )
        return PhaseValue(value, self._age_s(state), problem, report_age_s=self._report_age_s(state))

    def _voltage_phase_value(self, entity_id: str | None) -> PhaseValue:
        state = self._state_or_none(entity_id)
        if state is None:
            return PhaseValue(None, None, problem="missing")
        value, problem = classify_voltage(state.state, state.attributes.get("unit_of_measurement"))
        return PhaseValue(value, self._age_s(state), problem, report_age_s=self._report_age_s(state))

    def _state_or_none(self, entity_id: str | None):
        if not entity_id:
            return None
        return self.hass.states.get(entity_id)

    def _age_s(self, state: Any) -> float:
        return (dt_util.utcnow() - state.last_updated).total_seconds()

    def _report_age_s(self, state: Any) -> float | None:
        """Seconds since HA last heard from this entity, changed or not (`last_reported`); `None` if
        unsupported. Feeds `site_capacity.classify_phase_liveness`.
        """
        last_reported = getattr(state, "last_reported", None)
        if last_reported is None:
            return None
        return (dt_util.utcnow() - last_reported).total_seconds()


#: How long the hour tracker's clock (`SiteCapacityController.demand_zone`) is kept before it is resolved again.
_DEMAND_ZONE_TTL_S = 300.0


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


# Loaded with this module, so the hold's first import is never a disk read on the event loop (it imports this module,
# hence here at the end rather than at the top; `__init__` takes the class from it).
from .. import import_target_hold as _import_target_hold  # noqa: E402,F401
# Loaded with this module too, for the same reason (the battery probe's runner).
from .. import battery_probe_runner as _battery_probe_runner  # noqa: E402,F401
