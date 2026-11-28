"""The home battery beside the car: its power on fresh readings and its recent rise, whether it fills the fuse as a car
starts, the band in which a lowering is only the battery holding the grid at the limit, and its live power on the AC
side for the hour tracker and the import target."""

from __future__ import annotations

from typing import Any

from ...const import (
    CONF_BATTERY_AGGREGATE_POWER_ENTITY,
    CONF_DERIVED_ENTITIES,
    CONF_MAX_AGE_S,
    CONF_PHASE_WIRING,
    CONF_YIELD_STEPPING_ENABLED,
    DEFAULT_MAX_AGE_S,
    DEFAULT_YIELD_STEPPING_ENABLED,
    MEASUREMENT_MODE_DERIVED,
    SOLAR_PRIORITY_BATTERY_FIRST,
    SOLAR_PRIORITY_CAR_FIRST,
)
from ..priority import solar_priority
from ..battery_probe import car_minimum_power_w, held_band_a, PROBE_IDLE_BELOW_A, within_held_band
from ..regulator import RegulatorDecision
from ..site_capacity import PhaseName, PHASES, SiteCapacityResult
from .const import BATTERY_RISE_WINDOW_S, LIMIT_BATTERY_CHARGING_W


class BatteryRules:
    """A mixin of `SiteCapacityController`, on its state (see the module)."""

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
