"""The controller itself: one site's state and what it is made of, its start, its shutdown and its recompute. What it
does lives in the mixins beside it, each on this one state."""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Callable
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ...const import (
    DOMAIN,
    CONF_CHARGER_ENTRY_IDS,
    CONF_MAIN_FUSE_A,
)
from ..phase_peaks import SitePhasePeaks
from ..decision_recorder import DecisionRecorder
from ..site_history import SiteHistory
from ..demand_tracker import SiteDemand
from ..house_forecast import SiteHouseForecast
from ..sun_review import SiteSunReview
from ..overload_episodes import OverloadEpisodes
from ..fuse_exceeded import FuseExceededWatch
from ...pricing.period_prices import period_price_slots
from ..demand_ceiling import SiteDemandCeiling
from ..shed_order import ShedOrder
from ..import_target import (
    EffectiveTarget,
    HourBudget,
    TargetShare,
)
from ...execution.yield_stepping import YieldStepper
from ...battery.control import BatteryControl
from ...hardware_test import HardwareTest
from ...battery.runtime import BatteryShadow
from ...loads.runtime import SwitchLoadShadow
from ..meter_cadence import ReportCadence
from ..meter_freeze import MeterFreezeWatch
from ..charger_test_hold import ChargerTestHold
from ...heat.control import HeatControl
from ...heat.water_heater_control import WaterHeaterControl
from ...pool.control import PoolSpaControl
from ...heat.zones_control import ZonesControl
from ...pool.runtime import PoolSpaShadow
from ...heat.runtime import HeatShadow
from ..solar_correction_shadow import SiteSolarCorrection
from ..solar_shadow import SiteSolarShadow
from ..battery_probe import BatteryProbe
from ..regulator_damping import RegulatorDamper
from ..step_guard import StepGuard
from ..regulator import (
    DEFAULT_MIN_CONSECUTIVE_CONFIRMATIONS,
    DEFAULT_ZERO_MARGIN_W,
    DirectionClass,
    RegulatorDecision,
)
from ..current_sign import CurrentSignCheck
from ..grid_sign import (
    GridSignCheck,
)
from ..auto_phase import AutoPhaseTracker
from ..site_capacity import (
    PhaseName,
    PHASES,
    SiteCapacityResult,
)
from ..site_membership import find_site_membership_conflicts, SiteMembershipConflict
from .const import _DIRECTION_HISTORY_LENGTH, DECISION_LOG_LENGTH
from .state import RaiseCredit, SiteEvaluation, StartCredit, TargetRisk, UnmeasuredSign
from .decide.overload import DrawnAbove
from .helpers import _home_zone, _log_membership_conflicts, _log_regulator_decisions, _log_transitions, _must_lower
from .life import Life
from .readings import Readings
from .phases import Phases
from .split_phase import SplitPhase
from .inverter_meter import InverterMeter
from .unmeasured_phase import UnmeasuredPhase
from .regulation import Regulation
from .credits import Credits
from .apply import Apply
from .lowering import Lowering
from .measurement_lost import MeasurementLost
from .unread import Unread
from .battery import BatteryRules
from .resume import Resume
from .active_control import ActiveControl
from .stepping import Stepping
from .target import ImportTarget
from .target_release import TargetRelease
from .target_status import TargetStatus
from .sign_check import GridSign
from .switched import Switched
from .house import House
from .diagnostics import Diagnostics

_LOGGER = logging.getLogger(__package__)  # the controller's one logger, whichever of its modules logs


class SiteCapacityController(
    Life, Readings, Phases, SplitPhase, InverterMeter, UnmeasuredPhase, Regulation, Credits, Apply, Lowering, MeasurementLost,
    Unread, BatteryRules, Resume,
    ActiveControl,
    Stepping, ImportTarget, TargetRelease, TargetStatus, GridSign, Switched, House, Diagnostics,
):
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
        # When (`_yield_now`) each switch-only charger was last paused by load balancing: no resume within the
        # short-cycle guard's minimum off time after it (`SWITCH_ONLY_CYCLE`).
        self._switch_paused_at: dict[str, float] = {}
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
        # whether its Repairs issue is raised, and the settings the issue was raised on (by this run or, taken over at
        # a reload, the run before it: `_adopt_phase_conflict_issue`).
        self._phase_conflict_since: float | None = None
        self._phase_conflict_charger: str | None = None
        self._phase_conflict_config: str | None = None
        self._phase_conflict_issue_raised = False
        self._phase_conflict_issue_settings: str | None = None
        # A leg read 120 V (`split_phase.py`): when (`_yield_now`) last, which; Home Assistant's country that holds the
        # site; and what its issue says as raised by this run (`False`: none; `None` until the first judgement).
        self._split_seen_at: float | None = None
        self._split_leg: str | None = None
        self._split_country: str | None = None
        self._split_issue_raised: str | bool | None = None
        # The inverter's own sensors the fuse is read from as the Repairs issue says them (`inverter_meter.py`; empty:
        # none raised; `None` until the first judgement).
        self._inverter_meter_raised: tuple[str, ...] | None = None
        # A line not measured on 230 V between phases (`unmeasured_phase.py`): the sign that holds the site, when
        # (`_yield_now`) one was last seen, whether the held line read live since; a charger's sign waiting out its
        # confirmation (which line, since when); and what its issue says as raised by this run (`False`: none).
        self._unmeasured: UnmeasuredSign | None = None
        self._unmeasured_seen_at: float | None = None
        self._unmeasured_live = False
        self._unmeasured_candidate: str | None = None
        self._unmeasured_since: float | None = None
        self._unmeasured_issue_raised: UnmeasuredSign | bool | None = None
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
        # An overload's lowering a charger's write interval refused, held for its next write within the fuse's rating
        # (`decide.overload.ride_through_fits_a`): until when (epoch seconds) the first hold of that overload waits,
        # per charger. Kept until a pass finds the charger out of the overload, so a hold never runs past one write
        # interval; the timer runs a pass at that end, so the lowering goes out at the first write allowed.
        self._ride_through_until: dict[str, float] = {}
        self._ride_through_timer_cancel: Callable[[], None] | None = None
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
        # The main fuse exceeded for a while with load balancing off: one notice on the card's status
        # (`site/fuse_exceeded.py`), kept in its own small store so a restart neither repeats nor forgets it.
        self.fuse_exceeded = FuseExceededWatch()
        self._fuse_exceeded_store: Store[dict[str, Any]] = Store(hass, 1, f"{DOMAIN}.fuse_exceeded.{entry_id}")
        self._demand_zone: tuple[float, str] | None = None
        # Each part of `_observe_demand` failing now (the hour's feed, the house forecast, the sun review, the demand
        # ceiling) -> how many recomputes in a row it failed: told once at WARNING, again once it works.
        self._hour_feed_failures: dict[str, int] = {}
        # An optional part of the recompute failing now -> how many recomputes in a row (`_recompute_part`).
        self._recompute_part_failures: dict[str, int] = {}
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
        # The hold keeps the running hour under don't add's soft level (`SiteDemandCeiling.soft_level_kw`), not an
        # import target or power level: nothing is told, asked or set aside for it (`ImportTargetHold.hold`). Per
        # charger the departure its plan needs that the soft level gave way to, until it passes or moves.
        self._target_soft = False
        self._soft_released: dict[str, str] = {}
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
        # A meter that keeps reporting the same values while SpotNav's own loads move is taken as stale
        # (`site/meter_freeze.py`); when it was last told as a warning. Not persisted.
        self._meter_freeze = MeterFreezeWatch()
        self._meter_freeze_warned_at: datetime | None = None
        self._report_listener_cancel: Callable[[], None] | None = None
        # The heartbeats of steady readings (`site/steady_reading.py`), noted in the cadence as they move.
        self._heartbeat_listener_cancel: Callable[[], None] | None = None
        # Per charger load balancing governs, since when (`_yield_now`) the site's measurement has been lost on a
        # phase it may draw on (`_update_measurement_lost`); and how often, and when last (wall clock), a charger was
        # stepped to its minimum for it (`measurement_lost_snapshot`).
        self._measurement_lost_since: dict[str, float] = {}
        self._measurement_lost_stepped: set[str] = set()
        # When (`_yield_now`) a charger held at its minimum was last warned of it: told again at most hourly while it
        # lasts (`MEASUREMENT_LOST_REPEAT_S`).
        self._measurement_lost_warned_at: dict[str, float] = {}
        self._measurement_lost_steps = 0
        # A charger whose own reading cannot be used (`unread.py`), per charger, in epoch seconds: since when it has
        # been in a charge, what it last drew on a usable reading (its highest phase, and when), since when its
        # reading has been silent in a charge, which charges were told of it and which notices stand, and since when
        # it has been at its minimum in an overload.
        self._charge_since: dict[str, float] = {}
        self._last_draw: dict[str, tuple[float, float]] = {}
        self._unread_since: dict[str, float] = {}
        self._unread_told: set[str] = set()
        self._unread_issues: set[str] = set()
        self._unread_lowered_at: dict[str, float] = {}
        # When an overload's pass last looked at such a charger at its minimum, and the chargers this rule has lowered
        # or stopped whose reading has not come back since (held: resumed only with room for all they ask for, their
        # notice kept).
        self._unread_over_seen_at: dict[str, float] = {}
        # The reading of a phase that nets to export (when it was taken) the last step of such a charger was made on.
        self._unread_stepped_on: dict[str, float] = {}
        self._unread_held: set[str] = set()
        # Whether load balancing has made a decision since this start: until then nothing says which chargers it
        # holds (`_unread_held` is not kept), so the safety notices hear "not judged" (`unread_safety_cases`).
        self._unread_judged = False
        # A charger seen drawing above what was written to it in an overload (`_lowering_not_followed`).
        self._drawn_above: dict[str, DrawnAbove] = {}
        # A charger's own reading taken for what is on it this pass, above what was written (`_overload_from_charger`):
        # the "previous" the next active-control line tells is that reading, not a write (`_log_active_control_outcome`).
        self._previous_read_a: dict[str, float] = {}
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
        # The safety notices (`notifications/safety_notice.py`): what each control cannot verify after its own retries.
        from ...notifications.safety_notice import SafetyNotice  # noqa: PLC0415 - the notifier imports the planner

        self.safety_notice = SafetyNotice(
            hass,
            entry_id,
            {
                "heat control": self.heat_control.safety_cases,
                "water heater": self.water_heater_control.safety_cases,
                "pool and spa control": self.pool_spa_control.safety_cases,
                "battery control": self.battery_control.safety_cases,
                "load balancing": self.unread_safety_cases,
            },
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

    @property
    def membership_conflicts(self) -> list[SiteMembershipConflict]:
        """Computed fresh on every read, so a sibling site's change is visible without waiting for a
        recompute.
        """
        return self._check_membership()

    def _count_overload_episode(self) -> None:
        """Tell the overload episodes' counter whether this recompute lowers for an overload with the site's active
        control on (`site/overload_episodes.py`). A count only: it never raises into the recompute."""
        try:
            self.overload_episodes.observe(
                dt_util.utcnow(), self._active_control_allowed() and self._import_overload_now()
            )
        except Exception:  # noqa: BLE001 - a count must never disturb the regulator
            _LOGGER.debug("SpotNav site %s: an overload episode could not be counted", self.entry_id, exc_info=True)

    def _observe_fuse_exceeded(self) -> None:
        """This recompute's phase currents to the main fuse's watch (`site/fuse_exceeded.py`), on a site with a
        charger. A notice only: it never decides anything."""
        if not self.config.get(CONF_CHARGER_ENTRY_IDS):
            return
        result = self.result
        currents: dict[str, float | None] | None = (
            {str(phase): value for phase, value in result.measured_phase_current_a.items()}
            if result.state == "observing" else None
        )
        raw = self.config.get(CONF_MAIN_FUSE_A)
        try:
            fuse_a = None if raw is None else float(raw)
        except (TypeError, ValueError):
            fuse_a = None
        if self.fuse_exceeded.observe(dt_util.utcnow(), currents, fuse_a, self.active_control_enabled):
            self._fuse_exceeded_store.async_delay_save(self.fuse_exceeded.as_dict, 5.0)

    async def _async_load_fuse_exceeded(self) -> None:
        try:
            self.fuse_exceeded.load(await self._fuse_exceeded_store.async_load())
        except (HomeAssistantError, OSError, ValueError, TypeError):  # a notice's memory: never fails a start
            _LOGGER.debug("SpotNav site %s: the main fuse notice could not be read", self.entry_id, exc_info=True)

    async def _async_save_fuse_exceeded(self) -> None:
        await self._fuse_exceeded_store.async_save(self.fuse_exceeded.as_dict())

    def _import_overload_now(self) -> bool:
        """Whether the last recompute found an import overload: a decision that must lower (`_must_lower`)."""
        return any(_must_lower(decision) for decision in self.regulator_decisions.values())

    def _check_membership(self) -> list[SiteMembershipConflict]:
        charger_entry_ids = list(self.config.get(CONF_CHARGER_ENTRY_IDS) or [])
        return find_site_membership_conflicts(
            self.hass, charger_entry_ids=charger_entry_ids, exclude_entry_id=self.entry_id
        )

    def _recompute_part(self, part: str, run: Callable[[], object]) -> None:
        """Run an optional part of the recompute. A failure is logged with its traceback once, when it begins, and at
        DEBUG while it lasts (a recompute runs on every state change, several a second); the first run that works
        again says so and clears it, so a new failure is told again."""
        try:
            run()
        except Exception:  # noqa: BLE001 - an optional part never holds back a decision or a lowering
            failures = self._recompute_part_failures.get(part, 0) + 1
            self._recompute_part_failures[part] = failures
            if failures == 1:
                _LOGGER.exception("SpotNav site %s: %s failed; told again once it works", self.entry_id, part)
            else:
                _LOGGER.debug(
                    "SpotNav site %s: %s still fails (%d in a row)", self.entry_id, part, failures, exc_info=True
                )
            return
        failures = self._recompute_part_failures.pop(part, None)
        if failures is not None:
            _LOGGER.info("SpotNav site %s: %s works again (after %d failures)", self.entry_id, part, failures)

    def _recompute(self, *, schedule_apply: bool = True) -> None:
        previous = self.result
        previous_conflicts = self._last_logged_conflicts
        current_conflicts = self.membership_conflicts
        self._observe_reports()
        self._recompute_part("watching for a frozen grid meter", self._observe_meter_freeze)
        # The site's phases judged once a recompute, the dead phases' hold moved on here only.
        self._site_phases = self._judge_site_phases()
        self.result = self._calculate()
        self._observe_demand()
        self._sample_battery()
        previous_battery = self._recompute_battery
        self._recompute_battery = self._battery_reading()
        self._observe_charger_starts(previous, previous_battery)
        # Learning is optional, and the sign check a warning only: neither ever holds back a decision or a lowering.
        self._recompute_part("learning a switched current", self._learn_switched_currents)
        self._recompute_part("checking the grid meter's sign", self._observe_grid_sign)
        self._update_direction_history()
        self._update_measurement_lost()
        # A notice and a memory only: never in the way of a decision or a lowering.
        self._recompute_part("noting a charger's unusable reading", self._update_unread)
        self._sync_phase_conflict_issue()
        self._sync_split_phase_issue()
        self._sync_inverter_meter_issue()
        self._sync_unmeasured_phase_issue()
        previous_decisions = self.regulator_decisions
        self.regulator_decisions = self._compute_regulator_decisions()
        self._unread_judged = True
        self._forget_ended_waits()
        _log_transitions(self.entry_id, previous, self.result)
        _log_membership_conflicts(self.entry_id, previous_conflicts, current_conflicts)
        _log_regulator_decisions(
            self.entry_id, previous_decisions, self.regulator_decisions
        )
        self._count_overload_episode()
        self._recompute_part("watching the main fuse", self._observe_fuse_exceeded)
        self._last_logged_conflicts = current_conflicts
        self.evaluation = self._build_evaluation()
        # The only path from a regulator decision to a charger command: queued, never awaited
        # (`_recompute` is a sync callback), and only when both gates hold.
        if schedule_apply and self._active_control_allowed():
            self._schedule_apply_active_control()
        self._notify()

    # -- the site's measurement lost

    # -- a home battery charging from the grid as the car starts

    # -- a grid-charging battery that holds the grid at the fuse (`site/battery_probe.py`)

    # -- the import target (`site/import_target.py`)

    # -- a person sets the import target aside until a charge's departure

    # -- whether the grid reading's sign looks set the wrong way (`site/grid_sign.py`)

            # Not taken yet: this recompute decides again whether the target still pauses it.

    # -- chargers that can only be switched on and off (`execution/switched_current.py`)
