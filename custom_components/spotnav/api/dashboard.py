"""The read-only WebSocket contract for the bundled SpotNav card and the app (API v1).

* `spotnav/list_chargers`: which chargers exist and what each can do;
* `spotnav/get_dashboard`: one charger's whole coherent view (settings, planning state, market,
  prices, plan, live facts, control, strategy, site, vehicles, composed status). The webhook's
  `dashboard` action answers the same payload for its own charger.

Rules:

* The backend stays the only authority: handlers capture what the repository, manager and
  controllers already hold; they fetch, plan and infer nothing.
* One response is one observation: everything is captured first from immutable values and the
  serializers only format it, so a racing settings write or price refresh cannot mix two states.
* No secrets: no webhook ids/URLs, owner ids, pairing URIs, entity ids, tokens or exception text.
* Nothing here acts: no service call, charger command, schedule installation or settings write.
* Serialization is pure, so tests pin the contract without opening a socket.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from collections.abc import Mapping
from typing import Any, Callable, Final, Iterable, Sequence

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import callback, HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.translation import async_get_cached_translations
from homeassistant.util import dt as dt_util

from .. import time_zones
from ..core.electric import TN_VOLTS_BETWEEN_PHASES
from ..const import (
    CONF_BATTERY_AGGREGATE_POWER_ENTITY,
    CONF_CHARGE_CONTROL,
    CONF_CHARGER_ENTRY_IDS,
    CONF_CURRENT_LIMIT,
    CONF_ENERGY_REGISTER_ENTITY,
    CONF_ENTRY_TYPE,
    CONF_MAIN_FUSE_A,
    CONF_MEASUREMENT_MODE,
    CONF_PHASE_SWITCHING,
    MEASUREMENT_MODE_DIRECT,
    CONF_SOLAR_FORECAST_ENTRIES,
    SOLAR_FORECAST_OWN,
    SOLAR_FORECAST_OWN_TITLE,
    CHARGER_PRIORITIES,
    DOMAIN,
    ENTRY_TYPE_SITE,
)
from ..entity import fiscal_view
from ..execution import auto_execution as execution
from ..execution.auto_execution import (
    AutoExecutor,
    ControlFacts,
    EXECUTION_NOT_APPLIED,
    pause_blocks_execution,
)
from ..execution.charger_entities import (
    charge_control_problem,
    CONFLICT_DISABLED,
    CONFLICT_OWN_MODE,
    FixableConflict,
)
from ..startup import NOT_STARTING, StartupState, startup_state
from ..execution.charger_connection import (
    CONNECTED,
    CONNECTION_STATES,
    DISCONNECTED as CONNECTION_DISCONNECTED,
    FINISHED as CONNECTION_FINISHED,
    UNKNOWN as CONNECTION_UNKNOWN,
)
from ..execution.charge_progress import (
    ChargeProgress,
    NOT_OBSERVED,
    STATE_VEHICLE_NOT_REQUESTING_CURRENT,
)
from ..execution.target_stop import charge_ceiling_percent, target_stop_time
from ..execution.controller import (
    ChargingController,
    CURRENT_RANGE_DEFAULT_MAX_A,
    current_range_dict,
    CURRENT_RANGE_SOURCE_DEFAULT,
)
from ..notifications.targets import available_targets
from ..setup_checklist import (
    SetupItem,
    capture_setup,
    capture_site_setup,
    grid_sign_rows,
    serialize_setup,
    with_site_rows,
)
from ..planning.auto_controller import AutoPlannerController, AutoSnapshot, fiscal_choice_for
from ..pricing.price_source import effective_settings, wire_revision
from ..planning.auto_settings import (
    AutoSettings,
    AutoSettingsStore,
    DEFAULT_CONSUMPTION_KWH_PER_10KM,
    IF_NOT_READY_ASK,
    FiscalOverride,
    DRIVER_TARGET_SOC,
    PauseIntent,
    STRATEGY_CHEAPEST,
)
from ..execution.hybrid_execution import charge_power_limits, hybrid_inputs, HybridInputs
from ..planning.hybrid_forecast import async_forecast_capable_domains, async_read_forecast_wh, own_forecast_read
from ..planning.hybrid_plan import CONFIDENCE_RAW, HybridConfig, forecast_credit
from ..planning.learned_energy import efficiency_for, learned_capacity_kwh, NOTHING_LEARNED, target_need
from ..planning.grid_voltage import voltage_between_phases_v
from ..planning.phases import charging_phases, ChargingPhases, onboard_suggestion
from ..planning.planner import chart_intervals, ChartInterval
from .sun import capture_sun
from ..sessions.inputs import sessions_block
from ..planning.status_compose import (
    CatchUpFacts,
    compose_status,
    HybridFacts,
    ImportTargetFacts,
    FuseExceededFacts,
    LoadBalancingFacts,
    OwnModeFacts,
    PlanningFacts,
    ProposalFacts,
    SocFacts,
    SocUnreadableFacts,
    SiteMeasurementFacts,
    SolarFacts,
    StatusFacts,
    TargetFacts,
)
from ..planning.strategy_options import strategy_options_for
from ..pricing.price_refresh import AreaPriceSnapshot, PriceRefreshManager
from ..pricing.price_repository import CatalogueSnapshot
from ..pricing.providers.notices import SourceStatus
from ..runtime import (
    charger_data,
    controller_for,
    domain_data,
    executor_for,
    holiday_dates,
    preview_for,
    site_controller_for,
)
from ..site.charger_current_offer import charger_own_current_sensors
from ..site.phase_detection import (
    async_detect_phases,
    PhaseDetectionResult,
    UNKNOWN as UNKNOWN_PHASES,
)
from ..site.measurement_problem import MeasurementProblem
from ..site.priority_store import charger_priority_value, site_solar_priority
from ..site.site_detection import direction_hint, site_detection
from ..site.site_capacity_controller import SiteCapacityController
from ..site.solar_capability import REASON_NEEDS_TOTAL_GRID_POWER
from ..util import aware_iso, finite_number
from ..vehicles import vehicle_properties
from ..vehicles.guest import guest_amount_kwh, is_guest
from ..vehicles.capability import REASON_SITE_DIRECTION_UNKNOWN
from ..vehicles.charger_inventory import charger_entries
from ..vehicles.duplicate_chargers import duplicates_of
from ..vehicles.soc_estimate import battery_room_kwh, CHARGE_EFFICIENCY
from ..vehicles.identification_sources import sources_block
from ..vehicles.level_problem import unreadable_facts
from ..vehicles.vehicle_charge_limit import charge_limit_range
from ..vehicles.vehicle_limit_raise import ceiling_for
from ..vehicles.vehicle_discovery import discover_vehicles, one_vehicle_scan, resolve_target_vehicle
from ..vehicles.vehicle_wake import wake_supported
from .charge_bar import charge_bar, ProgressFacts
from .entity_fields import phase_switching_offered
from .grid_tariff import capture_grid_tariff, CapturedGridTariff, demand_needs_grid_power, serialize_grid_tariff
from .price_source import capture_price_source, CapturedPriceSource, serialize_price_source
from .price_days import serialize_source as source_attribution
from .common import (
    ERROR_CHARGER_REQUIRED,
    ERROR_CHARGER_UNLOADED,
    ERROR_SITE_NOT_CHARGER,
    ERROR_UNKNOWN_CHARGER,
    ERROR_UNSUPPORTED_VERSION,
    is_admin,
    lookup_charger,
    unsupported_version_text,
)
from .settings import encode_pause, encode_settings, included_components, strategy_of

_LOGGER = logging.getLogger(__name__)


DASHBOARD_API_VERSION: Final = 1

#: The control vocabulary and decision rules live beside the execution boundary that enforces
#: them (`auto_execution.decide_axes`) and are re-exported for clients.
ACTION_START: Final = execution.ACTION_START
ACTION_STOP: Final = execution.ACTION_STOP
ACTION_RESUME: Final = execution.ACTION_RESUME
ACTION_NONE: Final = execution.ACTION_NONE
#: The automatic axis's action name: a `pause` in the contract, a `stop` with a typed choice on the wire.
ACTION_PAUSE: Final = execution.ACTION_PAUSE
CONTROL_NO_SETTINGS: Final = execution.CONTROL_NO_SETTINGS
CONTROL_PAUSE_UNSETTLED: Final = execution.CONTROL_PAUSE_UNSETTLED

STRATEGY_SOLAR: Final = "solar"
STRATEGY_HYBRID: Final = "hybrid"
STRATEGY_SOLAR_REASON: Final = "needs_solar_surplus_measurement"
STRATEGY_HYBRID_REASON: Final = "needs_solar_and_price_control"


#: Documented ceiling for one `get_dashboard` response (bytes of JSON), measured by the tests:
#: two days of 15-minute rows is the largest honest answer.
MAX_RESPONSE_BYTES: Final = 256 * 1024

#: Capability facts every charger advertises, all of them, in this order. The first six are about
#: this charger's configuration and adapter (`execution/chargers/`); the last four are the site's reads and everyday
#: writes over the charger's webhook (SpotNav 3.0, `api/site_webhook.py`; `true` for a charger a loaded site lists,
#: and absent from an older Home Assistant); the eleven between are the
#: server's abilities and always `true` (`price_days`, `plan_preview`, `dismiss_setup_item`, `fix_own_mode`,
#: `release_import_target`, `get_power_month`, `suggest_import_target`: the
#: webhook answers that action, so an app can tell an older Home Assistant that does not; `site_import_target`:
#: `update_site_settings` takes `import_target_kw`).
#: `current_limit`: the charger has a dynamic current limit (a configured number, or a service path); `set_current`: SpotNav may write a current to it (the
#: person opted in and its adapter can); `regulated_current`: load balancing may write it during a
#: session (false for a flash-stored setting, which is written at a session start only).
CAPABILITY_KEYS: Final = (
    "auto_price",
    "current_limit",
    "set_current",
    "regulated_current",
    "target_soc",
    "load_balancing",
    "refresh_vehicle",
    "set_charge_limit",
    "target_stop",
    "price_days",
    "plan_preview",
    "dismiss_setup_item",
    "fix_own_mode",
    "release_import_target",
    "get_power_month",
    "site_import_target",
    "suggest_import_target",
    "get_house",
    "get_heat",
    "battery_control",
    "get_site_settings_view",
)


def _count(value: Any) -> int | None:
    """A whole number, or `None`, for a value a caller declared may be absent."""
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _text(value: Any) -> str | None:
    return value if isinstance(value, str) and value else None


def _instant(value: Any) -> datetime | None:
    """An offset-bearing ISO instant, `None` for anything else."""
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _day(value: date | None) -> str | None:
    return None if value is None else value.isoformat()



@dataclass(frozen=True, slots=True)
class DashboardFailure:

    code: str
    message: str


@dataclass(frozen=True, slots=True)
class CapturedCharger:

    charger_id: str
    charger_name: str
    available: bool
    capabilities: tuple[tuple[str, bool], ...]
    #: Why the charger is unavailable when its charge control is gone, disabled or unavailable for half an hour
    #: (`control_missing`, `control_disabled`, `control_unavailable`), with the entity id; `None` otherwise.
    problem: str | None = None
    problem_entity: str | None = None

    def capability_map(self) -> dict[str, bool]:
        return dict(self.capabilities)


@dataclass(frozen=True, slots=True)
class CapturedLive:
    """The charger's own live facts, read once.

    `measured_current_a` is the current the charger measures now (`measured_current_of`), `None` where
    nothing measures it; a setpoint is never one.
    """

    charging: bool
    schedule_active: bool
    requested_current_a: int | float | None
    setpoint_current_a: int | float | None
    measured_current_a: float | None
    #: The charger's own scheduler or load balancer holds the charge (Easee's waiting statuses).
    held_by_charger: bool = False
    #: A limit outside SpotNav's reach that caps the charger below what SpotNav set (A; Easee's circuit limit).
    circuit_limit_a: float | None = None
    #: The charger's own enable switch is off, so it cannot start.
    charger_disabled: bool = False
    #: The charger's own modes that are on and its own enable switch when it is off, each with its fix.
    conflicts: tuple[FixableConflict, ...] = ()
    #: Home Assistant's words for each of `conflicts`, by entity id (`conflict_words`).
    conflict_words: tuple[tuple[str, ConflictWords], ...] = ()
    #: Under a person's Stop the charger kept charging after the stops SpotNav sent; no more are sent.
    ignores_person_stop: bool = False
    #: The next window's start while a charge is held back for it, and whether a person overrode it.
    hold_until: datetime | None = None
    hold_overridden: bool = False
    #: Whether the charger says when a car is plugged in (`ChargingController.reports_plug_in`).
    reports_plug_in: bool = True
    #: Under a person's Stop nothing can see the unplug (`ChargingController.stop_unplug_unseen`).
    stop_unplug_unseen: bool = False
    #: The charger rests in its own solar mode in place of a stop (`ChargingController.resting`).
    resting: bool = False
    #: A Start is in effect for a plan that charges to the car's own limit: the car ends it.
    charging_to_vehicle_limit: bool = False
    #: While the car finishes a charge to its own limit past the plan's last window, that top-off's
    #: deadline (`ChargingController.top_off_until`).
    top_off_until: datetime | None = None
    #: The charger is left on after a charge to the car's own limit that the car ended by itself
    #: (`ChargingController.left_on`, `execution/left_on.py`).
    left_on: bool = False
    #: The car's minimum charge level while its own charge runs (`min_soc_floor.py`), else `None`.
    min_soc_percent: float | None = None
    #: The car ended the plan's charge short of the target and the plan waits for its level
    #: (`ChargingController.car_ended_wait`), else `None`.
    car_ended_wait: dict[str, Any] | None = None
    #: The car stopped taking the plan's charge by itself and the plan is done for the plug-in
    #: (`ChargingController.car_ended_done`: `{"until"}`), else `None`.
    car_ended_done: dict[str, Any] | None = None
    #: The car refusing the offered current (`ChargingController.car_start_status`), else `None`.
    car_start: dict[str, Any] | None = None
    #: A start the car did not take (`ChargingController.start_not_taken_since`).
    start_not_taken: bool = False


@dataclass(frozen=True, slots=True)
class CapturedExecution:

    state: str
    error: str | None
    applied_identity: str | None
    pending_identity: str | None
    pending_attempt: int | None
    #: Whether a manual pause still suspends execution at this instant (a lapsed bounded pause
    #: reads `False` before the boundary settles the record); `None` with no boundary and no settings.
    paused: bool | None
    #: A manual Start accepted but not yet reported charging by the charger; not a claim it is charging.
    start_pending: bool = False


@dataclass(frozen=True, slots=True)
class CapturedTarget:
    """The target-stop facts of one observation: the current stop record, or why no target can be
    checked right now.
    """

    stop_soc_percent: float | None = None
    stop_basis: str | None = None
    stop_reading_age_s: float | None = None
    unverifiable_reason: str | None = None
    #: When the recorded stop was made.
    stopped_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class CapturedSite:
    """One charger's compact load-balancing summary."""

    site_name: str
    state: str
    reason: str
    measured_margin_a: tuple[tuple[str, float | None], ...]
    proposed_current_a: float | None
    limiting_phase: str | None
    active_control_enabled: bool
    #: The site's measurement mode (`const.MEASUREMENT_MODE_DIRECT`/`_DERIVED` or `"unavailable"`).
    measurement_mode: str
    #: Whether `solar` and `hybrid` can run on this site's measurement, and why not
    #: (`site/solar_capability.py`); the strategy block reads both.
    solar_capable: bool
    solar_reason: str | None
    #: Count of `CONF_CHARGER_ENTRY_IDS`, for "applies to all N chargers on this site" wording.
    charger_count: int
    #: Solar priority (derived from the site's priority list, `site/priority.py`) and hybrid's forecast sources
    #: (`const.CONF_SOLAR_FORECAST_ENTRIES`) from the site entry's data.
    solar_priority: str
    solar_forecast_selected: tuple[str, ...]
    #: Every config entry `update_site_settings` would accept for `solar_forecast`, as
    #: `(entry_id, title)`, plus any already-selected id that no longer qualifies.
    solar_forecast_choices: tuple[tuple[str, str], ...]
    #: Load balancing's availability from `SiteCapacityController.capability_snapshot`;
    #: `active_control_enabled` above is the opt-in, this is whether it could do anything.
    active_control_available: bool
    #: The stable reason `active_control_available` is `False`, from the snapshot's `blocking_reasons`.
    active_control_reason: str | None
    #: With `site_direction_unknown`, what the card should say about it: `use_power` (the meter's per-phase
    #: power would give the direction; the editor's Use applies it), `magnitude` (the meter reports its
    #: current as a size, so signing it cannot help) or `None` (the general advice). `site_detection.direction_hint`.
    active_control_hint: str | None
    #: This charger's row of `SiteCapacityController.solar_surplus_snapshot` / `.hybrid_snapshot`.
    solar_state: dict[str, Any] | None
    hybrid_state: dict[str, Any] | None
    #: The phases that make the site's measurement unusable, and why (`site/measurement_problem.py`), once
    #: that has lasted (`SiteCapacityController.lasting_measurement_problem`).
    measurement_problem: MeasurementProblem | None = None
    #: The current active control last gave this charger while it holds the car below what it asked
    #: for, and why where known (`SiteCapacityController.load_balancing_limit`).
    limit_a: float | None = None
    limit_cause: str | None = None
    #: Load balancing holds this charger's charge back: when it is tried again and why there is no room
    #: (`SiteCapacityController.balancing_pause`).
    balancing_paused: bool = False
    balancing_retry_at: datetime | None = None
    balancing_cause: str | None = None
    #: Whether load balancing can set this charger's current at all; one that can only be switched on and off is
    #: paused whole, never limited to a current.
    current_settable: bool = True
    #: What the site's import target does to this charger now (`SiteCapacityController.import_target_status`).
    import_target: Any = None
    #: The charge does not fit under the ceiling by its departure, with the person's choices (`site/does_not_fit.py`),
    #: else `None`.
    does_not_fit: dict[str, Any] | None = None
    #: The main fuse exceeded for a while with load balancing off (`site/fuse_exceeded.py`), else `None`.
    fuse_exceeded: dict[str, Any] | None = None


@dataclass(frozen=True, slots=True)
class CapturedSoc:
    """The state of charge a target is planned against, as the `soc` block states it.

    Every field may be `None`: a source that reports nothing right now (a sleeping car) is still a source.
    """

    value: float | None
    age_s: float | None
    source: str | None
    estimated: bool
    target_percent: float | None
    need_kwh: float | None
    capacity_kwh: float | None
    vehicle_name: str | None
    vehicle_id: str | None = None
    vehicle_choices: tuple[tuple[str, str], ...] = ()
    vehicle_max_percent: float | None = None
    #: The limit the target is planned to: the car's own, or the target while the charger can still raise the car's
    #: limit to it in this plug-in (`ChargingController.limit_raise_max`).
    target_max_percent: float | None = None
    #: The highest SpotNav raises this car's limit to for a target above it (the top of the range it can be written
    #: to), `None` when it cannot write it: what the card's line where the target is set says.
    raise_max_percent: float | None = None
    #: The wall energy the battery has room for, to the car's own limit (else 100 %).
    room_kwh: float | None = None
    #: The efficiency the card works a target out with: the car's learned one once trusted
    #: (`learned_energy.efficiency_for`), else `CHARGE_EFFICIENCY`.
    efficiency: float = CHARGE_EFFICIENCY


@dataclass(frozen=True, slots=True)
class CapturedVehicle:
    """One candidate vehicle as the root `vehicles` list states it.

    `capacity_kwh` is the resolved figure and `capacity_source` says which; `consumption_kwh_per_10km`
    is the vehicle's own, else the planner's default.
    """

    id: str
    name: str
    soc_entity_id: str | None
    capacity_kwh: float | None
    capacity_source: str | None
    consumption_kwh_per_10km: float | None
    max_percent: float | None
    soc_percent: float | None = None
    #: The onboard charger's phases (1 or 3): the stored answer, else three.
    onboard_phases: int = vehicle_properties.DEFAULT_ONBOARD_PHASES
    #: `1` when charges suggest the onboard charger is single-phase and nobody has answered yet.
    suggested_onboard_phases: int | None = None
    #: The car's plug and location sources for vehicle identification (`identification_sources.sources_block`).
    identification: dict[str, Any] | None = None
    #: The target percent the car is charged to at every charger (`vehicle_properties`), `None` when never set.
    target_percent: float | None = None
    #: The car's minimum charge level (`vehicle_properties`), `None` when off.
    min_percent: int | None = None
    #: What the car's own limit can be written to (`vehicle_charge_limit.charge_limit_range`), `None` when unknown.
    charge_limit_range: dict[str, float] | None = None
    #: Whether SpotNav wakes the car for a reading at a charge's end (`vehicle_wake`), `None` when its integration
    #: offers no wake.
    wake_for_reading: bool | None = None
    #: The battery size learned from charging at this charger while nobody states one
    #: (`learned_energy.learned_capacity_kwh`): the settings' hint, never a stored value; `None` otherwise.
    learned_capacity_kwh: float | None = None


@dataclass(frozen=True, slots=True)
class CapturedSummary:
    """The names a person would recognise the setup by, read once: friendly names, never entity ids.

    `current_path` is `change_configuration`, `number`, `easee_dynamic_limit`, `power` or `none` (also when the
    person has not opted in to SpotNav setting the current). `site` is `None` without a site.
    """

    start_stop_name: str | None
    current_path: str
    current_entity_name: str | None
    energy_name: str | None
    energy_automatic: bool
    site: tuple[float | None, str, str | None] | None
    vehicle_sensor_names: tuple[tuple[str, str | None], ...]


@dataclass(frozen=True, slots=True)
class CapturedDashboard:
    """One coherent observation of one charger, captured before anything is serialized: every field is
    a value read once, so the pure serializers cannot mix two observations.
    """

    generated_at: datetime
    charger: CapturedCharger
    settings: AutoSettings | None
    snapshot: AutoSnapshot | None
    catalogue: CatalogueSnapshot | None
    area_entry: Any
    area: AreaPriceSnapshot | None
    days: tuple[Any, ...]
    plan: Any
    live: CapturedLive
    execution: CapturedExecution
    #: Pause choices this charger can honour now, in product order; empty with no boundary.
    pause_choices: tuple[str, ...]
    intervals: tuple[ChartInterval, ...] | None
    site: CapturedSite | None
    #: The vehicle-side observation (`execution/charge_progress.py`); defaults to `NOT_OBSERVED`.
    charge_progress: ChargeProgress = NOT_OBSERVED
    #: The current this charger can be asked for, `{min_a, max_a, source}` (`current_range`).
    current_range: dict[str, Any] = field(
        default_factory=lambda: current_range_dict(
            CURRENT_RANGE_DEFAULT_MAX_A, CURRENT_RANGE_SOURCE_DEFAULT
        )
    )
    soc: CapturedSoc | None = None
    #: The car's level cannot be read now and the status says so (`capture_soc_unreadable`), else `None`.
    soc_unreadable: SocUnreadableFacts | None = None
    vehicles: tuple[CapturedVehicle, ...] = ()
    target_vehicle_id: str | None = None
    #: The phases a charge uses and what limits them (`planning/phases.py`).
    charging_phases: ChargingPhases | None = None
    target: CapturedTarget | None = None
    phase_result: PhaseDetectionResult = UNKNOWN_PHASES
    #: Every charger config entry `(id, name)` in creation order, so a paired app learns about
    #: chargers added, renamed or removed. No webhook id, no URL.
    chargers: tuple[tuple[str, str], ...] = ()
    strategy_options: tuple[str, ...] = ()
    #: Settings first-run defaults filled in that no edit has confirmed (`AutoSettingsStore.suggested`).
    suggested: tuple[str, ...] = ()
    summary: CapturedSummary | None = None
    #: The titles of the other charger entries that are this same physical charger.
    duplicates: tuple[str, ...] = ()
    #: This month's and last month's charge sessions (`sessions/summary.py`), or `None` with no record.
    sessions_summary: dict[str, Any] | None = None
    #: The charger's connection state and the entity it was read from (`execution/charger_connection.py`).
    connection: tuple[str, str | None] = (CONNECTION_UNKNOWN, None)
    #: The start-up grace (`startup.py`): what is still awaited right after the integration loaded.
    starting_up: StartupState = NOT_STARTING
    #: This charger's place in its site's order (`const.CHARGER_PRIORITIES`), `None` with no site.
    charger_priority: str | None = None
    #: The notify services the settings' `notifications.available` lists (`notifications/targets.py`).
    notify_available: tuple[tuple[str, str], ...] = ()
    #: Friendly names of the entities a status line names (`entity_id -> name`), where they have one.
    entity_names: tuple[tuple[str, str], ...] = ()
    #: The charger's own current sensors `(integration, sensors)` while solar says its current is not set and
    #: its integration has them (`site/charger_current_offer.py`), for the status line to name; else `None`.
    own_current_sensors: tuple[str, str] | None = None
    #: Which car is plugged in, while a plug-in is being identified (`vehicles/identification.py`), else `None`.
    identification: dict[str, Any] | None = None
    #: Every detected car, `(id, name)`, whether or not it is one of this charger's (`vehicle_ids`): what the
    #: settings tick from. `vehicles` lists only the charger's.
    vehicle_choices: tuple[tuple[str, str], ...] = ()
    #: The camera for identification: what to choose from and each car's reference pictures
    #: (`camera_identification.CameraIdentification.block`); `None` when nothing is offered or chosen.
    camera_identification: dict[str, Any] | None = None
    #: The departure calendar (`departure_calendar_block`): the calendars to choose from and what the plan made of the
    #: chosen one; `None` when there is no calendar to choose and none chosen.
    departure_calendar: dict[str, Any] | None = None
    #: The sun for the price chart (`api/sun.py`): measured before now, the corrected forecast after; `None` without a
    #: solar forecast.
    sun: dict[str, Any] | None = None
    #: A smart plug's measured power now, in kW (`ChargingController.measured_power_w`).
    measured_power_kw: float | None = None
    #: The charger's voltage between phases (`grid_voltage.voltage_between_phases_v`).
    voltage_between_phases_v: float = TN_VOLTS_BETWEEN_PHASES
    #: 1 while the sun switched the charge to one phase (`ChargingController.switched_phases`), else `None`.
    switched_phases: int | None = None
    #: The open charge session, `None` while none runs.
    session: CapturedSession | None = None
    #: The notifier's count of the plans it told (`ChargerNotifier.plan_notice`), `None` without a notifier.
    plan_notice: dict[str, Any] | None = None
    #: The charger's electricity price entry (`api/price_source.py`), or `None` while it prices with its own settings.
    price_source: CapturedPriceSource | None = None
    #: The price entry's grid tariff (`api/grid_tariff.py`), present exactly where `price_source` is.
    grid_tariff: CapturedGridTariff | None = None
    #: The settings record's `revision` on the wire, `None` for the stored one: the charger's own plus its price
    #: entry's write counter (`pricing/price_source.py:wire_revision`).
    wire_revision: int | None = None
    #: The area's price source and its notice (`pricing/providers/notices.py`), `None` without an area.
    source_status: SourceStatus | None = None
    #: What is still left to set up for this charger (`setup_checklist.py`), the card's "Get started" rows.
    setup: tuple[SetupItem, ...] = ()
    #: For the solar strategy with a forecast source: the sun it promises the car and when
    #: (`solar_forecast_window`), else `None`.
    solar_forecast: tuple[float, datetime, datetime] | None = None
    #: The guest car (`capture_guest`): whether one is planned for, the guest amount, whether "Guest car" goes first in
    #: the open question; and whether its amount is delivered (for the status only).
    guest: dict[str, Any] | None = None
    guest_done: bool = False


@dataclass(frozen=True, slots=True)
class CapturedSession:
    """The open charge session as the `progress` block states it."""

    started_at: datetime
    start_soc_percent: float | None
    #: The energy measured since it began; `None` for a session whose energy is an estimate.
    delivered_kwh: float | None


def capture_session(hass: HomeAssistant, entry_id: str) -> CapturedSession | None:
    data = charger_data(hass, entry_id)
    recorder = None if data is None else data.sessions
    session = None if recorder is None else recorder.session
    if session is None:
        return None
    return CapturedSession(
        started_at=session.start,
        start_soc_percent=finite_number(session.start_soc_percent),
        delivered_kwh=None if session.estimated else finite_number(session.energy_kwh),
    )


def measured_current_of(hass: HomeAssistant, entry_id: str, controller: ChargingController | None) -> float | None:
    """The current this charger draws now, in A (its highest phase), or `None` where nothing measures it.

    The charger's own measurement first (an OCPP connector's current import, or the measured-current
    sensors its integration has), else the per-phase measurement its site is wired to read for it.
    """
    if controller is not None:
        own = finite_number(controller.measured_current_a())
        if own is not None:
            return max(own, 0.0)
    site = site_binding(hass, entry_id)
    site_controller = None if site is None else site_controller_for(hass, site.entry_id)
    if site_controller is None:
        return None
    measurement = site_controller.charger_measured_current(entry_id)
    if measurement is None:
        return None
    values = [
        value.value
        for value in (measurement.l1, measurement.l2, measurement.l3)
        if value.problem is None and finite_number(value.value) is not None
    ]
    return max(0.0, *values) if values else None


def capture_target(controller: ChargingController | None) -> CapturedTarget | None:
    if controller is None:
        return None
    record = controller.target_stop_record
    if record is not None:
        return CapturedTarget(
            stop_soc_percent=finite_number(record.get("soc_percent")),
            stop_basis="estimate" if record.get("basis") == "estimate" else "reading",
            stop_reading_age_s=finite_number(record.get("reading_age_s")),
            stopped_at=target_stop_time(record),
        )
    plan = controller.plan
    if plan is None or plan.target_soc_percent is None:
        return CapturedTarget()
    reading = controller.target_reading()
    if reading is None:
        return CapturedTarget(unverifiable_reason="no_source")
    if reading.soc_percent is None:
        return CapturedTarget(unverifiable_reason="reading_unusable")
    return CapturedTarget()



_CHARGER_FAILURE_TEXT: Final = {
    ERROR_UNKNOWN_CHARGER: "No such charger",
    ERROR_SITE_NOT_CHARGER: "That id is a site, not a charger",
    ERROR_CHARGER_UNLOADED: "That charger is not loaded",
}


def resolve_charger_request(hass: HomeAssistant, payload: dict[str, Any]) -> ConfigEntry | DashboardFailure:
    """The charger a request names, or a stable refusal.

    Four answers: a missing id is a bad request, a *site* id is the wrong kind of entry, an unknown id
    does not disclose whether another integration owns it, and a known charger that is not loaded says so.
    """
    charger_id = payload.get("charger_id")
    if not isinstance(charger_id, str) or not charger_id:
        return DashboardFailure(ERROR_CHARGER_REQUIRED, "A charger_id is required")
    entry, code = lookup_charger(hass, charger_id)
    if entry is None:
        return DashboardFailure(code, _CHARGER_FAILURE_TEXT[code])
    return entry


def _site_entries(hass: HomeAssistant) -> list[ConfigEntry]:
    return sorted(
        (
            entry
            for entry in hass.config_entries.async_entries(DOMAIN)
            if entry.data.get(CONF_ENTRY_TYPE) == ENTRY_TYPE_SITE
            and entry.state is ConfigEntryState.LOADED
        ),
        key=lambda entry: (entry.title.casefold(), entry.entry_id),
    )


def site_binding(hass: HomeAssistant, charger_entry_id: str) -> ConfigEntry | None:
    """The loaded site entry that lists this charger, if any (configured membership, not health)."""
    for entry in _site_entries(hass):
        members = entry.data.get(CONF_CHARGER_ENTRY_IDS) or []
        if charger_entry_id in members:
            return entry
    return None


def capabilities_for(
    hass: HomeAssistant, entry: ConfigEntry, controller: ChargingController | None
) -> tuple[tuple[str, bool], ...]:
    """What this charger can do right now, from what is loaded and configured (facts, not name guesses).

    `auto_price`: the Auto preview exists; `current_limit`: a current-limit entity is configured, or
    the adapter sets a current some other way; `set_current` and `regulated_current`: what the
    charger's adapter supports now (see `CAPABILITY_KEYS`); `target_soc`: `target_soc_capable`;
    `load_balancing`: a loaded site lists it; the next eleven are the server's abilities. The last four (SpotNav
    3.0) are the site's reads and everyday writes over this charger's webhook (`api/site_webhook.py`), true for a
    charger a loaded site lists: `get_house` (with `get_house_now`, `get_house_history`, `get_house_loads`),
    `get_heat` (with `get_heat_history`, `update_heat`), `battery_control` and `get_site_settings_view`.
    """
    in_site = site_binding(hass, entry.entry_id) is not None
    adapter_capabilities = None if controller is None else controller.adapter.capabilities
    set_current = bool(adapter_capabilities is not None and adapter_capabilities.set_current)
    return (
        ("auto_price", preview_for(hass, entry.entry_id) is not None),
        ("current_limit", bool(controller is not None and controller.current_limit) or set_current),
        ("set_current", set_current),
        (
            "regulated_current",
            bool(adapter_capabilities is not None and adapter_capabilities.regulated_current),
        ),
        ("target_soc", target_soc_capable(hass, entry.entry_id)),
        ("load_balancing", in_site),
        ("refresh_vehicle", True),
        ("set_charge_limit", True),
        ("target_stop", True),
        ("price_days", True),
        ("plan_preview", True),
        ("dismiss_setup_item", True),
        ("fix_own_mode", True),
        ("release_import_target", True),
        ("get_power_month", True),
        ("site_import_target", True),
        ("suggest_import_target", True),
        ("get_house", in_site),
        ("get_heat", in_site),
        ("battery_control", in_site),
        ("get_site_settings_view", in_site),
    )


def target_soc_capable(hass: HomeAssistant, entry_id: str) -> bool:
    """Whether a target state of charge can be planned and enforced for this charger now.

    The same reader the planner uses: a state-of-charge source resolves (value not required) and a
    battery size is known. With no vehicle selected, any discovered vehicle that reports its pack size
    qualifies, so the mode can be offered in order to select one.
    """
    data = charger_data(hass, entry_id)
    reader = None if data is None else data.soc_reader
    if reader is None:
        return False
    store = domain_data(hass).auto_store
    settings = None if store is None else store.settings(entry_id)
    stored = None if settings is None else settings.target.vehicle_id
    allowed = None if settings is None else settings.vehicle_ids
    vehicle_id, _ = resolve_target_vehicle(hass, stored, allowed)
    if vehicle_id is None:
        if reader.has_source(None) and reader.capacity_kwh(None) is not None:
            return True
        return any(
            candidate.battery_capacity_kwh
            or vehicle_properties.stored_properties(hass, candidate.id).capacity_kwh
            for candidate in discover_vehicles(hass)
            if allowed is None or candidate.id in allowed
        )
    if not reader.has_source(vehicle_id):
        return False
    capacity = reader.capacity_kwh(vehicle_id)
    if capacity is not None:
        return True
    # Nobody states a battery size: the one learned from charging stands in (`learned_energy.learned_capacity_kwh`).
    preview = preview_for(hass, entry_id)
    return preview is not None and learned_capacity_kwh(preview.learned_energy(vehicle_id, None), None) is not None


def calendar_target_percent(preview: AutoPlannerController | None) -> float | None:
    """The level the departure calendar's event gives the plan (`AutoPlannerController._calendar_overlay`), or
    `None` when the plan charges to the stored target: no event ahead, none with a level, or a charger planning an
    amount. The stored target stays the person's; this is the one the plan and the card count on."""
    status = None if preview is None else preview.calendar_status()
    if status is None or status.get("state") != "used" or status.get("target_used") != "percent":
        return None
    return finite_number(status.get("target_percent"))


def capture_soc(
    hass: HomeAssistant, entry_id: str, settings: AutoSettings | None
) -> CapturedSoc | None:
    """The `soc` block, read once; `None` when no source resolves for this charger."""
    data = charger_data(hass, entry_id)
    reader = None if data is None else data.soc_reader
    if reader is None or settings is None:
        return None
    vehicle_id, candidates = resolve_target_vehicle(hass, settings.target.vehicle_id, settings.vehicle_ids)
    choose = vehicle_id is None and len(candidates) > 1
    if not reader.has_source(vehicle_id) and not choose:
        return None
    max_percent = reader.vehicle_max_percent(vehicle_id)
    span = charge_limit_range(hass, vehicle_id) if vehicle_id else None
    raise_max = None if span is None else span["max"]
    reading = reader.read(vehicle_id)
    capacity = reader.capacity_kwh(vehicle_id)
    preview = preview_for(hass, entry_id)
    # The plan's target: an event's in the departure calendar while it is ahead, else the stored one.
    calendar_target = calendar_target_percent(preview) if settings.departure_enabled else None
    target = settings.target.target_percent if calendar_target is None else calendar_target
    target_max = ceiling_for(max_percent, target, None if data is None else data.controller.limit_raise_max(vehicle_id, target))
    value = None if reading is None else reading.soc_percent
    # The planner's own learned figure for this car (`learned_energy.target_need`): the need here is the plan's.
    learned = NOTHING_LEARNED if preview is None else preview.learned_energy(vehicle_id, capacity)
    # Nobody states a battery size: the one learned from charging stands in, as it does for the plan.
    capacity = capacity if capacity is not None else learned_capacity_kwh(learned, None)
    need = None
    if value is not None and target is not None:
        _, need = target_need(
            learned,
            soc_percent=value,
            capacity_kwh=capacity,
            target_percent=target,
            vehicle_max_percent=target_max,
        )
    return CapturedSoc(
        value=value,
        age_s=None if reading is None else reading.age_s,
        source=None if reading is None else reading.source,
        estimated=bool(reading is not None and reading.estimated),
        target_percent=target,
        need_kwh=need,
        capacity_kwh=capacity,
        vehicle_name=reader.vehicle_name(vehicle_id),
        vehicle_id=vehicle_id,
        vehicle_choices=tuple((c.id, c.name) for c in candidates) if len(candidates) > 1 else (),
        vehicle_max_percent=max_percent,
        target_max_percent=target_max,
        raise_max_percent=raise_max,
        room_kwh=battery_room_kwh(soc_percent=value, capacity_kwh=capacity, vehicle_max_percent=max_percent),
        efficiency=efficiency_for(learned, capacity),
    )


def capture_soc_unreadable(
    hass: HomeAssistant,
    entry_id: str,
    settings: AutoSettings | None,
    controller: ChargingController | None,
    now: datetime,
) -> SocUnreadableFacts | None:
    """The car a target is for has a level entity that reads nothing now (`level_problem.py`), and the charger does
    not say it is unplugged: an away car's level is nobody's concern until it is back. `None` otherwise, and once the
    level reads again."""
    if settings is None or settings.driver != DRIVER_TARGET_SOC or controller is None:
        return None
    if controller.connection()[0] == CONNECTION_DISCONNECTED:
        return None
    data = charger_data(hass, entry_id)
    reader = None if data is None else data.soc_reader
    if reader is None:
        return None
    vehicle_id, _ = resolve_target_vehicle(hass, settings.target.vehicle_id, settings.vehicle_ids)
    if vehicle_id is None:
        return None
    entity_id = reader.unreadable_entity(vehicle_id)
    return None if entity_id is None else unreadable_facts(hass, entity_id, now)


def capture_vehicles(
    hass: HomeAssistant, entry_id: str, settings: AutoSettings | None
) -> tuple[tuple[CapturedVehicle, ...], str | None]:
    """The root `vehicles` and `target_vehicle_id` for one charger, read once.

    Every vehicle the planner could choose. Capacity follows `SocReader.capacity_with_source`;
    consumption is the vehicle's own else the planner's default.
    """
    data = charger_data(hass, entry_id)
    reader = None if data is None else data.soc_reader
    stored = None if settings is None else settings.target.vehicle_id
    target_id, candidates = resolve_target_vehicle(hass, stored, None if settings is None else settings.vehicle_ids)
    preview = preview_for(hass, entry_id)
    rows: list[CapturedVehicle] = []
    for choice in candidates:
        own = vehicle_properties.stored_properties(hass, choice.id)
        if reader is not None:
            capacity, source = reader.capacity_with_source(choice.id)
            max_percent = reader.vehicle_max_percent(choice.id)
            reading = reader.peek(choice.id)
            soc_percent = None if reading is None else reading.soc_percent
        else:
            capacity, source, max_percent = own.capacity_kwh, ("stored" if own.capacity_kwh else None), None
            soc_percent = None
        rows.append(
            CapturedVehicle(
                id=choice.id,
                name=choice.name,
                soc_entity_id=choice.selected_entity_id,
                capacity_kwh=capacity,
                capacity_source=source,
                consumption_kwh_per_10km=(
                    own.consumption_kwh_per_10km
                    if own.consumption_kwh_per_10km is not None
                    else DEFAULT_CONSUMPTION_KWH_PER_10KM
                ),
                max_percent=max_percent,
                soc_percent=soc_percent,
                onboard_phases=own.phases,
                suggested_onboard_phases=onboard_suggestion(hass, choice.id),
                identification=sources_block(hass, choice.id),
                target_percent=own.target_percent,
                min_percent=own.min_percent,
                charge_limit_range=charge_limit_range(hass, choice.id),
                wake_for_reading=own.wake_for_reading if wake_supported(hass, choice.id) else None,
                learned_capacity_kwh=(
                    preview.learned_battery_kwh(choice.id) if capacity is None and preview is not None else None
                ),
            )
        )
    return tuple(rows), target_id


#: How the adapter's current path kinds read in the summary.
_CURRENT_PATH_CODES: Final = {
    "ocpp": "change_configuration",
    "number": "number",
    "service": "easee_dynamic_limit",
    "power": "power",
}


def _entity_name(hass: HomeAssistant, entity_id: Any) -> str | None:
    """An entity's friendly name (its state's name, else the registry's), or `None`; never its id."""
    if not isinstance(entity_id, str) or not entity_id:
        return None
    state = hass.states.get(entity_id)
    if state is not None:
        return state.name
    registered = er.async_get(hass).async_get(entity_id)
    if registered is None:
        return None
    return registered.name or registered.original_name or None


@dataclass(frozen=True, slots=True)
class ConflictWords:
    """One of the charger's own settings in Home Assistant's words, in its configured language: the entity's name,
    and the display names of its state and of the value its fix writes (`None` where Home Assistant names none)."""

    entity_name: str | None = None
    state_name: str | None = None
    value_name: str | None = None


_NO_WORDS: Final = ConflictWords()


def _state_word(hass: HomeAssistant, entity_id: str, value: str | None) -> str | None:
    """How Home Assistant shows `value` as this entity's state: the integration's own translation of it, else the
    domain's (a switch's `on`), else `None`. Only translations already loaded are read (an entity's platform loads
    its own and its domain's, in the configured language, when it is set up)."""
    if value is None:
        return None
    domain = entity_id.split(".", 1)[0]
    language = hass.config.language
    registered = er.async_get(hass).async_get(entity_id)
    if registered is not None and registered.translation_key:
        key = f"component.{registered.platform}.entity.{domain}.{registered.translation_key}.state.{value}"
        found = async_get_cached_translations(hass, language, "entity", registered.platform).get(key)
        if found:
            return found
    key = f"component.{domain}.entity_component._.state.{value}"
    return async_get_cached_translations(hass, language, "entity_component", domain).get(key) or None


def conflict_words(hass: HomeAssistant, conflict: FixableConflict) -> ConflictWords:
    """`ConflictWords` for one of the charger's own settings, read now."""
    return ConflictWords(
        entity_name=_entity_name(hass, conflict.entity_id),
        state_name=_state_word(hass, conflict.entity_id, conflict.state),
        value_name=_state_word(hass, conflict.entity_id, conflict.value),
    )


def capture_summary(
    hass: HomeAssistant, entry: ConfigEntry, vehicles: Iterable[CapturedVehicle]
) -> CapturedSummary:
    """The setup in words (see `CapturedSummary`), from the same facts the card's Charger and Site
    summaries read: the adapter's start/stop and current paths, the stored energy register, the
    site's fuse, stored measurement mode and battery sensor.
    """
    controller = controller_for(hass, entry.entry_id)
    start_stop_id: Any = None
    current_path = "none"
    current_entity_id: Any = None
    if controller is not None:
        adapter = controller.adapter
        description = adapter.describe()
        entity_ids = description["start_stop"].get("entity_ids") or []
        start_stop_id = entity_ids[0] if entity_ids else None
        if adapter.current_enabled:
            current_path = _CURRENT_PATH_CODES.get(description["current"]["kind"], "none")
        current_entity_id = description["current"].get("entity_id")
    else:
        current_entity_id = entry.data.get(CONF_CURRENT_LIMIT)
    if not start_stop_id:
        start_stop_id = entry.data.get(CONF_CHARGE_CONTROL)
    energy_id = entry.data.get(CONF_ENERGY_REGISTER_ENTITY) or None
    site_entry = site_binding(hass, entry.entry_id)
    site = None
    if site_entry is not None:
        fuse = finite_number(site_entry.data.get(CONF_MAIN_FUSE_A))
        site = (
            fuse,
            str(site_entry.data.get(CONF_MEASUREMENT_MODE, MEASUREMENT_MODE_DIRECT)),
            _entity_name(hass, site_entry.data.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY) or None),
        )
    return CapturedSummary(
        start_stop_name=_entity_name(hass, start_stop_id),
        current_path=current_path,
        current_entity_name=_entity_name(hass, current_entity_id),
        energy_name=_entity_name(hass, energy_id),
        energy_automatic=energy_id is None,
        site=site,
        vehicle_sensor_names=tuple(
            (vehicle.id, _entity_name(hass, vehicle.soc_entity_id)) for vehicle in vehicles
        ),
    )


def capture_charger(hass: HomeAssistant, entry: ConfigEntry) -> CapturedCharger:
    """One charger as the contract states it, captured now."""
    controller = controller_for(hass, entry.entry_id)
    problem = (
        None
        if controller is None
        else charge_control_problem(hass, controller.charge_control, at_rest=controller.adapter.control_at_rest())
    )
    return CapturedCharger(
        charger_id=entry.entry_id,
        charger_name=entry.title,
        available=controller is not None and problem is None,
        capabilities=capabilities_for(hass, entry, controller),
        problem=problem,
        problem_entity=None if problem is None or controller is None else controller.charge_control,
    )


def capture_chargers(hass: HomeAssistant) -> tuple[CapturedCharger, ...]:
    """Every charger entry, never a site, ordered by case-folded name then entry id (a stable tie-break
    for equal names).
    """
    entries = sorted(
        charger_entries(hass),
        key=lambda entry: (entry.title.casefold(), entry.entry_id),
    )
    return tuple(capture_charger(hass, entry) for entry in entries)


def solar_forecast_choices(
    hass: HomeAssistant, domains: frozenset[str], selected_ids: Iterable[str], *, solar_capable: bool = False
) -> tuple[tuple[str, str], ...]:
    """Every config entry `update_site_settings` accepts for `solar_forecast`, as `(entry_id, title)`.

    The entries whose integration implements the Energy dashboard's solar-forecast platform
    (`domains`), then SpotNav's own forecast (`SOLAR_FORECAST_OWN`) on a site that can run Sol/Hybrid
    (`solar_capable`), plus any already-selected id that no longer qualifies so a stored choice stays
    selectable. The same listing the site options flow's picker offers, read independently.
    """
    options: list[tuple[str, str]] = [
        (entry.entry_id, entry.title or entry.entry_id)
        for entry in hass.config_entries.async_entries()
        if entry.domain in domains
    ]
    if solar_capable:
        options.append((SOLAR_FORECAST_OWN, SOLAR_FORECAST_OWN_TITLE))
    known = {entry_id for entry_id, _ in options}
    for entry_id in selected_ids:
        if entry_id in known:
            continue
        if entry_id == SOLAR_FORECAST_OWN:
            options.append((entry_id, SOLAR_FORECAST_OWN_TITLE))
            known.add(entry_id)
            continue
        stored_entry = hass.config_entries.async_get_entry(entry_id)
        options.append((entry_id, stored_entry.title if stored_entry is not None else entry_id))
        known.add(entry_id)
    return tuple(options)



def _active_control_reason(controller: SiteCapacityController) -> str | None:
    """The stable reason load balancing is unavailable, or `None` when it is available.

    Reuses `SiteCapacityController.capability_snapshot` and adds no opinion of its own: when neither
    blocking reason applies but it is still unavailable, the missing condition is "no
    site-controllable charger", reported by elimination.
    """
    load_balancing = controller.capability_snapshot.load_balancing
    if load_balancing.active_available:
        # Available, but on the measured current alone (lowered on an overload, raised within the room it leaves,
        # no export counted as room): said so, with what to set (`REASON_SITE_DIRECTION_UNKNOWN`).
        if REASON_SITE_DIRECTION_UNKNOWN in load_balancing.blocking_reasons:
            return REASON_SITE_DIRECTION_UNKNOWN
        return None
    # Unavailable for another cause: that one, never the direction reason, which needs it available.
    other = [reason for reason in load_balancing.blocking_reasons if reason != REASON_SITE_DIRECTION_UNKNOWN]
    if other:
        return str(other[0])
    return "no_commandable_charger"


def _active_control_hint(
    hass: HomeAssistant, entry: ConfigEntry, controller: SiteCapacityController, reason: str | None
) -> str | None:
    """`direction_hint` for a site that cannot tell import from export, read from the registries in memory;
    `None` for any other reason."""
    if reason != REASON_SITE_DIRECTION_UNKNOWN:
        return None
    return direction_hint(site_detection(hass, entry), controller.load_balancing_entity_ids())


def capture_site(
    hass: HomeAssistant,
    charger_entry_id: str,
    *,
    forecast_domains: frozenset[str] = frozenset(),
) -> CapturedSite | None:
    """This charger's compact load-balancing summary, or `None` when it has no site.

    `forecast_domains` (`hybrid_forecast.async_forecast_capable_domains`) is an async read the caller
    performs first and passes in, since this capture is synchronous.
    """
    entry = site_binding(hass, charger_entry_id)
    if entry is None:
        return None
    controller = site_controller_for(hass, entry.entry_id)
    if controller is None:
        return None
    result = controller.result
    allocation = next(
        (
            candidate
            for candidate in result.allocations
            if candidate.charger_entry_id == charger_entry_id
        ),
        None,
    )
    members = entry.data.get(CONF_CHARGER_ENTRY_IDS) or []
    solar_priority = site_solar_priority(hass, entry)
    selected_forecast_ids = tuple(entry.data.get(CONF_SOLAR_FORECAST_ENTRIES, []) or ())
    solar_snapshot = controller.solar_surplus_snapshot.get(charger_entry_id)
    hybrid_snapshot = controller.hybrid_snapshot.get(charger_entry_id)
    capability = controller.capability_snapshot
    limit_a, limit_cause = controller.load_balancing_limit(charger_entry_id)
    balancing = controller.balancing_pause(charger_entry_id)
    active_control_reason = _active_control_reason(controller)
    return CapturedSite(
        site_name=entry.title,
        state=str(result.state),
        reason=str(result.reason),
        measured_margin_a=tuple(
            (str(phase), finite_number(margin))
            for phase, margin in result.measured_margin_a.items()
        ),
        proposed_current_a=None if allocation is None else finite_number(allocation.proposed_current_a),
        limiting_phase=None if allocation is None else _text(allocation.limiting_phase),
        # The running controller's opt-in, which every gate reads and `update_site_settings` changes.
        active_control_enabled=controller.active_control_enabled,
        measurement_mode=str(result.measurement_mode),
        solar_capable=capability.solar.capable,
        solar_reason=capability.solar.reason,
        charger_count=len(members),
        solar_priority=str(solar_priority),
        solar_forecast_selected=selected_forecast_ids,
        solar_forecast_choices=solar_forecast_choices(
            hass, forecast_domains, selected_forecast_ids, solar_capable=capability.solar.capable
        ),
        active_control_available=capability.load_balancing.active_available,
        active_control_reason=active_control_reason,
        active_control_hint=_active_control_hint(hass, entry, controller, active_control_reason),
        solar_state=dict(solar_snapshot) if solar_snapshot is not None else None,
        hybrid_state=dict(hybrid_snapshot) if hybrid_snapshot is not None else None,
        measurement_problem=controller.lasting_measurement_problem,
        limit_a=finite_number(limit_a),
        limit_cause=limit_cause,
        balancing_paused=balancing is not None,
        balancing_retry_at=None if balancing is None else balancing.retry_at,
        balancing_cause=None if balancing is None else balancing.cause,
        current_settable=bool(getattr(controller_for(hass, charger_entry_id), "is_commandable", True)),
        import_target=controller.import_target_status(charger_entry_id),
        does_not_fit=_does_not_fit(controller, charger_entry_id),
        fuse_exceeded=controller.fuse_exceeded.snapshot(),
    )


def _does_not_fit(controller: Any, charger_entry_id: str) -> dict[str, Any] | None:
    """The charge's "does not fit" block (`site/does_not_fit.py`), or `None`; never fails the dashboard."""
    from ..site.does_not_fit import site_does_not_fit  # noqa: PLC0415 - it imports the site

    try:
        return site_does_not_fit(controller, charger_entry_id)
    except Exception:  # noqa: BLE001 - the dashboard stands without it
        _LOGGER.debug("SpotNav dashboard: the does-not-fit block could not be made", exc_info=True)
        return None


def _held_documents(
    repository: Any, area_id: str | None, tz: str | None, now: datetime
) -> tuple[tuple[Any, ...], tuple[Any, ...]]:
    """The day snapshots the repository holds for this area, today then tomorrow; a day with no
    document is absent, so a chart never invents a tomorrow nobody published.
    """
    if repository is None or area_id is None or tz is None:
        return ((), ())
    zone = time_zones.zone(tz)
    if zone is None:
        return ((), ())
    today = now.astimezone(zone).date()
    documents: list[Any] = []
    held: list[Any] = []
    for day in (today, today + timedelta(days=1)):
        snapshot = repository.day_snapshot(area_id, day)
        held.append(snapshot)
        if snapshot.document is not None:
            documents.append(snapshot.document)
    return (tuple(documents), tuple(held))


def _forecast_pending(
    settings: Any, site: CapturedSite | None, loaded: Callable[[str], bool] = lambda _entry_id: False
) -> bool:
    """Whether hybrid waits for a configured solar forecast that has not yet loaded: sources are
    chosen, none has been read, and not every chosen forecast integration has finished loading.
    Only the hybrid strategy depends on one. A loaded integration ends the wait at once; hybrid's
    own next reading (which may come minutes later) is not awaited.
    """
    if settings is None or strategy_of(settings) != STRATEGY_HYBRID or site is None:
        return False
    if not site.solar_forecast_selected or (site.hybrid_state or {}).get("forecast_sources"):
        return False
    return not all(loaded(entry_id) for entry_id in site.solar_forecast_selected)


def _entry_loaded(hass: HomeAssistant) -> Callable[[str], bool]:
    def loaded(entry_id: str) -> bool:
        if entry_id == SOLAR_FORECAST_OWN:
            return True  # SpotNav's own: nothing to wait for
        entry = hass.config_entries.async_get_entry(entry_id)
        return entry is not None and entry.state is ConfigEntryState.LOADED

    return loaded


def capture_dashboard(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    forecast_domains: frozenset[str] = frozenset(),
    solar_inputs: HybridInputs | None = None,
) -> CapturedDashboard:
    """Read this charger's whole state once.

    Everything a response can carry is read here: the settings record, the preview snapshot, the
    catalogue snapshot, the held documents, the controller's and execution boundary's facts and the
    site summary. `forecast_domains` is passed straight to `capture_site`; `solar_inputs` is the site's
    forecast as a plan counts on it (`async_solar_inputs`), read first because this capture is synchronous. Being
    synchronous, it scans the registries for vehicles once, for every part that asks (`one_vehicle_scan`).
    """
    with one_vehicle_scan():
        return _capture_dashboard(
            hass, entry, forecast_domains=forecast_domains, solar_inputs=solar_inputs
        )


def _capture_dashboard(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    forecast_domains: frozenset[str],
    solar_inputs: HybridInputs | None,
) -> CapturedDashboard:
    entry_id = entry.entry_id
    store: AutoSettingsStore | None = domain_data(hass).auto_store
    manager: PriceRefreshManager | None = domain_data(hass).price_refresh
    preview = preview_for(hass, entry_id)
    executor: AutoExecutor | None = executor_for(hass, entry_id)
    repository = domain_data(hass).price_repository
    controller = controller_for(hass, entry_id)
    conflicts = () if controller is None else tuple(controller.charger_conflicts)

    now = dt_util.utcnow()
    # The area and fees are the price source's (`pricing/price_source.py`): the market, the `fiscal` block and the
    # settings record's `area_id`/`overrides` all follow it. Without a price entry it is the stored record.
    settings = None if store is None else effective_settings(hass, entry_id, store.settings(entry_id))
    phones = domain_data(hass).phones
    if settings is not None and phones is not None:
        # The phones that hear this charger, as a client before the per-phone settings reads them.
        settings = replace(settings, notifications=phones.charger_view(entry_id, settings.notifications.url))
    snapshot = None if preview is None else preview.snapshot()
    catalogue = None if repository is None else repository.catalogue_snapshot()
    area_id = None if settings is None else settings.area_id
    area_entry = None if catalogue is None or area_id is None else catalogue.area(area_id)

    fiscal = (
        None
        if settings is None or area_entry is None
        else fiscal_choice_for(settings, area_entry, holiday_dates(hass))
    )
    documents, days = _held_documents(
        repository, area_id, None if area_entry is None else area_entry.tz, now
    )
    intervals = (
        None
        if fiscal is None or area_entry is None or not documents
        else chart_intervals(
            documents, currency=area_entry.currency, fiscal=fiscal
        )
    )

    vehicles, target_vehicle_id = capture_vehicles(hass, entry_id, settings)
    site = capture_site(hass, entry_id, forecast_domains=forecast_domains)
    soc = capture_soc(hass, entry_id, settings)
    soc_unreadable = capture_soc_unreadable(hass, entry_id, settings, controller, now)
    notify_available = available_targets(hass)
    starting_up = startup_state(
        now=now,
        started_at=domain_data(hass).started_at,
        forecast_pending=_forecast_pending(settings, site, _entry_loaded(hass)),
        charger_pending=bool(controller is not None and controller.states_unreported),
    )
    grid_tariff = capture_grid_tariff(hass, entry_id)
    return CapturedDashboard(
        generated_at=now,
        charger=capture_charger(hass, entry),
        settings=settings,
        wire_revision=None if settings is None else wire_revision(hass, entry_id, settings.revision),
        snapshot=snapshot,
        catalogue=catalogue,
        area_entry=area_entry,
        source_status=None if repository is None or area_id is None else repository.source_status(area_id),
        area=None if manager is None or area_id is None else manager.area_snapshot(area_id),
        days=days,
        plan=None if controller is None else controller.plan,
        live=CapturedLive(
            # Always a boolean (a paired app decodes it strictly); "not yet known" is `starting_up`.
            charging=bool(controller is not None and controller.charging),
            schedule_active=bool(controller is not None and controller.plan is not None),
            requested_current_a=None if controller is None else controller.requested_current_a,
            setpoint_current_a=None if controller is None else controller.setpoint_current_a,
            measured_current_a=measured_current_of(hass, entry_id, controller),
            held_by_charger=bool(controller is not None and controller.held_by_charger),
            circuit_limit_a=None if controller is None else controller.circuit_limit_a,
            charger_disabled=bool(controller is not None and controller.charger_disabled),
            conflicts=conflicts,
            conflict_words=tuple((found.entity_id, conflict_words(hass, found)) for found in conflicts),
            ignores_person_stop=bool(controller is not None and controller.ignores_person_stop),
            hold_until=None if controller is None else controller.hold_until,
            hold_overridden=bool(controller is not None and controller.hold_overridden),
            reports_plug_in=bool(controller is not None and controller.reports_plug_in),
            stop_unplug_unseen=bool(controller is not None and controller.stop_unplug_unseen),
            resting=bool(controller is not None and controller.resting),
            charging_to_vehicle_limit=bool(controller is not None and controller.charging_to_vehicle_limit),
            top_off_until=None if controller is None else controller.top_off_until,
            left_on=bool(controller is not None and controller.left_on),
            min_soc_percent=_min_soc_percent(hass, entry_id),
            car_ended_wait=None if controller is None else controller.car_ended_wait,
            car_ended_done=None if controller is None else controller.car_ended_done,
            car_start=None if controller is None else controller.car_start_status,
            start_not_taken=controller is not None and controller.start_not_taken_since is not None,
        ),
        execution=CapturedExecution(
            state=EXECUTION_NOT_APPLIED if executor is None else executor.execution_state(),
            error=None if executor is None else executor.last_error,
            applied_identity=None if snapshot is None else snapshot.applied_identity,
            pending_identity=None if snapshot is None else snapshot.pending_identity,
            pending_attempt=None if executor is None else executor.pending_attempt,
            paused=(
                None
                if settings is None
                else (settings.execution_paused if executor is None else executor.paused)
            ),
            start_pending=bool(executor is not None and executor.manual_start_pending),
        ),
        intervals=intervals,
        pause_choices=() if executor is None else executor.pause_choices(),
        site=site,
        charge_progress=NOT_OBSERVED if controller is None else controller.charge_progress,
        current_range=(
            current_range_dict(CURRENT_RANGE_DEFAULT_MAX_A, CURRENT_RANGE_SOURCE_DEFAULT)
            if controller is None
            else controller.current_range()
        ),
        soc=soc,
        soc_unreadable=soc_unreadable,
        vehicles=vehicles,
        target_vehicle_id=target_vehicle_id,
        charging_phases=charging_phases(hass, entry_id, vehicle_id=target_vehicle_id),
        target=capture_target(controller),
        phase_result=(
            UNKNOWN_PHASES
            if controller is None
            else async_detect_phases(hass, controller.charge_control)
        ),
        chargers=tuple((charger.entry_id, charger.title) for charger in charger_entries(hass)),
        strategy_options=tuple(strategy_options_for(hass, entry_id)),
        suggested=() if store is None else store.suggested(entry_id),
        summary=capture_summary(hass, entry, vehicles),
        duplicates=tuple(found.title for found in duplicates_of(hass, entry)),
        sessions_summary=sessions_block(hass, entry_id, now),
        connection=(CONNECTION_UNKNOWN, None) if controller is None else controller.connection(),
        starting_up=starting_up,
        charger_priority=capture_charger_priority(hass, entry),
        notify_available=notify_available,
        entity_names=_status_entity_names(hass, site),
        own_current_sensors=_own_current_sensors(hass, entry_id, site),
        identification=_identification(hass, entry_id),
        camera_identification=_camera_identification(hass, entry_id, settings),
        departure_calendar=departure_calendar_block(hass, entry_id, settings),
        sun=capture_sun(hass, entry_id, now, None if area_entry is None else area_entry.tz),
        guest=capture_guest(hass, entry_id, settings),
        guest_done=bool(controller is not None and is_guest(settings) and controller.guest_met),
        vehicle_choices=tuple((choice.id, choice.name) for choice in resolve_target_vehicle(hass, None)[1]),
        measured_power_kw=_measured_power_kw(controller),
        voltage_between_phases_v=voltage_between_phases_v(hass, entry_id),
        switched_phases=None if controller is None else controller.switched_phases,
        session=capture_session(hass, entry_id),
        plan_notice=_plan_notice(hass, entry_id),
        price_source=capture_price_source(hass, entry_id),
        grid_tariff=grid_tariff,
        setup=with_site_rows(
            capture_setup(
                hass,
                entry_id,
                settings=settings,
                has_vehicle=bool(vehicles),
                has_soc_source=soc is not None,
                has_site=site is not None,
                site_solar_capable=site is not None and site.solar_capable,
                has_solar_forecast=site is not None and bool(site.solar_forecast_selected),
                phase_switching=capture_phase_switching(hass, entry),
                demand_needs_grid_power=demand_needs_grid_power(grid_tariff),
                grid_sign=_grid_sign_rows(hass, entry_id),
            ),
            _site_setup(hass, entry_id),
        ),
        solar_forecast=(
            None
            if solar_inputs is None
            or solar_inputs.sun_wh is None
            or settings is None
            or strategy_of(settings) != STRATEGY_SOLAR
            else solar_forecast_window(
                solar_inputs.sun_wh,
                now=now,
                tz=None if area_entry is None else area_entry.tz,
                limits=charge_power_limits(hass, entry_id, settings, sun=True),
                house_w=solar_inputs.house_w,
                confidence=solar_inputs.confidence,
            )
        ),
    )


def _site_setup(hass: HomeAssistant, entry_id: str) -> tuple[SetupItem, ...]:
    """The "Get started" rows of the charger's site (`setup_checklist.capture_site_setup`); none without a site."""
    site = site_binding(hass, entry_id)
    return () if site is None else capture_site_setup(hass, site)


def _grid_sign_rows(hass: HomeAssistant, entry_id: str) -> tuple[Any, ...]:
    """The grid sign warnings of the charger's site (`setup_checklist.grid_sign_rows`)."""
    site = site_binding(hass, entry_id)
    return grid_sign_rows(None if site is None else site_controller_for(hass, site.entry_id))


#: The least sun worth telling, in kWh to the car.
SOLAR_FORECAST_MIN_KWH: Final = 0.1


def solar_forecast_window(
    forecast_wh: Mapping[datetime, float],
    *,
    now: datetime,
    tz: str | None,
    limits: tuple[float, float],
    house_w: Mapping[datetime, float] | None = None,
    confidence: float = CONFIDENCE_RAW,
) -> tuple[float, datetime, datetime] | None:
    """The sun the forecast promises the car for the rest of today, else for tomorrow: kWh and the hours it falls in.

    Reckoned as hybrid reckons it (`hybrid_plan.forecast_credit`, the same house, start power and trust: `house_w`
    and `confidence` are the site's, `hybrid_execution.hybrid_inputs`), so the solar strategy's figure and hybrid's
    agree. Days are the market's (`tz`), else Home Assistant's.
    """
    max_charge_kw, solar_start_w = limits
    if max_charge_kw <= 0:
        return None
    zone = time_zones.zone(tz) if tz else None
    zone = zone or dt_util.get_default_time_zone()
    local = now.astimezone(zone)
    midnight = datetime.combine(local.date() + timedelta(days=1), datetime.min.time(), tzinfo=zone)
    after = datetime.combine(local.date() + timedelta(days=2), datetime.min.time(), tzinfo=zone)
    config = HybridConfig(solar_start_w=solar_start_w, confidence=confidence)
    for start, end in ((now, midnight), (midnight, after)):
        credit = forecast_credit(
            forecast_wh, now=start, departure=end, config=config, max_charge_kw=max_charge_kw, house_w=house_w
        )
        kwh = credit.kwh * config.confidence
        if kwh >= SOLAR_FORECAST_MIN_KWH and credit.first_creditable_start and credit.last_creditable_end:
            return kwh, credit.first_creditable_start, credit.last_creditable_end
    return None


async def async_solar_inputs(hass: HomeAssistant, entry: ConfigEntry) -> HybridInputs | None:
    """The site's hourly forecast for a charger on the solar strategy, as a plan counts on it (the sun corrected once
    learnt, the house's learnt load, the trust: `hybrid_execution.hybrid_inputs`), or `None` (another strategy, no
    source)."""
    store = domain_data(hass).auto_store
    settings = None if store is None else store.settings(entry.entry_id)
    if settings is None or strategy_of(settings) != STRATEGY_SOLAR:
        return None
    site = site_binding(hass, entry.entry_id)
    entries = list((None if site is None else site.data.get(CONF_SOLAR_FORECAST_ENTRIES)) or [])
    if not entries:
        return None
    controller = None if site is None else site_controller_for(hass, site.entry_id)
    read = await async_read_forecast_wh(hass, entries, site=controller)
    return hybrid_inputs(controller, read.wh_hours, dt_util.utcnow(), own=own_forecast_read(read))


def _plan_notice(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    data = charger_data(hass, entry_id)
    notifier = None if data is None else data.notifier
    return None if notifier is None else notifier.plan_notice


def _identification(hass: HomeAssistant, entry_id: str) -> dict[str, Any] | None:
    data = charger_data(hass, entry_id)
    identifier = None if data is None else data.identifier
    return None if identifier is None else identifier.dashboard()


def capture_guest(hass: HomeAssistant, entry_id: str, settings: AutoSettings | None) -> dict[str, Any]:
    """The dashboard's `guest` block (`vehicles/guest.py`): `active` (this charger plans for a guest car now),
    `amount_kwh` (the guest amount the next guest plan starts from, the Guest tab's) and `first` ("Guest car" goes
    first in the open question: every car is ruled out, or the camera saw none of them)."""
    data = charger_data(hass, entry_id)
    identifier = None if data is None else data.identifier
    return {
        "active": is_guest(settings),
        "amount_kwh": guest_amount_kwh(hass),
        "first": bool(identifier is not None and identifier.guest_first),
    }


def _camera_identification(hass: HomeAssistant, entry_id: str, settings: AutoSettings | None) -> dict[str, Any] | None:
    data = charger_data(hass, entry_id)
    camera = None if data is None else data.camera
    if camera is None or settings is None:
        return None
    _, choices = resolve_target_vehicle(hass, settings.target.vehicle_id, settings.vehicle_ids)
    return camera.block([choice.id for choice in choices])


#: The departure calendar block's keys, every one always present.
DEPARTURE_CALENDAR_KEYS: Final = (
    "calendars", "entity_id", "state", "departure", "summary", "all_day", "target_percent", "target_kwh", "target_used",
)


def departure_calendar_block(hass: HomeAssistant, entry_id: str, settings: AutoSettings | None) -> dict[str, Any] | None:
    """The dashboard's `departure_calendar`: the calendars Home Assistant has (`{entity_id, name}`, by name) and what
    the last calculation made of the chosen one (`AutoController.calendar_status`): `state` is `used` (its departure
    is the plan's: `departure`, the event's `summary`, `all_day`, the target its text gives and `target_used`,
    `percent`, `kwh` or `null`), `daily` (no event moves the daily departure), `date` (a chosen date wins),
    `unavailable` (it cannot be read: the daily departure is used), `no_event` (the calendar alone decides and has no
    event ahead: no departure), `off` (no departure, or a guest car) or `null`
    (not calculated yet, or none chosen). `None` when there is no calendar and none is chosen."""
    calendars = sorted(
        ({"entity_id": state.entity_id, "name": state.name} for state in hass.states.async_all("calendar")),
        key=lambda item: (item["name"].casefold(), item["entity_id"]),
    )
    chosen = None if settings is None else settings.departure_calendar
    if not calendars and chosen is None:
        return None
    preview = preview_for(hass, entry_id)
    status = None if preview is None or chosen is None else preview.calendar_status()
    if status is not None and status.get("entity_id") != chosen:
        status = None
    block: dict[str, Any] = dict.fromkeys(DEPARTURE_CALENDAR_KEYS)
    block.update(calendars=calendars, entity_id=chosen, all_day=False)
    if status is not None:
        block.update({key: status[key] for key in DEPARTURE_CALENDAR_KEYS if key in status and key != "entity_id"})
    return block


def _measured_power_kw(controller: ChargingController | None) -> float | None:
    watts = None if controller is None else finite_number(controller.measured_power_w())
    return None if watts is None else watts / 1000.0


def _status_entity_names(hass: HomeAssistant, site: CapturedSite | None) -> tuple[tuple[str, str], ...]:
    """The friendly names of the entities the status lines name: solar's basis and charger current, and
    the meter's unavailable sensors."""
    if site is None:
        return ()
    solar = site.solar_state or {}
    ids = [solar.get("basis_entity"), solar.get("charger_current_entity")]
    if site.measurement_problem is not None:
        ids.extend(site.measurement_problem.unavailable_entities)
    names: dict[str, str] = {}
    for entity_id in ids:
        name = _entity_name(hass, entity_id)
        if name:
            names[entity_id] = name
    return tuple(names.items())


def _own_current_sensors(hass: HomeAssistant, entry_id: str, site: CapturedSite | None) -> tuple[str, str] | None:
    """The charger's own current sensors, named, while solar says its current is not set."""
    if site is None or (site.solar_state or {}).get("charger_current") != "not_set":
        return None
    sensors = charger_own_current_sensors(hass, entry_id)
    return None if sensors is None else (sensors.integration, sensors.sensors_text)


def capture_charger_priority(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """The charger's own priority on its site ("first", "normal" or "last"), `None` when it belongs to
    no site (only a site has an order to take a place in). Derived from the site's priority list once one is
    stored (`priority_store.charger_priority_value`): an older app reads it."""
    site = site_binding(hass, entry.entry_id)
    if site is None:
        return None
    return charger_priority_value(hass, site, entry.entry_id)


def serialize_charger_priority(priority: str | None, *, can_act: bool) -> dict[str, Any] | None:
    """The additive `charger_priority` block: `null` for a charger on no site, else its `value`, the
    `choices` and whether this caller may write it (`update_charger_priority` over the webhook,
    `spotnav/update_entity_config` over the socket).
    """
    if priority is None:
        return None
    return {"value": priority, "choices": list(CHARGER_PRIORITIES), "writable": bool(can_act)}


def serialize_capabilities(charger: CapturedCharger) -> dict[str, bool]:
    known = charger.capability_map()
    return {key: bool(known.get(key, False)) for key in CAPABILITY_KEYS}


def serialize_charger(charger: CapturedCharger) -> dict[str, Any]:
    return {
        "charger_id": charger.charger_id,
        "charger_name": charger.charger_name,
        "available": charger.available,
        "capabilities": serialize_capabilities(charger),
    }


def serialize_charger_list(chargers: Sequence[CapturedCharger]) -> dict[str, Any]:
    """`spotnav/list_chargers`, as a value: a version and an ordered list."""
    return {
        "api_version": DASHBOARD_API_VERSION,
        "chargers": [serialize_charger(charger) for charger in chargers],
    }


def _fiscal_component(
    component: FiscalOverride, suggestion: float | None, unit: str | None, included: bool = False
) -> dict[str, Any]:
    if included:
        # The published price already holds it (contract v2's `included`): locked, nothing added,
        # whatever is stored. `explicit_value` still says what is stored, for the record.
        return {
            "policy": "included",
            "explicit_value": finite_number(component.value),
            "suggested_value": None,
            "effective_value": None,
            "value_source": "included",
            "unit": unit,
        }
    policy, effective, source = fiscal_view(component, suggestion)
    return {
        "policy": policy,
        "explicit_value": finite_number(component.value),
        "suggested_value": finite_number(suggestion),
        "effective_value": finite_number(effective),
        "value_source": source,
        "unit": unit,
    }


def serialize_fiscal(settings: AutoSettings, area_entry: Any | None) -> dict[str, Any] | None:
    """The three fiscal components for the selected market, or `None` without a market.

    The three states are preserved as stored: an explicit value is never invented, a literal zero is
    a value, and a market with no suggestion is its own state, not a zero. A component the area's
    published price already includes has the fourth policy, `included`.
    """
    if area_entry is None:
        return None
    overrides = settings.override_for(area_entry.id)
    minor = _text(area_entry.minor_unit)
    money_unit = None if minor is None else f"{minor}/kWh"
    included = included_components(area_entry)
    return {
        "vat": _fiscal_component(overrides.vat, area_entry.vat_percent, "%", "vat" in included),
        "tax": _fiscal_component(overrides.tax, area_entry.suggested_tax, money_unit, "tax" in included),
        "transfer": _fiscal_component(
            overrides.transfer, area_entry.suggested_grid_fee, money_unit, "transfer" in included
        ),
    }


def serialize_settings(capture: CapturedDashboard) -> dict[str, Any] | None:
    """The canonical settings record (`settings_contract.encode_settings`), or `None` when the
    installation has no record for the charger.

    No defaults are fabricated; what the market suggests and what is in effect is the `fiscal` block.
    """
    settings = capture.settings
    if settings is None:
        return None
    if capture.wire_revision is not None:
        settings = replace(settings, revision=capture.wire_revision)
    return encode_settings(
        settings, _effective_phases(capture), included_components(capture.area_entry), capture.notify_available
    )


def _effective_phases(capture: CapturedDashboard) -> int | None:
    return None if capture.charging_phases is None else capture.charging_phases.phases


def serialize_charging_phases(phases: ChargingPhases | None) -> dict[str, Any] | None:
    """The `charging_phases` block: `phases` (1 or 3) is the smaller of `charger` (the wiring, from the site
    or the charger's own answer) and `vehicle` (the planned vehicle's onboard charger, `null` with no
    vehicle); `limited_by` is `vehicle` when the car, not the wiring, sets it, else `null`.
    """
    if phases is None:
        return None
    return {
        "phases": phases.phases,
        "charger": phases.wiring,
        "vehicle": phases.vehicle,
        "limited_by": "vehicle" if phases.limited_by_vehicle else None,
    }


def serialize_planning(capture: CapturedDashboard) -> dict[str, Any] | None:
    """What the calculation produced and what the charger is doing about it."""
    snapshot = capture.snapshot
    if snapshot is None:
        return None
    return {
        "state": snapshot.state,
        "reason": snapshot.reason,
        "settings_revision": snapshot.settings_revision,
        "generation": snapshot.generation,
        "calculated_at": aware_iso(snapshot.calculated_at),
        "historical": not snapshot.in_process,
        "missing": list(snapshot.missing),
        "price_state": _text(snapshot.price_state),
        "price_identity": _text(snapshot.price_identity),
        "today": _text(snapshot.today),
        "tomorrow": _text(snapshot.tomorrow),
        "execution_state": capture.execution.state,
        "execution_reason": _text(capture.execution.error),
        "applied": snapshot.applied,
        "applied_identity": _text(capture.execution.applied_identity),
        "pending_identity": _text(capture.execution.pending_identity),
        "pending_attempt": capture.execution.pending_attempt,
        "execution_paused": capture.execution.paused,
        # `waiting`, `buy_now` or `guarantee` while the plan needs prices not yet published
        # (`price_wait.decide`), else null.
        "price_wait": snapshot.price_wait,
        "publication_at": aware_iso(snapshot.publication_at),
        "must_buy_now_kwh": finite_number(snapshot.must_buy_kwh),
    }


def serialize_market(capture: CapturedDashboard) -> dict[str, Any] | None:
    """The held catalogue's state and the selected area's own facts, or `None` without one.

    Everything about the area is `None` when none is selected or it is not in the held catalogue;
    nothing is inferred from the area id.
    """
    catalogue = capture.catalogue
    if catalogue is None:
        return None
    entry = capture.area_entry
    return {
        "catalogue_state": catalogue.state,
        "catalogue_fetched_at": aware_iso(catalogue.fetched_at),
        "catalogue_attempt_error": _text(catalogue.attempt_error),
        "area_id": None if entry is None else entry.id,
        "area_name": None if entry is None else _text(entry.name),
        "countries": None if entry is None else list(entry.countries),
        "timezone": None if entry is None else _text(entry.tz),
        "currency": None if entry is None else _text(entry.currency),
        "major_unit": None if entry is None else _text(entry.major_unit),
        "minor_unit": None if entry is None else _text(entry.minor_unit),
        "suggested_vat_percent": None if entry is None else finite_number(entry.vat_percent),
        "suggested_tax": None if entry is None else finite_number(entry.suggested_tax),
        "suggested_grid_fee": None if entry is None else finite_number(entry.suggested_grid_fee),
        # Contract v2, additive: the market calendar behind the display zone, what the price already
        # includes, and where the prices come from: the area's provider, `null` with no source.
        "market_timezone": None if entry is None else _text(entry.market_tz),
        "included": None if entry is None else list(entry.included),
        "source": _market_source(entry, capture.source_status),
    }


def _market_source(entry: Any, status: SourceStatus | None) -> dict[str, str] | None:
    if entry is None:
        return None
    if status is None:
        return None if entry.source is None else {"name": entry.source.name, "url": entry.source.url}
    return source_attribution(entry, status)


def _utc(moment: Any) -> datetime | None:
    """An aware instant in UTC, or `None` when there is nothing honest to compare."""
    if not isinstance(moment, datetime) or moment.tzinfo is None:
        return None
    return moment.astimezone(dt_util.UTC)


def _spans(periods: Iterable[Any]) -> tuple[tuple[datetime, datetime], ...]:
    """Aware instants for a sequence of periods, in either shape the backend uses."""
    spans: list[tuple[datetime, datetime]] = []
    for period in periods:
        if hasattr(period, "start"):
            start, end = _utc(period.start), _utc(period.end)
        else:
            start, end = _utc(period[0]), _utc(period[1])
        if start is not None and end is not None:
            spans.append((start, end))
    return tuple(spans)


def _overlaps(
    start: datetime | None, end: datetime | None, spans: tuple[tuple[datetime, datetime], ...]
) -> bool:
    """Whether any of these periods overlaps this half-open interval."""
    if start is None or end is None:
        return False
    return any(start < span_end and span_start < end for span_start, span_end in spans)


def _proposal_spans(capture: CapturedDashboard) -> tuple[tuple[datetime, datetime], ...]:
    """The periods of a *real* proposal: a refusal has none, and shades nothing."""
    proposal = None if capture.snapshot is None else capture.snapshot.proposal
    if proposal is None or proposal.reason is not None or not proposal.periods:
        return ()
    return _spans(proposal.periods)


def _installed_shown(
    capture: CapturedDashboard, windows: list[tuple[datetime, datetime]]
) -> list[tuple[datetime, datetime]]:
    """The installed windows as a person is shown them: when they are the proposal's, which stops at its need, the
    last one ends where the need is expected to be met (`PlanResult.shown_periods`). The windows themselves, and
    which one is active, stay whole: the count ends the charge."""
    snapshot = capture.snapshot
    proposal = None if snapshot is None else snapshot.proposal
    met = None if proposal is None or snapshot.applied is not True else _utc(proposal.need_met_at)
    if met is None or not windows or not proposal.periods:
        return list(windows)
    start, end = windows[-1]
    first, last, planned_end = _utc(start), _utc(end), _utc(proposal.periods[-1][1])
    if first is None or last is None or last != planned_end or not first < met < last:
        return list(windows)
    return [*windows[:-1], (start, met)]


def _installed_spans(capture: CapturedDashboard) -> tuple[tuple[datetime, datetime], ...]:
    return () if capture.plan is None else _spans(capture.plan.windows)


def _row(
    *,
    start: datetime | None,
    end: datetime | None,
    day: Any,
    raw_price: float | None,
    effective_price: float | None,
    proposal_spans: tuple[tuple[datetime, datetime], ...],
    installed_spans: tuple[tuple[datetime, datetime], ...],
) -> dict[str, Any]:
    """One chart row with exactly these keys. `raw_price` is the relay's published figure; zero is a price."""
    start_utc, end_utc = _utc(start), _utc(end)
    duration = None if start_utc is None or end_utc is None else int((end_utc - start_utc).total_seconds() // 60)
    return {
        "start": aware_iso(start),
        "end": aware_iso(end),
        "day": _day(day),
        "duration_minutes": duration,
        "raw_price": finite_number(raw_price),
        "effective_price": finite_number(effective_price),
        "proposal_planned": _overlaps(start_utc, end_utc, proposal_spans),
        "installed_planned": _overlaps(start_utc, end_utc, installed_spans),
    }


def _horizon_row(
    row: Any,
    *,
    proposal_spans: tuple[tuple[datetime, datetime], ...],
    installed_spans: tuple[tuple[datetime, datetime], ...],
) -> dict[str, Any]:
    """One row from the proposal's own captured horizon (a `planner.HorizonInterval`)."""
    return _row(
        start=row.start,
        end=row.end,
        day=row.day,
        raw_price=row.published_major_per_kwh * 100,
        effective_price=row.effective_minor_per_kwh,
        proposal_spans=proposal_spans,
        installed_spans=installed_spans,
    )


def _published_row(
    row: ChartInterval,
    *,
    proposal_spans: tuple[tuple[datetime, datetime], ...],
    installed_spans: tuple[tuple[datetime, datetime], ...],
) -> dict[str, Any]:
    """One row from a held published interval, with no proposal fact to overlay."""
    return _row(
        start=row.start,
        end=row.end,
        day=row.day,
        raw_price=row.raw_minor_per_kwh,
        effective_price=row.effective_minor_per_kwh,
        proposal_spans=proposal_spans,
        installed_spans=installed_spans,
    )


def _quarters_of(row: ChartInterval) -> list[ChartInterval]:
    """One published interval as consecutive quarter-hours at its own price, by elapsed instant."""
    zone = row.start.tzinfo
    quarters: list[ChartInterval] = []
    utc_start = row.utc_start
    while utc_start < row.utc_end:
        utc_end = min(utc_start + timedelta(minutes=15), row.utc_end)
        quarters.append(
            replace(
                row,
                start=utc_start.astimezone(zone),
                end=utc_end.astimezone(zone),
                utc_start=utc_start,
                utc_end=utc_end,
            )
        )
        utc_start = utc_end
    return quarters


def serialize_intervals(capture: CapturedDashboard) -> list[dict[str, Any]]:
    """The rows a card draws: every held published interval of the days the chart shows.

    The repository's held documents are the base, so a proposal never truncates the chart. The
    proposal's captured horizon (`proposal.horizon`) is overlaid by instant, using its per-slot facts,
    and never removes a held row. `proposal_planned` and `installed_planned` say whether an interval
    belongs to the proposal or to the schedule the charger is running.

    Rows are keyed and ordered by UTC instant, never local wall time: a spring-forward night has no
    row for the skipped hour and an autumn night keeps both repeats distinct with their own offsets.
    """
    proposal = None if capture.snapshot is None else capture.snapshot.proposal
    if proposal is not None and (proposal.reason is not None or not proposal.periods):
        proposal = None
    proposal_spans = _proposal_spans(capture)
    installed_spans = _installed_spans(capture)

    horizon_by_instant: dict[datetime, Any] = {}
    if proposal is not None:
        for row in proposal.horizon:
            horizon_by_instant.setdefault(row.utc_start, row)

    merged: dict[datetime, dict[str, Any]] = {}
    for published in capture.intervals or ():
        horizon_row = horizon_by_instant.get(published.utc_start)
        if horizon_row is not None:
            merged[published.utc_start] = _horizon_row(
                horizon_row, proposal_spans=proposal_spans, installed_spans=installed_spans
            )
            continue
        if any(published.utc_start < instant < published.utc_end for instant in horizon_by_instant):
            # A coarser published interval only partly covered by the proposal's grid is drawn as
            # quarters, each keeping the published price where the proposal says nothing.
            for quarter in _quarters_of(published):
                if quarter.utc_start not in horizon_by_instant:
                    merged[quarter.utc_start] = _published_row(
                        quarter, proposal_spans=proposal_spans, installed_spans=installed_spans
                    )
            continue
        merged[published.utc_start] = _published_row(
            published, proposal_spans=proposal_spans, installed_spans=installed_spans
        )
    for instant, horizon_row in horizon_by_instant.items():
        if instant in merged:
            continue
        merged[instant] = _horizon_row(
            horizon_row, proposal_spans=proposal_spans, installed_spans=installed_spans
        )
    return [merged[instant] for instant in sorted(merged)]


def serialize_prices(capture: CapturedDashboard) -> dict[str, Any]:
    """The area's held price data and the chart rows built from it. Always an object.

    Without a market every leaf is `null` and `intervals` is empty, so the section never vanishes.
    """
    area = capture.area
    days = capture.days
    held = list(days) + [None, None]
    today, tomorrow = held[0], held[1]
    snapshot = capture.snapshot
    rows = serialize_intervals(capture)
    resolutions = _held_resolutions(capture)
    return {
        "area_id": None if area is None else area.area_id,
        "state": None if area is None else area.state,
        "reason": None if area is None else area.reason,
        "today": _day(None if today is None else today.day),
        "tomorrow": _day(None if tomorrow is None else tomorrow.day),
        "today_state": None if today is None else today.state,
        "tomorrow_state": None if tomorrow is None else tomorrow.state,
        "today_source": None if today is None else _text(today.source),
        "tomorrow_source": None if tomorrow is None else _text(tomorrow.source),
        "today_fetched_at": aware_iso(None if today is None else today.fetched_at),
        "tomorrow_fetched_at": aware_iso(None if tomorrow is None else tomorrow.fetched_at),
        "today_attempt_at": aware_iso(None if today is None else today.attempt_at),
        "tomorrow_attempt_at": aware_iso(None if tomorrow is None else tomorrow.attempt_at),
        "today_attempt_error": None if today is None else _text(today.attempt_error),
        "tomorrow_attempt_error": None if tomorrow is None else _text(tomorrow.attempt_error),
        # No index since 2.0 (prices are asked for on a schedule); the keys stay, always `null`, for readers that
        # require them.
        "index_state": None,
        "index_revision": None,
        "waiting_for_tomorrow": None if area is None else area.waiting_for_tomorrow,
        "resolution_minutes": _resolution_of(capture),
        "resolutions_minutes": resolutions,
        "priced_slots": None if snapshot is None else snapshot.priced_slots,
        "unpriced_slots": None if snapshot is None else snapshot.unpriced_slots,
        "unpriced": None if snapshot is None else snapshot.unpriced,
        "interval_count": len(rows),
        "intervals": rows,
        # Additive: where the area's prices come from and what the person can do when it has no source of its
        # own (`pricing/providers/notices.py`); `null` without an area. An app reads it only with
        # `reads: ["price_provider"]` (`api/webhook.py`).
        "provider": None if capture.source_status is None else capture.source_status.as_dict(),
    }


def _held_resolutions(capture: CapturedDashboard) -> list[int]:
    """The sorted set of resolutions the held documents were published in (15 or 60 minutes; two held
    days can disagree, so every row also carries its own duration).
    """
    return sorted(
        {
            day.document.resolution_minutes
            for day in capture.days
            if day.document is not None
        }
    )


def _resolution_of(capture: CapturedDashboard) -> int | None:
    """The one resolution both held days share, or `None` when they differ or none is held."""
    found = _held_resolutions(capture)
    return found[0] if len(found) == 1 else None


def serialize_plan(capture: CapturedDashboard) -> dict[str, Any]:
    """The proposal and the installed schedule, each from its own source, and how they relate.

    Always an object; `proposal` and `installed` are nullable leaves. They are separate because a
    newer proposal can wait beside an older installed plan, and borrowing one's cost or energy for the
    other would misdescribe the charger. `proposal` is only the preview's result (with its settings
    revision, and no amps or phases once the stored settings moved on); `installed` is only the
    controller's plan. `relation.applied` is `AutoExecutor.materially_applied`: `True` when the
    proposal's charger behaviour is already in force even under a different identity, `False` when
    materially different, `null` when there is no Auto snapshot. `applied_identity` names the Auto plan
    installed; `pending_identity` names `proposal.identity` only when that proposal is queued for a
    window boundary. Readers must not re-derive equivalence from identities, cost or text.
    `active_period_index` belongs to `installed` alone.
    """
    return {
        "proposal": _proposal_section(capture),
        "installed": _installed_section(capture),
        "relation": {
            "applied": None if capture.snapshot is None else capture.snapshot.applied,
            "applied_identity": _text(capture.execution.applied_identity),
            "pending_identity": _text(capture.execution.pending_identity),
        },
        # A manual need's count (`AutoSnapshot.remaining_kwh`): what remains and what was delivered
        # toward it, null where nothing tracks it (a target, or nothing delivered is known).
        **_need_progress(capture.snapshot),
    }


def _need_progress(snapshot: AutoSnapshot | None) -> dict[str, float | None]:
    """`delivered_kwh` and `remaining_kwh` of a manual need, rounded to 0.01 kWh; null when unknown.

    The whole request planned for want of any count (`requested`) says nothing delivered is known, so
    it stays null rather than show a guess as progress.
    """
    if snapshot is None or snapshot.energy_basis in (None, "requested"):
        return {"delivered_kwh": None, "remaining_kwh": None}
    remaining = finite_number(snapshot.remaining_kwh)
    delivered = finite_number(snapshot.delivered_kwh)
    return {
        "delivered_kwh": None if delivered is None else round(delivered, 2),
        "remaining_kwh": None if remaining is None else round(remaining, 2),
    }


def _proposal_section(capture: CapturedDashboard) -> dict[str, Any] | None:
    """The preview's proposal, or `None`. A refusal is not a proposal: it lives in
    `planning.state`/`planning.reason`, so a card cannot draw an empty plan as a plan.
    """
    snapshot = capture.snapshot
    proposal = None if snapshot is None else snapshot.proposal
    if proposal is None or proposal.reason is not None or not proposal.periods:
        return None
    currency = None if capture.area_entry is None else _text(capture.area_entry.currency)
    cost = finite_number(proposal.estimated_cost)
    # Amps and phases are the settings the proposal was calculated with; absent once the stored
    # record has moved on.
    current = snapshot.settings_revision
    settings = capture.settings
    same_generation = settings is not None and settings.revision == current
    return {
        "identity": None if snapshot is None else _text(snapshot.proposal_identity),
        "settings_revision": current,
        # A plan that stops at its need ends its last period where the need is expected to be met.
        "periods": [{"start": aware_iso(start), "end": aware_iso(end)} for start, end in proposal.shown_periods],
        "amps": _count(settings.amps) if same_generation else None,
        "phases": _count(_effective_phases(capture)) if same_generation else None,
        "power_kw": finite_number(proposal.power_kw),
        "requested_kwh": finite_number(proposal.requested_kwh),
        "planned_kwh": finite_number(proposal.delivered_kwh),
        "cost": None if cost is None or currency is None else {"value": cost, "currency": currency},
        "distance_mil": finite_number(proposal.distance_mil),
        "unpriced": proposal.unpriced,
        "unpriced_slots": proposal.unpriced_slots,
        "priced_slots": proposal.priced_slots,
    }


def _installed_section(capture: CapturedDashboard) -> dict[str, Any] | None:
    """The schedule the charger is running, or `None` when it is running none."""
    plan = capture.plan
    if plan is None:
        return None
    now = _utc(capture.generated_at)
    active = None
    for index, (start, end) in enumerate(plan.windows):
        start, end = _utc(start), _utc(end)
        if start is not None and end is not None and now is not None and start <= now < end:
            active = index
            break
    return {
        "identity": _text(plan.auto_identity),
        "periods": [
            {"start": aware_iso(start), "end": aware_iso(end)} for start, end in _installed_shown(capture, plan.windows)
        ],
        "amps": _count(plan.amps),
        "phases": _count(plan.phases),
        "power_kw": finite_number(plan.power_kw),
        "active_period_index": active,
    }


def serialize_live(capture: CapturedDashboard) -> dict[str, Any]:
    """The charger's own live facts. Unavailable readings are `null`, never zero; the current setpoint
    is reported under its own name, not as a measurement.
    """
    live = capture.live
    return {
        "charging": live.charging,
        "schedule_active": live.schedule_active,
        # Whole amps, or a DC charger's floor, which need not be a whole ampere (2.17 A at 400 V).
        "requested_current_a": finite_number(live.requested_current_a),
        "setpoint_current_a": finite_number(live.setpoint_current_a),
        "measured_current_a": finite_number(live.measured_current_a),
    }

def capture_phase_switching(hass: HomeAssistant, entry: ConfigEntry) -> bool | None:
    """Whether phase switching for solar is on for this charger, `None` while it is not offered
    (`api/entity_fields.py:phase_switching_offered`)."""
    if not phase_switching_offered(hass, entry):
        return None
    return entry.data.get(CONF_PHASE_SWITCHING) is True


def serialize_phase_switching(phase_switching: bool | None, *, can_act: bool) -> dict[str, Any] | None:
    """The webhook's additive `phase_switching` block: `null` while not offered, else its `value` and whether
    this caller may write it (`update_phase_switching` over the webhook; the card writes it through
    `spotnav/update_entity_config`)."""
    if phase_switching is None:
        return None
    return {"value": phase_switching, "writable": bool(can_act)}


def serialize_dashboard(
    capture: CapturedDashboard,
    *,
    can_act: bool,
    active_control_writable: bool | None = None,
    can_control: bool | None = None,
) -> dict[str, Any]:
    """One dashboard response, exactly these sections, in this order.

    `can_act` is the caller's administrative authority (the site and the charger priority);
    `can_control` whether it may use `spotnav/manual_action` (`control.can_act`), defaulting to
    `can_act`; `active_control_writable` says whether this carrier may also switch load
    balancing (the webhook never may).
    """
    return {
        "api_version": DASHBOARD_API_VERSION,
        "generated_at": aware_iso(capture.generated_at),
        "charger": serialize_charger(capture.charger),
        "settings": serialize_settings(capture),
        "fiscal": None
        if capture.settings is None
        else serialize_fiscal(capture.settings, capture.area_entry),
        "planning": serialize_planning(capture),
        "market": serialize_market(capture),
        "prices": serialize_prices(capture),
        "plan": serialize_plan(capture),
        "live": serialize_live(capture),
        "progress": serialize_progress(capture),
        "strategy": serialize_strategy(capture),
        "strategy_options": list(capture.strategy_options),
        "strategy_state": serialize_strategy_state(capture),
        "control": serialize_control(capture, can_act=can_act if can_control is None else can_control),
        "charge_progress": capture.charge_progress.as_dict(),
        "site": serialize_site(
            capture.site, can_act=can_act, active_control_writable=active_control_writable
        ),
        "current_range": dict(capture.current_range),
        "soc": serialize_soc(capture.soc),
        "vehicles": [serialize_vehicle(vehicle) for vehicle in capture.vehicles],
        "target_vehicle_id": _text(capture.target_vehicle_id),
        "charging_phases": serialize_charging_phases(capture.charging_phases),
        **capture.phase_result.as_fields(),
        "chargers": [{"id": entry_id, "name": name} for entry_id, name in capture.chargers],
        "status": serialize_status(capture),
        "summary": serialize_summary(capture.summary),
        "sessions_summary": capture.sessions_summary,
        "connection": serialize_connection(capture.connection, shown=shown_connection(capture)),
        "starting_up": serialize_starting_up(capture.starting_up),
        "charger_priority": serialize_charger_priority(capture.charger_priority, can_act=can_act),
        "identification": capture.identification,
        "vehicle_choices": [{"id": vehicle_id, "name": name} for vehicle_id, name in capture.vehicle_choices],
        # Additive: the plans the notifier told, so the paired app tells a new plan by the same decision.
        "plan_notice": capture.plan_notice,
        # Additive, and only where a camera is offered or chosen: an older client never meets it.
        **(
            {}
            if capture.camera_identification is None
            else {"camera_identification": capture.camera_identification}
        ),
        # Additive, and only where the charger uses an electricity price entry (`api/price_source.py`).
        **(
            {}
            if capture.price_source is None
            else {"price_source": serialize_price_source(capture.price_source, can_act=can_act)}
        ),
        # Additive, beside `price_source`: the price entry's grid tariff (`api/grid_tariff.py`). An app reads it
        # only with `reads: ["grid_tariff"]` (`api/webhook.py`).
        **(
            {}
            if capture.grid_tariff is None
            else {"grid_tariff": serialize_grid_tariff(capture.grid_tariff, can_act=can_act)}
        ),
        # Additive: what is still left to set up (`setup_checklist.py`); the card shows it to an administrator.
        # An app reads it only with `reads: ["setup"]` (`api/webhook.py`).
        "setup": serialize_setup(capture.setup),
        # Additive: the guest car (`capture_guest`). An app reads it only with `reads: ["guest"]` (`api/webhook.py`).
        "guest": capture.guest,
        # Additive, and only where there is a calendar to choose or one chosen. An app reads it only with
        # `reads: ["departure_calendar"]` (`api/webhook.py`).
        **({} if capture.departure_calendar is None else {"departure_calendar": capture.departure_calendar}),
        # Additive, and only where the site can run Sol/Hybrid (or has a solar forecast): the sun the price chart draws (`api/sun.py`). An app
        # reads it only with `reads: ["sun"]` (`api/webhook.py`).
        **({} if capture.sun is None else {"sun": capture.sun}),
        # Additive, and only while the planned charge does not fit under the ceiling by its departure (or the peak was
        # accepted for it): the person's choices (`site/does_not_fit.py`). An app reads it only with
        # `reads: ["does_not_fit"]` (`api/webhook.py`).
        **(
            {}
            if capture.site is None or capture.site.does_not_fit is None
            else {"does_not_fit": capture.site.does_not_fit}
        ),
    }


def progress_facts(capture: CapturedDashboard) -> ProgressFacts:
    """The captured moment as the facts `charge_bar.charge_bar` decides the bar from."""
    settings = capture.settings
    soc = capture.soc
    pause = None if settings is None else settings.pause
    paused = capture.execution.paused is True
    proposal = _proposal_section(capture)
    installed = _installed_section(capture)
    need = _need_progress(capture.snapshot)
    session = capture.session
    target = None if soc is None else soc.target_percent
    if target is None and settings is not None:
        target = settings.target.target_percent
    requested = None if proposal is None else proposal["requested_kwh"]
    if requested is None and settings is not None:
        requested = finite_number(settings.requested_kwh)
    return ProgressFacts(
        now=capture.generated_at,
        charging=capture.live.charging,
        starting_up=capture.starting_up.active,
        connection=serialize_connection(capture.connection)["state"],
        vehicle_not_requesting=capture.charge_progress.state == STATE_VEHICLE_NOT_REQUESTING_CURRENT,
        strategy=None if settings is None else strategy_of(settings),
        paused=paused,
        person_started=paused and pause is not None and pause.manual and pause.action == "start",
        installed_periods=_installed_spans(capture),
        driver=None if settings is None else settings.driver,
        fill_to_limit=bool(settings is not None and settings.fill_to_limit),
        soc_percent=None if soc is None else finite_number(soc.value),
        target_percent=finite_number(target),
        vehicle_max_percent=None if soc is None else finite_number(soc.vehicle_max_percent),
        need_kwh=None if soc is None else finite_number(soc.need_kwh),
        room_kwh=None if soc is None else finite_number(soc.room_kwh),
        capacity_kwh=None if soc is None else finite_number(soc.capacity_kwh),
        efficiency=CHARGE_EFFICIENCY if soc is None else soc.efficiency,
        plan_delivered_kwh=need["delivered_kwh"],
        plan_remaining_kwh=need["remaining_kwh"],
        requested_kwh=requested,
        measured_power_kw=capture.measured_power_kw,
        measured_current_a=finite_number(capture.live.measured_current_a),
        phases=_effective_phases(capture),
        switched_one_phase=capture.switched_phases == 1,
        voltage_between_phases_v=capture.voltage_between_phases_v,
        assigned_current_a=finite_number(capture.live.requested_current_a),
        installed_power_kw=None if installed is None else installed["power_kw"],
        installed_amps=None if installed is None else finite_number(installed["amps"]),
        installed_phases=None if installed is None else installed["phases"],
        proposal_power_kw=None if proposal is None else proposal["power_kw"],
        settings_amps=None if settings is None else finite_number(settings.amps),
        session_started_at=None if session is None else session.started_at,
        session_start_soc_percent=None if session is None else session.start_soc_percent,
        session_delivered_kwh=None if session is None else session.delivered_kwh,
    )


def serialize_progress(capture: CapturedDashboard) -> dict[str, Any] | None:
    """The additive `progress` block (`charge_bar.py`): how far the running charge has come and when it
    ends, decided once for the card and the app; `null` while no charge runs.
    """
    return charge_bar(progress_facts(capture))


def serialize_starting_up(state: StartupState) -> dict[str, Any]:
    """The additive `starting_up` block: `active`, `until` (the cap, `null` when not active) and
    `waiting_for`, a list of `forecast` and `charger`. While active the card says "Starting up…" and
    offers no Start or Stop; `live.charging` stays a boolean.
    """
    return {
        "active": state.active,
        "until": aware_iso(state.until),
        "waiting_for": list(state.waiting_for),
    }


#: The `connection` block's `shown` value for a charger that says its session is finished while the car is not done
#: and SpotNav holds the charge for the plan (or a pause): the card says "Waiting", not "Finished".
#: Not done and not held, the card says "Connected": finished is shown only with proof.
CONNECTION_SHOWN_WAITING: Final = "waiting"


def serialize_connection(connection: tuple[str, str | None], *, shown: str | None = None) -> dict[str, Any]:
    """The `connection` block: `state` (`disconnected`, `connected`, `charging`, `paused`, `finished`,
    `error` or `unknown`), the charger's own word; `source`, the entity the state was read from (`null` when
    none was); and `shown` (additive), the state the card shows: `state`, except `waiting` or `connected` for a
    `finished` that is not the car's (`shown_connection`).
    """
    state, source = connection
    state = state if state in CONNECTION_STATES else CONNECTION_UNKNOWN
    return {
        "state": state,
        "source": _text(source),
        "shown": state if shown is None else shown,
    }


def shown_connection(capture: CapturedDashboard) -> str:
    """The connection state the card shows. The charger's word, except one case: a charger that says its session
    is finished (OCPP `Finishing` once SpotNav stopped the transaction to wait for the plan) while the car is not
    done and SpotNav holds the charge -- an installed or proposed window still to come, a hold until a window, or
    a pause -- reads `waiting`; with nothing held either it reads `connected`: finished is shown only with proof.
    The car is done when it stopped taking current, ended the charge by itself, was stopped at its target, its
    guest charge or the plan's need is met, or its level is at the target."""
    state = capture.connection[0]
    if state != CONNECTION_FINISHED or _car_done(capture):
        return state if state in CONNECTION_STATES else CONNECTION_UNKNOWN
    return CONNECTION_SHOWN_WAITING if _spotnav_holds(capture) else CONNECTED


def _car_done(capture: CapturedDashboard) -> bool:
    """Whether the car itself is done with this plug-in's charge, by any fact SpotNav has."""
    if capture.charge_progress.state == STATE_VEHICLE_NOT_REQUESTING_CURRENT:
        return True
    if capture.live.car_ended_wait is not None or capture.guest_done:
        return True
    if capture.target is not None and capture.target.stopped_at is not None:
        return True
    snapshot = capture.snapshot
    if snapshot is not None and snapshot.state == "nothing_to_charge":
        return True
    soc = capture.soc
    if soc is None:
        return False
    need = finite_number(soc.need_kwh)
    if need is not None and need <= 0:
        return True
    value = finite_number(soc.value)
    target = finite_number(soc.target_percent)
    if value is None or target is None:
        return False
    return value >= min(round(target), _charge_ceiling(soc))


def _spotnav_holds(capture: CapturedDashboard) -> bool:
    """Whether SpotNav keeps the car waiting: a pause, a hold until a window, or a window still to come."""
    now = capture.generated_at
    if capture.execution.paused is True or capture.live.hold_until is not None:
        return True
    return any(end > now for _, end in (*_installed_spans(capture), *_proposal_spans(capture)))


def serialize_summary(summary: CapturedSummary | None) -> dict[str, Any] | None:
    """The `summary` block: the setup in words, for a client that shows it without the entity editor.

    `charger`: `start_stop_name`, `current_path` (`change_configuration`, `number`,
    `easee_dynamic_limit`, `power`, `none`), `current_entity_name`, `energy_name` (`null` while the energy
    register is found automatically) and `energy_automatic`. `site` is `null` without a site, else
    `main_fuse_a`, `measurement_mode` and `battery_name`. `vehicles` maps a vehicle id to
    `soc_sensor_name`. Names are friendly names, never entity ids; every name may be `null`.
    """
    if summary is None:
        return None
    return {
        "charger": {
            "start_stop_name": summary.start_stop_name,
            "current_path": summary.current_path,
            "current_entity_name": summary.current_entity_name,
            "energy_name": summary.energy_name,
            "energy_automatic": summary.energy_automatic,
        },
        "site": None
        if summary.site is None
        else {
            "main_fuse_a": summary.site[0],
            "measurement_mode": summary.site[1],
            "battery_name": summary.site[2],
        },
        "vehicles": {
            vehicle_id: {"soc_sensor_name": name} for vehicle_id, name in summary.vehicle_sensor_names
        },
    }


def serialize_strategy(capture: CapturedDashboard) -> dict[str, Any]:
    """What the system optimizes: the selected strategy and every strategy row with its availability.

    `cheapest` is always runnable; `solar` and `hybrid` only when the site knows the grid's signed
    power (derived measurement, or the meter's total grid power on a direct site), the signal both
    need, the same condition `select.AutoStrategySelect` uses; otherwise they carry the stable reason:
    `needs_total_grid_power` on a direct site without the total, else the generic ones.
    """
    selected = None if capture.settings is None else strategy_of(capture.settings)
    supports_solar_and_hybrid = capture.site is not None and capture.site.solar_capable
    if supports_solar_and_hybrid:
        rows = [
            {"strategy": strategy, "available": True, "reason": None}
            for strategy in (STRATEGY_CHEAPEST, STRATEGY_SOLAR, STRATEGY_HYBRID)
        ]
        return {"selected": selected, "available": rows}
    rows = []
    if selected is not None:
        rows.append({"strategy": selected, "available": True, "reason": None})
    # Placeholder rows only for non-selected strategies; the selected row already states it.
    needs_total = (
        capture.site is not None and capture.site.solar_reason == REASON_NEEDS_TOTAL_GRID_POWER
    )
    for strategy, reason in (
        (STRATEGY_SOLAR, REASON_NEEDS_TOTAL_GRID_POWER if needs_total else STRATEGY_SOLAR_REASON),
        (STRATEGY_HYBRID, REASON_NEEDS_TOTAL_GRID_POWER if needs_total else STRATEGY_HYBRID_REASON),
    ):
        if strategy != selected:
            rows.append({"strategy": strategy, "available": False, "reason": reason})
    return {"selected": selected, "available": rows}


def control_facts(capture: CapturedDashboard) -> ControlFacts:
    """The captured facts in the shape the canonical decision rule reads. This contract decides
    nothing; a missing settings record is stated as such, not defaulted.
    """
    settings = capture.settings
    return ControlFacts(
        charging=capture.live.charging,
        pause=PauseIntent() if settings is None else settings.pause,
        has_settings=settings is not None,
        paused=capture.execution.paused is True,
        last_error=capture.execution.error,
        pause_choices=capture.pause_choices,
        start_pending=capture.execution.start_pending,
    )


def serialize_control(capture: CapturedDashboard, *, can_act: bool) -> dict[str, Any]:
    """The control facts: two axes, both derived from this one capture and nothing live.

    The immediate axis is what the charger may be told to do now; the automatic axis is what may
    happen to Auto's execution. Both come from `execution.decide_axes`, so they describe one moment.
    `pause_choices` sits beside the automatic `pause` only: a bare immediate `stop` takes no choice,
    `resume` has nothing to choose, `none` accepts nothing. The other keys are the persisted pause
    observation, the execution gate, the failure code and whether this connection may act on the axes
    (`spotnav/manual_action`, open to every signed-in user).
    """
    settings = capture.settings
    axes = execution.decide_axes(control_facts(capture))
    return {
        "immediate_action": axes.immediate.action,
        "immediate_action_reason": axes.immediate.reason,
        "automatic_action": axes.automatic.action,
        "automatic_action_reason": axes.automatic.reason,
        "pause_choices": list(axes.automatic.choices),
        "pause": None if settings is None else encode_pause(settings.pause),
        "pause_blocks_execution": False if settings is None else pause_blocks_execution(settings),
        "execution_error": _text(capture.execution.error),
        "can_act": bool(can_act),
    }


def serialize_strategy_state(capture: CapturedDashboard) -> dict[str, Any] | None:
    """The `strategy_state`: what the selected strategy is doing, in its own shape; `None` for
    `cheapest` (or no settings record), which has nothing beyond `planning`/`plan`.

    Read from `capture.site`'s `solar_state`/`hybrid_state`, never recomputed. A selected strategy
    with no site answers with that snapshot's "nothing observed yet" shape.
    """
    selected = None if capture.settings is None else strategy_of(capture.settings)
    site = capture.site
    if selected == STRATEGY_SOLAR:
        state = (site.solar_state if site is not None else None) or {}
        return {
            "state": _text(state.get("state")) or "unknown",
            "reason": _text(state.get("reason")),
            "available_w": finite_number(state.get("available_w")),
            "requested_a": finite_number(state.get("requested_a")),
            "priority_effective": _text(state.get("priority_effective")),
        }
    if selected == STRATEGY_HYBRID:
        state = (site.hybrid_state if site is not None else None) or {}
        if "forecast" in capture.starting_up.waiting_for:
            # A configured forecast has not loaded yet: not "no forecast source".
            state = {**state, "state": "unknown", "reason": "starting_up"}
        return {
            "state": _text(state.get("state")) or "unknown",
            "reason": _text(state.get("reason")),
            "grid_kwh": finite_number(state.get("grid_kwh")),
            "credit_kwh": finite_number(state.get("credit_kwh")),
            "slack_kwh": finite_number(state.get("slack_kwh")),
            "plan_window_active": bool(state.get("plan_window_active")),
            "forecast_configured": bool(state.get("forecast_sources")),
        }
    return None


def serialize_site(
    site: CapturedSite | None, *, can_act: bool, active_control_writable: bool | None = None
) -> dict[str, Any] | None:
    """The `site`: `None` for a charger with no resolved site; else the site's name (never an entry
    id), its charger count, solar priority and forecast choices as `update_site_settings` reads and
    writes them, load balancing's read-only availability/enabled/reason, and whether this
    connection may call that command.

    `active_control.writable` defaults to `can_act` and is `False` over the webhook, whose secret may
    write solar settings but never the fuse-protection switch.
    """
    if site is None:
        return None
    return _site_dict(
        name=site.site_name,
        charger_count=site.charger_count,
        solar_priority=site.solar_priority,
        selected=site.solar_forecast_selected,
        choices=site.solar_forecast_choices,
        available=site.active_control_available,
        enabled=site.active_control_enabled,
        reason=site.active_control_reason,
        hint=site.active_control_hint,
        can_act=can_act,
        active_control_writable=can_act if active_control_writable is None else active_control_writable,
    )


def capture_site_block(
    hass: HomeAssistant,
    entry: ConfigEntry,
    *,
    forecast_domains: frozenset[str],
    can_act: bool,
    active_control_writable: bool | None = None,
) -> dict[str, Any] | None:
    """The `site` block read from the site itself, with or without chargers (`serialize_site` reads it through one
    of its chargers): the same keys, every one of them the site's own. `None` while the site is not running."""
    controller = site_controller_for(hass, entry.entry_id)
    if controller is None:
        return None
    selected = tuple(entry.data.get(CONF_SOLAR_FORECAST_ENTRIES, []) or ())
    reason = _active_control_reason(controller)
    return _site_dict(
        name=entry.title,
        charger_count=len(entry.data.get(CONF_CHARGER_ENTRY_IDS) or []),
        solar_priority=site_solar_priority(hass, entry),
        selected=selected,
        choices=solar_forecast_choices(
            hass, forecast_domains, selected, solar_capable=controller.capability_snapshot.solar.capable
        ),
        available=controller.capability_snapshot.load_balancing.active_available,
        enabled=controller.active_control_enabled,
        reason=reason,
        hint=_active_control_hint(hass, entry, controller, reason),
        can_act=can_act,
        active_control_writable=can_act if active_control_writable is None else active_control_writable,
    )


def _site_dict(
    *,
    name: str,
    charger_count: int,
    solar_priority: str,
    selected: Iterable[str],
    choices: Iterable[tuple[str, str]],
    available: bool,
    enabled: bool,
    reason: str | None,
    hint: str | None,
    can_act: bool,
    active_control_writable: bool,
) -> dict[str, Any]:
    return {
        "name": name,
        "charger_count": charger_count,
        "solar_priority": solar_priority,
        "solar_forecast": {
            "selected": list(selected),
            "choices": [{"id": entry_id, "title": title} for entry_id, title in choices],
        },
        "active_control": {
            "available": available,
            "enabled": enabled,
            "reason": reason,
            "direction_hint": hint,
            "writable": bool(active_control_writable),
        },
        "writable": bool(can_act),
    }


def serialize_soc(soc: CapturedSoc | None) -> dict[str, Any] | None:
    """The `soc` block: the state of charge a target is planned against, and how sure it is.

    `missing` lists what a target lacks: `"capacity"` (write it with `update_vehicle`), `"soc"` (the
    source reports nothing and cannot be estimated) and `"vehicle"` while none is chosen. `value` is a
    percentage (one decimal), `age_s` the reading's age (of the fresh reading an estimate was carried
    from), `source` is `charger` or `vehicle`, `estimated` is true when derived from delivered energy,
    `need_kwh` the wall energy the target needs; every field is `null` when unknown.

    For the card's slider it also states the backend's formula (`soc_estimate.target_need_kwh`):
    `(min(target, floor(target_max_percent)) - value) x capacity_kwh / efficiency`, zero at or below
    `value`. `efficiency` is `soc_estimate.CHARGE_EFFICIENCY`, or, once the car's wall kWh per percent is learned
    and trusted, the efficiency that gives it with `capacity_kwh` (`learned_energy.efficiency_for`), so the
    formula is the planner's need; `vehicle_max_percent` is the vehicle's
    own charge limit. `raise_max_percent` is the highest SpotNav raises that limit to for a target above it
    (`vehicles/vehicle_limit_raise.py`), `null` when it cannot write it; `target_max_percent` is the limit the stored
    target is planned to: the car's own, or the target up to `raise_max_percent` while the charger can still raise
    it in this plug-in (the car at it, its raise not made yet). The card works a draft target out with
    `raise_max_percent`, as the plan for the car's next plug-in would. `vehicles` lists every candidate `{id, name}` when more than one exists.
    `room_kwh` is the wall energy the battery still has room for, the same formula with the target at
    100 (`soc_estimate.battery_room_kwh`): what a manual amount is capped at, and the kWh slider's top.
    """
    if soc is None:
        return None
    value = finite_number(soc.value)
    age = finite_number(soc.age_s)
    return {
        "value": None if value is None else round(value, 1),
        "age_s": None if age is None else int(age),
        "source": soc.source,
        "estimated": soc.estimated,
        "target_percent": finite_number(soc.target_percent),
        "need_kwh": None if finite_number(soc.need_kwh) is None else round(soc.need_kwh, 2),
        "capacity_kwh": finite_number(soc.capacity_kwh),
        "vehicle_name": _text(soc.vehicle_name),
        "vehicle_id": _text(soc.vehicle_id),
        "vehicle_max_percent": finite_number(soc.vehicle_max_percent),
        "target_max_percent": finite_number(soc.target_max_percent),
        "raise_max_percent": finite_number(soc.raise_max_percent),
        "room_kwh": None if finite_number(soc.room_kwh) is None else round(soc.room_kwh, 2),
        "efficiency": soc.efficiency,
        "vehicles": [{"id": vid, "name": name} for vid, name in soc.vehicle_choices],
        "missing": [
            name
            for name, absent in (
                ("soc", value is None),
                ("capacity", finite_number(soc.capacity_kwh) is None),
                ("vehicle", soc.vehicle_id is None and bool(soc.vehicle_choices)),
            )
            if absent
        ],
    }


def _min_soc_percent(hass: HomeAssistant, entry_id: str) -> float | None:
    """The car's minimum charge level while its own charge runs at this charger, else `None`."""
    data = charger_data(hass, entry_id)
    floor = None if data is None else data.min_soc
    return None if floor is None else floor.charging_percent


def serialize_vehicle(vehicle: CapturedVehicle) -> dict[str, Any]:
    """One entry of the root `vehicles`: `capacity_source` is `reported` (by the vehicle, not editable),
    `stored` (a person's answer) or `null` (missing). `min_percent` is the car's minimum charge level, `null` when
    off. `charge_limit_range` is `{"min", "max", "step"}`, the percents the car's own limit can be written to, `null`
    when there is none to write or its range is unknown. `wake_for_reading` is whether SpotNav wakes the car for a
    reading at a charge's end, or reads it afresh at a plug-in, `null` when its integration offers neither (the
    setting is not offered).
    `learned_capacity_kwh` is the battery size learned from charging while nobody states one (a hint for the
    battery size setting, never stored), else `null`.
    """
    return {
        "id": vehicle.id,
        "name": _text(vehicle.name),
        "soc_entity_id": _text(vehicle.soc_entity_id),
        "capacity_kwh": finite_number(vehicle.capacity_kwh),
        "capacity_source": vehicle.capacity_source if finite_number(vehicle.capacity_kwh) is not None else None,
        "consumption_kwh_per_10km": finite_number(vehicle.consumption_kwh_per_10km),
        "max_percent": finite_number(vehicle.max_percent),
        "soc_percent": finite_number(vehicle.soc_percent),
        "onboard_phases": vehicle.onboard_phases,
        "suggested_onboard_phases": vehicle.suggested_onboard_phases,
        "identification": vehicle.identification,
        "target_percent": finite_number(vehicle.target_percent),
        "min_percent": vehicle.min_percent,
        "charge_limit_range": vehicle.charge_limit_range,
        "wake_for_reading": vehicle.wake_for_reading,
        "learned_capacity_kwh": (
            None if finite_number(vehicle.learned_capacity_kwh) is None else round(vehicle.learned_capacity_kwh, 1)
        ),
    }


def _measurement_facts(
    problem: MeasurementProblem | None, names: Mapping[str, str]
) -> SiteMeasurementFacts | None:
    if problem is None:
        return None
    no_value = problem.of("no_value")
    return SiteMeasurementFacts(
        no_value_phases=tuple(item.phase for item in no_value),
        no_value_entities=tuple(item.entity_id for item in no_value if item.entity_id),
        stale_phases=tuple(item.phase for item in problem.of("stale")),
        max_age_s=finite_number(problem.max_age_s),
        unavailable_entities=problem.unavailable_entities,
        unavailable_entity_names=tuple(names.get(entity) for entity in problem.unavailable_entities),
        inverter=problem.inverter,
        negative_phases=problem.negative_phases,
    )


def planning_facts(snapshot: AutoSnapshot) -> PlanningFacts:
    """One Auto snapshot's planning, as the status composer reads it (the dashboard's and a plan preview's)."""
    return PlanningFacts(
        state=snapshot.state,
        reason=snapshot.reason,
        missing=tuple(snapshot.missing),
        publication_at=_utc(snapshot.publication_at),
        must_buy_now_kwh=finite_number(snapshot.must_buy_kwh),
        history_weekday=None if snapshot.history is None else snapshot.history.weekday,
        history_percent=None if snapshot.history is None else snapshot.history.percent,
        history_weeks=None if snapshot.history is None else snapshot.history.weeks,
        energy_basis=snapshot.energy_basis,
        remaining_kwh=finite_number(snapshot.remaining_kwh),
        room_kwh=finite_number(snapshot.room_kwh) if snapshot.room_limited else None,
        fill=snapshot.fill,
        learned_capacity_kwh=finite_number(snapshot.learned_capacity_kwh),
        departure_at=_utc(snapshot.departure_at),
        expected_soc_percent=finite_number(snapshot.expected_soc_percent),
        soc_basis=snapshot.soc_basis,
        soc_basis_percent=finite_number(snapshot.soc_basis_percent),
        soc_basis_read_at=_utc(snapshot.soc_basis_read_at),
    )


def _catch_up_facts(snapshot: AutoSnapshot | None, soc: CapturedSoc | None) -> CatchUpFacts | None:
    """The catch-up after a missed departure as the composer reads it: while it runs, the car's live level (a
    target) or the energy delivered toward the missed departure's need; once it ended short, where it ended."""
    record = None if snapshot is None else snapshot.catch_up
    if record is None:
        return None
    if record.ended is not None:
        level, kwh = record.level_percent, record.delivered_kwh
    else:
        live = None if soc is None else finite_number(soc.value)
        level = record.level_percent if live is None else live
        # The count since the departure (the next departure's), which the catch-up's energy is part of.
        delivered = finite_number(snapshot.delivered_kwh) if snapshot.energy_basis == "register" else None
        kwh = record.requested_kwh - record.short_kwh + (delivered or 0.0)
    return CatchUpFacts(
        until=_utc(record.end) or record.end,
        target=record.target_percent,
        level=level,
        kwh=kwh,
        requested_kwh=record.requested_kwh,
        ended_short=record.ended is not None,
    )


def status_facts(capture: CapturedDashboard) -> StatusFacts:
    """The captured moment as the typed facts `status_compose.compose_status` reads; nothing live, and
    every decision is the composer's.
    """
    settings = capture.settings
    snapshot = capture.snapshot
    names = dict(capture.entity_names)
    words = dict(capture.live.conflict_words)
    disabled = next((found for found in capture.live.conflicts if found.kind == CONFLICT_DISABLED), None)
    planning = None if snapshot is None else planning_facts(snapshot)
    proposal = None
    section = _proposal_section(capture)
    if section is not None and snapshot is not None:
        source = snapshot.proposal
        cost = section["cost"]
        proposal = ProposalFacts(
            periods=_spans(source.shown_periods),
            identity=section["identity"],
            planned_kwh=section["planned_kwh"],
            requested_kwh=section["requested_kwh"],
            cost=None if cost is None else cost["value"],
            currency=None if cost is None else cost["currency"],
            distance_mil=section["distance_mil"],
            unpriced=section["unpriced"],
            short_of_deadline=bool(source.short_of_deadline),
            now_cost=finite_number(source.now_cost),
            need_met_at=_utc(source.need_met_at),
        )
    area = capture.area
    state = serialize_strategy_state(capture)
    strategy = None if settings is None else strategy_of(settings)
    solar = hybrid = None
    if state is not None and strategy == STRATEGY_SOLAR:
        # The basis facts are the live snapshot's, not part of the `strategy_state` contract.
        basis = (None if capture.site is None else capture.site.solar_state) or {}
        one_phase = capture.switched_phases == 1
        requested_a = state["requested_a"]
        if one_phase and requested_a is None:
            # On one phase the line names the power: a steady tick's verdict carries no current, so the one asked now.
            requested_a = finite_number(capture.live.requested_current_a)
        solar = SolarFacts(
            state=state["state"],
            reason=state["reason"],
            requested_a=requested_a,
            basis_problem=_text(basis.get("basis_problem")),
            basis_entity=_text(basis.get("basis_entity")),
            charger_current=_text(basis.get("charger_current")),
            charger_current_entity=_text(basis.get("charger_current_entity")),
            basis_entity_name=names.get(_text(basis.get("basis_entity")) or ""),
            charger_current_entity_name=names.get(_text(basis.get("charger_current_entity")) or ""),
            own_sensors=capture.own_current_sensors,
            site_incomplete_phases=tuple(str(phase) for phase in basis.get("site_incomplete_phases") or ()),
            retry_at=_instant(basis.get("retry_at")),
            available_a=finite_number(basis.get("available_a")),
            available_w=finite_number(basis.get("available_w")),
            start_a=finite_number(basis.get("start_a")),
            one_phase=one_phase,
            forecast_kwh=None if capture.solar_forecast is None else capture.solar_forecast[0],
            forecast_start=None if capture.solar_forecast is None else capture.solar_forecast[1],
            forecast_end=None if capture.solar_forecast is None else capture.solar_forecast[2],
        )
    elif state is not None and strategy == STRATEGY_HYBRID:
        # When the sun is expected is the live snapshot's, not part of the `strategy_state` contract.
        live = (None if capture.site is None else capture.site.hybrid_state) or {}
        hybrid = HybridFacts(
            reason=state["reason"],
            grid_kwh=state["grid_kwh"],
            credit_kwh=state["credit_kwh"],
            forecast_configured=state["forecast_configured"],
            sun_start=_instant(live.get("sun_start")),
            sun_end=_instant(live.get("sun_end")),
        )
    soc = serialize_soc(capture.soc)
    site = capture.site
    pause = None if settings is None else settings.pause
    return StatusFacts(
        now=capture.generated_at,
        charger_available=capture.charger.available,
        charger_problem=capture.charger.problem,
        charger_problem_entity=capture.charger.problem_entity,
        has_settings=settings is not None,
        suggested=capture.suggested,
        strategy=strategy,
        departure_enabled=bool(settings is not None and settings.departure_enabled),
        planning=planning,
        price_state=None if area is None else area.state,
        price_reason=None if area is None else _text(area.reason),
        usable_price_rows=len(capture.intervals or ()),
        waiting_for_tomorrow=None if area is None else area.waiting_for_tomorrow,
        prices_unpriced=None if snapshot is None else snapshot.unpriced,
        charging=capture.live.charging,
        held_by_charger=capture.live.held_by_charger,
        circuit_limit_a=capture.live.circuit_limit_a,
        charger_disabled=capture.live.charger_disabled,
        charger_disabled_entity=None if disabled is None else disabled.entity_id,
        charger_disabled_entity_name=None if disabled is None else words.get(disabled.entity_id, _NO_WORDS).entity_name,
        own_modes=tuple(
            OwnModeFacts(
                entity=found.entity_id,
                label=found.label,
                state=found.state,
                value=found.value,
                entity_name=words.get(found.entity_id, _NO_WORDS).entity_name,
                state_name=words.get(found.entity_id, _NO_WORDS).state_name,
                value_name=words.get(found.entity_id, _NO_WORDS).value_name,
            )
            for found in capture.live.conflicts
            if found.kind == CONFLICT_OWN_MODE
        ),
        ignores_person_stop=capture.live.ignores_person_stop,
        hold_until=None if capture.live.hold_until is None else _utc(capture.live.hold_until),
        hold_overridden=capture.live.hold_overridden,
        car_start_state=None if capture.live.car_start is None else capture.live.car_start.get("state"),
        car_start_soc_percent=None if capture.live.car_start is None else capture.live.car_start.get("soc_percent"),
        car_start_target=None if capture.live.car_start is None else capture.live.car_start.get("target"),
        car_start_since=None if capture.live.car_start is None else capture.live.car_start.get("since"),
        start_not_taken=capture.live.start_not_taken,
        reports_plug_in=capture.live.reports_plug_in,
        stop_unplug_unseen=capture.live.stop_unplug_unseen,
        resting=capture.live.resting,
        vehicle_limit_percent=(
            _charge_ceiling(capture.soc) if capture.live.charging_to_vehicle_limit else None
        ),
        top_off_until=None if capture.live.top_off_until is None else _utc(capture.live.top_off_until),
        left_on=capture.live.left_on,
        min_soc_percent=capture.live.min_soc_percent,
        guest_kwh=(
            settings.requested_kwh if settings is not None and capture.guest is not None and capture.guest["active"] else None
        ),
        guest_done=capture.guest_done,
        sun_fill_limit_percent=finite_number(((None if site is None else site.solar_state) or {}).get("sun_fill_limit_percent")),
        **_car_ended_facts(capture.live.car_ended_wait, settings),
        car_ended_done_until=_car_ended_done_until(capture.live.car_ended_done),
        balancing_paused=site is not None and site.balancing_paused,
        balancing_retry_at=None if site is None else _utc(site.balancing_retry_at),
        balancing_cause=None if site is None else site.balancing_cause,
        charge_started=capture.session is not None,
        catch_up=_catch_up_facts(snapshot, capture.soc),
        soc_unreadable=capture.soc_unreadable,
        paused=capture.execution.paused is True,
        pause_until=None if pause is None else _utc(pause.expires_at),
        pause_choice=None if pause is None else pause.choice,
        pause_action=None if pause is None else pause.action,
        pause_scope=None if pause is None else pause.scope,
        installed_periods=_installed_spans(capture),
        proposal=proposal,
        relation_applied=None if snapshot is None else snapshot.applied,
        pending_identity=_text(capture.execution.pending_identity),
        solar=solar,
        hybrid=hybrid,
        soc=None if soc is None else SocFacts(missing=tuple(soc["missing"])),
        target=None
        if capture.target is None
        else TargetFacts(
            stop_soc_percent=capture.target.stop_soc_percent,
            stop_basis=capture.target.stop_basis,
            stop_reading_age_s=capture.target.stop_reading_age_s,
            unverifiable_reason=capture.target.unverifiable_reason,
            stopped_at=capture.target.stopped_at,
        ),
        site_measurement=None if site is None else _measurement_facts(site.measurement_problem, names),
        duplicate_chargers=capture.duplicates,
        starting_up=capture.starting_up.active,
        identification=None if capture.identification is None else _text(capture.identification.get("state")),
        load_balancing_capable=bool(capture.charger.capability_map().get("load_balancing")),
        load_balancing=None
        if site is None
        else LoadBalancingFacts(
            state=site.state,
            active_control_enabled=site.active_control_enabled,
            # What active control gave the charger beats the allocation's own number once it holds
            # the car below the plan: that is the limit the person sees at the charger.
            proposed_current_a=finite_number(
                site.limit_a if site.limit_a is not None else site.proposed_current_a
            ),
            limiting_phase=_text(site.limiting_phase),
            cause=site.limit_cause,
            current_settable=site.current_settable,
        ),
        import_target=None if site is None else _import_target_facts(site.import_target),
        fuse_exceeded=None if site is None else _fuse_exceeded_facts(site.fuse_exceeded),
    )


def _fuse_exceeded_facts(notice: Mapping[str, Any] | None) -> FuseExceededFacts | None:
    """The site's main fuse notice for the status (`site/fuse_exceeded.py`)."""
    if notice is None:
        return None
    peak_a, fuse_a = finite_number(notice.get("peak_a")), finite_number(notice.get("fuse_a"))
    if peak_a is None or fuse_a is None:
        return None
    return FuseExceededFacts(phase=str(notice.get("phase")), peak_a=peak_a, fuse_a=fuse_a)


def _import_target_facts(status: Any) -> ImportTargetFacts | None:
    """The site's import target for the status (`SiteCapacityController.import_target_status`)."""
    if status is None:
        return None
    released = None if status.released_for is None else dt_util.parse_datetime(status.released_for)
    release_until = None if status.release_until is None else dt_util.parse_datetime(status.release_until)
    risk = status.at_risk
    risk_departure = None if risk is None else dt_util.parse_datetime(risk.departure)
    return ImportTargetFacts(
        target_kw=status.target_kw,
        set_kw=status.set_kw,
        hour_kw=status.hour_kw,
        paused_until=None if status.paused_until is None else _utc(status.paused_until),
        released_for=None if released is None else _utc(released),
        house_over=status.house_over,
        at_risk_departure=None if risk_departure is None else _utc(risk_departure),
        missing_kwh=None if risk is None else risk.missing_kwh,
        releasable=risk is None or risk.choice == IF_NOT_READY_ASK,
        released_automatically=status.released_automatically,
        # A set-aside kept "until_unplug" parses as no instant.
        released_until_unplug=status.released_for is not None and released is None,
        release_until=None if release_until is None else _utc(release_until),
        release_peak_kw=status.release_peak_kw,
    )


def _car_ended_done_until(done: dict[str, Any] | None) -> datetime | None:
    """When the windows charge the car again at the latest after it ended the plan's charge with the plan done for
    the plug-in (`ChargingController.car_ended_done`), else `None`."""
    until = None if done is None else done.get("until")
    return _utc(until) if isinstance(until, datetime) else None


def _car_ended_facts(wait: dict[str, Any] | None, settings: Any) -> dict[str, Any]:
    """The status facts of a plan waiting for the car's level after the car ended its charge short of the target: not
    once the target is raised above the one the car ended at (the planner plans that again)."""
    if wait is None:
        return {}
    target = None if settings is None else getattr(getattr(settings, "target", None), "target_percent", None)
    ended_target = finite_number(wait.get("target_percent"))
    if target is not None and ended_target is not None and target > ended_target:
        return {}
    return {
        "car_ended_waiting": True,
        "car_ended_soc_percent": finite_number(wait.get("soc_percent")),
        "car_ended_estimated": wait.get("estimated") is True,
    }


def _charge_ceiling(soc: CapturedSoc | None) -> float:
    """The level the planned car charges to: its own charge limit when known, else 100."""
    return charge_ceiling_percent(None if soc is None else soc.vehicle_max_percent)


def serialize_status(capture: CapturedDashboard) -> dict[str, Any]:
    """The composed status block `{tone, lines: [{code, params}]}`: typed facts, never prose."""
    return compose_status(status_facts(capture))


def _unsupported_version() -> DashboardFailure:
    return DashboardFailure(ERROR_UNSUPPORTED_VERSION, unsupported_version_text(DASHBOARD_API_VERSION))


def _dashboard_version(msg: dict[str, Any]) -> int | None:
    """The dashboard version this request speaks, or `None` for the stable refusal (a missing version
    is refused too).
    """
    version = msg.get("api_version")
    if isinstance(version, bool) or version != DASHBOARD_API_VERSION:
        return None
    return DASHBOARD_API_VERSION


@websocket_api.websocket_command(
    {
        vol.Required("type"): "spotnav/list_chargers",
        # Unvalidated so a wrong version gets this contract's stable code, not vol's generic error.
        vol.Optional("api_version"): object,
    }
)
@websocket_api.async_response
async def websocket_list_chargers(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Which chargers exist and what each can do. Reads memory, and nothing else."""
    if _dashboard_version(msg) is None:
        failure = _unsupported_version()
        connection.send_error(msg["id"], failure.code, failure.message)
        return
    connection.send_result(msg["id"], serialize_charger_list(capture_chargers(hass)))


@websocket_api.websocket_command(
    {
        vol.Required("type"): "spotnav/get_dashboard",
        vol.Optional("api_version"): object,
        vol.Optional("charger_id"): object,
    }
)
@websocket_api.async_response
async def websocket_get_dashboard(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """One charger's whole view, captured once and then serialized.

    The Energy dashboard's solar-forecast domains are read first (an `await`) because
    `capture_dashboard` is synchronous.
    """
    failure = None if _dashboard_version(msg) is not None else _unsupported_version()
    if failure is None:
        resolved = resolve_charger_request(hass, msg)
        failure = resolved if isinstance(resolved, DashboardFailure) else None
    if failure is not None:
        connection.send_error(msg["id"], failure.code, failure.message)
        return
    capture = capture_dashboard(
        hass,
        resolved,  # type: ignore[arg-type]
        forecast_domains=await async_forecast_capable_domains(hass),
        solar_inputs=await async_solar_inputs(hass, resolved),  # type: ignore[arg-type]
    )
    # Start, Stop, Pause and Resume are any signed-in user's; the settings and the site an administrator's.
    connection.send_result(
        msg["id"],
        serialize_dashboard(
            capture, can_act=is_admin(connection), can_control=connection.user is not None
        ),
    )


async def async_webhook_dashboard(
    hass: HomeAssistant, entry: ConfigEntry, api_version: Any
) -> dict[str, Any] | DashboardFailure:
    """The webhook twin of `spotnav/get_dashboard` for one charger: same capture and serializer, same
    refusal for another version. The holder may act on this charger (`can_act` true) and write solar
    settings, but not switch load balancing (`site.active_control.writable` false). It adds the
    `phase_switching` block where that setting is offered (`serialize_phase_switching`).
    """
    if isinstance(api_version, bool) or api_version != DASHBOARD_API_VERSION:
        return _unsupported_version()
    capture = capture_dashboard(
        hass,
        entry,
        forecast_domains=await async_forecast_capable_domains(hass),
        solar_inputs=await async_solar_inputs(hass, entry),
    )
    body = serialize_dashboard(capture, can_act=True, active_control_writable=False)
    # Additive, webhook only and only where it is offered: the card reads it from its entity configuration.
    phase_switching = serialize_phase_switching(capture_phase_switching(hass, entry), can_act=True)
    return body if phase_switching is None else {**body, "phase_switching": phase_switching}


@callback
def async_setup_dashboard_api(hass: HomeAssistant) -> None:
    """Register both commands once for the domain, not once per config entry."""
    websocket_api.async_register_command(hass, websocket_list_chargers)
    websocket_api.async_register_command(hass, websocket_get_dashboard)
