"""A rate-limited charger's write margin must never walk a charge down an ampere at a time while the fuse has room.

A beta site (2026-12-18 22:48 UTC): a Charge Amps charger over its cloud (one current write a minute), on a 20 A fuse
with no safety margin, a meter read per phase, yield stepping on. The charger had a rate-limited stop six days before,
so each write kept `rate_limit_margin_a(60 s)` = 1500 W / 230 V, some 6.5 A, free. A person's start went out at 15 A;
the car drew some 0.5 A under that, as cars do, with the house at about 0.6 A. The room left under the fuse (some
4.9 A) was less than the margin, so a raise was out, and the increase path kept the charger at its draw
(`max(min_current_a, current, cap - write_margin_a)`): 14.49 A, rounded down to 14 A, an ampere under what it was set
to. The yield stepper passed that reduction on as urgent, and once the charger's interval allowed it the charger was
written 14 A; the car then drew 13.5 A, and so on: 15, 14, 13, ... 7 A within eight minutes with the site at 15 A of
20 and falling. The margin is there to keep a raise short, never to lower a charge the fuse has room for.

The margin of that night is kept here (`NIGHT_MARGIN_A`): any margin larger than the room left must hold the charger at
its setting. The margin since then (3.0 A at a 60 s interval, `rate_limit_margin_w`) gives the same night its raise.
"""

from __future__ import annotations

import pytest

from custom_components.spotnav.site.regulator import decide_charging_current, rate_limit_margin_w
from custom_components.spotnav.site.site_capacity import (
    PHASES,
    ChargerRequest,
    DerivedPhaseInput,
    DerivedPhaseMeasurement,
    DirectPhaseMeasurement,
    PhaseValue,
    SiteCalculationConfig,
    calculate_site_capacity,
)

AGE = 5.0
VOLTAGE = 230.0
# The Charge Amps' one write a minute, after a rate-limited stop within the week, as that night: some 6.52 A kept free.
NIGHT_MARGIN_A = 1500.0 / VOLTAGE
# The same charger's margin today (`rate_limit_margin_w`): 3.0 A.
WRITE_MARGIN_A = rate_limit_margin_w(60.0) / VOLTAGE


def _site(currents: tuple[float, float, float]):
    """The site as the meter reads it: per-phase current, power and voltage, a 20 A fuse and no safety margin."""
    derived = DerivedPhaseMeasurement(
        *(
            DerivedPhaseInput(
                active_power_w=PhaseValue(amps * VOLTAGE, AGE),
                reactive_power_var=None,
                voltage_v=PhaseValue(VOLTAGE, AGE),
                current_a=PhaseValue(amps, AGE),
            )
            for amps in currents
        )
    )
    config = SiteCalculationConfig(
        main_fuse_a=20.0,
        safety_margin_a=0.0,
        measurement_mode="derived_phase_current",  # type: ignore[arg-type]
        max_age_s=120.0,
        derived=derived,
    )
    return calculate_site_capacity(config, [])


def _proposal(
    site_a: tuple[float, float, float],
    charger_a: tuple[float, float, float],
    set_a: float | None,
    margin_a: float = NIGHT_MARGIN_A,
) -> float | None:
    request = ChargerRequest(
        charger_entry_id="charge_amps",
        requested_current_a=16.0,
        phases=3,
        min_current_a=6.0,
        measured_current_a=DirectPhaseMeasurement(*(PhaseValue(amps, AGE) for amps in charger_a)),
        write_margin_a=margin_a,
        assigned_current_a=set_a,
    )
    decision = decide_charging_current(
        site_result=_site(site_a),
        request=request,
        voltage_by_phase={phase: VOLTAGE for phase in PHASES},
        confirmed_direction_by_phase={phase: "net_import" for phase in PHASES},
        max_age_s=120.0,
    )
    assert decision.reason == "increase_within_safe_uncredited_margin", decision
    return decision.proposed_current_a


@pytest.mark.parametrize(
    ("set_a", "site_a", "charger_a"),
    [
        # The report's passes (UTC): what the charger was set to, the site's and the charger's readings per phase.
        (15.0, (15.06, 15.44, 15.16), (14.49, 14.51, 14.52)),  # 22:49:22, proposed 14
        (14.0, (13.74, 14.27, 13.86), (13.18, 13.32, 13.35)),  # 22:49:54, proposed 13
        (13.0, (16.54, 16.51, 16.4), (12.59, 12.78, 12.7)),  # 22:51:23, proposed 12
        (12.0, (15.3, 15.24, 15.17), (11.43, 11.54, 11.48)),  # 22:51:54, proposed 11
    ],
)
def test_the_reported_passes_keep_the_charger_at_the_current_it_was_set_to(
    set_a: float, site_a: tuple[float, float, float], charger_a: tuple[float, float, float]
) -> None:
    """Each pass of the night: the car draws under what it was set to, the site has more than 3 A of room on every
    phase even were the car to draw all of its setting, but less than the 6.5 A margin, so no raise; and no lowering
    either (the report's proposal was always an ampere under the setting)."""
    assert all(20.0 - site + set_a - car > 3.0 for site, car in zip(site_a, charger_a, strict=True))
    proposed = _proposal(site_a, charger_a, set_a)
    assert proposed is not None and proposed >= set_a, proposed


def test_a_car_drawing_under_its_setting_is_not_walked_down_while_the_fuse_has_room() -> None:
    """The night, pass by pass: whatever the charger is written, the car draws half an ampere under it and the house
    stays at 0.6 A. The site never comes within 4 A of the fuse, so the charger must stay where it was set."""
    house_a = 0.57
    set_a = 15.0
    written = [set_a]
    for _ in range(8):
        car_a = set_a - 0.51
        proposed = _proposal((house_a + car_a,) * 3, (car_a,) * 3, set_a)
        assert proposed is not None
        # What the damper and the charger make of it: the proposal is written as it is (urgent, whole amps).
        set_a = proposed
        written.append(set_a)
    assert written == [15.0] * 9, written


def test_the_setting_is_kept_only_where_the_fuse_alone_allows_it() -> None:
    """Held at the setting only within the fuse's own room: with 0.3 A left under the fuse and the car 0.5 A under its
    15 A, the fuse alone allows 14.8 A, so 14 A; with no setting on record (a first write), the draw as before."""
    assert _proposal((19.7, 19.7, 19.7), (14.5, 14.5, 14.5), 15.0) == 14.0
    assert _proposal((15.06, 15.44, 15.16), (14.49, 14.51, 14.52), None) == 14.0


def _raw_reduce(site_a: float, limit_a: float):
    """The yield stepper's verdict on a raw proposal an ampere under the charger's 15 A, battery idle, at 22:49:22."""
    from custom_components.spotnav.execution.yield_stepping import YieldConfig, YieldObservation, YieldStepper

    stepper = YieldStepper(YieldConfig(ceiling_a=20.0, unverified_ceiling_a=20.0, min_current_a=6.0))
    observation = YieldObservation(
        now=1000.0,
        site_current_a={phase: site_a for phase in PHASES},
        delivered_current_a={phase: 14.5 for phase in PHASES},
        phases=PHASES,
        limit_a={phase: limit_a for phase in PHASES},
    )
    return stepper.observe(14.0, 16.0, 15.0, observation)


def test_a_raw_reduction_is_urgent_only_near_the_limit() -> None:
    """A reduction the regulator proposes with room left is regulation, paced by the damper's deadband and dwell as
    with yield stepping off; within the protection band of the limit, or over it, it is written at once."""
    far = _raw_reduce(15.06, 20.0)
    assert (far.action, far.reason, far.urgent) == ("passthrough", "passthrough_raw_reduce", False)
    near = _raw_reduce(19.2, 20.0)
    assert (near.action, near.reason, near.urgent) == ("passthrough", "passthrough_raw_reduce", True)


def test_today_s_margin_gives_the_night_its_raise_to_the_car_s_16_a() -> None:
    """The night with the margin made smaller (3.0 A at 60 s): at 22:48, the house at some 0.6 A and the car drawing
    14.5 A of its 15 A, the fuse alone allows 19.4 A, less the margin 16.4 A: the car's 16 A, where the night's 6.5 A
    margin held it at 15 A at best."""
    assert WRITE_MARGIN_A == pytest.approx(3.0, abs=0.001)
    site_a = (15.06, 15.44, 15.16)
    charger_a = (14.49, 14.51, 14.52)
    assert _proposal(site_a, charger_a, 15.0, WRITE_MARGIN_A) == 16.0
    assert _proposal(site_a, charger_a, 15.0) == 15.0
    # With the house at its night high (4.5 A on a phase), the margin leaves no raise: held at the setting.
    assert _proposal((19.0, 18.5, 18.6), (14.5, 14.5, 14.5), 15.0, WRITE_MARGIN_A) == 15.0
