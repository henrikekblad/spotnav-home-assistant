"""Persistent charging schedule and charger control.

* `ChargingController` owns one charger: its plan, the timers that follow it, and every command
  sent to the charger.
* `_lock` serializes every public entry point (install, start, stop, follow, restore, window
  callbacks); `*_locked` methods assume it is held and must never re-acquire it. `_assign_lock` is
  taken inside it, for the whole read-modify-write of `AssignedCurrent`, so no two writers interleave.
* A plan is validated, persisted, then adopted in memory and armed, in that order; a failure at any
  step restores the previous state.
* A window boundary only starts or stops charging. It never extends or moves a window, and a
  target-state-of-charge stop is terminal for the plan.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, UTC
from typing import Any, AsyncContextManager, Final, Literal, Protocol, TYPE_CHECKING

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import callback, Event, EventStateChangedData, HassJob, HomeAssistant, State
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import (
    async_call_later,
    async_track_time_interval,
    async_track_point_in_utc_time,
    async_track_state_change_event,
)
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ...const import (
    CONF_CHARGE_CONTROL,
    CONF_CURRENT_CONTROL,
    CONF_CURRENT_LIMIT_NONE,
    CONF_CURRENT_LIMIT,
    CONF_ENERGY_REGISTER_ENTITY,
    CONF_ENERGY_REGISTER_NONE,
    CONF_IDLE_POWER_W,
    CONF_MODE,
    CONF_OCPP_CHARGE_POINT_ID,
    CONF_OCPP_CONNECTOR_ID,
    CONF_OCPP_TARGET_UNRESOLVED,
    CONF_PHASE_SWITCHING,
    CONF_POWER_ENTITY,
    CURRENT_CONTROL_CHANGE_CONFIGURATION,
    CURRENT_CONTROL_POWER,
    DEFAULT_IDLE_POWER_W,
    DEFAULT_MIN_CURRENT_A,
    DOMAIN,
    MAX_SCHEDULE_PERIODS,
    MODE_OCPP,
)
from ...repairs import CoreFailureRepairs
from ...util import amps_at_floor
from ...vehicles.ocpp_identity import (
    connector_sensor_entity_id,
    CURRENT_IMPORT_KEY,
    discover_controls,
    energy_register_entity_for,
    OcppConnectorTarget,
    OcppCurrentControls,
    resolve_target,
    STATUS_CONNECTOR_KEY,
)
from ..charger_connection import (
    CHARGING as CONNECTION_CHARGING,
    DISCONNECTED as CONNECTION_DISCONNECTED,
    FINISHED as CONNECTION_FINISHED,
)
from ..car_plug_fallback import CarPlugFallback, plan_vehicle, SOURCE_CAR_PLUG
from ..charger_entities import charger_conflicts, charger_is_disabled, FixableConflict
from ..power_energy import integrated_energy_unique_id, read_power_w
from ..chargers.adapter import build_adapter, ChargerAdapter, PRE_SPOTNAV_CURRENT_STORE_KEY, PreSpotnavCurrent
from ..chargers.sigenergy import EVDC_START_MARGIN_A
from ..charger_profiles import PATH_BUTTONS_TOGGLE
from ..chargers.base import (
    ASSIGN_ASSIGNED,
    ASSIGN_BELOW_MINIMUM,
    ASSIGN_NO_TARGET,
    ASSIGN_RATE_LIMITED,
    ASSIGN_READ_FAILED,
    ASSIGN_TARGET_UNAVAILABLE,
    ASSIGN_UNCHANGED,
    ASSIGN_UNCONFIRMED,
    ASSIGN_UNSUPPORTED,
    ASSIGN_WRITE_FAILED,
    IN_EFFECT_OUTCOMES,
    MODULATION_WRITES,
    STOP_HELD_AT_FLOOR,
    WRITE_REGULATOR,
    WRITE_RESEND,
    WRITE_RESTORE,
    WRITE_SESSION_START,
    WRITE_SETTING,
    WRITE_SOLAR,
)
from ..chargers.ocpp import (
    assigned_amps_for_connector,
    OcppAssignedCurrent,
)
from ..charge_progress import (
    ChargeProgress,
    ChargeProgressFacts,
    ChargeProgressObserver,
    connector_current,
    connector_status,
    START_ACK_TIMEOUT_S,
)
from ..phase_switching import (
    CHARGER_SWITCHING_RECHECK_S,
    CONFIRM_S,
    PhaseSwitchState,
    STORE_KEY as PHASE_SWITCHING_STORE_KEY,
)
from ..plan_car_ended import PlanChargeWatch, SUSPENDED_EV as SUSPENDED_EV_STATUS
from ..car_start import (
    CAR_START_AFTER_S,
    CAR_START_CALL_GIVE_UP_S,
    CarRefusalWatch,
    CarStartMemory,
    counts_as_estimate,
    LINE_REFUSES,
    LINE_STARTED,
    level_allows_start,
    start_ceiling_percent,
)
from ..switched_current import SwitchedCurrent, SwitchedCurrentValue
from ..target_stop import (
    car_ended_full,
    charge_ceiling_percent,
    charges_to_vehicle_limit,
    CONFIRM_ASK,
    CONFIRM_ESTIMATE,
    confirm_estimate,
    decide_target_stop,
    ESTIMATE_CONFIRM_WAIT_S,
    estimate_needs_confirming,
    EstimateCheck,
    LAPSE_CHARGE_STARTED,
    LAPSE_CHARGING,
    LAPSE_UNPLUGGED,
    SOC_FRESH_MAX_AGE_S,
    SocReading,
    target_stop_lapse,
)
from .. import top_off
from ..window_hold import WindowHold
from ..ownership_state import (
    BalancingMemory,
    CarEndedRecord,
    HoldState,
    OWN_STOP_STORE_KEY,
    own_stop_from_record,
    PersonHoldStops,
    SafetyHold,
)
from ...core import events as core_events
from ...core.ownership import (
    car_ended_awaits_level,
    car_ended_waits,
    car_ended_holds_window as core_car_ended_holds_window,
    car_ended_known_full,
    car_ended_reads_level,
    CarFacts,
    NO_CAR_FACTS,
    automatic_allowed,
    owner_as_sent,
    PERSON_HOLD_MAX_STOPS,  # noqa: F401 - the person hold's (`person_hold.py`), still read from here
    PERSON_HOLD_STOP_GAP_S,  # noqa: F401 - the person hold's (`person_hold.py`), still read from here
    PERSON_HOLD_WINDOW_S,  # noqa: F401 - the person hold's (`person_hold.py`), still read from here
    safety_resume_gap_s,
    SOC_DROP_PCT,
    SENT_START,
    SENT_STOP,
    spotnav_owned,
    window_end_spared,
)
from ...core.replay import CLOCK_TOLERANCE_S
from ...core.session import (
    CarEnded as EndedRecord,
    CarEndedWait,
    ChargeSession,
    OWNER_CHARGER_SELF,
    OWNER_NONE,
    SessionError,
    STORED_VERSION,
)
from ..ownership_coverage import OwnershipCoverage, STORE_VERSION as COVERAGE_STORE_VERSION, store_key as coverage_key
from ...core.migration import car_ended_from_keys, legacy_intent, legacy_owner, migrate_from_keys
from ..session_runner import CommandOutcome, SessionRunner, FeedToken


if TYPE_CHECKING:
    from ...debug_day import ChargerDay

_LOGGER = logging.getLogger(__name__)

#: The charger record's key for the last `safety_stop: rate_limited` (`ChargingController.rate_limited_stop_at`).
RATE_LIMITED_STOP_STORE_KEY = "rate_limited_stop_at"

#: How often a charge is looked at for the phases it uses.
PHASE_SAMPLE_INTERVAL = timedelta(seconds=30)
#: How often the plan's charge is looked at for the car ending it by itself (`PlanChargeWatch`).
PLAN_WATCH_INTERVAL = timedelta(seconds=30)
#: The car's plug sensor standing in is found again every this many plan watches (five minutes).
CAR_PLUG_REFRESH_TICKS: Final = 10
STORE_VERSION = 1
#: The store key of the core's own session record (`ChargeSession.to_store`), the truth a restart reads.
SESSION_STORE_KEY = "charge_session"
#: A change of the core's session that no other save carried is saved by the first decision at least this
#: long after it (or at shutdown), once: never at every report. No timer of its own: a restart's timers are not moved.
#: A change of the owner or the person intent is not debounced: it is saved at once (`_persist_session`).
SESSION_SAVE_DELAY_S = 30.0
#: The store key an earlier build wrote beside its record: which was newer, the record or the ownership keys, as two
#: marks on one counter (`session`, `keys`). No longer written. Read once only, as a migration: an earlier build's
#: marks saying its keys were written after its record make the restart read the keys, as that build would have.
SESSION_ORDER_KEY = "charge_session_order"
#: The ownership keys a 2.x release kept beside the core's record (derived from it, for a rollback to the release before
#: the core). No longer written: read once, to migrate into the core's record (`core.migration.migrate_from_keys`), and a
#: record that still carries any of them is saved again at once without them (`_restore_locked`). `top_off_until` is
#: not one of them: the top-off's deadline is the controller's own state, saved and read as before.
OWNERSHIP_KEYS = (
    "plan_charge",
    "charge_origin",
    "car_ended_at",
    "car_ended_soc",
    "car_ended_vehicle",
    "car_ended_wait",
    "balancing_pause",
    "hold",
)

#: How long an accepted Start counts as the cause of the charge that follows it (the charge session record).
START_CAUSE_TTL_S = 300.0

# Token for hybrid window-end handoff logs (see `_async_end_callback`).
HYBRID_LOG_TOKEN = "HYBRID"

#: What a connection handler is told (`set_connection_handler`): a vehicle was plugged in, or unplugged.
CONNECTION_PLUGGED_IN = "plugged_in"
CONNECTION_UNPLUGGED = "unplugged"

# Stable codes an installation failure is reported with; the message beside each is for the log.
EXECUTION_STORAGE_FAILED = "storage_failed"
EXECUTION_RESCHEDULE_FAILED = "reschedule_failed"
EXECUTION_ROLLBACK_FAILED = "rollback_failed"
#: A stop the charger's control did not execute (it was unavailable): nothing of the charge is forgotten.
EXECUTION_STOP_NOT_EXECUTED = "stop_not_executed"
#: A stop the charger answered by holding the charge at its 6 A floor instead of pausing it (a Peblar out of the
#: pauses its relays allow): the charge runs on, so, as for one not executed, nothing of it is forgotten.
EXECUTION_STOP_HELD_AT_FLOOR = "stop_held_at_floor"
#: The codes of a stop that did not end the charge.
STOP_NOT_DONE_CODES: Final = frozenset({EXECUTION_STOP_NOT_EXECUTED, EXECUTION_STOP_HELD_AT_FLOOR})


#: What an automatic decision is about to do, as the execution boundary's gate is asked
#: (`AutomaticGate`): start a charge (a window, a plug-in, the claim of a charge as the plan's), stop one
#: (a window's end, the hold, a stray charge, a top-off, a target), or resume one load balancing paused.
AUTOMATIC_START: Final = "start"
AUTOMATIC_STOP: Final = "stop"
AUTOMATIC_BALANCING_RESUME: Final = "balancing_resume"
#: Load balancing resuming a charge a person started (a Start under any pause): theirs, so it goes on as
#: a manual Start's does, unless a person's Stop holds the charger off.
AUTOMATIC_PERSON_RESUME: Final = "person_resume"

#: How long (seconds) after an automatic stop the charger's control did not execute, while the charger is
#: seen charging, the decision is taken again (besides the next report of the charger's state).
STOP_RETRY_S: Final = 30.0
#: A command an automatic decision made while the charger's integration had not loaded its entities or services
#: (right after a restart, before an OCPP charge point is there) is neither sent nor done: it is owed, the charger
#: is looked at every `OWED_CHECK_S`, and once it is ready the decision is taken again on what holds then (never
#: the stale command replayed). Given up on, logged once, after `OWED_GIVE_UP_S`; an owed start of a window that is
#: still open is not given up until the window ends.
OWED_CHECK_S: Final = 5.0
OWED_GIVE_UP_S: Final = 900.0
#: One outage of a charger is logged once: a wait (`_owe`) that begins within this many seconds of the last one's end
#: is the same outage (an OCPP link that drops every few minutes), logged at debug level only.
OWED_OUTAGE_GAP_S: Final = 1800.0
#: A window's start (its timer, a re-arm, a plug-in, an owed start settled) that leaves the charger not charging is
#: decided again this many seconds after it, at most once each: a cloud error, a start the charger accepted and did
#: not act on (Easee's `awaiting_start`). Never while the charger's own scheduler holds the charge, while its enable
#: switch is off, once it says the car finished, or while its charge control is already on (no stop-and-start kick).
START_RETRY_AFTER_S: Final = (90.0, 300.0, 600.0)
#: A charge load balancing paused in an open window of the plan is looked at again this long after the pause
#: (`_async_unheld_check_callback`): off by that pause, with no pause on record for the regulator to resume and nothing
#: else holding it, the window's start is decided again (its retries, `START_RETRY_AFTER_S`), at most once per window.
#: While a command of ours is still on its way it is looked at again, at most `UNHELD_CHECK_TRIES` times; a charger
#: still reading on is looked at once more. Never after a safety stop: the core holds a plan's charge it stopped back
#: for the regulator's resume (its gap, margin, dwell and resume limit), so a fuse that keeps needing the stop never
#: cycles the charger.
UNHELD_CHECK_S: Final = 90.0
UNHELD_CHECK_TRIES: Final = 3
# The stops under a person's Stop (`PERSON_HOLD_STOP_GAP_S`, `PERSON_HOLD_MAX_STOPS`, `PERSON_HOLD_WINDOW_S`) are
# defined once, in `core/ownership.py`, and imported above: the controller's person hold (`person_hold.py`) times and
# logs what the core enforces.


class AutomaticGate(Protocol):
    """The execution boundary's answer to "may an automatic decision act now" (`AutoExecutor`).

    `automatic_turn` holds the boundary's own lock for as long as the decision acts, so a person's
    Start, Stop or pause cannot land between the answer and the command; `automatic_allowed` is the same
    answer read without it, for a decision already inside the boundary (a restore, an install).
    `holds_charger_off` says a person's Stop pauses Auto: any charge the charger begins then is stopped.
    """

    def automatic_turn(self, kind: str) -> AsyncContextManager[bool]: ...

    def automatic_allowed(self, kind: str) -> bool: ...

    def holds_charger_off(self) -> bool: ...


class ChargingExecutionError(HomeAssistantError, RuntimeError):
    """An installation step that failed, named by a stable code.

    Payload validation raises `ValueError` (a 400). This type covers steps after a plan is accepted
    (persisting, arming, rolling back), so a caller can tell "refused" from "accepted but the charger
    could not be brought to it". A Home Assistant error translated by its code, so a button or a service
    call shows the person a sentence.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message, translation_domain=DOMAIN, translation_key=code)
        self.code = code

# Parsing entity ids to find a connector lives in `ocpp_identity`: every OCPP path here
# is given an `OcppConnectorTarget` and none re-derives one from a current-slider entity id.


def ocpp_target_of(hass: HomeAssistant, config: Mapping[str, Any]) -> tuple[OcppConnectorTarget | None, str]:
    """The OCPP connector a charger's stored configuration commands, and where it came from (`stored`,
    the resolution's source, `unresolved`, or `""` for a charger that is not OCPP).

    Only OCPP entries (mode OCPP or the OCPP-only control strategy) need an identity; a generic charger
    keeps its `current_limit` model.
    """
    control = "" if config.get(CONF_CURRENT_LIMIT_NONE) else config.get(CONF_CURRENT_CONTROL) or ""
    if config.get(CONF_MODE) != MODE_OCPP and control != CURRENT_CONTROL_CHANGE_CONFIGURATION:
        return None, ""
    stored = _stored_ocpp_target(config)
    if stored is not None:
        return stored, "stored"
    if config.get(CONF_OCPP_TARGET_UNRESOLVED):
        return None, "unresolved"
    resolution = resolve_target(hass, charge_control=config[CONF_CHARGE_CONTROL])
    return resolution.target, resolution.source or "unresolved"


def _stored_ocpp_target(config: Mapping[str, Any]) -> OcppConnectorTarget | None:
    """The connector target the config entry stores, or `None` when none is usable.

    Trusted only in the exact shape this integration writes (non-empty charge point id, positive
    integer connector); a half-written target is treated as absent, since a guessed connector cannot be
    told from a correct one.
    """
    charge_point_id = config.get(CONF_OCPP_CHARGE_POINT_ID)
    connector_id = config.get(CONF_OCPP_CONNECTOR_ID)
    if not isinstance(charge_point_id, str) or not charge_point_id:
        return None
    if isinstance(connector_id, bool) or not isinstance(connector_id, int):
        return None
    if connector_id < 1:
        return None
    return OcppConnectorTarget(charge_point_id, connector_id)


# Absolute safety bounds for any current treated as valid, independent of a current-limit entity's
# own min/max (which may narrow but never widen them).
ABSOLUTE_MIN_AMPS = 1
ABSOLUTE_MAX_AMPS = 80

# The stored record's key for a switched charger's learned current (`SwitchedCurrent.to_store`).
SWITCHED_CURRENT_STORE_KEY = "switched_current"

# Unit strings accepted for a current-limit entity. A missing or unknown unit is never
# assumed to be amperes (same rule as `site_capacity.classify_current`).
_AMPERE_UNITS = ("a", "amp", "amps", "ampere", "amperes")

#: How long a charge still running after a stop of ours is taken as that stop on its way, not as a charge
#: the charger began by itself (`ChargingController.self_started_charge`).
STOP_ACK_S: Final = 120.0
#: How long a stop sent is taken as the one on its way for any other off decision (`_stop_settling`): another path
#: deciding the same (a re-arm right after the last window's end, the regulator's next pass) sends nothing more, as
#: a charger that has ended the transaction rejects a second stop. Shorter than the retry of a stop that did not go
#: out (`STOP_RETRY_S`) and the person's hold's gap (`PERSON_HOLD_STOP_GAP_S`), so neither changes.
STOP_SETTLE_S: Final = 15.0
#: A charger turning to "the car finished" this long after a stop of ours (with no charge or start since) is that stop
#: landing (a Zaptec's `connected_finished`), not the car ending the charge (`_observe_finished`).
FINISHED_AFTER_STOP_S: Final = 300.0
#: An automatic stop that went out is looked at again this long after (`_async_stop_check_callback`): a charger still
#: charging then, never seen off since and with no start of ours after the stop, did not take it (an OCPP charger right
#: after Home Assistant's restart: its integration does not know the transaction yet, and takes the stop as done with
#: nothing sent). The decision is taken again, at most `STOP_CHECK_TRIES` times while the charge is never seen off.
STOP_CHECK_S: Final = STOP_ACK_S
STOP_CHECK_TRIES: Final = 3
#: What load balancing reckons a running charge at when nothing says what it asks for and no current is set or planned
#: (`ChargingController.balancing_current`): a common home charger's 16 A, capped by the current-limit entity's own
#: maximum. Reckoned at it, the charge is regulated (lowered to what the fuse allows) rather than left unregulated.
ASSUMED_CURRENT_A: Final = 16

#: Why a top-off ends (`_async_end_top_off`): the car stopped drawing by itself, its deadline came, the
#: car was unplugged, or the charge was turned off by other means.
TOP_OFF_FULL = "full"
TOP_OFF_DEADLINE = "deadline"
TOP_OFF_UNPLUGGED = "unplugged"
TOP_OFF_OFF = "off"


@dataclass(slots=True)
class ChargingPlan:
    """A charging period received from SpotNav."""

    start: str
    end: str
    amps: int
    phases: int = 3
    power_kw: float | None = None
    energy_kwh: float | None = None
    price_area: str | None = None
    unpriced: bool = False
    periods: list[dict[str, str]] | None = None
    # The target state of charge this charge must stop at, and which vehicle to read it
    # from. Both optional; absent means "no target": the charge ends with its window.
    target_soc_percent: float | None = None
    vehicle_id: str | None = None
    # A manual amount at least the room left in the battery: the car ends the charge when it is full,
    # so neither the delivered energy nor an estimate ends it first.
    to_vehicle_limit: bool = False
    # The departure this plan is for (an ISO instant), when it has one: a top-off past the last window
    # never runs beyond it (`top_off.py`).
    departure: str | None = None
    # What Auto built this plan from: identity, settings revision and price identity.
    # Internal metadata, never read out of a payload.
    auto_identity: str | None = None
    auto_settings_revision: int | None = None
    auto_price_identity: str | None = None

    @property
    def auto_owned(self) -> bool:
        """Whether Auto built this plan, from the identity it stamped on it."""
        return bool(self.auto_identity)

    @property
    def start_time(self) -> datetime:
        return _parse_datetime(self.start)

    @property
    def end_time(self) -> datetime:
        return _parse_datetime(self.end)

    @property
    def windows(self) -> list[tuple[datetime, datetime]]:
        if not self.periods:
            return [(self.start_time, self.end_time)]
        return [(_parse_datetime(item["start"]), _parse_datetime(item["end"])) for item in self.periods]


def _is_auto_identity(value: Any) -> bool:
    """A lowercase 32-hex application identity, exactly as this release writes it."""
    return (
        isinstance(value, str)
        and len(value) == 32
        and all(character in "0123456789abcdef" for character in value)
    )


def stored_plan(raw: Any) -> ChargingPlan | None:
    """A stored plan record as a plan, or `None` when it may not be trusted as one.

    Stored JSON is untrusted and the record carries ownership, so the policy is strict: a record whose
    metadata is partial, contradictory, unknown or mistyped is discarded, not repaired, because wrongly
    adopting one makes Auto defend a schedule it does not own. Shape and safety are checked too (ordered
    periods, each ending after it starts, timezone-aware instants, a whole-number current within
    bounds), so an invalid record never reaches timer arming. An expired plan is accepted: it is
    history, reported as `complete`.
    """
    if not isinstance(raw, dict):
        return None
    identity = raw.get("auto_identity")
    revision = raw.get("auto_settings_revision")
    price_identity = raw.get("auto_price_identity")
    if not _is_auto_identity(identity):
        return None
    if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
        return None
    if not isinstance(price_identity, str) or not price_identity or len(price_identity) > 512:
        return None
    try:
        plan = ChargingPlan(**raw)
    except TypeError:
        # Unknown keys: a shape this release did not write.
        return None
    try:
        windows = plan.windows
    except ValueError:
        return None
    if not windows or len(windows) > MAX_SCHEDULE_PERIODS:
        return None
    previous_end: datetime | None = None
    for start, end in windows:
        if end <= start:
            return None
        if previous_end is not None and start < previous_end:
            return None
        previous_end = end
    if isinstance(plan.amps, bool) or not isinstance(plan.amps, int):
        return None
    if not ABSOLUTE_MIN_AMPS <= plan.amps <= ABSOLUTE_MAX_AMPS:
        return None
    if plan.phases not in (1, 3):
        return None
    return plan


def _parse_datetime(value: str) -> datetime:
    parsed = dt_util.parse_datetime(value)
    if parsed is None or parsed.tzinfo is None:
        raise ValueError("Timestamp must include a time zone")
    return parsed


def _safe_float(value: Any) -> float | None:
    """`value` as a finite float, or `None`: missing, non-numeric, `NaN`/`inf`, a string that
    raises `OverflowError`, or a `bool` (never a current reading).
    """
    if value is None or isinstance(value, bool):
        return None
    try:
        parsed = float(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return parsed if math.isfinite(parsed) else None


def _validate_current_limit_state(state: State | None) -> int | None:
    """A current-limit entity's live state as validated whole amps, or `None`.

    The single source of truth for reading this entity. Accepted only when the entity exists and is not
    `unknown`/`unavailable`/empty, its unit is an explicit ampere unit, the state is a finite whole
    number (a fractional reading is rejected, never rounded), its parseable `min`/`max` attributes are
    respected, and the value is within `[ABSOLUTE_MIN_AMPS, ABSOLUTE_MAX_AMPS]`.
    """
    if state is None:
        return None
    if state.state in (STATE_UNKNOWN, STATE_UNAVAILABLE, "", None):
        return None
    unit = state.attributes.get("unit_of_measurement")
    if not unit or str(unit).strip().lower() not in _AMPERE_UNITS:
        return None
    value = _safe_float(state.state)
    if value is None:
        return None
    if value != int(value):
        return None
    amps = int(value)
    minimum = _safe_float(state.attributes.get("min"))
    maximum = _safe_float(state.attributes.get("max"))
    if minimum is not None and amps < minimum:
        return None
    if maximum is not None and amps > maximum:
        return None
    if not ABSOLUTE_MIN_AMPS <= amps <= ABSOLUTE_MAX_AMPS:
        return None
    return amps


#: The lowest current the card offers and a charger's range starts at (the J1772 pilot
#: floor), the fallback ceiling when the charger states none, and where a ceiling came from.
CURRENT_RANGE_MIN_A = 6
CURRENT_RANGE_DEFAULT_MAX_A = 32
CURRENT_RANGE_SOURCE_CURRENT_LIMIT = "current_limit"
CURRENT_RANGE_SOURCE_SESSION_LIMIT = "session_limit"
CURRENT_RANGE_SOURCE_STATION_MAXIMUM = "station_maximum"
CURRENT_RANGE_SOURCE_DEFAULT = "default"


async def power_start_retry_sleep(seconds: float) -> None:
    """The wait before a DC charger's session-start limit is written again (`_retry_power_start_write`); a test
    replaces it."""
    await asyncio.sleep(seconds)


def power_range(current: Any) -> dict[str, Any] | None:
    """`current_range` for a charger given a power (`sigenergy.PowerCurrent`), else `None`.

    Its bottom is the first whole ampere at or above the charger's lowest power (`PowerCurrent.min_a`: 2.17 A at
    400 V, so 3 A, 2.08 kW), not the 6 A pilot floor of an AC charger: the charging current a person sets is whole
    amperes in every transport, and every current at or above that one is a current the charger is written at. The
    top is never below the bottom."""
    from ..chargers.sigenergy import PowerCurrent  # noqa: PLC0415 - kept beside its only use

    if not isinstance(current, PowerCurrent):
        return None
    min_a = max(ABSOLUTE_MIN_AMPS, min(CURRENT_RANGE_MIN_A, math.ceil(current.min_a() - 1e-9)))
    maximum = current.max_a()
    if maximum is None:
        max_a, source = CURRENT_RANGE_DEFAULT_MAX_A, CURRENT_RANGE_SOURCE_DEFAULT
    else:
        max_a, source = max(min_a, min(int(ABSOLUTE_MAX_AMPS), maximum)), CURRENT_RANGE_SOURCE_CURRENT_LIMIT
    return {**current_range_dict(max_a, source), "min_a": min_a, "kw_per_a": round(current.kw_per_a(), 4)}


def current_range_dict(max_a: int, source: str) -> dict[str, Any]:
    """The dashboard's `current_range` block: `{min_a, max_a, source}`."""
    return {"min_a": CURRENT_RANGE_MIN_A, "max_a": max_a, "source": source}


def charger_current_range(
    hass: HomeAssistant,
    current_limit: str | None,
    controls: OcppCurrentControls | None,
    *,
    current_limit_none: bool = False,
) -> dict[str, Any]:
    """`ChargingController.current_range` from its parts: the lowest `max` stated by the current-limit
    number, the OCPP connector's session limit and the OCPP station maximum, else the everyday 32 A."""
    candidates: list[tuple[str | None, str]] = [(current_limit or None, CURRENT_RANGE_SOURCE_CURRENT_LIMIT)]
    if controls is not None:
        if not current_limit_none:
            candidates.append((controls.session_limit_entity, CURRENT_RANGE_SOURCE_SESSION_LIMIT))
        candidates.append((controls.station_maximum_entity, CURRENT_RANGE_SOURCE_STATION_MAXIMUM))
    lowest: tuple[int, str] | None = None
    for entity_id, source in candidates:
        if not entity_id:
            continue
        maximum = _charger_maximum_from_state(hass.states.get(entity_id))
        if maximum is not None and (lowest is None or maximum < lowest[0]):
            lowest = (maximum, source)
    if lowest is not None:
        return current_range_dict(*lowest)
    return current_range_dict(CURRENT_RANGE_DEFAULT_MAX_A, CURRENT_RANGE_SOURCE_DEFAULT)


def _charger_maximum_from_state(state: State | None) -> int | None:
    """The whole-amp ceiling a current entity states in its `max` attribute, or `None`.

    Same discipline as `_validate_current_limit_state` for the range (explicit ampere unit, finite,
    fractional maximum floored). The entity's value is not judged: an idle or unavailable entity still
    describes what it can be set to.
    """
    if state is None:
        return None
    unit = state.attributes.get("unit_of_measurement")
    if not unit or str(unit).strip().lower() not in _AMPERE_UNITS:
        return None
    maximum = _safe_float(state.attributes.get("max"))
    if maximum is None:
        return None
    amps = int(math.floor(maximum))
    if not CURRENT_RANGE_MIN_A <= amps <= ABSOLUTE_MAX_AMPS:
        return None
    return amps


def _optional_percent(value: Any) -> float | None:
    """A stored percent (0..100) or `None`: storage is untrusted, anything else reads as not known."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not 0.0 <= float(value) <= 100.0:
        return None
    return float(value)


def _validate_stored_amps(value: Any) -> int | float | None:
    """A value read back from storage as validated amps, or `None`: whole amps, or a DC charger's floor below the
    6 A of an AC charger, which need not be a whole ampere (`ChargingController.min_current_a`), kept to the
    hundredth. Any other fractional value is not one SpotNav writes, and is refused."""
    value = _safe_float(value)
    if value is None:
        return None
    if value != int(value) and not value < DEFAULT_MIN_CURRENT_A:
        return None
    amps: int | float = int(value) if value == int(value) else round(value, 2)
    if not ABSOLUTE_MIN_AMPS <= amps <= ABSOLUTE_MAX_AMPS:
        return None
    return amps


def _record_view(record: EndedRecord | None) -> CarEndedRecord:
    """The core's car-ended record as the controller reads it (`_car_ended`): nothing ended is all `None`."""
    if record is None:
        return CarEndedRecord(at=None, soc=None, vehicle=None, wait=None)
    wait = record.wait
    return CarEndedRecord(
        at=record.at,
        soc=record.soc,
        vehicle=record.vehicle,
        wait=None if wait is None else wait.to_dict(),
    )


def _carries_ownership_keys(saved: Any) -> bool:
    """Whether a stored record still carries any of the ownership keys a 2.x release wrote (`OWNERSHIP_KEYS`)."""
    return isinstance(saved, dict) and any(key in saved for key in OWNERSHIP_KEYS)


def _earlier_keys_newer(marks: Any) -> bool:
    """Whether an earlier build's order marks (`SESSION_ORDER_KEY`) say the ownership keys were written after its record."""
    if not isinstance(marks, dict):
        return False
    session, keys = marks.get("session"), marks.get("keys")
    if not all(isinstance(mark, int) and not isinstance(mark, bool) and mark >= 0 for mark in (session, keys)):
        return False
    return keys > session


def _ended_record(view: CarEndedRecord) -> EndedRecord | None:
    """The controller's car-ended record as the core's session keeps it (`None`: nothing ended; a car kept with no end,
    as today's fields keep it after a plug-in, is no record)."""
    if view.at is None:
        return None
    wait = view.wait
    return EndedRecord(
        at=view.at,
        soc=view.soc,
        vehicle=view.vehicle,
        wait=None
        if wait is None
        else CarEndedWait(target=float(wait["target"]), level=wait["level"], estimated=bool(wait["estimated"])),
    )


@dataclass(frozen=True, slots=True)
class ResolvedCurrent:
    """The best available answer to "what current is this charger about to use", with provenance.

    `source == "setpoint"` means the value came from the current-limit entity's live state, not from
    anything SpotNav requested; callers must never report it as an explicit request. `"assumed"` (only from
    `balancing_current`) is what load balancing reckons a running charge with neither at: never a request either.
    """

    amps: int | None
    source: Literal["requested", "setpoint", "assumed", "unknown"]


RESTORE_NOT_NEEDED = "not_needed"
RESTORE_RESTORED = "restored"
RESTORE_FAILED = "failed"
RESTORE_NO_AUTHORITATIVE_CURRENT = "no_authoritative_current"


#: What became of one regulator write (`ChargingController.async_apply_regulated_current`).
REGULATED_WROTE = "wrote"
#: Refused by the adapter's policy, nothing sent, and the fuse did not need it.
REGULATED_HELD = "held"
#: The fuse needed a lower current the adapter could not write in time: the charge was stopped.
REGULATED_STOPPED = "stopped"
#: The fuse needed a lower current and the stop for it did not pause the charge: the charger holds it at the 6 A
#: floor (a Peblar out of pauses), so that is what it draws.
REGULATED_FLOORED = "held_at_floor"
#: Why a write was held: a stop of the charge was on its way.
REGULATED_STOPPING = "stop_in_flight"
#: The controller has shut down: nothing more is sent to its charger.
REGULATED_SHUT_DOWN = "shut_down"


@dataclass(frozen=True, slots=True)
class RegulatedWrite:
    """The answer to one regulator write: what was done and why.

    `outcome` is `wrote`, `held`, `stopped` or `held_at_floor`; `code` is the adapter's stable outcome code (or
    `safety_stop`/`pause`); `written` says whether the current went out, so the caller can keep its
    damping state honest about what is really on the charger. `stop_sent` (for `stopped`) says whether a stop
    command went out in this call: one already on its way, or a charger already off, sends none.
    """

    outcome: str
    code: str
    written: bool
    stop_sent: bool = True


@dataclass(frozen=True, slots=True)
class CurrentRestore:
    """One charger's answer to `ChargingController.async_restore_current`."""

    outcome: str
    code: str | None
    from_a: int | None
    to_a: int | None


#: The core's owners as today's two owner fields (`charge_origin`, `plan_charge`): nobody's, and the charger's own
#: charge, are neither.
_CORE_OWNER_ORIGIN: Final = {
    "plan": ("plan_window", True),
    "top_off": ("plan_window", True),
    "person": ("manual", False),
    "solar": ("solar", False),
    "charge_now": ("other", False),
    "min_soc": ("min_soc", False),
}


def _report_kind(observed: bool | None) -> str | None:
    """The kind of a charger's report of its control, as the core names it (`None`: it said nothing to feed)."""
    if observed is True:
        return core_events.ChargerReportedOn.kind
    if observed is False:
        return core_events.ChargerReportedOff.kind
    return None


def store_key(entry_id: str) -> str:
    """The controller's own store (what it remembers across a restart): one file per charger entry."""
    return f"{DOMAIN}.{entry_id}"


async def async_remove_controller_store(hass: HomeAssistant, entry_id: str) -> None:
    """The charger entry is gone for good: forget what its controller kept."""
    await Store(hass, STORE_VERSION, store_key(entry_id)).async_remove()


class ChargingController:
    """Control one Home Assistant charger from SpotNav commands.

    A plan may carry a target state of charge, so the charge must also stop when the car reaches it
    (decision in `execution/target_stop.py`). The reading arrives as an injected callable; a controller
    built without one enforces nothing.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        config: dict[str, Any],
        *,
        soc_reader: Callable[[str | None], SocReading | None] | None = None,
        end_window_guard: Callable[[], bool] | None = None,
        vehicle_limit_reader: Callable[[str | None], float | None] | None = None,
        charger_power_entity_id: str | None = None,
    ) -> None:
        self.hass = hass
        self.entry_id = entry_id
        # Hybrid mode's one hook into window-end handling (see `set_end_window_guard` and
        # `_async_end_callback`); `None` is inert.
        self._end_window_guard = end_window_guard
        # The one hook that tells the hold of a charge that starts by itself outside a window (`self._hold`, below)
        # something else owns the charger.
        self._hold_guard: Callable[[], bool] | None = None
        # The execution boundary every automatic decision asks first (`set_automatic_gate`); `None`
        # (a controller without one) lets every decision act.
        self._automatic_gate: AutomaticGate | None = None
        # What the site lets a start give the car (`set_start_cap`); `None` means no cap applies.
        self._start_cap: Callable[[], float | None] | None = None
        # Where a capped start says how much it took, so another start on the site in the same tick is given
        # only what is left (`set_start_cap`); `None` when nothing is reserved.
        self._start_reserve: Callable[[float | None], None] | None = None
        # Where a current written outside the site's regulator is told to the site (`set_start_cap`), so its
        # damper and step guard measure the next decision against what is really on the charger.
        self._site_record: Callable[[float, str], None] | None = None
        # The site's hold of its chargers during a person's hardware test (`set_test_hold`): while it holds, no start
        # of any kind goes out, and the site is told of each one refused.
        self._test_hold: Callable[[], bool] | None = None
        self._test_hold_refused: Callable[[], None] | None = None
        self._last_connected: bool | None = None
        # The charge clock (`charging_seconds`): seconds counted while charging, and since when it runs.
        self._charge_clock_s = 0.0
        self._charge_clock_since: datetime | None = None
        #: When a vehicle was last seen plugged in (known unplugged, then known plugged in). Persisted: a
        #: charge counted per plug-in must not start counting again after a restart.
        self._plugged_in_at: datetime | None = None
        # Whether this controller saw that plug-in itself (a change from known unplugged), and when it first
        # knew of a car connected without seeing it arrive (the first connection known after a restart, or
        # one that became known later): what `plugged_in_since` and `plugged_in_for_count` answer from.
        self._plug_in_seen = False
        self._first_known_connected_at: datetime | None = None
        # The connection went unknown while a car was known connected (`_observe_connection`).
        self._connection_gap = False
        # Who is told about a plug-in or an unplug (`set_connection_handler`); it answers whether it
        # takes care of starting an open window itself (Auto replans first).
        self._connection_handler: Callable[[str], bool] | None = None
        # Who hears of a plug-in, an unplug, or the first connection known after a restart, with the
        # connection before it (`set_connection_observer`): the execution boundary, whose manual pause ends
        # with the plug-in session.
        self._connection_observer: Callable[[bool | None, bool], None] | None = None
        # The plan's charge in an open window, watched for the car ending it by itself (`_look_at_plan_charge`), and
        # who is told when it did: the car whose level is read, and whether it is full (`set_car_ended_observer`).
        self._plan_watch = PlanChargeWatch()
        self._plan_watch_cancel: Callable[[], None] | None = None
        self._car_ended_observer: Callable[[str | None, bool], None] | None = None
        # The car refusing the current the charger offers in a charge SpotNav runs (`execution/car_start.py`): since
        # when, and this plug-in's start of the charge in the car and notice (`_look_at_car_start`); who names the car
        # and its target outside the plan's charge (`set_car_start_target`).
        self._car_refusal = CarRefusalWatch()
        self._car_start = CarStartMemory()
        self._car_start_target: Callable[[], tuple[str | None, float | None]] | None = None
        # A notice told before this start of Home Assistant is looked for once, while the car is still connected
        # (`_restore_car_refuses`); never after an unplug seen here.
        self._car_refuses_restore_pending = True
        # Asks the car's integration for a fresh reading of a car (`set_reading_asker`); answers whether it could.
        self._reading_asker: Callable[[str | None], bool] | None = None
        # The car asked for a fresh reading because an estimate reached the target (`_confirm_estimate`), and the
        # timer that looks again when the wait for its answer is over. In memory: a restart asks again.
        self._estimate_check: EstimateCheck | None = None
        self._estimate_check_cancel: Callable[[], None] | None = None
        # While a plan is installed: the target stop record of the plan it replaces (`_install_locked`), so a new
        # plan the same stop already satisfies ends without a second completion (`_enforce_target_locked`).
        self._replaced_target_stop: dict[str, Any] | None = None
        # The look again at a charge a person's Stop holds off once the gap after the last stop is over (C7, the core's
        # `hold_stop_*`).
        self._person_hold_retry_cancel: Callable[[], None] | None = None
        # The task of such a stop: whether one is running (from its spawn), and when the last one ended. An observation
        # of this controller's own task, read as the fact `hold_stop_overdue` (`_hold_stop_overdue`).
        self._person_hold_task_running = False
        self._person_hold_task_ended_at: datetime | None = None
        # The stops under a person's Stop (`execution/person_hold.py`): it keeps its state here, above.
        from ..person_hold import PersonHold  # noqa: PLC0415 - it imports us

        self._person_hold = PersonHold(self)
        # Counts plug-in sessions that ended (an unplug, a first report of no car): a command's failure branch
        # that would put back what was held for a session compares it, so an unplug while the command was on
        # its way wins (`_session_unchanged`).
        self._session_generation = 0
        # The appointment at which an automatic stop the charger's control did not execute is decided again
        # (`_automatic_stop_locked`), or `None`.
        self._stop_retry_cancel: Callable[[], None] | None = None
        # The look at an automatic stop that went out (`STOP_CHECK_S`): its timer, the stop it is for, and how many
        # times the decision was taken again while the charge was never seen off.
        self._stop_check_cancel: Callable[[], None] | None = None
        self._stop_check_sent_at: datetime | None = None
        self._stop_check_what = "the stop"
        # Whether `balancing_current` said it reckons the running charge at an assumed current.
        self._assumed_told = False
        self._stop_check_tries = 0
        # A command not sent because the charger was not ready (`_owe`): since when, whether a start or stop decision
        # and whether a session's current is owed, and the watch that takes them up again once it is.
        self._owed_since: datetime | None = None
        # When the last wait ended, and the waits of the outage logged last (`OWED_OUTAGE_GAP_S`).
        self._owed_ended_at: datetime | None = None
        self._owed_waits = 0
        self._owed_command = False
        self._owed_current = False
        self._owed_settling = False
        self._owed_cancel: Callable[[], None] | None = None
        # A changed charging current the charger's write policy held back (`_apply_setting_current_locked`): owed, and
        # the appointment that writes it once the policy allows. In memory only: a restart's next start writes it.
        self._setting_write_owed = False
        self._setting_retry_cancel: Callable[[], None] | None = None
        # A window's start that has not taken is decided again (`START_RETRY_AFTER_S`): when the start was, the end of
        # the window it opened, how many retries went out, the appointment of the next, and a generation that a new
        # start or a cancel moves on (a retry decided under an older one sends nothing more). In memory only.
        self._start_retry_since: datetime | None = None
        self._start_retry_window_end: datetime | None = None
        self._start_retry_count = 0
        self._start_retry_generation = 0
        self._start_retry_cancel: Callable[[], None] | None = None
        self._start_retry_last: dict[str, Any] | None = None
        # The look at a charge load balancing stopped in an open window (`UNHELD_CHECK_S`): its appointment and how
        # many times it found a command of ours still on its way. In memory only.
        self._unheld_check_cancel: Callable[[], None] | None = None
        self._unheld_check_tries = 0
        # Whether the look found the charger still reading on and looked once more; and the end of the window whose
        # start it decided again (once per window). In memory only.
        self._unheld_check_relooked = False
        self._unheld_restart_window_end: datetime | None = None
        # A person's Stop as an older release stored it (`person_stopped`), read once at the restore for
        # the execution boundary to take over as its manual pause (`take_legacy_person_stop`).
        self._legacy_person_stopped = False
        # What the record last saved of the facts below that change outside a plan's own saves (a balancing
        # pause and the charge it held, the hold's session, who started the charge, the adapter's memory):
        # a change is saved soon (`_save_memory_soon`), so a restart does not forget it.
        self._saved_memory: tuple[Any, ...] | None = None
        # Solar's battery-credit back-off (`site/solar_surplus.py`): until when a charging battery is not
        # counted, and how long the next back-off is. Kept here, and persisted, so neither a restart nor a
        # rebuilt solar controller forgets it.
        self._credit_backoff_until: datetime | None = None
        self._credit_backoff_next_s: float | None = None
        # Solar's wait after a charge the car ended by itself (`car_stopped`, `vehicle_full`): a plain record
        # the solar coordinator writes and reads (`SolarExecutionCoordinator._keep_ended`), persisted for the
        # same reason as the back-off above. `None` when there is nothing to keep.
        self._solar_car_ended: dict[str, Any] | None = None
        # Whether `async_initialize` has restored the saved state: until then what this controller says
        # about a charge (its origin, a person's Stop) is not yet known.
        self._restored = False
        # Whether the plan's timers were armed once since the restore (`_reschedule_locked`): the restore arms only
        # what nothing armed before it (`async_initialize(arm=False)`, then a plan installed by the first calculation).
        self._armed = False
        # When this controller last sent a stop, until the charger is seen to stop: a charge still
        # running then is one being stopped, not one the charger began by itself.
        self._stop_sent_at: datetime | None = None
        # When the last stop went out, while it settles (`_stop_settling`): cleared by a start of ours sent after it
        # and by the charger seen charging again after it was seen not to. `_seen_charging` is the last report.
        self._stop_settle_since: datetime | None = None
        # Whether the charger's "the car finished" (`charger_connection.FINISHED`) came without a stop of ours behind
        # it, as seen when it began (`_observe_finished`); `None` while it does not say so, or since a restart.
        self._finished_by_car: bool | None = None
        # The plan (`_finished_key`) a window's start was already tried for while the car had finished, and the car's
        # level then: one try per plan, again when the car's level has dropped since (`_finished_repeat`).
        self._finished_tried: tuple[Any, ...] | None = None
        self._finished_tried_soc: float | None = None
        self._seen_charging: bool | None = None
        # Whether the last `_stop_locked` sent nothing because a stop of ours still settled.
        self._stop_settled = False
        # The plan whose end was last left to the car (`async_end_plan_need_met`), so that is said once per plan.
        self._left_to_car: ChargingPlan | None = None
        # A stop command on its way to the charger: the regulator writes no current meanwhile, since on
        # some chargers (Easee) a current written while the stop lands lifts it again.
        self._stop_in_flight = False
        # Load balancing's stop (`_regulated_stop`) between its decision and its result: the watches of a person's and
        # the plan's charge read the charger turned off then as balancing's pause, never as the car ending the charge.
        self._balancing_stop_in_flight = False
        # A start of ours on its way (`_start_locked`, from the moment the charge is SpotNav's until the start
        # returns): an observation of the command, not ownership. The hold counts such a charge SpotNav's
        # (`_spotnav_owned`) before the start's result gives the session its owner.
        self._start_in_flight = False
        # Shut down (`async_shutdown`): a regulator step that still holds this controller (the entry unloaded
        # while the step waited) sends the charger nothing more.
        self._shut_down = False
        # Set once the charger was handed back at its entry's disable (`retire_record`): nothing saves over the
        # record the hand-back left.
        self._record_retired = False
        # The owner as the two owner fields when readers were last told (`_notify`): a decision that changes it after
        # the feed's own `_notify` ran tells them again (`_owner_settled`).
        self._owner_told: tuple[str | None, bool] = (None, False)
        # A start (`start`) or a stop (`stop`) of ours that went out in the feed still open, whose result the core
        # decides at that feed's end. Until then the owner reads as that command makes it (the start's owner the core
        # awaits, nobody's after a stop), so what the feed tells its readers meanwhile (the site's regulator, the sun) is
        # not the owner before it, and a save meanwhile writes it so. An observation of the command in flight, as
        # `_start_in_flight`; cleared where the feed is over.
        self._command_unfed: str | None = None
        self.charge_control: str = config[CONF_CHARGE_CONTROL]
        # "None" in the card: no current entity, no current control and no automatic session-limit lookup.
        self.current_limit_none: bool = bool(config.get(CONF_CURRENT_LIMIT_NONE))
        self.current_limit: str | None = (
            None if self.current_limit_none else config.get(CONF_CURRENT_LIMIT) or None
        )
        # How this charger's current may be set. Absent or empty records the request without
        # applying it; the explicit opt-in is the only value that changes behaviour (see const.py).
        self.current_control: str = "" if self.current_limit_none else config.get(CONF_CURRENT_CONTROL) or ""
        # OCPP control identity: which connector of which charge point every OCPP write is about.
        self.ocpp_target: OcppConnectorTarget | None
        self.ocpp_target, self.ocpp_target_source = ocpp_target_of(hass, config)
        # `manual_kwh` delivered-energy accounting: the stored override if any, otherwise the same
        # connector's cumulative `Energy.Active.Import.Register` sensor, found through the
        # registries and the entity's key (`ocpp_identity.energy_register_entity_for`), never by
        # constructing an entity id.
        # A person's "none" (`CONF_ENERGY_REGISTER_NONE`) switches the automatic lookup off.
        self.energy_register_entity_id: str | None = config.get(CONF_ENERGY_REGISTER_ENTITY) or None
        if (
            self.energy_register_entity_id is None
            and self.ocpp_target is not None
            and not config.get(CONF_ENERGY_REGISTER_NONE)
        ):
            self.energy_register_entity_id = energy_register_entity_for(hass, self.ocpp_target)
        # A charger behind a smart plug: its power sensor. With no energy register of its own, SpotNav's
        # integrated-energy sensor (`sensor.py`) stands in for one once it exists.
        self.power_entity_id: str | None = config.get(CONF_POWER_ENTITY) or None
        self.idle_power_w: float = float(config.get(CONF_IDLE_POWER_W) or DEFAULT_IDLE_POWER_W)
        # The power sensor the integrated energy is counted from: the smart plug's, else, for a detected charger
        # whose integration has no lifetime register, the charger's own (`energy_register.charger_power_counted`).
        # The charger's own is read for nothing else: it is no smart plug.
        self.energy_power_entity_id: str | None = (
            None if self.energy_register_entity_id is not None else self.power_entity_id or charger_power_entity_id
        )
        self.energy_from_power: bool = self.energy_power_entity_id is not None
        if self.energy_from_power:
            self.energy_register_entity_id = er.async_get(hass).async_get_entity_id(
                "sensor", DOMAIN, integrated_energy_unique_id(entry_id)
            )
        # How this charger is started, stopped, read and given a current (`chargers/adapter.py`):
        # the OCPP `ChangeConfiguration` path and the generic switch are two of its parts. The
        # target is read through a getter, so the OCPP part always sees the controller's own.
        self.adapter: ChargerAdapter = build_adapter(
            hass,
            config,
            ocpp_target=lambda: self.ocpp_target,
            energy_entity_id=self.energy_register_entity_id,
        )
        # While a person's Stop holds and the charger's own reading says nothing, the car's plug sensor stands in for
        # it (`car_plug_fallback.py`): the controller arms it (`_watch_car_plug`), the adapter reads it.
        self._car_plug = CarPlugFallback(
            hass, vehicle=lambda: plan_vehicle(hass, entry_id), on_update=self._on_car_plug_update
        )
        self.adapter.connection_fallback = self._car_plug.reading
        self._car_plug_ticks = 0
        # The last connection stated came from the car's plug sensor, and the charger has said nothing since.
        self._plugged_by_car = False
        self.plan: ChargingPlan | None = None
        # How this controller reads a vehicle's state of charge, or `None` when it enforces no
        # target.
        self._soc_reader = soc_reader
        # The vehicle's own charge limit (`SocReader.vehicle_max_percent`), or `None` when unknown.
        self._vehicle_limit_reader = vehicle_limit_reader
        # The record of the last target stop, persisted with the plan (see `_async_save`).
        # Written only by the target-stop path.
        self._target_stop: dict[str, Any] | None = None
        # True from when a reached target is about to stop the charge until the stop completes.
        self._target_stopping = False
        # The last time a charge ended because its plan was done (`completion_record`). In memory only:
        # a restart is not a completion.
        self._completion: dict[str, Any] | None = None
        # While the car finishes a charge to its own limit past the plan's last window (`top_off.py`):
        # the latest it may run to (persisted, so a restart resumes or ends it), since when the car has
        # drawn nothing (in memory: a restart looks afresh), and the top-off's own timers.
        self._top_off_until: datetime | None = None
        self._top_off_idle_since: datetime | None = None
        self._top_off_cancels: list[Callable[[], None]] = []
        # The one state-change subscription, alive while a plan with a target is (see
        # `_async_reschedule`).
        self._state_listener_cancel: Callable[[], None] | None = None
        # The last amps SpotNav explicitly asked for; distinct from `plan.amps` (a manual start
        # with no schedule sets it too) and from `setpoint_current_a` (the entity's live value,
        # which can drift).
        self._requested_current_a: int | None = None
        # The current this charger draws when its current cannot be set, only switched on and off
        # (`execution/switched_current.py`): learned by the site from its readings, kept across a restart.
        self._switched = SwitchedCurrent()
        # The last start or stop command sent to the charge control, and when: a site step is learned only from an
        # edge SpotNav made (`SwitchedCurrent.begin_edge`).
        self._last_switch_command: tuple[str, datetime] | None = None
        # Whether the last start (`_start_locked`) was held back by load balancing for want of room below the floor:
        # what that start's result says (`balancing_held`), read where the start returns. Not ownership: an
        # observation of the start itself, so it reads the same whether or not the core keeps load balancing's memory.
        self._start_held_back = False
        # When a Start this controller accepted was sent to the charge control while the charger
        # has not reported it on yet, else `None`.
        self._start_sent_at: datetime | None = None
        # When (monotonic s) the charger was last read not drawing, by what only measures
        # (`solar_execution._held_idle_draw`): a dropout of its entities soon after still counts as nothing.
        self.idle_seen_at: float | None = None
        # The site's net grid power (W) when that dropout was first read (`_held_idle_draw`): a jump in the import
        # since ends the hold early (the charger may be charging on its own while it is away).
        self.idle_unread_grid_w: float | None = None
        # Who asked for the Start that was last accepted and when, for the charge session record.
        self._start_cause: tuple[str, datetime] | None = None
        #: A session start found its current's target unavailable (a number that exists only while
        #: a session runs): written once that target reports.
        self._start_write_pending = False
        # The vehicle-side observation (`charge_progress.py`): one passive value plus the grace
        # timer. Built with this controller as its host, hence a protocol rather than an import.
        self._charge_progress = ChargeProgressObserver(self)
        # The one state-change subscription the observation needs, armed for this controller's
        # life (see `_async_arm_progress_listener`).
        self._progress_listener_cancel: Callable[[], None] | None = None
        # What a running charge shows about the phases it uses (`planning/phases.py`), sampled on a timer.
        # (imported here: `planning/phases.py` reaches this module through `planning/first_run.py`)
        from ...planning.phases import PhaseObserver

        self._phase_observer = PhaseObserver()
        self._phase_timer_cancel: Callable[[], None] | None = None
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, store_key(entry_id))
        # Whether the charger's stopped state is one SpotNav made itself (a plan waiting, the sun, a balancing pause, a
        # target reached, the hold): only such a stop is undone when the charger is handed back
        # (`charger_handback.py`). Cleared by any start, a person's Stop or pause, and a charge or an "on" control seen
        # with no stop of ours on its way. Saved (`OWN_STOP_STORE_KEY`).
        self._own_stop = False
        # When load balancing last stopped this charger's charge because the charger would not take the lower current
        # yet (`safety_stop: rate_limited`): for that week each write keeps room free below the fuse
        # (`site/regulator.py` `rate_limit_margin_a`). Saved (`RATE_LIMITED_STOP_STORE_KEY`), only once there was one.
        self._rate_limited_stop_at: datetime | None = None
        # `_handback_facts` as last saved.
        self._saved_handback: tuple[Any, ...] | None = None
        self._timer_cancels: list[Callable[[], None]] = []
        self._listeners: set[Callable[[], None]] = set()
        # Who wants to know what Home Assistant reports for the charge control, as opposed to what
        # this integration asked for.
        self._charge_state_listeners: set[Callable[[], None]] = set()
        self._charge_state_cancel: Callable[[], None] | None = None
        # The one operation lock for the plan, its timers and its persisted record.
        self._lock = asyncio.Lock()
        # Serialises every `AssignedCurrent` read-modify-write (the site regulator's, a Start's and
        # the active-control restore's).
        self._assign_lock = asyncio.Lock()
        # The charge-ownership core's runner (`session_runner.py`), fed at every happening that may change who owns the
        # charge or which person intent holds: the car-ended facts the last decision read, and the sun's part of the
        # hold guard.
        self._core_car_facts: CarFacts = NO_CAR_FACTS
        self._core_unobserved = False
        self._solar_hold_probe: Callable[[], bool] | None = None
        # The charge control's last readable state, which the hold of a charge that starts by itself outside a window is
        # decided from (`window_hold.py`). The hold and its memory are the core's.
        self._hold = WindowHold()
        # Phase switching for solar (`phase_switching.py`): the charger's option (`CONF_PHASE_SWITCHING`, off unless its
        # entry data says true), what the switching of this plug-in has come to (persisted with the record), the timer
        # that gives up a switch the read-back never confirmed, and whether that was said in this plug-in.
        self._phase_switching_config: bool = config.get(CONF_PHASE_SWITCHING) is True
        self._phases = PhaseSwitchState()
        # The debug bundle's keeper of this charger's plug-ins (`set_debug_day`), `None` until setup gives it.
        self._debug_day: ChargerDay | None = None
        self._phase_confirm_cancel: Callable[[], None] | None = None
        self._phase_warned = False
        # Three phases were tried back once after switching was given up in this plug-in (`_restore_three_phases_locked`).
        self._phase_restore_tried = False
        self._core_report_verdict: frozenset[tuple[str, str]] | None = None
        # The manual pause the core decided for the plug-in or unplug being told (`core_connection_manual`).
        self._core_connection_manual: Any = ...
        self._core_hold_verdict: frozenset[tuple[str, str]] | None = None
        # The core's session as last saved (`SESSION_STORE_KEY`), and the debounced save of a change (`_persist_session`).
        # One writer: every save (`_async_save`) writes the record with the rest of the charger's state.
        self._session_saved: ChargeSession | None = None
        self._session_dirty_since: datetime | None = None
        # A Repairs issue when the core's decisions keep failing while it drives (`SessionRunner.failed`).
        self._failure_repairs = CoreFailureRepairs(hass, entry_id, self._repairs_name)
        self._runner = SessionRunner(
            persist=self._persist_session,
            settled=self._owner_settled,
            # What the core has seen per event kind, kept across restarts in a store of its own (read back at the
            # restore, removed with the entry).
            coverage=OwnershipCoverage(store=Store(hass, COVERAGE_STORE_VERSION, coverage_key(entry_id))),
            name=entry_id,
            on_failure=self._failure_repairs.failed,
            # The person intent the execution boundary keeps, which the session's must equal after the boundary wrote it.
            intent=self._boundary_intent,
        )

    # One read path for ownership. The charge session is the truth: the owner, load balancing's memory, the safety
    # hold, C7's stops, the car-ended record, the hold's memory and the known connection are read from it through these
    # accessors, in the shapes the controller reads them (`ownership_state.py`), and only the core's decisions change
    # them. `tests/test_ownership_access.py` keeps every other method off the session's fields.

    @property
    def _core_owner(self) -> tuple[str | None, bool]:
        """The session's owner as the two owner fields readers name (`_CORE_OWNER_ORIGIN`: nobody's
        and the charger's own are `(None, False)`); a start or a stop of ours that went out in the feed still open
        reads as the owner it makes (`core.ownership.owner_as_sent`)."""
        return _CORE_OWNER_ORIGIN.get(owner_as_sent(self._runner.session, self._command_unfed), (None, False))

    @property
    def _owner_origin(self) -> str | None:
        """Who started the charge that is running (`charge_origin`), or `None`: only the core's decisions change it (a
        start's result, a stop's, a report of the charger off, a hand-over with no command, a restart)."""
        return self._core_owner[0]

    @property
    def _is_plan_charge(self) -> bool:
        """Whether the charge that runs is the plan's: the session's owner is `plan` or `top_off`."""
        return self._core_owner[1]

    @property
    def _balancing(self) -> BalancingMemory:
        """Load balancing's memory: its pause was the last thing done, and the charge it holds back, whose was it
        (today's origin and plan flag of the core's owner, `_CORE_OWNER_ORIGIN`; nobody's is `(None, False)`). The
        core decides it (`BalancingPause`'s result, a start and its result, a stop's result, a plug-in, an unplug, a
        new plan, `BalancingDropped`, a restart)."""
        session = self._runner.session
        if not session.balancing_paused:
            return BalancingMemory(paused=False, charge=None)
        return BalancingMemory(paused=True, charge=_CORE_OWNER_ORIGIN.get(session.paused_origin or "", (None, False)))

    @property
    def _safety(self) -> SafetyHold:
        """The safety hold of the charge load balancing holds, and its last safety stop (`BalancingPause`'s result, a
        resume, a plug-in, an unplug)."""
        session = self._runner.session
        return SafetyHold(held=session.held_for_safety, stopped_at=session.safety_stopped_at)

    @property
    def _c7(self) -> PersonHoldStops:
        """C7: the stops of a charge the charger began by itself under a person's Stop (a report's or a timer's C7, the
        task's `Recheck` and its result, a person's Stop or Start, a plug-in, an unplug)."""
        session = self._runner.session
        return PersonHoldStops(
            stop_pending=session.hold_stop_pending,
            stop_times=list(session.hold_stop_times),
            tried_at=session.hold_tried_at,
            gave_up=session.hold_gave_up,
        )

    @property
    def _car_ended(self) -> CarEndedRecord:
        """The car-ended record of this plug-in (`CarEnded`, `CarLevelRead`, a plug-in, an unplug, a person's Start, a
        restart)."""
        return _record_view(self._runner.session.car_ended)

    @property
    def _hold_state(self) -> HoldState:
        """The hold's memory (`held`, `overridden`: a report's hold or override, the re-arm's stop and its result, a
        window's start, a plug-in, an unplug), and whether the charge is SpotNav's (`_spotnav_owned`)."""
        session = self._runner.session
        return HoldState(held=session.held, overridden=session.overridden, owned=self._spotnav_owned())

    def _spotnav_owned(self) -> bool:
        """Whether the charge is SpotNav's, as the hold reads it: the session's owner is one of SpotNav's or a start of
        SpotNav's for one awaits its result (`core.ownership.spotnav_owned`), or a start of ours is on its way and its
        result not fed yet."""
        return spotnav_owned(self._runner.session) or self._start_in_flight

    @property
    def _plugged(self) -> bool | None:
        """The last connection the charger reported in so many words: a plug-in or an unplug is decided where its
        feed begins (`PlugIn`, `Unplug`), and a restart clears it."""
        return self._runner.session.plugged

    def _repairs_name(self) -> str:
        """What a Repairs issue calls this charger: its entry's title, read when the issue is raised."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        return entry.title if entry is not None and entry.title else self.entry_id

    async def async_initialize(self, *, arm: bool = True) -> None:
        """Restore a saved schedule and requested-current memory, and resume.

        `arm=False` restores the record only, with no timer armed and nothing decided about the restored plan: what
        Home Assistant's setup does before the first calculation, so the calculation reconciles with the plan and the
        charge as they were (never with an empty controller, whose plan installed then would also be saved over the
        record before it was read). A later call arms it, once; a plan installed meanwhile was armed by its install."""
        async with self._lock:
            await self._initialize_locked(arm=arm)

    async def _initialize_locked(self, *, arm: bool = True) -> None:
        """The restore itself, with the operation lock held.

        The target-stop record is restored too: it explains why a finished charge ended, and a restart must
        not erase it.
        """
        if not self._restored:
            try:
                await self._restore_locked()
            finally:
                self._restored = True
        if arm and not self._armed:
            await self._reschedule_locked()

    @property
    def restored(self) -> bool:
        """Whether the saved state has been restored (`async_initialize`)."""
        return self._restored

    async def _restore_locked(self) -> None:
        # The restored plan is armed afresh, whatever was armed before the record was read.
        self._armed = False
        # The coverage tally first: from the store's read to the restart below nothing awaits, so no reader sees
        # ownership half restored.
        await self._runner.coverage.async_load(await self._integration_version())
        saved = await self._store.async_load()
        # The core's own record is the truth. The ownership keys a 2.x release kept are read only to migrate
        # (`migrate_from_keys`): no record, one it cannot read, or an earlier build's saying the keys were written after
        # it (`_stored_session`).
        stored, migrate = self._stored_session(saved)
        # What the charger carried before SpotNav first wrote it: still to be read for a new charger, unknown for one
        # whose record is older than this reading (SpotNav may have written to it already).
        self.adapter.pre_current = PreSpotnavCurrent.from_store(
            saved.get(PRE_SPOTNAV_CURRENT_STORE_KEY) if isinstance(saved, dict) else None,
            record_exists=bool(saved),
        )
        self.adapter.pre_current_recorded = self._async_save_quietly
        if saved:
            if saved.get("plan"):
                # Never a plain `ChargingPlan(**record)`: the record carries ownership, so it goes
                # through the strict reader (`stored_plan`).
                plan = stored_plan(saved["plan"])
                if plan is None:
                    _LOGGER.warning("Discarding invalid saved SpotNav charging plan")
                else:
                    self.plan = plan
            self._legacy_person_stopped = saved.get("person_stopped") is True
            backoff = saved.get("solar_credit_backoff")
            if isinstance(backoff, dict):
                until = backoff.get("until")
                parsed_until = dt_util.parse_datetime(until) if isinstance(until, str) else None
                self._credit_backoff_until = (
                    parsed_until if parsed_until is not None and parsed_until.tzinfo is not None else None
                )
                next_s = backoff.get("next_s")
                self._credit_backoff_next_s = (
                    float(next_s) if isinstance(next_s, (int, float)) and not isinstance(next_s, bool) and next_s > 0
                    else None
                )
            car_ended = saved.get("solar_car_ended")
            # Storage is untrusted: the coordinator decodes each field again; only the shape is checked here.
            self._solar_car_ended = dict(car_ended) if isinstance(car_ended, dict) else None
            plugged = saved.get("plugged_in_at")
            parsed = dt_util.parse_datetime(plugged) if isinstance(plugged, str) else None
            self._plugged_in_at = parsed if parsed is not None and parsed.tzinfo is not None else None
            raw_requested = saved.get("requested_current_a")
            validated_requested = _validate_stored_amps(raw_requested)
            if raw_requested is not None and validated_requested is None:
                _LOGGER.warning(
                    "Discarding invalid saved SpotNav requested current: %r", raw_requested
                )
            self._requested_current_a = validated_requested
            raw_target_stop = saved.get("target_stop")
            if isinstance(raw_target_stop, dict):
                self._target_stop = raw_target_stop
            elif raw_target_stop is not None:
                # Storage is untrusted: a record of another shape is dropped, not reported as fact.
                _LOGGER.warning(
                    "Discarding invalid saved SpotNav target stop record: %r", raw_target_stop
                )
            raw_top_off = saved.get("top_off_until")
            parsed_top_off = dt_util.parse_datetime(raw_top_off) if isinstance(raw_top_off, str) else None
            self._top_off_until = (
                parsed_top_off if parsed_top_off is not None and parsed_top_off.tzinfo is not None else None
            )
            self.adapter.restore_memory(saved.get("adapter_memory"))
            self._own_stop = own_stop_from_record(saved)
            raw_stop = saved.get(RATE_LIMITED_STOP_STORE_KEY)
            parsed_stop = dt_util.parse_datetime(raw_stop) if isinstance(raw_stop, str) else None
            self._rate_limited_stop_at = parsed_stop if parsed_stop is not None and parsed_stop.tzinfo is not None else None
            # Forced to one phase by us before the restart: kept, until the charger's read-back says otherwise
            # (`reconcile_phases`).
            self._phases = PhaseSwitchState.from_store(saved.get(PHASE_SWITCHING_STORE_KEY))
            self._switched = SwitchedCurrent.from_store(saved.get(SWITCHED_CURRENT_STORE_KEY))
        session = (
            migrate_from_keys(saved or {}) if stored is None else self._car_ended_from_keys(saved, stored)
        )
        # The core's session is what was read back, with the person intent the execution boundary keeps (the card shows
        # it and the gate reads it) and whether the charger charges by itself, which is seen now, not stored.
        manual, span = self._boundary_intent()
        session = session.with_changes(manual=manual, span_pause=span)
        if session.owner in (OWNER_NONE, OWNER_CHARGER_SELF):
            session = session.with_changes(
                owner=legacy_owner(
                    origin=None,
                    top_off=False,
                    charging=self.charging,
                    start_pending=self._core_start_pending(),
                    stop_recent=self._core_stop_recent(),
                )
            )
        self._runner.restart(
            core_events.Restart(legacy_person_stop=self._legacy_person_stopped and self._automatic_gate is not None),
            session,
        )
        # Readers are told the owner the restart read back with everything else at the first `_notify`.
        self._owner_told = self._core_owner
        self._session_saved = stored
        self._saved_memory = self._memory_signature()
        self._saved_handback = self._handback_facts()
        if migrate or _carries_ownership_keys(saved):
            # Migrated from the ownership keys once (the core's own record is written now), or a 2.x record that still
            # carries them beside its own: written again at once in this release's shape, without them.
            await self._async_save_quietly()
        # Armed for the controller's whole life, not only while a plan is: a manual Start has no
        # plan, and a scheduled one is observed from acceptance.
        self._async_arm_progress_listener()

    def _boundary_intent(self) -> tuple[Any, str | None]:
        """The person intent the execution boundary keeps (`PauseIntent`), or a person's Stop an older release stored
        that the boundary has not taken over yet, as the session's `manual` and `span_pause`."""
        gate = self._automatic_gate
        pause = None
        if gate is not None:
            try:
                pause = getattr(gate, "pause_intent", None)
            except Exception:  # noqa: BLE001 - an unreadable pause is read as none
                _LOGGER.debug("boundary_intent: ignored failure (an unreadable pause is read as none)", exc_info=True)
                pause = None
        return legacy_intent(pause, gate is not None and self._legacy_person_stopped)

    @property
    def requested_current_a(self) -> int | None:
        """The last amps SpotNav explicitly asked this charger to use (manual start, schedule
        start callback, or, when nothing else is known, the current-limit entity's live value; see
        `async_start`). `None` means unknown and is never presented as a measured current.
        """
        return self._requested_current_a

    @property
    def setpoint_current_a(self) -> int | None:
        """The current-limit entity's configured value, read live: independent of what SpotNav
        last asked for and never a measured charging current. `None` if no entity is configured or
        its state is unusable (see `_validate_current_limit_state`).
        """
        return self._current_limit_entity_value()

    @callback
    def use_found_energy_register(self, entity_id: str) -> None:
        """A lifetime register found after setup (`energy_register.async_watch_for_register`) is this
        charger's register from now on. Whatever counts with it starts from its first reading: a session
        or a requested-energy count begun without a register is never credited with energy from before.
        """
        if self.energy_register_entity_id == entity_id:
            return
        # A register of the charger's own replaces the energy counted from its power.
        self.energy_from_power = False
        self.energy_power_entity_id = None
        self.energy_register_entity_id = entity_id
        self.adapter.energy_entity_id = entity_id
        if self.plan is not None and self.plan.target_soc_percent is not None:
            # The stopping estimate moves with the register: watch it beside the reading.
            self._async_arm_target_listener()

    def energy_count(self) -> dict[str, Any]:
        """What the delivered energy is counted with: `source` is `register` (an energy register, the charger's own
        or one chosen), `smart_plug_power` or `charger_power` (energy integrated from that power sensor), or `none`;
        with the register read and the power sensor integrated, as entity ids."""
        if self.energy_from_power:
            source = "smart_plug_power" if self.power_entity_id is not None else "charger_power"
        else:
            source = "register" if self.energy_register_entity_id is not None else "none"
        return {
            "source": source,
            "register": self.energy_register_entity_id,
            "power": self.energy_power_entity_id if self.energy_from_power else None,
        }

    def energy_count_reports(self) -> bool:
        """Whether the delivered energy count can move: a register, or a power sensor that reports a power now (one
        that never reports integrates nothing, so it ends no charge)."""
        return not self.energy_from_power or read_power_w(self.hass, self.energy_power_entity_id) is not None

    @callback
    def set_integrated_energy_entity(self, entity_id: str) -> None:
        """The integrated-energy sensor was added: it is this charger's energy register, unless the
        person set one (then it is only an extra sensor and nothing reads it as the register).
        """
        if not self.energy_from_power:
            return
        self.energy_register_entity_id = entity_id
        self.adapter.energy_entity_id = entity_id

    @property
    def charge_progress(self) -> ChargeProgress:
        """What is known about whether the vehicle is taking the charge (`charge_progress.py`).

        Recomputed from current facts at every observation point, never derived by a caller.
        """
        return self._charge_progress.progress

    @property
    def charge_expected_now(self) -> bool:
        """Whether SpotNav expects this charger to be charging now: the charge control reports
        itself on (an accepted manual or scheduled Start), or the installed plan covers this
        instant. A plan whose stored instants cannot be read answers `False` rather than raising.
        """
        if self._control_on or self.top_off_until is not None:
            return True
        plan = self.plan
        if plan is None:
            return False
        try:
            windows = plan.windows
        except ValueError:
            return False
        now = dt_util.utcnow()
        return any(start <= now < end for start, end in windows)

    @property
    def plan_expects_charge(self) -> bool:
        """Whether the installed plan expects this charger to be charging now, so a charge that is not
        running is a surprise: a window of the plan is open, nothing else owns the charger (a pause,
        solar), Auto is not paused (a person's Start or Stop pauses it), the car has not ended the charge
        in this window, load balancing has not paused the charge, the target is not being stopped for, the
        plan is not superseded by a wait (`_superseded_holds_start`), and the vehicle is not known to be unplugged.
        """
        return (
            self.plan_window_active_now
            and not self._target_stopping
            and not self._balancing.paused
            and not self._hold_blocked()
            and self._automatic_permitted(AUTOMATIC_START)
            and not self._superseded_holds_start()
            and not self._car_ended_holds_window()
            and self.adapter.vehicle_connected() is not False
        )

    @property
    def completion_record(self) -> dict[str, Any] | None:
        """The last charge that ended because its plan was done, or `None`: `at` (ISO instant),
        `reason` (`target` reached, requested `energy` delivered, `plan_done`: the plan's last window, or
        the top-off after it, ended while it charged, or `vehicle_full`: the car stopped drawing by itself
        during the top-off) and, for a target, `target_soc_percent` and `soc_percent`.
        """
        return self._completion

    def _record_completion(self, reason: str, **facts: Any) -> None:
        self._completion = {"at": dt_util.utcnow().isoformat(), "reason": reason, **facts}

    @property
    def start_pending(self) -> bool:
        """Whether an accepted Start is still awaiting the charger's acknowledgement.

        Bounded: after `START_ACK_TIMEOUT_S` it is `False` again, since an unanswered command differs from
        a started charge the car is not taking. Reading clears the record once the charge control reports
        itself on.
        """
        sent_at = self._start_sent_at
        if sent_at is None:
            return False
        if self.charging or self.adapter.held_by_charger():
            # Answered: charging, or the charger says its own scheduler holds the charge.
            self._start_sent_at = None
            return False
        return (dt_util.utcnow() - sent_at).total_seconds() < START_ACK_TIMEOUT_S

    @property
    def held_by_charger(self) -> bool:
        """Whether the charger's own scheduler or load balancer holds the charge."""
        return self.adapter.held_by_charger()

    @property
    def circuit_limit_a(self) -> float | None:
        """A limit outside SpotNav's reach that caps the charger below what SpotNav set (Easee's circuit dynamic
        limit), `None` when none is read or it does not cap. Read only."""
        return self.adapter.circuit_limit_a()

    def connection(self) -> tuple[str, str | None]:
        """The charger's connection state and the entity it came from (`charger_connection.py`)."""
        return self.adapter.connection()

    @property
    def states_unreported(self) -> bool:
        """Whether the charger has not yet reported anything usable: its status sensor (when one is
        configured) is missing, unavailable or unknown, and so is its charge control. Right after a
        restart this is every charger, and the card then says it is starting up rather than "off".
        """
        if self.adapter.status_readable():
            return False
        state = self.hass.states.get(self.charge_control)
        return state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)

    @property
    def charger_disabled(self) -> bool:
        """Whether the charger's own enable switch is off (Easee's `is_enabled`): it cannot start while
        it is, and SpotNav never writes that switch on its own (only a person's "Turn on" does).
        """
        return charger_is_disabled(self.hass, self.charge_control, self.adapter.platform)

    @property
    def charger_conflicts(self) -> list[FixableConflict]:
        """The charger's own modes that work against SpotNav now, and its own enable switch when it is off,
        each with the one write that would end it (`charger_entities.charger_conflicts`). Read, never written.
        """
        return charger_conflicts(self.hass, self.charge_control, self.adapter.platform)

    @property
    def charge_progress_subject(self) -> str:
        """The observation's subject: this connector, plan and charge control."""
        target = self.ocpp_target
        connected = "none" if target is None else f"{target.devid}:{target.connector_id}"
        plan = self.plan
        identity = "none" if plan is None else f"{plan.start}|{plan.end}|{plan.amps}"
        return f"{self.entry_id}|{self.charge_control}|{connected}|{identity}"

    def charge_progress_facts(self) -> ChargeProgressFacts:
        """One captured instant for the vehicle-side observation (`charge_progress.py`).

        Synchronous, read-only, and the only place those entity states are read: the connector's status
        sensor and current-import main state for the connector the target names (never the station-wide
        ceiling), this controller's expectation, and whether a Start is unanswered.
        """
        target = self.ocpp_target
        status: str | None = None
        current: float | None = None
        if target is None and not self.adapter.is_ocpp:
            # A charger that is not OCPP: the adapter's status sensor and measured current.
            status = self.adapter.progress_status()
            current = self.adapter.measured_current_a()
        if target is not None:
            states = self.hass.states
            status = connector_status(
                states.get(
                    connector_sensor_entity_id(self.hass, target, STATUS_CONNECTOR_KEY)
                )
            )
            current = connector_current(
                states.get(
                    connector_sensor_entity_id(self.hass, target, CURRENT_IMPORT_KEY)
                )
            )
        # A charger with a power sensor and no status sensor is judged by its power.
        power_mode = (
            target is None
            and not self.adapter.is_ocpp
            and not self.adapter.status_entity_id
            and self.power_entity_id is not None
        )
        return ChargeProgressFacts(
            expected=self.charge_expected_now,
            start_pending=self.start_pending,
            connector_status=status,
            current_import_a=current,
            subject=self.charge_progress_subject,
            power_mode=power_mode,
            power_w=read_power_w(self.hass, self.power_entity_id) if power_mode else None,
            idle_power_w=self.idle_power_w,
        )

    def measured_current_a(self) -> float | None:
        """The current the charger itself measures now, in A (its highest phase), or `None`.

        An OCPP connector's current-import main state for the connector the target names; else the
        adapter's measured-current sensors (`charger_profiles.current_sensor_keys`). Read-only; a
        setpoint is never a measurement.
        """
        target = self.ocpp_target
        if target is not None:
            return connector_current(
                self.hass.states.get(connector_sensor_entity_id(self.hass, target, CURRENT_IMPORT_KEY))
            )
        if self.adapter.is_ocpp:
            return None
        return self.adapter.measured_current_a()

    def measured_power_w(self) -> float | None:
        """The power a smart plug's power sensor measures now, in W, or `None` without one."""
        return read_power_w(self.hass, self.power_entity_id)

    @callback
    def charge_progress_changed(self) -> None:
        """The observation's grace period expired: tell the readers."""
        self._notify()

    @callback
    def _async_progress_state_changed(self, event: Any = None) -> None:
        """A watched fact reported: decide the diagnostic again, and tell readers if it moved.

        A charger that forgets its current limit on plug-in or reboot is told it again.
        """
        self._tick_charge_clock()
        self._observe_charging_again()
        if self._start_retry_since is not None and self.charging:
            # The window's start took: nothing is sent again.
            self._cancel_start_retry()
        self._maybe_resend_current(event)
        self._maybe_write_after_start(event)
        self._observe_connection()
        self._observe_finished()
        self._top_off_tick()
        self._observe_own_stop()
        # The hold's memory before the report: the core decides the report at once.
        before = self._hold_state
        report = self._core_report_begin()
        try:
            # Seen off with no Start of ours on its way, the charge is nobody's any more: the core decided it where the
            # feed began, and readers are told once the feed is over (`_owner_settled`).
            changed = self._observe_hold(before)
            self._observe_person_hold()
            if self._charge_progress.evaluate() or changed:
                self._notify()
        finally:
            self._core_report_end(report)

    def _observe_charging_again(self) -> None:
        """A charger seen charging after it was seen not to: a stop sent before is no longer the one on its way, and
        a target's stop no longer describes the charger (one still reporting the charge while a stop of ours settles
        is that stop on its way)."""
        charging = self.charging
        if charging and self._seen_charging is not True and not self._stop_settling():
            self._end_target_stop(LAPSE_CHARGING)
        if charging and self._seen_charging is False:
            self._stop_settle_since = None
        if not charging:
            # Seen off: a stop of ours landed (or the charge ended anyway); nothing is left to look at again.
            self._cancel_stop_check(reset=True)
        self._seen_charging = charging

    def _handback_facts(self) -> tuple[Any, ...]:
        """What the charger's hand-back reads from the record (`charger_handback.py`), as one comparable value."""
        pre = self.adapter.pre_current
        return (self._own_stop, None if pre is None else (pre.recorded, pre.amps))

    async def _async_save_handback_facts(self) -> None:
        """At a shutdown or Home Assistant's stop: save the record when what the hand-back reads changed since the last
        save, so a charger removed right after (its unload saves, then the removal reads) is handed back as it was."""
        if self._restored and self._handback_facts() != self._saved_handback:
            await self._async_save_quietly()

    def _set_own_stop(self, own: bool) -> None:
        """Whether the charger's stopped state is SpotNav's own (`_own_stop`), saved soon when it changes."""
        if self._own_stop != own:
            self._own_stop = own
            self._save_memory_soon()

    def note_person_stop(self) -> None:
        """A person stopped or paused the charger (the card, the app, a button) even where no stop was sent: what
        stops it now is theirs, never undone when the charger is handed back."""
        self._set_own_stop(False)

    def _observe_own_stop(self) -> None:
        """A charge or an "on" control seen while no stop of ours is on its way: something started the charger, so
        its stopped state is no longer SpotNav's own; a stop by anyone else after that is theirs. While a stop of
        ours settles, the charger still showing the charge is that stop not landed yet."""
        if not self._own_stop or self._stop_in_flight or self._stop_settling():
            return
        if self.charging or self._control_observation is True:
            self._set_own_stop(False)

    def _stop_settling(self) -> bool:
        """Whether a stop of ours went out less than `STOP_SETTLE_S` ago and nothing has started the charge since
        (a start of ours, the charger seen charging again): another stop now is the same off decision."""
        since = self._stop_settle_since
        if since is None:
            return False
        elapsed = (dt_util.utcnow() - since).total_seconds()
        return 0 <= elapsed < STOP_SETTLE_S

    def _charge_clock_running(self) -> bool:
        """Whether the charge clock runs: the charger charges or its control is on, or this cannot be
        told (an unreadable control, a charger with no status and a control that says nothing, such as a
        button pair). Lenient on purpose: the clock only bounds what an energy register may count."""
        if self._control_on or self._control_observation is None:
            return True
        return not self.adapter.status_readable() and self.adapter.enabled_state() is None

    def _tick_charge_clock(self) -> None:
        """Advance the charge clock: the seconds the charge control has been on (or the charger charging)
        since this controller started, observed at every report and every command."""
        now = dt_util.utcnow()
        since = self._charge_clock_since
        if since is not None and now > since:
            self._charge_clock_s += (now - since).total_seconds()
        self._charge_clock_since = now if self._charge_clock_running() else None

    def charging_seconds(self) -> float:
        """How long the charger has been, or may have been, charging since this controller started
        (`_charge_clock_running`).
        Only differences mean anything: what an energy register may have counted between two readings
        is bounded by the charging time between them (`planning/auto_controller.advance_register`)."""
        self._tick_charge_clock()
        return self._charge_clock_s

    def _observe_finished(self) -> None:
        """Whether the car finished the charge itself: the charger turning to `FINISHED` while the charger's stopped
        state is not SpotNav's own (`_own_stop`, kept across a restart; a stop on a slow cloud may land long after it was
        sent) and no stop of ours is on its way or just went out. Kept while it says so, also through a stop of ours
        sent later (a window's end: an Easee stays `completed`)."""
        connection = self.adapter.connection()[0]
        if connection in (CONNECTION_DISCONNECTED, CONNECTION_CHARGING) or self.charging:
            # Unplugged, or a charge seen: the plan's one try is spent on something else now. A charger that only
            # leaves its finished state for a moment after a try's start (an Easee's `awaiting_start`) keeps it.
            self._finished_tried = self._finished_tried_soc = None
        if connection != CONNECTION_FINISHED:
            self._finished_by_car = None
        elif self._finished_by_car is None:
            since = self._stop_settle_since
            ours = (
                self._stop_in_flight
                or self._own_stop
                or (since is not None and 0 <= (dt_util.utcnow() - since).total_seconds() < FINISHED_AFTER_STOP_S)
            )
            self._finished_by_car = not ours

    def _car_finished(self) -> bool:
        """The charger says the car finished and no stop of SpotNav's made it so (`_observe_finished`)."""
        if self.adapter.connection()[0] != CONNECTION_FINISHED:
            return False
        return self._finished_by_car if self._finished_by_car is not None else not self._own_stop

    def _finished_key(self) -> tuple[Any, ...] | None:
        """What makes a plan another one for a car that finished: its car, target, charge to the car's limit and
        departure. A plan made again for the same (new prices) is the same."""
        plan = self.plan
        if plan is None:
            return None
        departure = None
        if plan.departure:
            try:
                departure = _parse_datetime(plan.departure).astimezone(UTC)
            except ValueError:
                departure = plan.departure
        return (plan.vehicle_id, plan.target_soc_percent, plan.to_vehicle_limit, departure)

    def _finished_soc(self) -> float | None:
        plan = self.plan
        if plan is None or self._soc_reader is None:
            return None
        try:
            reading = self._soc_reader(plan.vehicle_id)
        except Exception:  # noqa: BLE001 - an unreadable car is a level not known
            return None
        return None if reading is None else reading.soc_percent

    def _finished_repeat(self) -> bool:
        """Whether a window's start would only repeat one already tried while the car had finished by itself: the
        same plan (`_finished_key`; a raised target, another car or departure is a new one, tried once), and the car's
        level not `SOC_DROP_PCT` below the one at that try (its need did not grow). A car the charger says finished may
        have stopped at its own lower limit, or the charger's side may have ended it: one try per plan finds out."""
        if not self._car_finished() or self._finished_tried is None or self._finished_tried != self._finished_key():
            return False
        level, tried = self._finished_soc(), self._finished_tried_soc
        return not (level is not None and tried is not None and level <= tried - SOC_DROP_PCT)

    def _note_finished_try(self) -> None:
        """A window's start went out to a car that finished by itself (read before the start): the one try for this
        plan."""
        self._finished_tried = self._finished_key()
        self._finished_tried_soc = self._finished_soc()

    def _observe_connection(self) -> None:
        """Notice a plug-in or an unplug: a change between two connection states the charger reported.

        A plug-in is remembered (`plugged_in_at`) and handed to the connection handler, which replans; a
        plug-in inside an open window of the installed plan starts that window now unless the handler
        takes care of it (`async_start_on_plug_in`).
        """
        own = self._watch_car_plug()
        connected = self.adapter.vehicle_connected()
        # The car's own plug sensor said it, in place of a charger that could not (`car_plug_fallback.py`).
        source = SOURCE_CAR_PLUG if connected is not None and own is None and self._car_plug.armed else None
        if connected is None:
            if self._plugged is True:
                # Nobody watches the connection now (a charger offline, a cloud outage): a car may leave and
                # another arrive unseen. The plug-in stays known for everything else, but not as one watched
                # throughout (`plugged_in_since`), and a car connected after it counts as one found connected
                # (`plugged_in_for_count`), as after a restart.
                self._plug_in_seen = False
                self._first_known_connected_at = None
                self._connection_gap = True
            return
        previous = self._plugged
        by_car = self._plugged_by_car
        if own is not None:
            # The charger's own word: the last connection is no longer the car's sensor's from here on.
            self._plugged_by_car = False
        if self._connection_gap:
            self._connection_gap = False
            if connected and previous is True:
                self._first_known_connected_at = dt_util.utcnow()
        if previous == connected:
            return
        if source is None and by_car:
            # The charger speaks again after the car's sensor stood in for it: what it says is the first connection
            # it states, as after a restart, not a change of its own (a person's Start may have turned on a connector
            # whose car was plugged in again before the car's sensor said so: that Start is not this plug-in's end).
            previous = None
        # Read before the feed begins: the core decides the plug-in or the unplug there.
        had_car_ended = self._car_ended.at is not None
        if source is not None:
            self._car_plug.note(connected)
            self._plugged_by_car = True
            _LOGGER.info(
                "SpotNav charger %s: the car's plug sensor says it was %s while the charger cannot tell",
                self.entry_id,
                "plugged in" if connected else "unplugged",
            )
        event = (
            core_events.PlugIn(previous=previous, source=source)
            if connected
            else core_events.Unplug(previous=previous, source=source)
        )
        token = self._runner.begin(early=event)
        try:
            self._connection_changed(previous, connected, had_car_ended=had_car_ended)
        finally:
            self._runner.end(token, event)

    def _watch_car_plug(self) -> bool | None:
        """Arm the car's plug sensor in place of the charger's reading while a person's Stop holds and the charger,
        which otherwise says when a car is plugged in, says nothing; disarm it once the charger says again (its own
        reading always wins), and once no Stop holds, except between the unplug it gave and the plug-in after it.
        Answers the charger's own reading."""
        fallback = self._car_plug
        own = self.adapter.charger_vehicle_connected()
        if not self.adapter.reports_connection or own is not None:
            fallback.disarm()
        elif self._held_off_by_person():
            fallback.arm()
        elif not fallback.awaits_plug_in:
            fallback.disarm()
        return own

    def end_car_plug_fallback(self) -> None:
        """The person acted (Start, Resume, Stop again): the car's sensor stops standing in, and is armed afresh only
        under a Stop from now."""
        self._car_plug.disarm()
        self._watch_car_plug()

    def charger_says_connected(self) -> bool | None:
        """Whether a car is plugged in by the charger's own word (`None`: it cannot say), never the car's plug sensor
        standing in for it: what refuses a person's Start."""
        if self._car_plug.armed and self.adapter.charger_vehicle_connected() is None:
            return None
        return self.adapter.vehicle_connected()

    @callback
    def _on_car_plug_update(self) -> None:
        """The car's plug sensor changed or reported while it stands in: an unplug or a plug-in it says is seen now,
        whatever the charger reports, and readers are told."""
        if self._shut_down or not self._restored:
            return
        before = self._plugged
        self._observe_connection()
        if self._plugged != before:
            self._notify()

    def _car_plug_tick(self) -> None:
        """Every plan watch: arm or disarm, find the car's sensor again, and look whether it says something new."""
        self._watch_car_plug()
        if self._car_plug.armed:
            # The car or its sensor found again now and then (a car identified, a source chosen meanwhile).
            self._car_plug_ticks = (self._car_plug_ticks + 1) % CAR_PLUG_REFRESH_TICKS
            if self._car_plug_ticks == 0:
                self._car_plug.refresh()
            self._on_car_plug_update()

    @property
    def held_off_by_person(self) -> bool:
        """Whether a person's Stop pauses Auto (the core's person intent)."""
        return self._held_off_by_person()

    @property
    def stop_unplug_unseen(self) -> bool:
        """Under a person's Stop that ends at the unplug, nothing can see the unplug: the charger, which otherwise
        says when a car is plugged in, says nothing now, and the car has no plug sensor that gave a fresh reading
        since. Only Start or Resume ends the stop then."""
        if not self._held_off_by_person() or not self.adapter.reports_connection:
            return False
        if self.adapter.charger_vehicle_connected() is not None:
            return False
        return not self._car_plug.usable

    def car_plug_facts(self) -> dict[str, Any]:
        """The car's plug sensor standing in for the charger's reading, for diagnostics."""
        return self._car_plug.diagnostics()

    def _connection_changed(
        self, previous: bool | None, connected: bool, *, had_car_ended: bool | None = None
    ) -> None:
        """`_observe_connection` once the charger stated a connection other than the last one. `had_car_ended`: a
        car-ended record was kept before it (`None`: read it now)."""
        if had_car_ended is None:
            had_car_ended = self._car_ended.at is not None
        if connected and previous is None and self._first_known_connected_at is None:
            self._first_known_connected_at = dt_util.utcnow()
        elif not connected:
            self._first_known_connected_at = None
        if not connected:
            # The car the target stopped for left (or, after a restart, left while nobody looked).
            self._end_target_stop(LAPSE_UNPLUGGED)
            # Nothing is started again for a car that is gone.
            self._cancel_start_retry()
            self._cancel_unheld_check()
            self._end_estimate_check()
        if connected is False or previous is False:
            self._session_generation += 1
            # Phase switching's budget and a give-up belong to the plug-in; nothing is sent (the charger stays on
            # whatever phases it is set to until a start sets what it needs).
            self._new_phase_plug_in()
            # A safety stop's hold, the hold of a charge that began by itself outside a window with a person's override
            # of it, and a balancing pause belong to the plug-in they were made in: the core ended them where this
            # feed began, and the core's record that keeps them is saved soon.
            self._save_memory_soon()
        self._tell_connection_observer(previous, connected)
        if previous is None:
            return
        # The stops under a person's Stop belong to the plug-in they were sent in.
        self._reset_person_hold()
        event = CONNECTION_PLUGGED_IN if connected else CONNECTION_UNPLUGGED
        # What the car ended belongs to the plug-in it ended in: the core forgot it where this feed began.
        if connected:
            self._plugged_in_at = dt_util.utcnow()
            self._plug_in_seen = True
        if connected or had_car_ended:
            self.hass.async_create_task(self._async_save_connection())
        _LOGGER.debug("SpotNav charger %s: vehicle %s", self.entry_id, event)
        handled = False
        handler = self._connection_handler
        if handler is not None:
            try:
                handled = bool(handler(event))
            except Exception:  # noqa: BLE001 - a failing handler must not stop the observation
                _LOGGER.debug("Connection handler failed", exc_info=True)
        if connected and not handled:
            self._async_spawn(self._async_plug_in_start(), "the start at plug-in")

    async def _async_save_connection(self) -> None:
        async with self._lock:
            await self._async_save_quietly()

    def set_connection_observer(self, observer: Callable[[bool | None, bool], None] | None) -> None:
        """Set (or clear) who hears every change of the connection the charger reports, with the one
        before it: a plug-in (`False` -> `True`), an unplug, or the first known after a restart (`None`
        before). Synchronous: it schedules what it does."""
        self._connection_observer = observer

    def _tell_connection_observer(self, previous: bool | None, connected: bool) -> None:
        observer = self._connection_observer
        if observer is None:
            return
        # Decided when the connection's feed began.
        self._core_connection_manual = self._runner.session.manual
        try:
            observer(previous, connected)
        except Exception:  # noqa: BLE001 - a failing observer must not stop the observation
            _LOGGER.debug("Connection observer failed", exc_info=True)
        finally:
            self._core_connection_manual = ...

    @property
    def core_connection_manual(self) -> Any:
        """While a plug-in or an unplug is told and the core drives: the manual pause the core decided for it
        (`None`: none); `...` otherwise."""
        return self._core_connection_manual

    def set_connection_handler(self, handler: Callable[[str], bool] | None) -> None:
        """Set (or clear) who hears of a plug-in or an unplug (`CONNECTION_*`). It returns whether it
        starts an open window itself after replanning; otherwise this controller does, at once.
        """
        self._connection_handler = handler

    @property
    def plugged_in_at(self) -> datetime | None:
        """When a vehicle was last seen plugged in, or `None` when no plug-in has been seen."""
        return self._plugged_in_at

    @property
    def plugged_in_since(self) -> datetime | None:
        """Since when this controller has itself seen the car plugged in, without a gap: the plug-in it saw
        (a change from known unplugged) while the car is known connected still; `None` otherwise (a plug-in
        from before a restart, a reload or a stretch where the connection was not known, whose car may have
        been swapped meanwhile, or no car)."""
        if self._plug_in_seen and self._plugged is True:
            return self._plugged_in_at
        return None

    @property
    def plugged_in_for_count(self) -> datetime | None:
        """The plug-in a car's charges are counted from while it is connected: the one this controller saw,
        else the first moment it knew of a car connected (a car found plugged in after a restart counts as a
        new plug-in, since another may have left meanwhile); `None` with no car known connected."""
        if self._plugged is not True:
            return None
        return self.plugged_in_since or self._first_known_connected_at

    @property
    def known_connected(self) -> bool | None:
        """The last connection the charger reported in so many words (`None` until it said one since this
        controller started): what a status that now says nothing (a blip, a `Ready`) last said."""
        return self._plugged

    def _car_ended_holds_window(self) -> bool:
        """Whether the car ended a person's charge by itself in this plug-in (`async_note_car_ended`) and the
        window open now is not to start it again.

        Only a car known full (`core.ownership.car_ended_known_full`) keeps every later window of the plug-in from
        starting it, unless its state of charge has dropped since by the hysteresis the sun's rules use
        (`SOC_DROP_PCT`): the need grew. A car that only stopped drawing (its own timer, a preconditioning
        pause, a fault, or a state of charge nobody can read) skips just the window already open then; a
        later window charges it as planned."""
        holds, facts = self._car_ended_hold()
        if facts is not None:
            self._core_car_facts = facts
        return holds

    def _car_ended_hold(self) -> tuple[bool, CarFacts | None]:
        """`_car_ended_holds_window` without keeping its facts for the core's event: whether the window open now holds, and the car facts
        it was decided on (`None` when no window is open or nothing ended). The rule is the core's
        (`core.ownership.car_ended_holds_window`), on the car-ended record and the car facts read now."""
        record = _ended_record(self._car_ended)
        if record is None or self.plan is None:
            return False, None
        try:
            windows = self.plan.windows
        except ValueError:
            return False, None
        now = dt_util.utcnow()
        open_start = next((start for start, end in windows if start <= now < end), None)
        if open_start is None:
            return False, None
        facts = self._car_facts(record)
        holds = core_car_ended_holds_window(ChargeSession(car_ended=record), open_window_start=open_start, facts=facts)
        return holds, facts

    def _car_plan_facts(self) -> CarFacts:
        """The plan's part of the car facts (`core.ownership.CarFacts`): its target, its car, and the level a car read
        at the end must have reached to be known full for it (the car's own ceiling when the plan charges to it, else
        the target). None known with no plan."""
        plan = self.plan
        if plan is None:
            return NO_CAR_FACTS
        full_at = (
            charge_ceiling_percent(self.vehicle_limit_percent(plan.vehicle_id))
            if self.charges_to_vehicle_limit()
            else plan.target_soc_percent
        )
        return CarFacts(plan_target=plan.target_soc_percent, plan_vehicle=plan.vehicle_id, plan_full_at=full_at)

    def _car_facts(
        self,
        record: EndedRecord,
        reads: Callable[[EndedRecord | None, CarFacts], bool] = car_ended_reads_level,
    ) -> CarFacts:
        """What the car-ended rule reads besides the record, read now: the plan's part, and the record's car's level
        only when the rule reads it (`reads`: whether its need grew, or a level read since the end): a reading may move
        and save its estimate's anchor."""
        facts = self._car_plan_facts()
        if not reads(record, facts) or self._soc_reader is None:
            return facts
        try:
            reading = self._soc_reader(record.vehicle)
        except Exception:  # noqa: BLE001 - an unreadable car says nothing new
            _LOGGER.debug("car_facts: ignored failure (an unreadable car says nothing new)", exc_info=True)
            return facts
        if reading is None or reading.soc_percent is None:
            return facts
        read_at = None if reading.age_s is None else dt_util.utcnow() - timedelta(seconds=max(0.0, reading.age_s))
        return replace(
            facts,
            car_level=reading.soc_percent,
            car_level_at=read_at,
            car_level_full=self._car_ended_level_full(reading),
        )

    @property
    def car_ended_holds_charge(self) -> bool:
        """Whether the car ended the plan's charge by itself and the window open now is not to start it again
        (`_car_ended_holds_window`, a wait for its level among them): load balancing neither resumes nor probes a
        plan's charge it holds back then. A charge that is not the plan's (a person's, the sun's) is not held here.

        A wait for the car's level that ended (a level read below the target, a raised target) holds nothing more,
        though the window open at the end would still skip a start: the charge control the watch's end leaves on lets
        the car take what it wants then, and load balancing gives back the charge it holds back the same way."""
        paused = self._balancing.charge
        if self._balancing.paused and paused is not None and not paused[1]:
            return False
        holds, facts = self._car_ended_hold()
        record = _ended_record(self._car_ended)
        if (
            holds
            and facts is not None
            and record is not None
            and record.wait is not None
            and not car_ended_known_full(record, facts)
            and not car_ended_awaits_level(record, facts)
        ):
            return False
        return holds

    @property
    def plug_in_generation(self) -> int:
        """Which plug-in this is: changes with every plug-in and unplug this controller sees."""
        return self._session_generation

    def _car_ended_awaits_level(self) -> bool:
        """Whether the plan waits for the car's level after the car ended its charge short of the target
        (`_car_ended_wait`): every window holds, the one open then and every later one, until a level read after
        the end says the car is below the target (`_car_ended_level_since`, by more than the margin a car that ended
        a charge may read below its goal and still be full), the car is unplugged or plugged in again, the target is
        raised above the one the car ended at, or a person starts the charge. A level read since at the target ends
        the plan instead (`_enforce_target_locked`). The rule is the core's (`core.ownership.car_ended_awaits_level`).

        Before, only the window open at the end was skipped and a later one started a car that took nothing (the
        field night of 14 October: an estimate of 86 % against a target of 91 % for a car that was full)."""
        record = _ended_record(self._car_ended)
        if record is None or record.wait is None or self.plan is None:
            return False
        return car_ended_awaits_level(record, self._car_facts(record, car_ended_waits))

    def _car_ended_level_since(self) -> SocReading | None:
        """The car's level read after it ended the plan's charge (`_car_ended_at`), or `None`: a reading made after
        it, or an estimate carried from one."""
        ended_at = self._car_ended.at
        if ended_at is None or self._soc_reader is None:
            return None
        try:
            reading = self._soc_reader(self._car_ended.vehicle)
        except Exception:  # noqa: BLE001 - an unreadable car says nothing new
            _LOGGER.debug("car_ended_level_since: ignored failure (an unreadable car says nothing new)", exc_info=True)
            return None
        if reading is None or reading.soc_percent is None or reading.age_s is None:
            return None
        read_at = dt_util.utcnow() - timedelta(seconds=max(0.0, reading.age_s))
        return reading if read_at > ended_at else None

    def _car_ended_level_full(self, reading: SocReading) -> bool:
        """Whether a level read after the car ended the plan's charge says it is full for the plan
        (`target_stop.car_ended_full`)."""
        plan = self.plan
        return plan is not None and car_ended_full(
            reading,
            target_soc_percent=plan.target_soc_percent,
            vehicle_max_percent=self.vehicle_limit_percent(plan.vehicle_id),
        )

    def car_ended_waits_for(self, *, target_percent: float | None, vehicle_id: str | None) -> bool:
        """Whether the planner waits for the car's level rather than plan the target again
        (`vehicle_update_wait`): the car ended the plan's charge short of the target with no level read then that
        says it is full, for this car, and the target is not raised above the one it ended at. Whether a level was
        read since is the planner's own (the reading's age)."""
        wait = self._car_ended.wait
        if wait is None or self._car_ended.at is None or target_percent is None:
            return False
        if self._car_ended.vehicle is not None and vehicle_id and self._car_ended.vehicle != vehicle_id:
            return False
        return target_percent <= wait["target"]

    @property
    def car_ended_wait(self) -> dict[str, Any] | None:
        """For the status: the car ended the plan's charge and nothing since says its level is below the target, and
        it is not drawing now. `{"soc_percent", "estimated", "target_percent"}`: the level it ended at (`None` when
        none was known), whether that was an estimate, and the target then; `None` otherwise."""
        wait = self._car_ended.wait
        if wait is None or self._car_ended.at is None:
            return None
        level = self._car_ended_level_since()
        if level is not None and not self._car_ended_level_full(level):
            return None
        if self._car_drawing_now():
            return None
        return {"soc_percent": wait["level"], "estimated": wait["estimated"], "target_percent": wait["target"]}

    def _car_drawing_now(self) -> bool:
        """Whether the car draws current now (`_car_drawing`); what cannot be read is not drawing."""
        try:
            return self._car_drawing() is True
        except Exception:  # noqa: BLE001 - what cannot be read is not drawing
            _LOGGER.debug("car_drawing_now: ignored failure (what cannot be read is not drawing)", exc_info=True)
            return False

    async def async_note_car_ended(self, vehicle_id: str | None = None) -> dict[str, Any]:
        """The car ended a person's charge by itself (it is full, or stopped drawing): no window of the plan
        starts it again in this plug-in unless its need grew (`_car_ended_holds_window`), and the sun's
        rules wait afresh, as after a charge they ran that the car ended (`_seed_ended`): tried again after the
        first retry from now, at once after a new plug-in. `vehicle_id` is the car whose state of charge is
        read for it. Returns the record's facts for the core's `CarEnded` (fed by the execution boundary, whose
        feed this is): the core's record is the one it decides from them."""
        from ...site.solar_surplus import SolarConfig

        async with self._lock:
            now = dt_util.utcnow()
            reading = None
            if self._soc_reader is not None:
                try:
                    reading = self._soc_reader(vehicle_id)
                except Exception:  # noqa: BLE001 - an unreadable car is a state of charge not known
                    _LOGGER.debug("async_note_car_ended: ignored failure (an unreadable car is a state of charge not known)", exc_info=True)
                    reading = None
            # Only a read state of charge says whether the car is full (`core.ownership.car_ended_known_full`), never
            # an estimate carried forward. A person's charge the car ended waits for nothing: only the plan's own
            # charge does.
            soc = None if reading is None or getattr(reading, "estimated", False) else reading.soc_percent
            # A record kept from an earlier charge (its retry long past) must not let the sun start the car the
            # watch just found full: the wait starts now.
            retry_s = SolarConfig().ended_retry_s
            self._solar_car_ended = {
                "cause": "car_stopped",
                "retry_at": (now + timedelta(seconds=retry_s)).isoformat(),
                "next_retry_s": retry_s * 2.0,
                "context": {
                    "plugged_in_at": None if self._plugged_in_at is None else self._plugged_in_at.isoformat(),
                    "soc_percent": soc,
                    "limit_percent": None,
                    "target_percent": None,
                },
            }
            await self._async_save_quietly()
            return {"soc": soc, "vehicle": vehicle_id}

    @property
    def car_ended_at(self) -> datetime | None:
        """When the car last ended a charge by itself in this plug-in (a person's, or the plan's), or `None`."""
        return self._car_ended.at

    def set_car_ended_observer(self, observer: Callable[[str | None, bool], None] | None) -> None:
        """Who is told when the car ended the plan's charge by itself: the car whose level was read, and whether
        that level says it is full (the planner plans again, and the car is asked once for a fresh reading)."""
        self._car_ended_observer = observer

    def set_reading_asker(self, asker: Callable[[str | None], bool] | None) -> None:
        """Who asks a car's integration to read the car again (`vehicle_refresh.async_ask_vehicle_update`): called
        with the car when only an estimate says the target is reached, it answers whether a re-read was asked (a car
        with nothing to re-read offers none). Without one, the estimate decides at once (`confirm_estimate`)."""
        self._reading_asker = asker

    @callback
    def note_car_refused_probe(self) -> None:
        """Load balancing's battery probes found the car taking nothing, in a row, with the charger saying so too
        (`site/battery_probe.py`, `car_refused`): the car has ended the plan's charge by itself, though load balancing
        holds that charge back and the watch (`PlanChargeWatch`) cannot see it. Handled as the watch's end, under the
        lock (`_async_plan_car_ended`)."""
        if self._shut_down:
            return
        self._async_spawn(
            self._async_plan_car_ended(by_probe=True), "the car's end of the plan's charge, seen by the battery probe"
        )

    @callback
    def _look_at_plan_charge_timer(self, _now: datetime) -> None:
        self._car_plug_tick()
        # The car refusing the offered current first: a start in the car begins the plan watch's idle clock again.
        self._look_at_car_start()
        self._look_at_plan_charge()

    @callback
    def _look_at_plan_charge(self) -> None:
        """One look at the plan's charge in an open window (`PlanChargeWatch`): the car ending it by itself is
        handled under the lock (`_async_plan_car_ended`)."""
        if self._shut_down:
            return
        in_window = self.plan is not None and self.top_off_until is None and self._open_window_end() is not None
        facts = self.charge_progress_facts()
        ended = self._plan_watch.observe(
            now=dt_util.utcnow(),
            plan_charge=in_window and self._is_plan_charge and not self._target_stopping,
            control_on=self._control_on,
            drawing=top_off.car_drawing(
                connector_status=facts.connector_status,
                current_a=facts.current_import_a,
                power_mode=facts.power_mode,
                power_w=facts.power_w,
                idle_power_w=facts.idle_power_w,
            ),
            connector_status=facts.connector_status,
            held=self.adapter.held_by_charger(),
            balancing_paused=self._balancing.paused or self.balancing_stop_on_its_way,
            start_pending=self.start_pending,
            phase_switch_settling=self.phase_switch_settling,
            restart_at=self.car_start_at,
        )
        if ended:
            self._async_spawn(self._async_plan_car_ended(), "the car's end of the plan's charge")

    # ------------------------------------------------------------------ the car refusing the offered current

    def set_car_start_target(self, target: Callable[[], tuple[str | None, float | None]] | None) -> None:
        """Who names the car at this charger and its target where the plan does not (a person's Start, the sun's, a
        plan with no target): `(vehicle id, target percent)`, either `None` when not known (`_look_at_car_start`)."""
        self._car_start_target = target

    def _car_start_memory(self) -> CarStartMemory:
        """This plug-in's start in the car and notice: begun afresh at each plug-in and unplug, with a notice told
        before a restart in this plug-in brought back (`_restore_car_refuses`)."""
        memory = self._car_start
        if memory.generation != self._session_generation:
            if memory.generation is not None:
                # A plug-in ended (or began) here: a notice of the plug-in before is never brought back, and its line
                # is noted as gone, so a restart does not bring it back either.
                self._car_refuses_restore_pending = False
                if memory.line == LINE_REFUSES:
                    entry_task(
                        self.hass,
                        self.entry_id,
                        _charge_start.async_note_notice(self.hass, memory.vehicle_id, memory.plug_in, line=False),
                        "noting the car's notice",
                    )
            memory.begin(self._session_generation)
            self._car_refusal.reset()
        if self._car_refuses_restore_pending:
            self._restore_car_refuses(memory)
        return memory

    def _car_start_plug_in(self) -> str | None:
        """What names this plug-in for the stored start and notice: the plug-in instant, `None` when not known."""
        return None if self._plugged_in_at is None else self._plugged_in_at.isoformat()

    def _restore_car_refuses(self, memory: CarStartMemory) -> None:
        """A notice told before a restart in this plug-in: told, never again, and its status line back at once until
        the car draws (so neither this notifier nor an app's own check tells it twice, and the plain "the car takes no
        current" stays held back)."""
        connected = self.adapter.vehicle_connected()
        if connected is None:
            # Not known yet whether the car is still there: looked for again later.
            return
        plug_in = self._car_start_plug_in()
        if connected is False or plug_in is None:
            self._car_refuses_restore_pending = False
            return
        vehicle_id, _ = self._car_start_subject()
        if vehicle_id is None:
            # Nothing names the car yet (the settings are wired after the controller): looked for again later.
            return
        self._car_refuses_restore_pending = False
        stored = _charge_start.stored_notice(self.hass, vehicle_id, plug_in)
        if stored is None:
            return
        memory.told = True
        memory.vehicle_id, memory.plug_in = vehicle_id, plug_in
        memory.since = stored["at"]
        if stored["line"]:
            memory.line = LINE_REFUSES
            memory.level_percent = _optional_percent(stored["soc_percent"])
            memory.target_percent = _optional_percent(stored["target"])

    @property
    def car_start_at(self) -> datetime | None:
        """When SpotNav's start of the charge in the car answered in this plug-in (when it was sent, while it is on
        its way), or `None` (`execution/car_start.py`): the car's end of a charge counts its idling from then."""
        memory = self._car_start_memory()
        return memory.answered_at or memory.started_at

    @property
    def car_start_status(self) -> dict[str, Any] | None:
        """The status line of the car refusing the offered current, or `None`: `{"state": "started"}` from the start
        in the car while the car still refuses, `{"state": "refuses", "soc_percent", "target", "since"}` once the
        person is told, until the car draws or is unplugged (the level and the target, capped by the car's own limit,
        it was told with, and when it was told, kept across a restart)."""
        memory = self._car_start_memory()
        if memory.line is None:
            return None
        return {
            "state": memory.line,
            "soc_percent": memory.level_percent,
            "target": memory.target_percent,
            "since": memory.since,
        }

    @property
    def car_refuses_notice(self) -> dict[str, Any] | None:
        """The "the car takes no current" notice of this plug-in, to be told once (`notifications/notifier.py`):
        `{"at", "soc_percent", "target"}`, or `None` (none, or told before a restart)."""
        memory = self._car_start_memory()
        if memory.told_at is None:
            return None
        return {"at": memory.told_at, "soc_percent": memory.level_percent, "target": memory.target_percent}

    def _car_start_subject(self) -> tuple[str | None, float | None]:
        """The car at this charger and its target: the plan's, for the plan's charge, else what the settings name
        (`set_car_start_target`)."""
        vehicle_id: str | None = None
        target: float | None = None
        if self._car_start_target is not None:
            try:
                vehicle_id, target = self._car_start_target()
            except Exception:  # noqa: BLE001 - an unreadable setting names no car
                _LOGGER.debug("car_start_subject: ignored failure (an unreadable setting names no car)", exc_info=True)
        plan = self.plan
        if plan is not None and self._is_plan_charge:
            vehicle_id = plan.vehicle_id or vehicle_id
            target = plan.target_soc_percent
        return vehicle_id, target

    def _car_start_level(self, vehicle_id: str | None) -> tuple[float | None, bool]:
        """The car's level read now, and whether it counts as an estimate (`car_start.counts_as_estimate`)."""
        reading: SocReading | None = None
        if self._soc_reader is not None:
            try:
                reading = self._soc_reader(vehicle_id)
            except Exception:  # noqa: BLE001 - an unreadable car is a level not known
                _LOGGER.debug("car_start_level: ignored failure (an unreadable car is a level not known)", exc_info=True)
        if reading is None or reading.soc_percent is None:
            return None, False
        return reading.soc_percent, counts_as_estimate(bool(reading.estimated), reading.age_s)

    def _car_start_allowed_level(self, memory: CarStartMemory) -> bool:
        """The car's level read again now still allows a start (or a notice): below the target and the car's own limit
        by the margin for what it is. The level and the target are kept for the status line."""
        vehicle_id, target = self._car_start_subject()
        level, estimated = self._car_start_level(vehicle_id)
        limit = self.vehicle_limit_percent(vehicle_id)
        if not level_allows_start(level, target, limit, estimated=estimated):
            return False
        memory.level_percent = level
        memory.target_percent = start_ceiling_percent(target, limit)
        return True

    def _car_refuses_offer(self, connector_status: str | None) -> bool:
        """Whether the charger's status says it offers current and the car refuses it: OCPP's `SuspendedEV` on the
        connector, else the profile's verified values (`ChargerAdapter.car_refuses_offer`)."""
        if self.ocpp_target is not None or self.adapter.is_ocpp:
            return connector_status is not None and connector_status.lower() == SUSPENDED_EV_STATUS.lower()
        return self.adapter.car_refuses_offer()

    @callback
    def _look_at_car_start(self) -> None:
        """One look at a charge SpotNav runs for the car refusing the offered current (`execution/car_start.py`): once
        per plug-in the charge is started in the car through its charge switch; a car that still refuses, or whose
        start cannot be made, is told once per plug-in. Only for a car with a known charge switch confirmed to be the
        car at this charger; never anything turned off."""
        if self._shut_down:
            return
        memory = self._car_start_memory()
        now = dt_util.utcnow()
        facts = self.charge_progress_facts()
        drawing = top_off.car_drawing(
            connector_status=facts.connector_status,
            current_a=facts.current_import_a,
            power_mode=facts.power_mode,
            power_w=facts.power_w,
            idle_power_w=facts.idle_power_w,
        )
        if drawing is True and memory.line is not None:
            _LOGGER.info("SpotNav charger %s: the car takes the charge", self.entry_id)
            if memory.line == LINE_REFUSES:
                entry_task(
                    self.hass,
                    self.entry_id,
                    _charge_start.async_note_notice(self.hass, memory.vehicle_id, memory.plug_in, line=False),
                    "noting the car's notice",
                )
            memory.line = None
            self._notify()
        refused_s = self._car_refusal.observe(
            now=now,
            owned=self._owner_origin is not None and not self._target_stopping,
            control_on=self._control_on,
            drawing=drawing,
            refuses_offer=self._car_refuses_offer(facts.connector_status),
            offered_a=self.adapter.offered_current_a(),
            held=self.adapter.held_by_charger(),
            balancing_paused=self._balancing.paused or self.balancing_stop_on_its_way,
            start_pending=self.start_pending,
            phase_switch_settling=self.phase_switch_settling,
        )
        if memory.started_at is not None and memory.answered_at is None:
            if (now - memory.started_at).total_seconds() < CAR_START_CALL_GIVE_UP_S:
                # The call in the car is on its way (it may wake the car first): nothing is decided until it answers.
                return
            # A call that never answered (a store write that hangs, say) counts as timed out: the car has had its
            # time, and what follows is decided as after a timeout.
            _LOGGER.info("SpotNav charger %s: the start in the car did not answer; taken as timed out", self.entry_id)
            memory.answered_at = now
            self._car_refusal.reset()
            return
        if refused_s is None and memory.line == LINE_STARTED:
            # The start's moment is over (the charge ended, or the charger holds it): no line for it.
            memory.line = None
            self._notify()
        if refused_s is None or refused_s < CAR_START_AFTER_S or memory.told:
            return
        vehicle_id, _target = self._car_start_subject()
        if not _charge_start.has_charge_switch(self.hass, vehicle_id) or not _charge_start.car_here(
            self.hass, self.entry_id, vehicle_id
        ):
            # Not a car SpotNav can start, or not confirmed to be the car here (any more): as before (the plain
            # notice, the car's end), with no line of a start.
            if memory.line == LINE_STARTED:
                memory.line = None
                self._notify()
            return
        plug_in = self._car_start_plug_in()
        if plug_in is None:
            # Nothing names this plug-in, so nothing keeps a restart from repeating a start: as before.
            return
        if not self._car_start_allowed_level(memory):
            # Full, at its own limit, a level not known, or an estimate too close to call: the car refuses rightly.
            if memory.line == LINE_STARTED:
                memory.line = None
                self._notify()
            return
        memory.vehicle_id, memory.plug_in = vehicle_id, plug_in
        if memory.line == LINE_STARTED:
            _LOGGER.info(
                "SpotNav charger %s: the car still takes no current %.0f s after the charge was started in it",
                self.entry_id,
                refused_s,
            )
            self._car_refuses(memory, now)
            return
        assert vehicle_id is not None
        reason = (
            _charge_start.SKIP_SAME_PLUG_IN
            if memory.started_at is not None
            else _charge_start.charge_start_skip_reason(self.hass, vehicle_id, plug_in)
        )
        if reason == _charge_start.SKIP_BUSY:
            # Another charger's start in this car is on its way: looked at again.
            return
        if reason is None:
            memory.started_at = now
            memory.answered_at = None
            memory.line = LINE_STARTED
            self._car_refusal.reset()
            _LOGGER.info(
                "SpotNav charger %s: the car took no current for %.0f s at %.0f %% (target %.0f %%); starting the "
                "charge in the car",
                self.entry_id,
                refused_s,
                memory.level_percent,
                memory.target_percent,
            )
            entry_task(
                self.hass,
                self.entry_id,
                self._async_logged(
                    self._async_car_start(memory, vehicle_id, plug_in, self._session_generation, now),
                    "the start of the charge in the car",
                ),
                "the start of the charge in the car",
            )
            self._notify()
            return
        _LOGGER.info(
            "SpotNav charger %s: the car took no current for %.0f s at %.0f %% (target %.0f %%); the charge is not "
            "started in the car (%s)",
            self.entry_id,
            refused_s,
            memory.level_percent,
            memory.target_percent,
            reason,
        )
        self._car_refuses(memory, now)

    async def _async_car_start(
        self, memory: CarStartMemory, vehicle_id: str, plug_in: str, generation: int, started_at: datetime
    ) -> None:
        """Make the start in the car and take its answer: the second wait counts from it; a start that failed (or
        could not be made after all) is told as the car refusing, its level read again first. An answer that comes
        after the plug-in ended, or after the look gave up on it (`CAR_START_CALL_GIVE_UP_S`), changes nothing."""
        result = await _charge_start.async_start_charge_in_car(self.hass, vehicle_id, plug_in)
        if (
            self._shut_down
            or generation != self._session_generation
            or memory.generation != generation
            or memory.started_at != started_at
            or memory.answered_at is not None
        ):
            return
        memory.answered_at = dt_util.utcnow()
        self._car_refusal.reset()
        if result not in (_charge_start.RESULT_OK, _charge_start.RESULT_TIMEOUT) and memory.line == LINE_STARTED:
            _LOGGER.info("SpotNav charger %s: the start in the car did not go out (%s)", self.entry_id, result)
            if self._car_start_allowed_level(memory):
                self._car_refuses(memory, memory.answered_at)
                return
            memory.line = None
        self._notify()

    def _car_refuses(self, memory: CarStartMemory, now: datetime) -> None:
        """The car refuses though SpotNav could not (or did not get it to) take the charge: the status line until it
        draws or is unplugged, and the notice once per plug-in, stored with its level and target so a restart neither
        tells it again nor loses the line. The level is read again by the caller (`_car_start_allowed_level`)."""
        memory.line = LINE_REFUSES
        memory.told = True
        stored = _charge_start.stored_notice(self.hass, memory.vehicle_id, memory.plug_in)
        if stored is None:
            memory.told_at = now
            memory.since = now
            entry_task(
                self.hass,
                self.entry_id,
                _charge_start.async_note_notice(
                    self.hass,
                    memory.vehicle_id,
                    memory.plug_in,
                    at=now,
                    soc_percent=memory.level_percent,
                    target=memory.target_percent,
                ),
                "noting the car's notice",
            )
        else:
            memory.since = stored["at"]
        self._notify()

    async def _async_plan_car_ended(self, *, by_probe: bool = False) -> None:
        """The car stopped taking the plan's charge by itself in an open window (`PlanChargeWatch`), or refused load
        balancing's battery probes while it held that charge back (`by_probe`: the charge control is off then, and the
        charge balancing holds back must be the plan's).

        Decided again under the lock, as an automatic decision. The car-ended record (R3) starts now, as after a
        person's charge: the window open now does not start the car again, and a later one does only when the car
        was not read full. When its level (a reading, or the estimate from delivered energy) says it is full for the
        plan (`car_ended_full`), the plan ends there: a target's stop, with its record, or a met need, and the windows
        ahead are cleared, so nothing chases a car that takes no more. Otherwise the charge and the plan stay; the
        car may have stopped for a reason of its own. Either way the observer is told once.
        """
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            plan = self.plan
            if by_probe:
                paused = self._balancing.charge
                plan_charge = (
                    self._balancing.paused
                    and paused is not None
                    and paused[1]
                    and self.top_off_until is None
                )
            else:
                plan_charge = self._is_plan_charge and self._control_on
            if (
                not allowed
                or plan is None
                or not plan_charge
                or self._target_stopping
                or self._open_window_end() is None
            ):
                return
            vehicle_id = plan.vehicle_id
            reading: SocReading | None = None
            if self._soc_reader is not None:
                try:
                    reading = self._soc_reader(vehicle_id)
                except Exception:  # noqa: BLE001 - an unreadable car is a state of charge not known
                    _LOGGER.debug("async_plan_car_ended: ignored failure (an unreadable car is a state of charge not known)", exc_info=True)
                    reading = None
            full = car_ended_full(
                reading,
                target_soc_percent=plan.target_soc_percent,
                vehicle_max_percent=self.vehicle_limit_percent(vehicle_id),
            )
            # Only a read state of charge makes the car known full for later windows
            # (`core.ownership.car_ended_known_full`).
            ended = CarEndedRecord(
                at=dt_util.utcnow(),
                soc=None if reading is None or reading.estimated else reading.soc_percent,
                vehicle=vehicle_id,
                wait=self._car_ended_wait_for(plan, reading, full),
            )
            wait_for = ended.wait
            self._runner.feed(
                core_events.CarEnded(
                    plan=True,
                    soc=ended.soc,
                    vehicle=ended.vehicle,
                    wait_target=None if wait_for is None else wait_for["target"],
                    wait_level=None if wait_for is None else wait_for["level"],
                    wait_estimated=False if wait_for is None else wait_for["estimated"],
                ),
            )
            # Saved once decided: the core's record keeps the car's end.
            await self._async_save_quietly()
            _LOGGER.info(
                "SpotNav charger %s: the car stopped taking the plan's charge by itself (%s%s)",
                self.entry_id,
                "full" if full else "not shown full",
                "; it refused load balancing's probes" if by_probe else "",
            )
            wait = self._car_ended.wait
            if wait is not None:
                _LOGGER.info(
                    "SpotNav charger %s: the car ended the charge at %s against a target of %.0f %%; no window starts "
                    "it again until its level is read",
                    self.entry_id,
                    "an unknown level" if wait["level"] is None
                    else f"{wait['level']:.0f} % ({'estimated' if wait['estimated'] else 'an older reading'})",
                    wait["target"],
                )
                if wait["estimated"]:
                    # Told as the charge's end, on the estimate: "Charging stopped at about 86 % (estimated), the
                    # target is 91 %." A level read later tells the end again if it ends the plan.
                    self._record_completion(
                        "target",
                        target_soc_percent=wait["target"],
                        soc_percent=wait["level"],
                        basis="estimate",
                        reading_age_s=None if reading is None else reading.age_s,
                    )
            if full:
                if plan.target_soc_percent is not None:
                    self._target_stopping = True
                    try:
                        await self._target_stop_locked(reading, gated=True, car_ended=True)
                    finally:
                        self._target_stopping = False
                else:
                    await self._need_met_locked(completion="vehicle_full")
            self._notify()
        observer = self._car_ended_observer
        if observer is not None:
            try:
                observer(vehicle_id, full)
            except Exception:  # noqa: BLE001 - the charge is decided; telling it must not undo that
                _LOGGER.exception("SpotNav charger %s: telling that the car ended the charge failed", self.entry_id)

    def _car_ended_wait_for(
        self, plan: ChargingPlan, reading: SocReading | None, full: bool
    ) -> dict[str, Any] | None:
        """What the plan waits for after the car ended its charge (`_car_ended_wait`): only a plan with a target, for a
        car whose level can be read at all, ended short of full on a level nobody read then (an estimate from
        delivered energy, or a reading older than the end). `None` when the car is full, or read below the target
        just now (a later window charges it as planned), or there is no level to wait for."""
        if full or plan.target_soc_percent is None or reading is None or reading.soc_percent is None:
            return None
        if not reading.estimated and reading.age_s is not None and reading.age_s <= SOC_FRESH_MAX_AGE_S:
            return None
        return {"target": plan.target_soc_percent, "level": reading.soc_percent, "estimated": bool(reading.estimated)}

    def take_legacy_person_stop(self) -> bool:
        """A person's Stop an older release stored (`person_stopped`), once: the execution boundary takes it
        over as its manual pause, and it is never stored here again."""
        legacy = self._legacy_person_stopped
        self._legacy_person_stopped = False
        return legacy

    async def async_rearm(self) -> None:
        """Arm the plan in force again, as a restore does: a window open now starts through its veto and the
        execution boundary's gate, and a charge outside every window is decided as any re-arm decides it.
        For a pause that ended while its plan stayed (its stop had failed): a window timer that fired while
        it held started nothing."""
        async with self._lock:
            if self.plan is not None:
                await self._reschedule_locked()

    async def async_stop_stray_without_plan(self) -> bool:
        """A person's Resume handed their charge to the plan, and the calculation after it installed no plan (prices
        missing, the need already met): the plan's charge has no plan to run it. It is decided as a re-arm past the
        plan's last window decides it (`Rearm`, `past_last`): a charge the plan owns strays and is stopped, with no
        notice; the car's minimum level, the sun's charge, a guest's, a Charge-now start and load balancing's pause go
        on, as do a pause and the hybrid hand-off. A plan in force decides through its own re-arm, and a charger not
        charging needs nothing. Returns whether a stop went out."""
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            if not allowed or self.plan is not None or not self.charging:
                return False
            token = self._runner.begin()
            facts = self._core_facts(
                lambda: {
                    "control_on": self._control_observation is True,
                    "handed_off": self._core_handed_off(),
                    **self._core_hold_facts(),
                },
                core_events.Rearm.kind,
                token=token,
            )
            outcome: CommandOutcome | None = None
            try:
                verdict = (
                    None
                    if facts is None
                    else self._runner.verdict(core_events.Rearm(past_last=True, top_off_resumes=False, **facts), token)
                )
                if verdict is None or ("stop", "stray") not in verdict:
                    return False
                _LOGGER.info(
                    "SpotNav charger %s: resumed with no plan to run the charge; stopping it", self.entry_id
                )
                outcome = CommandOutcome(False)
                stopped = await self._automatic_stop_locked("the stop of a resumed charge with no plan to run it")
                outcome = self._core_stop_outcome(stopped)
                return stopped
            finally:
                self._core_end_event(
                    token,
                    facts,
                    lambda: core_events.Rearm(past_last=True, top_off_resumes=False, **facts),
                    outcome=outcome,
                )

    async def async_save_record(self) -> None:
        """Save this charger's record as it stands (a key an older release stored is dropped by it)."""
        async with self._lock:
            await self._async_save_quietly()

    async def async_drop_plan(self) -> None:
        """Drop Auto's plan without touching the charger: a person's Start paused Auto, and a plan of a paused
        Auto is not kept (its window ends would stop what the person started). Its top-off goes with it."""
        async with self._lock:
            if self.plan is None:
                return
            token = self._runner.begin()
            try:
                self.plan = None
                self._clear_top_off()
                self._cancel_timers()
                self._async_disarm_target_listener()
                await self._async_save_quietly()
                self._notify()
            finally:
                self._runner.end(token, core_events.PlanDropped())

    async def async_hand_charge_to_sun(self) -> None:
        """The strategy left the plan for the sun while a charge runs that the sun's rules keep (the execution
        boundary decided it, under its lock, in its strategy change's feed): the plan is cleared with no stop, and
        the running charge is the sun's from now, as if it had started it. Its next evaluation modulates it."""
        async with self._lock:
            self.plan = None
            self._clear_top_off()
            self._cancel_timers()
            self._async_disarm_target_listener()
            _LOGGER.info("SpotNav charger %s: the strategy changed; the sun takes the running charge over", self.entry_id)
            await self._async_save_quietly()
            self._notify()

    def _open_window_end(self) -> datetime | None:
        """The end of the plan's window open now (a top-off's deadline while one runs), or `None`."""
        plan = self.plan
        if plan is None:
            return None
        if self.top_off_until is not None:
            return self.top_off_until
        try:
            windows = plan.windows
        except ValueError:
            return None
        now = dt_util.utcnow()
        return next((end for start, end in windows if start <= now < end), None)

    async def async_start_on_plug_in(self) -> bool:
        """A vehicle was plugged in: start the installed plan's window that is open now, as its start
        would have. Returns whether a start was sent.

        Nothing starts while something else owns the charger (Auto paused, which a person's Start or Stop
        does, solar), after the car ended a charge in this plug-in, when the charge control already runs, or
        when the plan's target is reached; a start is capped by load balancing as every start is
        (`_start_locked`).
        """
        async with self._lock:
            return await self._plug_in_start_locked()

    async def _async_plug_in_start(self) -> bool:
        """The plug-in start this controller makes itself (no connection handler takes care of it), as an
        automatic decision (`_automatic`)."""
        async with self._automatic(AUTOMATIC_START) as allowed:
            return allowed and await self._plug_in_start_locked()

    async def _plug_in_start_locked(self, *, trigger: str = core_events.TRIGGER_PLUG_IN) -> bool:
        """The start at plug-in, with the lock held; also a window start's retry (`TRIGGER_RETRY`), which rechecks
        everything a plug-in does."""
        if self._superseded_holds_start():
            # The settings changed and the answer for them is to wait: nothing of the earlier plan starts.
            return False
        token = self._runner.begin()
        self._core_car_facts = NO_CAR_FACTS
        facts = self._core_facts(
            lambda: {
                "window_open": self._open_window_end() is not None,
                "target_stopping": self._target_stopping,
                "top_off": self.top_off_until is not None,
                **self._core_start_facts(),
            },
            core_events.WindowStart.kind,
            token=token,
        )
        note: dict[str, Any] = {"outcome": None, "target": False}
        try:
            verdict = self._core_window_start_verdict(trigger, facts, token)
            if verdict is None:
                return False
            return await self._core_plug_in_start(note, verdict, trigger=trigger)
        finally:
            self._core_end_event(
                token,
                facts,
                lambda: core_events.WindowStart(
                    trigger=trigger,
                    target_reached=note["target"],
                    **facts,
                    **self._core_take_car_facts(),
                ),
                outcome=note["outcome"],
            )

    async def _core_plug_in_start(
        self, note: dict[str, Any], verdict: frozenset[tuple[str, str]], *, trigger: str = core_events.TRIGGER_PLUG_IN
    ) -> bool:
        """The start at plug-in as the core decided it: a claim, a start after the target's own check, or nothing."""
        if ("start", "claim") in verdict:
            if await self._claim_locked():
                note["outcome"] = CommandOutcome(True)
            return False
        if ("start", "plan_window") not in verdict:
            return False
        if await self._enforce_target_locked():
            note["target"] = True
            return False
        return await self._plug_in_start_send(note, trigger)

    async def _plug_in_start_send(self, note: dict[str, Any], trigger: str) -> bool:
        """The start a plug-in (or a window start's retry) decided on."""
        if trigger == core_events.TRIGGER_RETRY:
            _LOGGER.info(
                "SpotNav charger %s: the window's start has not taken; sending it again (retry %s of %s)",
                self.entry_id,
                self._start_retry_count,
                self._start_retry_limit(),
            )
        else:
            _LOGGER.info("SpotNav charger %s: plugged in inside a planned window, starting", self.entry_id)
            self._arm_start_retry()
        note["outcome"] = CommandOutcome(False)
        executed = await self._start_locked(cause="plan_window")
        note["outcome"] = self._core_start_outcome(executed)
        return executed

    def _core_window_start_verdict(
        self, trigger: str, facts: dict[str, Any] | None, token: FeedToken
    ) -> frozenset[tuple[str, str]] | None:
        """The core's verdict on a window start, from the facts and the car-ended rule's (R3), taken for the feed
        `token`; `None` when it could not decide (nothing is sent)."""
        if facts is None:
            return None
        try:
            self._car_ended_holds_window()
            event = core_events.WindowStart(trigger=trigger, **facts, **self._core_car_facts.facts())
        except Exception as err:  # noqa: BLE001 - nothing is sent for it: a failure, told
            self._runner.failed("window_start_facts", core_events.WindowStart.kind, err, token=token)
            return None
        return self._runner.verdict(event, token)

    async def async_end_plan_need_met(self) -> bool:
        """The need is met before the plan ran out: stop the charge the plan started and clear the
        windows still ahead. A person's Start, a solar charge, a charge something else owns (a pause,
        solar, the hybrid hand-off) and one that started by itself go on. Returns whether a plan was
        cleared.

        A plan with a target ends only on the target stop's own evidence (`decide_target_stop`: a reading
        at the target, or an estimate past it by its margin), never on the planner's estimate alone.
        """
        async with self._lock:
            if self.plan is None:
                return False
            if self.charges_to_vehicle_limit():
                # The car ends this charge itself when it is full: no count or estimate of ours ends it. Said
                # once per plan: every calculation while the need reads met asks again.
                if self._left_to_car is not self.plan:
                    self._left_to_car = self.plan
                    _LOGGER.info(
                        "SpotNav charger %s: the plan charges to the car's own limit, leaving its end to the car",
                        self.entry_id,
                    )
                return False
            if self.plan.target_soc_percent is not None:
                # The target's own stop, with its record, or nothing.
                return await self._enforce_target_locked()
            return await self._need_met_locked()

    async def _need_met_locked(self, *, completion: str = "energy") -> bool:
        """A plan without a target has what it needs: stop the charge the plan started (one a person, the sun or the
        hand-off owns goes on) and clear the plan, with the lock held. `completion` is what the completed charge is
        recorded as (`vehicle_full` when the car ended it full). Returns whether a plan was cleared."""
        if self.plan is None:
            return False
        token = self._runner.begin()
        facts = self._core_facts(
            lambda: {
                "control_on": self._control_on,
                "handed_off": self._core_handed_off(),
                **self._core_hold_facts(),
            },
            core_events.NeedMet.kind,
            token=token,
        )
        outcome: CommandOutcome | None = None
        try:
            verdict = None if facts is None else self._runner.verdict(core_events.NeedMet(**facts), token)
            if verdict is None:
                # The core could not decide: nothing is stopped and the plan is kept; the next calculation asks again.
                return False
            stop = ("stop", "need_met") in verdict
            _LOGGER.info(
                "SpotNav charger %s: the need is met, clearing the plan%s",
                self.entry_id,
                " and stopping the charge" if stop else "",
            )
            if stop:
                self._record_completion(completion, target_soc_percent=self.plan.target_soc_percent)
                outcome = CommandOutcome(False)
                await self._stop_locked(clear_schedule=True)
                outcome = self._core_stop_outcome(True)
                return True
            self.plan = None
            self._cancel_timers()
            self._async_disarm_target_listener()
            await self._async_save()
            self._notify()
            return True
        finally:
            self._core_end_event(token, facts, lambda: core_events.NeedMet(**facts), outcome=outcome)

    async def async_guest_met(self, met: bool = True) -> bool:
        """A guest car's amount is delivered (`met`), or its plan ended without an unplug (`met` false): fed to the
        core (`GuestMet`), which holds the charger until the unplug. A charge the core stops for it is stopped and the
        plan cleared; with nothing to stop, the plan still ahead is cleared. A person's Start or a Charge-now start
        goes on. Returns whether a stop went out."""
        async with self._lock:
            token = self._runner.begin()
            facts = self._core_facts(
                lambda: {
                    "met": met,
                    "control_on": self._control_on,
                    "start_pending": self._core_start_pending(),
                    "stop_recent": self._core_stop_recent(),
                },
                core_events.GuestMet.kind,
                token=token,
            )
            outcome: CommandOutcome | None = None
            try:
                verdict = None if facts is None else self._runner.verdict(core_events.GuestMet(**facts), token)
                if verdict is None or not met:
                    return False
                if ("stop", "guest_met") in verdict:
                    _LOGGER.info(
                        "SpotNav charger %s: the guest car's amount is delivered, stopping until it is unplugged",
                        self.entry_id,
                    )
                    self._record_completion("energy", target_soc_percent=None)
                    outcome = CommandOutcome(False)
                    await self._stop_locked(clear_schedule=True)
                    outcome = self._core_stop_outcome(True)
                    return True
                if self.plan is not None and self.plan.auto_owned:
                    # Nothing to stop: the windows still ahead start nothing for the guest any more.
                    self.plan = None
                    self._cancel_timers()
                    self._async_disarm_target_listener()
                    await self._async_save()
                self._notify()
                return False
            finally:
                self._core_end_event(token, facts, lambda: core_events.GuestMet(**facts), outcome=outcome)

    @property
    def guest_met(self) -> bool:
        """Whether a guest car's amount is delivered at this plug-in: the charger is held until the unplug (the core's
        `guest_met`)."""
        return self._runner.session.guest_met

    def set_automatic_gate(self, gate: AutomaticGate | None) -> None:
        """Set (or clear) the execution boundary every automatic decision of this controller asks first."""
        self._automatic_gate = gate

    def _automatic_permitted(self, kind: str) -> bool:
        """Whether an automatic decision of this kind may act now, by the person intent the core keeps
        (`core.ownership.automatic_allowed`, as the execution boundary's gate reads its stored pause; a person's Stop
        an older release stored is the core's from the restart on)."""
        return automatic_allowed(self._runner.session, kind)

    def _held_off_by_person(self) -> bool:
        """Whether a person's Stop pauses Auto (the core's person intent): any charge the charger begins is stopped."""
        return self._runner.session.held_off_by_person

    @callback
    def note_person_hold(self) -> None:
        """Look now whether a charge runs that a person's Stop holds off (`_observe_person_hold`)."""
        self._observe_person_hold_timer()

    def _observe_person_hold(self) -> None:
        """The one gate of the stops under a person's Stop (`PersonHold.observe`, `execution/person_hold.py`)."""
        self._person_hold.observe()

    def _cancel_person_hold_retry(self) -> None:
        self._person_hold.cancel_retry()

    def reset_person_hold(self) -> None:
        """A person's Start or Stop (`AutoExecutor`): they acted, so the stops under it start afresh, and the car's
        plug sensor stands in afresh only under a Stop (`end_car_plug_fallback`)."""
        self._reset_person_hold()
        # Under a Stop that still holds (a person's Stop again) this re-arms at once, from now: intended.
        self.end_car_plug_fallback()

    def _reset_person_hold(self) -> None:
        """A new plug-in session, the person acting, or no person's Stop any more: the stops start afresh
        (`PersonHold.reset`)."""
        self._person_hold.reset()

    @property
    def ignores_person_stop(self) -> bool:
        """Under a person's Stop the charger kept charging, or began again, after `PERSON_HOLD_MAX_STOPS` stops
        within `PERSON_HOLD_WINDOW_S`: SpotNav sends no more, and the status says so."""
        return self._c7.gave_up and self._held_off_by_person()

    def _hold_stop_overdue(self) -> bool:
        """The fact `hold_stop_overdue` (`PersonHold.hold_stop_overdue`)."""
        return self._person_hold.hold_stop_overdue()

    @asynccontextmanager
    async def _automatic(self, kind: str) -> AsyncIterator[bool]:
        """One automatic decision (a timer's, a report's, the regulator's): the boundary's lock first, then
        this controller's, and whether it may act, decided at the moment it acts. A pause stored meanwhile
        is seen, and nothing a person does can land between the answer and the command.
        """
        gate = self._automatic_gate
        if gate is None:
            async with self._lock:
                yield True
            return
        async with gate.automatic_turn(kind) as allowed:
            async with self._lock:
                if not allowed:
                    _LOGGER.debug("SpotNav charger %s: an automatic %s is held back by a pause", self.entry_id, kind)
                yield allowed

    def _hold_blocked(self) -> bool:
        """Whether something else owns the charger (a pause, solar execution): nothing is held then."""
        return self._hold_guard is not None and self._hold_guard()

    def _next_window_start(self) -> datetime | None:
        """The start of the next window while the time is outside every window of the plan, else
        `None`: no plan, a plan whose windows are all past, or a window open now.
        """
        plan = self.plan
        if plan is None:
            return None
        try:
            windows = plan.windows
        except ValueError:
            return None
        now = dt_util.utcnow()
        if any(start <= now < end for start, end in windows):
            return None
        return min((start for start, _ in windows if start > now), default=None)

    def _observe_hold(self, state: HoldState) -> bool:
        """Decide, once per report, whether a charge that started by itself outside a window is
        stopped (`window_hold.py`). `state` is the hold's memory before the report. Returns whether what the status
        says moved.
        """
        connected = self.adapter.vehicle_connected()
        before = (state.held, state.overridden, self._last_connected)
        self._last_connected = connected
        # What the control said, which the next report reads as the one before it (`was_on`).
        self._hold.observe(self._control_observation)
        # The core decided the report where its feed began (`_core_report_verdict`): the hold's stop, the claim of a
        # charge the charger began in a window, or the stop of the plan's charge outside every window. Each task decides
        # again under the locks (`_recheck`). No verdict (it could not decide): nothing is sent.
        verdict = self._core_report_verdict or frozenset()
        if ("stop", "hold") in verdict:
            self._async_spawn(self._async_hold_stop(), "the hold's stop")
        elif ("start", "claim") in verdict:
            self.hass.async_create_task(self._async_claim_window_charge())
        elif ("stop", "stray") in verdict:
            self._async_spawn(self._async_stray_stop(), "the stray charge's stop")
        state = self._hold_state
        return ("stop", "hold") in verdict or before != (state.held, state.overridden, connected)

    async def _async_claim_window_charge(self) -> None:
        """The claim of a window charge a report decided, decided again under the boundary's lock (`_recheck`)."""
        async with self._automatic(AUTOMATIC_START) as allowed:
            # Refused by the boundary (a plan superseded by a wait): nothing is claimed, and the core hears the claim did
            # not go out.
            await self._recheck(
                core_events.RECHECK_CLAIM, self._claim_locked if allowed else self._claim_refused, refused=not allowed
            )

    async def _claim_refused(self) -> bool:
        """The claim the execution boundary's gate refused: nothing is claimed."""
        _LOGGER.info(
            "SpotNav charger %s: a charge began by itself in a planned window; the plan is superseded, it is not claimed",
            self.entry_id,
        )
        return False

    async def _claim_locked(self) -> bool:
        """The claim itself: the charge running is the plan's, on the charger's full phases."""
        await self._restore_three_phases_locked()
        # The claim's owner (the plan's), until its result is fed at the feed's end.
        self._command_unfed = SENT_START
        _LOGGER.info("SpotNav charger %s: a charge began by itself in a planned window; it is the plan's", self.entry_id)
        await self._async_save_quietly()
        self._notify()
        return True

    async def _async_hold_stop(self) -> None:
        """The one stop of a charge that started by itself outside a window: the ordinary stop,
        decided again under the lock, since a window may have opened meanwhile.
        """
        async with self._automatic(AUTOMATIC_STOP):
            await self._recheck(core_events.RECHECK_HOLD, lambda: self._automatic_stop_locked("the hold's stop"))

    async def _async_stray_stop(self) -> None:
        """The ordinary stop of a plan charge that runs outside every window, decided again under the
        lock: a plan may have been installed, or the charge ended, meanwhile.
        """
        async with self._automatic(AUTOMATIC_STOP):
            await self._recheck(core_events.RECHECK_STRAY, lambda: self._automatic_stop_locked("the stray charge's stop"))

    @property
    def rate_limited_stop_at(self) -> datetime | None:
        """When load balancing last stopped the charge because this charger would not take a lower current yet."""
        return self._rate_limited_stop_at

    async def _async_save_quietly(self) -> None:
        """`_async_save`, logging a failure instead of raising it: the record is a safeguard, never a reason to fail."""
        try:
            await self._async_save()
        except Exception as err:  # noqa: BLE001 - the flag is a safeguard, never a reason to fail
            _LOGGER.warning("Saving the SpotNav charger record failed: %s", type(err).__name__)

    def set_hold_guard(self, guard: Callable[[], bool] | None) -> None:
        """Set (or clear with `None`) the guard that says something else owns the charger (Auto
        paused by the person, solar or hybrid execution running it). A setter for the reason
        `set_end_window_guard` is one: the answer comes from objects built after this controller.
        """
        self._hold_guard = guard
        # A new guard: its sun's part is told again (`set_solar_hold_probe`), or the core's facts read it whole.
        self._solar_hold_probe = None

    @property
    def hold_until(self) -> datetime | None:
        """While a charge is held back for a window still ahead, that window's start: the plan has
        one ahead, nothing else owns the charger, SpotNav has not started a charge, it is not
        charging and a vehicle is there (reported
        plugged in, or the hold itself stopped a charge it started). Else `None`.
        """
        start = self._next_window_start()
        if (
            start is None
            or self._hold_blocked()
            or self._hold_state.owned
            or self.charging
            or self._hold_state.overridden
        ):
            return None
        if self._hold_state.held or self.adapter.vehicle_connected() is True:
            return start
        return None

    @property
    def reports_plug_in(self) -> bool:
        """Whether the charger says when a car is plugged in (a status entity), so a plug-in can end things."""
        return self.connection()[1] is not None

    @property
    def solar_credit_backoff(self) -> tuple[datetime | None, float | None]:
        """Solar's battery-credit back-off: until when a charging battery is not counted, and the next
        back-off's length (`None` for the default)."""
        return self._credit_backoff_until, self._credit_backoff_next_s

    async def async_set_solar_credit_backoff(self, until: datetime | None, next_s: float | None) -> None:
        """Record solar's battery-credit back-off, saved when it changes."""
        if not self._restored or (until, next_s) == (self._credit_backoff_until, self._credit_backoff_next_s):
            return
        async with self._lock:
            self._credit_backoff_until, self._credit_backoff_next_s = until, next_s
            await self._async_save_quietly()

    @property
    def solar_car_ended(self) -> dict[str, Any] | None:
        """Solar's wait after a charge the car ended by itself, as the solar coordinator recorded it."""
        return None if self._solar_car_ended is None else dict(self._solar_car_ended)

    async def async_set_solar_car_ended(self, record: dict[str, Any] | None) -> None:
        """Record solar's wait after a charge the car ended (plain JSON values), saved when it changes."""
        if not self._restored or record == self._solar_car_ended:
            return
        async with self._lock:
            self._solar_car_ended = None if record is None else dict(record)
            await self._async_save_quietly()

    # ------------------------------------------------------------------ phase switching (`phase_switching.py`)

    @property
    def phase_switching_option(self) -> bool:
        """The charger's phase switching option (`CONF_PHASE_SWITCHING`), read from its entry each time, so the
        card's setting takes effect without a reload; the config it was set up with while the entry is gone."""
        entry = self.hass.config_entries.async_get_entry(self.entry_id)
        if entry is None:
            return self._phase_switching_config
        return entry.data.get(CONF_PHASE_SWITCHING) is True

    @property
    def switched_phases(self) -> Literal[1] | None:
        """1 while the charger is forced to one phase by us (its read-back confirmed it), else `None`."""
        return self._phases.switched_phases

    @property
    def phase_switch_settling(self) -> bool:
        """Whether a phase switch settles (`phase_switching.SETTLE_S` after it was sent): the charge may show nothing
        meanwhile, and nothing reads that as the car ending it, a start that did not take or a phase it charges on. The
        charger's own report that it is switching (`PhaseSwitch.switching`) counts as a settle too."""
        return self._phases.settling(dt_util.utcnow()) or self._charger_switching_phases()

    def phase_switch_settle_left_s(self) -> float:
        """How long (seconds) the settle of a phase switch still runs, 0 when none does; while the charger reports that
        it is switching, at least `CHARGER_SWITCHING_RECHECK_S` (it is looked at again then)."""
        left = self._phases.settle_left_s(dt_util.utcnow())
        return max(left, CHARGER_SWITCHING_RECHECK_S) if self._charger_switching_phases() else left

    def _charger_switching_phases(self) -> bool:
        switch = self.adapter.phase_switch
        return switch is not None and switch.switching()

    @property
    def phase_switches_this_plug_in(self) -> int:
        """The phase switches the sun made in this plug-in (its budget's count)."""
        return self._phases.switches

    @property
    def last_phase_switch_at(self) -> datetime | None:
        """When the sun last switched this plug-in's phases, `None` when it did not."""
        return self._phases.last_switch_at

    def phase_switch_allowed(self) -> bool:
        """Whether the sun may switch this charger's phases now: its option is on, its integration can switch it, it
        is wired for three phases, the planned vehicle's onboard charger is not a one-phase one, and switching was not
        given up in this plug-in."""
        if not self.phase_switching_option or self._phases.given_up or self.adapter.phase_switch is None:
            return False
        # (imported here: `planning/phases.py` reaches this module through `planning/first_run.py`)
        from ...planning.phases import charging_phases

        phases = charging_phases(self.hass, self.entry_id)
        return phases.wiring == 3 and phases.vehicle != 1

    def phase_switching_facts(self) -> dict[str, Any]:
        """For the diagnostics: whether switching is allowed, what the charger is forced to, the budget's count, the
        last switch, a settle, a give-up and how many were given up."""
        return self._phases.facts(dt_util.utcnow(), allowed=self.phase_switch_allowed())

    def _phases_read_back(self) -> int | None:
        switch = self.adapter.phase_switch
        return None if switch is None else switch.phases_now()

    def _phase_switching_kept(self) -> bool:
        """Whether anything about phases is looked at: the option on, or a switch of ours kept or on its way."""
        phases = self._phases
        return self.phase_switching_option or phases.switched_phases is not None or phases.confirming is not None

    def reconcile_phases(self) -> None:
        """Look at the charger's read-back: a switch on its way is confirmed or, past `CONFIRM_S`, given up; with none
        on its way the read-back wins over what is kept (a restart, a switch made by hand, a charger that forgot it at a
        reboot, as Lektrico's switch does), once a switch no longer settles. Nothing with the option off and no switch
        of ours."""
        if not self._phase_switching_kept():
            return
        read_back = self._phases_read_back()
        outcome = self._phases.confirm(read_back, dt_util.utcnow())
        if outcome == "confirmed":
            self._note_phase_switch("confirmed", read_back=read_back)
            self._cancel_phase_confirm()
            _LOGGER.debug(
                "SpotNav charger %s: the charger confirmed %s phase(s)", self.entry_id, read_back
            )
            self._save_memory_soon()
            self._notify()
        elif outcome == "given_up":
            self._phase_switch_given_up(read_back)
        elif not self.phase_switch_settling and self._phases.reconcile(read_back):
            self._note_phase_switch("reconciled", read_back=read_back)
            _LOGGER.info(
                "SpotNav charger %s: the charger reads %s phase(s), which is what it is reckoned on now",
                self.entry_id,
                read_back,
            )
            self._save_memory_soon()
            self._notify()

    def _phase_switch_given_up(self, read_back: int | None) -> None:
        """A switch the charger did not take: logged once per plug-in, counted in the diagnostics, nothing more (the
        person cannot act on it). The charge goes on, by the rules without switching, on what the read-back shows."""
        self._note_phase_switch("given_up", read_back=read_back)
        self._cancel_phase_confirm()
        if not self._phase_warned:
            self._phase_warned = True
            _LOGGER.warning(
                "SpotNav charger %s: the charger did not confirm a phase switch within %.0f s; phase switching is off "
                "for this plug-in, and the charge goes on on %s phase(s)",
                self.entry_id,
                CONFIRM_S,
                1 if read_back == 1 else 3,
            )
        self._save_memory_soon()
        self._notify()

    def _arm_phase_confirm(self) -> None:
        self._cancel_phase_confirm()
        self._phase_confirm_cancel = async_call_later(
            self.hass,
            CONFIRM_S,
            HassJob(self._phase_confirm_due, "SpotNav phase switch confirmation", cancel_on_shutdown=True),
        )

    def _cancel_phase_confirm(self) -> None:
        cancel = self._phase_confirm_cancel
        self._phase_confirm_cancel = None
        if cancel is not None:
            cancel()

    @callback
    def _phase_confirm_due(self, _now: datetime) -> None:
        """`CONFIRM_S` after a switch: confirmed by now, or given up."""
        self._phase_confirm_cancel = None
        if self._shut_down or self._phases.confirming is None:
            return
        read_back = self._phases_read_back()
        by = self._phases.confirm_by
        outcome = self._phases.confirm(read_back, max(dt_util.utcnow(), by) if by is not None else dt_util.utcnow())
        if outcome == "given_up":
            self._phase_switch_given_up(read_back)
        elif outcome == "confirmed":
            self._note_phase_switch("confirmed", read_back=read_back)
            self._save_memory_soon()
            self._notify()

    def set_debug_day(self, day: ChargerDay | None) -> None:
        """Who keeps this charger's plug-ins for the debug bundle across restarts (`debug_day.ChargerDay`): told each
        phase switch, each command the adapter sends and each event the charge-ownership core decides. Diagnostics
        only; nothing it keeps is read back by a decision."""
        self._debug_day = day
        self.adapter.command_listener = None if day is None else day.note_command
        self._runner.on_record = None if day is None else day.note_ownership

    def _note_phase_switch(self, what: str, *, phases: int | None = None, read_back: int | None = None) -> None:
        day = self._debug_day
        if day is not None:
            day.note_phase_switch(what, phases=phases, read_back=read_back)

    def _new_phase_plug_in(self) -> None:
        """A plug-in or an unplug: the switch budget and a give-up start afresh (`PhaseSwitchState.new_plug_in`)."""
        if self._phases.switches or self._phases.given_up or self._phase_warned:
            self._phases.new_plug_in()
            self._phase_warned = False
            self._phase_restore_tried = False
            self._save_memory_soon()

    async def async_switch_phases(self, phases: Literal[1, 3], *, min_current_a: float, counted: bool = True) -> bool:
        """The sun's switch of the charge it runs, `counted` against the plug-in's budget, or the phases of the charge
        it is about to start (not counted: nothing is interrupted). Returns whether the switch went out."""
        async with self._lock:
            return await self._switch_phases_locked(phases, min_current_a=min_current_a, counted=counted)

    async def _switch_phases_locked(self, phases: Literal[1, 3], *, min_current_a: float, counted: bool) -> bool:
        """The switch itself, with the operation lock held. Up to three phases while a charge runs, the minimum
        current is written first (evcc #8572: a charger that jumped from one phase at its maximum to three), and the
        current asked for is lowered to it; the charger does the interruption itself (no pause or resume is sent).
        Then it settles and waits for its read-back (`CONFIRM_S`). A switch that does not go out is given up for the
        plug-in."""
        if self._shut_down:
            return False
        now = dt_util.utcnow()
        if phases == 3 and (self._control_on or self.charging):
            amps = max(int(math.ceil(min_current_a - 1e-9)), int(DEFAULT_MIN_CURRENT_A))
            if self._requested_current_a is not None and self._requested_current_a > amps:
                self._requested_current_a = amps
            outcome = await self._async_assign_current_outcome(amps, reason=WRITE_SOLAR)
            if outcome not in IN_EFFECT_OUTCOMES and self.adapter.capabilities.set_current:
                _LOGGER.debug(
                    "SpotNav charger %s: not switched to three phases, the minimum current did not go out first (%s)",
                    self.entry_id,
                    outcome,
                )
                if counted:
                    self._phases.counted_attempt(now)
                self._note_phase_switch("not_sent", phases=phases)
                await self._async_save_quietly()
                return False
        result = await self.adapter.async_set_phases(phases)
        if not result.sent:
            if counted:
                self._phases.counted_attempt(now)
            read_back = self._phases_read_back()
            self._note_phase_switch("not_sent", phases=phases, read_back=read_back)
            if self._phases.given_up:
                # Already given up (three tried back once): no new give-up, only what the read-back shows.
                if self._phases.reconcile(read_back):
                    self._note_phase_switch("reconciled", read_back=read_back)
            else:
                self._phases.give_up(read_back)
                self._phase_switch_given_up(read_back)
            await self._async_save_quietly()
            return False
        _LOGGER.info("SpotNav charger %s: switching to %s phase(s)", self.entry_id, phases)
        self._phases.sent(phases, now, counted=counted)
        self._note_phase_switch("sent", phases=phases)
        self._arm_phase_confirm()
        # A read-back that already shows it confirms it at once.
        self.reconcile_phases()
        await self._async_save_quietly()
        self._notify()
        return True

    async def _restore_three_phases_locked(self) -> None:
        """Before a start or a take-over that is not the sun's (a plan window, a person's Start, a top-off, the car's
        minimum charge level, Hybrid's grid part), and before any start once phase switching was turned off: a charger forced to one phase by us (our record, a switch to one on its
        way, or a give-up whose read-back showed one) is set back to three, the minimum current first, not counted
        against the budget. After a give-up it is tried once in the plug-in; whether it is sent or confirmed or not, the
        start goes ahead. A charger we never switched is never touched."""
        phases = self._phases
        if phases.switched_phases != 1 and phases.confirming != 1:
            return
        switch = self.adapter.phase_switch
        if switch is None:
            return
        if switch.start_only and (
            self.charging or self.adapter.charging_observation() is None or self._car_drawing() is True
        ):
            # Never mid-charge (Easee, NRGkick, Wattpilot), nor while a charge may run unseen (a status that cannot be
            # read, the car drawing with the control off): the charge goes on as it is, and the next start sets three
            # phases back.
            _LOGGER.debug(
                "SpotNav charger %s: three phases are set back at the next start, not while it charges", self.entry_id
            )
            return
        if phases.given_up:
            if self._phase_restore_tried:
                return
            self._phase_restore_tried = True
        _LOGGER.info("SpotNav charger %s: back to three phases before a charge that is not the sun's", self.entry_id)
        if not await self._switch_phases_locked(3, min_current_a=DEFAULT_MIN_CURRENT_A, counted=False):
            _LOGGER.info(
                "SpotNav charger %s: three phases could not be set back; the charge starts on what the charger is on",
                self.entry_id,
            )

    def self_started_charge(self) -> bool:
        """Whether a charge runs that the charger began by itself (at plug-in, say): nobody here started
        it, it is no plan window's, no Start is on its way, and it is not a person's (one started again
        after a hold). A person's Stop pauses Auto, and nothing automatic decides a charge then."""
        if not self.charging:
            self._stop_sent_at = None
            return False
        stop_sent_at = self._stop_sent_at
        if stop_sent_at is not None and (dt_util.utcnow() - stop_sent_at).total_seconds() < STOP_ACK_S:
            # A stop of ours the charger has not answered yet.
            return False
        return (
            self._owner_origin is None
            and not self._is_plan_charge
            and not self.start_pending
            # A start of ours still on its way: the charger may report charging before its command returns, and the
            # start's owner is the session's only once its result is fed.
            and not self._start_in_flight
            and not self._hold_state.overridden
        )

    @property
    def hold_overridden(self) -> bool:
        """Whether a person started the charge again after the hold, and it is allowed to go on."""
        return self._hold_state.overridden and self.charging

    def _maybe_resend_current(self, event: Any) -> None:
        current = self.adapter.current
        needs_resend = getattr(current, "needs_resend", None)
        if needs_resend is None or event is None or not self.adapter.capabilities.set_current:
            return
        data = getattr(event, "data", None) or {}
        if data.get("entity_id") != self.adapter.status_entity_id:
            return
        old, new = data.get("old_state"), data.get("new_state")
        if needs_resend(old.state if old is not None else None, new.state if new is not None else None):
            self.hass.async_create_task(self._async_resend_current())

    def _maybe_write_after_start(self, event: Any) -> None:
        """A current that found its number unavailable at the start is written once the number is
        there (OCPP's session limit exists only while a transaction runs).
        """
        if not self._start_write_pending or event is None:
            return
        data = getattr(event, "data", None) or {}
        if data.get("entity_id") not in self.adapter.current.retry_entity_ids():
            return
        new = data.get("new_state")
        if new is None or new.state == STATE_UNAVAILABLE:
            return
        self._start_write_pending = False
        self.hass.async_create_task(self._async_write_after_start())

    async def _async_write_after_start(self) -> None:
        """Write the requested current now that the session exists; a refusal is not retried. Under the
        operation lock, so it never lands inside a stop, and no more than the site allows now
        (`_site_capped_amps`): the start that deferred it may be long past. Nothing once the controller shuts down:
        a queued write is not a hand-back."""
        async with self._lock:
            if self._shut_down:
                return
            amps = self._requested_current_a
            if amps is None or not self.adapter.capabilities.set_current:
                return
            await self._async_assign_current_outcome(amps, reason=WRITE_SESSION_START, capped=True)

    async def _async_resend_current(self) -> None:
        """Send the last requested current again, the limit having been cleared by the charger. Under the
        operation lock, so it never lands inside a stop. No more than the site allows now: the request may
        be far above what load balancing has the charger at (`_site_capped_amps`). Nothing once the controller shuts
        down: a queued write is not a hand-back."""
        async with self._lock:
            if self._shut_down:
                return
            amps = self._requested_current_a
            if amps is None:
                return
            await self._async_assign_current_outcome(amps, reason=WRITE_RESEND, capped=True)

    def _watched_control_entities(self) -> list[str]:
        """The charge control and whatever else reports the charging state, each once."""
        entity_ids = [self.charge_control]
        for entity_id in self.adapter.state_entity_ids():
            if entity_id not in entity_ids:
                entity_ids.append(entity_id)
        return entity_ids

    def _async_arm_progress_listener(self) -> None:
        """Watch the facts the vehicle-side observation depends on, for this controller's life.

        Passive: no writes, no service calls. A charger with no unique connector target still watches its
        charge control; missing connector facts are reported as `unknown`.
        """
        if self._progress_listener_cancel is not None:
            return
        entity_ids = self._watched_control_entities()
        target = self.ocpp_target
        if target is not None:
            entity_ids.append(
                connector_sensor_entity_id(self.hass, target, STATUS_CONNECTOR_KEY)
            )
            entity_ids.append(
                connector_sensor_entity_id(self.hass, target, CURRENT_IMPORT_KEY)
            )
        entity_ids.extend(
            entity_id
            for entity_id in (
                *self.adapter.current_entity_ids,
                *self.adapter.current.retry_entity_ids(),
                *((self.power_entity_id,) if self.power_entity_id else ()),
            )
            if entity_id not in entity_ids
        )
        self._progress_listener_cancel = async_track_state_change_event(
            self.hass, entity_ids, self._async_progress_state_changed
        )
        self._phase_timer_cancel = async_track_time_interval(
            self.hass, self._async_sample_phases, PHASE_SAMPLE_INTERVAL, cancel_on_shutdown=True
        )
        # A car at 0 A reports nothing new: the plan's charge is looked at regularly as well as at each report.
        self._plan_watch_cancel = async_track_time_interval(
            self.hass, self._look_at_plan_charge_timer, PLAN_WATCH_INTERVAL, cancel_on_shutdown=True
        )
        # One evaluation now, so the value is honest before anything reads it. A predicate that
        # already holds begins a new grace period, the only honest thing a restart can do.
        self._charge_progress.evaluate()
        # A charge that already runs is not "seen" later: only a start after this point is.
        self._hold.observe(self._control_observation)
        # A person's Stop kept across the restart, at a charger that says nothing now: the car's sensor stands in.
        self._watch_car_plug()
        first = self.adapter.vehicle_connected()
        token = self._runner.begin(
            early=None
            if first is None
            else core_events.PlugIn(previous=None)
            if first
            else core_events.Unplug(previous=None)
        )
        self._last_connected = first
        if first:
            # Found connected at start: not a plug-in this controller saw.
            self._first_known_connected_at = dt_util.utcnow()
        if self._plugged is not None:
            # The first connection known since the restart: a car gone meanwhile ended its plug-in.
            try:
                self._tell_connection_observer(None, self._plugged)
            finally:
                self._runner.end(
                    token,
                    core_events.PlugIn(previous=None)
                    if self._plugged
                    else core_events.Unplug(previous=None),
                )
        else:
            self._runner.cancel(token)

    def charge_phase_currents(self) -> tuple[float | None, ...] | None:
        """The charger's measured current per phase: its own three current entities, else its site's
        measurement of it; `None` when neither tells the phases apart.
        """
        own = self.adapter.measured_phase_currents_a()
        if own is not None:
            return own
        from ...planning.first_run import site_for_charger
        from ...runtime import site_controller_for

        site = site_for_charger(self.hass, self.entry_id)
        controller = None if site is None else site_controller_for(self.hass, site.entry_id)
        measured = None if controller is None else controller.charger_measured_current(self.entry_id)
        if measured is None:
            return None
        return tuple(
            value.value if value.problem is None else None for value in (measured.l1, measured.l2, measured.l3)
        )

    @callback
    def _async_sample_phases(self, _now: datetime | None = None) -> None:
        """One look at which phases carry the charge; a finished charge is taken into what is learned."""
        from ...planning.phases import async_record_charge_phases

        observed = self._phase_observer.sample(
            self.charging,
            self.charge_phase_currents(),
            # A charge forced to one phase, or one whose switch settles, says nothing about the car (`phases.py`).
            switched=self.switched_phases == 1 or self.phase_switch_settling,
        )
        if observed is not None:
            self.hass.async_create_task(async_record_charge_phases(self.hass, self.entry_id, observed))

    def _async_disarm_progress_listener(self) -> None:
        """Drop the observation's subscription, if one is held."""
        if self._progress_listener_cancel is not None:
            self._progress_listener_cancel()
            self._progress_listener_cancel = None
        if self._phase_timer_cancel is not None:
            self._phase_timer_cancel()
            self._phase_timer_cancel = None
        if self._plan_watch_cancel is not None:
            self._plan_watch_cancel()
            self._plan_watch_cancel = None

    def resolve_current(self) -> ResolvedCurrent:
        """The best available answer to "what current will this charger use": the last amps
        SpotNav requested if known, else the current-limit entity's usable live setpoint, else
        unknown. See `ResolvedCurrent` for why `source` must be kept.
        """
        if self._requested_current_a is not None:
            return ResolvedCurrent(self._requested_current_a, "requested")
        setpoint = self._current_limit_entity_value()
        if setpoint is not None:
            return ResolvedCurrent(setpoint, "setpoint")
        return ResolvedCurrent(None, "unknown")

    def balancing_current(self) -> ResolvedCurrent:
        """What load balancing reckons this charger asks for (`resolve_current`), never unknown while it charges.

        A charge running with no current on record and no usable setpoint (a charge the charger began by itself, or one
        whose record a restart lost) would leave the regulator nothing to work from (`requested_current_unknown`), and
        the charge would run unregulated at whatever the charger was last given. It is reckoned instead at the charging
        current the person set, else the plan's, else `ASSUMED_CURRENT_A` capped by the current-limit entity's maximum:
        the regulator then lowers it to what the fuse allows, as any charge. Said once per charge. Not a request: the
        hand-back (`async_restore_current`) still reads `resolve_current`."""
        resolved = self.resolve_current()
        if resolved.amps is not None or not self.charging:
            self._assumed_told = False
            return resolved
        amps = self._setting_amps()
        why = "the charging current set"
        if amps is None and self.plan is not None:
            amps, why = self.plan.amps, "the plan's current"
        if amps is None:
            amps, why = ASSUMED_CURRENT_A, f"{ASSUMED_CURRENT_A} A"
        maximum = None
        if self.current_limit:
            state = self.hass.states.get(self.current_limit)
            maximum = None if state is None else _safe_float(state.attributes.get("max"))
        if maximum is not None and DEFAULT_MIN_CURRENT_A <= maximum < amps:
            # Never reckoned above what the charger can take, whichever current it came from.
            amps, why = int(maximum), "the current limit's maximum"
        if not self._assumed_told:
            self._assumed_told = True
            _LOGGER.info(
                "SpotNav charger %s: a charge runs with no current on record; load balancing reckons it at %s A (%s), "
                "so it is regulated",
                self.entry_id,
                amps,
                why,
            )
        return ResolvedCurrent(amps, "assumed")

    def validate_plan(self, plan: ChargingPlan) -> ChargingPlan:
        """The shared plan rules for a plan however built. Pure: nothing stored, timed or notified."""
        windows = plan.windows
        if not 1 <= len(windows) <= MAX_SCHEDULE_PERIODS:
            # `periods=[]` on a typed plan means no window list, which `windows` reads as the single
            # `start`/`end`; a count outside the bound is refused whatever the shape.
            raise ValueError(
                f"Schedule must contain between one and {MAX_SCHEDULE_PERIODS} periods"
            )
        previous_end: datetime | None = None
        for start, end in windows:
            if end <= start:
                raise ValueError("Period end must be after its start")
            if previous_end is not None and start < previous_end:
                raise ValueError("Charging periods must be ordered and must not overlap")
            previous_end = end
        if plan.end_time <= dt_util.utcnow():
            raise ValueError("End time must be in the future")
        if plan.end_time > dt_util.utcnow() + timedelta(days=7):
            raise ValueError("End time must be within seven days")
        self._validate_amps(plan.amps)
        return plan

    async def async_install(self, plan: ChargingPlan) -> None:
        """Store and activate an already validated plan exactly once, or change nothing.

        Order matters: check the live current bounds, persist, then adopt in memory and arm.

        * a validation failure changes nothing;
        * a storage failure restores the previous in-memory plan and target record, so no timer, listener
          or service call happens;
        * a failure while arming rolls back to the previous plan, in storage and memory, because timers that
          do not match the plan would charge at hours nobody asked for; a rollback that itself fails has its
          own stable code.

        Returns `None` on success, else a `ChargingExecutionError`. Nothing is notified on failure. Held
        under the operation lock.
        """
        async with self._lock:
            await self._install_locked(plan)

    async def _install_locked(self, plan: ChargingPlan) -> None:
        """The installation itself. Runs with the operation lock held."""
        # Re-run on purpose: this method is also reachable directly, and the cost is one entity read.
        self._validate_amps(plan.amps)
        previous_plan = self.plan
        previous_target_stop = self._target_stop
        token = self._runner.begin()
        window_open = False
        try:
            # A new plan replaces the one a top-off finished: its windows decide from here.
            self._clear_top_off()
            self.plan = plan
            # The plan this record described is being replaced.
            self._target_stop = None
            # A new plan with no window open now ends the wish a balancing pause interrupted, and whose charge it was
            # with it (the core decides it).
            window_open = self.plan_window_active_now
        finally:
            self._runner.end(token, core_events.PlanInstalled(window_open=window_open))
        try:
            await self._async_save()
        except Exception as err:
            self.plan = previous_plan
            self._target_stop = previous_target_stop
            raise ChargingExecutionError(
                EXECUTION_STORAGE_FAILED, "the charging plan could not be stored"
            ) from err
        try:
            # A schedule that arrives already satisfied ends at once rather than booking unusable
            # quarter-hours. Satisfied by the stop of the plan it replaces (the re-arm opening its window, or the
            # check below), it ends on that stop's record (`_standing_target_stop`).
            self._replaced_target_stop = previous_target_stop
            try:
                await self._reschedule_locked()
                await self._enforce_target_locked()
            finally:
                self._replaced_target_stop = None
        except Exception as err:
            await self._rollback_install(previous_plan, previous_target_stop, err)
            if isinstance(err, ChargingExecutionError):
                raise
            raise ChargingExecutionError(
                EXECUTION_RESCHEDULE_FAILED, "the charging plan could not be armed"
            ) from err
        self._notify()

    async def _rollback_install(
        self,
        plan: ChargingPlan | None,
        target_stop: dict[str, Any] | None,
        cause: BaseException,
    ) -> None:
        """Put the previous plan back, in memory and storage. Best effort, and named."""
        self._cancel_timers()
        self.plan = plan
        self._target_stop = target_stop
        try:
            await self._async_save()
            await self._reschedule_locked()
        except Exception as err:  # noqa: BLE001 - reported as a rollback failure, not raised raw
            _LOGGER.error(
                "Rolling back a failed SpotNav installation also failed: %s",
                type(err).__name__,
            )
            raise ChargingExecutionError(
                EXECUTION_ROLLBACK_FAILED,
                "the previous charging plan could not be restored",
            ) from cause

    async def async_cancel(self, *, by_person: bool = False) -> None:
        """Stop charging and remove the active schedule. One operation, one lock. `by_person` as for `async_stop`."""
        async with self._lock:
            if self._runner.depth:
                await self._stop_locked(clear_schedule=True, by_person=by_person)
                return
            await self._core_direct_stop(self._stop_locked(clear_schedule=True, by_person=by_person), True)

    async def async_follow_schedule(self) -> None:
        """Immediately restore the charger state required by the saved plan."""
        async with self._lock:
            await self._follow_locked()

    async def _follow_locked(self) -> None:
        """The follow itself. Runs with the operation lock held."""
        if self.plan is None:
            raise HomeAssistantError("No charging schedule is active")
        await self._reschedule_locked()

    async def async_start(
        self, amps: int | None = None, *, manual: bool = False, cause: str | None = None
    ) -> bool:
        """Start charging: a window opening, a manual button, or a webhook `start` action.
        Takes the operation lock and delegates to `_start_locked`. `False` when the start command
        was not executed (the charge control is unavailable), so no caller may claim a start.
        `cause` is who asked, for the charge session record (`START_CAUSE_*`); a manual start says so.
        """
        async with self._lock:
            if self._runner.depth:
                # Inside a feed of the execution boundary's (a person's Start, the sun's): that feed is the event.
                return await self._start_locked(amps, manual=manual, cause=cause)
            # Decided where it begins (its facts are known up front), as a person's Start through the boundary is: what
            # the car ended is a person's to overrule before the command goes out, and
            # while the command is on its way the core knows a start of its own awaits its result, so nothing takes
            # the charge the charger begins meanwhile for one it began by itself (the sun's take-over).
            token = self._runner.begin(early=core_events.DirectStart(manual=manual, cause=cause))
            outcome = CommandOutcome(False)
            try:
                executed = await self._start_locked(amps, manual=manual, cause=cause)
                outcome = self._core_start_outcome(executed)
                return executed
            finally:
                self._runner.end(
                    token, core_events.DirectStart(manual=manual, cause=cause), outcome=outcome
                )

    def consume_start_cause(self) -> str | None:
        """Who started the charge that is now running, once: the last accepted Start's cause if it was
        sent within `START_CAUSE_TTL_S`, else `None` (the charger started by itself or something else
        started it). Read by the session recorder (`sessions/recorder.py`).
        """
        hint = self._start_cause
        self._start_cause = None
        if hint is None or (dt_util.utcnow() - hint[1]).total_seconds() > START_CAUSE_TTL_S:
            return None
        return hint[0]

    def set_start_cap(
        self,
        cap: Callable[[], float | None] | None,
        *,
        reserve: Callable[[float | None], None] | None = None,
        record: Callable[[float, str], None] | None = None,
    ) -> None:
        """Set (or clear) what a start may give the car: the site's allowance in amps while active
        control is on and the measurements are usable, else `None` (no cap). `reserve` is told what a
        capped start took (`None` when it did not go out), so the site gives a second start in the same
        tick only what is left. `record` is told every current that goes to the charger by any path but
        the site's own regulator (a start, a resend after a blip, the deferred session write, the sun's
        own write), with its reason: the site's damper and step guard then know what is on the charger,
        and an overload never reads as "no change" against an older, lower value."""
        self._start_cap = cap
        self._start_reserve = reserve if cap is not None else None
        self._site_record = record if cap is not None else None

    def set_test_hold(self, holds: Callable[[], bool] | None, *, refused: Callable[[], None] | None = None) -> None:
        """Set (or clear) the site's hold of its chargers during a person's hardware test (`site/charger_test_hold.py`):
        while `holds` answers true, no start of this charger goes out (`_held_for_test`), and `refused` is told."""
        self._test_hold = holds
        self._test_hold_refused = refused if holds is not None else None

    def _held_for_test(self) -> bool:
        """Whether the site's hardware test holds this charger stopped now. A probe that fails holds nothing: the
        charger then stays counted at its current in the home battery's cap, which is the side that is safe."""
        holds = self._test_hold
        if holds is None:
            return False
        try:
            held = bool(holds())
        except Exception:  # noqa: BLE001 - see the docstring
            _LOGGER.debug("SpotNav charger %s: the hardware test's hold could not be read", self.entry_id, exc_info=True)
            return False
        if held and self._test_hold_refused is not None:
            try:
                self._test_hold_refused()
            except Exception:  # noqa: BLE001 - only what is armed again at the release
                _LOGGER.debug("Telling the site about a refused start failed", exc_info=True)
        return held

    def _site_capped_amps(self, amps: float) -> float:
        """`amps`, but never more than the site allows this charger now (`set_start_cap`), and never
        below the charger's minimum on that account: a write that is not a start cannot be refused (the
        charger may already run on a cleared limit), and the site's regulator lowers or pauses from there,
        knowing what was written (`_tell_site`)."""
        allowance = self._start_allowance_a()
        if allowance is None:
            return amps
        # Not a start: a running charge's floor (`running_min_current_a`) is the least it is written at.
        floor = self.running_min_current_a
        return min(amps, max(amps_at_floor(floor, floor), amps_at_floor(allowance, floor)))

    @property
    def start_needs_a(self) -> float:
        """The least allowance a capped start of this charger goes out at (`_start_needs_a` of its start floor)."""
        return self._start_needs_a(self.min_current_a)

    @staticmethod
    def _start_needs_a(floor: float) -> float:
        """The least allowance a capped start goes out at: the floor, and for a floor below 6 A (a DC charger's, given a
        power whose grid draw at the lowest limit is not yet measured) `EVDC_START_MARGIN_A` more, so a start at the
        floor never takes the whole allowance."""
        if floor < DEFAULT_MIN_CURRENT_A:
            return floor + EVDC_START_MARGIN_A
        return floor

    def _tell_site(self, amps: float, reason: str) -> None:
        """Tell the site a current that went to the charger outside its regulator. Never raises."""
        record = self._site_record
        if record is None:
            return
        try:
            record(float(amps), reason)
        except Exception:  # noqa: BLE001 - a failing note must not fail the write; the regulator's check still holds
            _LOGGER.debug("Telling the site about a written current failed", exc_info=True)

    def _written_amps(self, amps: int, outcome: str) -> float:
        """What the charger carries after an in-effect write of `amps`: the adapter may have written more
        (Easee's start floor), and an unchanged write leaves what the charger reports. The higher of the
        two, the safe side for a fuse."""
        current = self.adapter.current
        known: float | None
        if outcome == ASSIGN_UNCHANGED:
            known = current.setpoint_a()
        else:
            known = getattr(current, "last_written_a", None)
        return float(amps if known is None else max(amps, known))

    def _reserve_start(self, amps: float | None) -> None:
        reserve = self._start_reserve
        if reserve is None:
            return
        try:
            reserve(amps)
        except Exception:  # noqa: BLE001 - a failing reservation must not block a start; the regulator still follows
            _LOGGER.debug("Start reservation failed", exc_info=True)

    def _start_allowance_a(self) -> float | None:
        cap = self._start_cap
        if cap is None:
            return None
        try:
            return cap()
        except Exception:  # noqa: BLE001 - a failing cap must not block a start; the regulator still follows
            _LOGGER.debug("Start cap failed", exc_info=True)
            return None

    @property
    def stop_settling(self) -> bool:
        """Whether a stop of ours is on its way and the charger has not been seen to start again since
        (`_stop_settling`): a charger still reporting the charge meanwhile is that stop not answered yet."""
        return self._stop_settling()

    @property
    def start_held_by_balancing(self) -> bool:
        """Whether the last start was held back by load balancing for want of room below the floor (it waits for
        the regulator's resume), read where that start returned `False`: the start's own outcome, not the memory."""
        return self._start_held_back

    @property
    def paused_by_balancing(self) -> bool:
        """Whether the charger is stopped because load balancing paused it, and nothing has stopped
        or started it since (a person's Stop, a window's end, a target stop all clear it)."""
        return self._balancing.paused and not self.charging

    @property
    def safety_gap_running(self) -> bool:
        """Whether the charge load balancing holds back was stopped for safety less than its gap ago
        (`safety_resume_gap_s`, growing with each safety stop of the plug-in): the core refuses its resume until then,
        so the regulator does not ask, nor does the battery probe (one refused resume per pass otherwise)."""
        session = self._runner.session
        if not session.held_for_safety or session.safety_stopped_at is None:
            return False
        since = (dt_util.utcnow() - session.safety_stopped_at).total_seconds()
        return 0 <= since < safety_resume_gap_s(session)

    @property
    def balancing_stop_on_its_way(self) -> bool:
        """Whether load balancing's stop is on its way (`_regulated_stop`, from its decision to its result). The core
        holds the charge back only once that result comes, so a look at the charge in between (the charger already
        reads off) must take it for balancing's pause, as after the result."""
        return self._balancing_stop_in_flight

    @property
    def paused_charge_origin(self) -> str | None:
        """What the charge load balancing holds back was (`manual` for a person's), or `None`."""
        return None if self._balancing.charge is None else self._balancing.charge[0]

    def balancing_holds(self, origin: str) -> bool:
        """Whether load balancing holds a charge of `origin` back, to give it back when there is room."""
        return self._balancing.paused and self._balancing.charge is not None and self._balancing.charge[0] == origin

    async def async_take_min_soc_charge(self, origin: str) -> None:
        """The car reached its minimum charge level and the strategy takes the floor's charge over with no command
        (the execution boundary decided it, in its feed): a plan window open now (`plan_window`) or the sun
        (`solar`), which decides it on its next reading."""
        async with self._lock:
            # The core handed the floor's charge over in the boundary's feed, before this (`MinSocEnd`).
            if self._owner_origin != origin:
                return
            _LOGGER.info("SpotNav charger %s: the car is at its minimum charge level; %s takes the charge over", self.entry_id, origin)
            await self._async_save_quietly()
            self._notify()

    async def async_clear_plan_keep_charge(self, *, dropped: bool = False) -> None:
        """Clear the plan without touching the charger: the strategy left it while a charge that is not the plan's
        runs (the car's minimum charge level's), decided in the strategy change's feed. `dropped`: nothing fed the
        core this clear (a plan whose settings are gone, `AutoExecutor._clear_superseded_locked`), so it is fed as
        a dropped plan (`PlanDropped`), as `async_drop_plan` feeds it."""
        async with self._lock:
            if not dropped:
                await self._end_plan_locked()
                return
            token = self._runner.begin()
            try:
                await self._end_plan_locked()
            finally:
                self._runner.end(token, core_events.PlanDropped())

    async def async_confirm_plan_revision(self, identity: str, revision: int) -> None:
        """A calculation of settings revision `revision` proposed what the installed plan `identity` already does: the
        plan carries that revision from now, saved with it (`AutoExecutor._confirm_revision`). The plan is the same
        object; nothing else of it changes."""
        async with self._lock:
            plan = self.plan
            if plan is None or not plan.auto_owned or plan.auto_identity != identity:
                return
            current = plan.auto_settings_revision
            if current is not None and current >= revision:
                return
            plan.auto_settings_revision = revision
            await self._async_save_quietly()
            self._notify()

    async def async_end_superseded_plan(self) -> bool:
        """A settings change whose answer is to wait superseded the plan (`AutoExecutor._clear_superseded_locked`),
        decided under this controller's lock, so no start of ours is half way:

        * the plan's own charge whose control reads on is stopped and the plan cleared; the core decides the stop
          (`PlanSuperseded`): one a person, the car's minimum level, the sun or the hybrid hand-off owns goes on and
          only the plan is cleared;
        * the plan's own charge that cannot be seen (its control unreadable, or a start of ours not answered yet)
          keeps the plan: dropped now, the charge would run on with nothing to stop it. The boundary decides again at
          this controller's next change;
        * otherwise the plan is cleared touching no charge (fed as a dropped plan), and a charge of it load balancing
          holds back is not given back.

        Nothing is told: the charge did not stop unexpectedly. Returns whether the plan was cleared (`False`: kept, also
        when the core could not decide)."""
        async with self._lock:
            if self.plan is None:
                return True
            if self._owner_origin == "plan_window" and not self._control_on:
                if self._control_observation is None or self._core_start_pending():
                    _LOGGER.debug(
                        "SpotNav charger %s: the earlier plan's charge cannot be seen yet; the plan is kept until it can",
                        self.entry_id,
                    )
                    return False
            if not (self._owner_origin == "plan_window" and self._control_on):
                if self.balancing_holds("plan_window"):
                    # The plan's charge load balancing paused is not wanted any more: not given back.
                    self.forget_balancing_pause()
                token = self._runner.begin()
                try:
                    await self._end_plan_locked()
                finally:
                    self._runner.end(token, core_events.PlanDropped())
                return True
            token = self._runner.begin()
            facts = self._core_facts(
                lambda: {
                    "control_on": self._control_on,
                    "handed_off": self._core_handed_off(),
                    **self._core_hold_facts(),
                },
                core_events.PlanSuperseded.kind,
                token=token,
            )
            outcome: CommandOutcome | None = None
            try:
                verdict = None if facts is None else self._runner.verdict(core_events.PlanSuperseded(**facts), token)
                if verdict is None:
                    return False
                if ("stop", "superseded") in verdict:
                    _LOGGER.info(
                        "SpotNav charger %s: the settings changed and the answer for them is to wait; stopping the "
                        "earlier plan's charge",
                        self.entry_id,
                    )
                    outcome = CommandOutcome(False)
                    await self._stop_locked(clear_schedule=True)
                    outcome = self._core_stop_outcome(True)
                    return self.plan is None
                await self._end_plan_locked()
                return True
            finally:
                self._core_end_event(token, facts, lambda: core_events.PlanSuperseded(**facts), outcome=outcome)

    def forget_balancing_pause(self) -> None:
        """The wish to charge is gone (Auto paused by a person, say): balancing's pause is not a charge
        to resume any more, and whose charge it was goes with it. Fed to the core (`BalancingDropped`)."""
        if not self._balancing.paused:
            return
        self._runner.feed(core_events.BalancingDropped())
        self._save_memory_soon()

    async def async_battery_probe_start(self, amps: int, *, capped: bool = False) -> bool:
        """Resume a charge that load balancing paused, at `amps`, as a battery probe.

        Only while `paused_by_balancing`. The charge restarts at `amps` (the car's minimum), but the
        request on record is kept: the plan's current stays what the car is climbing to. Takes the
        operation lock, after the execution boundary's gate (`_automatic`). `False` when nothing was started.
        """
        async with self._automatic(AUTOMATIC_BALANCING_RESUME):
            token = self._runner.begin()
            charging = self._core_facts(
                lambda: {"charging": self.charging}, core_events.BalancingResume.kind, token=token
            )
            note: dict[str, Any] = {"outcome": None, "token": token}
            try:
                return await self._battery_probe_start_locked(amps, capped, note)
            finally:
                self._core_end_event(
                    token, charging, lambda: core_events.BalancingResume(**charging), outcome=note["outcome"]
                )

    async def _battery_probe_start_locked(self, amps: int, capped: bool, note: dict[str, Any]) -> bool:
        """`async_battery_probe_start` itself, with the boundary's lock and the operation lock held."""
        origin, _plan_charge = self._balancing.charge or (None, False)
        # The core decides who may resume and when (the gate, a safety stop's gap). No verdict: nothing is started.
        verdict = self._runner.verdict(core_events.BalancingResume(charging=self.charging), note["token"])
        if verdict is None or self._shut_down or ("start", "balancing_resume") not in verdict:
            return False
        kept = self._requested_current_a
        # The charge balancing paused goes on as what it was: the plan's, a person's or the sun's. One that does not go
        # out (no room still, the command failed) is still the one balancing holds back, unless the car was unplugged
        # meanwhile: the resume's result decides it.
        note["outcome"] = CommandOutcome(False)
        executed = await self._start_locked(amps, capped=capped, cause=None if origin in (None, "manual") else origin)
        note["outcome"] = CommandOutcome(executed)
        if not executed:
            return False
        # A charge the charger began by itself stays its own (no origin), not a start with no cause. The resume's result
        # gives the session its owner (the charge it paused), saved with that decision; the session record still
        # learns who started it.
        if self._start_cause is not None and origin is not None:
            self._start_cause = (origin, self._start_cause[1])
        if kept is not None and self._requested_current_a != kept:
            self._requested_current_a = kept
            await self._async_save()
            self._notify()
        return True

    async def _start_locked(
        self,
        amps: int | None = None,
        *,
        manual: bool = False,
        cause: str | None = None,
        capped: bool = True,
    ) -> bool:
        """The start itself, with the operation lock held (`_start_command_locked`). A start of ours is on its way
        (`_start_in_flight`) from the moment the charge is SpotNav's until this returns."""
        try:
            return await self._start_command_locked(amps, manual=manual, cause=cause, capped=capped)
        finally:
            self._start_in_flight = False

    async def _retry_power_start_write(self, amps: int, outcome: str) -> str:
        """A DC charger's session-start limit write that was held by the write interval or failed, tried once more
        once the interval allows (at most the policy's interval). Under `_assign_lock`."""
        if outcome not in (ASSIGN_RATE_LIMITED, ASSIGN_WRITE_FAILED):
            return outcome
        # A failed write took its place in the write interval too: the retry waits for it.
        wait_s = self.adapter.current.wait_s()
        if wait_s > max(self.adapter.policy.min_interval_s, 1.0):
            return outcome
        if wait_s > 0:
            await power_start_retry_sleep(wait_s)
        return await self._assign_current_locked(amps, verify=False, reason=WRITE_SESSION_START)

    def _power_start_limit_ok(self, outcome: str | None, amps: int | None) -> bool:
        """Whether a DC charger may be started: the session-start limit is in effect, or the limit it carries reads
        at or below what it may draw now (`amps`, the current the start asked for within the site's allowance; with
        none, the allowance, else its ceiling). Started otherwise, it would charge at whatever its register holds, up
        to its whole rating."""
        if outcome in IN_EFFECT_OUTCOMES:
            return True
        bound: float | None = amps
        if bound is None:
            bound = self._start_allowance_a()
        if bound is None:
            ceiling = getattr(self.adapter.current, "max_a", None)
            bound = ceiling() if callable(ceiling) else None
        carried = self.adapter.current.read_back_a()
        return bound is not None and carried is not None and carried <= bound

    async def _hold_start_for_room(
        self, manual: bool, cause: str | None, allowance: float, floor: float
    ) -> None:
        """A start load balancing held back for want of room (`allowance` below `floor`): the charge that was asked
        for waits for headroom as what it is (the plan's, a person's, the sun's), as the start's result says
        (`balancing_held`, which the core keeps); the regulator's resume gives it back that origin."""
        # Said once per hold-back: a start asked again at each look while there is no room logs at debug.
        _LOGGER.log(
            logging.DEBUG if self._start_held_back else logging.INFO,
            "SpotNav charger %s: not started, the site allows %.1fA (below the %sA floor)",
            self.entry_id,
            allowance,
            floor,
        )
        self._start_held_back = True
        await self._async_save()
        self._notify()

    async def _start_command_locked(
        self,
        amps: int | None = None,
        *,
        manual: bool = False,
        cause: str | None = None,
        capped: bool = True,
    ) -> bool:
        """The start itself, with the operation lock held: record the requested current (if known) and
        start charging.

        * `manual` marks a person deciding to charge. It clears any recorded target stop and is not vetoed
          by a reading at or above the target: with no plan there is nothing to enforce. The veto lives in
          `_async_start_window`, which only the scheduled path uses.
        * `requested_current_a` is set only from an explicit request: the `amps` argument, else the current the
          person set (`_setting_amps`: a plan made at an older one is stale), else the active plan's amps. Otherwise it is preserved across a stop and never backfilled from the entity's live
          setpoint; with nothing known it stays `None`, never 0.
        * The request is recorded, not applied, unless this charger opted in to `ChangeConfiguration`
          (`CONF_CURRENT_CONTROL`). By default the current-limit entity is never written, since that would
          send a persistent charging profile. The recorded request is what the dashboard reports and what
          the load balancer computes against.
        * A start that is not the sun's sets a charger forced to one phase back to three first
          (`_restore_three_phases_locked`): only the sun's charges switch phases. So does a start of the sun's once
          phase switching was turned off: the next start of any kind leaves the one phase we set behind. A charge that
          runs when the setting is turned off is left as it is (no extra interruption).
        """
        self._start_held_back = False
        if self._held_for_test():
            # A person's hardware test holds every charger of the site stopped (`site/charger_test_hold.py`): nothing
            # goes out, as a start whose control is unavailable. Its plan is armed again when the hold ends.
            _LOGGER.debug("SpotNav charger %s: not started, a hardware test of the site runs", self.entry_id)
            self._notify()
            return False
        if manual or cause != "solar" or not self.phase_switching_option:
            await self._restore_three_phases_locked()
        # Whatever balancing paused before is over (this start is a charge of its own), and a person's start overrules
        # what the car ended before: the core decided both where the start began.
        if manual and self._target_stop is not None:
            self._target_stop = None
            await self._async_save()
        explicit_amps = amps if amps is not None else self._setting_amps()
        if explicit_amps is None and self.plan is not None:
            explicit_amps = self.plan.amps
        if explicit_amps is None and manual:
            # A person's Start with no current named and no plan (a paused Auto keeps none): the last current
            # asked for, so the start is still capped by load balancing as every start is.
            explicit_amps = self._requested_current_a
        reserved = False
        # A DC charger (`CURRENT_CONTROL_POWER`) is started only with its power limit in effect (`_power_start_limit_ok`).
        start_limit_ok = True
        if self.is_switch_only:
            # A charger whose current cannot be set draws its whole switched current from the moment it starts: with
            # active control on it starts only where the site has room for all of it, and the request is recorded
            # (never written). Held back, the charge waits for the regulator's resume as any held-back start does.
            if explicit_amps is not None:
                self._validate_amps(explicit_amps)
                self._requested_current_a = explicit_amps
            needed = self.switched_current().amps
            switch_too_low: float | None = None
            try:
                async with self._assign_lock:
                    allowance = self._start_allowance_a() if capped else None
                    if allowance is not None and allowance < needed:
                        switch_too_low = allowance
                    elif allowance is not None:
                        self._reserve_start(math.ceil(needed - 1e-9))
                        reserved = True
                if switch_too_low is None and explicit_amps is not None:
                    await self._async_save()
            except BaseException:
                if reserved:
                    self._reserve_start(None)
                raise
            if switch_too_low is not None:
                await self._hold_start_for_room(manual, cause, switch_too_low, needed)
                return False
        elif explicit_amps is not None:
            self._validate_amps(explicit_amps)
            self._requested_current_a = explicit_amps
            too_low: float | None = None
            try:
                # Under `_assign_lock` from the allowance to the write: a regulator write lowering this charger
                # that is on its way lands first, and the start never sends a current decided before it.
                async with self._assign_lock:
                    # With active control on, a start never gives the car more than the site allows now:
                    # `min(request, allowance)`, and no start at all below the floor (the request stays on
                    # record, so the regulator resumes the charge when headroom returns).
                    allowance = self._start_allowance_a() if capped else None
                    floor = self.min_current_a
                    if allowance is not None and allowance < self._start_needs_a(floor) - 1e-9:
                        too_low = allowance
                    else:
                        if allowance is not None:
                            explicit_amps = min(explicit_amps, amps_at_floor(allowance, floor))
                            # Taken now, before the next await: a start beside this one in the same tick on the
                            # same site reads the allowance less this.
                            self._reserve_start(explicit_amps)
                            reserved = True
                        if self.current_control == CURRENT_CONTROL_CHANGE_CONFIGURATION:
                            await self._assign_current_locked(
                                explicit_amps, verify=False, reason=WRITE_SESSION_START
                            )
                        elif self._writes_current_at_start and not self.adapter.policy.ignored_while_paused:
                            outcome = await self._assign_current_locked(
                                explicit_amps, verify=False, reason=WRITE_SESSION_START
                            )
                            if self.current_control == CURRENT_CONTROL_POWER and not self._control_on:
                                # Start is about to be pressed: only with this limit in effect.
                                outcome = await self._retry_power_start_write(explicit_amps, outcome)
                                start_limit_ok = self._power_start_limit_ok(outcome, explicit_amps)
                            # A session-bound number is not there before the session: write when it appears.
                            self._start_write_pending = (
                                outcome == ASSIGN_TARGET_UNAVAILABLE and self.adapter.policy.session_bound
                            )
                if too_low is None and start_limit_ok:
                    await self._async_save()
            except BaseException:
                # Nothing went out: the site's margin is not on its way to this charger.
                if reserved:
                    self._reserve_start(None)
                raise
            if too_low is not None:
                await self._hold_start_for_room(manual, cause, too_low, self._start_needs_a(self.min_current_a))
                return False
        elif self.current_control == CURRENT_CONTROL_POWER and self._writes_current_at_start and not self._control_on:
            # No current named: the limit the charger carries must still be within what it may draw.
            start_limit_ok = self._power_start_limit_ok(None, None)
        if not start_limit_ok:
            if reserved:
                self._reserve_start(None)
            _LOGGER.warning(
                "SpotNav charger %s: the DC charger is not started; its power limit could not be set to what the site "
                "allows, and it would start at %s A",
                self.entry_id,
                self.adapter.current.read_back_a(),
            )
            self._notify()
            return False
        executed = True
        # From here the charge is SpotNav's, whoever asked (a window, a manual Start, a webhook,
        # solar or hybrid execution): the hold of a charge that starts by itself leaves it alone.
        was_owner = self._core_owner
        self._start_in_flight = True
        was_unfed = self._command_unfed
        # The start's owner (a plan window's start is the plan's; a person's, the sun's or a webhook's is not, and
        # stays outside the stop of a charge that strays from a replaced plan), until its result is fed at the feed's
        # end.
        self._command_unfed = SENT_START
        if not self._control_on:
            # Recorded before the first await: an accepted Start the charger has not answered is not
            # a failure, and the observation must not blame the car (see `charge_progress.py`).
            sent_at = self._start_sent_at = dt_util.utcnow()
            self._last_switch_command = ("on", sent_at)
            # Recorded before the command: a charger that reports charging before the command returns
            # opens its session record at once, and the record must know who started it.
            was_cause = self._start_cause
            self._start_cause = (("manual" if manual else cause or "other"), sent_at)
            try:
                executed = await self.adapter.async_start(explicit_amps)
                if executed:
                    # A start went out after any stop before it: a stop from now on is a new decision.
                    self._stop_settle_since = None
                    self._set_own_stop(False)
            except BaseException:
                # The command failed outright: whatever it was to begin is not ours, nor anybody's.
                if reserved:
                    self._reserve_start(None)
                self._start_cause = was_cause
                self._start_sent_at = None
                self._start_write_pending = False
                self._command_unfed = was_unfed
                raise
            if not executed:
                # The command never went out: nothing is awaiting an answer, and nothing may say so.
                if reserved:
                    self._reserve_start(None)
                self._start_cause = was_cause
                self._start_sent_at = None
                self._start_write_pending = False
                self._command_unfed = was_unfed
            elif (
                explicit_amps is not None
                and self._writes_current_at_start
                and self.adapter.policy.ignored_while_paused
            ):
                # A charger that only stores a value while paused takes it once it is running; the site may
                # have less room than when the start was decided.
                await self._async_assign_current_outcome(
                    explicit_amps, reason=WRITE_SESSION_START, capped=capped
                )
        if executed:
            started_at_a = getattr(getattr(self.adapter, "path", None), "started_at_a", None)
            if started_at_a is not None:
                # A start that is itself a current write (ABB's): the site learns what it wrote.
                self._tell_site(started_at_a, WRITE_SESSION_START)
            # Whoever started it (a plan, the sun, hybrid, a person, a resume), a charge is on: a target's stop
            # no longer describes the charger.
            self._end_target_stop(LAPSE_CHARGE_STARTED)
        if executed and self._core_owner != was_owner:
            await self._async_save_quietly()
        self._notify()
        return executed

    def _setting_amps(self) -> int | None:
        """The charging current the person set for this charger ("Laddström", the settings' `amps`), or `None` when
        none is set or the settings cannot be read. Every start that names no current starts at it."""
        from ...runtime import domain_data  # imported here: `runtime` reaches this module

        try:
            store = domain_data(self.hass).auto_store
            amps = None if store is None else store.settings(self.entry_id).amps
        except Exception:  # noqa: BLE001 - a start must not fail on reading a setting; the plan's current stands
            _LOGGER.debug("SpotNav charger %s: the charging current could not be read", self.entry_id, exc_info=True)
            return None
        return amps if isinstance(amps, int) and amps > 0 else None

    async def async_apply_setting_current(self) -> None:
        """The person changed the charging current: the charge SpotNav runs takes it now, not at the next plan
        (`_apply_setting_current_locked`). Under the operation lock, so it never lands inside a Start, a Stop or a
        plan replacement."""
        async with self._lock:
            await self._apply_setting_current_locked()

    async def _apply_setting_current_locked(self) -> None:
        """Record the current the person set as the charge's request and write it to the charger, when a charge of
        SpotNav's that is not the sun's runs (a plan's, a top-off's, a person's, a Charge-now one, the car's minimum
        level). The sun writes its own current, under the setting as its ceiling: its charges are left alone, as is a
        charge nobody of ours began.

        * The write is capped by what load balancing allows now (`_site_capped_amps`) and goes through the charger's
          policy for repeated writes (`WRITE_SETTING` is one of `MODULATION_WRITES`): its least interval and rate
          limit, a flash-stored setting never rewritten (it takes the new current at the next start), a paused charge
          not lifted. A write the rate limit holds back is owed and goes out once the policy allows, as the setting
          stands then (`_setting_current_retry`).
        * A charge load balancing holds paused, or a charger whose current SpotNav does not set, only records it:
          the regulator's resume and the site's reckoning read the request.
        * The plan's energy estimate may be off after a change; the check of a charge behind its plan plans again.
        """
        self._setting_write_owed = False
        self._cancel_setting_retry()
        if self._shut_down:
            return
        amps = self._setting_amps()
        origin = self._owner_origin
        if amps is None or origin is None or origin == "solar":
            return
        try:
            self._validate_amps(amps)
        except ValueError:
            _LOGGER.debug("SpotNav charger %s: the charging current %s A is out of range", self.entry_id, amps)
            return
        if amps != self._requested_current_a:
            self._requested_current_a = amps
            await self._async_save()
        if (
            self.is_commandable
            and not self.is_switch_only
            and self._control_on
            and not self._balancing.paused
            and not self._stop_in_flight
        ):
            outcome = await self._async_assign_current_outcome(amps, reason=WRITE_SETTING, capped=True)
            if outcome == ASSIGN_RATE_LIMITED:
                self._arm_setting_retry()
        self._notify()

    def _arm_setting_retry(self) -> None:
        """Owe the held-back write, and take it up once the charger's policy allows one."""
        self._setting_write_owed = True
        wait_s = max(1.0, self.adapter.current.wait_s() + 1.0)
        self._setting_retry_cancel = async_track_point_in_utc_time(
            self.hass, self._setting_current_retry, dt_util.utcnow() + timedelta(seconds=wait_s)
        )

    @callback
    def _setting_current_retry(self, _now: datetime | None = None) -> None:
        self._setting_retry_cancel = None
        if not self._setting_write_owed or self._shut_down:
            return
        self._async_spawn(self.async_apply_setting_current(), "the changed charging current's write")

    def _cancel_setting_retry(self) -> None:
        cancel = self._setting_retry_cancel
        self._setting_retry_cancel = None
        if cancel is not None:
            cancel()

    async def async_set_requested_current(self, amps: int) -> None:
        """Record a new requested current. Writes nothing to the charger, ever.

        The modulation path for solar: solar decides how much the car should want, never how much it gets
        now. Where active control writes this charger, site capacity's damped, yield-stepped write reads
        `requested_current_a` on its next pass and applies it, capped by the fuse; anywhere else solar writes it
        itself, rate-limited and capped (`async_write_solar_current`). `async_start` would write at once and undamped, bypassing every
        deadband, dwell and yield-stepping protection. It never toggles the charge control switch.

        Takes the operation lock: a modulation must not land mid plan-replacement or stop.
        """
        async with self._lock:
            await self._set_requested_current_locked(amps)

    async def async_write_solar_current(self, amps: int, *, cap_a: int) -> str:
        """The sun's own write of its current, on a site where active control does not write it
        (`execution/solar_execution.py`), or a code naming why nothing was written.

        Never more than `cap_a`, the amps the person set for this charger: the sun only ever lowers a charge from
        what a plain start at those amps already allows, so this write adds no load beyond it, and the fuse stays
        as safe as with a plain start; and, like a start, never more than the site allows now (`_site_capped_amps`),
        told to the site once written. Never below the charger's floor (`min_current_a`; below it the sun stops
        instead). Under the
        operation lock, so it never lands inside a Start, a Stop or a plan replacement, and never while a stop is on
        its way or after shut-down. Through the adapter's own policy for repeated writes (`MODULATION_WRITES`): its
        rate limit, a paused charger that would be lifted by a current, a flash-stored setting.
        """
        amps = min(amps, cap_a)
        if amps < self.running_min_current_a - 1e-9:
            return ASSIGN_BELOW_MINIMUM
        async with self._lock:
            if self._shut_down:
                return REGULATED_SHUT_DOWN
            if self._stop_in_flight:
                return REGULATED_STOPPING
            return await self._async_assign_current_outcome(amps, reason=WRITE_SOLAR, capped=True)

    async def _set_requested_current_locked(self, amps: int) -> None:
        """The record itself. Runs with the operation lock held."""
        self._validate_amps(amps)
        self._requested_current_a = amps
        await self._async_save()
        self._notify()

    async def _async_assign_current(self, amps: int) -> None:
        """Assign this current to the charger, best-effort, discarding the outcome.

        The site regulator's and `async_start`'s entry point; see `_async_assign_current_outcome`.
        """
        await self._async_assign_current_outcome(amps)

    async def _async_assign_current_outcome(
        self, amps: int, *, verify: bool = False, reason: str = WRITE_SESSION_START, capped: bool = False
    ) -> str:
        """Ask the charger's adapter to assign this current, or say why not.

        Returns `ASSIGN_ASSIGNED` when the write was sent (with `verify`, read back and found to carry
        `amps`), else a stable code naming what stopped it. This is the one place a charger's assigned
        current is written by regular control. It holds `_assign_lock` for the whole read-modify-write, so
        the regulator's writes, a Start's and the active-control restore never interleave.

        `ChangeConfiguration` on `AssignedCurrent` modulates a running charge with no charging profile and
        no reboot; it runs only for a charger that opted in, and there is no fallback to
        `number.set_value`. Best effort: the request is recorded by the caller either way, and every way
        this cannot proceed logs one warning naming no entity and writes nothing.

        `capped` holds the write to what the site allows now, read under `_assign_lock` (`_site_capped_amps`).
        Every write that is not the regulator's own is told to the site once it is in effect (`_tell_site`).
        """
        if reason in MODULATION_WRITES and self._stop_in_flight:
            # A stop holds `_assign_lock` while its command is on its way: the regulator's write never waits
            # for it, it is simply not sent (`_assign_current_locked` checks again once the lock is held).
            return REGULATED_STOPPING
        async with self._assign_lock:
            return await self._assign_current_locked(amps, verify=verify, reason=reason, capped=capped)

    async def _assign_current_locked(
        self, amps: int, *, verify: bool, reason: str, capped: bool = False
    ) -> str:
        """The write itself. Runs with `_assign_lock` held."""
        if reason in MODULATION_WRITES and self._shut_down:
            return REGULATED_SHUT_DOWN
        if reason in MODULATION_WRITES and self._stop_in_flight:
            # The regulator writes without the operation lock: a stop on its way (or one that began while this
            # write waited for `_assign_lock`) is not lifted by a current sent under it.
            return REGULATED_STOPPING
        if capped:
            amps = self._site_capped_amps(amps)
        # Everything below is the adapter's: for an OCPP charger the very same read, rewrite and
        # write of `AssignedCurrent` it has always been (`OcppAssignedCurrent`); for any other, a
        # write under the platform's policy.
        outcome = await self.adapter.async_set_current(amps, reason=reason, verify=verify)
        if reason in (WRITE_SESSION_START, WRITE_RESEND):
            if outcome in IN_EFFECT_OUTCOMES:
                self._owed_current = False
            elif not self.adapter.current_ready() and not self.adapter.policy.session_bound:
                # The charger's integration has not loaded its current service or entity: the session's current is
                # owed, and written once it has (a session-bound number has its own wait, `_start_write_pending`).
                self._owe("the charge's current", current=True)
        if reason != WRITE_REGULATOR and outcome in IN_EFFECT_OUTCOMES:
            # The regulator knows its own writes; every other one the site must be told.
            self._tell_site(self._written_amps(amps, outcome), reason)
        return outcome

    async def async_apply_regulated_current(self, amps: int, *, must_lower: bool) -> RegulatedWrite:
        """The regulator's one write to this charger, through the same `_assign_lock`.

        The write goes through the platform's policy and can be refused; a refusal is then judged against
        the fuse:

        * a proposal below the charger's floor (`min_current_a`, 6 A on AC) is a pause: the charge is stopped
          (OCPP keeps its old behaviour of sending nothing);
        * a refusal when `must_lower` (an overload, or a reduction in the protection band) and the
          proposal is below what the charger is set to, or what it is set to is unknown: the charge
          is **stopped**, since nothing slower than a stop can be trusted to protect the fuse;
        * on a path whose write cannot tell accepted from rejected (`confirms_must_lower`: OCPP's
          `ChangeConfiguration`), a `must_lower` write is read back, within a few seconds, and a value
          not confirmed counts as a refusal, so it is stopped as above;
        * any other refusal just holds; the damper's state is kept at what is really on the
          charger and the next pass tries again.

        A stop is never refused by a write policy. It takes the operation lock, so it cannot land
        inside a plan replacement; the write itself does not (see below). A stop the charger answers by
        holding the charge at its 6 A floor instead of pausing it is `held_at_floor`, never `stopped`.
        """
        if self._shut_down:
            return RegulatedWrite(REGULATED_HELD, REGULATED_SHUT_DOWN, False)
        if amps < self.running_min_current_a - 1e-9:
            # Below the floor no valid pilot current exists, for OCPP as for any charger: the only
            # way to give the car less is to stop it (OCPP sends nothing for such a value). A DC charger's floor
            # while it charges may be its running minimum (`running_min_current_a`).
            return await self._regulated_stop("pause")
        # Never under the operation lock: a must-lower write waits for no Start or Stop on its way (a slow cloud
        # command). What it must not do is lift a pause, so the state is read again, with no wait in between,
        # right before the send (`_assign_current_locked`; Easee also between its two sends).
        confirm = must_lower and self.adapter.current.confirms_must_lower
        outcome = await self._async_assign_current_outcome(amps, reason=WRITE_REGULATOR, verify=confirm)
        if outcome == REGULATED_STOPPING:
            # A stop is on its way: it gives the car less than any current would, and a current written
            # while it lands would lift it on a charger that pauses by its limit.
            return RegulatedWrite(REGULATED_HELD, REGULATED_STOPPING, False)
        if outcome == REGULATED_SHUT_DOWN:
            return RegulatedWrite(REGULATED_HELD, REGULATED_SHUT_DOWN, False)
        if outcome in IN_EFFECT_OUTCOMES and not (confirm and outcome == ASSIGN_UNCONFIRMED):
            return RegulatedWrite(REGULATED_WROTE, outcome, True)
        if not must_lower:
            return RegulatedWrite(REGULATED_HELD, outcome, False)
        applied = self.adapter.current.setpoint_a()
        if applied is None:
            applied = self._requested_current_a
        if applied is not None and amps >= applied:
            # Already at or below what the fuse needs: nothing to lower.
            return RegulatedWrite(REGULATED_HELD, outcome, False)
        if outcome == ASSIGN_RATE_LIMITED and self.current_control == CURRENT_CONTROL_POWER:
            # A DC charger's limit is written at most every 10 s: a must-lower inside it stops the charge (the
            # fail-safe), counted for the tester's report.
            note = getattr(self.adapter.current, "note_interval_stop", None)
            if callable(note):
                note()
        if outcome == ASSIGN_RATE_LIMITED:
            # Load balancing keeps room free with this charger's writes for a week (`rate_limited_stop_at`).
            self._rate_limited_stop_at = dt_util.utcnow()
            self._async_spawn(self._async_save_quietly(), "saving the charger's rate-limited stop")
        return await self._regulated_stop("safety_stop", cause=outcome)

    def _log_regulated_stop(self, code: str, cause: str | None) -> None:
        """Say once that load balancing stops the charge, under the operation lock. Several passes of the regulator
        (and a failed battery probe's own stop) may each ask for the same pause before the charger is seen off: a
        pause while balancing already holds the charge is that pause again, and only a debug line. A pause is load
        balancing doing its work (info); a safety stop, a current the charger would not take, is a warning."""
        if code == "pause":
            if self._balancing.paused:
                _LOGGER.debug("SpotNav charger %s: load balancing already holds the charge paused", self.entry_id)
                return
            _LOGGER.info(
                "SpotNav charger %s: pausing the charge; load balancing leaves less than the charger's minimum current",
                self.entry_id,
            )
            return
        if code == "safety_stop" and cause == ASSIGN_RATE_LIMITED and self.current_control == CURRENT_CONTROL_POWER:
            _LOGGER.info("SpotNav charger %s: DC charger stopped to protect the fuse (write interval)", self.entry_id)
            return
        _LOGGER.warning(
            "SpotNav charger %s: stopping the charge (%s%s); the current cannot be lowered in time",
            self.entry_id,
            code,
            "" if cause is None else f": {cause}",
        )

    async def _regulated_stop(self, code: str, *, cause: str | None = None) -> RegulatedWrite:
        if self._shut_down:
            return RegulatedWrite(REGULATED_HELD, REGULATED_SHUT_DOWN, False)
        try:
            async with self._lock:
                if self._shut_down:
                    # Shut down while this stop waited for the lock: nothing more goes to the charger.
                    return RegulatedWrite(REGULATED_HELD, REGULATED_SHUT_DOWN, False)
                self._log_regulated_stop(code, cause)
                # Only a charge that was running can be one balancing interrupted; a pause written to a charger
                # somebody already stopped must not make it look wanted. Read under the operation lock: a person's
                # Stop that lands first is never remembered as a charge to resume. Decided before the stop goes out
                # (its facts are known now): a report of the charger off that lands while the stop is on its way is
                # decided after it, so the core holds back the charge it paused, not the nobody's charge that report
                # leaves. The stop itself never waits for the core: the fuse needs it whatever the core decides.
                # A start of ours the charger has not answered is a charge on its way: the pause stops it
                # (`_stop_locked`), and holds it back as it would a running one, so the resume gives it back.
                pause = core_events.BalancingPause(
                    code=code, was_on=self._control_on or self._core_start_pending()
                )
                token = self._runner.begin(early=pause)
                outcome = CommandOutcome(False)
                stop_sent_before = self._stop_sent_at
                self._balancing_stop_in_flight = True
                try:
                    # A balancing stop: a top-off running past the last window goes on, paused like any charge.
                    # A safety stop is never taken for a pause on its way (`_stop_settling`): the fuse needs it now.
                    await self._stop_request_locked(balancing=True, urgent=code != "pause")
                    outcome = self._core_stop_outcome(True)
                finally:
                    self._runner.end(token, pause, outcome=outcome)
                    self._balancing_stop_in_flight = False
                # Saved soon once decided: the core's session keeps the balancing pause.
                self._save_memory_soon()
                # Looked at again later: a charge this paused in an open window is either held back for the
                # regulator's resume or started again by its window. Never after a safety stop: the core holds a
                # person's, the plan's or a top-off's charge back for the regulator's resume, no sooner than its
                # gap, and starting any other again would cycle the charger against the fuse.
                if code == "pause":
                    self._arm_unheld_check()
                else:
                    self._cancel_unheld_check()
                stop_sent = self._stop_sent_at is not None and self._stop_sent_at != stop_sent_before
        except ChargingExecutionError as err:
            if err.code == EXECUTION_STOP_HELD_AT_FLOOR:
                # Not paused: the charge runs on at the floor, which is what load balancing must count.
                return RegulatedWrite(REGULATED_FLOORED, STOP_HELD_AT_FLOOR, False)
            _LOGGER.exception("SpotNav charger %s: the safety stop failed", self.entry_id)
            return RegulatedWrite(REGULATED_HELD, "stop_failed", False)
        except Exception:  # noqa: BLE001 - reported, and the next pass tries again
            _LOGGER.exception("SpotNav charger %s: the safety stop failed", self.entry_id)
            return RegulatedWrite(REGULATED_HELD, "stop_failed", False)
        return RegulatedWrite(REGULATED_STOPPED, code, False, stop_sent=stop_sent)

    async def async_restore_current(self, *, lowered_by_balancing: bool) -> CurrentRestore:
        """Put this charger back on its authoritative current, and say truthfully how it went.

        Only called by the off transition of active load balancing. Same operation lock as every public
        entry point; its one write goes through `_async_assign_current_outcome` under `_assign_lock`.

        The authoritative current is `resolve_current()` (what SpotNav last asked for, else the validated
        setpoint). What the charger is really at is read from the charger, never assumed from what the
        regulator remembers (a restart forgets it; the charger does not).

        * the charger already carries it: `not_needed`;
        * it carries something higher and balancing never wrote to it: `not_needed`, not ours to change;
        * otherwise it is written and read back; only a read-back that carries it is `restored`. A refused
          or unconfirmed write is `failed` with a stable code.
        """
        async with self._lock:
            return await self._restore_current_locked(lowered_by_balancing=lowered_by_balancing)

    async def _restore_current_locked(self, *, lowered_by_balancing: bool) -> CurrentRestore:
        """The restore itself. Runs with the operation lock held."""
        target = self.resolve_current().amps
        if not self.adapter.is_ocpp:
            return await self._restore_adapter_current_locked(
                target, lowered_by_balancing=lowered_by_balancing
            )
        if self.ocpp_target is None:
            return CurrentRestore(
                RESTORE_NOT_NEEDED if not lowered_by_balancing else RESTORE_FAILED,
                None if not lowered_by_balancing else ASSIGN_NO_TARGET,
                None,
                target,
            )
        read = await self._async_read_assigned_current()
        actual = None if read is None else assigned_amps_for_connector(read[2], read[1])
        if target is None:
            # Nothing authoritative to return to: a failure the person must see if balancing may have
            # lowered this charger; otherwise nothing to restore.
            return CurrentRestore(
                RESTORE_FAILED if lowered_by_balancing else RESTORE_NOT_NEEDED,
                RESTORE_NO_AUTHORITATIVE_CURRENT if lowered_by_balancing else None,
                actual,
                None,
            )
        if actual is not None and actual == target:
            return CurrentRestore(RESTORE_NOT_NEEDED, None, actual, target)
        if actual is not None and actual > target and not lowered_by_balancing:
            return CurrentRestore(RESTORE_NOT_NEEDED, None, actual, target)
        if actual is None and not lowered_by_balancing:
            # Nothing says balancing wrote here and the charger cannot be read: unproven either way,
            # and writing to a charger we never lowered is not ours to do. Say so, do not claim.
            return CurrentRestore(RESTORE_FAILED, ASSIGN_READ_FAILED, None, target)
        outcome = await self._async_assign_current_outcome(amps_at_floor(target, self.min_current_a), verify=True)
        if outcome == ASSIGN_ASSIGNED:
            return CurrentRestore(RESTORE_RESTORED, None, actual, target)
        return CurrentRestore(RESTORE_FAILED, outcome, actual, target)

    async def _restore_adapter_current_locked(
        self, target: int | None, *, lowered_by_balancing: bool
    ) -> CurrentRestore:
        """The restore for a charger whose current is not OCPP's: same outcomes, read from the
        adapter's own setpoint. A rate-limited or refused write is `failed` with its code.
        """
        if not self.adapter.capabilities.set_current:
            return CurrentRestore(
                RESTORE_NOT_NEEDED if not lowered_by_balancing else RESTORE_FAILED,
                None if not lowered_by_balancing else ASSIGN_UNSUPPORTED,
                None,
                target,
            )
        actual = self.adapter.current.setpoint_a()
        if target is None:
            return CurrentRestore(
                RESTORE_FAILED if lowered_by_balancing else RESTORE_NOT_NEEDED,
                RESTORE_NO_AUTHORITATIVE_CURRENT if lowered_by_balancing else None,
                actual,
                None,
            )
        if actual is not None and actual == target:
            return CurrentRestore(RESTORE_NOT_NEEDED, None, actual, target)
        if actual is not None and actual > target and not lowered_by_balancing:
            return CurrentRestore(RESTORE_NOT_NEEDED, None, actual, target)
        if actual is None and not lowered_by_balancing:
            return CurrentRestore(RESTORE_FAILED, ASSIGN_READ_FAILED, None, target)
        outcome = await self._async_assign_current_outcome(
            amps_at_floor(target, self.min_current_a), verify=True, reason=WRITE_RESTORE
        )
        if outcome in IN_EFFECT_OUTCOMES and outcome != ASSIGN_UNCONFIRMED:
            return CurrentRestore(RESTORE_RESTORED, None, actual, target)
        return CurrentRestore(RESTORE_FAILED, outcome, actual, target)

    async def _async_read_assigned_current(self) -> tuple[str, int, str] | None:
        """Read the charger's `AssignedCurrent` slot (OCPP only)."""
        current = self.adapter.current
        if not isinstance(current, OcppAssignedCurrent):
            return None
        return await current.async_read_assigned_current()

    def _current_limit_entity_value(self) -> int | None:
        """The charger's live current setpoint, fully validated; read only, never written back.

        The single call site for reading this entity, so `setpoint_current_a` and `resolve_current` agree
        on validity. Two entities can answer, in order: the configured current-limit entity, then the OCPP
        session limit of this charger's target. The second is a diagnostic reading, not an actuator, and is
        often `unavailable` outside a transaction (unknown, not zero). A charger given a power (a DC charger) answers
        with its power limit as the current per phase it is written from (`PowerCurrent.read_back_a`).
        """
        if power_range(self.adapter.current) is not None:
            amps = self.adapter.current.read_back_a()
            return amps if amps is not None and ABSOLUTE_MIN_AMPS <= amps <= ABSOLUTE_MAX_AMPS else None
        if self.current_limit:
            value = _validate_current_limit_state(self.hass.states.get(self.current_limit))
            if value is not None:
                return value
        controls = self.ocpp_controls
        if self.current_limit_none or controls is None or controls.session_limit_entity is None:
            return None
        return _validate_current_limit_state(
            self.hass.states.get(controls.session_limit_entity)
        )

    def current_range(self) -> dict[str, Any]:
        """The current this charger can be asked for, `{min_a, max_a, source}`.

        The ceiling is the lowest `max` stated by the configured current-limit number, the OCPP connector's
        session limit and the OCPP station maximum: each is a ceiling, so the smallest binds. `source` names
        the entity that supplied it. If none states one, the everyday 32 A; never above `ABSOLUTE_MAX_AMPS`.

        A charger given a power (`CURRENT_CONTROL_POWER`, a DC charger) states its ceiling as its rating turned into
        the current per phase it is (`PowerCurrent.max_a`), and adds `kw_per_a` (the kW one ampere per phase is
        written as), so the card shows the power. The key is there for such a charger only.
        """
        power = power_range(self.adapter.current) if self.adapter.current_enabled else None
        if power is not None:
            return power
        return charger_current_range(
            self.hass, self.current_limit, self.ocpp_controls, current_limit_none=self.current_limit_none
        )

    @property
    def ocpp_controls(self) -> OcppCurrentControls | None:
        """The OCPP roles around this charger's target, or `None` when it has no unique target.

        Discovered from the registry on each read rather than copied into the config entry. Side-effect
        free; it also finds a session limit whose state is `unavailable`.
        """
        if self.ocpp_target is None:
            return None
        return discover_controls(self.hass, self.ocpp_target)

    def ocpp_control_facts(self) -> dict[str, Any]:
        """The OCPP identity and role facts, for diagnostics.

        Facts and role booleans rather than entity id strings: redaction works per key, and an entity id
        string would smuggle the charge point's id past it.
        """
        controls = self.ocpp_controls
        session_entity = controls.session_limit_entity if controls else None
        session_state = self.hass.states.get(session_entity) if session_entity else None
        return {
            "target": None
            if self.ocpp_target is None
            else {
                "charge_point_id": self.ocpp_target.charge_point_id,
                "connector_id": self.ocpp_target.connector_id,
            },
            "target_source": self.ocpp_target_source,
            "station_maximum_present": bool(controls and controls.station_maximum_entity),
            "session_limit_present": bool(session_entity),
            "session_limit_state": None if session_state is None else str(session_state.state),
        }

    async def async_stop(
        self, *, clear_schedule: bool = False, balancing: bool = False, urgent: bool = True, by_person: bool = False
    ) -> None:
        """Stop charging, optionally removing the saved schedule. Takes the operation lock and
        delegates to `_stop_locked`. A person's Stop is the execution boundary's: it pauses Auto for the
        plug-in session and clears the plan (`AutoExecutor`), and says so (`by_person`): a person's stop is never
        undone when the charger is handed back.

        Any stop but load balancing's pause (`balancing`) ends a top-off, and with it the plan whose
        windows are all past: a person's Stop, a pause, solar standing it down. A stop through here goes out
        even while another settles (`urgent`, a person's): an automatic decision passes `urgent=False`.
        """
        async with self._lock:
            request = self._stop_request_locked(
                clear_schedule=clear_schedule, balancing=balancing, urgent=urgent, by_person=by_person
            )
            if self._runner.depth:
                await request
                return
            await self._core_direct_stop(request, clear_schedule)

    async def _stop_request_locked(
        self,
        *,
        clear_schedule: bool = False,
        balancing: bool = False,
        urgent: bool = False,
        defer_unready: bool = False,
        by_person: bool = False,
    ) -> None:
        """`async_stop` itself, with the operation lock held."""
        if self._top_off_until is not None and not balancing:
            # The plan ends with its top-off.
            _LOGGER.info("SpotNav charger %s: the top-off is stopped", self.entry_id)
            clear_schedule = True
        await self._stop_locked(
            clear_schedule=clear_schedule,
            urgent=urgent,
            defer_unready=defer_unready,
            balancing=balancing,
            by_person=by_person,
        )

    async def _stop_locked(
        self,
        *,
        clear_schedule: bool = False,
        urgent: bool = False,
        defer_unready: bool = False,
        balancing: bool = False,
        by_person: bool = False,
    ) -> None:
        """The stop itself, with the operation lock held: stop charging, optionally removing the saved
        schedule.

        A stop that goes out makes the charger's stopped state SpotNav's own (`_own_stop`), unless a person asked for
        it (`by_person`) or it upholds a person's Stop or pause; a person's stop clears it whether or not anything
        is sent.

        Says nothing about a target stop: `_async_target_stop` writes that record before calling this, so
        the window-end stop and an explicit cancel record nothing. Clearing the plan drops the state-change
        subscription, since a gone plan enforces nothing. A stop of an automatic decision while another
        settles (`_stop_settling`) sends nothing (`_stop_settled` says so); an `urgent` one (a safety stop, a
        person's Stop) always goes out.

        An automatic decision's stop (`defer_unready`) that would send nothing only because the charge control
        cannot be read yet (its integration has not loaded, right after a restart) is not done either: it raises
        `EXECUTION_STOP_NOT_EXECUTED` before anything is forgotten, and `_automatic_stop_locked` owes it.

        A stop the charger answers by holding the charge at its floor (`STOP_HELD_AT_FLOOR`) did not end the charge:
        like one not executed it forgets nothing and raises, as `EXECUTION_STOP_HELD_AT_FLOOR`.
        """
        if by_person:
            self._set_own_stop(False)
        if defer_unready and not self._stop_needed and self._control_observation is None:
            _LOGGER.debug(
                "SpotNav charger %s: the stop was not sent, the charge control cannot be read yet", self.entry_id
            )
            raise ChargingExecutionError(EXECUTION_STOP_NOT_EXECUTED, "the charger is not ready")
        # What cannot be read (a restart before the charger's entities exist) says nothing about whether the charge is
        # still running, so its owner survives until it can be seen.
        was_owner = self._core_owner
        # A person's, a safety stop (`urgent`) or load balancing's pause (`balancing`) also goes out while a Start of
        # ours is unanswered: the control still reads off, and the start would land after a stop that sent nothing
        # (05:15 on 2026-11-01: a pause five seconds after the window's start, the car then charging against it).
        # Sent, it answers that start: nothing awaits the start's answer any more.
        start_on_its_way = (urgent or balancing) and not self._stop_needed and self._core_start_pending()
        needed = self._stop_needed or start_on_its_way
        # For the core: a stop that sends nothing because the control says nothing keeps the owner.
        self._core_unobserved = not needed and self._control_observation is None
        self._stop_settled = False
        if needed and not urgent and self._stop_settling():
            # A stop of ours is on its way and the charger has not answered it: this off decision is that stop's.
            # Sent again it meets no transaction, and the charger rejects it.
            _LOGGER.debug(
                "SpotNav charger %s: a stop is already on its way; not sent again", self.entry_id
            )
            self._stop_settled = True
            self._cancel_stop_retry()
            self._command_unfed = SENT_STOP
        elif needed:
            was_sent_at = self._stop_sent_at
            self._stop_sent_at = dt_util.utcnow()
            self._last_switch_command = ("off", self._stop_sent_at)
            self._stop_in_flight = True
            failure: Exception | None = None
            try:
                # Under `_assign_lock`: a current write already on its way lands before the stop goes out, so it
                # cannot lift the stop after it (Easee pauses by its limit). The stop waits for that one write
                # at most: every regulator write behind it sees `_stop_in_flight` and sends nothing.
                async with self._assign_lock:
                    executed = await self.adapter.async_stop()
            except Exception as err:  # noqa: BLE001 - a command that failed outright did not execute either
                failure = err
                executed = False
            finally:
                self._stop_in_flight = False
            floored = executed == STOP_HELD_AT_FLOOR
            if executed is False or floored:
                # The command never went out (the control is unavailable): nothing of the charge is
                # forgotten, neither who owns it nor the plan, so the retries that apply to a running
                # charge (a pause's retry, the stray-charge stop) still find it.
                self._stop_sent_at = was_sent_at
                self._notify()
                if floored:
                    _LOGGER.warning(
                        "SpotNav charger %s: the charge was not paused; the charger allows no more pauses for now, so "
                        "it holds the charge at %s A instead",
                        self.entry_id,
                        int(DEFAULT_MIN_CURRENT_A),
                    )
                    raise ChargingExecutionError(
                        EXECUTION_STOP_HELD_AT_FLOOR, "the charger held the charge at its floor instead of pausing it"
                    )
                _LOGGER.warning(
                    "SpotNav charger %s: the stop was not executed (the charge control is unavailable)",
                    self.entry_id,
                )
                raise ChargingExecutionError(
                    EXECUTION_STOP_NOT_EXECUTED, "the stop command was not executed"
                ) from failure
            self._cancel_stop_retry()
            self._stop_settle_since = self._stop_sent_at
            self._seen_charging = self.charging
            self._command_unfed = SENT_STOP
            if not by_person:
                # A stop of SpotNav's own decision, unless it holds the charger off for a person's Stop or pause.
                session = self._runner.session
                self._set_own_stop(not (session.held_off_by_person or session.span_pause is not None))
            if start_on_its_way:
                # Nor is a current owed to it once it lands (a session-bound number): a late answer of the start
                # would otherwise write the plan's current into the paused charge.
                self._start_sent_at = None
                self._start_write_pending = False
                # The start's late answer (the control on, then off once the stop lands) is not the charge starting
                # again: the stop stays the one on its way, and is not sent again before it has had its time.
                self._seen_charging = None
        elif self._control_observation is not None:
            self._command_unfed = SENT_STOP
        # Whatever start was on its way is over: its share of the site's margin is free for another.
        self._reserve_start(None)
        if self._core_owner != was_owner and not clear_schedule:
            await self._async_save_quietly()
        if clear_schedule:
            self._command_unfed = SENT_STOP
            self.plan = None
            self._clear_top_off()
            self._cancel_timers()
            self._async_disarm_target_listener()
            await self._async_save()
        self._notify()

    async def _automatic_stop_locked(
        self, what: str, *, clear_schedule: bool = False, request: bool = False
    ) -> bool:
        """An automatic decision's stop (a re-arm, a window's end, the hold, a stray charge, a top-off, a
        target, a person's Stop holding the charger off), with the operation lock held. Returns whether it
        went out.

        A stop the charger's control did not execute is never raised to an automatic path: what owns the
        charge and the plan are kept (`_stop_locked`), a warning is logged, and while the charger is seen
        charging the decision is taken again in `STOP_RETRY_S` (and at its next report). A charger whose
        control cannot be read and that is not seen charging needs no stop. A stop a person asked for is
        theirs to hear about (`stop_not_executed`), never through here. A stop the charger answered by holding the
        charge at its floor (`stop_held_at_floor`) is the same: the charge runs on, and the stop is tried again.
        """
        sent_before = self._stop_sent_at
        try:
            if request:
                await self._stop_request_locked(clear_schedule=clear_schedule, defer_unready=True)
            else:
                await self._stop_locked(clear_schedule=clear_schedule, defer_unready=True)
        except ChargingExecutionError as err:
            if err.code not in STOP_NOT_DONE_CODES:
                raise
            if err.code == EXECUTION_STOP_HELD_AT_FLOOR:
                # The charge runs on at the floor: the stop is tried again until the charger has a pause to give.
                _LOGGER.info(
                    "SpotNav charger %s: %s held the charge at the floor; trying again in %ss",
                    self.entry_id,
                    what,
                    int(STOP_RETRY_S),
                )
                self._arm_stop_retry()
                return False
            ready = self._charger_ready()
            if not ready:
                # The charger's integration has not loaded: the decision is taken again once it has.
                self._owe(what)
            if self.charging or self._control_observation is True:
                _LOGGER.warning(
                    "SpotNav charger %s: %s was not executed; trying again in %ss",
                    self.entry_id,
                    what,
                    int(STOP_RETRY_S),
                )
                self._arm_stop_retry()
            elif ready:
                _LOGGER.info(
                    "SpotNav charger %s: %s was not executed; the charger is not seen charging, so nothing is "
                    "left to stop",
                    self.entry_id,
                    what,
                )
            return False
        sent_at = self._stop_sent_at
        if sent_at is not None and sent_at != sent_before:
            self._arm_stop_check(sent_at, what)
        return True

    def _start_retry_limit(self) -> int:
        """How many times a window's start is sent again: once on a charger whose start button toggles (Webasto's
        start presses its stop first), else once per `START_RETRY_AFTER_S`."""
        if getattr(self.adapter.path, "kind", None) == PATH_BUTTONS_TOGGLE:
            return 1
        return len(START_RETRY_AFTER_S)

    def _arm_start_retry(self) -> None:
        """A window's start is about to go out: decide it again later should the charger not charge
        (`START_RETRY_AFTER_S`). One sequence per start; one already running for this window is kept."""
        if self._shut_down or self._start_retry_since is not None or self.charging:
            return
        window_end = self._open_window_end()
        if window_end is None or self.top_off_until is not None:
            return
        self._start_retry_generation += 1
        self._start_retry_since = dt_util.utcnow()
        self._start_retry_window_end = window_end
        self._start_retry_count = 0
        self._start_retry_last = None
        self._schedule_start_retry()

    def _schedule_start_retry(self) -> None:
        """The next retry's appointment, or none once the last went out (the sequence stays, so this window's start
        is not retried afresh until something ends it)."""
        self._clear_start_retry_timer()
        since = self._start_retry_since
        if since is None or self._shut_down or self._start_retry_count >= self._start_retry_limit():
            return
        due = since + timedelta(seconds=START_RETRY_AFTER_S[self._start_retry_count])
        delay = max(0.0, (due - dt_util.utcnow()).total_seconds())
        self._start_retry_cancel = async_call_later(
            self.hass,
            delay,
            HassJob(self._async_start_retry_callback, "SpotNav window start retry", cancel_on_shutdown=True),
        )

    def _clear_start_retry_timer(self) -> None:
        cancel = self._start_retry_cancel
        self._start_retry_cancel = None
        if cancel is not None:
            cancel()

    def _cancel_start_retry(self) -> None:
        """No more retries of this window's start: it took, the window ended, the plan was replaced or dropped, the
        car left, a reason not to send it again holds, or this controller shuts down."""
        self._clear_start_retry_timer()
        if self._start_retry_since is not None:
            self._start_retry_generation += 1
        self._start_retry_since = None
        self._start_retry_window_end = None

    @property
    def owed_wait(self) -> dict[str, Any]:
        """A command owed to a charger that is not ready (`_owe`), for the diagnostics: since when it waits, when the
        last wait ended, and the waits of the outage logged last."""
        since, ended = self._owed_since, self._owed_ended_at
        return {
            "since": None if since is None else since.isoformat(),
            "last_ended": None if ended is None else ended.isoformat(),
            "waits_this_outage": self._owed_waits,
        }

    @property
    def window_start_retry(self) -> dict[str, Any]:
        """A window start's retries, for the diagnostics: whether a sequence runs, since when, how many went out of
        how many, whether another is due, and what the last one found."""
        since = self._start_retry_since
        return {
            "active": since is not None,
            "since": None if since is None else since.isoformat(),
            "retries": self._start_retry_count,
            "limit": self._start_retry_limit(),
            "next_due": self._start_retry_cancel is not None,
            "last": None if self._start_retry_last is None else dict(self._start_retry_last),
        }

    @callback
    def _async_start_retry_callback(self, _now: datetime) -> None:
        self._start_retry_cancel = None
        settle_left_s = self.phase_switch_settle_left_s()
        if settle_left_s > 0 and self._start_retry_since is not None:
            # A phase switch settles: the charger interrupts the charge itself, which is no start that did not take.
            # The retry is decided once it has settled.
            self._start_retry_cancel = async_call_later(
                self.hass,
                settle_left_s,
                HassJob(self._async_start_retry_callback, "SpotNav window start retry", cancel_on_shutdown=True),
            )
            return
        self._async_spawn(self._async_retry_window_start(), "the window start's retry")

    def _start_retry_refused(self, allowed: bool) -> str | None:
        """Why a window's start is not sent again now (the sequence ends), or `None`. The retry itself is the
        plug-in's start (`_plug_in_start_locked`), which checks the window, the target, the top-off, Auto's gate, who
        else owns the charger, the car ending it, the car being there, a Start on its way and load balancing again."""
        if not allowed or not self._automatic_permitted(AUTOMATIC_START):
            return "auto_paused"
        if self.charging:
            return "charging"
        window_end = self._open_window_end()
        if window_end is None or window_end != self._start_retry_window_end or self.top_off_until is not None:
            return "window_over"
        if self.adapter.vehicle_connected() is False:
            return "unplugged"
        if self.adapter.held_by_charger():
            # The charger's own scheduler or load balancer took the start and holds it: sending it again releases
            # nothing.
            return "held_by_charger"
        if self.charger_disabled:
            return "charger_disabled"
        if self.adapter.connection()[0] == CONNECTION_FINISHED:
            # The car finished (or the charger wants it replugged): a start does not change that.
            return "finished"
        status = self.charge_progress_facts().connector_status
        if status is not None and status.lower() == "suspendedev":
            # The car refuses the charge (full, or its own timer): sending the start again does not change that.
            return "car_refuses"
        if self._balancing.paused:
            # Load balancing holds the charge back: its regulator resumes it, with its own margin and dwell.
            return "balancing_paused"
        if self._hold_blocked():
            return "owned_elsewhere"
        if self._car_ended_hold()[0]:
            return "car_ended"
        if self._control_on:
            # The charge control already reads on while the charger idles: no stop-and-start kick is sent.
            return "control_on"
        if not self.adapter.ready():
            return "not_ready"
        return None

    async def _async_retry_window_start(self) -> None:
        """Decide a window's start again, as a plug-in inside the window decides it, under the boundary's lock and
        this controller's. A start that raises counts as a retry and is logged; the next is armed either way."""
        generation = self._start_retry_generation
        try:
            async with self._automatic(AUTOMATIC_START) as allowed:
                if self._shut_down or self._start_retry_since is None or generation != self._start_retry_generation:
                    return
                refused = self._start_retry_refused(allowed)
                if refused is not None:
                    self._start_retry_last = {"at": dt_util.utcnow().isoformat(), "result": refused}
                    if refused == "not_ready":
                        # The charger's integration went away: the start is owed, and decided again once it is back
                        # while the window is open (`_owe`).
                        self._owe("the window's start")
                    if refused != "charging":
                        _LOGGER.debug(
                            "SpotNav charger %s: the window's start is not sent again (%s)", self.entry_id, refused
                        )
                    self._cancel_start_retry()
                    return
                self._start_retry_count += 1
                result = "not_sent"
                try:
                    if await self._plug_in_start_locked(trigger=core_events.TRIGGER_RETRY):
                        result = "sent"
                except Exception as err:  # noqa: BLE001 - counted, logged; the next retry decides again
                    result = "failed"
                    _LOGGER.warning(
                        "SpotNav charger %s: the window start's retry %s of %s failed: %s",
                        self.entry_id,
                        self._start_retry_count,
                        self._start_retry_limit(),
                        type(err).__name__,
                    )
                self._start_retry_last = {"at": dt_util.utcnow().isoformat(), "result": result}
        finally:
            if generation == self._start_retry_generation and self._start_retry_since is not None:
                self._schedule_start_retry()

    def _arm_unheld_check(self, *, again: bool = False) -> None:
        """Load balancing's stop went out while a window of the plan is open: look at the charge again in
        `UNHELD_CHECK_S`. A stop after it moves the look on; `again` keeps the count of looks that found a command on
        its way."""
        self._cancel_unheld_check(reset=not again)
        if self._shut_down or self._open_window_end() is None or self.top_off_until is not None:
            return
        self._unheld_check_cancel = async_call_later(
            self.hass,
            UNHELD_CHECK_S,
            HassJob(self._async_unheld_check_callback, "SpotNav unheld charge check", cancel_on_shutdown=True),
        )

    def _cancel_unheld_check(self, *, reset: bool = True) -> None:
        cancel = self._unheld_check_cancel
        self._unheld_check_cancel = None
        if reset:
            self._unheld_check_tries = 0
            self._unheld_check_relooked = False
        if cancel is not None:
            cancel()

    def _window_charge_unheld(self) -> bool | None:
        """Whether the plan's charge is off in an open window by a stop of ours, with nothing holding it back and
        nothing bringing it on: no balancing pause on record (the regulator resumes only that), no start's retry
        running, nobody's charge, and the plan still expecting it (`plan_expects_charge`: Auto not paused by a
        person's Stop or Start, nothing else owning the charger, the car not having ended it, the target not
        reached). Only with the car known plugged in and the charge control read off, and only while the stopped
        state is SpotNav's own (`_own_stop`): a charge seen since, or a person's stop, makes it somebody else's.
        `None` while a command of ours is on its way: nothing can be said yet."""
        if self._shut_down or self.plan is None or self.top_off_until is not None or self._open_window_end() is None:
            return False
        session = self._runner.session
        if self._stop_in_flight or self._start_in_flight or self._core_start_pending() or session.pending:
            return None
        return (
            not session.balancing_paused
            and self._start_retry_since is None
            and self._own_stop
            and session.owner == OWNER_NONE
            and self._control_observation is False
            and not self._control_on
            and self.adapter.vehicle_connected() is True
            and self.plan_expects_charge
        )

    @callback
    def _async_unheld_check_callback(self, _now: datetime) -> None:
        """`UNHELD_CHECK_S` after load balancing's stop: a charge of the plan that is off with no pause on record
        would wait for the next window's start, with room or without (the night of 2026-11-17). The window's start is
        decided again instead, as its retry decides it (`_async_retry_window_start`: every reason not to send it
        holds, and a start with no room for the charger's minimum is held back as the balancing pause the regulator
        resumes). One retry sequence per window, so at most `START_RETRY_AFTER_S` starts in it."""
        self._unheld_check_cancel = None
        unheld = self._window_charge_unheld()
        if unheld is None:
            self._unheld_check_tries += 1
            if self._unheld_check_tries < UNHELD_CHECK_TRIES:
                self._arm_unheld_check(again=True)
            return
        self._unheld_check_tries = 0
        if not unheld:
            if self._own_stop and self._control_observation is True and not self._unheld_check_relooked:
                # A slow charger still reads on after our pause: looked at once more.
                self._unheld_check_relooked = True
                self._arm_unheld_check(again=True)
            return
        window_end = self._open_window_end()
        if window_end == self._unheld_restart_window_end:
            # Once per window: a charge that keeps being stopped waits for the regulator or the next window.
            _LOGGER.debug(
                "SpotNav charger %s: the window's start was already decided again once; not again", self.entry_id
            )
            return
        self._unheld_restart_window_end = window_end
        _LOGGER.warning(
            "SpotNav charger %s: load balancing stopped the plan's charge in an open window and nothing holds it "
            "back; the window's start is decided again",
            self.entry_id,
        )
        self._arm_start_retry()
        if self._start_retry_since is not None:
            # The first one now: the look itself was the wait.
            self._clear_start_retry_timer()
            self._async_spawn(self._async_retry_window_start(), "the window start's retry")

    def _arm_stop_retry(self) -> None:
        if self._stop_retry_cancel is None:
            self._stop_retry_cancel = async_call_later(self.hass, STOP_RETRY_S, self._async_stop_retry_callback)

    def _cancel_stop_retry(self) -> None:
        cancel = self._stop_retry_cancel
        self._stop_retry_cancel = None
        if cancel is not None:
            cancel()

    def _arm_stop_check(self, sent_at: datetime, what: str) -> None:
        """An automatic stop went out at `sent_at`: look at the charger again in `STOP_CHECK_S`."""
        self._cancel_stop_check()
        self._stop_check_sent_at = sent_at
        self._stop_check_what = what
        self._stop_check_cancel = async_call_later(
            self.hass,
            STOP_CHECK_S,
            HassJob(self._async_stop_check_callback, "SpotNav stop check", cancel_on_shutdown=True),
        )

    def _cancel_stop_check(self, *, reset: bool = False) -> None:
        cancel = self._stop_check_cancel
        self._stop_check_cancel = None
        self._stop_check_sent_at = None
        if reset:
            self._stop_check_tries = 0
        if cancel is not None:
            cancel()

    @callback
    def _async_stop_check_callback(self, _now: datetime) -> None:
        """`STOP_CHECK_S` after an automatic stop went out: a charge still running that was never seen off since, with
        no stop or start of ours after it, did not take the stop. The decision is taken again (`_async_retry_stop`: the
        plan re-armed as a restore arms it), at most `STOP_CHECK_TRIES` times while the charge is never seen off."""
        self._stop_check_cancel = None
        sent_at = self._stop_check_sent_at
        self._stop_check_sent_at = None
        if sent_at is None or self._shut_down or not self.charging or self._stop_sent_at != sent_at:
            return
        started = self._start_sent_at
        if started is not None and started >= sent_at:
            return
        what = self._stop_check_what
        if self._stop_check_tries >= STOP_CHECK_TRIES:
            _LOGGER.warning(
                "SpotNav charger %s: %s went out, but the charger still charges %ss later; it was decided again %s "
                "times, and is left to the next report or plan",
                self.entry_id,
                what,
                int(STOP_CHECK_S),
                STOP_CHECK_TRIES,
            )
            return
        self._stop_check_tries += 1
        _LOGGER.warning(
            "SpotNav charger %s: %s went out, but the charger still charges %ss later (it did not take the stop); "
            "it is decided again",
            self.entry_id,
            what,
            int(STOP_CHECK_S),
        )
        self._async_spawn(self._async_retry_stop(), "the stop's check")

    @callback
    def _async_stop_retry_callback(self, _now: datetime) -> None:
        self._stop_retry_cancel = None
        self._async_spawn(self._async_retry_stop(), "the stop's retry")

    async def _async_retry_stop(self) -> None:
        """Take an automatic stop's decision again, now: a person's Stop still holding the charger off, or the
        plan re-armed as a restore arms it (outside every window a charge of the plan's is stopped, a target
        reached is stopped, past the last window a plan charge that strays is stopped)."""
        person_hold = False
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            if not allowed:
                return
            if self._held_off_by_person():
                person_hold = True
            elif self.plan is not None:
                await self._reschedule_locked()
        if person_hold:
            # Through the one gate of the stops under a person's Stop: the gap, one on its way at a time, the
            # give-up (`_observe_person_hold`), never a second stop beside one the gap's own timer sends.
            self._observe_person_hold_timer()

    def _charger_ready(self) -> bool:
        """Whether a start or a stop could reach the charger now and its charge control can be read: its
        integration has loaded the entities and services the command path uses (`ChargerAdapter.ready`)."""
        return self.adapter.ready() and self._control_observation is not None

    def _owe(self, what: str, *, current: bool = False) -> None:
        """An automatic decision's command (`what`) was not sent because the charger is not ready: it is owed.
        The charger is looked at every `OWED_CHECK_S`; once ready, the decision is taken again (`_async_settle_owed`),
        and after `OWED_GIVE_UP_S` it is given up on. Logged once per outage: a wait that begins within
        `OWED_OUTAGE_GAP_S` of the last one's end (a link that keeps dropping) is logged at debug level only. The log
        says whether the charger is offline (its integration has loaded its entities, which are unavailable) or its
        integration has not loaded yet."""
        if current:
            self._owed_current = True
        else:
            self._owed_command = True
        if self._owed_since is not None or self._shut_down:
            return
        now = dt_util.utcnow()
        self._owed_since = now
        ended = self._owed_ended_at
        same_outage = ended is not None and (now - ended).total_seconds() < OWED_OUTAGE_GAP_S
        self._owed_waits = self._owed_waits + 1 if same_outage else 1
        why = (
            "the charger is offline (its entities are unavailable)"
            if self.adapter.offline()
            else "the charger is not ready yet (its integration has not loaded)"
        )
        _LOGGER.log(
            logging.DEBUG if same_outage else logging.WARNING,
            "SpotNav charger %s: %s was not sent, %s; it is decided again once the charger is ready%s",
            self.entry_id,
            what,
            why,
            f" (wait {self._owed_waits} of this outage)" if same_outage else "",
        )
        self._owed_cancel = async_track_time_interval(
            self.hass, self._owed_tick, timedelta(seconds=OWED_CHECK_S), cancel_on_shutdown=True
        )

    def _cancel_owed(self) -> None:
        cancel = self._owed_cancel
        self._owed_cancel = None
        if self._owed_since is not None:
            self._owed_ended_at = dt_util.utcnow()
        self._owed_since = None
        self._owed_settling = False
        self._owed_command = False
        self._owed_current = False
        if cancel is not None:
            cancel()

    @property
    def commands_owed(self) -> bool:
        """Whether a command waits for the charger to become ready (`_owe`)."""
        return self._owed_command or self._owed_current

    @callback
    def _owed_tick(self, _now: datetime | None = None) -> None:
        """Look at the charger once more for what is owed: a decision whose charger is ready now is taken again,
        a wait past `OWED_GIVE_UP_S` is given up on (a command owed while a window of the plan is open waits for the
        window's end)."""
        since = self._owed_since
        if since is None or self._shut_down or self._owed_settling:
            return
        if not self.commands_owed:
            # What was owed went out meanwhile (a later start wrote the current).
            self._cancel_owed()
            return
        ready = self._charger_ready()
        command = self._owed_command and ready
        current = self._owed_current and ready and self.adapter.current_ready()
        if command or current:
            self._owed_command = self._owed_command and not command
            self._owed_settling = True
            self._async_spawn(self._async_settle_owed(command, current), "the owed command")
            return
        if (dt_util.utcnow() - since).total_seconds() >= OWED_GIVE_UP_S:
            if self._owed_command and self.plan is not None and self._open_window_end() is not None:
                # A window of the plan is still open: its start is owed until the window ends, not given up on.
                return
            self._cancel_owed()
            _LOGGER.warning(
                "SpotNav charger %s: the charger did not become ready within %s minutes; the command it was owed "
                "is given up",
                self.entry_id,
                int(OWED_GIVE_UP_S // 60),
            )

    async def _async_settle_owed(self, command: bool, current: bool) -> None:
        """The charger is ready: what was owed is decided again on the facts now, never replayed. A start or a
        stop through the plan's re-arm (a window open now starts, outside every window a charge is stopped, past
        the last one a stray plan charge), whichever holds now; a session's current is written as the request
        stands now, capped by what the site allows now, and only while a charge of ours runs."""
        try:
            async with self._automatic(AUTOMATIC_STOP):
                if self._shut_down:
                    return
                if command and self.plan is not None:
                    _LOGGER.info(
                        "SpotNav charger %s: the charger is ready; the plan's command is decided again", self.entry_id
                    )
                    await self._reschedule_locked()
                # A start just made wrote the current itself (and so cleared what was owed).
                current = current and self._owed_current
                self._owed_current = self._owed_current and not current
                amps = self._requested_current_a
                if (
                    current
                    and amps is not None
                    and self._owner_origin is not None
                    and not self._balancing.paused
                    and self.adapter.capabilities.set_current
                ):
                    await self._async_assign_current_outcome(amps, reason=WRITE_SESSION_START, capped=True)
                self._notify()
        finally:
            self._owed_settling = False
            if not self.commands_owed:
                self._cancel_owed()

    async def async_shutdown(self) -> None:
        """Cancel local callbacks without changing the charger."""
        # Before the lock: a regulator write or resume waiting behind it sends nothing once it gets it.
        self._shut_down = True
        async with self._lock:
            await self._shutdown_locked()

    def retire_record(self) -> None:
        """The charger is handed back at its entry's disable, after this controller's shutdown saved: from now on
        nothing of this controller is saved (a save still queued, the shutdown run again at the unload's end), so the
        record the hand-back leaves is what the entry starts from when it is enabled again."""
        self._record_retired = True

    async def _shutdown_locked(self) -> None:
        """The shutdown itself. Runs with the operation lock held."""
        self._cancel_timers()
        # Not one of the plan's timers (a plan installed again keeps it: it decides on what holds when it looks).
        self._cancel_unheld_check()
        # The charger is unloaded (a reload, a removal): its failing-decisions issue and timer go with it.
        self._failure_repairs.clear()
        # A change of the core's session still waiting for its debounced save, or decided while this shutdown waited
        # for the lock (`_shut_down` is set before it, and no decision saves once it is).
        self._cancel_session_save()
        await self._async_save_changed()
        await self._async_save_handback_facts()
        await self._runner.coverage.async_flush()
        self._cancel_stop_retry()
        self._cancel_stop_check(reset=True)
        self._cancel_owed()
        self._cancel_setting_retry()
        self._cancel_person_hold_retry()
        self._cancel_phase_confirm()
        # A top-off's deadline stays stored: the next start resumes it or ends it.
        self._cancel_top_off_timers()
        # State-change subscriptions are local callbacks too: nothing may be decided or called
        # once this controller is gone.
        self._async_disarm_target_listener()
        self._cancel_estimate_check_timer()
        self._async_disarm_charge_state_listener()
        self._async_disarm_progress_listener()
        self._car_plug.shutdown()
        self.adapter.cancel_pending_reads()
        # Terminal and silent: an unexpired grace period must not produce an advisory about a
        # charger nobody is observing.
        self._charge_progress.shutdown()

    @property
    def charge_origin(self) -> str | None:
        """Who started the running charge (`manual`, `solar`, `plan_window`, `other`, `min_soc`), or `None`."""
        return self._owner_origin

    @property
    def charging(self) -> bool:
        """Whether the charger is charging: its status sensor when one is configured and readable,
        else the charge control (the switch is on), exactly as before for a charger without one.
        """
        return self.adapter.charging_state()

    @property
    def _control_on(self) -> bool:
        """Whether a Start is in effect: charging, or the charge control enabled as commanded.

        A charger that reports what it is doing separately from whether it is enabled (its switch
        means not paused, its status says waiting for the car) must not be started again, and
        must still be stopped while enabled. For a plain switch the two are one fact.

        A charger whose start and stop have no state of their own to read (`enabled_state` `None`: Easee's resume and
        pause) would read on only while it charges, so a car that ends the charge itself (Easee's `completed`, the
        connector `SuspendedEV`) would read as the charge control turned off: the core heard the charger reported off,
        the plan lost its charge and the stop was counted as an outside pause, and the car's end of the plan's charge
        (`PlanChargeWatch`) never came. There SpotNav's own last command stands for the control while the car has
        finished (`_car_finished`): a resume of ours not followed by a pause of ours, an unplug or a plug-in
        (`resumed_by_us`) is on. Without one (a plug-in, a restart, a charge the charger or a person began) it reads off
        as before.
        """
        if self.charging or self.adapter.enabled_state() is True:
            return True
        return self._finished_with_control_on()

    def _finished_with_control_on(self) -> bool:
        """`_control_on`'s case of a charger without an enabled state whose car has finished the charge itself: on
        while SpotNav's last command was a resume of its own (`resumed_by_us`)."""
        if self.adapter.enabled_state() is not None or not self._car_finished():
            return False
        resumed = getattr(self.adapter.path, "resumed_by_us", None)
        return callable(resumed) and resumed() is True

    @property
    def charge_control_on(self) -> bool:
        """Whether a Start is in effect (`_control_on`): charging, or the charge control enabled."""
        return self._control_on

    @property
    def control_confirmed_off(self) -> bool:
        """Whether the charger reads stopped now: its charge control readable and off, and no status says it charges
        (`_control_observation` false). Unreadable is not stopped."""
        return self._control_observation is False and not self.charging

    @property
    def _control_observation(self) -> bool | None:
        """`_control_on` as an observation: `None` while the charge control cannot be read
        (missing, unavailable or unknown) and no status says the charger is charging, so a charge
        already running is never mistaken for one that just started (`window_hold.py`). A path whose
        enabled state is another entity (`StartStopPath.control_entity_id`) is read on that one.
        """
        if not self.charging:
            state = self.hass.states.get(self.adapter.path.control_entity_id or self.charge_control)
            if state is None or state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN):
                return None
        return self._control_on

    @property
    def _stop_needed(self) -> bool:
        """Whether a Stop has anything to do: charging, or not known to be disabled. A button pair
        cannot say, so it is always pressed; a plain switch is turned off only while it is on.
        """
        return self.charging or self.adapter.enabled_state() is not False

    @property
    def _writes_current_at_start(self) -> bool:
        """Whether a session start writes the current through a non-OCPP path: the person opted in
        and the adapter can set one. OCPP's own opt-in is handled beside it, unchanged.
        """
        return (
            self.current_control != CURRENT_CONTROL_CHANGE_CONFIGURATION
            and self.adapter.capabilities.set_current
        )

    @property
    def is_commandable(self) -> bool:
        """Whether active control may act on this charger: OCPP's opt-in as ever, or an opted-in
        adapter that can set a current. A flash-stored one counts: the regulator cannot write it, but
        it can stop the charge when the fuse needs a lower current than that setting allows.
        """
        if self.current_control == CURRENT_CONTROL_CHANGE_CONFIGURATION:
            return True
        return self.adapter.capabilities.set_current

    @property
    def min_current_a(self) -> float:
        """The charger's floor, the lowest current it is written and below which a write is a pause: 6 A for an AC
        charger, the lowest power as a current per phase for a charger given a power (2.17 A for a DC charger at
        400 V, `execution/chargers/sigenergy.py`). Never read from a test double without an adapter floor: 6 A."""
        floor = getattr(self.adapter, "min_current_a", None)
        return floor if isinstance(floor, (int, float)) and not isinstance(floor, bool) else DEFAULT_MIN_CURRENT_A

    @property
    def running_min_current_a(self) -> float:
        """The floor for a write to a charge that is already running (the regulator's, the sun's): `min_current_a`,
        except for a DC charger while its status reads charging (`adapter.observed_charging`) with its running minimum recorded (`adapter.run_min_current_a`,
        `sigenergy.EVDC_RUN_MIN_CONFIRMED`), which may be lower. Never above `min_current_a`; a start always reckons
        with `min_current_a`."""
        floor = self.min_current_a
        # Only a reading that says charging (`charging_observation`): an unreadable status keeps the start floor.
        observed = getattr(self.adapter, "observed_charging", None)
        if not callable(observed) or observed() is not True:
            return floor
        run = getattr(self.adapter, "run_min_current_a", None)
        if isinstance(run, (int, float)) and not isinstance(run, bool) and 0.0 < run < floor:
            return float(run)
        return floor

    @property
    def is_switch_only(self) -> bool:
        """Whether this charger can only be switched on and off: SpotNav can start and stop it but not set its
        current (`is_commandable` is not). Load balancing and the sun reckon it at its switched current
        (`switched_current`) and pause or start it whole."""
        return not self.is_commandable and self.adapter.capabilities.start_stop

    @property
    def switched_current_learner(self) -> SwitchedCurrent:
        """The learner the site feeds this charger's readings to (`site/site_capacity_controller.py`)."""
        return self._switched

    @property
    def last_switch_command(self) -> tuple[str, datetime] | None:
        """The last start (`on`) or stop (`off`) sent to the charge control, and when."""
        return self._last_switch_command

    def configured_charging_current_a(self) -> float | None:
        """The charging current the person set for this charger: the current Auto plans with ("Laddström"), else
        the plan's, else the last one asked for; `None` when none is set."""
        from ...runtime import domain_data  # imported here: `runtime` reaches this module

        store = domain_data(self.hass).auto_store
        amps = None if store is None else store.settings(self.entry_id).amps
        if amps is None and self.plan is not None:
            amps = self.plan.amps
        if amps is None:
            amps = self._requested_current_a
        return None if amps is None or amps <= 0 else float(amps)

    def switched_current(self) -> SwitchedCurrentValue:
        """The current this switch-only charger is reckoned at, and its source (`SwitchedCurrent.value`). Never
        raises: load balancing reads it on every pass, and an unreadable setting falls back to the default."""
        try:
            configured = self.configured_charging_current_a()
        except Exception:  # noqa: BLE001 - the fuse's protection must not depend on reading a setting
            _LOGGER.debug("SpotNav charger %s: the charging current could not be read", self.entry_id, exc_info=True)
            configured = None
        return self._switched.value(configured)

    def switched_current_snapshot(self) -> dict[str, Any] | None:
        """For the diagnostics: the learned current of a switch-only charger, else `None`."""
        if not self.is_switch_only:
            return None
        return self._switched.snapshot(self.configured_charging_current_a())

    def switched_current_observed(self) -> None:
        """The site fed the learner: save soon when what it learned moved enough to keep."""
        self._save_memory_soon()

    def add_charge_state_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        """Be told when Home Assistant's state for the charge control changes.

        One subscription exists while at least one listener does, dropped with the last or at shutdown.
        """
        self._charge_state_listeners.add(listener)
        if self._charge_state_cancel is None:
            self._charge_state_cancel = async_track_state_change_event(
                self.hass, self._watched_control_entities(), self._on_charge_state_reported
            )
        cancelled = False

        def remove() -> None:
            nonlocal cancelled
            if cancelled:
                return
            cancelled = True
            self._charge_state_listeners.discard(listener)
            if not self._charge_state_listeners and self._charge_state_cancel is not None:
                cancel = self._charge_state_cancel
                self._charge_state_cancel = None
                cancel()

        return remove

    @callback
    def _on_charge_state_reported(self, _event: Any = None) -> None:
        """The charge control reported something: every listener is told once."""
        for listener in list(self._charge_state_listeners):
            listener()

    def _async_disarm_charge_state_listener(self) -> None:
        """Drop the charge-control subscription, if one is held, at shutdown."""
        cancel = self._charge_state_cancel
        self._charge_state_cancel = None
        self._charge_state_listeners.clear()
        if cancel is not None:
            cancel()

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        self._listeners.add(listener)
        return lambda: self._listeners.discard(listener)

    @callback
    def _notify(self) -> None:
        """Tell every reader, deciding the vehicle-side observation once more first.

        Every path that changes this charger's state calls this, so the observation is evaluated once per
        observation point instead of by a polling loop.
        """
        self._tick_charge_clock()
        self._charge_progress.evaluate()
        self._owner_told = self._core_owner
        if (
            self._owner_origin is not None
            and not self.charging
            and self._control_observation is False
            and not self.start_pending
        ):
            # The charge ended by itself: its origin must not label the next one (the core decides it). A Start the
            # charger has not answered yet keeps its origin, or the charge it begins would look like nobody's.
            self._runner.feed(core_events.ChargerReportedOff(notified=True))
        self._save_memory_soon()
        # A copy: a listener may end its own watch (a task Home Assistant starts eagerly runs up to its first
        # wait inside this loop).
        for listener in list(self._listeners):
            listener()

    def validate_amps(self, amps: int) -> None:
        """Refuse a current outside the supported range and the charger's own limit (`ValueError`), changing nothing."""
        self._validate_amps(amps)

    def _validate_amps(self, amps: int) -> None:
        if amps < ABSOLUTE_MIN_AMPS or amps > ABSOLUTE_MAX_AMPS:
            raise ValueError("Charging current is outside the supported range")
        if not self.current_limit:
            return
        state = self.hass.states.get(self.current_limit)
        if state is None:
            return
        # A non-numeric min/max attribute is ignored; the absolute bounds still apply.
        minimum = _safe_float(state.attributes.get("min"))
        maximum = _safe_float(state.attributes.get("max"))
        if minimum is not None and amps < minimum:
            raise ValueError(f"Charging current must be at least {minimum:g} A")
        if maximum is not None and amps > maximum:
            raise ValueError(f"Charging current must be at most {maximum:g} A")

    def _memory_signature(self) -> tuple[Any, ...]:
        """The facts `_save_memory_soon` keeps saved, as one comparable value."""
        return (
            self._balancing.paused,
            self._balancing.charge,
            self._hold_state.held,
            self._hold_state.overridden,
            self._owner_origin,
            self._is_plan_charge,
            tuple(sorted(self.adapter.memory().items())),
            self._phases.to_store(),
            self._switched.signature(),
            self._own_stop,
            self._rate_limited_stop_at,
            None if (pre := self.adapter.pre_current) is None else (pre.recorded, pre.amps),
            # Last: `_persist_session` compares it alone.
            self._car_ended_signature(),
        )

    def _car_ended_signature(self) -> tuple[Any, ...]:
        """The car-ended record as `_memory_signature` keeps it saved."""
        record = self._car_ended
        wait = None if record.wait is None else tuple(sorted(record.wait.items()))
        return (record.at, record.soc, record.vehicle, wait)

    def _save_memory_soon(self) -> None:
        """Save the record soon when one of the facts a restart must not forget changed outside a save of
        its own (a balancing pause, the hold, a charge seen ending by itself, an Easee pause of ours)."""
        if not self._restored or self._memory_signature() == self._saved_memory:
            return
        self.hass.async_create_task(self._async_save_memory())

    async def _async_save_memory(self) -> None:
        async with self._lock:
            if self._memory_signature() != self._saved_memory:
                await self._async_save_quietly()

    async def _async_save(self) -> None:
        """The one writer of the charger's record: the core's session (`SESSION_STORE_KEY`) with the rest of the
        charger's state, as they are now. Prepared at once (nothing awaits before the write), so it may run off the
        operation lock: a save that begins later writes later. A session that cannot be stored now drops the record
        rather than keep one older than the rest: a restart then reads no owner (nobody's charge, or the charger's own
        when it charges), so SpotNav undoes nothing it cannot show was its own."""
        if self._record_retired:
            return
        signature = self._memory_signature()
        record = self._store_record()
        session = self._session_record()
        if session is not None:
            record[SESSION_STORE_KEY] = session[1]
        handback = self._handback_facts()
        await self._store.async_save(record)
        self._saved_memory = signature
        self._saved_handback = handback
        self._session_saved = None if session is None else session[0]
        if session is not None:
            self._cancel_session_save()

    async def _async_save_changed(self) -> None:
        """Save (`_async_save`, never raising) when the core's session differs from the one saved last: an owner's or
        the person intent's change, a debounced change, a shutdown, Home Assistant's stop. Never behind the operation
        lock, so it delays no decision."""
        session = self._session_record()
        if session is not None and session[0] == self._session_saved:
            return
        await self._async_save_quietly()

    def _store_record(self) -> dict[str, Any]:
        """The charger's state beside the core's session, as saved."""
        record: dict[str, Any] = {
            "plan": asdict(self.plan) if self.plan else None,
            "requested_current_a": self._requested_current_a,
            "plugged_in_at": None if self._plugged_in_at is None else self._plugged_in_at.isoformat(),
            # Written only by the target-stop path. A window ending normally and an explicit cancel
            # record nothing here (`async_stop` does not touch this key).
            "target_stop": self._target_stop,
            # The deadline of a top-off that runs past the last window, else `None`.
            "top_off_until": None if self._top_off_until is None else self._top_off_until.isoformat(),
            # What the start/stop path remembers (an Easee pause of ours).
            "adapter_memory": self.adapter.memory(),
            "solar_credit_backoff": {
                "until": None if self._credit_backoff_until is None else self._credit_backoff_until.isoformat(),
                "next_s": self._credit_backoff_next_s,
            },
            "solar_car_ended": self._solar_car_ended,
        }
        phases = self._phases.to_store()
        if phases is not None:
            # Only while there is something to keep: a charger that never switched keeps exactly its old record.
            record[PHASE_SWITCHING_STORE_KEY] = phases
        switched = self._switched.to_store()
        if switched is not None:
            # Only once something is learned: a charger whose current is set keeps exactly its old record.
            record[SWITCHED_CURRENT_STORE_KEY] = switched
        # For the charger's hand-back when its entry is deleted (`charger_handback.py`).
        record[OWN_STOP_STORE_KEY] = self._own_stop
        if self._rate_limited_stop_at is not None:
            # Only once there was one: a charger never so stopped keeps exactly its old record.
            record[RATE_LIMITED_STOP_STORE_KEY] = self._rate_limited_stop_at.isoformat()
        if self.adapter.pre_current is not None:
            record[PRE_SPOTNAV_CURRENT_STORE_KEY] = self.adapter.pre_current.to_store()
        return record

    # ------------------------------------------------------------------ the core's stored session

    def _session_record(self, session: ChargeSession | None = None) -> tuple[ChargeSession, dict[str, Any]] | None:
        """The core's session (`session`, else the runner's) as a restart reads it back, and as stored. A start or a
        stop of ours that went out in the feed still open is saved as the owner it makes (`core.ownership.owner_as_sent`):
        its result is decided at that feed's end, and a restart before then reads the charge as the command made it. `None` when the session could not be stored."""
        try:
            current = self._runner.session if session is None else session
            stored = current.stored()
            owner = owner_as_sent(current, self._command_unfed)
            if owner != stored.owner:
                stored = stored.with_changes(owner=owner)
            return stored, stored.to_store()
        except Exception:  # noqa: BLE001 - the record is a safeguard, never a reason to fail a save
            _LOGGER.debug("SpotNav charger %s: the charge session could not be stored", self.entry_id, exc_info=True)
            return None

    def _stored_session(self, saved: dict[str, Any] | None) -> tuple[ChargeSession | None, bool]:
        """The core's session as stored (`None`: none, or none it can read), and whether the ownership keys are to be
        migrated into its record (one is missing, of a version it does not know, or an earlier build's whose order marks
        say the keys were written after it). A record with no keys migrates to nobody's charge."""
        raw = saved.get(SESSION_STORE_KEY) if saved else None
        if raw is None:
            return None, bool(saved)
        version = raw.get("version") if isinstance(raw, dict) else None
        if isinstance(version, int) and version > STORED_VERSION:
            # Written by a later release (this one was rolled back to): its record is not ours to read; whatever
            # ownership keys the record carries are, as at a migration. Expected, so no failure.
            _LOGGER.debug(
                "SpotNav charger %s: the stored session is version %s, from a later release; read from the keys",
                self.entry_id,
                version,
            )
            return None, True
        if _earlier_keys_newer(saved.get(SESSION_ORDER_KEY)):
            # An earlier build read the keys over such a record; so does this one, once, and writes its own. The
            # person intent comes from the settings store then, as at every migration (that build took the record's);
            # they differ only after a crash between a person's Start's own save and the store's pause.
            return None, True
        try:
            return ChargeSession.from_store(raw), False
        except SessionError as err:
            # Read from the ownership keys, if any, not silently (a warning once, a count, Repairs when failures repeat).
            self._runner.failed("stored_session", core_events.Restart.kind, err)
            return None, True

    def _car_ended_from_keys(self, saved: dict[str, Any] | None, stored: ChargeSession) -> ChargeSession:
        """The first restart after an upgrade from a version 1 record, which kept only when the car ended: the
        `car_ended_*` keys a 2.x release wrote beside it hold the rest of that record (the level read then, the car, what the
        plan waits for). Taken from them when they are of the same end (their instant within `CLOCK_TOLERANCE_S` of
        the record's); a record of another end keeps only its instant, and the keys are not read for it."""
        raw = saved.get(SESSION_STORE_KEY) if saved else None
        record = stored.car_ended
        keys = car_ended_from_keys(saved or {})
        if not isinstance(raw, dict) or raw.get("version") != 1 or record is None or keys is None:
            return stored
        if abs((keys.at - record.at).total_seconds()) > CLOCK_TOLERANCE_S:
            return stored
        return stored.with_changes(car_ended=replace(keys, at=record.at))

    def _persist_session(self, session: ChargeSession) -> None:
        """The core decided (`SessionRunner`, only when it drives). A session whose stored record changed is saved
        by the first decision at least `SESSION_SAVE_DELAY_S` after the change (with whatever else changed by then),
        by any other save (`_async_save`, the one writer), or at shutdown: a report that changes nothing stored
        writes nothing, and many changes in a row are one save. A change of the owner or of the person intent is saved at once (a task, off
        the decision's own path): Home Assistant's stop unloads no entry, so nothing later may be counted on to save
        it."""
        if not self._restored or self._shut_down:
            return
        if self._saved_memory is not None and self._car_ended_signature() != self._saved_memory[-1]:
            # The core's car-ended record changed (the car's end, a level read since, a plug-in, an unplug, a person's
            # Start): saved soon with the rest.
            self._save_memory_soon()
        record = self._session_record(session)
        if record is None:
            return
        stored = record[0]
        if stored == self._session_saved:
            self._session_dirty_since = None
            return
        if self._ownership_changed(stored):
            self._session_dirty_since = None
            self.hass.async_create_task(self._async_save_changed())
            return
        now = dt_util.utcnow()
        since = self._session_dirty_since
        if since is None:
            self._session_dirty_since = now
        elif (now - since).total_seconds() >= SESSION_SAVE_DELAY_S:
            self._session_dirty_since = None
            self.hass.async_create_task(self._async_save_changed())

    def _owner_settled(self) -> None:
        """No feed is open any more (`SessionRunner`): what a start or stop did is the session's from now on
        (`_command_unfed`). An owner other than the one readers were last told (a decision at
        the feed's end, after its own `_notify`, or one that told them nothing) is told now, soon and not inline,
        since `_notify` opens a feed of its own."""
        self._command_unfed = None
        if not self._restored or self._shut_down or self._core_owner == self._owner_told:
            return
        self._owner_told = self._core_owner
        self.hass.loop.call_soon(self._notify_after_owner)

    @callback
    def _notify_after_owner(self) -> None:
        """Readers are told an owner the core decided (`_owner_settled`), unless this controller has shut down."""
        if not self._shut_down:
            self._notify()

    def _ownership_changed(self, stored: ChargeSession) -> bool:
        """Whether `stored` names another owner or another person intent than the record saved last. The charger's own
        charge and nobody's are one at a restart (it is seen again then), so a charger reporting on and off is no
        such change."""
        saved = self._session_saved if self._session_saved is not None else ChargeSession()
        if (stored.manual, stored.span_pause) != (saved.manual, saved.span_pause):
            return True
        unseen = {OWNER_NONE, OWNER_CHARGER_SELF}
        return stored.owner != saved.owner and not {stored.owner, saved.owner} <= unseen

    async def async_flush_session(self) -> None:
        """Home Assistant stops (`__init__._async_stop`): it unloads no entry, so `async_shutdown` never runs. A change of
        the core's session still waiting for its debounced save is saved now, and the core's coverage tally."""
        self._cancel_session_save()
        await self._async_save_changed()
        await self._async_save_handback_facts()
        await self._runner.coverage.async_flush()

    async def _integration_version(self) -> str | None:
        """This integration's version, which names a coverage tally begun now (`None` when it cannot be read)."""
        from ...card_asset import async_manifest_version

        try:
            version = await async_manifest_version(self.hass)
        except Exception:  # noqa: BLE001 - the tally only names it
            _LOGGER.debug("integration_version: ignored failure (the tally only names it)", exc_info=True)
            return None
        return None if version is None else str(version)

    def _cancel_session_save(self) -> bool:
        """Forget a change of the core's session still waiting to be saved; whether one was waiting."""
        waiting = self._session_dirty_since is not None
        self._session_dirty_since = None
        return waiting

    async def _reschedule_locked(self) -> None:
        """Arm the plan's timers, or clear a plan that is over. The lock is held.

        Private because every caller already holds the operation lock (`async_install`,
        `_rollback_install`, `async_initialize`, `_follow_locked`); re-acquiring would deadlock.
        """
        self._cancel_timers()
        self._armed = True
        if self.plan is None:
            self._async_disarm_target_listener()
            return
        # Armed before the windows are decided so a plan with a target is watched from the moment
        # it exists, including across a restart (`async_initialize` resumes through this call).
        self._async_arm_target_listener()
        now = dt_util.utcnow()
        windows = self.plan.windows
        if now >= windows[-1][1]:
            token = self._runner.begin()
            facts = self._core_facts(
                lambda: {
                    "control_on": self._control_observation is True,
                    "handed_off": self._core_handed_off(),
                    **self._core_hold_facts(),
                },
                core_events.Rearm.kind,
                token=token,
            )
            outcome: CommandOutcome | None = None
            resumes = False
            try:
                if self._resume_top_off(now):
                    # The car is finishing its charge past the last window (a restart, a follow): the
                    # top-off's own timers end it.
                    resumes = True
                    return
                # A plan whose windows are all past is history, kept so the execution layer can report it
                # as `complete` (a reload must not claim Auto never ran); nothing is armed for it.
                self._async_disarm_target_listener()
                # A plan charge of ours still running past the last window is stopped (never a person's).
                verdict = (
                    None
                    if facts is None
                    else self._runner.verdict(core_events.Rearm(past_last=True, top_off_resumes=False, **facts), token)
                )
                if verdict is not None and ("stop", "stray") in verdict:
                    outcome = CommandOutcome(False)
                    stopped = await self._automatic_stop_locked(
                        "the stop of a plan charge past the plan's last window"
                    )
                    outcome = self._core_stop_outcome(stopped)
                return
            finally:
                self._core_end_event(
                    token,
                    facts,
                    lambda: core_events.Rearm(past_last=True, top_off_resumes=resumes, **facts),
                    outcome=outcome,
                )
        active = any(start <= now < end for start, end in windows)
        if active and self._car_ended_holds_window():
            # The car ended a person's charge in this plug-in: the window open then is not started again,
            # nor any later one while the car is known full and its need has not grown.
            pass
        elif active:
            # A window already open is a window start like any other and goes through the veto, so
            # a restart mid-window cannot switch a charger on for a car already at target. Only a plan the
            # target's stop ended arms nothing: one whose stop was not executed stays, and its windows'
            # timers are armed as ever.
            if await self._start_window_locked(trigger=core_events.TRIGGER_REARM) and self.plan is None:
                return
        else:
            # Re-arming outside a window stops a charge that runs; a person who starts it again
            # after that is respected, as after the hold (`window_hold.py`). Only the plan's own charge is
            # the plan's to stop: one a window's end spares (a person's Start, a Charge-now start, the sun's,
            # one load balancing holds back for them), or one something else owns (a pause, solar, the
            # hybrid hand-off), goes on.
            token = self._runner.begin()
            facts = self._core_facts(
                lambda: {
                    "charging": self.charging,
                    # The charger's own word only: a car's cloud saying "unplugged" can be stale.
                    "connected": self.adapter.charger_vehicle_connected(),
                    "handed_off": self._core_handed_off(),
                    **self._core_hold_facts(),
                },
                core_events.Rearm.kind,
                token=token,
            )
            outcome = None
            try:
                verdict = None if facts is None else self._runner.verdict(core_events.Rearm(past_last=False, **facts), token)
                if verdict is not None and ("stop", "rearm") in verdict:
                    was_charging = self.charging
                    generation = self._session_generation
                    outcome = CommandOutcome(False)
                    stopped = await self._automatic_stop_locked("the stop outside the plan's windows")
                    outcome = self._core_stop_outcome(stopped)
                    if stopped and was_charging and self._session_generation == generation:
                        # Saved at once, the owner as the stop makes it: the plug-in is held from its result on, and
                        # a restart now must not read the charge as still running.
                        await self._async_save_quietly()
            finally:
                self._core_end_event(token, facts, lambda: core_events.Rearm(past_last=False, **facts), outcome=outcome)
            # Saved soon once decided: the stop's result held the plug-in, which the core's session keeps.
            self._save_memory_soon()
        for index, (start, end) in enumerate(windows):
            if start > now:
                self._timer_cancels.append(async_track_point_in_utc_time(
                    self.hass, self._async_start_callback, start
                ))
            if end > now:
                # Two methods rather than one taking a flag: binding the flag needs a lambda or
                # partial, which is not marked `@callback`, so Home Assistant runs it in a worker
                # thread where `async_create_task` raises, `async_stop` never runs and the charge
                # control stays on.
                final = index == len(windows) - 1
                self._timer_cancels.append(async_track_point_in_utc_time(
                    self.hass,
                    self._async_final_end_callback if final else self._async_end_callback,
                    end,
                ))
    async def _async_start_window(self) -> bool:
        """Open a window: start its charge, or report that the target ended the plan.

        Takes the operation lock and delegates; a window timer fires into this, and its decision must not
        land beside a plan being replaced. An automatic decision (`_automatic`): a pause stored meanwhile
        keeps it from starting anything.
        """
        async with self._automatic(AUTOMATIC_START) as allowed:
            return allowed and await self._start_window_locked(trigger=core_events.TRIGGER_TIMER)

    async def _start_window_locked(self, *, trigger: str = core_events.TRIGGER_TIMER) -> bool:
        """The window opening itself, with the operation lock held.

        The veto and the start are one step, so no window starts without the decision. A veto only decides
        not to start: it never moves, adds or extends a window and never touches a current. Returns whether
        the target ended the plan instead of starting anything, so a caller arming timers knows there is no
        plan left to arm.
        """
        if self._superseded_holds_start():
            _LOGGER.info(
                "SpotNav charger %s: a window of the earlier plan opens, but the settings changed and the answer for "
                "them is to wait; nothing is started",
                self.entry_id,
            )
            return False
        # The feed opens first: the window start ends the hold of the plug-in session before anything else of it.
        token = self._runner.begin()
        if self._target_stopping:
            # A stop is in flight and the plan stays live until its turn_off is awaited: starting now
            # would race it. Report the charge as over so no caller arms timers or starts it.
            self._runner.end(token, core_events.WindowStart(trigger=trigger, target_stopping=True))
            return True
        try:
            # The target's stop, if it fires, is fed inside this one and decided when it happens.
            ended = await self._enforce_target_locked()
        except BaseException:
            self._runner.end(token, core_events.WindowStart(trigger=trigger, target_reached=True))
            raise
        if ended:
            self._runner.end(token, core_events.WindowStart(trigger=trigger, target_reached=True))
            return True
        self._core_car_facts = NO_CAR_FACTS
        facts = self._core_facts(self._core_start_facts, core_events.WindowStart.kind, token=token)
        outcome: CommandOutcome | None = None
        try:
            verdict = self._core_window_start_verdict(trigger, facts, token)
            if verdict is None or ("start", "plan_window") not in verdict:
                if not self._automatic_permitted(AUTOMATIC_START):
                    _LOGGER.info(
                        "SpotNav charger %s: a window opens while Auto is paused; nothing is started", self.entry_id
                    )
                return False
            outcome = CommandOutcome(False)
            # Armed before the command: a start that raises is decided again too.
            self._arm_start_retry()
            finished = self._car_finished()
            executed = await self._start_locked(cause="plan_window")
            outcome = self._core_start_outcome(executed)
            if executed and finished:
                self._note_finished_try()
            if not executed and not self._start_held_back and not self._charger_ready():
                # Not sent: the charger's integration has not loaded. Decided again once it has.
                self._owe("the window's start")
            return False
        finally:
            self._core_end_event(
                token,
                facts,
                lambda: core_events.WindowStart(trigger=trigger, **facts, **self._core_take_car_facts()),
                outcome=outcome,
            )

    async def _async_enforce_target(self) -> bool:
        """Make the target decision for the plan in force, and act on it. Takes the operation lock
        and delegates; readings arrive from a state-change listener that could otherwise land
        mid plan-replacement.
        """
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            if not allowed:
                return False
            if await self._enforce_target_locked(gated=True):
                return True
            await self._end_car_ended_wait_locked()
            return False

    async def _end_car_ended_wait_locked(self) -> None:
        """A level read after the car ended the plan's charge says it is below the target (`_car_ended_awaits_level`):
        the wait is over, and a window open now starts as a re-arm starts it (later windows by their timers). The
        window that was open when the car ended the charge stays skipped (R3). With the lock held."""
        if self._car_ended.wait is None:
            return
        level = self._car_ended_level_since()
        if level is None or self._car_ended_level_full(level):
            return
        _LOGGER.info(
            "SpotNav charger %s: the car reads %.0f %% since it ended the charge; the plan charges again",
            self.entry_id,
            level.soc_percent or 0.0,
        )
        self._runner.feed(
            core_events.CarLevelRead(
                car_level=level.soc_percent,
                car_level_at=None
                if level.age_s is None
                else dt_util.utcnow() - timedelta(seconds=max(0.0, level.age_s)),
                car_level_full=False,
            ),
        )
        # Saved once decided: the core's record keeps what the plan waits for.
        await self._async_save_quietly()
        if self.plan is not None and not self._control_on and self._open_window_end() is not None:
            await self._reschedule_locked()
        self._notify()

    async def _enforce_target_locked(self, *, gated: bool = False) -> bool:
        """The target decision itself, with the operation lock held.

        The one place the decision is taken, so the evaluation points (a schedule arriving, a window
        opening, a reading changing) cannot drift apart. Returns whether it stopped the charge; does nothing
        with no plan or a plan without a target.

        A stop already on its way owns the decision: `async_stop` clears the plan only after its
        `switch.turn_off` is awaited, so an in-flight flag prevents a second reading from stopping the same
        charge again. Check and set are synchronous, so two enforcements cannot interleave.
        """
        if self.plan is None or self.plan.target_soc_percent is None:
            return False
        if self._target_stopping:
            return False
        reading = self.target_reading()
        target = self.plan.target_soc_percent
        to_vehicle_limit = self.charges_to_vehicle_limit()
        stood = self._standing_target_stop(reading, to_vehicle_limit)
        if stood is not None:
            self._target_stopping = True
            try:
                await self._target_stop_locked(reading, stood=stood)
            finally:
                self._target_stopping = False
            return True
        if self._car_ended_awaits_level():
            level = self._car_ended_level_since()
            if level is not None:
                # The car's level read after it ended the plan's charge says it is full for the plan: the plan
                # ends there, told with that level (`complete.target_reading` or `complete.stopped_below`).
                self._target_stopping = True
                try:
                    await self._target_stop_locked(level, gated=gated, car_ended=True)
                finally:
                    self._target_stopping = False
                return True
        self._note_estimate_answer(reading, target)
        if estimate_needs_confirming(target_soc_percent=target, reading=reading, to_vehicle_limit=to_vehicle_limit):
            assert reading is not None
            if not self._confirm_estimate(reading, target):
                return False
        decision = decide_target_stop(
            target_soc_percent=target,
            reading=reading,
            to_vehicle_limit=to_vehicle_limit,
        )
        if not decision.stop:
            return False
        # Set before the first await and always cleared: a raising service call must not leave
        # the controller refusing to enforce a later plan.
        self._target_stopping = True
        try:
            await self._target_stop_locked(reading, gated=gated)
        finally:
            self._target_stopping = False
        return True

    def _standing_target_stop(self, reading: SocReading | None, to_vehicle_limit: bool) -> dict[str, Any] | None:
        """The record of the stop a plan being installed replaces, while it still describes the car for the new plan
        (`target_stop_lapse`: the same car, a target not above the level stopped at, no lower level read since) and
        the level now (read or estimated) is still at the target: the same charge's target, already stopped for.
        The new plan ends on it without asking the car again and without a second completion. `None` otherwise
        (outside an install, a record that lapsed, or a level below the target: the new plan is decided as any)."""
        record = self._replaced_target_stop
        plan = self.plan
        if (
            record is None
            or plan is None
            or plan.target_soc_percent is None
            or to_vehicle_limit
            or reading is None
            or reading.soc_percent is None
            or reading.soc_percent < plan.target_soc_percent
        ):
            return None
        lapse = target_stop_lapse(
            record,
            vehicle_id=plan.vehicle_id,
            target_percent=plan.target_soc_percent,
            soc_percent=None if reading is None else reading.soc_percent,
            soc_age_s=None if reading is None else reading.age_s,
            now=dt_util.utcnow(),
        )
        return record if lapse is None else None

    def _note_estimate_answer(self, reading: SocReading | None, target: float) -> None:
        """A reading (not an estimate) taken after the car was asked, below the target: the ask is answered, and
        the car is asked again only once the estimate has moved on (`confirm_estimate`)."""
        check = self._estimate_check
        if (
            check is None
            or check.answered
            or reading is None
            or reading.estimated
            or reading.soc_percent is None
            or reading.age_s is None
            or reading.vehicle_id != check.vehicle_id
            or reading.soc_percent >= target
        ):
            return
        read_at = dt_util.utcnow() - timedelta(seconds=reading.age_s)
        if read_at < check.asked_at:
            return
        _LOGGER.info(
            "SpotNav charger %s: the car read %s%% after it was asked, below the target %s%%; charging on",
            self.entry_id,
            reading.soc_percent,
            target,
        )
        self._estimate_check = replace(check, answered=True)
        self._cancel_estimate_check_timer()

    def _confirm_estimate(self, reading: SocReading, target: float) -> bool:
        """Only an estimate says the target is reached: ask the car for a fresh reading the first time (and again
        once the estimate moved on after a reading answered below the target), and keep charging while the answer
        is awaited. Returns whether the estimate may decide now (`confirm_estimate`'s `estimate`).

        Nothing here is a command to the charger, so the ownership core hears nothing of it: it hears the target's
        stop (`TargetReached`) when one is made, on a reading or, after the wait, on the estimate."""
        assert reading.soc_percent is not None
        now = dt_util.utcnow()
        step = confirm_estimate(target_soc_percent=target, reading=reading, check=self._estimate_check, now=now)
        if step == CONFIRM_ESTIMATE:
            return True
        if step != CONFIRM_ASK:
            return False
        asker = self._reading_asker
        refreshable = False
        if asker is not None:
            try:
                refreshable = bool(asker(reading.vehicle_id))
            except Exception:  # noqa: BLE001 - a car that cannot be asked is one that offers no refresh
                _LOGGER.debug("SpotNav charger %s: asking the car for a fresh reading failed", self.entry_id)
        self._estimate_check = EstimateCheck(
            vehicle_id=reading.vehicle_id,
            asked_at=now,
            estimate_percent=reading.soc_percent,
            refreshable=refreshable,
        )
        _LOGGER.info(
            "SpotNav charger %s: the estimate %.1f%% reaches the target %s%%; %s",
            self.entry_id,
            reading.soc_percent,
            target,
            "asking the car for a fresh reading before stopping"
            if refreshable
            else "the car offers no fresh reading, so the estimate decides with its margin",
        )
        if not refreshable:
            return True
        self._arm_estimate_check_timer()
        return False

    def _arm_estimate_check_timer(self) -> None:
        """Look again when the wait for the asked reading is over: a register that moves seldom would otherwise
        leave the decision waiting for its next step."""
        self._cancel_estimate_check_timer()
        check = self._estimate_check
        if check is None or check.answered or not check.refreshable or self._shut_down:
            return
        left = ESTIMATE_CONFIRM_WAIT_S - (dt_util.utcnow() - check.asked_at).total_seconds()
        if left < 0:
            return

        @callback
        def _due(_now: datetime) -> None:
            self._estimate_check_cancel = None
            if self.plan is not None and self.plan.target_soc_percent is not None:
                self._async_spawn(self._async_enforce_target(), "the target's stop")

        self._estimate_check_cancel = async_call_later(self.hass, left + 1.0, _due)

    def _cancel_estimate_check_timer(self) -> None:
        if self._estimate_check_cancel is not None:
            self._estimate_check_cancel()
            self._estimate_check_cancel = None

    def _end_estimate_check(self) -> None:
        """The charge the ask was for is over (a target's stop, an unplug): the next one asks afresh."""
        self._estimate_check = None
        self._cancel_estimate_check_timer()

    async def _target_stop_locked(
        self,
        reading: SocReading | None,
        *,
        gated: bool = False,
        car_ended: bool = False,
        stood: dict[str, Any] | None = None,
    ) -> None:
        """Stop for a reached target and record why before ending the plan. The lock is held. `car_ended`: the car
        stopped taking the charge by itself and the reading says it is full (`_async_plan_car_ended`). `stood`: the
        record of the stop this charge already had (`_standing_target_stop`), kept as it is."""
        token = self._runner.begin()
        outcome = CommandOutcome(False)
        try:
            outcome = self._core_stop_outcome(
                await self._target_stop_body(reading, car_ended=car_ended, stood=stood)
            )
        finally:
            self._runner.end(token, core_events.TargetReached(gated=gated), outcome=outcome)

    async def _target_stop_body(
        self, reading: SocReading | None, *, car_ended: bool = False, stood: dict[str, Any] | None = None
    ) -> bool:
        self._end_estimate_check()
        if stood is not None:
            # A plan charge's target is stopped for once: a plan installed after that stop (a calculation that
            # followed it) ends on the same record, and the charge is not told complete a second time.
            self._target_stop = stood
            _LOGGER.info(
                "SpotNav charger %s: the target stop made at %s still stands; the new plan ends with it",
                self.entry_id,
                stood.get("at"),
            )
            return await self._automatic_stop_locked("the target's stop", clear_schedule=True)
        self._target_stop = {
            "at": dt_util.utcnow().isoformat(),
            "soc_percent": reading.soc_percent if reading else None,
            "target_soc_percent": self.plan.target_soc_percent if self.plan else None,
            "source": reading.source if reading else None,
            "vehicle_id": reading.vehicle_id if reading else None,
            "reading_age_s": reading.age_s if reading else None,
            # Which evidence ended the charge: a fresh reading, or the delivered-energy estimate
            # (target plus margin) when no fresh reading arrived.
            "estimated": bool(reading.estimated) if reading else False,
            "basis": "estimate" if reading is not None and reading.estimated else "reading",
            # The car had stopped taking the charge by itself (`_async_plan_car_ended`).
            "car_ended": car_ended,
        }
        _LOGGER.info(
            "SpotNav charger %s: target %s%% reached on %s (%s%%, %s)%s, stopping",
            self.entry_id,
            self.plan.target_soc_percent if self.plan else None,
            "an estimate from delivered energy" if self._target_stop["estimated"] else "a reading",
            reading.soc_percent if reading else None,
            reading.source if reading else None,
            " after the car stopped taking the charge" if car_ended else "",
        )
        self._record_completion(
            # A charge to the car's own limit that the car ended is the car being full, as a top-off's end is.
            "vehicle_full" if car_ended and self.charges_to_vehicle_limit() else "target",
            target_soc_percent=self._target_stop["target_soc_percent"],
            soc_percent=self._target_stop["soc_percent"],
            # What the level is: a reading or the estimate from delivered energy, and how old the reading
            # behind it was, so a notice never calls an estimate the target reached.
            basis=self._target_stop["basis"],
            reading_age_s=self._target_stop["reading_age_s"],
        )
        return await self._automatic_stop_locked("the target's stop", clear_schedule=True)

    def target_reading(self) -> SocReading | None:
        """The live reading for the plan's vehicle, or `None` with no plan or no way to read a
        vehicle. Read fresh on every call.
        """
        if self._soc_reader is None or self.plan is None:
            return None
        return self._soc_reader(self.plan.vehicle_id)

    def vehicle_limit_percent(self, vehicle_id: str | None) -> float | None:
        """The vehicle's own charge limit, or `None` when unknown or nothing reads it."""
        if self._vehicle_limit_reader is None:
            return None
        return self._vehicle_limit_reader(vehicle_id)

    def charges_to_vehicle_limit(self) -> bool:
        """Whether the plan in force charges to the car's own limit, so the car, not SpotNav, ends it: a
        target at or above that limit (or 100 % when it is unknown), or a manual amount Auto capped at the
        room left in the battery (`ChargingPlan.to_vehicle_limit`)."""
        plan = self.plan
        if plan is None:
            return False
        if plan.target_soc_percent is None:
            return plan.to_vehicle_limit
        return charges_to_vehicle_limit(plan.target_soc_percent, self.vehicle_limit_percent(plan.vehicle_id))

    @property
    def charging_to_vehicle_limit(self) -> bool:
        """A Start is in effect for a plan that charges to the car's own limit: the car ends it."""
        return self.charges_to_vehicle_limit() and self._control_on

    @property
    def target_stop_record(self) -> dict[str, Any] | None:
        """The recorded target stop, or `None`.

        It lives from the stop until it no longer describes the present: a new schedule, any charge started or
        seen (`_start_locked`, `_observe_charging_again`), an unplug (`_connection_changed`), or, as Auto finds
        when it plans (`lapse_target_stop`), another car, a target raised above the stop level, or a level read
        after the stop below the target.
        """
        return self._target_stop

    def lapse_target_stop(
        self,
        *,
        vehicle_id: str | None = None,
        target_percent: float | None = None,
        soc_percent: float | None = None,
        soc_age_s: float | None = None,
    ) -> str | None:
        """End the target stop's record when the car the charger plans for now (`vehicle_id`, its target and its
        level, `soc_age_s` the age of the reading the level comes from) says it no longer describes the car
        (`target_stop.target_stop_lapse`). Returns why it ended, or `None` while it stands (or there is none)."""
        record = self._target_stop
        if record is None:
            return None
        reason = target_stop_lapse(
            record,
            vehicle_id=vehicle_id,
            target_percent=target_percent,
            soc_percent=soc_percent,
            soc_age_s=soc_age_s,
            now=dt_util.utcnow(),
        )
        if reason is not None and self._end_target_stop(reason):
            self._notify()
        return reason

    def _end_target_stop(self, reason: str) -> bool:
        """Forget the target stop's record, saved soon so a restart does not bring it back. Returns whether one
        was there. Sends nothing to the charger: the record is only what the status tells."""
        if self._target_stop is None:
            return False
        self._target_stop = None
        _LOGGER.info("SpotNav charger %s: the target stop no longer describes the car (%s)", self.entry_id, reason)
        if self._restored:
            self.hass.async_create_task(self._async_save_target_stop())
        return True

    async def _async_save_target_stop(self) -> None:
        async with self._lock:
            if self._target_stop is None:
                await self._async_save_quietly()


    def _async_arm_target_listener(self) -> None:
        """Watch the plan's vehicle for as long as a target is enforced.

        Remade whenever the plan changes, so there is one subscription. Armed even when the current reading
        is unusable (a sleeping car's entity reports nothing, and watching it is how waking is noticed);
        with no entity to watch nothing is armed and the reason is reported as `no_source`.
        """
        self._async_disarm_target_listener()
        if self.plan is None or self.plan.target_soc_percent is None:
            return
        reading = self.target_reading()
        # The charger's energy register is watched with the reading: between two readings of a
        # cloud-polled car it is the only thing that moves, and it drives the stopping estimate
        # (`soc_estimate`).
        entity_ids = [
            entity_id
            for entity_id in (
                reading.entity_id if reading is not None else None,
                self.energy_register_entity_id if self._soc_reader is not None else None,
            )
            if entity_id
        ]
        if not entity_ids:
            return
        self._state_listener_cancel = async_track_state_change_event(
            self.hass, entity_ids, self._async_target_state_changed
        )

    def _async_disarm_target_listener(self) -> None:
        """Drop the state-change subscription, if one is held."""
        if self._state_listener_cancel is not None:
            self._state_listener_cancel()
            self._state_listener_cancel = None

    @callback
    def _async_target_state_changed(self, _event: Event[EventStateChangedData]) -> None:
        """A new reading arrived while a target is being enforced.

        Fires whether or not a window is open (a car charged elsewhere makes a later plan moot). It may only
        stop something: it never starts a charger or changes a current, and does nothing once the plan is
        gone, which makes a target stop terminal.
        """
        if self.plan is None or self.plan.target_soc_percent is None:
            return
        self._async_spawn(self._async_enforce_target(), "the target's stop")



    def set_end_window_guard(self, guard: Callable[[], bool] | None) -> None:
        """Set (or clear with `None`) the window-end guard (see `_async_end_callback`).

        A setter because the guard's answer (is this charger's solar coordinator `on` or `disarming`)
        depends on a coordinator built after this controller during the same setup.
        """
        self._end_window_guard = guard

    @property
    def plan_window_active_now(self) -> bool:
        """Whether `self.plan` has a window covering this instant: the read-only half of hybrid
        arbitration (while a plan window is active, the solar coordinator issues no start, stop or
        set_current).

        Unlike `charge_expected_now` it ignores `self.charging` (a fact about the plan, not about the switch
        being on for another reason) and answers `False` for a plan whose stored instants cannot be read. A
        top-off past the last window (`top_off_until`) is the plan's too: nothing else takes the charger
        while it runs.
        """
        plan = self.plan
        if plan is None:
            return False
        if self.top_off_until is not None:
            return True
        try:
            windows = plan.windows
        except ValueError:
            return False
        now = dt_util.utcnow()
        return any(start <= now < end for start, end in windows)

    @callback
    def _async_start_callback(self, _now: datetime) -> None:
        # Logged when it fails (a start the charger's cloud refused): never an unretrieved task exception.
        self._async_spawn(self._async_start_window(), "the window's start")

    @callback
    def _async_end_callback(self, _now: datetime) -> None:
        """A window ended and another follows: stop the plan's charge (never one a person or the sun owns,
        `core.ownership.window_end_spared`) but keep the schedule, unless
        `end_window_guard` says the sun can carry the charge past this boundary (see
        `set_end_window_guard`), in which case nothing happens and charging continues, or the next plan
        takes the charge over at this boundary (`_successor_continues`).
        """
        self._cancel_start_retry()
        self._cancel_unheld_check()
        if self._end_window_guard is not None and self._end_window_guard():
            _LOGGER.debug(
                "%s charger %s: window ended with sun available, handing off to solar control",
                HYBRID_LOG_TOKEN,
                self.entry_id,
            )
            self._runner.feed(core_events.WindowEnd(handed_off=True))
            return
        if self._successor_continues():
            self._runner.feed(core_events.WindowEnd(continued=True))
            self._async_spawn(self._async_hand_over(final=False), "the window end's hand-over")
            return
        self._window_end()

    def _window_end(self) -> None:
        self._async_spawn(self._async_window_end_stop(clear_schedule=False), "the window end's stop")

    def _superseded_holds_start(self) -> bool:
        """Whether the plan in force is superseded by a wait (`AutoExecutor.superseded_by_wait`): the person changed
        their settings and the answer for them is to wait, so none of its windows starts a charge, whatever opens it
        (its timer, a re-arm after a restart, a plug-in, a retry)."""
        probe = getattr(self._automatic_gate, "superseded_by_wait", None)
        if probe is None:
            return False
        try:
            return bool(probe())
        except Exception:  # noqa: BLE001 - an unreadable boundary holds nothing back: the window as ever
            _LOGGER.debug("superseded_holds_start: ignored failure (an unreadable boundary holds nothing back: the window as ever)", exc_info=True)
            return False

    def _successor_continues(self) -> bool:
        """Whether the execution boundary holds the next plan, waiting for this window boundary, with a window
        open now (`AutoExecutor.successor_continues`): a best-effort plan ending at its departure while the next
        departure's plan begins then. Its install takes the charge over, so this boundary sends no stop and
        records no end: no contactor cycle, one charge. Either order of the two works: a plan installed first
        cancels this end's timer and its re-arm keeps the charge (`_reschedule_locked`)."""
        probe = getattr(self._automatic_gate, "successor_continues", None)
        if probe is None:
            return False
        try:
            return bool(probe())
        except Exception:  # noqa: BLE001 - an unreadable boundary hands nothing over: the end as ever
            _LOGGER.debug("successor_continues: ignored failure (an unreadable boundary hands nothing over: the end as ever)", exc_info=True)
            return False

    async def _async_hand_over(self, *, final: bool) -> None:
        """The window boundary handed to the next plan (`_successor_continues`): it is installed now. When it is
        not after all (its proposal went stale meanwhile), the boundary ends the charge as it always did."""
        plan = self.plan
        apply = getattr(self._automatic_gate, "async_apply_pending", None)
        if apply is not None:
            await apply()
        if self.plan is not plan or self._shut_down:
            return
        _LOGGER.debug("SpotNav charger %s: the next plan was not installed at the window's end", self.entry_id)
        if final:
            self._final_window_end()
        else:
            self._window_end()

    @callback
    def _async_final_end_callback(self, _now: datetime) -> None:
        """The last window ended: stop the plan's charge (a person's or the sun's goes on,
        `core.ownership.window_end_spared`) and clear the schedule, unless `end_window_guard` says the
        sun can carry the charge past this boundary; then neither happens and solar mode owns the
        charger (see `plan_window_active_now`, `False` once every window is past). A plan that charges
        to the car's own limit with the car still drawing is not stopped either: the car finishes it in
        a top-off (`top_off.py`, `_async_begin_top_off`), nor one the next plan takes over at this instant
        (`_successor_continues`).
        """
        self._cancel_start_retry()
        self._cancel_unheld_check()
        if self._end_window_guard is not None and self._end_window_guard():
            _LOGGER.debug(
                "%s charger %s: final window ended with sun available, handing off to solar control",
                HYBRID_LOG_TOKEN,
                self.entry_id,
            )
            self._runner.feed(core_events.FinalWindowEnd(handed_off=True))
            return
        if self._successor_continues():
            # The next plan begins now and takes the charge over: no stop, no top-off, and no end recorded.
            self._runner.feed(core_events.FinalWindowEnd(continued=True))
            self._async_spawn(self._async_hand_over(final=True), "the last window end's hand-over")
            return
        self._final_window_end()

    def _final_window_end(self) -> None:
        if window_end_spared(self._runner.session):
            # Not the plan's charge: the plan ends with its last window, the charge goes on (decided again
            # under the lock).
            self._async_spawn(self._async_window_end_stop(clear_schedule=True), "the last window's end")
            return
        if self._top_off_wanted() is not None:
            # A car still drawing on a charge to its own limit finishes it: the top-off decides again
            # under the lock, and ends the plan as this would have when it may not run.
            self._async_spawn(self._async_begin_top_off(), "the last window's end")
            return
        if self.plan is not None and self._control_on and self._car_ended.wait is None:
            # A charge still running at the last window's end: the plan is done. Not when the car ended it short of
            # the target: that end was told when the car ended it.
            self._record_completion("plan_done", target_soc_percent=self.plan.target_soc_percent)
        self._async_spawn(self._async_window_end_stop(clear_schedule=True), "the last window end's stop")

    async def _async_window_end_stop(self, *, clear_schedule: bool) -> None:
        """A window's end stops the plan's charge, as an automatic decision (`_automatic`)."""
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            event = core_events.FinalWindowEnd() if clear_schedule else core_events.WindowEnd()
            token = self._runner.begin()
            outcome: CommandOutcome | None = None
            try:
                verdict = self._runner.verdict(event, token)
                if verdict is None:
                    # The core could not decide: nothing is sent, and the plan is left as it is.
                    return
                if ("stop", "final_window_end" if clear_schedule else "window_end") in verdict:
                    outcome = CommandOutcome(False)
                    stopped = await self._automatic_stop_locked(
                        "the window end's stop", clear_schedule=clear_schedule, request=True
                    )
                    outcome = self._core_stop_outcome(stopped)
                elif allowed:
                    await self._window_end_spare_locked(clear_schedule=clear_schedule)
            finally:
                self._runner.end(token, event, outcome=outcome)

    async def _window_end_spare_locked(self, *, clear_schedule: bool) -> None:
        """A window's end that leaves the charge running, with the operation lock held: it is not the plan's (the
        core's owner), and the last window's end ends the plan."""
        _LOGGER.info(
            "SpotNav charger %s: a planned window ended; the charge is not the plan's (%s), so it goes on%s",
            self.entry_id,
            self._runner.session.owner,
            " and the plan ends" if clear_schedule else "",
        )
        if clear_schedule:
            await self._end_plan_locked()

    async def _end_plan_locked(self) -> None:
        """Clear the plan, its top-off and its timers without touching the charger, as a stop that clears
        the schedule clears them (`_stop_locked`)."""
        self.plan = None
        self._clear_top_off()
        self._cancel_timers()
        self._async_disarm_target_listener()
        await self._async_save()
        self._notify()

    # ------------------------------------------------------------------ the top-off (`top_off.py`)

    @property
    def top_off_until(self) -> datetime | None:
        """While the car finishes a charge to its own limit past the plan's last window, the latest the
        top-off may run to (`top_off.deadline`); else `None`."""
        if self._top_off_until is None or self.plan is None:
            return None
        return self._top_off_until

    def _plan_departure(self) -> datetime | None:
        """The departure the plan is for, or `None` when it has none (or it cannot be read)."""
        plan = self.plan
        if plan is None or not plan.departure:
            return None
        try:
            return _parse_datetime(plan.departure)
        except ValueError:
            return None

    def car_drawing(self) -> bool | None:
        """Whether the car draws current now (`top_off.car_drawing`), `None` when nothing can tell."""
        return self._car_drawing()

    def _car_drawing(self) -> bool | None:
        """Whether the car draws current now, from the facts the progress observation reads."""
        facts = self.charge_progress_facts()
        return top_off.car_drawing(
            connector_status=facts.connector_status,
            current_a=facts.current_import_a,
            power_mode=facts.power_mode,
            power_w=facts.power_w,
            idle_power_w=facts.idle_power_w,
        )

    def _top_off_wanted(self) -> datetime | None:
        """The deadline of the top-off the plan's last window ending calls for, else `None`.

        Only for a plan that charges to the car's own limit, with its charge still on and the plan's (not a
        person's or the sun's, `core.ownership.window_end_spared`), nothing else owning the charger (a pause,
        solar), load balancing not pausing it, a car not known to be gone,
        and the car still drawing by what the charger measures (a control that is merely on is no
        evidence). Never past the departure: a deadline already reached is none.
        """
        plan = self.plan
        if plan is None or not self.charges_to_vehicle_limit():
            return None
        try:
            window_end = plan.windows[-1][1]
        except ValueError:
            return None
        if not self._control_on or self._balancing.paused or self._hold_blocked():
            return None
        if window_end_spared(self._runner.session):
            return None
        if self.adapter.vehicle_connected() is False or self._car_drawing() is not True:
            return None
        until = top_off.deadline(window_end, self._plan_departure())
        if until <= dt_util.utcnow():
            return None
        return until

    async def _async_begin_top_off(self) -> None:
        """The plan's last window ended with the car still drawing on a charge to its own limit: keep the
        charge on until the car stops by itself or the deadline. Decided again under the lock; when it
        may no longer run, the plan ends as its last window's end ends it."""
        async with self._automatic(AUTOMATIC_STOP) as allowed:
            plan = self.plan
            if not allowed:
                self._runner.feed(core_events.FinalWindowEnd())
                return
            if plan is None or self._top_off_until is not None:
                return
            try:
                window_end = plan.windows[-1][1]
            except ValueError:
                return
            if dt_util.utcnow() < window_end:
                # Replaced meanwhile by a plan with a window still ahead: its own timers decide.
                return
            token = self._runner.begin()
            until: datetime | None = None
            outcome: CommandOutcome | None = None
            try:
                until = self._top_off_wanted()
                # The core decides: the last window's stop, a top-off, or a charge it leaves running.
                verdict = self._runner.verdict(core_events.FinalWindowEnd(top_off_wanted=until is not None), token)
                if verdict is None:
                    # It could not decide: nothing is sent, no top-off begins, and the plan is left as it is.
                    return
                stop = ("stop", "final_window_end") in verdict
                if stop:
                    until = None
                if until is None:
                    if self._control_on and self._car_ended.wait is None:
                        self._record_completion("plan_done", target_soc_percent=plan.target_soc_percent)
                    if not stop:
                        # Not the plan's charge: it goes on, and the plan ends.
                        await self._window_end_spare_locked(clear_schedule=True)
                        return
                    outcome = CommandOutcome(False)
                    stopped = await self._automatic_stop_locked("the last window end's stop", clear_schedule=True)
                    outcome = self._core_stop_outcome(stopped)
                    return
                self._top_off_until = until
                self._top_off_idle_since = None
                _LOGGER.info(
                    "SpotNav charger %s: the last window ended with the car still drawing; letting it finish "
                    "until it stops by itself, at most until %s",
                    self.entry_id,
                    until.isoformat(),
                )
                await self._async_save_quietly()
                self._arm_top_off_timers()
                self._notify()
            finally:
                self._runner.end(token, core_events.FinalWindowEnd(top_off_wanted=until is not None), outcome=outcome)

    def _resume_top_off(self, now: datetime) -> bool:
        """At a re-arm with every window past (a restart, a follow): go on with a stored top-off whose
        deadline is still ahead. One that is over is forgotten, and the plan's charge is stopped as any
        charge that strays past the last window is. Whether one goes on."""
        until = self._top_off_until
        if until is None:
            return False
        if self.plan is None or now >= until or self._hold_blocked():
            self._clear_top_off()
            return False
        # A restart looks afresh: the car must stop drawing for the whole idle time again.
        self._top_off_idle_since = None
        self._arm_top_off_timers()
        _LOGGER.info(
            "SpotNav charger %s: going on with the top-off, at most until %s", self.entry_id, until.isoformat()
        )
        return True

    def _arm_top_off_timers(self) -> None:
        """The top-off's deadline, and a regular look (a car at 0 A reports nothing new)."""
        self._cancel_top_off_timers()
        until = self._top_off_until
        if until is None:
            return
        self._top_off_cancels.append(
            async_track_point_in_utc_time(self.hass, self._async_top_off_deadline_callback, until)
        )
        self._top_off_cancels.append(
            async_track_time_interval(
                self.hass, self._async_top_off_interval, top_off.CHECK_INTERVAL, cancel_on_shutdown=True
            )
        )

    def _cancel_top_off_timers(self) -> None:
        for cancel in self._top_off_cancels:
            cancel()
        self._top_off_cancels.clear()

    def _clear_top_off(self) -> None:
        """Forget a top-off (its record is saved with the plan's next save)."""
        self._cancel_top_off_timers()
        self._top_off_until = None
        self._top_off_idle_since = None

    @callback
    def _async_top_off_deadline_callback(self, _now: datetime) -> None:
        self._async_spawn(self._async_end_top_off(TOP_OFF_DEADLINE), "the top-off\'s end")

    @callback
    def _async_top_off_interval(self, _now: datetime) -> None:
        self._top_off_tick()

    @callback
    def _top_off_tick(self) -> None:
        """One look at a running top-off: past its deadline, the car gone, the charge off by other means,
        or the car drawing nothing for `top_off.IDLE_S` in a row ends it. A charge load balancing paused
        is not the car's choice, and a car whose drawing cannot be read is not counted as idle."""
        until = self.top_off_until
        if until is None:
            return
        now = dt_util.utcnow()
        if now >= until:
            self._async_spawn(self._async_end_top_off(TOP_OFF_DEADLINE), "the top-off\'s end")
            return
        if self.adapter.vehicle_connected() is False:
            self._async_spawn(self._async_end_top_off(TOP_OFF_UNPLUGGED), "the top-off\'s end")
            return
        if self._balancing.paused:
            self._top_off_idle_since = None
            return
        if self._control_observation is False:
            self._async_spawn(self._async_end_top_off(TOP_OFF_OFF), "the top-off\'s end")
            return
        if self._car_drawing() is not False:
            self._top_off_idle_since = None
            return
        since = self._top_off_idle_since
        if since is None:
            self._top_off_idle_since = now
            return
        if (now - since).total_seconds() >= top_off.IDLE_S:
            self._async_spawn(self._async_end_top_off(TOP_OFF_FULL), "the top-off\'s end")

    async def _async_end_top_off(self, reason: str) -> None:
        """End a top-off, decided again under the lock, and the plan with it.

        `full` (the car stopped drawing by itself) is a completion of its own; the deadline is the plan's
        ordinary end (`plan_done` while the charge is on); the car gone or the charge already off records
        nothing.
        """
        async with self._automatic(AUTOMATIC_STOP):
            until = self._top_off_until
            plan = self.plan
            if until is None or plan is None:
                return
            token = self._runner.begin()
            note: dict[str, Any] = {"outcome": None, "valid": False, "token": token}
            try:
                await self._end_top_off_locked(reason, until, plan, note)
            finally:
                self._runner.end(
                    token, core_events.TopOffEnd(reason=reason, valid=note["valid"]), outcome=note["outcome"]
                )

    async def _end_top_off_locked(
        self, reason: str, until: datetime, plan: ChargingPlan, note: dict[str, Any]
    ) -> None:
        """`_async_end_top_off` itself, with the boundary's lock and the operation lock held."""
        now = dt_util.utcnow()
        if reason == TOP_OFF_DEADLINE:
            valid = now >= until
        elif reason == TOP_OFF_UNPLUGGED:
            valid = self.adapter.vehicle_connected() is False
        elif reason == TOP_OFF_OFF:
            valid = self._control_observation is False and not self._balancing.paused
        else:
            since = self._top_off_idle_since
            valid = (
                not self._balancing.paused
                and since is not None
                and (now - since).total_seconds() >= top_off.IDLE_S
                and self._car_drawing() is False
            )
        note["valid"] = valid
        verdict = self._runner.verdict(core_events.TopOffEnd(reason=reason, valid=valid), note["token"])
        if verdict is None or ("stop", "top_off_end") not in verdict:
            return
        _LOGGER.info("SpotNav charger %s: the top-off ends (%s)", self.entry_id, reason)
        if reason == TOP_OFF_FULL:
            self._record_completion("vehicle_full", target_soc_percent=plan.target_soc_percent)
        elif reason == TOP_OFF_DEADLINE and self._control_on:
            self._record_completion("plan_done", target_soc_percent=plan.target_soc_percent)
        note["outcome"] = CommandOutcome(False)
        stopped = await self._automatic_stop_locked("the top-off's stop", clear_schedule=True)
        note["outcome"] = self._core_stop_outcome(stopped)

    # ------------------------------------------------------------------ the charge-ownership core's runner

    @property
    def session_runner(self) -> SessionRunner:
        """The charge-ownership core's runner (`session_runner.py`): diagnostics read it, the execution boundary feeds
        it."""
        return self._runner

    def set_solar_hold_probe(self, probe: Callable[[], bool] | None) -> None:
        """The sun's part of the hold guard (`set_hold_guard`), told apart for the core, which decides the pause's part
        itself. Set after the guard."""
        self._solar_hold_probe = probe

    def _core_start_pending(self) -> bool:
        """`start_pending` without its side effect (it forgets an answered start)."""
        sent_at = self._start_sent_at
        if sent_at is None or self.charging or self.adapter.held_by_charger():
            return False
        return (dt_util.utcnow() - sent_at).total_seconds() < START_ACK_TIMEOUT_S

    def _core_stop_recent(self) -> bool:
        """A stop of ours the charger has not answered yet (`self_started_charge`), read without its side effect."""
        sent_at = self._stop_sent_at
        return sent_at is not None and (dt_util.utcnow() - sent_at).total_seconds() < STOP_ACK_S

    def _core_handed_off(self) -> bool:
        return self._end_window_guard is not None and bool(self._end_window_guard())

    def _core_hold_facts(self) -> dict[str, bool]:
        """What else may own the charger, split as the core decides it: the sun's phase, and whether the plan is
        Auto's (a pause holds the hold only for an Auto plan). With no probe for the sun's part the guard is read
        whole, as the sun's."""
        guard = self._hold_guard
        if guard is None:
            return {"solar_holds": False, "plan_auto_owned": False}
        probe = self._solar_hold_probe
        if probe is None:
            return {"solar_holds": bool(guard()), "plan_auto_owned": False}
        plan = self.plan
        return {"solar_holds": bool(probe()), "plan_auto_owned": plan is not None and plan.auto_owned}

    def _core_windows(self) -> tuple[datetime | None, bool]:
        """The start of the plan's window open now (`None`: none), and whether one is ahead outside every window."""
        plan = self.plan
        if plan is None:
            return None, False
        try:
            windows = plan.windows
        except ValueError:
            return None, False
        now = dt_util.utcnow()
        open_start = next((start for start, end in windows if start <= now < end), None)
        return open_start, self._next_window_start() is not None

    def _core_start_facts(self) -> dict[str, Any]:
        open_start, _ahead = self._core_windows()
        return {
            "open_window_start": open_start,
            "control_on": self._control_on,
            "connected": self.adapter.vehicle_connected(),
            # A charger that says the car finished, with no stop of SpotNav's behind it: the car ended the charge.
            "finished": self._finished_repeat(),
            "start_pending": self._core_start_pending(),
            **self._core_hold_facts(),
        }

    def _core_take_car_facts(self) -> dict[str, Any]:
        """The car facts the car-ended rule last read (`_car_ended_holds_window`), once, as an event's facts."""
        facts = self._core_car_facts
        self._core_car_facts = NO_CAR_FACTS
        return facts.facts()

    def _core_facts(
        self, read: Callable[[], dict[str, Any]], kind: str, *, token: FeedToken | None = None
    ) -> dict[str, Any] | None:
        """Facts for an event of `kind`, read without ever raising into the real path (`None`: they could not be
        read, the event is not fed, and nothing automatic is sent for it: a failure, `SessionRunner.failed`)."""
        try:
            return read()
        except Exception as err:  # noqa: BLE001 - a failure, told: the event is not fed
            self._runner.failed("facts", kind, err, token=token)
            return None

    def _core_end_event(
        self,
        token: FeedToken,
        facts: dict[str, Any] | None,
        build: Callable[[], core_events.Event],
        *,
        outcome: CommandOutcome | None = None,
    ) -> None:
        if facts is None:
            self._runner.cancel(token)
            return
        try:
            event = build()
        except Exception as err:  # noqa: BLE001 - a failure, told: the event is not fed
            self._runner.failed("event", None, err, token=token)
            self._runner.cancel(token)
            return
        self._runner.end(token, event, outcome=outcome)

    def _core_stop_outcome(self, executed: bool) -> CommandOutcome:
        """What became of a stop: it went out (or the charger was known stopped), or not; one that sent nothing
        because the charge control said nothing is `unobserved`, and one a stop of ours still on its way answered
        for is `settled`."""
        return CommandOutcome(
            executed, unobserved=executed and self._core_unobserved, settled=executed and self._stop_settled
        )

    def _core_start_outcome(self, executed: bool) -> CommandOutcome:
        return CommandOutcome(executed, balancing_held=not executed and self._start_held_back)

    async def _recheck(self, what: str, act: Callable[[], Awaitable[bool]], *, refused: bool = False) -> bool:
        """A background task's decision taken again under the boundary's lock and the operation lock: the core
        decides on its session now (`core_events.Recheck`), and its verdict sends the command (`act`), or nothing.
        What the command did comes back to the core as its `CommandResult`. Returns whether it went out.
        A refused command (`refused`) is a plain not-sent outcome: no balancing hold is read into it."""
        token = self._runner.begin()
        facts = self._core_facts(
            lambda: self._recheck_facts(what), core_events.Recheck.kind, token=token
        )
        command = "start" if what == core_events.RECHECK_CLAIM else "stop"
        outcome: CommandOutcome | None = None
        try:
            verdict = None if facts is None else self._runner.verdict(core_events.Recheck(what=what, **facts), token)
            if verdict is None or (command, what) not in verdict:
                return False
            outcome = CommandOutcome(False)
            executed = await act()
            if refused:
                outcome = CommandOutcome(False)
            else:
                outcome = self._core_start_outcome(executed) if command == "start" else self._core_stop_outcome(executed)
            return executed
        finally:
            self._core_end_event(token, facts, lambda: core_events.Recheck(what=what, **facts), outcome=outcome)

    def _recheck_facts(self, what: str) -> dict[str, Any]:
        """The facts a background task's rule reads, read again under the lock (`core_events.Recheck`).

        The car-ended rule's facts are read only for the claim, the one decision that reads them: reading them may read
        the car's state of charge, which moves and saves its anchor."""
        open_start, ahead = self._core_windows()
        self._core_car_facts = NO_CAR_FACTS
        if what == core_events.RECHECK_CLAIM:
            self._car_ended_holds_window()
        car_facts = self._core_take_car_facts()
        commanded = what in (core_events.RECHECK_HOLD, core_events.RECHECK_PERSON_HOLD)
        return {
            "control_on": self._control_on if commanded else self._control_observation is True,
            "window_ahead_outside": ahead,
            "window_open": self.plan_window_active_now,
            "in_window": open_start is not None,
            "plan_present": self.plan is not None,
            "open_window_start": open_start,
            **car_facts,
            "handed_off": self._core_handed_off(),
            "top_off": self.top_off_until is not None,
            "start_pending": self._core_start_pending(),
            "owned": self._hold_state.owned,
            **self._core_hold_facts(),
        }

    async def _core_direct_stop(self, stop: Any, clear_schedule: bool) -> None:
        token = self._runner.begin()
        outcome = CommandOutcome(False)
        try:
            await stop
            outcome = self._core_stop_outcome(True)
        finally:
            self._runner.end(
                token, core_events.DirectStop(clear_schedule=clear_schedule), outcome=outcome
            )

    def _core_report_begin(self) -> tuple[FeedToken, core_events.Event | None]:
        """Before a report's decisions: the event as the report found it, decided at once (`_core_report_verdict`)."""
        token = self._runner.begin()
        event: core_events.Event | None = None
        observed = self._control_observation
        try:
            connected = self.adapter.vehicle_connected()
            if observed is False:
                event = core_events.ChargerReportedOff(
                    start_pending=self._core_start_pending(), connected=connected
                )
            elif observed is True:
                open_start, ahead = self._core_windows()
                self._core_car_facts = NO_CAR_FACTS
                self._car_ended_holds_window()
                event = core_events.ChargerReportedOn(
                    charging=self.charging,
                    was_on=self._hold.was_on,
                    connected=connected,
                    window_ahead_outside=ahead,
                    window_open=self.plan_window_active_now,
                    in_window=open_start is not None,
                    plan_present=self.plan is not None,
                    open_window_start=open_start,
                    handed_off=self._core_handed_off(),
                    start_pending=self._core_start_pending(),
                    stop_recent=self._core_stop_recent(),
                    owned=self._hold_state.owned,
                    hold_stop_overdue=self._hold_stop_overdue(),
                    **self._core_hold_facts(),
                    **self._core_car_facts.facts(),
                )
            elif connected is False:
                # A control that cannot be read says nothing of the charge; the report's "no car" still ends the hold.
                event = core_events.ChargerReportedUnreadable(connected=False)
        except Exception as err:  # noqa: BLE001 - nothing is sent for it: a failure, told
            self._runner.failed("report_facts", _report_kind(observed), err, token=token)
            event = None
        if event is not None:
            self._core_report_verdict = self._core_hold_verdict = self._runner.verdict(event, token)
        return token, event

    def _core_report_end(self, report: tuple[FeedToken, core_events.Event | None]) -> None:
        token, event = report
        self._core_report_verdict = self._core_hold_verdict = None
        if event is None:
            self._runner.cancel(token)
            return
        self._runner.end(token, event)

    def _observe_person_hold_timer(self) -> None:
        """`_observe_person_hold` outside a report (its retry, a restore, a stop's retry), fed as a timer
        (`PersonHold.observe_timer`)."""
        self._person_hold.observe_timer()

    def _async_spawn(self, work: Any, what: str) -> None:
        """Run one decision a timer or a report made, as a task whose failure is logged, not raised into
        Home Assistant's loop: a stop the charger did not execute keeps the charge as it was, and the
        next report or timer decides again."""
        self.hass.async_create_task(self._async_logged(work, what))

    async def _async_logged(self, work: Any, what: str) -> None:
        try:
            await work
        except Exception as err:  # noqa: BLE001 - logged; the charge stays as it was
            _LOGGER.warning("SpotNav charger %s: %s failed: %s", self.entry_id, what, type(err).__name__)

    def _cancel_timers(self) -> None:
        for cancel in self._timer_cancels:
            cancel()
        self._timer_cancels.clear()
        # The plan's timers go (a plan replaced or dropped, a re-arm, a shutdown): so does a window start's retry.
        self._cancel_start_retry()


# Loaded with this module, so the person hold's first import is never a disk read on the event loop (it imports this
# module, hence here at the end rather than at the top; `__init__` takes the class from it).
from .. import person_hold as _person_hold  # noqa: E402,F401
# The start of the charge in the car (`vehicles/vehicle_charge_start.py`) and the entry's background tasks, loaded with
# this module for the same reason (they reach `runtime`, which imports this module).
from ...runtime import entry_task  # noqa: E402
from ...vehicles import vehicle_charge_start as _charge_start  # noqa: E402
