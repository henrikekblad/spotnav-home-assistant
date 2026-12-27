"""Solar surplus mode: execution.

* Authority stays in the Auto layer. This module never calls a charger directly: every start, stop
  and modulation goes through `AutoExecutor.async_solar_start`/`async_solar_stop`/
  `async_solar_set_current`/`async_solar_write_current`, which take the charger's execution lock and call
  `ChargingController`. It owns no lock and issues no service call.
* The fast tick comes from site capacity. `SolarExecutionCoordinator` subscribes to the site's
  `SiteCapacityController.add_listener` and evaluates the pure `SolarController`
  (`site/solar_surplus.py`) on each of its recomputes. No timer is created here.
* The observation adapter (`_build_observation`) reads signed grid power and voltage per phase from
  `SiteCapacityResult`'s diagnostic fields (never discarded merely for age) and gates them by
  `phase_liveness` (usable only when `fresh` or `confirmed_unchanged`). A direct site (current per
  phase only) instead reads the meter's total grid power from the site controller (unknown unless fresh),
  splits it over the charger's phases at the nominal voltage and caps it by each phase's fuse headroom. A derived
  site with a fuse is capped by each phase's fuse headroom too, whether load balancing is on or not: the meter
  nets the sun over the phases, and a single-phase car must not be asked for more than its own phase carries.
  The car's delivered current
  comes from `SiteCapacityController.charger_measured_current`. The battery comes from
  `battery_aggregate_power`, usable only when live by solar's age limit (`site/meter_cadence.py`: a meter
  that reports seldom or only on change counts for longer than the maximum age), with `battery_configured` set from whether an
  aggregate entity exists, never inferred from the reading itself.
* A direct site whose phase measurement is incomplete (a phase with no value, e.g. an inverter in
  standby) still runs on the total grid power: a phase that reads keeps its own fuse headroom, and a phase
  that does not caps the charger at what it draws there now, or the minimum current if that is more,
  whatever the total says: a netted total can export while the unread phase imports heavily (a
  three-phase inverter against a one-phase load), so current never rises on a phase that cannot be read.
* A single-phase charger with no phase chosen ("Automatic") is on the phase its own measured current shows
  it drawing on (`SiteCapacityController.followed_phase`). While that is not known it is reckoned on a
  stand-in phase (`L1`): the total does not depend on the phase, the fuse cap is the lowest of all three
  phases' caps, and its draw the largest phase its own measured current reads.
* What keeps solar from a basis is named (`SolarBasis`): the total grid power not set or unreadable, an
  unreadable battery, the charger's own current not set or unreadable (solar then runs blind, at the
  minimum current only), and the phases of an incomplete site measurement it runs without.
* Several chargers on one site share the surplus in the site's charger order (priority, then the order
  they joined): each coordinator gathers the other members' facts (`SolarExecutionCoordinator.
  share_member`) and hands its own controller the split (`site/solar_surplus.py`'s
  `priority_adjust_w`) on top of its own reckoning.
* Solar follows the charger, not its own belief: a charge it runs that ended without it is handed to the
  controller (`SolarController.charge_ended`, `SolarExecutionCoordinator._watch_charge`). The charge
  control went off after it was seen on (not a load-balancing pause): the car ended it when the
  connector says `Finishing` or `SuspendedEV`, or the car had stopped drawing just before; an unplug or
  anything else is `charger_stopped`. The control still on with the car drawing nothing for `CAR_IDLE_S`
  is the car ending it too, and solar stops it, as is a start the charger answered but the car never took
  (no charge, nothing holding it, a car plugged in) for `CAR_IDLE_S`, on a charger whose control is on only
  while it charges (`_start_not_taken`). A car at or above its own limit is `vehicle_full`, else
  `car_stopped` (tried again after a back-off). A re-plug, a state of charge `SOC_DROP_PCT` lower, or a
  higher limit or target clears it. That wait, the next retry's length and what the car ended at are kept
  on the charger's controller and saved (`_keep_ended`), and seeded into a rebuilt controller
  (`_seed_ended`), so a restart or a strategy switch keeps them, as the battery-credit back-off is kept.
* A charge the charger began by itself (at plug-in, say) is decided on its first usable reading
  (`_take_over`): kept as solar's own at the start minimum when the surplus covers it, else stopped at
  once. It is never adopted as a running charge of solar's at a restart: a restart decides it the same way.
* What solar decides is logged per charger in a bounded list (`decision_log`, the last
  `SOLAR_DECISION_LOG_LENGTH`): every action (`start`, `stop`, `set_current`, `take_over`) and every hold
  whose state or reason changed, with the energy balance it read. The site's diagnostics and the debug
  bundle carry it.
* The sun's current reaches the charger by one writer only (`SolarExecutionState.solar_current_writer`): the site's
  active control where it writes this charger (`SiteCapacityController.active_control_writes`), else the sun's own
  write (`SolarExecutionCoordinator._write_own_current`): only while the sun runs the charge, never above the amps
  the person set (so never more load than a plain start), on a change, at most once per `SOLAR_WRITE_INTERVAL_S`,
  under the executor's lock and the adapter's policy for repeated writes. Modulation thus works without load
  balancing, on a direct site and on a charger whose phase is unknown.
* A charger that says no car is plugged in (`_car_unplugged`) is never armed or started, and a charge the sun
  runs there goes `off` with no stop sent (`SolarController.car_absent`): nothing is charging, and it takes no
  share of the site's surplus. A charger that cannot say keeps the rules above.
* The site's own surplus (`site_solar_surplus`, its `Solar surplus` sensor) is reckoned on the same readings
  for every car on the site at once, whatever the chargers' strategies and with no charger at all.
* A charger that is not charging draws nothing, whatever its measured current still reads: a sensor keeps
  its last value when a charge ends, and that leftover is not the car's draw (`_build_observation`'s
  `charger_idle`).
* Phase switching (`site/solar_surplus.py` decides, `execution/phase_switching.py` keeps what follows): allowed only
  where the charger's option is on, its integration can switch it, it is wired for three phases and the planned
  car's onboard charger is not a one-phase one (`ChargingController.phase_switch_allowed`). The controller is told
  the phases the charge is on (what the charger's read-back confirmed), the most one phase may take (the charger's
  maximum, capped by the site's room on the phase the charge is on, or the worst phase while that is unknown) and
  whether the site has room for three phases at `UP_MARGIN` x the minimum on every phase (`_phase_room`). A start on
  one phase sets the phase right before the start; a switch down is just the switch, a switch up writes the
  minimum current first. The charger does the interruption itself. A charger forced to one phase is reckoned as a
  single-phase "Automatic" one (`SiteCapacityController.reckoned_phases`, `_car_phases`), and while a switch settles the watch on
  the charge reads no car ending it and no start not taken (`_watch_charge`). A charger whose phases are set only before
  a start (`PhaseSwitch.start_only`: Easee, NRGkick, Wattpilot) gets the phase inputs only while no charge runs
  (`_start_only_charging`): it starts on the phases the surplus carries, and a running charge is never switched, nor
  one that may run unseen (a status that cannot be read, a measurement that shows the car drawing).
"""

from __future__ import annotations

import logging
import math
import time
from collections import deque
from datetime import datetime, timedelta
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any, Final, Literal

from homeassistant.core import callback, HomeAssistant
from homeassistant.util import dt as dt_util

from .min_soc_floor import ORIGIN_MIN_SOC
from .power_energy import power_max_age_s
from .power_parts import charger_power_w
from .target_stop import sun_fill_limit_percent

from ..const import (
    CONF_ACTIVE_CONTROL_ENABLED,
    CONF_BATTERY_AGGREGATE_POWER_ENTITY,
    CONF_MAIN_FUSE_A,
    CONF_MEASURED_CURRENT_SOURCE,
    CONF_CHARGER_ENTRY_IDS,
    CONF_ENTRY_TYPE,
    CONF_GRID_POWER_SOURCE,
    CONF_MAX_AGE_S,
    CONF_MEASUREMENT_MODE,
    CONF_PHASE_WIRING,
    DEFAULT_MAX_AGE_S,
    DOMAIN,
    ENTRY_TYPE_SITE,
    MEASUREMENT_MODE_DIRECT,
)
from ..site.priority import solar_priority
from ..core.electric import PHASE_V, TN_VOLTS_BETWEEN_PHASES, stored_safety_margin_a
from ..core.ownership import SOC_DROP_PCT as CORE_SOC_DROP_PCT
from ..planning.first_run import site_for_charger
from ..planning.phases import effective_phases
from ..planning.grid_voltage import stored_voltage_between_phases_v
from ..planning.auto_settings import AutoSettings, AutoSettingsStore, DRIVER_TARGET_SOC, STRATEGY_HYBRID, STRATEGY_SOLAR
from ..runtime import charger_data, controller_for, preview_for, site_controller_for
from ..site.measurement_problem import UNHEALTHY_STATES
from ..site.measurement_source import grid_power_source_from_dict, source_from_dict
from ..util import amps_at_floor
from ..site.site_capacity import PhaseName, PHASES, charger_order_key, classify_current
from ..site.site_capacity_controller import SiteCapacityController
from ..site.solar_capability import home_battery_configured, solar_capability
from ..site.solar_surplus import (
    UP_MARGIN,
    SolarConfig,
    SolarController,
    SolarEndCause,
    SolarObservation,
    SolarShareMember,
    SolarVerdict,
    SiteSurplus,
    car_draw_w,
    priority_adjust_w,
    site_surplus,
    surplus_breakdown,
)
from .auto_execution import AutoExecutor, pause_blocks_execution, resolved_target_vehicle_id
from .charge_progress import SUSPENDED_EV, ZERO_CURRENT_A
from .charger_connection import CHARGING, CONNECTED, DISCONNECTED, FINISHED, PAUSED
from .chargers.base import IN_EFFECT_OUTCOMES, MODE_OWN_SOLAR
from .controller import ABSOLUTE_MAX_AMPS, ChargingController


_LOGGER = logging.getLogger(__name__)

#: Greppable token carried by every solar start/stop/state-transition log line.
SOLAR_SURPLUS_LOG_TOKEN: Final = "SOLAR_SURPLUS"
#: A charger measured drawing at least this much on a phase (A) may be charging, whatever its charge control reads: a
#: phase switch that is made only before a start is not sent to it (`_start_only_charging`).
DRAWING_A: Final = 1.0

#: After the integration loads, the charger's own measured current gets this long (seconds) to report
#: before its absence is warned about: on every restart it is unavailable for a moment, and a warning
#: about a state that is gone seconds later is noise.
MEASUREMENT_WARNING_GRACE_S: Final = 120.0

#: A running charger whose car draws this much (amps) below what solar asked of it takes less than it
#: is offered, and the surplus it leaves goes on to the chargers after it in the site's order.
TAKES_LESS_MARGIN_A: Final = 2.0
#: How long (seconds) after a start a charger's draw is left to settle before it counts as taking less:
#: a car ramps up over several seconds.
TAKES_LESS_GRACE_S: Final = 60.0

#: A charge solar runs whose car draws nothing this long (seconds) while the charge control is on: the car
#: ended it by itself.
CAR_IDLE_S: Final = 300.0
#: How long (seconds) a car must draw before a charge it ends again waits only the shortest retry.
CAR_DREW_S: Final = 600.0
#: A state of charge this many percent below the one the car ended its charge at: it may take one again. The same
#: hysteresis says a car known full after it ended a charge needs a plan's window again (`core.ownership`).
SOC_DROP_PCT: Final = CORE_SOC_DROP_PCT
#: The connector status of a charger holding the car back itself (its own pilot, a load balancer).
SUSPENDED_EVSE: Final = "SuspendedEVSE"

#: Solar and hybrid decisions kept per charger for the diagnostics and the debug bundle (oldest dropped
#: first), like the regulator's decision log.
SOLAR_DECISION_LOG_LENGTH: Final = 200

#: The sun's own current write (where active control does not write it): at most one per this many seconds. An
#: Easee allows 20 writes a minute (`max_writes_per_minute`); three a minute leaves that budget to starts, stops,
#: a plug-in's resend and the second send of a suspect write, and a car takes some seconds to settle on a new
#: current, so the reading the next step is sized on shows the last one.
SOLAR_WRITE_INTERVAL_S: Final = 20.0

#: Who writes the sun's current (`SolarExecutionState.solar_current_writer`).
WRITER_ACTIVE_CONTROL: Final = "active_control"
WRITER_SOLAR: Final = "solar"
WRITER_NONE: Final = "none"

#: Token for hybrid arbitration handoff logs.
HYBRID_LOG_TOKEN: Final = "HYBRID"

#: How long the car the stored target resolves to (`resolved_target_vehicle_id`) is kept before it is resolved again.
#: Resolving scans the device and entity registries, and evaluations run several times a second; a changed setting
#: resolves at once, a car added or removed in the registries within this.
TARGET_VEHICLE_TTL_S: Final = 30.0



def site_controller_for_charger(hass: HomeAssistant, charger_entry_id: str) -> SiteCapacityController | None:
    """The live `SiteCapacityController` for the site this charger belongs to, or `None`.

    Scans site entries whose stored `charger_entry_ids` names this charger. Readiness is whether a
    controller instance exists in `hass.data`, not `ConfigEntryState.LOADED`: the site's setup rebinds
    solar execution before the entry is marked loaded. A charger with no site, or whose site is not set
    up yet, answers `None`.
    """
    for site_entry in hass.config_entries.async_entries(DOMAIN):
        if site_entry.data.get(CONF_ENTRY_TYPE) != ENTRY_TYPE_SITE:
            continue
        members = site_entry.data.get(CONF_CHARGER_ENTRY_IDS) or []
        if charger_entry_id not in members:
            continue
        return site_controller_for(hass, site_entry.entry_id)
    return None


def site_supports_solar(hass: HomeAssistant, charger_entry_id: str) -> bool:
    """Whether this charger's site can run solar execution at all: a loaded site that knows the grid's
    signed power, either per phase (`derived_phase_current` mode, with its voltages) or as the meter's
    total on a site that reports only current (`site/solar_capability.py`).
    """
    site = site_controller_for_charger(hass, charger_entry_id)
    if site is None:
        return False
    return solar_capability(
        site.config.get("measurement_mode"), site.config.get(CONF_GRID_POWER_SOURCE)
    ).capable


@dataclass(frozen=True, slots=True)
class SolarBasis:
    """What keeps solar from a full basis, named for the status (`planning/status_compose.py`).

    `problem` is why there is no basis at all: `grid_power_not_set` or `grid_power_unreadable` (a direct
    site's total grid power, `problem_entity` its entity) or `battery_unreadable`. `charger_current` is
    `not_set` or `unreadable` (`charger_current_entity`) while the charger's own measured current is
    unknown, so solar runs blind at the minimum current. `site_incomplete_phases` are the phases of an
    unusable site measurement that solar runs without, on the total grid power.
    """

    problem: str | None = None
    problem_entity: str | None = None
    charger_current: str | None = None
    charger_current_entity: str | None = None
    site_incomplete_phases: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class SolarExecutionState:
    """Live solar-execution facts for one charger, for its Auto state.

    `active_control_active` is the site's active-control opt-in. `solar_current_writer` says who writes the
    sun's current: the site's active control where it writes this charger, else the sun's own write.
    """

    state: str
    action: str
    reason: str
    requested_a: float | None
    net_grid_w: float | None
    export_w: float | None
    car_w: float | None
    battery_w: float | None
    available_w: float | None
    available_a: float | None
    priority_effective: str | None
    active_control_active: bool
    #: `True` while this charger is on `hybrid` and an installed plan window is active: the plan
    #: owns the charger at full current, and this verdict was computed but never applied.
    held_by_plan: bool = False
    #: `True` while this charger is on `hybrid` and its remaining need is `<= 0` (`plan_hybrid`'s
    #: `satisfied`).
    satisfied: bool = False
    #: What keeps solar from a full basis, named.
    basis: SolarBasis = field(default_factory=SolarBasis)
    #: When a car that stopped charging by itself (`car_stopped`) is tried again, `None` otherwise.
    retry_at: datetime | None = None
    #: Who writes the sun's current to the charger: `active_control` (the site's damped write), `solar` (its own
    #: write, where active control does not write this charger) or `none` (its current cannot be set).
    solar_current_writer: str | None = None
    #: The start minimum a charge starts at (`SolarConfig.start_a`), `None` without a controller.
    start_a: float | None = None
    #: The car's own limit while its target is reached and the sun may fill on up to it
    #: (`target_stop.sun_fill_limit_percent`), else `None`.
    sun_fill_limit_percent: float | None = None


#: The sun's reasons while it is handed to the charger's own solar regulation (`SolarConfig.own_regulation`): its
#: state is then `on` whatever the surplus.
OWN_REGULATION_REASONS: Final = frozenset({"own_regulation", "own_regulation_start", "own_regulation_refused"})


def sun_runs_charger(state: SolarExecutionState | None) -> bool:
    """Whether solar execution runs the charger now (`on`, `arming`, `disarming`): a charge that starts by itself is
    then not held back, and a plug-in inside a plan window starts nothing of the plan's. Not while a plan window
    holds a charger the sun is handed to: that state is `on` with no surplus behind it, and the window's start is
    the plan's to send."""
    if state is None or state.state not in ("on", "arming", "disarming"):
        return False
    return not (state.held_by_plan and state.reason in OWN_REGULATION_REASONS)


def solar_execution_state(hass: HomeAssistant, charger_entry_id: str) -> SolarExecutionState | None:
    """The latest `SolarExecutionState` for this charger, or `None` when no coordinator has
    produced one (no site, solar unsupported, or no verdict yet).
    """
    data = charger_data(hass, charger_entry_id)
    if data is None or data.solar is None:
        return None
    return data.solar.state


def _liveness_gated(
    phase_liveness: dict[PhaseName, str | None],
    diagnostic: dict[PhaseName, float | None],
    phase: PhaseName,
) -> float | None:
    """One phase's diagnostic reading, usable only when its liveness is `fresh` or
    `confirmed_unchanged`. Applied here, never in `site/site_capacity.py`, which must not
    change how the protection layer grades signed power.
    """
    if phase_liveness.get(phase) not in ("fresh", "confirmed_unchanged"):
        return None
    return diagnostic.get(phase)


def _wiring(site: SiteCapacityController, charger_entry_id: str) -> dict[str, Any]:
    return (site.config.get(CONF_PHASE_WIRING) or {}).get(charger_entry_id) or {}


def _car_phases(
    site: SiteCapacityController, charger_entry_id: str, *, forced_one_phase: bool = False
) -> tuple[PhaseName, ...]:
    """This charger's wired phases from the site's `CONF_PHASE_WIRING` (as
    `SiteCapacityController._build_requests` reads them): the chosen phase of a single-phase charger,
    or for an "Automatic" one the phase its measured current has it on (`followed_phase`). Empty when
    neither is known (`_phase_unknown`). A three-phase charger `forced_one_phase` (the sun switched it,
    `ChargingController.switched_phases`) is a single-phase "Automatic" one, as the site reckons it
    (`SiteCapacityController.reckoned_phases`). On a single-phase site every charger is on L1.
    """
    site_phases = _site_phases(site)
    if len(site_phases) == 1:
        return site_phases
    wiring = _wiring(site, charger_entry_id)
    if wiring.get("phases", 3) == 3:
        if not forced_one_phase:
            return PHASES
        phase = site.followed_phase(charger_entry_id)
    else:
        phase = wiring.get("phase") or site.followed_phase(charger_entry_id)
    return (phase,) if phase else ()


def _site_phases(site: SiteCapacityController) -> tuple[PhaseName, ...]:
    """The site's phases (`SiteCapacityController.site_phases`): L1 alone on a single-phase site."""
    phases = getattr(site, "site_phases", PHASES)
    return phases if isinstance(phases, tuple) and phases else PHASES


def _phase_unknown(site: SiteCapacityController, charger_entry_id: str, *, forced_one_phase: bool = False) -> bool:
    """A single-phase charger whose phase is neither chosen in the site's wiring nor followed from its
    measured current ("Automatic", idle or not yet settled)."""
    return not _car_phases(site, charger_entry_id, forced_one_phase=forced_one_phase)


#: The phase a single-phase charger of unknown phase is reckoned on (`_build_observation`).
STAND_IN_PHASE: Final[PhaseName] = "L1"


def nominal_phase_voltage_v(voltage_between_phases_v: float, car_phases: int) -> float:
    """The per-phase voltage the surplus reasons with on a direct site. Three-phase power is
    `sqrt(3) x U x I`, which at the nominal 230 V per phase (400 V between phases) is figured as
    `3 x 230 V x I`; at another voltage between phases (230 V on an IT network) the per-phase voltage
    scales with it. One phase is 230 V on either network.
    """
    if car_phases != 3:
        return PHASE_V
    return PHASE_V * voltage_between_phases_v / TN_VOLTS_BETWEEN_PHASES


def _split_total(
    total_w: float | None, car_phases: tuple[PhaseName, ...]
) -> dict[PhaseName, float | None]:
    """The meter's total grid power as the per-phase figures the surplus reasons with. The phases are
    settled summed, so the total is spread evenly over the phases the charger uses (three: a third
    each; one: the whole total on that phase) and the other phases carry nothing; the sum is the
    total either way. An unknown total, or no known phase, is unknown on every phase.
    """
    if total_w is None or not car_phases:
        return {phase: None for phase in PHASES}
    share = total_w / len(car_phases)
    return {phase: (share if phase in car_phases else 0.0) for phase in PHASES}


def _fuse_limit_a(site: SiteCapacityController) -> float | None:
    """The most current a phase may carry: the main fuse less the safety margin; `None` with no fuse."""
    main_fuse_a = site.config.get(CONF_MAIN_FUSE_A)
    if main_fuse_a is None:
        return None
    return float(main_fuse_a) - stored_safety_margin_a(site.config)


def _phase_headroom_a(result: Any, phase: PhaseName, fuse_limit_a: float | None) -> float | None:
    """One phase's fuse headroom: the site's own, or, while the site's measurement as a whole is unusable,
    the fuse limit less this phase's own reading when that is fresh. `None` when the phase does not read."""
    headroom = result.phase_headroom_a.get(phase)
    if headroom is not None:
        return headroom
    if fuse_limit_a is None or result.phase_liveness.get(phase) not in ("fresh", "confirmed_unchanged"):
        return None
    measured = result.measured_phase_current_a.get(phase)
    return None if measured is None else fuse_limit_a - measured


def _fuse_caps(
    result: Any,
    delivered_a: dict[PhaseName, float | None],
    *,
    fuse_limit_a: float | None,
    min_current_a: float,
    measurement_unusable: bool,
) -> dict[PhaseName, float | None]:
    """The most current the charger may draw on each phase of `delivered_a`: what it draws there now
    (nothing when unknown) plus the phase's fuse headroom. A phase with no reading caps it at what it draws
    now, or the minimum current if that is more, even while the total exports: the total is netted over the
    phases, and a three-phase inverter's export says nothing about one phase's import, so current never rises
    on a phase that cannot be read. `None` with no fuse to reckon by, and `None` for a phase with no headroom
    while the site's measurement is not unusable (a site that is off or not configured gets no cap).
    """
    caps: dict[PhaseName, float | None] = {}
    for phase, delivered in delivered_a.items():
        draw = 0.0 if delivered is None else delivered
        headroom = _phase_headroom_a(result, phase, fuse_limit_a)
        if headroom is not None:
            caps[phase] = draw + headroom
        elif fuse_limit_a is None or not measurement_unusable:
            caps[phase] = None
        else:
            caps[phase] = max(min_current_a, draw)
    return caps


def _observation_caps(
    site: SiteCapacityController,
    charger_entry_id: str,
    car_delivered_a: dict[PhaseName, float | None],
    *,
    phase_unknown: bool,
) -> dict[PhaseName, float | None]:
    """`SolarObservation.phase_cap_a`: the most current the car may draw on each phase it uses (`_fuse_caps`), on a
    single-phase charger of unknown phase the least of every phase's, on `STAND_IN_PHASE`."""
    result = site.result
    cap_delivered = (
        {phase: car_delivered_a[STAND_IN_PHASE] for phase in PHASES} if phase_unknown else car_delivered_a
    )
    caps = _fuse_caps(
        result,
        cap_delivered,
        fuse_limit_a=_fuse_limit_a(site),
        min_current_a=site.charger_min_current_a(charger_entry_id),
        measurement_unusable=result.state in UNHEALTHY_STATES,
    )
    if not phase_unknown:
        return caps
    values = list(caps.values())
    return {STAND_IN_PHASE: None if any(cap is None for cap in values) else min(values)}  # type: ignore[type-var]


def _phase_room(
    site: SiteCapacityController,
    charger_entry_id: str,
    *,
    min_current_a: float,
    max_current_a: float,
    forced_one_phase: bool,
) -> tuple[float | None, bool]:
    """For a phase switch: the most current one phase may take (the charger's maximum, capped by the room on the
    phase the charge is on, or on the worst phase while that is unknown; `None` when a phase's room cannot be read),
    and whether every phase has room for `UP_MARGIN` x the minimum current. A phase's room is its fuse headroom plus
    what this charger draws there now; with no fuse there is no cap."""
    fuse_limit_a = _fuse_limit_a(site)
    if fuse_limit_a is None:
        return max_current_a, True
    result = site.result
    measured = site.charger_measured_current(charger_entry_id)

    def room(phase: PhaseName) -> float | None:
        headroom = _phase_headroom_a(result, phase, fuse_limit_a)
        if headroom is None:
            return None
        value = None if measured is None else measured.get(phase).value
        return headroom + (value if isinstance(value, (int, float)) else 0.0)

    rooms = {phase: room(phase) for phase in PHASES}
    three_room = all(value is not None and value >= UP_MARGIN * min_current_a for value in rooms.values())
    car_phases = _car_phases(site, charger_entry_id, forced_one_phase=forced_one_phase)
    on = car_phases if len(car_phases) == 1 else PHASES
    caps = [rooms[phase] for phase in on]
    if any(cap is None for cap in caps):
        return None, three_room
    return min(max_current_a, *caps), three_room  # type: ignore[type-var]


def _limited_to(
    car_phases: tuple[PhaseName, ...], limit: int | None, measured: Any
) -> tuple[PhaseName, ...]:
    """The phases a charge uses when the car takes fewer than the charger is wired for: the `limit`
    phases the charger is delivering most on now (the first ones when it delivers nothing yet).
    """
    if limit is None or limit >= len(car_phases):
        return car_phases

    def delivered(phase: PhaseName) -> float:
        value = None if measured is None else measured.get(phase).value
        return value if isinstance(value, (int, float)) else 0.0

    ranked = sorted(car_phases, key=lambda phase: (-delivered(phase), car_phases.index(phase)))
    return tuple(phase for phase in car_phases if phase in ranked[:limit])


def _delivered_any_phase(measured: Any) -> float | None:
    """A single-phase charger of unknown phase: the largest phase its measured current reads, `None`
    when no phase reads."""
    if measured is None:
        return None
    values = [measured.get(phase).value for phase in PHASES]
    numbers = [value for value in values if isinstance(value, (int, float))]
    return max(numbers) if numbers else None


def _build_observation(
    site: SiteCapacityController,
    charger_entry_id: str,
    *,
    now: float,
    effective_phases: int | None = None,
    charger_idle: bool = False,
    forced_one_phase: bool = False,
) -> SolarObservation:
    """One tick's `SolarObservation` from the site's computed result plus this charger's
    measured current.

    A derived site reads the signed power and voltage of every phase and, when the site knows its fuse, caps the
    car by each phase's fuse headroom as well (`_fuse_caps`), load balancing on or off. A direct site reads the
    meter's total grid power (`SiteCapacityController.grid_total_reading`, unknown unless fresh),
    splits it over the charger's phases at the nominal voltage and caps the result by each phase's
    fuse headroom (`_fuse_caps`, which also covers an incomplete phase measurement). `effective_phases`
    is what the charge uses (`planning/phases.py`): a car on fewer phases than the charger is wired for
    draws on that many of them. A single-phase charger of unknown phase is reckoned on `STAND_IN_PHASE`.
    `charger_idle` is a charger that is not charging: what its measured current still reads is a leftover,
    and it draws nothing (a phase that does not read stays unknown). `forced_one_phase`: the sun switched a
    three-phase charger to one phase, which is then reckoned as a single-phase "Automatic" one (`_car_phases`).
    """
    result = site.result
    measured = site.charger_measured_current(charger_entry_id)
    phase_unknown = _phase_unknown(site, charger_entry_id, forced_one_phase=forced_one_phase)
    car_delivered_a: dict[PhaseName, float | None]
    if phase_unknown:
        car_phases: tuple[PhaseName, ...] = (STAND_IN_PHASE,)
        car_delivered_a = {STAND_IN_PHASE: _delivered_any_phase(measured)}
    else:
        car_phases = _limited_to(
            _car_phases(site, charger_entry_id, forced_one_phase=forced_one_phase), effective_phases, measured
        )
        car_delivered_a = {
            phase: (None if measured is None else measured.get(phase).value) for phase in car_phases
        }
    if charger_idle:
        car_delivered_a = {phase: (None if value is None else 0.0) for phase, value in car_delivered_a.items()}

    phase_cap_a: dict[PhaseName, float | None] | None = None
    if site.config.get("measurement_mode") == MEASUREMENT_MODE_DIRECT:
        total_w, _state = site.grid_total_reading()
        signed_grid_w: dict[PhaseName, float | None] = _split_total(total_w, car_phases)
        nominal_v = nominal_phase_voltage_v(
            stored_voltage_between_phases_v(site.config), len(car_phases)
        )
        voltage_v: dict[PhaseName, float | None] = {phase: nominal_v for phase in PHASES}
        phase_cap_a = _observation_caps(site, charger_entry_id, car_delivered_a, phase_unknown=phase_unknown)
    else:
        site_phases = _site_phases(site)
        # A phase the site does not have (a single-phase site's L2 and L3) carries nothing.
        signed_grid_w = {
            phase: _liveness_gated(
                result.phase_liveness, result.phase_signed_active_power_diagnostic_w, phase
            )
            if phase in site_phases
            else 0.0
            for phase in PHASES
        }
        voltage_v = {
            phase: _liveness_gated(result.phase_liveness, result.phase_voltage_v, phase)
            for phase in PHASES
        }
        if phase_unknown:
            # Which phase the car is on is unknown: the mean of the phases that read.
            known = [value for value in voltage_v.values() if value is not None]
            voltage_v = {**voltage_v, STAND_IN_PHASE: sum(known) / len(known) if known else None}
        if _fuse_limit_a(site) is not None:
            # The per-phase power nets the sun on every phase, so a single-phase car on a phase the sun does not
            # cover could otherwise be asked for more than its phase's fuse carries; with load balancing off
            # nothing else would lower it.
            phase_cap_a = _observation_caps(site, charger_entry_id, car_delivered_a, phase_unknown=phase_unknown)

    battery_w, battery_configured = _battery_reading(site)

    return SolarObservation(
        now=now,
        signed_grid_w=signed_grid_w,
        voltage_v=voltage_v,
        car_delivered_a=car_delivered_a,
        battery_w=battery_w,
        car_phases=car_phases,
        battery_configured=battery_configured,
        phase_cap_a=phase_cap_a,
    )


def _battery_reading(site: SiteCapacityController) -> tuple[float | None, bool]:
    """The battery's power (positive = charging), usable only when live by solar's age limit, and whether an
    aggregate entity is configured at all."""
    battery_reading = site.battery_aggregate_power()
    if battery_reading is None:
        return None, False
    if site.solar_accepts(battery_reading, site.battery_entity_ids()):
        return battery_reading.value, True
    return None, True


def site_net_grid_w(site: SiteCapacityController) -> float | None:
    """The site's net grid power (positive = import) on solar's basis: a direct site's total grid power (unknown
    unless fresh), a derived site's signed power summed over every phase it has, each live (`_liveness_gated`)."""
    if site.config.get("measurement_mode") == MEASUREMENT_MODE_DIRECT:
        return site.grid_total_reading()[0]
    result = site.result
    phases = [
        _liveness_gated(result.phase_liveness, result.phase_signed_active_power_diagnostic_w, phase)
        for phase in _site_phases(site)
    ]
    if any(value is None for value in phases):
        return None
    return sum(phases)  # type: ignore[arg-type]


def _charger_idle(controller: ChargingController) -> bool:
    """Whether the charger is not charging: no Start on its way, and neither its charging state nor its
    connection says charging. Its measured current then is a leftover (`_build_observation`)."""
    if controller.start_pending or controller.charging:
        return False
    return controller.connection()[0] != CHARGING


#: Connection states in which a charger draws nothing: no car, a car waiting, paused or done.
NOT_DRAWING_CONNECTIONS: Final = frozenset({DISCONNECTED, CONNECTED, PAUSED, FINISHED})


def _source_state_current_a(hass: HomeAssistant, site: SiteCapacityController, charger_entry_id: str) -> float | None:
    """The current (A) the entity that carries a charger's phases as attributes reads in its own state, `None`
    without one or unreadable."""
    source = source_from_dict(_wiring(site, charger_entry_id).get(CONF_MEASURED_CURRENT_SOURCE))
    if source is None or source.kind != "attributes" or not source.entity_id:
        return None
    state = hass.states.get(source.entity_id)
    if state is None:
        return None
    value, _problem = classify_current(
        state.state, state.attributes.get("unit_of_measurement"), signed=source.signed_current
    )
    return value


def _source_state_reads_zero(hass: HomeAssistant, site: SiteCapacityController, charger_entry_id: str) -> bool:
    """Whether the entity that carries a charger's phases as attributes reads no current in its own state. An OCPP
    charger reports its phases only while it charges: idle after a restart its current sensor reads 0 A with no
    L1/L2/L3 attributes at all (the owner's HALO, 2026-11-13)."""
    value = _source_state_current_a(hass, site, charger_entry_id)
    return value is not None and value < ZERO_CURRENT_A


def _evidently_not_drawing(hass: HomeAssistant, site: SiteCapacityController, charger_entry_id: str,
                           controller: ChargingController) -> bool:
    """Whether a charger whose phases cannot be read is plainly not drawing: no Start on its way, not charging by its
    own status, and either its connection says no car, waiting, paused or done, or (OCPP only) its current entity's
    own state reads no current. Only OCPP is known to report a total over all phases in that state; another
    integration's state may be one phase or the neutral. A charger that may be drawing stays unknown."""
    if not _charger_idle(controller):
        return False
    if controller.connection()[0] in NOT_DRAWING_CONNECTIONS:
        return True
    return controller.ocpp_target is not None and _source_state_reads_zero(hass, site, charger_entry_id)


def site_car_w(
    hass: HomeAssistant,
    site: SiteCapacityController,
    *,
    unread_as_zero: bool = False,
    idle_unread_as_zero: bool = False,
    own_power: bool = False,
) -> float | None:
    """What every member charger draws now (W), as solar reads it: an idle one nothing. A charger whose draw cannot
    be read counts as nothing with `unread_as_zero`, else makes the sum unknown (`None`), unless it is plainly not
    drawing (`_evidently_not_drawing`), or was last read not drawing before its entities dropped off
    (`_held_idle_draw`): that counts as nothing with `idle_unread_as_zero`, which is for what only measures (the hour
    tracker, the Now tab and the house figures built on them). It is off by default, so a caller that steers
    chargers, like the import target's house figure, keeps a charger it cannot read unknown. A charger the site reads no
    current for is read by its own power sensor with `idle_unread_as_zero`, or with `own_power` alone (the import
    target: a reading, never a guess that it is idle, and none from before SpotNav's last stop of the charger)."""
    car_w = 0.0
    for charger_entry_id in site.config.get(CONF_CHARGER_ENTRY_IDS) or []:
        controller = controller_for(hass, charger_entry_id)
        if controller is None:
            continue
        drawn = charger_draw_w(
            hass, site, charger_entry_id, controller, idle_unread_as_zero=idle_unread_as_zero, own_power=own_power
        )
        if drawn is None and not unread_as_zero:
            return None
        car_w += drawn or 0.0
    return car_w


def charger_draw_w(
    hass: HomeAssistant,
    site: SiteCapacityController,
    charger_entry_id: str,
    controller: Any,
    *,
    idle_unread_as_zero: bool = False,
    own_power: bool = False,
) -> float | None:
    """What one member charger draws now (W), as `site_car_w` reads it; `None` when it cannot be read."""
    observation = _build_observation(
        site,
        charger_entry_id,
        now=0.0,
        effective_phases=effective_phases(hass, charger_entry_id),
        charger_idle=_charger_idle(controller),
        forced_one_phase=controller.switched_phases == 1,
    )
    drawn = car_draw_w(observation)
    if drawn is None and (idle_unread_as_zero or own_power):
        # The import target steers chargers: a reading from before SpotNav's last stop of the charger (a zappi's CT
        # until its cloud's next poll) is the charge that stop ended, not what it draws now. What only measures keeps it.
        drawn = _own_power_draw_w(hass, site, controller, after_stop=own_power and not idle_unread_as_zero)
    if not idle_unread_as_zero:
        return drawn
    if drawn is None and _evidently_not_drawing(hass, site, charger_entry_id, controller):
        drawn = 0.0
    source_a = None if drawn is not None else _source_state_current_a(hass, site, charger_entry_id)
    return _held_idle_draw(
        controller,
        drawn,
        reads_current=source_a is not None and source_a >= ZERO_CURRENT_A,
        grid_w=None if drawn is not None else site_net_grid_w(site),
    )


def _own_power_draw_w(
    hass: HomeAssistant, site: SiteCapacityController, controller: Any, *, after_stop: bool = False
) -> float | None:
    """What a charger's own power sensor reads it drawing now (W): its smart plug's, else its integration's (a zappi's
    CT power, `PlatformProfile.energy_power_keys`); `None` without one or without a fresh reading (a charger's own
    sensor stands for one poll of its cloud, `power_max_age_s`). Read only where the site reads no current for the
    charger, and only as a measurement (`idle_unread_as_zero`, `own_power`): the house figures and the import target's
    house, never load balancing. `after_stop` (the import target): a reading reported no later than SpotNav's last
    stop of the charger is none (unknown until the next one), so a charge that stop ended is not read as the car's
    draw and the house as that much lower."""
    plug = getattr(controller, "power_entity_id", None)
    own = getattr(controller, "own_power_entity_id", None)
    entity_id = plug if isinstance(plug, str) and plug else own if isinstance(own, str) and own else None
    if entity_id is None:
        return None
    if after_stop:
        command = getattr(controller, "last_switch_command", None)
        state = hass.states.get(entity_id)
        if (
            isinstance(command, tuple)
            and command[0] == "off"
            and state is not None
            and state.last_reported <= command[1]
        ):
            return None
    max_age_s = float(site.config.get(CONF_MAX_AGE_S, DEFAULT_MAX_AGE_S))
    return charger_power_w(
        hass, controller, entity_id, dt_util.utcnow(), power_max_age_s(max_age_s, smart_plug=entity_id == plug)
    )


#: A charger last seen not drawing that then cannot be read at all (its entities unavailable) counts as nothing for
#: at most this long, where only measuring asks for it (`idle_unread_as_zero`).
IDLE_UNREAD_HOLD_S: Final = 1800.0
#: The hold ends early once the site's net grid import has risen this much (W) since the charger was first read
#: away: about a car on one phase at 6 A, which a charger charging on its own while away from Home Assistant draws.
IDLE_UNREAD_JUMP_W: Final = 1400.0


def _held_idle_draw(
    controller: Any,
    drawn: float | None,
    *,
    reads_current: bool = False,
    now: float | None = None,
    grid_w: float | None = None,
) -> float | None:
    """`drawn` (W), else nothing for a charger last seen not drawing within `IDLE_UNREAD_HOLD_S`.

    An OCPP charger with no car may drop off and back many times an hour (a real site, 2026-11-26: about 16 times an
    hour overnight); while it is away its status and current are unavailable, so nothing says it is idle, and each
    dropout left the hour tracker a gap and the house without a figure for the hour. Its last reading said it drew
    nothing, and a charger away from Home Assistant is not started by SpotNav, so it still counts as nothing. One
    seen drawing (or charging, or a Start on its way) when it dropped stays unknown, as one that has been away for
    longer than the hold, or one whose current entity reads a current (`reads_current`). The hold also ends once the
    site's net grid power (`grid_w`) has risen by more than `IDLE_UNREAD_JUMP_W` from what it read when the charger
    was first read away (a charger may start a car on its own, offline): it is then unknown until read again. The
    moment it was last seen not drawing, and that grid reading, are kept on its controller."""
    moment = time.monotonic() if now is None else now
    if drawn is not None:
        controller.idle_seen_at = moment if drawn <= 0.0 and _charger_idle(controller) else None
        controller.idle_unread_grid_w = None
        return drawn
    if reads_current or not _charger_idle(controller):
        controller.idle_seen_at = None
        controller.idle_unread_grid_w = None
        return None
    seen = getattr(controller, "idle_seen_at", None)
    if isinstance(seen, (int, float)) and not isinstance(seen, bool) and 0.0 <= moment - seen <= IDLE_UNREAD_HOLD_S:
        baseline = getattr(controller, "idle_unread_grid_w", None)
        if baseline is None:
            controller.idle_unread_grid_w = grid_w
        elif grid_w is not None and grid_w - baseline > IDLE_UNREAD_JUMP_W:
            controller.idle_seen_at = None
            controller.idle_unread_grid_w = None
            return None
        return 0.0
    return None


def site_solar_surplus(hass: HomeAssistant, site: SiteCapacityController) -> SiteSurplus | None:
    """What a car could take from the sun at the site now (`site_surplus`), whatever its chargers' strategies:
    the net grid power and the battery as solar reads them, and what every member charger draws (an idle one
    nothing, one whose draw cannot be read nothing either). `None` without a usable grid reading or with a
    configured battery that cannot be read."""
    net_grid_w = site_net_grid_w(site)
    if net_grid_w is None:
        return None
    battery_w, battery_configured = _battery_reading(site)
    car_w = site_car_w(hass, site, unread_as_zero=True) or 0.0
    return site_surplus(
        net_grid_w=net_grid_w,
        car_w=car_w,
        battery_w=battery_w,
        battery_configured=battery_configured,
        priority=solar_priority(site.config),
    )


def _source_entity(source_data: Any, phases: tuple[PhaseName, ...]) -> str | None:
    """The entity a measured-current source reads the charger's phases from (its first one)."""
    source = source_from_dict(source_data)
    if source is None:
        return None
    if source.entity_id:
        return source.entity_id
    entity_ids = source.entity_ids or {}
    for phase in (*phases, *PHASES):
        if entity_ids.get(phase):
            return entity_ids[phase]
    return None


def solar_basis(
    site: SiteCapacityController, charger_entry_id: str, observation: SolarObservation
) -> SolarBasis:
    """`SolarBasis` for one charger's observation."""
    problem: str | None = None
    problem_entity: str | None = None
    incomplete: tuple[str, ...] = ()
    direct = site.config.get("measurement_mode") == MEASUREMENT_MODE_DIRECT
    if direct:
        total_w, state = site.grid_total_reading()
        if state == "not_configured":
            problem = "grid_power_not_set"
        elif total_w is None:
            problem = "grid_power_unreadable"
            source = grid_power_source_from_dict(site.config.get(CONF_GRID_POWER_SOURCE))
            problem_entity = None if source is None else source.power
        else:
            measurement = site.measurement_problem
            if measurement is not None:
                incomplete = tuple(item.phase for item in measurement.phases)
    if problem is None and observation.battery_configured and observation.battery_w is None:
        problem = "battery_unreadable"
        problem_entity = site.config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY)
    charger_current: str | None = None
    charger_current_entity: str | None = None
    if any(observation.car_delivered_a.get(phase) is None for phase in observation.car_phases):
        source_data = _wiring(site, charger_entry_id).get(CONF_MEASURED_CURRENT_SOURCE)
        if site.charger_measured_current(charger_entry_id) is None:
            charger_current = "not_set"
        else:
            charger_current = "unreadable"
            charger_current_entity = _source_entity(source_data, observation.car_phases)
    return SolarBasis(
        problem=problem,
        problem_entity=problem_entity,
        charger_current=charger_current,
        charger_current_entity=charger_current_entity,
        site_incomplete_phases=incomplete,
    )


def _adopt_running(solar: SolarController, *, now: float) -> None:
    """Seed a fresh `SolarController` as already `on`, because the charger is already charging under
    solar (a restart found it mid-charge, or a manual Start left it running): adopt it rather than stop
    it, so a restart does not cycle the contactor. `min_on_s` and `stale_grace_s` behave as if it had
    started under this coordinator.
    """
    solar.adopt(now)


def _paused_state(site: SiteCapacityController) -> SolarExecutionState:
    """The `SolarExecutionState` while Auto is paused (a person's Start or Stop pauses it for the plug-in):
    no verdict was computed."""
    return SolarExecutionState(
        state="off",
        action="hold",
        reason="paused",
        requested_a=None,
        net_grid_w=None,
        export_w=None,
        car_w=None,
        battery_w=None,
        available_w=None,
        available_a=None,
        priority_effective=None,
        active_control_active=bool(site.config.get(CONF_ACTIVE_CONTROL_ENABLED, False)),
    )


def _satisfied_state(site: SiteCapacityController) -> SolarExecutionState:
    """The `SolarExecutionState` a hybrid charger reports while its need is satisfied: no
    verdict was computed, so verdict-shaped fields read as inert "off, holding" and
    `satisfied` tells the two apart.
    """
    return SolarExecutionState(
        state="off",
        action="hold",
        reason="hybrid_satisfied",
        requested_a=None,
        net_grid_w=None,
        export_w=None,
        car_w=None,
        battery_w=None,
        available_w=None,
        available_a=None,
        priority_effective=None,
        active_control_active=bool(site.config.get(CONF_ACTIVE_CONTROL_ENABLED, False)),
        held_by_plan=False,
        satisfied=True,
    )


class SolarExecutionCoordinator:
    """One instance per charger, driven by its site's recompute notifications.

    Holds the pure `SolarController` (rebuilt when the site changes or the strategy leaves and returns
    to `solar`), the site subscription, and the latest `SolarExecutionState`. Every charger action is
    delegated to `AutoExecutor`; this class only computes a verdict and asks for it to be carried out.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        charger_entry_id: str,
        controller: ChargingController,
        executor: AutoExecutor,
        store: AutoSettingsStore,
        *,
        now: Callable[[], float] = time.monotonic,
    ) -> None:
        self._hass = hass
        self._charger_entry_id = charger_entry_id
        self._controller = controller
        self._executor = executor
        self._store = store
        self._now = now
        # When this coordinator first evaluated, for the start-up grace of the missing-measurement
        # warning (set on that first evaluation so an injected clock is the one it reads).
        self._born_at: float | None = None
        # When this coordinator first evaluated with the charger's saved state back: a charge the charger
        # began by itself waits this long for a usable reading after a restart (`_take_over`).
        self._first_evaluated_at: float | None = None
        self._solar: SolarController | None = None
        self._site: SiteCapacityController | None = None
        self._site_unsub: Callable[[], None] | None = None
        self._state: SolarExecutionState | None = None
        self._logged: tuple[Any, ...] | None = None
        # The missing-measurement warning is said once per coordinator, not on every blind transition.
        self._warned_missing = False
        # Previous tick's `held_by_plan`, so the handoff is logged once per transition.
        self._logged_held_by_plan: bool | None = None
        # Same, for the satisfied transition.
        self._logged_satisfied: bool | None = None
        # Whether the charge solar runs is one the charger began by itself and solar took over
        # (`_take_over`): leaving solar does not stop it, as it never stopped a charge it did not start.
        self._took_over = False
        # The watch on the charge solar runs (`_watch_charge`): whether its charge control was seen on, since
        # when the car has drawn nothing with it on, since when it has drawn, and since when a start no longer
        # pending has not been taken (`_unseen_since`). Then what a charge the car ended was ended at
        # (`_ended_context`): the plug-in, its state of charge, its limit and the target.
        self._seen_control_on = False
        self._idle_since: float | None = None
        # The last start of the charge in the car seen (`ChargingController.car_start_at`): a new one begins the car's
        # idle clock again (`_watch_charge`).
        self._car_start_seen: datetime | None = None
        self._unseen_since: float | None = None
        self._drawing_since: float | None = None
        self._ended_context: tuple[datetime | None, float | None, float | None, float | None] | None = None
        # Bounded log of what solar decided for this charger, newest last (`decision_log`): only changes and
        # actions, never an unchanged hold. `_decision_signature` is the last entry's (state, action, reason,
        # held by plan), `_decision_state` its state, `_strategy` the strategy of the evaluation running.
        self._decision_log: deque[dict[str, Any]] = deque(maxlen=SOLAR_DECISION_LOG_LENGTH)
        self._decision_signature: tuple[Any, ...] | None = None
        self._decision_state: str | None = None
        # Who also keeps each entry (the debug bundle's plug-ins, `debug_day.py`), which outlives a restart.
        self.decision_listener: Callable[[dict[str, Any]], None] | None = None
        self._strategy: str | None = None
        # Coalescing guard: `_on_site_update` fires often, but an evaluation awaits
        # `AutoExecutor`'s lock and `SolarController` is not reentrant, so a trigger arriving mid-
        # evaluation is dropped; the next site recompute retries. A re-render another coordinator asks
        # for (`SiteCapacityController.rerendering`) is no trigger at all.
        self._evaluating = False
        # A stop of solar's charge that did not go out (the charger's control did not take it): tried again
        # every tick until the charger is seen off (`_retry_owed_stop`).
        self._stop_owed = False
        # The sun's own current write (`_write_own_current`): the amps last in effect on the charger by the sun's
        # start or write, and when the last write was tried (this coordinator's clock).
        self._written_a: int | float | None = None
        self._written_at: float | None = None
        # The charger's plug-in this coordinator last saw (`ChargingController.plug_in_generation`): a new one gives
        # the solar controller the whole phase-switch budget again.
        self._phase_generation: int | None = None
        # The car the stored target last resolved to (`_target_vehicle_id`): the settings it resolved from (revision,
        # stored car, the charger's cars), when (this coordinator's clock) and the car.
        self._target_vehicle: tuple[tuple[Any, ...], float, str | None] | None = None

    @property
    def state(self) -> SolarExecutionState | None:
        return self._state

    def carries_past_window(self) -> bool:
        """Whether the sun carries the charge past a plan window's end, so the window's stop is not sent
        (`ChargingController.set_end_window_guard`): its state is `on` or `disarming`. Handed to the charger's own
        solar regulation that state is `on` whatever the surplus, so there it carries the charge only while hybrid
        still wants the sun: with the need met the window's end stops the charge as ever (a stop that a charger which
        has learnt to rest takes as a rest in its own mode, `ChargingController._stop_locked`)."""
        state = self._state
        if state is None or state.state not in ("on", "disarming"):
            return False
        if state.reason in OWN_REGULATION_REASONS:
            return not self._hybrid_stands_down(self._store.settings(self._charger_entry_id).strategy)
        return True

    def own_solar_allowed(self) -> bool:
        """The site's say on the sun handed to the charger (`ChargingController.set_own_solar_gate`): on a site with
        a solar source, and not beside a home battery, which would take the same surplus by its own reckoning. Read
        from the site's entry each time, so a battery added later takes it out of effect."""
        site = site_for_charger(self._hass, self._charger_entry_id)
        if site is None or home_battery_configured(site.data):
            return False
        return solar_capability(site.data.get(CONF_MEASUREMENT_MODE), site.data.get(CONF_GRID_POWER_SOURCE)).capable

    def sun_keeps_charge(self) -> bool:
        """Whether the sun's rules keep the charge that runs now, for a strategy change to `solar` that would
        otherwise stop it (`AutoExecutor._sun_keeps_charge`). Read without side effects on what this coordinator
        decides. The rule for a charge that runs decides on the reading the site has now
        (`SolarController.keeps_running`: the surplus at or above the stop level, the battery-credit back-off
        counted); running beside the plan (hybrid) its own state must be `on` as well, never `disarming` (a charge it
        adopted inside a window with no surplus goes there, and would run on the grid for its minimum on time)."""
        site = self._site
        controller = self._controller
        if site is None or not controller.restored or not controller.charge_control_on:
            return False
        state = self._state
        if state is not None and (self._solar is None or state.state != "on"):
            # Arming, off, or already disarming (a charge it adopted with no surplus behind it): not the sun's to keep.
            return False
        # Whatever state it has, the reading at hand decides: a state adopted from a running charge says nothing
        # about the surplus.
        solar = SolarController(self._solar_config(site))
        now = self._now()
        until, next_s = controller.solar_credit_backoff
        remaining = None if until is None else (until - dt_util.utcnow()).total_seconds()
        solar.seed_credit_backoff(now, remaining, next_s)
        return solar.keeps_running(self._observation(site, now))

    def async_start(self) -> None:
        """(Re)subscribe to this charger's site and evaluate once immediately.

        Idempotent; always rebinds to whatever `site_controller_for_charger` finds now. Config entries load
        in no guaranteed order, so a charger commonly sets up before its site: the site's setup rebinds
        member chargers afterwards, which also picks up a site reload that built a fresh controller. No
        site yet is not an error; `site_supports_solar` tells "will never run" from "not wired up yet".
        """
        self.async_stop()
        site = site_controller_for_charger(self._hass, self._charger_entry_id)
        self._site = site
        if site is None:
            return
        self._site_unsub = site.add_listener(self._on_site_update)
        self._on_site_update()

    def async_stop(self) -> None:
        """Drop the subscription. Never touches the charger."""
        if self._site_unsub is not None:
            self._site_unsub()
            self._site_unsub = None
        self._site = None

    def release_site(self, site: SiteCapacityController) -> None:
        """`site` shuts down (unloaded, disabled, deleted, reloaded): drop it if it is the one bound, so nothing reads
        its readings frozen at shutdown. A site set up again rebinds (`async_rebind_solar_execution`)."""
        if self._site is site:
            self.async_stop()

    @callback
    def _on_site_update(self) -> None:
        site = self._site
        if self._evaluating or (site is not None and site.rerendering):
            # Busy, or a coordinator's re-render of the site (no new reading): the next recompute decides.
            return
        self._evaluating = True
        self._hass.async_create_task(self._async_evaluate_guarded())

    async def _async_evaluate_guarded(self) -> None:
        try:
            await self._async_evaluate()
        except Exception as err:  # noqa: BLE001 - a tick's failure is logged; the next tick decides again
            _LOGGER.warning(
                "%s charger %s: evaluating solar failed: %s",
                SOLAR_SURPLUS_LOG_TOKEN,
                self._charger_entry_id,
                type(err).__name__,
            )
        finally:
            self._evaluating = False

    async def _retry_owed_stop(self) -> None:
        """Send again a stop of solar's charge that did not go out, until the charger is seen off. Only while
        the charge is still solar's (`charge_origin`): a person's Start or a plan's charge is not solar's to
        stop."""
        if not self._stop_owed:
            return
        controller = self._controller
        if controller.charge_origin != "solar" or not controller.charge_control_on:
            self._stop_owed = False
            return
        if await self._executor.async_solar_stop():
            self._stop_owed = False

    async def _adopt_solar_charge(self, site: SiteCapacityController, solar: SolarController) -> bool:
        """A charge of solar's own that solar is not running (a start load balancing held back as solar's,
        which its regulator resumed later, perhaps long after the sun went): solar takes it back and decides
        it at once on this reading, as a take-over (`SolarController.take_over`): no `min_on_s`, since solar
        did not start it now. A surplus that covers the start minimum keeps it at that minimum; anything
        less, or no usable reading, stops it now. Returns whether it decided this tick."""
        controller = self._controller
        if (
            solar.running
            or self._stop_owed
            or controller.charge_origin != "solar"
            or not controller.charging
            or controller.start_pending
        ):
            return False
        now = self._now()
        started_at = self._first_evaluated_at
        starting_up = started_at is not None and now - started_at < MEASUREMENT_WARNING_GRACE_S
        observation = self._observation(site, now)
        verdict = solar.take_over(observation, wait_for_reading=starting_up)
        basis = solar_basis(site, self._charger_entry_id, observation)
        if verdict.action == "hold":
            self._update_state(verdict, site, basis=basis)
            self._log_transition(verdict)
            self._record_verdict(verdict, held_by_plan=False)
            return True
        _LOGGER.info(
            "%s charger %s: a charge of solar's own runs (resumed by load balancing); solar %s",
            SOLAR_SURPLUS_LOG_TOKEN,
            self._charger_entry_id,
            "stops it now" if verdict.action == "stop" else "runs it again on the surplus",
        )
        verdict = await self._apply_verdict(verdict)
        self._update_state(verdict, site, basis=basis)
        self._log_transition(verdict)
        self._record_verdict(verdict, held_by_plan=False)
        return True

    async def _async_evaluate(self) -> None:
        site = self._site
        if site is None or not self._controller.restored:
            # Before the charger's saved state is back, who started a charge and a person's Stop are
            # unknown: nothing is decided on them (the site's next recompute evaluates again).
            return
        if self._first_evaluated_at is None:
            self._first_evaluated_at = self._now()
        # A phase switch's read-back: confirmed, given up, or (at a restart) what the charger is set to.
        self._controller.reconcile_phases()
        self._follow_plug_in()
        await self._retry_owed_stop()
        settings = self._store.settings(self._charger_entry_id)
        if settings.strategy in (STRATEGY_SOLAR, STRATEGY_HYBRID):
            self._strategy = settings.strategy
        if settings.strategy not in (STRATEGY_SOLAR, STRATEGY_HYBRID):
            # Neither solar nor hybrid: go dormant; the active strategy owns the charger.
            if (
                self._state is not None
                and self._state.state in ("on", "disarming")
                and not self._state.held_by_plan
                and not self._took_over
            ):
                # Solar itself was driving this charge (never while `held_by_plan`, when a plan window
                # was running it, nor a charge the charger began by itself that solar took over). One a plan window
                # open now has taken over is the plan's (`AutoExecutor.async_solar_leave`).
                if not await self._executor.async_solar_leave():
                    self._stop_owed = True
                if self._controller.charge_origin == "plan_window":
                    self._record_decision(state="off", action="hold", reason="handed_to_plan")
                else:
                    self._record_decision(state="off", action="stop", reason="strategy_left")
            elif self._state is not None:
                self._record_decision(state="off", action="hold", reason="strategy_left")
            self._solar = None
            self._took_over = False
            self._state = None
            site.notify_solar_surplus_changed()
            return
        if self._hybrid_stands_down(settings.strategy):
            # Hybrid stops at the target: the need is met (`plan_hybrid`'s `satisfied`), and running on
            # surplus would take `car_first` sun from the house battery or spend evening grid energy nobody
            # asked for. Only a car below its own known limit is filled on by the sun (`_sun_fill_limit`).
            if (
                self._state is not None
                and self._state.state in ("on", "disarming")
                and not self._state.held_by_plan
            ):
                if not await self._executor.async_solar_stop():
                    self._stop_owed = True
                self._record_decision(state="off", action="stop", reason="hybrid_satisfied")
            else:
                self._record_decision(state="off", action="hold", reason="hybrid_satisfied")
            self._solar = None
            self._took_over = False
            self._state = _satisfied_state(site)
            self._log_hybrid_satisfied(True)
            await self._async_recalculate_hybrid_preview()
            site.notify_solar_surplus_changed()
            return
        if settings.strategy == STRATEGY_HYBRID:
            self._log_hybrid_satisfied(False)
        held_by_plan = settings.strategy == STRATEGY_HYBRID and self._controller.plan_window_active_now
        # The car's minimum charge level runs the charge (`min_soc_floor.py`): the sun observes and acts on nothing,
        # as beside a plan window, until the floor hands the charge over.
        held_by_floor = self._controller.charge_origin == ORIGIN_MIN_SOC
        if pause_blocks_execution(settings):
            # Auto is paused (a person's Start or Stop pauses it for the plug-in): the sun neither starts,
            # stops nor modulates the charger, and takes over nothing. Fresh afterwards: the start delay runs
            # from then, and a charge the car ended is seeded from the charger's record.
            self._solar = None
            self._took_over = False
            self._state = _paused_state(site)
            self._record_decision(state="off", action="hold", reason="paused")
            if settings.strategy == STRATEGY_HYBRID:
                await self._async_recalculate_hybrid_preview()
            site.notify_solar_surplus_changed()
            return

        if self._solar is None:
            self._solar = self._build_controller(site)
        else:
            if self._solar.config != (limits := self._solar_config(site)):
                # A switch-only charger's learned current moved, or the charger's ceiling did (an entity's stated
                # maximum, the amps the person set): the limits follow it, the state is kept.
                self._solar.update_limits(limits)
            if not (held_by_plan or held_by_floor) and self._state is not None and self._state.held_by_plan:
                # A plan window held the charge until now (its end handed it over, or the strategy left the plan):
                # what the sun asked for meanwhile was never written, so its next modulation writes again. A start
                # not taken is timed afresh: the watch did not run meanwhile.
                self._solar.release_request()
                self._unseen_since = None
        if not (held_by_plan or held_by_floor):
            if await self._adopt_solar_charge(site, self._solar):
                # Solar's own charge resumed by load balancing was decided this tick (kept or stopped).
                if settings.strategy == STRATEGY_HYBRID:
                    await self._async_recalculate_hybrid_preview()
                site.notify_solar_surplus_changed()
                return
            self._maybe_clear_ended(self._solar)
            if await self._take_over(site):
                # A charge the charger began by itself was decided this tick (kept, stopped, or waiting
                # for its first reading after a restart).
                if settings.strategy == STRATEGY_HYBRID:
                    await self._async_recalculate_hybrid_preview()
                site.notify_solar_surplus_changed()
                return
            if self._car_unplugged():
                # No car: nothing arms or starts, and a charge the sun ran goes off with nothing to stop.
                observation = self._observation(site, self._now())
                verdict = self._solar.car_absent(observation)
                self._took_over = False
                self._update_state(verdict, site, basis=solar_basis(site, self._charger_entry_id, observation))
                self._log_transition(verdict)
                self._record_verdict(verdict, held_by_plan=False)
                if settings.strategy == STRATEGY_HYBRID:
                    await self._async_recalculate_hybrid_preview()
                site.notify_solar_surplus_changed()
                return
            ended = self._watch_charge(self._solar, self._now())
            if ended is not None:
                # The charge ended without solar: a stop forgets who started it (and ends a charge the car
                # left on); the observation below then decides from `off`.
                await self._apply_verdict(ended)
                self._log_transition(ended)
                self._record_verdict(ended, held_by_plan=False)
        observation = self._observation(site, self._now())
        verdict = self._solar.observe(observation)
        await self._keep_credit_backoff(self._solar)
        await self._keep_ended(self._solar)
        if verdict.action in ("start", "stop") or verdict.state == "off":
            # Solar's own start, or no charge of solar's any more.
            self._took_over = False
        if held_by_plan or held_by_floor:
            # Arbitration: the state machine saw this observation (its timers keep ticking) but its
            # verdict is not carried out while a plan window or the car's minimum charge level owns the charger.
            pass
        else:
            verdict = await self._apply_verdict(verdict)
            await self._write_own_current(site)
        self._update_state(
            verdict,
            site,
            held_by_plan=held_by_plan or held_by_floor,
            basis=solar_basis(site, self._charger_entry_id, observation),
        )
        self._log_transition(verdict)
        self._record_verdict(verdict, held_by_plan=held_by_plan or held_by_floor)
        self._log_hybrid_handoff(held_by_plan)
        if settings.strategy == STRATEGY_HYBRID:
            await self._async_recalculate_hybrid_preview()
        # This method is asynchronous (`_apply_verdict` awaits the executor's lock), so it finishes
        # after the site's own notify already rendered the previous `solar_surplus_snapshot`; this
        # asks the site to render again (see
        # `SiteCapacityController.notify_solar_surplus_changed`).
        site.notify_solar_surplus_changed()

    def _observation(self, site: SiteCapacityController, now: float) -> SolarObservation:
        """This tick's observation for the controller, with the site's priority split and whether a blind
        start may go ahead."""
        observation = _build_observation(
            site,
            self._charger_entry_id,
            now=now,
            effective_phases=effective_phases(self._hass, self._charger_entry_id),
            charger_idle=self._charger_idle(),
            forced_one_phase=self._controller.switched_phases == 1,
        )
        share_adjust_w = self._share_adjust_w(site, observation)
        if share_adjust_w:
            observation = replace(observation, share_adjust_w=share_adjust_w)
        if self._unmeasured_start_allowed(site, now=observation.now):
            observation = replace(observation, unmeasured_start_allowed=True)
        controller = self._controller
        if controller.own_solar_regulation:
            mode = controller.adapter.path.mode()
            observation = replace(
                observation,
                own_regulation_active=None if mode is None else mode == MODE_OWN_SOLAR,
                # Fuse first: the mode load balancing stopped the charger out of is the regulator's to give back.
                balancing_holds=controller.paused_by_balancing
                or controller.balancing_stop_on_its_way
                or controller.safety_gap_running,
            )
            observation = self._with_own_power(site, observation)
        return self._with_phase_inputs(site, observation)

    def _with_own_power(self, site: SiteCapacityController, observation: SolarObservation) -> SolarObservation:
        """The observation with the charger's own power as what the car draws, where the site reads no current for it
        (a zappi's CT power, `_own_power_draw_w`). Only on the charger's own solar regulation, where the sun decides
        nothing from it: it is what the surplus and the session's solar share are reckoned from, a measurement."""
        if car_draw_w(observation) is not None:
            return observation
        own_w = _own_power_draw_w(self._hass, site, self._controller)
        volts = [observation.voltage_v.get(phase) for phase in observation.car_phases]
        if own_w is None or not volts or any(value is None for value in volts):
            return observation
        # Spread evenly: only the sum is read (`car_draw_w`), and which phases a zappi charges on is its own choice.
        each_a = own_w / sum(volts)  # type: ignore[arg-type]
        return replace(observation, car_delivered_a={phase: each_a for phase in observation.car_phases})

    def _with_phase_inputs(self, site: SiteCapacityController, observation: SolarObservation) -> SolarObservation:
        """The observation with what the phase decision reads (module docstring). Switching not allowed, only a
        settle (a charger set back to three for a charge that is not the sun's) is told."""
        controller = self._controller
        settling = controller.phase_switch_settling
        if not controller.phase_switch_allowed() or self._start_only_charging(site):
            return replace(observation, phase_switch_settling=True) if settling else observation
        config = self._solar.config if self._solar is not None else self._solar_config(site)
        one_phase_max_a, three_phase_room = _phase_room(
            site,
            self._charger_entry_id,
            min_current_a=config.min_current_a,
            max_current_a=config.max_current_a,
            forced_one_phase=controller.switched_phases == 1,
        )
        return replace(
            observation,
            phase_switch_allowed=True,
            phases_now=1 if controller.switched_phases == 1 else 3,
            one_phase_max_a=one_phase_max_a,
            three_phase_room=three_phase_room,
            phase_switch_settling=settling,
        )

    def _start_only_charging(self, site: SiteCapacityController) -> bool:
        """A charger whose phases are set only before a start (`PhaseSwitch.start_only`: Easee, NRGkick, Wattpilot) with
        a charge running, or one that may run unseen: no phase decision then, so the charge follows the rules without
        switching. Unseen is a status that cannot be read (`charging_observation` `None`), or a measurement that shows
        the car drawing while the charge control reads off (a switch that does not open the contactor)."""
        controller = self._controller
        switch = controller.adapter.phase_switch
        if switch is None or not switch.start_only:
            return False
        if controller.charging or (self._solar is not None and self._solar.running):
            return True
        if controller.adapter.charging_observation() is None or controller.car_drawing() is True:
            return True
        measured = site.charger_measured_current(self._charger_entry_id)
        if measured is None:
            return False
        for phase in PHASES:
            reading = measured.get(phase)
            if reading.problem is None and isinstance(reading.value, (int, float)) and reading.value >= DRAWING_A:
                return True
        return False

    def _follow_plug_in(self) -> None:
        """A new plug-in on the charger (`plug_in_generation`): the solar controller's switch budget starts afresh. A
        passing reading of no car is no new plug-in."""
        generation = self._controller.plug_in_generation
        if self._phase_generation is not None and generation != self._phase_generation and self._solar is not None:
            self._solar.new_plug_in()
        self._phase_generation = generation

    def _car_unplugged(self) -> bool:
        """Whether the charger says no car is plugged in: its connection `disconnected`, or its status naming no
        vehicle. A charger that cannot say (a plain switch, an unreadable status) is not taken for empty."""
        controller = self._controller
        return controller.connection()[0] == DISCONNECTED or controller.adapter.vehicle_connected() is False

    def _charger_idle(self) -> bool:
        """Whether this charger is not charging (module-level `_charger_idle`)."""
        return _charger_idle(self._controller)

    def _watch_charge(self, solar: SolarController, now: float) -> SolarVerdict | None:
        """The charger's own state against solar's: the verdict that ends a charge solar runs which ended
        without it (module docstring), else `None`. Never while load balancing has paused the charge (its
        regulator resumes it), and a charge control never seen on (a Start not taken yet) ended nothing, unless
        the start was not taken at all (`_start_not_taken`)."""
        controller = self._controller
        if not solar.running:
            self._seen_control_on = False
            self._idle_since = None
            self._drawing_since = None
            self._unseen_since = None
            return None
        if controller.paused_by_balancing:
            return None
        if controller.phase_switch_settling:
            # The charger interrupts the charge for a phase switch: no car ending it, no start not taken.
            self._idle_since = None
            self._unseen_since = None
            return None
        if controller.charge_control_on:
            self._seen_control_on = True
            self._unseen_since = None
            drawing = controller.car_drawing()
            # A charger that says the car is full holds it back for no want of surplus: the car ended the charge.
            held = (controller.held_by_charger or controller.waits_in_own_solar) and not controller.car_full_on_own_solar
            if held or controller.charge_progress_facts().connector_status == SUSPENDED_EVSE:
                # The charger holds the car back, not the car itself.
                drawing = None
            if drawing is True:
                self._idle_since = None
                if self._drawing_since is None:
                    self._drawing_since = now
                if solar.ended is not None and now - self._drawing_since >= CAR_DREW_S:
                    solar.car_drew()
                    self._ended_context = None
                return None
            self._drawing_since = None
            if drawing is None:
                self._idle_since = None
                return None
            car_start_at = controller.car_start_at
            if car_start_at != self._car_start_seen:
                # SpotNav started the charge in the car (`car_start.py`): its idling counts from now.
                self._car_start_seen = car_start_at
                if car_start_at is not None:
                    self._idle_since = None
            if self._idle_since is None:
                self._idle_since = now
            if now - self._idle_since < CAR_IDLE_S:
                return None
            return self._end(solar, now, self._car_cause())
        if not self._seen_control_on:
            return self._start_not_taken(solar, now)
        if controller.start_pending:
            return None
        connection = controller.connection()[0]
        status = controller.charge_progress_facts().connector_status
        if (
            controller.own_solar_regulation
            and connection not in (DISCONNECTED, FINISHED)
            and self._idle_since is None
        ):
            # The control left the charger's own solar mode with the car waiting as before (a command the charger
            # dropped, a stop at the charger): no car ended anything, and the controller selects the mode again
            # at its retry (`SolarConfig.own_regulation_retry_s`).
            return None
        cause: SolarEndCause
        if connection == DISCONNECTED:
            cause = "charger_stopped"
        elif connection == FINISHED or status == SUSPENDED_EV or self._idle_since is not None:
            cause = self._car_cause()
        else:
            cause = "charger_stopped"
        return self._end(solar, now, cause)

    def _start_not_taken(self, solar: SolarController, now: float) -> SolarVerdict | None:
        """A start solar sent that the car never took: the charger answered it (no longer pending) but neither
        charges nor holds the car itself, with a car plugged in, for `CAR_IDLE_S`. Only for a charger whose
        charge control is on only while it charges (no enable switch of its own: Easee's `awaiting_start`); one
        with a switch shows a start taken by the switch, and the car's idling is then watched with it on. The
        car ended it as a car drawing nothing with the control on does (`_car_cause`), so it waits for its
        retry rather than being written currents it does not take."""
        controller = self._controller
        if (
            controller.start_pending
            or controller.adapter.enabled_state() is not None
            or controller.held_by_charger
            or controller.adapter.vehicle_connected() is not True
        ):
            self._unseen_since = None
            return None
        if self._unseen_since is None:
            self._unseen_since = now
        if now - self._unseen_since < CAR_IDLE_S:
            return None
        _LOGGER.info(
            "%s charger %s: the car did not take the start for %.0f s",
            SOLAR_SURPLUS_LOG_TOKEN,
            self._charger_entry_id,
            now - self._unseen_since,
        )
        return self._end(solar, now, self._car_cause())

    def _end(self, solar: SolarController, now: float, cause: SolarEndCause) -> SolarVerdict:
        """Hand the controller a charge that ended without solar, remembering what it ended at."""
        self._seen_control_on = False
        self._idle_since = None
        self._drawing_since = None
        self._unseen_since = None
        self._took_over = False
        self._ended_context = None if cause == "charger_stopped" else self._vehicle_context()
        _LOGGER.info(
            "%s charger %s: the charge ended without solar (%s)",
            SOLAR_SURPLUS_LOG_TOKEN,
            self._charger_entry_id,
            cause,
        )
        return solar.charge_ended(now, cause)

    def _target_vehicle_id(self, settings: AutoSettings) -> str | None:
        """The car the stored target is for (`resolved_target_vehicle_id`), kept for `TARGET_VEHICLE_TTL_S` while the
        settings it resolved from stand: resolving scans the registries, and this is read on nearly every
        evaluation."""
        key = (settings.revision, settings.target.vehicle_id, settings.vehicle_ids)
        now = self._now()
        kept = self._target_vehicle
        if kept is not None and kept[0] == key and 0.0 <= now - kept[1] < TARGET_VEHICLE_TTL_S:
            return kept[2]
        vehicle_id = resolved_target_vehicle_id(self._hass, settings)
        self._target_vehicle = (key, now, vehicle_id)
        return vehicle_id

    def _vehicle_context(self) -> tuple[datetime | None, float | None, float | None, float | None]:
        """What a charge the car ended is ended at: the plug-in, the state of charge, the car's own limit
        and the target (each `None` when unknown)."""
        settings = self._store.settings(self._charger_entry_id)
        vehicle_id = self._target_vehicle_id(settings)
        data = charger_data(self._hass, self._charger_entry_id)
        reading = None if data is None else data.soc_reader.peek(vehicle_id)
        soc = None if reading is None else reading.soc_percent
        limit = self._controller.vehicle_own_limit_percent(vehicle_id)
        return self._controller.plugged_in_at, soc, limit, settings.target.target_percent

    def _car_cause(self) -> SolarEndCause:
        """`vehicle_full` for a car at or above its own limit (100 % when it states none), else
        `car_stopped`."""
        if self._controller.car_full_on_own_solar:
            return "vehicle_full"
        _plugged, soc, limit, _target = self._vehicle_context()
        if soc is not None and soc >= (100.0 if limit is None else limit):
            return "vehicle_full"
        return "car_stopped"

    def _maybe_clear_ended(self, solar: SolarController) -> None:
        """Clear a charge the car ended once it may take one again: plugged in anew (or unplugged), a
        state of charge `SOC_DROP_PCT` lower, or a higher limit or target than it ended at."""
        if solar.ended is None:
            return
        context = self._ended_context
        clear = context is None or self._controller.adapter.vehicle_connected() is False
        if not clear and context is not None:
            plugged, soc, limit, target = context
            now_plugged, now_soc, now_limit, now_target = self._vehicle_context()
            clear = (
                (now_plugged is not None and now_plugged != plugged)
                or (soc is not None and now_soc is not None and now_soc <= soc - SOC_DROP_PCT)
                or (now_limit is not None and now_limit > (100.0 if limit is None else limit))
                or (target is not None and now_target is not None and now_target > target)
            )
        if clear:
            _LOGGER.info(
                "%s charger %s: the car may take a charge again", SOLAR_SURPLUS_LOG_TOKEN, self._charger_entry_id
            )
            solar.clear_ended()
            self._ended_context = None

    def solar_activity(self, site: SiteCapacityController) -> tuple[str, float | None] | None:
        """This charger's solar state on `site` and since when it has been charging, `None` when it takes
        no part (another site, or no solar controller: not on `solar` or `hybrid`)."""
        if self._site is not site or self._solar is None or self._state is None or self._state.held_by_plan:
            return None
        return self._state.state, self._solar.on_since

    def _unmeasured_start_allowed(self, site: SiteCapacityController, *, now: float) -> bool:
        """Whether a blind start (no reading of this charger's own current) may go ahead: no other charger
        on the site is arming, except one after this one in the site's order (it yields to this one), and
        none started under solar less than `TAKES_LESS_GRACE_S` ago (its draw is not in the grid reading
        yet). Two chargers never claim the same export at once."""
        members = list(site.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        if self._charger_entry_id not in members:
            return False
        own_key = charger_order_key(
            site.charger_priority(self._charger_entry_id), members.index(self._charger_entry_id), self._charger_entry_id
        )
        for order, charger_entry_id in enumerate(members):
            if charger_entry_id == self._charger_entry_id:
                continue
            data = charger_data(self._hass, charger_entry_id)
            coordinator = None if data is None else data.solar
            activity = None if coordinator is None else coordinator.solar_activity(site)
            if activity is None:
                continue
            state, on_since = activity
            if state == "arming":
                peer_key = charger_order_key(site.charger_priority(charger_entry_id), order, charger_entry_id)
                peer_measured = coordinator is not None and coordinator.state is not None and (
                    coordinator.state.basis.charger_current is None
                )
                # A peer that reads its own current never yields; a blind one after this one does.
                if peer_measured or peer_key < own_key:
                    return False
            elif state in ("on", "disarming") and (on_since is None or now - on_since < TAKES_LESS_GRACE_S):
                return False
        return True

    def share_member(self, site: SiteCapacityController, *, order: int) -> SolarShareMember | None:
        """This charger's place in its site's surplus split, or `None` when it takes no part: not on
        this site's controller, not on `solar` or `hybrid`, paused, a `hybrid` charger inside a plan
        window or short of nothing, a vehicle known to be unplugged, or no usable reading of its own
        draw. A charger left out is house load to the others.
        """
        if self._site is not site:
            return None
        settings = self._store.settings(self._charger_entry_id)
        if settings.strategy not in (STRATEGY_SOLAR, STRATEGY_HYBRID) or pause_blocks_execution(settings):
            return None
        if settings.strategy == STRATEGY_HYBRID and (
            self._controller.plan_window_active_now or self._hybrid_stands_down(settings.strategy)
        ):
            return None
        if self._car_unplugged():
            return None
        now = self._now()
        observation = _build_observation(
            site,
            self._charger_entry_id,
            now=now,
            effective_phases=effective_phases(self._hass, self._charger_entry_id),
            charger_idle=self._charger_idle(),
            forced_one_phase=self._controller.switched_phases == 1,
        )
        return self._member(site, observation, order=order, now=now)

    def _member(
        self, site: SiteCapacityController, observation: SolarObservation, *, order: int, now: float
    ) -> SolarShareMember | None:
        solar = self._solar
        config = solar.config if solar is not None else self._solar_config(site)
        breakdown = surplus_breakdown(observation, config.priority)
        if breakdown is None:
            return None
        watts_per_a = len(observation.car_phases) * breakdown.mean_voltage_v
        running = solar is not None and solar.running
        takes_less = False
        if (
            running
            and solar is not None
            and solar.last_requested_a is not None
            and solar.on_since is not None
            and now - solar.on_since >= TAKES_LESS_GRACE_S
        ):
            takes_less = breakdown.car_w < (solar.last_requested_a - TAKES_LESS_MARGIN_A) * watts_per_a
        assert config.start_a is not None and config.stop_a is not None
        return SolarShareMember(
            charger_entry_id=self._charger_entry_id,
            priority=site.charger_priority(self._charger_entry_id),
            order=order,
            car_w=breakdown.car_w,
            watts_per_a=watts_per_a,
            running=running,
            start_a=config.start_a,
            stop_a=config.stop_a,
            min_current_a=config.min_current_a,
            max_current_a=config.max_current_a,
            takes_less=takes_less,
        )

    def _share_adjust_w(self, site: SiteCapacityController, observation: SolarObservation) -> float:
        """What the site's priority order moves to or from this charger this tick
        (`SolarObservation.share_adjust_w`); 0.0 when no other charger on the site takes part."""
        own: SolarShareMember | None = None
        members: list[SolarShareMember] = []
        for order, charger_entry_id in enumerate(site.config.get(CONF_CHARGER_ENTRY_IDS) or []):
            if charger_entry_id == self._charger_entry_id:
                own = self._member(site, observation, order=order, now=observation.now)
                member = own
            else:
                data = charger_data(self._hass, charger_entry_id)
                coordinator = None if data is None else data.solar
                member = None if coordinator is None else coordinator.share_member(site, order=order)
            if member is not None:
                members.append(member)
        if own is None or len(members) < 2 or self._solar is None:
            return 0.0
        breakdown = surplus_breakdown(observation, self._solar.config.priority)
        if breakdown is None:
            return 0.0
        return priority_adjust_w(self._charger_entry_id, breakdown.available_w, members)

    def _solar_config(self, site: SiteCapacityController) -> SolarConfig:
        priority = solar_priority(site.config)
        if self._controller.own_solar_regulation:
            # The sun is handed to the charger's own solar regulation (a zappi's Eco+): the charger follows the
            # surplus by itself from its minimum, and the sun's start only selects that mode.
            controller = self._controller
            floor_a = site.charger_min_current_a(self._charger_entry_id)
            ceiling_a = controller.switched_current().amps if controller.is_switch_only else self._solar_ceiling_a()
            own: dict[str, Any] = {"priority": priority, "min_current_a": floor_a, "own_regulation": True}
            own["max_current_a"] = max(floor_a, ceiling_a)
            return SolarConfig(**own)
        if self._controller.is_switch_only:
            # A charger whose current cannot be set draws its whole switched current or nothing: it starts only on a
            # surplus that covers all of it, and stops once the surplus (its own draw added back) stays below that for
            # the stop delay. Nothing is modulated (`current_writer` is nobody).
            switched = self._controller.switched_current().amps
            return SolarConfig(
                priority=priority, min_current_a=switched, max_current_a=switched, start_a=switched, stop_a=switched
            )
        # The charger's minimum: 6 A, or a DC charger's lowest power as a current per phase (2.17 A at 400 V), which
        # the sun starts, holds and stops at (`SiteCapacityController.charger_min_current_a`).
        min_current_a = site.charger_min_current_a(self._charger_entry_id)
        config_kwargs: dict[str, Any] = {"priority": priority, "min_current_a": min_current_a}
        # A charge starts at the charger's own start minimum (a profile may set it above 6 A); once running it may still
        # go down to `min_current_a`.
        start_a = max(min_current_a, self._controller.adapter.min_start_current_a)
        if start_a > min_current_a:
            config_kwargs["start_a"] = start_a
        config_kwargs["max_current_a"] = max(self._solar_ceiling_a(), start_a)
        return SolarConfig(**config_kwargs)

    def _solar_ceiling_a(self) -> float:
        """The most current the sun asks this charger for: the charger's own ceiling
        (`ChargingController.current_range`: the lowest maximum its current entities state, else the everyday
        default, never above `ABSOLUTE_MAX_AMPS`), and no more than the amps the person set for it, the same
        charging current a plan window and Hybrid's plan charge at. Load balancing bounds it further, by the fuse,
        where the sun's request is reckoned (`_phase_room`, the site's regulator). Read on every tick, so a range
        that changes (an entity's `max`, a session limit coming or going) is followed."""
        ceiling = float(min(self._controller.current_range()["max_a"], ABSOLUTE_MAX_AMPS))
        amps = self._store.settings(self._charger_entry_id).amps
        if amps is not None and amps > 0:
            ceiling = min(ceiling, float(amps))
        return ceiling

    async def _take_over(self, site: SiteCapacityController) -> bool:
        """Decide a charge the charger began by itself (at plug-in, say) while solar is not running one,
        on the first usable reading (`SolarController.take_over`): it never had a surplus, so there is no
        cloud to ride out. A surplus that covers the start minimum keeps it as solar's own charge, at the
        start minimum and verified as a start is (no `min_on_s`: solar never started it). Anything less,
        or no usable reading of the site or of the charger's own current, stops it at once, through a
        stop decided again under the executor's lock. Only for `MEASUREMENT_WARNING_GRACE_S` after this
        coordinator first evaluated (a restart: the readings may not be back yet) does a missing reading
        wait instead. A person's Start, a plan window's charge, a top-off and one a person started again
        after a hold or their own Stop are never taken (`ChargingController.self_started_charge`).
        Returns whether it decided this tick.
        """
        solar = self._solar
        if solar is None or solar.running:
            return False
        self._controller.forget_answered_stop()
        if not self._controller.self_started_charge():
            return False
        now = self._now()
        started_at = self._first_evaluated_at
        starting_up = started_at is not None and now - started_at < MEASUREMENT_WARNING_GRACE_S
        observation = self._observation(site, now)
        verdict = solar.take_over(observation, wait_for_reading=starting_up)
        basis = solar_basis(site, self._charger_entry_id, observation)
        if verdict.action == "hold":
            # Waiting for the first reading after a restart: nothing is changed on the charger.
            self._update_state(verdict, site, basis=basis)
            self._log_transition(verdict)
            self._record_verdict(verdict, held_by_plan=False)
            return True
        self._record_decision(state="on", action="take_over", reason="take_over")
        if verdict.action == "stop":
            self._took_over = False
            if not await self._executor.async_solar_take_over_stop():
                # Under the lock it was no longer the charger's own charge to decide (a person's Start, a
                # plan window): left alone, and the next tick decides from there.
                _LOGGER.info(
                    "SpotNav charger %s: a charge the charger began by itself is no longer solar's to stop",
                    self._charger_entry_id,
                )
                return True
            _LOGGER.info(
                "SpotNav charger %s: a charge the charger began by itself is stopped at once (%s)",
                self._charger_entry_id,
                verdict.reason,
            )
        else:
            self._took_over = True
            _LOGGER.info(
                "SpotNav charger %s: a charge the charger began by itself is kept on the sun's surplus",
                self._charger_entry_id,
            )
            verdict = await self._apply_verdict(verdict)
        self._update_state(verdict, site, basis=basis)
        self._log_transition(verdict)
        self._record_verdict(verdict, held_by_plan=False)
        return True

    def _build_controller(self, site: SiteCapacityController) -> SolarController:
        solar = SolarController(self._solar_config(site))
        now = self._now()
        # The battery-credit back-off outlives this instance (a rebuild, a restart): kept on the charger.
        until, next_s = self._controller.solar_credit_backoff
        remaining = None if until is None else (until - dt_util.utcnow()).total_seconds()
        solar.seed_credit_backoff(now, remaining, next_s)
        # So does a charge the car ended by itself, and what it ended at (`_keep_ended`).
        self._seed_ended(solar, now)
        # And the plug-in's phase-switch budget.
        last_switch_at = self._controller.last_phase_switch_at
        solar.seed_phase_switches(
            now,
            self._controller.phase_switches_this_plug_in,
            None if last_switch_at is None else (dt_util.utcnow() - last_switch_at).total_seconds(),
        )
        if self._controller.charging and not self._controller.self_started_charge():
            # A charge found running (a restart, a strategy switch) is adopted, never cycled; one the charger
            # began by itself is not: `_take_over` decides it on its first reading.
            _adopt_running(solar, now=now)
        return solar

    async def _keep_credit_backoff(self, solar: SolarController) -> None:
        """Hand the battery-credit back-off to the charger, which keeps it across a rebuild and a restart."""
        remaining, next_s = solar.credit_backoff(self._now())
        until = None if remaining is None else dt_util.utcnow() + timedelta(seconds=remaining)
        kept_until, kept_next = self._controller.solar_credit_backoff
        if kept_next == next_s and (
            (until is None and kept_until is None)
            or (until is not None and kept_until is not None and abs((until - kept_until).total_seconds()) < 1.0)
        ):
            return
        await self._controller.async_set_solar_credit_backoff(until, next_s)

    def _seed_ended(self, solar: SolarController, now: float) -> None:
        """Restore the wait after a charge the car ended from the charger's saved record (`_keep_ended`).
        Storage is untrusted: a field of the wrong kind reads as absent."""
        record = self._controller.solar_car_ended
        if not isinstance(record, dict):
            return
        cause = record.get("cause")
        retry_at = _parse_aware(record.get("retry_at"))
        remaining = None if retry_at is None else (retry_at - dt_util.utcnow()).total_seconds()
        next_s = _positive_number(record.get("next_retry_s"))
        solar.seed_ended_backoff(
            now, cause if cause in ("vehicle_full", "car_stopped") else None, remaining, next_s
        )
        context = record.get("context")
        if solar.ended is not None and isinstance(context, dict):
            self._ended_context = (
                _parse_aware(context.get("plugged_in_at")),
                _number(context.get("soc_percent")),
                _number(context.get("limit_percent")),
                _number(context.get("target_percent")),
            )
        elif solar.ended is None:
            self._ended_context = None

    async def _keep_ended(self, solar: SolarController) -> None:
        """Hand the wait after a charge the car ended to the charger, which keeps it across a rebuild and a
        restart: why, when a stopped car is tried again, the next retry's length and what it ended at."""
        cause, remaining, next_s = solar.ended_backoff(self._now())
        retry_at = None if remaining is None else dt_util.utcnow() + timedelta(seconds=remaining)
        context = self._ended_context if cause is not None else None
        record: dict[str, Any] | None = {
            "cause": cause,
            "retry_at": None if retry_at is None else retry_at.isoformat(),
            "next_retry_s": next_s,
            "context": None
            if context is None
            else {
                "plugged_in_at": None if context[0] is None else context[0].isoformat(),
                "soc_percent": context[1],
                "limit_percent": context[2],
                "target_percent": context[3],
            },
        }
        if cause is None and next_s == solar.config.ended_retry_s:
            record = None
        kept = self._controller.solar_car_ended
        if _same_ended_record(kept, record):
            return
        await self._controller.async_set_solar_car_ended(record)

    @property
    def decision_log(self) -> list[dict[str, Any]]:
        """A copy of this charger's bounded solar decision log, oldest first: plain values only."""
        return [dict(entry) for entry in self._decision_log]

    def _record_verdict(self, verdict: SolarVerdict, *, held_by_plan: bool) -> None:
        """Log one verdict when it acts or changes something (`_record_decision`)."""
        self._record_decision(
            state=verdict.state,
            action=verdict.action,
            reason=verdict.reason,
            requested_a=verdict.requested_a,
            available_w=verdict.available_w,
            export_w=verdict.export_w,
            battery_w=verdict.battery_w,
            net_grid_w=verdict.net_grid_w,
            car_w=verdict.car_w,
            priority=verdict.priority_effective,
            held_by_plan=held_by_plan,
        )

    def _record_decision(
        self,
        *,
        state: str,
        action: str,
        reason: str,
        requested_a: float | None = None,
        available_w: float | None = None,
        export_w: float | None = None,
        battery_w: float | None = None,
        net_grid_w: float | None = None,
        car_w: float | None = None,
        priority: str | None = None,
        held_by_plan: bool = False,
    ) -> None:
        """Append one entry to the decision log: an action (`start`, `stop`, `set_current`, `take_over`)
        always, a `hold` only when its state, reason or plan hold differs from the last entry. `held_by_plan`
        is a verdict a plan window kept from being carried out: nothing of it reaches the charger, so while the
        plan holds the charge only a change of the sun's state (or of the hold itself) is an entry."""
        signature = (state, action, reason, held_by_plan)
        last = self._decision_signature
        if held_by_plan and last is not None and last[3] and last[0] == state:
            return
        if action == "hold" and signature == last:
            return
        entry: dict[str, Any] = {
            "time": dt_util.utcnow().isoformat(),
            "strategy": self._strategy,
            "from": self._decision_state,
            "to": state,
            "action": action,
            "reason": reason,
            "held_by_plan": held_by_plan,
            "requested_a": requested_a,
            "available_w": available_w,
            "export_w": export_w,
            "battery_w": battery_w,
            "net_grid_w": net_grid_w,
            "car_w": car_w,
            "priority": priority,
        }
        self._decision_log.append(entry)
        listener = self.decision_listener
        if listener is not None:
            try:
                listener(dict(entry))
            except Exception:  # noqa: BLE001 - a diagnostic listener must never disturb a decision
                _LOGGER.debug("The solar decision listener failed", exc_info=True)
        self._decision_signature = signature
        self._decision_state = state

    async def _apply_verdict(self, verdict: SolarVerdict) -> SolarVerdict:
        """Carry out one verdict; returns the verdict that stands. A start that did not go out (refused
        under the executor's lock, held back by load balancing, or not executed by the charger's control)
        leaves solar `off`, as after a charge something else ended: nothing runs, and the next start waits
        its minimum off time."""
        if verdict.action == "start":
            assert verdict.requested_a is not None
            if not await self._set_start_phases(verdict):
                _LOGGER.info(
                    "%s charger %s: the charger could not be set to one phase; solar stays off",
                    SOLAR_SURPLUS_LOG_TOKEN,
                    self._charger_entry_id,
                )
                if self._solar is None:
                    return replace(verdict, action="hold")
                return replace(self._solar.charge_ended(self._now(), "charger_stopped"), action="hold")
            started = await self._executor.async_solar_start(self._amps(verdict.requested_a, running=False))
            if started:
                # The start wrote its own current: the sun's next write is a change from it.
                self._written_a = self._amps(verdict.requested_a, running=False)
                self._written_at = self._now()
            else:
                _LOGGER.info(
                    "%s charger %s: the start did not go out; solar stays off",
                    SOLAR_SURPLUS_LOG_TOKEN,
                    self._charger_entry_id,
                )
                if self._solar is None:
                    return replace(verdict, action="hold")
                return replace(self._solar.charge_ended(self._now(), "charger_stopped"), action="hold")
        elif verdict.action == "stop":
            if not await self._executor.async_solar_stop():
                # Kept pending: the next tick sends it again (`_retry_owed_stop`).
                self._stop_owed = True
        elif verdict.action == "set_current":
            assert verdict.requested_a is not None
            await self._executor.async_solar_set_current(self._amps(verdict.requested_a))
        elif verdict.switch_phases is not None:
            await self._switch_phases(verdict.switch_phases)
        # hold: nothing to do.
        return verdict

    def _amps(self, amps: float, *, running: bool = True) -> int | float:
        """A current the sun asks for, as it is written: whole amps, or the charger's floor where that is not a whole
        ampere (a DC charger's, `util.amps_at_floor`), never truncated below it into a pause. A write to a running
        charge reckons with its running floor (`ChargingController.running_min_current_a`), a start (`running=False`)
        with the start floor."""
        floor = self._controller.running_min_current_a if running else self._controller.min_current_a
        return amps_at_floor(amps, floor)

    def _min_current_a(self) -> float:
        solar = self._solar
        site = self._site
        if solar is not None:
            return solar.config.min_current_a
        return self._controller.min_current_a if site is None else self._solar_config(site).min_current_a

    async def _set_start_phases(self, verdict: SolarVerdict) -> bool:
        """The phases a solar start is made on, set right before it (never while idle "just in case") and only when
        they differ from what the charger is on. `False` when the charge was to start on one phase and the charger
        could not be set to it: the surplus does not carry three."""
        phases = verdict.start_phases
        phases_now = 1 if self._controller.switched_phases == 1 else 3
        if phases is None or phases == phases_now:
            return True
        # A start's phase choice is no switch of the budget: the charge has not begun, so nothing is interrupted.
        switched = await self._executor.async_solar_set_phases(
            phases, min_current_a=self._min_current_a(), counted=False
        )
        return switched or phases == 3

    async def _switch_phases(self, phases: Literal[1, 3]) -> None:
        """A switch of the running charge (`SolarVerdict.switch_phases`): up writes the minimum current first, down is
        the switch alone; the charger interrupts the charge itself, or the charge is stopped around the switch
        (`ChargingController._switch_phases_locked`). One that waits for the charger's pause budget is no switch of
        the plug-in's budget (`SolarController.switch_deferred`)."""
        min_current_a = self._min_current_a()
        switched = await self._executor.async_solar_set_phases(phases, min_current_a=min_current_a)
        deferred = self._controller.take_phase_switch_deferred()
        if not switched and deferred and self._solar is not None:
            self._solar.switch_deferred()
        if switched and phases == 3:
            # The minimum went out before the switch: the sun's next write is a change from it.
            self._written_a = self._amps(min_current_a)
        _LOGGER.info(
            "%s charger %s: switch to %s phase(s) %s",
            SOLAR_SURPLUS_LOG_TOKEN,
            self._charger_entry_id,
            phases,
            "sent" if switched else ("deferred" if deferred else "not sent"),
        )

    def current_writer(self, site: SiteCapacityController) -> str:
        """Who writes the sun's current to this charger (`SolarExecutionState.solar_current_writer`)."""
        if site.active_control_writes(self._charger_entry_id):
            return WRITER_ACTIVE_CONTROL
        return WRITER_SOLAR if self._controller.is_commandable else WRITER_NONE

    async def _write_own_current(self, site: SiteCapacityController) -> None:
        """Write the current the sun asks for where active control does not (module docstring). Only while the sun
        runs the charge, with a stop neither owed nor on its way, on a change from what the sun's start or write put
        on the charger, at most once per `SOLAR_WRITE_INTERVAL_S`, and capped at the amps the person set (none set:
        nothing is written). Refused by the adapter's policy (a rate limit, a paused charger), it is tried again on a
        later tick."""
        solar = self._solar
        if solar is None or not solar.running:
            self._written_a = None
            return
        if solar.last_requested_a is None or self._stop_owed:
            return
        if self.current_writer(site) != WRITER_SOLAR or site.membership_conflicts:
            return
        cap_a = self._store.settings(self._charger_entry_id).amps
        if cap_a is None:
            return
        target = min(self._amps(solar.last_requested_a), cap_a)
        if target == self._written_a:
            return
        now = self._now()
        if self._written_at is not None and now - self._written_at < SOLAR_WRITE_INTERVAL_S:
            return
        self._written_at = now
        outcome = await self._executor.async_solar_write_current(self._amps(solar.last_requested_a), cap_a=cap_a)
        if outcome in IN_EFFECT_OUTCOMES:
            self._written_a = target
        _LOGGER.debug(
            "%s charger %s: the sun's own current write of %s A: %s",
            SOLAR_SURPLUS_LOG_TOKEN,
            self._charger_entry_id,
            target,
            outcome,
        )

    def _update_state(
        self,
        verdict: SolarVerdict,
        site: SiteCapacityController,
        *,
        held_by_plan: bool = False,
        basis: SolarBasis | None = None,
    ) -> None:
        self._state = SolarExecutionState(
            state=verdict.state,
            action=verdict.action,
            reason=verdict.reason,
            requested_a=verdict.requested_a,
            net_grid_w=verdict.net_grid_w,
            export_w=verdict.export_w,
            car_w=verdict.car_w,
            battery_w=verdict.battery_w,
            available_w=verdict.available_w,
            available_a=verdict.available_a,
            priority_effective=verdict.priority_effective,
            active_control_active=bool(site.config.get(CONF_ACTIVE_CONTROL_ENABLED, False)),
            held_by_plan=held_by_plan,
            basis=basis if basis is not None else SolarBasis(),
            retry_at=self._retry_at(),
            solar_current_writer=self.current_writer(site),
            start_a=None if self._solar is None else self._solar.config.start_a,
            sun_fill_limit_percent=self._sun_fill_limit(),
        )

    def _retry_at(self) -> datetime | None:
        """When a car that stopped charging by itself is tried again, on the wall clock."""
        solar = self._solar
        remaining = None if solar is None else solar.retry_in(self._now())
        return None if remaining is None else dt_util.utcnow() + timedelta(seconds=remaining)

    def _log_hybrid_handoff(self, held_by_plan: bool) -> None:
        """INFO, once per real handoff transition, under the token HYBRID."""
        if held_by_plan == self._logged_held_by_plan:
            return
        self._logged_held_by_plan = held_by_plan
        _LOGGER.debug(
            "%s charger %s: %s",
            HYBRID_LOG_TOKEN,
            self._charger_entry_id,
            "an active plan window now owns the charger; solar is held"
            if held_by_plan
            else "no active plan window; solar owns the charger again",
        )

    def _hybrid_satisfied(self) -> bool:
        """Whether the remaining need is already `<= 0` (`plan_hybrid`'s `satisfied`), read from
        the last `HybridChargerState` `auto_controller._compute` published (at most one tick
        behind), never recalculated here.
        """
        data = charger_data(self._hass, self._charger_entry_id)
        state = None if data is None else data.hybrid_state
        return state is not None and state.state == "satisfied"

    def _hybrid_stands_down(self, strategy: str) -> bool:
        """Whether hybrid's sun stands down: its need is met and the sun may not fill the car on past the target
        (`_sun_fill_limit`)."""
        return strategy == STRATEGY_HYBRID and self._hybrid_satisfied() and self._sun_fill_limit() is None

    def _sun_fill_limit(self) -> float | None:
        """The car's own limit while its target is reached and the sun may fill on up to it, else `None`.

        Solar and Hybrid with a target only (not an amount of energy), and under Hybrid only once its need is met
        (`satisfied`): the grid part of a plan stays capped by the target. The rule itself is
        `target_stop.sun_fill_limit_percent`.
        """
        settings = self._store.settings(self._charger_entry_id)
        if settings.strategy not in (STRATEGY_SOLAR, STRATEGY_HYBRID) or settings.driver != DRIVER_TARGET_SOC:
            return None
        if settings.strategy == STRATEGY_HYBRID and not self._hybrid_satisfied():
            return None
        vehicle_id = self._target_vehicle_id(settings)
        data = charger_data(self._hass, self._charger_entry_id)
        return sun_fill_limit_percent(
            target_soc_percent=settings.target.target_percent,
            reading=None if data is None else data.soc_reader.peek(vehicle_id),
            # The car's own limit as it reads: the sun fills to it, never raises it.
            vehicle_max_percent=self._controller.vehicle_own_limit_percent(vehicle_id),
        )

    def _log_hybrid_satisfied(self, satisfied: bool) -> None:
        """INFO, once per real transition, like `_log_hybrid_handoff`."""
        if satisfied == self._logged_satisfied:
            return
        self._logged_satisfied = satisfied
        _LOGGER.debug(
            "%s charger %s: %s",
            HYBRID_LOG_TOKEN,
            self._charger_entry_id,
            "the target is already met; solar stands down"
            if satisfied
            else "the target is no longer met; solar resumes",
        )

    async def _async_recalculate_hybrid_preview(self) -> None:
        """Reuse this coordinator's fast tick to trigger hybrid replanning: nothing else notifies the
        Auto preview when delivered energy or the forecast changes.

        Unconditional: deciding here whether a replan trigger fired would duplicate
        `hybrid_needs_replan`. The recomputation is cheap and the executor skips unchanged plans, so
        recalculating every tick is safe.
        """
        preview = preview_for(self._hass, self._charger_entry_id)
        if preview is not None:
            await preview.async_recalculate()

    def _log_transition(self, verdict: SolarVerdict) -> None:
        """INFO, once per actual change, under the `SOLAR_SURPLUS` token (this runs on every site
        recompute, far more often than the state changes).
        """
        if self._born_at is None:
            self._born_at = self._now()
        signature: tuple[Any, ...] = (verdict.state, verdict.action, verdict.reason)
        # No car: a charger reports no current of its own while it has none to measure (an OCPP connector's
        # current while `Available`). Not said, and not remembered as said: once a car is plugged in with the
        # measurement still missing, it is.
        warn_missing = (
            verdict.reason == "charger_measurement_missing"
            and not self._warned_missing
            and not self._car_unplugged()
        )
        if signature == self._logged and not warn_missing:
            return
        if warn_missing and self._now() - self._born_at < MEASUREMENT_WARNING_GRACE_S:
            # Still starting up: say nothing and remember nothing, so the next tick after the grace
            # warns if the measurement is still missing.
            return
        self._logged = signature
        if warn_missing:
            self._warned_missing = True
            _LOGGER.warning(
                "Solar on charger %s runs blind: the charger's own measured current is missing, so a charge "
                "starts only at the minimum current when the export covers it, and stays there only while "
                "the grid shows no real import (it is stopped when it does). Set the "
                "charger's measured current source in the site wiring.",
                self._charger_entry_id,
            )
        _LOGGER.debug(
            "%s charger %s: state=%s action=%s reason=%s requested_a=%s available_a=%s "
            "available_w=%s net_grid_w=%s car_w=%s battery_w=%s priority=%s",
            SOLAR_SURPLUS_LOG_TOKEN,
            self._charger_entry_id,
            verdict.state,
            verdict.action,
            verdict.reason,
            verdict.requested_a,
            verdict.available_a,
            verdict.available_w,
            verdict.net_grid_w,
            verdict.car_w,
            verdict.battery_w,
            verdict.priority_effective,
        )


def _parse_aware(value: Any) -> datetime | None:
    """An ISO timestamp with a time zone, else `None`."""
    parsed = dt_util.parse_datetime(value) if isinstance(value, str) else None
    return parsed if parsed is not None and parsed.tzinfo is not None else None


def _number(value: Any) -> float | None:
    """A finite JSON number as a float, else `None`."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _positive_number(value: Any) -> float | None:
    number = _number(value)
    return number if number is not None and number > 0 else None


def _same_ended_record(kept: dict[str, Any] | None, record: dict[str, Any] | None) -> bool:
    """Whether two car-ended records say the same, a retry time within a second counting as the same (it
    is recomputed from a monotonic clock on every evaluation)."""
    if kept is None or record is None:
        return kept is record
    if {**kept, "retry_at": None} != {**record, "retry_at": None}:
        return False
    kept_at, new_at = _parse_aware(kept.get("retry_at")), _parse_aware(record.get("retry_at"))
    if kept_at is None or new_at is None:
        return kept_at is None and new_at is None
    return abs((kept_at - new_at).total_seconds()) < 1.0


def async_setup_solar_execution(
    hass: HomeAssistant,
    charger_entry_id: str,
    controller: ChargingController,
    executor: AutoExecutor,
    store: AutoSettingsStore,
) -> SolarExecutionCoordinator:
    """Build and start one charger's `SolarExecutionCoordinator`; the entry stops it on unload.

    Synchronous: `async_start` only subscribes and schedules its first evaluation.
    """
    coordinator = SolarExecutionCoordinator(hass, charger_entry_id, controller, executor, store)
    controller.set_own_solar_gate(coordinator.own_solar_allowed)
    coordinator.async_start()
    return coordinator


def async_rebind_solar_execution(hass: HomeAssistant, charger_entry_ids: list[str]) -> None:
    """(Re)bind every loaded coordinator among `charger_entry_ids` to its site, right now.

    See `SolarExecutionCoordinator.async_start` for why. Ids with no coordinator are skipped.
    """
    for charger_entry_id in charger_entry_ids:
        data = charger_data(hass, charger_entry_id)
        if data is not None and data.solar is not None:
            data.solar.async_start()


def async_unbind_solar_execution(hass: HomeAssistant, site: SiteCapacityController) -> None:
    """Every loaded charger's coordinator bound to `site` lets go of it, as the site shuts down. Every charger, not
    only the site's members now: one taken out of the site may still hold it until its next rebind."""
    for entry in hass.config_entries.async_entries(DOMAIN):
        data = charger_data(hass, entry.entry_id)
        if data is not None and data.solar is not None:
            data.solar.release_site(site)
