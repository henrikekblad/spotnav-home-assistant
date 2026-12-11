"""What the site's entities and diagnostics read besides the result: the evaluation taken once per recompute, the
capability snapshot, and the solar and hybrid state per charger."""

from __future__ import annotations

from typing import Any, TYPE_CHECKING

from ...const import (
    CONF_ACTIVE_CONTROL_ENABLED,
    CONF_CHARGER_ENTRY_IDS,
    CONF_GRID_POWER_SOURCE,
    CONF_MEASUREMENT_MODE,
    CONF_SITE_CURRENT_SIGNED,
    MEASUREMENT_MODE_DIRECT,
)
from ...planning.auto_settings import STRATEGY_HYBRID, STRATEGY_SOLAR
from ...runtime import charger_data, controller_for, domain_data
from ...vehicles.capability import build_capability_snapshot, SiteCapabilitySnapshot
from ..solar_capability import solar_capability
from ..measurement_source import grid_power_source_from_dict
from .state import SiteEvaluation


if TYPE_CHECKING:
    from .host import SiteHost as _Host
else:
    _Host = object


class Diagnostics(_Host):
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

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
                # What the plan counted on (`hybrid_execution.HybridInputs`): the sun as read or corrected, the
                # house's learnt load or the flat baseline, and the trust it gave the sun.
                "sun": state.sun if state else None,
                "house": state.house if state else None,
                "confidence": state.confidence if state else None,
            }
        return snapshot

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
