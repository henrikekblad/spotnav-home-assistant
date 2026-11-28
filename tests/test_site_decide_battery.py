"""The home battery's pure decisions beside the car (`site/site_capacity_controller/decide/battery.py`)."""

from __future__ import annotations

from dataclasses import replace

import pytest

from custom_components.spotnav.const import MEASUREMENT_MODE_DERIVED, MEASUREMENT_MODE_DIRECT
from custom_components.spotnav.site.battery_probe import HELD_BAND_A
from custom_components.spotnav.site.regulator import PhaseDecisionBasis, RegulatorDecision
from custom_components.spotnav.site.site_capacity import PHASES, PhaseValue, SiteCapacityResult
from custom_components.spotnav.site.site_capacity_controller.decide import battery as d


def _fresh(**changes) -> SiteCapacityResult:
    base = SiteCapacityResult(
        state="observing",
        reason="ok",
        measurement_mode=MEASUREMENT_MODE_DERIVED,  # type: ignore[arg-type]
        confidence="high",  # type: ignore[arg-type]
        measured_phase_current_a={phase: 19.0 for phase in PHASES},
        phase_age_s={phase: 1.0 for phase in PHASES},
        phase_headroom_a={phase: 1.0 for phase in PHASES},
        limiting_phase="L1",
        max_age_s=120.0,
        allocations=(),
        measured_margin_a={phase: 1.0 for phase in PHASES},
        phase_voltage_v={phase: 230.0 for phase in PHASES},
    )
    return replace(base, **changes)


def _decision(proposed: float | None, requested: float | None = 16.0, phases=("L1",)) -> RegulatorDecision:
    basis = PhaseDecisionBasis(None, None, 10.0, 1.0, requested, None, None)
    return RegulatorDecision(proposed, "decrease", "L1", {phase: basis for phase in phases})  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("reading", "watts"),
    [
        (None, None),
        (PhaseValue(2000.0, age_s=5.0), 2000.0),
        (PhaseValue(2000.0, age_s=121.0), None),  # too old
        (PhaseValue(2000.0, age_s=None), None),  # age unknown
        (PhaseValue(None, age_s=5.0, problem="unavailable"), None),
        (PhaseValue(-800.0, age_s=0.0), -800.0),  # discharging is a reading too
    ],
)
def test_the_batterys_fresh_power(reading, watts) -> None:
    assert d.fresh_battery_w(reading, 120.0) == watts


@pytest.mark.parametrize(
    ("watts", "recent", "takes"),
    [
        (None, [], False),
        (300.0, [], True),  # charging at the threshold
        (299.0, [], False),
        (299.0, [-10.0], True),  # risen by the threshold and taking power
        (200.0, [-100.0, 50.0], True),
        (0.0, [-400.0], False),  # risen, but not taking power
        (100.0, [0.0], False),
    ],
)
def test_the_battery_takes_the_fuse_charging_or_rising(watts, recent, takes) -> None:
    assert d.battery_takes_the_fuse(watts=watts, recent_w=recent, charging_w=300.0) is takes


def test_the_held_bands_voltages_are_only_the_sites_own() -> None:
    entities = {"L1": {"voltage": "sensor.v1"}, "L2": {"power": "sensor.p2"}, "L3": {"voltage": "sensor.v3"}}
    fresh = _fresh(
        phase_liveness={"L1": "fresh", "L2": "fresh", "L3": "confirmed_unchanged"},
        phase_age_s={"L1": 1.0, "L2": 1.0, "L3": None},
        phase_voltage_v={"L1": 236.0, "L2": 231.0, "L3": 229.0},
    )
    # L2 has no voltage entity, L3's unchanged reading has no known age.
    assert d.held_band_voltages_v(fresh, entities) == {"L1": 236.0, "L2": None, "L3": None}
    fresh = replace(fresh, phase_age_s={"L1": 1.0, "L2": 1.0, "L3": 30.0})
    assert d.held_band_voltages_v(fresh, entities)["L3"] == 229.0
    assert d.held_band_voltages_v(replace(fresh, measurement_mode=MEASUREMENT_MODE_DIRECT), entities) == dict.fromkeys(
        PHASES
    )


def test_the_held_band_without_a_voltage_is_the_plain_band() -> None:
    bands = d.held_bands_a(_fresh(), dict.fromkeys(PHASES))
    assert bands == {phase: HELD_BAND_A for phase in PHASES}
    # An unknown limit still has the plain band.
    assert d.held_bands_a(_fresh(measured_margin_a={"L1": None, "L2": 1.0, "L3": 1.0}), dict.fromkeys(PHASES))[
        "L1"
    ] == HELD_BAND_A


_CHARGING = PhaseValue(5000.0, age_s=1.0)


@pytest.mark.parametrize(
    ("proposed", "previous", "margins", "battery", "fresh_state", "holds"),
    [
        (10.0, 16.0, {"L1": -0.5}, _CHARGING, "observing", True),
        (10.0, 16.0, {"L1": -(HELD_BAND_A + 0.1)}, _CHARGING, "observing", False),  # above the band
        (16.0, 16.0, {"L1": -0.5}, _CHARGING, "observing", False),  # no reduction
        (10.0, None, {"L1": -0.5}, _CHARGING, "observing", False),
        (10.0, 16.0, {"L1": -0.5}, PhaseValue(1000.0, age_s=1.0), "observing", False),  # charges less than 6 A
        (10.0, 16.0, {"L1": -0.5}, PhaseValue(5000.0, age_s=500.0), "observing", False),  # stale
        (10.0, 16.0, {"L1": -0.5}, None, "observing", False),
        (10.0, 16.0, {"L1": None}, _CHARGING, "observing", False),  # a margin unknown
        (10.0, 16.0, {"L1": -0.5}, _CHARGING, "invalid_measurements", False),
    ],
)
def test_a_reduction_is_the_battery_holding_the_grid_only_within_its_band(
    proposed, previous, margins, battery, fresh_state, holds
) -> None:
    fresh = _fresh(state=fresh_state, measured_margin_a={"L2": 1.0, "L3": 1.0, **margins})
    assert (
        d.holds_grid_at_limit(
            decision=_decision(proposed),
            fresh=fresh,
            previous_setpoint=previous,
            min_current_a=6.0,
            bands_a=dict.fromkeys(PHASES, HELD_BAND_A),
            battery=battery,
            max_age_s=120.0,
        )
        is holds
    )


def test_a_request_lowered_below_the_proposal_is_no_battery_hold() -> None:
    assert not d.holds_grid_at_limit(
        decision=_decision(10.0, requested=10.0),
        fresh=_fresh(measured_margin_a={"L1": -0.5}),
        previous_setpoint=16.0,
        min_current_a=6.0,
        bands_a=dict.fromkeys(PHASES, HELD_BAND_A),
        battery=_CHARGING,
        max_age_s=120.0,
    )


@pytest.mark.parametrize(
    ("previous", "target", "requested", "charging", "judged"),
    [
        (16.0, 10.0, 16.0, True, True),
        (16.0, 0.0, 16.0, True, True),  # a pause
        (5.0, 0.0, 16.0, True, False),  # below the minimum already
        (16.0, 16.0, 16.0, True, False),  # no cut
        (16.0, 10.0, 12.0, True, False),  # the request was lowered: followed
        (16.0, 10.0, None, True, False),
        (16.0, 10.0, 16.0, False, False),
        (16.0, 10.0, 16.0, None, False),
        (None, 10.0, 16.0, True, False),
    ],
)
def test_which_lowerings_the_battery_may_hold(previous, target, requested, charging, judged) -> None:
    assert (
        d.lowering_needs_judging(
            decision=_decision(target, requested),
            fresh=_fresh(),
            previous_setpoint=previous,
            target_a=target,
            min_current_a=6.0,
            charging=charging,
        )
        is judged
    )
    assert not d.lowering_needs_judging(
        decision=_decision(target, requested, phases=()),
        fresh=_fresh(),
        previous_setpoint=previous,
        target_a=target,
        min_current_a=6.0,
        charging=charging,
    )


@pytest.mark.parametrize(
    ("target", "battery_w", "held"),
    [
        (10.0, 6 * 230.0, True),  # a 6 A cut on one phase: the battery takes it back
        (10.0, 6 * 230.0 - 1, False),
        (0.0, 16 * 230.0, True),  # a pause frees all 16 A
        (0.0, 10 * 230.0, False),
        (10.0, None, False),
    ],
)
def test_a_lowering_is_held_while_the_battery_can_take_back_the_cut(target, battery_w, held) -> None:
    assert (
        d.lowering_held(
            decision=_decision(target),
            fresh=_fresh(measured_margin_a={"L1": -0.5, "L2": 1.0, "L3": 1.0}),
            previous_setpoint=16.0,
            target_a=target,
            min_current_a=6.0,
            bands_a=dict.fromkeys(PHASES, HELD_BAND_A),
            battery_w=battery_w,
        )
        is held
    )


def test_the_battery_covers_the_cars_minimum_on_its_phases() -> None:
    fresh = _fresh()
    assert d.battery_covers_car(PhaseValue(4140.0, age_s=1.0), 120.0, fresh, ("L1", "L2", "L3"), 6.0)
    assert not d.battery_covers_car(PhaseValue(4139.0, age_s=1.0), 120.0, fresh, ("L1", "L2", "L3"), 6.0)
    unknown = _fresh(phase_voltage_v={"L1": 230.0, "L2": None, "L3": 230.0})
    assert not d.battery_covers_car(PhaseValue(9000.0, age_s=1.0), 120.0, unknown, ("L1", "L2"), 6.0)
