"""The home battery's part in the overload's decisions, as pure functions: its power on a fresh reading, whether it fills
the fuse as a car starts, the held band per phase, and whether a lowering is only the battery holding the grid at the
limit (`battery.py`, the mixin, reads the battery, the chargers and the settings and calls these)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from ....const import MEASUREMENT_MODE_DERIVED
from ...battery_probe import car_minimum_power_w, held_band_a, within_held_band
from ...regulator import RegulatorDecision
from ...site_capacity import PhaseName, PHASES, PhaseValue, SiteCapacityResult


def fresh_battery_w(battery: PhaseValue | None, max_age_s: float) -> float | None:
    """The battery's power (W, positive while it charges) on a fresh, usable reading, else `None`."""
    if (
        battery is None
        or battery.value is None
        or battery.problem is not None
        or battery.age_s is None
        or battery.age_s > max_age_s
    ):
        return None
    return float(battery.value)


def battery_takes_the_fuse(*, watts: float | None, recent_w: Iterable[float], charging_w: float) -> bool:
    """Whether a battery whose rules apply fills the fuse as a car starts: on a fresh reading (`watts`) it charges at
    least `charging_w`, or it rose by that much from the lowest of its recent readings and now takes power."""
    if watts is None:
        return False
    if watts >= charging_w:
        return True
    lowest = min(recent_w, default=watts)
    return watts > 0.0 and watts - lowest >= charging_w


def held_band_voltages_v(
    fresh: SiteCapacityResult, derived_entities: Mapping[str, Mapping[str, str]]
) -> dict[PhaseName, float | None]:
    """Each phase's voltage the held band may widen on: only one a derived site measures itself (the phase's own
    voltage entity) on a phase whose current is read as it must be for headroom (fresh, or confirmed unchanged at a
    known age); `None` everywhere else."""
    voltages: dict[PhaseName, float | None] = {phase: None for phase in PHASES}
    if fresh.measurement_mode != MEASUREMENT_MODE_DERIVED:
        return voltages
    for phase in PHASES:
        liveness = fresh.phase_liveness.get(phase)
        if not (derived_entities.get(phase) or {}).get("voltage") or not (
            liveness == "fresh" or (liveness == "confirmed_unchanged" and fresh.phase_age_s.get(phase) is not None)
        ):
            continue
        voltages[phase] = fresh.phase_voltage_v.get(phase)
    return voltages


def held_bands_a(fresh: SiteCapacityResult, voltages_v: Mapping[PhaseName, float | None]) -> dict[PhaseName, float]:
    """The held band per phase on this reading: on the limit (what is measured plus the margin) and the voltage."""
    bands: dict[PhaseName, float] = {}
    for phase in PHASES:
        measured = fresh.measured_phase_current_a.get(phase)
        margin = fresh.measured_margin_a.get(phase)
        bands[phase] = held_band_a(None if measured is None or margin is None else measured + margin, voltages_v[phase])
    return bands


def _requested(decision: RegulatorDecision) -> float | None:
    return next((basis.requested_current_a for basis in decision.basis.values()), None)


def holds_grid_at_limit(
    *,
    decision: RegulatorDecision,
    fresh: SiteCapacityResult,
    previous_setpoint: float | None,
    min_current_a: float,
    bands_a: Mapping[PhaseName, float],
    battery: PhaseValue | None,
    max_age_s: float,
) -> bool:
    """Whether a reduction (where the battery's rules apply) is only the battery holding the grid at the limit: it
    lowers the car below what it asked for and below what it has, every phase reads within its band above the limit,
    and the battery charges, on a fresh reading, at least as hard as the car's minimum draws."""
    proposed = decision.proposed_current_a
    requested = _requested(decision)
    if (
        proposed is None
        or requested is None
        or previous_setpoint is None
        or proposed >= previous_setpoint - 1e-9
        or proposed >= requested - 1e-9
        or fresh.state != "observing"
    ):
        return False
    phases = tuple(decision.basis.keys())
    if not phases or not within_held_band(fresh.measured_margin_a, phases, bands_a):
        return False
    return battery_covers_car(battery, max_age_s, fresh, phases, min_current_a)


def battery_covers_car(
    battery: PhaseValue | None,
    max_age_s: float,
    fresh: SiteCapacityResult,
    phases: tuple[PhaseName, ...],
    min_current_a: float,
) -> bool:
    """Whether the battery charges, on a fresh reading, at least as hard as the car draws at its minimum current over
    `phases` (on their voltages; an unknown one judges nothing)."""
    if fresh_battery_w(battery, max_age_s) is None:
        return False
    assert battery is not None and battery.value is not None
    needed_w = car_minimum_power_w(min_current_a, [fresh.phase_voltage_v.get(phase) for phase in phases])
    return needed_w is not None and battery.value >= needed_w


def lowering_needs_judging(
    *,
    decision: RegulatorDecision,
    fresh: SiteCapacityResult,
    previous_setpoint: float | None,
    target_a: float,
    min_current_a: float,
    charging: bool | None,
) -> bool:
    """Whether a lowering (where the battery's rules apply) may be the battery's to hold at all, before its band and
    its power are read: the car charges at its minimum or above, the cut lowers it, and its request is not below
    what it has (a request a person or the plan lowered is followed, never held)."""
    requested = _requested(decision)
    return not (
        not decision.basis
        or previous_setpoint is None
        or previous_setpoint < min_current_a - 1e-9
        or target_a >= previous_setpoint
        or requested is None
        or requested < previous_setpoint - 1e-9
        or fresh.state != "observing"
        or charging is not True
    )


def lowering_held(
    *,
    decision: RegulatorDecision,
    fresh: SiteCapacityResult,
    previous_setpoint: float,
    target_a: float,
    min_current_a: float,
    bands_a: Mapping[PhaseName, float],
    battery_w: float | None,
) -> bool:
    """Whether a lowering that may be the battery's (`lowering_needs_judging`) is held: every phase within its band
    above the limit, and the battery charging, on a fresh reading (`battery_w`), at least as hard as the cut would free
    (all of the car's minimum for a pause)."""
    phases = tuple(decision.basis.keys())
    if not within_held_band(fresh.measured_margin_a, phases, bands_a):
        return False
    cut_a = previous_setpoint - (target_a if target_a >= min_current_a else 0.0)
    needed_w = car_minimum_power_w(cut_a, [fresh.phase_voltage_v.get(phase) for phase in phases])
    return battery_w is not None and needed_w is not None and battery_w >= needed_w
