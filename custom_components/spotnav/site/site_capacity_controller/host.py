"""The state and the methods every mixin of the site controller reads on `self`, as one Protocol: each mixin derives
from it while type-checking only (`if TYPE_CHECKING`), so Pyright knows what the host class (`core.
SiteCapacityController`) gives them. Written from the package by `tools/site_host_protocol.py` (never by hand);
`tests/test_site_host_protocol.py` holds it to the package."""

from __future__ import annotations

from typing import Any, Protocol, TYPE_CHECKING

if TYPE_CHECKING:
    from ...battery.control import BatteryControl
    from ...battery.runtime import BatteryShadow
    from ...execution.controller import ChargingController
    from ...execution.controller import RegulatedWrite
    from ...execution.yield_stepping import YieldStepper
    from ...execution.yield_stepping import YieldVerdict
    from ...hardware_test import HardwareTest
    from ...heat.control import HeatControl
    from ...heat.runtime import HeatShadow
    from ...heat.water_heater_control import WaterHeaterControl
    from ...heat.zones_control import ZonesControl
    from ...loads.runtime import SwitchLoadShadow
    from ...notifications.safety import SafetyCase
    from ...notifications.safety_notice import SafetyNotice
    from ...notifications.site_notice import SiteNotice
    from ...pool.control import PoolSpaControl
    from ...pool.runtime import PoolSpaShadow
    from ...vehicles.capability import SiteCapabilitySnapshot
    from ..auto_phase import AutoPhaseTracker
    from ..battery_probe import BatteryProbe
    from ..battery_probe_runner import BatteryProbeRunner
    from ..charger_test_hold import ChargerTestHold
    from ..current_sign import CurrentSignCheck
    from ..decision_recorder import DecisionRecorder
    from ..demand_ceiling import SiteDemandCeiling
    from ..demand_tracker import SiteDemand
    from ..demand_tracker import TargetMark
    from ..fuse_exceeded import FuseExceededWatch
    from ..grid_sign import Change as GridSignChange
    from ..grid_sign import GridSignCheck
    from ..grid_sign import Reading as GridSignReading
    from ..house_forecast import SiteHouseForecast
    from ..import_target import EffectiveTarget
    from ..import_target import HourBudget
    from ..import_target import TargetShare
    from ..import_target_hold import ImportTargetHold
    from ..measurement_problem import MeasurementProblem
    from ..measurement_source import PhaseMeasurementSource
    from ..meter_cadence import ReportCadence
    from ..meter_freeze import MeterFreezeWatch
    from ..meter_freeze import MeterLook
    from ..overload_episodes import OverloadEpisodes
    from ..phase_peaks import SitePhasePeaks
    from ..regulator import ApplyabilityFailure
    from ..regulator import DirectionClass
    from ..regulator import RegulatorDecision
    from ..regulator_damping import DampingDecision
    from ..regulator_damping import RegulatorDamper
    from ..shed_order import ShedOrder
    from ..site_capacity import BatteryYieldEstimate
    from ..site_capacity import ChargerRequest
    from ..site_capacity import DerivedPhaseMeasurement
    from ..site_capacity import DirectPhaseMeasurement
    from ..site_capacity import PhaseName
    from ..site_capacity import PhaseValue
    from ..site_capacity import SiteCalculationConfig
    from ..site_capacity import SiteCapacityResult
    from ..site_history import SiteHistory
    from ..site_membership import SiteMembershipConflict
    from ..solar_correction_shadow import SiteSolarCorrection
    from ..solar_shadow import SiteSolarShadow
    from ..step_guard import StepGuard
    from ..sun_review import SiteSunReview
    from .decide.overload import DrawnAbove
    from .state import BalancingPauseState
    from .state import ChargerRoute
    from .state import ImportTargetStatus
    from .state import RaiseCredit
    from .state import RegulatedStep
    from .state import RegulationStart
    from .state import RestoreReport
    from .state import SiteEvaluation
    from .state import StartCredit
    from .state import TargetRisk
    from .state import UnmeasuredSign
    from collections import deque
    from collections.abc import Callable
    from collections.abc import Mapping
    from collections.abc import Sequence
    from datetime import datetime
    from homeassistant.core import Event
    from homeassistant.core import EventStateChangedData
    from homeassistant.core import EventStateReportedData
    from homeassistant.core import HomeAssistant
    from homeassistant.helpers.storage import Store
    from typing import Literal
    import asyncio


class SiteHost(Protocol):
    """What the site controller's mixins share (see the module)."""

    _apply_passes: set[asyncio.Task[None]]
    _apply_pending: bool
    _apply_task: asyncio.Task[None] | None
    _auto_phases: dict[str, AutoPhaseTracker]
    _backfill_task: asyncio.Task[None] | None
    _battery_probe_runner: BatteryProbeRunner
    _battery_probes: dict[str, BatteryProbe]
    _battery_samples: deque[tuple[float, float]]
    _cadence: ReportCadence
    _calculation: tuple[tuple[Any, ...], datetime, SiteCapacityResult] | None
    _charge_since: dict[str, float]
    _charger_ops: dict[str, asyncio.Task[None]]
    _closed: bool
    _controller_listener_cancels: list[Callable[[], None]]
    _credited_a: dict[str, dict[PhaseName, float]]
    _current_sign: CurrentSignCheck
    _dampers: dict[str, RegulatorDamper]
    _dead_phases_held: bool
    _dead_phases_held_at: datetime | None
    _dead_phases_since: float | None
    _decision_log: deque[dict[str, Any]]
    _demand_zone: tuple[float, str] | None
    _direction_at_charge_start: dict[str, bool]
    _direction_history: dict[PhaseName, deque[DirectionClass | None]]
    _drawn_above: dict[str, DrawnAbove]
    _failed_switched_pauses: list[tuple[str, frozenset[PhaseName]]]
    _fuse_exceeded_store: Store[dict[str, Any]]
    _grid_sign: GridSignCheck
    _grid_sign_store: Store[dict[str, Any]]
    _grid_sign_unsaved: bool
    _heartbeat_listener_cancel: Callable[[], None] | None
    _history: SiteHistory
    _history_cancel: Callable[[], None] | None
    _hour_feed_failures: dict[str, int]
    _import_target_hold: ImportTargetHold
    _inverter_meter_raised: tuple[str, ...] | None
    _last_draw: dict[str, tuple[float, float]]
    _last_logged_conflicts: list[SiteMembershipConflict]
    _last_seen_active_power_report_at: dict[PhaseName, datetime | None]
    _listeners: set[Callable[[], None]]
    _logged_apply_outcomes: dict[str, tuple[Any, ...]]
    _logged_yield_stepping: dict[str, tuple[Any, ...]]
    _measurement_lost_last_step_at: datetime | None
    _measurement_lost_since: dict[str, float]
    _measurement_lost_stepped: set[str]
    _measurement_lost_steps: int
    _measurement_lost_warned_at: dict[str, float]
    _measurement_unhealthy_since: float | None
    _meter_freeze: MeterFreezeWatch
    _meter_freeze_warned_at: datetime | None
    _other_phase_seen_live: bool
    _phase_conflict_charger: str | None
    _phase_conflict_config: str | None
    _phase_conflict_issue_raised: bool
    _phase_conflict_issue_settings: str | None
    _phase_conflict_since: float | None
    _phase_peaks_cancel: Callable[[], None] | None
    _previous_read_a: dict[str, float]
    _probe_checks_due: set[float]
    _probe_timer_cancel: Callable[[], None] | None
    _probe_timer_due: float | None
    _raise_credited_a: dict[str, dict[PhaseName, float]]
    _raise_credits: dict[str, RaiseCredit]
    _reading_entities: tuple[str, ...] | None
    _recompute_battery: tuple[float | None, dict[PhaseName, float] | None]
    _recompute_part_failures: dict[str, int]
    _recompute_pending: bool
    _regulated_writes: dict[str, deque[tuple[datetime, float, float | None]]]
    _regulator_write_reservations: dict[str, tuple[float, tuple[PhaseName, ...], float]]
    _report_listener_cancel: Callable[[], None] | None
    _rerendering: bool
    _resume_backoff_until: dict[str, float]
    _resume_ready_since: dict[str, float]
    _resume_times: dict[str, deque[float]]
    _ride_through_timer_cancel: Callable[[], None] | None
    _ride_through_until: dict[str, float]
    _seen_charging: dict[str, bool]
    _shutdown_task: asyncio.Task[None] | None
    _site_phases: tuple[PhaseName, ...] | None
    _skipped_while_busy: set[str]
    _soft_released: dict[str, str]
    _solar_write_reservations: dict[str, tuple[float, tuple[PhaseName, ...], float]]
    _split_country: str | None
    _split_issue_raised: str | bool | None
    _split_leg: str | None
    _split_seen_at: float | None
    _start_cap_cancels: list[Callable[[], None]]
    _start_credit_seq: int
    _start_credits: dict[str, StartCredit]
    _start_reservations: dict[str, tuple[float, tuple[PhaseName, ...], float]]
    _state_listener_cancel: Callable[[], None] | None
    _step_guards: dict[str, StepGuard]
    _switch_paused_at: dict[str, float]
    _switched_net_site: dict[str, dict[PhaseName, float | None]]
    _switched_seen_charging: dict[str, bool]
    _target_acknowledged: dict[str, str]
    _target_auto_released: dict[str, str]
    _target_budget: HourBudget | None
    _target_effective: EffectiveTarget | None
    _target_effective_key: tuple[Any, ...] | None
    _target_failed_logged: bool
    _target_floor_limited: set[str]
    _target_inert: dict[str, str]
    _target_last_cap: dict[str, tuple[datetime, float]]
    _target_later: dict[str, tuple[datetime, datetime]]
    _target_locked: set[str]
    _target_logged_state: str | None
    _target_lowered: set[str]
    _target_not_applied: str | None
    _target_noticed: dict[str, tuple[str, float]]
    _target_pause_pending: dict[str, datetime]
    _target_pause_reasons: dict[str, tuple[datetime, str]]
    _target_paused_hour: dict[str, datetime]
    _target_raise_lock: dict[str, float]
    _target_release_store: Store[dict[str, Any]]
    _target_released: dict[str, str]
    _target_risk: dict[str, TargetRisk]
    _target_shares: dict[str, TargetShare]
    _target_soft: bool
    _target_write_wait: dict[str, float]
    _timer_cancel: Callable[[], None] | None
    _unmeasured: UnmeasuredSign | None
    _unmeasured_candidate: str | None
    _unmeasured_issue_raised: UnmeasuredSign | bool | None
    _unmeasured_live: bool
    _unmeasured_seen_at: float | None
    _unmeasured_since: float | None
    _unread_held: set[str]
    _unread_issues: set[str]
    _unread_judged: bool
    _unread_lowered_at: dict[str, float]
    _unread_over_seen_at: dict[str, float]
    _unread_since: dict[str, float]
    _unread_stepped_on: dict[str, float]
    _unread_told: set[str]
    _written_at: dict[str, float]
    _yield_now: Callable[[], float]
    _yield_steppers: dict[str, YieldStepper]
    _yield_stepping_last: dict[str, dict[str, Any]]
    battery_control: BatteryControl
    battery_shadow: BatteryShadow
    charger_test_hold: ChargerTestHold
    config: dict[str, Any]
    decision_history: DecisionRecorder
    demand: SiteDemand
    demand_ceiling: SiteDemandCeiling
    entry_id: str
    evaluation: SiteEvaluation
    fuse_exceeded: FuseExceededWatch
    hardware_test: HardwareTest
    hass: HomeAssistant
    heat_control: HeatControl
    heat_shadow: HeatShadow
    house_forecast: SiteHouseForecast
    overload_episodes: OverloadEpisodes
    phase_peaks: SitePhasePeaks
    pool_spa: PoolSpaShadow
    pool_spa_control: PoolSpaControl
    regulator_decisions: dict[str, RegulatorDecision]
    result: SiteCapacityResult
    safety_notice: SafetyNotice
    shed_order: ShedOrder
    site_notice: SiteNotice
    solar_correction: SiteSolarCorrection
    solar_shadow: SiteSolarShadow
    sun_review: SiteSunReview
    switch_load: SwitchLoadShadow
    transition_lock: Any
    water_heater_control: WaterHeaterControl
    zones_control: ZonesControl

    def _active_control_allowed(self) -> bool:
        ...

    def _active_power_last_reported(self, phase: PhaseName) -> datetime | None:
        ...

    def _adopt_phase_conflict_issue(self) -> None:
        ...

    def _age_s(self, state: Any) -> float:
        ...

    def _apparent_phase_value(self, entity_id: str | None) -> PhaseValue:
        ...

    def _arm_probe_timer(self, now: float) -> None:
        ...

    def _assigned_current_a(self, charger_entry_id: str, min_current_a: float) -> float | None:
        ...

    async def _async_apply_active_control(self) -> None:
        ...

    async def _async_apply_magnitude_lowering(self, charger_entry_id: str, charger_controller: ChargingController, decision: RegulatorDecision, fresh: SiteCapacityResult, max_age_s: float) -> None:
        ...

    async def _async_apply_magnitude_raise(self, charger_entry_id: str, charger_controller: ChargingController, decision: RegulatorDecision, fresh: SiteCapacityResult, max_age_s: float, margin_a: float | None) -> None:
        ...

    async def _async_apply_must_lower(self, charger_entry_id: str, charger_controller: ChargingController, decision: RegulatorDecision, damper: RegulatorDamper, target_a: float, previous_setpoint: float | None, margin_a: float | None, yield_verdict: YieldVerdict | None, site_read_at: float | None, *, written_a: float | None=..., fresh: SiteCapacityResult, phases_read_at: Mapping[PhaseName, float | None]) -> bool:
        ...

    async def _async_apply_to_charger(self, charger_entry_id: str, decision: RegulatorDecision, fresh: SiteCapacityResult, max_age_s: float, margin_by_charger: dict[str, float | None]) -> bool:
        ...

    async def _async_apply_to_switch_only(self, charger_entry_id: str, charger_controller: ChargingController, decision: RegulatorDecision, fresh: SiteCapacityResult, max_age_s: float) -> None:
        ...

    async def _async_apply_unread_lowering(self, charger_entry_id: str, charger_controller: ChargingController, decision: RegulatorDecision, fresh: SiteCapacityResult, max_age_s: float) -> None:
        ...

    async def _async_battery_hand_back(self) -> None:
        ...

    async def _async_battery_probe_pass(self, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision, fresh: SiteCapacityResult, probe: BatteryProbe) -> None:
        ...

    async def _async_cancel_backfill(self) -> None:
        ...

    async def _async_charger_step(self, charger_entry_id: str, decision: RegulatorDecision, fresh: SiteCapacityResult, max_age_s: float, margin_by_charger: dict[str, float | None]) -> None:
        ...

    async def _async_hand_back(self, deadline: float | None) -> bool:
        ...

    def _async_heartbeat_seen(self, event: Event[EventStateChangedData]) -> None:
        ...

    async def _async_heat_hand_back(self) -> None:
        ...

    async def _async_keep_after_cut(self) -> None:
        ...

    async def _async_load_fuse_exceeded(self) -> None:
        ...

    async def _async_load_grid_sign(self) -> None:
        ...

    async def _async_load_released(self) -> None:
        ...

    async def _async_maybe_resume_paused_charge(self, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision, fresh: SiteCapacityResult, damper: RegulatorDamper, previous_setpoint: float | None) -> bool:
        ...

    async def _async_maybe_start_battery_probe(self, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision, fresh: SiteCapacityResult, damper: RegulatorDamper, previous_setpoint: float | None) -> bool:
        ...

    async def _async_pause_fallbacks(self, decisions: Mapping[str, RegulatorDecision], fresh: SiteCapacityResult, max_age_s: float, margin_by_charger: dict[str, float | None]) -> None:
        ...

    async def _async_pause_switch_only(self, charger_entry_id: str, charger_controller: ChargingController, decision: RegulatorDecision, damper: RegulatorDamper) -> None:
        ...

    def _async_periodic_recompute(self, _now: Any) -> None:
        ...

    async def _async_retire_operations(self) -> None:
        ...

    def _async_sample_history(self, _now: datetime) -> None:
        ...

    def _async_sample_phase_peaks(self, _now: datetime) -> None:
        ...

    async def _async_save_fuse_exceeded(self) -> None:
        ...

    async def _async_save_grid_sign(self) -> None:
        ...

    async def _async_shutdown(self, deadline: float | None) -> None:
        ...

    def _async_state_changed(self, _event: Event[EventStateChangedData]) -> None:
        ...

    def _async_state_reported(self, event: Event[EventStateReportedData]) -> None:
        ...

    async def _async_step_to_minimum(self, charger_entry_id: str, charger_controller: ChargingController, decision: RegulatorDecision, lost: ApplyabilityFailure) -> None:
        ...

    async def _async_stop_not_followed(self, charger_entry_id: str, charger_controller: ChargingController, decision: RegulatorDecision, damper: RegulatorDamper, previous_setpoint: float | None, yield_verdict: YieldVerdict | None, site_read_at: float | None, phases_read_at: Mapping[PhaseName, float | None]) -> bool:
        ...

    async def _async_take_regulated_step(self, charger_entry_id: str, charger_controller: Any, start: RegulationStart, step: RegulatedStep, fresh: SiteCapacityResult, margin_by_charger: dict[str, float | None]) -> bool:
        ...

    async def _async_take_route(self, route: ChargerRoute, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision, fresh: SiteCapacityResult, max_age_s: float, margin_by_charger: dict[str, float | None]) -> None:
        ...

    async def _async_write_regulated(self, charger_entry_id: str, charger_controller: ChargingController, decision: RegulatorDecision, damper: RegulatorDamper, damping: DampingDecision, setpoint: float, previous_setpoint: float | None, yield_verdict: YieldVerdict | None, *, site_read_at: float | None=..., target_pause: bool=..., refused: str | None=...) -> RegulatedWrite:
        ...

    def _battery_ac_w(self, battery_w: float, grid_w: float | None) -> float:
        ...

    @staticmethod
    def _battery_charge_a(fresh: SiteCapacityResult, phases: tuple[PhaseName, ...]) -> float | None:
        ...

    def _battery_covers_car(self, fresh: SiteCapacityResult, phases: tuple[PhaseName, ...], min_current_a: float) -> bool:
        ...

    @staticmethod
    def _battery_fall_credit(credit: StartCredit, battery_now: tuple[float | None, dict[PhaseName, float] | None], site_a: Mapping[PhaseName, float | None], theirs_by_phase: Mapping[PhaseName, float], car_phases: tuple[PhaseName, ...], site_phases: tuple[PhaseName, ...]=...) -> dict[PhaseName, float] | None:
        ...

    def _battery_first_discharge(self) -> tuple[bool, float | None]:
        ...

    def _battery_holds_grid_at_limit(self, decision: RegulatorDecision, fresh: SiteCapacityResult, charger_controller: Any, charger_entry_id: str, previous_setpoint: float | None) -> bool:
        ...

    def _battery_live_w(self) -> tuple[bool, float | None]:
        ...

    def _battery_reading(self) -> tuple[float | None, dict[PhaseName, float] | None]:
        ...

    def _battery_rules_apply(self) -> bool:
        ...

    def _battery_takes_the_fuse(self) -> bool:
        ...

    def _begin_raise_credit(self, charger_entry_id: str, at: float, amps: float) -> None:
        ...

    def _begin_start_credit(self, charger_entry_id: str, amps: float, baseline: Mapping[PhaseName, float | None], battery: tuple[float | None, dict[PhaseName, float] | None], *, sent: bool=...) -> None:
        ...

    def _build_config(self) -> SiteCalculationConfig:
        ...

    def _build_evaluation(self) -> SiteEvaluation:
        ...

    def _build_requests(self, *, credit: bool=..., resolve: bool=...) -> list[ChargerRequest]:
        ...

    def _calculate(self) -> SiteCapacityResult:
        ...

    def _cancel_probe_timer(self) -> None:
        ...

    def _car_draws(self, charger_entry_id: str, decision: RegulatorDecision) -> bool:
        ...

    def _change_only_alive(self, entity_id: str) -> bool:
        ...

    def _charge_still_wanted(self, charger_entry_id: str, charger_controller: Any) -> bool:
        ...

    def _charger_drawing_on_several_phases(self) -> str | None:
        ...

    def _charger_floor_a(self, charger_entry_id: str) -> float:
        ...

    def _charger_key(self, charger_entry_id: str) -> tuple[Any, ...]:
        ...

    def _charger_on_every_line(self) -> str | None:
        ...

    def _charger_on_several_phases(self) -> bool:
        ...

    @staticmethod
    def _charger_read_at(decision: RegulatorDecision) -> float | None:
        ...

    def _charger_reading_entity_ids(self) -> dict[str, list[str]]:
        ...

    def _charger_requested_current(self, charger_entry_id: str) -> float | None:
        ...

    def _charger_route(self, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision, fresh: SiteCapacityResult, max_age_s: float) -> ChargerRoute:
        ...

    def _check_membership(self) -> list[SiteMembershipConflict]:
        ...

    def _clear_unread_issue(self, charger_entry_id: str) -> None:
        ...

    def _clear_unread_issues(self, *, left_over: bool=...) -> None:
        ...

    def _compute_regulator_decisions(self) -> dict[str, RegulatorDecision]:
        ...

    def _consult_yield_stepper(self, *, charger_entry_id: str, decision: RegulatorDecision, fresh: SiteCapacityResult, assigned_a: float | None) -> YieldVerdict:
        ...

    def _count_overload_episode(self) -> None:
        ...

    def _credited_measurements(self, requests: list[ChargerRequest], site_a: Mapping[PhaseName, float | None]) -> dict[str, DirectPhaseMeasurement]:
        ...

    def _current_phase_value(self, entity_id: str | None, *, signed: bool) -> PhaseValue:
        ...

    def _cut_took_on_reading(self, charger_entry_id: str, decision: RegulatorDecision, written_a: float | None, site_read_at: float | None, fresh: SiteCapacityResult, phases_read_at: Mapping[PhaseName, float | None]) -> bool:
        ...

    def _damped_step(self, charger_entry_id: str, charger_controller: Any, start: RegulationStart, decision: RegulatorDecision, proposed: float, yield_verdict: YieldVerdict | None, fresh: SiteCapacityResult, margin_by_charger: dict[str, float | None], site_read_at: float | None) -> RegulatedStep:
        ...

    def _damper_for(self, charger_entry_id: str) -> RegulatorDamper:
        ...

    def _dead_other_phases(self) -> bool:
        ...

    def _decide_regulated_step(self, charger_entry_id: str, charger_controller: Any, start: RegulationStart, fresh: SiteCapacityResult, margin_by_charger: dict[str, float | None]) -> RegulatedStep:
        ...

    def _derived_supply_volts(self) -> dict[str, float | None]:
        ...

    def _direction_known_for(self, charger_entry_id: str) -> bool:
        ...

    def _disarm_probe_timer(self) -> None:
        ...

    def _drawn_a(self, requests: list[ChargerRequest], *, credited: bool=...) -> dict[str, dict[PhaseName, float]]:
        ...

    def _draws_above_minimum(self, charger_entry_id: str, charger_controller: Any) -> bool:
        ...

    def _dropped_by_a_start(self, charger_entry_id: str, departure: str, now: datetime) -> bool:
        ...

    def _end_raise_credit(self, charger_entry_id: str) -> None:
        ...

    def _end_start_credit(self, charger_entry_id: str) -> None:
        ...

    def _feed_hour(self) -> None:
        ...

    def _followed_phase(self, charger_entry_id: str, measured: DirectPhaseMeasurement | None) -> PhaseName | None:
        ...

    def _forget_ended_waits(self) -> None:
        ...

    @staticmethod
    def _forget_pause_when_charging(damper: RegulatorDamper, charger_controller: ChargingController, previous_setpoint: float | None, min_current_a: float, proposed: float) -> float | None:
        ...

    def _fresh_battery_w(self) -> float | None:
        ...

    @staticmethod
    def _fresh_reading(value: PhaseValue | None, now: float, max_age_s: float) -> GridSignReading | None:
        ...

    def _grid_meter_suggestions(self, found: tuple[str, ...]) -> tuple[str, ...]:
        ...

    def _grid_sign_changed(self, changes: list[GridSignChange], *, save: bool) -> None:
        ...

    def _grid_sign_charger(self, charger_entry_id: str, now: float, max_age_s: float) -> GridSignReading | None:
        ...

    def _grid_sign_charger_phases(self, charger_entry_id: str, wiring: dict[str, Any]) -> tuple[PhaseName, ...]:
        ...

    def _grid_sign_current(self, now: float, max_age_s: float) -> GridSignReading | None:
        ...

    def _grid_sign_flags(self) -> dict[str, bool]:
        ...

    def _grid_sign_power(self, now: float, max_age_s: float) -> GridSignReading | None:
        ...

    def _grid_sign_to_store(self) -> dict[str, Any]:
        ...

    def _guarded_proposal(self, charger_entry_id: str, start: RegulationStart, decision: RegulatorDecision, proposed: float, minimum: float, fresh: SiteCapacityResult, margin_by_charger: dict[str, float | None]) -> tuple[RegulatorDecision, float, float | None, dict[PhaseName, float | None]]:
        ...

    def _halt(self) -> None:
        ...

    def _heard_reports(self, entity_id: str) -> list[datetime]:
        ...

    def _heat_meter_setting(self) -> str | None:
        ...

    def _heat_moved_meters(self) -> tuple[str, ...]:
        ...

    def _heat_outdoor_sensor(self) -> str | None:
        ...

    def _heat_zones(self) -> tuple[str, ...]:
        ...

    def _held_band_voltages_v(self, fresh: SiteCapacityResult) -> dict[PhaseName, float | None]:
        ...

    def _held_bands_a(self, fresh: SiteCapacityResult) -> dict[PhaseName, float]:
        ...

    def _held_still_kept(self, request: ChargerRequest, decision: RegulatorDecision) -> RegulatorDecision:
        ...

    def _held_while_phases_settle(self, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision) -> bool:
        ...

    def _hold_set_kw(self) -> float | None:
        ...

    def _hold_to_import_target(self, decisions: dict[str, RegulatorDecision], requests: Sequence[ChargerRequest], voltage_by_phase: Mapping[PhaseName, float | None], max_age_s: float) -> dict[str, RegulatorDecision]:
        ...

    def _hold_unread(self, charger_entry_id: str, *, no_number: bool=...) -> None:
        ...

    def _hour_feed_part(self, part: str, run: Callable[[], object]) -> None:
        ...

    def _if_not_ready(self, charger_entry_id: str, departure: str | None=...) -> str:
        ...

    def _import_ceiling_w(self) -> float:
        ...

    def _import_overload_now(self) -> bool:
        ...

    def _import_target_kw(self) -> float | None:
        ...

    def _in_charge(self, charger_entry_id: str) -> bool:
        ...

    def _inverter_meter(self) -> tuple[str, ...]:
        ...

    @staticmethod
    def _is_commandable_charger(charger_controller: object) -> bool:
        ...

    def _is_governed_charger(self, charger_controller: object) -> bool:
        ...

    @staticmethod
    def _is_switch_only_charger(charger_controller: object) -> bool:
        ...

    def _judge_site_phases(self) -> tuple[PhaseName, ...]:
        ...

    def _judges_unmeasured_phase(self) -> bool:
        ...

    def _known_idle(self, charger_entry_id: str, charger_controller: Any, measured: DirectPhaseMeasurement | None) -> bool:
        ...

    def _last_written_a(self, charger_entry_id: str) -> float | None:
        ...

    def _latch_target_pause(self, charger_entry_id: str) -> None:
        ...

    def _latch_target_pauses(self, budget: HourBudget) -> None:
        ...

    def _later_end(self, charger_entry_id: str, moved: datetime, to: datetime, now: datetime) -> str | None:
        ...

    def _learn_switched_currents(self) -> None:
        ...

    def _leg_volts(self) -> dict[str, float | None]:
        ...

    def _load_balances(self) -> bool:
        ...

    def _log_active_control_outcome(self, charger_entry_id: str, decision: RegulatorDecision, *, outcome: Literal['wrote', 'held'], detail: str | None=..., detail_phase: PhaseName | None=..., setpoint: int | None=..., previous_setpoint: int | None=..., yield_verdict: YieldVerdict | None=...) -> None:
        ...

    def _log_charger_pass_failure(self, charger_entry_id: str) -> None:
        ...

    def _log_target(self, charger_entry_id: str | None, action: str, budget: HourBudget | None=..., **fields: Any) -> None:
        ...

    def _log_yield_stepping_transition(self, charger_entry_id: str, verdict: YieldVerdict, fresh: SiteCapacityResult) -> None:
        ...

    def _lowering_held_by_battery(self, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision, fresh: SiteCapacityResult, previous_setpoint: float | None, target_a: float) -> bool:
        ...

    def _lowering_not_followed(self, charger_entry_id: str, charger_controller: ChargingController, written_a: float | None, site_read_at: float | None) -> bool:
        ...

    def _main_fuse_kw(self) -> float | None:
        ...

    def _measurement_lost_due(self, charger_entry_id: str, result: SiteCapacityResult) -> ApplyabilityFailure | None:
        ...

    def _measurement_lost_failure(self, charger_entry_id: str, result: SiteCapacityResult) -> ApplyabilityFailure | None:
        ...

    def _meter_freeze_detail(self) -> dict[str, Any]:
        ...

    def _meter_look(self) -> MeterLook:
        ...

    def _meter_power_w(self) -> float | None:
        ...

    def _min_current_a(self, charger_entry_id: str) -> float:
        ...

    def _minimum_setpoint(self, charger_entry_id: str) -> int | float:
        ...

    def _most_restrictive_margin_by_charger(self, result: SiteCapacityResult) -> dict[str, float | None]:
        ...

    def _net_site_a(self, charger_entry_id: str) -> dict[PhaseName, float | None]:
        ...

    def _note_cut_reading(self, charger_entry_id: str, site_read_at: float | None, phases_read_at: Mapping[PhaseName, float | None]) -> None:
        ...

    def _note_ride_through(self, charger_entry_id: str, charger_controller: ChargingController) -> None:
        ...

    def _note_target(self, charger_entry_id: str, action: str, budget: HourBudget, *, cap_a: float | None=..., departure: str | None=..., reason: str | None=...) -> None:
        ...

    def _note_target_state(self, state: str) -> None:
        ...

    def _notifier_of(self, charger_entry_id: str) -> Any:
        ...

    def _notify(self) -> None:
        ...

    def _observe_charger_starts(self, previous: SiteCapacityResult, previous_battery: tuple[float | None, dict[PhaseName, float] | None]) -> None:
        ...

    def _observe_demand(self) -> None:
        ...

    def _observe_fuse_exceeded(self) -> None:
        ...

    def _observe_grid_sign(self) -> None:
        ...

    def _observe_meter_freeze(self) -> None:
        ...

    def _observe_reports(self) -> None:
        ...

    def _on_charger_controller_changed(self) -> None:
        ...

    def _on_charger_op_done(self, charger_entry_id: str, task: asyncio.Task[None]) -> None:
        ...

    @staticmethod
    def _on_own_solar(charger_controller: Any, *, edge: bool=...) -> bool:
        ...

    def _other_phases_now(self) -> Literal['dead', 'live'] | None:
        ...

    def _overload_from_charger(self, charger_entry_id: str, charger_controller: ChargingController, decision: RegulatorDecision, damper: RegulatorDamper, written_a: float | None, min_current_a: float, site_read_at: float | None) -> float | None:
        ...

    def _overload_step(self, charger_entry_id: str, charger_controller: Any, start: RegulationStart, decision: RegulatorDecision, proposed: float, yield_verdict: YieldVerdict | None, fresh: SiteCapacityResult, site_read_at: float | None, phases_read_at: dict[PhaseName, float | None]) -> RegulatedStep:
        ...

    def _own_highest_reading(self, charger_entry_id: str) -> tuple[float, float] | None:
        ...

    def _own_power_look(self) -> tuple[float | None, tuple[Any, ...]]:
        ...

    def _persons_start(self, charger_entry_id: str, charger_controller: Any) -> bool:
        ...

    def _phase_conflict_issue_carried(self) -> bool:
        ...

    def _phase_read_at(self, fresh: SiteCapacityResult, phase: PhaseName | None) -> float | None:
        ...

    def _phase_settings_key(self) -> str:
        ...

    def _phases_read_at(self, fresh: SiteCapacityResult) -> dict[PhaseName, float | None]:
        ...

    def _power_level(self) -> Any:
        ...

    def _power_phase_value(self, entity_id: str | None) -> PhaseValue:
        ...

    def _prune_released(self, now: datetime) -> None:
        ...

    @staticmethod
    def _raise_credit_in_force(credit: RaiseCredit, reading_at: float) -> float | None:
        ...

    def _raise_credit_writes(self, charger_entry_id: str, credit: RaiseCredit, now: float) -> RaiseCredit | None:
        ...

    def _raise_credited_measurements(self, requests: list[ChargerRequest], site_a: Mapping[PhaseName, float | None], start_credited: Mapping[str, DirectPhaseMeasurement]) -> dict[str, DirectPhaseMeasurement]:
        ...

    def _raise_unread_issue(self, charger_entry_id: str, entity_ids: list[str]) -> None:
        ...

    def _read_battery_estimate(self) -> BatteryYieldEstimate | None:
        ...

    def _read_charger_measured_current(self, wiring: dict[str, Any]) -> DirectPhaseMeasurement | None:
        ...

    def _read_derived_entities(self) -> DerivedPhaseMeasurement:
        ...

    def _read_direct_entities(self) -> DirectPhaseMeasurement:
        ...

    def _read_direct_signed_entities(self) -> DirectPhaseMeasurement | None:
        ...

    def _reading_at(self, phase: PhaseName) -> datetime | None:
        ...

    def _readings_key(self) -> tuple[Any, ...]:
        ...

    def _recompute(self, *, schedule_apply: bool=...) -> None:
        ...

    def _recompute_part(self, part: str, run: Callable[[], object]) -> None:
        ...

    def _record_decision(self, charger_entry_id: str, decision: RegulatorDecision, *, outcome: str, detail: str | None, detail_phase: PhaseName | None, setpoint: int | None, previous_setpoint: int | None, yield_verdict: YieldVerdict | None) -> None:
        ...

    def _record_probe_event(self, charger_entry_id: str, decision: RegulatorDecision, *, outcome: str, detail: str, setpoint: int | None, previous_setpoint: float | None) -> None:
        ...

    def _record_yield_stepping_verdict(self, charger_entry_id: str, verdict: YieldVerdict) -> None:
        ...

    def _register_controller_listeners(self) -> None:
        ...

    def _regulated_yield_verdict(self, charger_entry_id: str, decision: RegulatorDecision, fresh: SiteCapacityResult, previous_setpoint: float | None) -> YieldVerdict | None:
        ...

    def _regulation_start(self, charger_entry_id: str, charger_controller: Any, decision: RegulatorDecision, fresh: SiteCapacityResult) -> RegulationStart:
        ...

    def _release(self, charger_entry_id: str, until: str, source: str | None=...) -> str | None:
        ...

    def _release_end(self, charger_entry_id: str, departure: str, now: datetime) -> str | None:
        ...

    def _release_peak_kw(self, charger_entry_id: str, charger_controller: Any, budget: HourBudget) -> float | None:
        ...

    @staticmethod
    def _release_until(charger_controller: Any) -> str | None:
        ...

    def _released_record(self) -> dict[str, Any]:
        ...

    def _replan(self, charger_entry_id: str) -> None:
        ...

    def _report_age_s(self, state: Any) -> float | None:
        ...

    def _reserve_write(self, table: dict[str, tuple[float, tuple[PhaseName, ...], float]], charger_entry_id: str, amps: float) -> None:
        ...

    def _reserved_by_others_a(self, charger_entry_id: str) -> dict[PhaseName, float]:
        ...

    def _reset_active_control_state(self) -> None:
        ...

    def _resolve_site_current_source(self) -> PhaseMeasurementSource | None:
        ...

    def _restores_target_lowering(self, charger_entry_id: str, proposed: float | None, previous_setpoint: float | None) -> bool:
        ...

    def _resume_backed_off(self, charger_entry_id: str, decision: RegulatorDecision, now: float, previous_setpoint: float | None) -> bool:
        ...

    def _resumes_in_window(self, charger_entry_id: str, now: float) -> int:
        ...

    def _ride_through_fits_a(self, charger_entry_id: str, charger_controller: ChargingController, decision: RegulatorDecision, sole_charger: bool) -> float | None:
        ...

    def _run_scheduled_recompute(self) -> None:
        ...

    def _sample_battery(self) -> None:
        ...

    def _save_released(self) -> None:
        ...

    def _schedule_apply_active_control(self) -> None:
        ...

    def _schedule_probe_check(self, delay_s: float) -> None:
        ...

    def _schedule_recompute(self) -> None:
        ...

    def _set_from_a(self, charger_entry_id: str, previous_setpoint: int | None) -> int | None:
        ...

    def _single_phase_conflict(self) -> bool:
        ...

    def _site_phase_amps(self) -> dict[str, float | None]:
        ...

    @staticmethod
    def _site_read_at(fresh: SiteCapacityResult) -> float | None:
        ...

    def _solar_reserved_a(self) -> dict[PhaseName, float]:
        ...

    def _split_phase(self) -> bool:
        ...

    def _start_credit_life_s(self, charger_entry_id: str) -> float:
        ...

    def _start_needs_a(self, charger_entry_id: str) -> float:
        ...

    def _start_on_its_way(self, charger_entry_id: str, charger_controller: Any) -> bool:
        ...

    def _start_report_interval_s(self, charger_entry_id: str, charger_controller: Any) -> float:
        ...

    def _start_unreported(self, charger_entry_id: str, charger_controller: Any) -> bool:
        ...

    def _state_or_none(self, entity_id: str | None):
        ...

    def _step_guard_for(self, charger_entry_id: str) -> StepGuard:
        ...

    def _stopped_charger_reading(self, charger_entry_id: str, wiring: dict[str, Any]) -> DirectPhaseMeasurement | None:
        ...

    def _switch_off_too_short(self, charger_entry_id: str, now: float) -> bool:
        ...

    def _switched_draw_a(self, charger_controller: Any, wiring: dict[str, Any], phases: int) -> float | None:
        ...

    def _switched_maximum_a(self, charger_controller: Any) -> float:
        ...

    def _switched_measurement(self, charger_controller: Any, phases: int, phase: PhaseName | None, switched_a: float) -> DirectPhaseMeasurement:
        ...

    def _switched_own_reading(self, charger_controller: Any, phases: int) -> tuple[float, float] | None:
        ...

    def _sync_inverter_meter_issue(self) -> None:
        ...

    def _sync_phase_conflict_issue(self) -> None:
        ...

    def _sync_split_phase_issue(self) -> None:
        ...

    def _sync_unmeasured_phase_issue(self) -> None:
        ...

    def _target_ceiling_a(self, charger_entry_id: str) -> float | None:
        ...

    @staticmethod
    def _target_lowering(decision: RegulatorDecision, previous_setpoint: float | None) -> bool:
        ...

    def _target_mark(self) -> TargetMark | None:
        ...

    def _target_pause_reason(self, charger_entry_id: str, budget: HourBudget | None) -> str | None:
        ...

    def _target_plan_level(self, charger_entry_id: str) -> tuple[float, float] | None:
        ...

    def _target_start_cap(self, charger_entry_id: str) -> float | None:
        ...

    def _tell_target_risk(self) -> None:
        ...

    def _tracked_entity_ids(self) -> list[str]:
        ...

    def _typical_house_kw(self) -> float | None:
        ...

    def _undrawn_a(self, tables: Sequence[dict[str, tuple[float, tuple[PhaseName, ...], float]]], *, exclude: str | None) -> dict[PhaseName, float]:
        ...

    def _unmeasured_phase(self) -> bool:
        ...

    def _unmeasured_sign_now(self, amps: Mapping[str, float | None], volts: Mapping[str, float | None]) -> UnmeasuredSign | None:
        ...

    def _unread_pause_held_for_export(self, charger_entry_id: str, decision: RegulatorDecision, fresh: SiteCapacityResult, max_age_s: float) -> bool:
        ...

    def _update_charge_writers(self) -> None:
        ...

    def _update_current_sign(self) -> None:
        ...

    def _update_direction_history(self) -> None:
        ...

    def _update_measurement_lost(self) -> None:
        ...

    def _update_unread(self) -> None:
        ...

    def _voltage_phase_value(self, entity_id: str | None) -> PhaseValue:
        ...

    def _with_credits(self, requests: list[ChargerRequest], *, commit: bool=...) -> list[ChargerRequest]:
        ...

    def _worked_out_import_target(self, set_kw: float, now: datetime, known_key: Any=...) -> tuple[Any, Any]:
        ...

    @staticmethod
    def _write_margin_a(charger_controller: object) -> float:
        ...

    def _writer_direction_known(self, charger_entry_id: str) -> bool:
        ...

    def _written_at_reading(self, charger_entry_id: str, written: float | None, reading_at: datetime | None) -> float | None:
        ...

    def _yield_stepper_for(self, charger_entry_id: str) -> YieldStepper:
        ...

    def _yield_verdict_under_target(self, charger_entry_id: str, decision: RegulatorDecision, verdict: YieldVerdict, previous_setpoint: float | None) -> YieldVerdict | None:
        ...

    @property
    def active_control_enabled(self) -> bool:
        ...

    def active_control_writes(self, charger_entry_id: str) -> bool:
        ...

    def add_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        ...

    async def async_disable_active_control(self) -> RestoreReport:
        ...

    async def async_enable_active_control(self) -> str:
        ...

    async def async_initialize(self) -> None:
        ...

    def async_later_departure(self, charger_entry_id: str, *, for_departure: int | None=..., to: int | None=..., source: str | None=...) -> str | None:
        ...

    def async_release_import_target(self, charger_entry_id: str, *, for_departure: int | None=..., source: str | None=...) -> str | None:
        ...

    @staticmethod
    async def async_remove_released(hass: HomeAssistant, entry_id: str) -> None:
        ...

    async def async_shutdown(self, deadline: float | None=...) -> None:
        ...

    def async_start_backfill(self) -> bool:
        ...

    def async_take_what_fits(self, charger_entry_id: str, *, for_departure: int | None=..., source: str | None=...) -> str | None:
        ...

    def balancing_pause(self, charger_entry_id: str) -> BalancingPauseState | None:
        ...

    def balancing_resume_snapshot(self) -> dict[str, dict[str, Any]]:
        ...

    def battery_aggregate_power(self) -> PhaseValue | None:
        ...

    def battery_entity_ids(self) -> list[str]:
        ...

    def battery_live_w(self) -> tuple[bool, float | None]:
        ...

    @property
    def battery_probe_snapshot(self) -> dict[str, dict[str, Any]]:
        ...

    def cadence_entity_ids(self) -> list[str]:
        ...

    @property
    def capability_snapshot(self) -> SiteCapabilitySnapshot:
        ...

    def charger_allowed_a(self, charger_entry_id: str) -> float | None:
        ...

    def charger_measured_current(self, charger_entry_id: str) -> DirectPhaseMeasurement | None:
        ...

    def charger_min_current_a(self, charger_entry_id: str) -> float:
        ...

    def charger_phase_snapshot(self) -> dict[str, dict[str, Any]]:
        ...

    def charger_priority(self, charger_entry_id: str) -> str | int:
        ...

    def dead_phases_snapshot(self) -> dict[str, Any]:
        ...

    def demand_zone(self) -> str:
        ...

    @property
    def direction_never_known(self) -> bool:
        ...

    def drop_later_departure(self, charger_entry_id: str, reason: str=...) -> None:
        ...

    def effective_import_target_kw(self, set_kw: float | None) -> float | None:
        ...

    def followed_phase(self, charger_entry_id: str) -> PhaseName | None:
        ...

    def grid_power_snapshot(self) -> dict[str, Any]:
        ...

    def grid_sign_flag(self, kind: str) -> bool | None:
        ...

    def grid_sign_snapshot(self) -> dict[str, Any]:
        ...

    def grid_sign_warned(self, kind: str) -> bool:
        ...

    def grid_total_power(self) -> PhaseValue | None:
        ...

    def grid_total_reading(self) -> tuple[float | None, str]:
        ...

    def has_battery_reading(self) -> bool:
        ...

    def heartbeat_entity_ids(self) -> list[str]:
        ...

    @property
    def history_samples(self) -> dict[str, Any]:
        ...

    @property
    def hour_feed_stalled(self) -> bool:
        ...

    @property
    def hybrid_snapshot(self) -> dict[str, dict[str, Any]]:
        ...

    def import_target_charger_row(self, charger_entry_id: str) -> list[Any]:
        ...

    def import_target_holds(self, charger_entry_id: str) -> bool:
        ...

    def import_target_plan_kw(self, charger_entry_id: str) -> float | None:
        ...

    def import_target_plan_kw_by_hour(self, charger_entry_id: str) -> dict[datetime, float] | None:
        ...

    def import_target_row(self) -> list[Any]:
        ...

    def import_target_snapshot(self) -> dict[str, Any]:
        ...

    def import_target_status(self, charger_entry_id: str) -> ImportTargetStatus | None:
        ...

    @property
    def lasting_measurement_problem(self) -> MeasurementProblem | None:
        ...

    def later_departure_for(self, charger_entry_id: str) -> tuple[datetime, datetime] | None:
        ...

    def load_balancing_entity_ids(self) -> list[str]:
        ...

    def load_balancing_limit(self, charger_entry_id: str) -> tuple[float | None, str | None]:
        ...

    @property
    def load_balancing_slow_meters(self) -> dict[str, float]:
        ...

    def measurement_entity_ids(self) -> list[str]:
        ...

    def measurement_lost_snapshot(self) -> dict[str, Any]:
        ...

    @property
    def measurement_problem(self) -> MeasurementProblem | None:
        ...

    def measurement_result(self) -> SiteCapacityResult:
        ...

    @property
    def membership_conflicts(self) -> list[SiteMembershipConflict]:
        ...

    def meter_entity_ids(self) -> list[str]:
        ...

    def meter_freeze_snapshot(self) -> dict[str, Any]:
        ...

    def note_charger_write(self, charger_entry_id: str, amps: float, reason: str) -> None:
        ...

    def notify_solar_surplus_changed(self) -> None:
        ...

    def phase_entities(self) -> dict[PhaseName, str | None]:
        ...

    def plan_hold_kw_at(self, start: datetime, target_kw: float | None, level: Any) -> float | None:
        ...

    def plan_minimum_kw(self, charger_entry_id: str) -> float:
        ...

    def prices_end(self, now: datetime) -> datetime | None:
        ...

    def reading_instants(self, entity_ids: list[str]) -> tuple[datetime | None, dict[str, list[datetime]]]:
        ...

    def reckoned_phases(self, charger_entry_id: str) -> tuple[int, PhaseName | None]:
        ...

    @property
    def regulator_decision_log(self) -> list[dict[str, Any]]:
        ...

    def release_start_caps(self) -> None:
        ...

    def report_interval_s(self, entity_id: str) -> float | None:
        ...

    @property
    def rerendering(self) -> bool:
        ...

    def reserve_start(self, charger_entry_id: str, amps: float | None) -> None:
        ...

    @property
    def site_phases(self) -> tuple[PhaseName, ...]:
        ...

    @property
    def slow_meters(self) -> dict[str, float]:
        ...

    def soft_level_rate_kw(self, now: datetime) -> float | None:
        ...

    def solar_accepts(self, value: PhaseValue | None, entity_ids: list[str]) -> bool:
        ...

    @property
    def solar_surplus_snapshot(self) -> dict[str, dict[str, Any]]:
        ...

    def start_allowance_a(self, charger_entry_id: str) -> float | None:
        ...

    def start_credit_snapshot(self) -> dict[str, dict[str, Any]]:
        ...

    def target_quarter(self, now: datetime) -> bool:
        ...

    def unread_safety_cases(self, _now: datetime) -> list[SafetyCase] | None:
        ...

    @property
    def yield_stepping_snapshot(self) -> dict[str, dict[str, Any]]:
        ...
