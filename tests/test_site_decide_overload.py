"""The overload's and a regulated step's pure decisions (`site/site_capacity_controller/decide/overload.py`), on plain
values: no Home Assistant, no charger, no clock."""

from __future__ import annotations

import pytest

from custom_components.spotnav.execution.yield_stepping import YieldVerdict
from custom_components.spotnav.site.regulator import PhaseDecisionBasis, RegulatorDecision
from custom_components.spotnav.site.site_capacity_controller.decide import overload as d
from custom_components.spotnav.site.site_capacity_controller.decide.reasons import (
    REASON_CHARGER_MEASUREMENT_UNUSABLE,
    REASON_IMPORT_TARGET_HELD,
    REASON_IMPORT_TARGET_PAUSED,
    REASON_MAGNITUDE_LOWERING,
    REASON_MAGNITUDE_RAISE,
)

OVERLOAD = "reducing_current_due_to_active_import_overload"


def _basis(amps: float | None = 10.0, age: float | None = 5.0, requested: float | None = 16.0) -> PhaseDecisionBasis:
    return PhaseDecisionBasis(None, None, amps, age, requested, None, None)


def _decision(
    proposed: float | None = 10.0,
    reason: str = "increase",
    basis: dict | None = None,
    *,
    overload: bool = False,
    overloaded: frozenset = frozenset(),
) -> RegulatorDecision:
    return RegulatorDecision(
        proposed_current_a=proposed,
        reason=reason,  # type: ignore[arg-type]
        limiting_phase="L1",
        basis={"L1": _basis()} if basis is None else basis,
        overload=overload,
        overloaded_phases=overloaded,
    )


def _verdict(action: str = "write", current: float | None = 8.0, reason: str = "step", **kw) -> YieldVerdict:
    return YieldVerdict(
        action=action,  # type: ignore[arg-type]
        current_a=current,
        reason=reason,  # type: ignore[arg-type]
        urgent=False,
        state="idle",  # type: ignore[arg-type]
        y=None,
        y_age_s=None,
        reference_a={},
        **kw,
    )


def test_a_must_lower_is_an_import_overload_or_one_by_magnitude() -> None:
    assert d.is_must_lower(_decision(reason=OVERLOAD))
    assert d.is_must_lower(_decision(reason="legalised_pause", overload=True))
    assert d.is_must_lower(_decision(reason=REASON_MAGNITUDE_LOWERING))
    assert not d.is_must_lower(_decision(reason=REASON_IMPORT_TARGET_HELD))


@pytest.mark.parametrize(
    ("previous", "charging", "pending", "settling", "proposed", "forgets"),
    [
        (None, True, False, False, 10.0, False),  # nothing remembered
        (0.0, True, False, False, 10.0, True),  # a pause, charging again
        (0.0, False, True, False, 10.0, True),  # a start on its way
        (0.0, False, False, False, 10.0, False),  # still off
        (6.0, True, False, False, 10.0, False),  # at the minimum is no pause
        (5.99, True, False, False, 10.0, True),  # just below it is
        (0.0, True, False, True, 0.0, False),  # our stop settles and the proposal is a pause again
        (0.0, True, False, True, 6.0, True),  # settling, but a current is asked for
    ],
)
def test_a_remembered_pause_is_forgotten_only_once_the_charger_charges_again(
    previous, charging, pending, settling, proposed, forgets
) -> None:
    assert (
        d.forgets_pause(
            previous_setpoint=previous,
            min_current_a=6.0,
            charging=charging,
            start_pending=pending,
            stop_settling=settling,
            proposed=proposed,
        )
        is forgets
    )


@pytest.mark.parametrize(
    ("written", "settling", "reads"),
    [(None, False, False), (10.0, False, True), (10.0, True, True), (0.0, False, True), (0.0, True, False)],
)
def test_the_charger_reading_counts_unless_our_stop_settles(written, settling, reads) -> None:
    assert d.reads_from_charger(written_a=written, min_current_a=6.0, stop_settling=settling) is reads


def test_the_highest_basis_current_skips_unknown_phases() -> None:
    decision = _decision(basis={"L1": _basis(8.0), "L2": _basis(None), "L3": _basis(11.0)})
    assert d.highest_basis_current(decision) == 11.0
    assert d.highest_basis_current(_decision(basis={"L1": _basis(None)})) is None
    assert d.highest_basis_current(_decision(basis={})) is None


@pytest.mark.parametrize(
    ("proposed", "previous", "on_charger", "overload", "expected"),
    [
        # Not an overload: nothing moves, no lowering is due.
        (10.0, 16.0, None, False, (10.0, 16.0, False, False)),
        # An overload below what was written: due.
        (10.0, 16.0, None, True, (10.0, 16.0, True, False)),
        # An overload at what was written: nothing to lower.
        (16.0, 16.0, None, True, (16.0, 16.0, False, False)),
        # Nothing known on the charger: due.
        (10.0, None, None, True, (10.0, None, True, False)),
        # The charger reads above what was written: the proposal is capped there, lowered from the reading.
        (14.0, 10.0, 15.0, True, (10.0, 15.0, True, True)),
        (8.0, 10.0, 15.0, True, (8.0, 15.0, True, False)),
        # A charger reading without anything written changes nothing.
        (14.0, None, 15.0, True, (14.0, None, True, False)),
    ],
)
def test_a_regulated_step_starts_from_what_is_on_the_charger(proposed, previous, on_charger, overload, expected) -> None:
    start = d.step_start(proposed=proposed, previous_setpoint=previous, on_charger=on_charger, overload=overload)
    assert (start.proposed, start.previous_setpoint, start.lowering_due, start.capped) == expected
    assert start.overload is overload


@pytest.mark.parametrize(
    ("settling", "reason", "proposed", "previous", "held"),
    [
        (False, "increase", 16.0, 10.0, False),
        (True, "increase", 16.0, 10.0, True),  # a raise waits
        (True, "increase", 10.0, 10.0, True),  # so does no change
        (True, "decrease", 8.0, 10.0, False),  # a lowering acts
        (True, OVERLOAD, 16.0, 10.0, False),  # a must-lower always acts
        (True, REASON_MAGNITUDE_LOWERING, 16.0, 10.0, False),
        (True, "increase", None, 10.0, True),
        (True, "increase", 8.0, None, True),  # nothing written: held
    ],
)
def test_a_phase_switch_holds_all_but_a_lowering(settling, reason, proposed, previous, held) -> None:
    decision = _decision(proposed, reason)
    assert d.held_while_phases_settle(settling=settling, decision=decision, previous_setpoint=previous) is held


@pytest.mark.parametrize(
    ("proposed", "reason", "paused", "route"),
    [
        (None, "phase_direction_unknown", True, "resume_direction_unknown"),
        (None, "phase_direction_unknown_at_charge_start", True, "resume_direction_unknown"),
        (None, "phase_direction_unknown", False, "no_proposal"),
        (None, REASON_CHARGER_MEASUREMENT_UNUSABLE, True, "resume_or_probe_unusable"),
        (None, REASON_CHARGER_MEASUREMENT_UNUSABLE, False, "no_proposal"),
        (None, OVERLOAD, True, "no_proposal"),
        (8.0, REASON_MAGNITUDE_LOWERING, False, "magnitude_lowering"),
        (8.0, REASON_MAGNITUDE_RAISE, True, "magnitude_raise"),
        (8.0, OVERLOAD, True, None),
    ],
)
def test_the_route_a_decision_takes(proposed, reason, paused, route) -> None:
    assert d.route_by_decision(_decision(proposed, reason), paused_by_balancing=paused) == route


@pytest.mark.parametrize(
    ("due", "previous", "proposed", "paused", "held"),
    [
        (False, 0.0, 10.0, True, True),
        (True, 0.0, 10.0, True, False),  # a lowering is due
        (False, 0.0, 10.0, False, False),  # not paused by balancing
        (False, 6.0, 10.0, True, False),  # at the minimum: not a pause
        (False, 0.0, 0.0, True, False),  # no raise
        (False, None, 10.0, True, False),
    ],
)
def test_a_raise_of_a_balancing_pause_is_left_to_the_resume(due, previous, proposed, paused, held) -> None:
    assert (
        d.raise_held_while_paused(
            lowering_due=due, previous_setpoint=previous, min_current_a=6.0, proposed=proposed, paused_by_balancing=paused
        )
        is held
    )


@pytest.mark.parametrize(
    ("rule", "guarded", "proposed", "overload", "previous", "taken"),
    [
        (None, 9.0, 10.0, False, 12.0, False),  # the guard said nothing
        ("up_margin", 10.0, 10.0, False, 8.0, False),  # nothing changed
        ("up_margin", 9.0, 10.0, False, 8.0, True),
        ("in_flight", 12.0, 9.0, True, 12.0, False),  # an overload is never held at what it has
        ("in_flight", 12.0, 9.0, True, None, False),
        ("trim", 10.0, 9.0, True, 12.0, True),  # its gentler lowering is taken
    ],
)
def test_the_guard_is_taken_but_never_holds_an_overload(rule, guarded, proposed, overload, previous, taken) -> None:
    assert (
        d.guard_taken(rule=rule, guarded_a=guarded, proposed=proposed, overload=overload, previous_setpoint=previous)
        is taken
    )


def test_the_stepper_judges_an_overload_only_on_a_verified_yield_below_its_ceiling() -> None:
    assert not d.yield_judges_overload(None)
    assert not d.yield_judges_overload(_verdict())
    assert d.yield_judges_overload(_verdict(yield_verified=True))
    assert d.yield_judges_overload(_verdict(battery_share_step=True))
    assert not d.yield_judges_overload(_verdict(reason="passthrough_ceiling", yield_verified=True))


@pytest.mark.parametrize(
    ("proposed", "previous", "verdict", "target"),
    [
        (10.0, 16.0, None, 10.0),
        (10.0, 16.0, _verdict(current=8.0), 8.0),  # the stepper's lowering is lower: taken
        (10.0, 16.0, _verdict(current=12.0), 10.0),  # higher: the overload's
        (10.0, 16.0, _verdict(current=17.0), 10.0),  # no lowering at all
        (10.0, None, _verdict(current=8.0), 10.0),  # nothing written to lower from
        (10.0, 16.0, _verdict("hold", None), 10.0),
    ],
)
def test_an_overload_lowers_to_the_lower_of_its_own_and_the_steppers(proposed, previous, verdict, target) -> None:
    assert d.overload_target_a(proposed=proposed, previous_setpoint=previous, verdict=verdict) == target


@pytest.mark.parametrize(
    ("target", "previous", "setpoint", "already"),
    [
        (9.7, 16.0, 9, False),
        (9.9999999999, 16.0, 10, False),  # a float a hair below a whole amp is that amp
        (16.0, 16.0, 16, True),
        (16.4, 16.0, 16, True),
        (0.0, None, 0, False),  # a pause with nothing written
        (5.0, 6.0, 5, False),
    ],
)
def test_a_must_lower_cuts_whole_amps_down(target, previous, setpoint, already) -> None:
    cut = d.must_lower_cut(target, previous)
    assert (cut.setpoint, cut.already_lowered) == (setpoint, already)
    assert isinstance(cut.setpoint, int)


def test_the_phases_a_cut_again_is_judged_on() -> None:
    decision = _decision(basis={"L1": _basis(), "L2": _basis(), "L3": _basis()}, overloaded=frozenset({"L2"}))
    margins = {"L1": -0.1, "L2": 3.0, "L3": None}
    assert d.over_basis_phases(decision, margins) == ["L1", "L2"]
    assert d.over_basis_phases(decision, {"L1": 0.0, "L2": 0.0, "L3": 0.0}) == ["L2"]


def test_the_readings_and_their_times() -> None:
    decision = _decision(basis={"L1": _basis(10.0, 4.0), "L2": _basis(None, None)})
    assert d.basis_readings(decision, 100.0) == [(10.0, 96.0), (None, None)]
    assert d.charger_read_at(decision, 100.0) is None  # one age unknown
    assert d.charger_read_at(_decision(basis={"L1": _basis(age=4.0), "L2": _basis(age=9.0)}), 100.0) == 91.0
    assert d.charger_read_at(_decision(basis={}), 100.0) is None
    assert d.newest_read_at([None, 7.0, 3.0], 100.0) == 97.0
    assert d.newest_read_at([None], 100.0) is None
    assert d.newest_read_at([], 100.0) is None


@pytest.mark.parametrize(
    ("reported", "signed", "age", "read_at"),
    [(50.0, 1.0, 2.0, 50.0), (None, 1.0, 2.0, 99.0), (None, None, 2.0, 98.0), (None, None, None, None)],
)
def test_a_phase_reading_time_prefers_its_report(reported, signed, age, read_at) -> None:
    assert d.phase_read_at(reported_at=reported, signed_age_s=signed, age_s=age, now=100.0) == read_at


@pytest.mark.parametrize(
    ("reason", "proposed", "previous", "lowering"),
    [
        (REASON_IMPORT_TARGET_HELD, 8.0, 10.0, True),
        (REASON_IMPORT_TARGET_PAUSED, 0.0, 10.0, True),
        (REASON_IMPORT_TARGET_HELD, 10.0, 10.0, False),
        (REASON_IMPORT_TARGET_HELD, 12.0, 10.0, False),  # a raise
        (REASON_IMPORT_TARGET_HELD, 8.0, None, False),
        (OVERLOAD, 8.0, 10.0, False),  # the fuse's, not the target's
    ],
)
def test_the_import_targets_lowering(reason, proposed, previous, lowering) -> None:
    assert d.target_lowering(_decision(proposed, reason), previous) is lowering


@pytest.mark.parametrize(
    ("decision", "reason", "target_pause", "target_lowering", "must"),
    [
        (_decision(reason=OVERLOAD), "deadband", False, False, True),
        (_decision(), "protection", False, False, True),
        (_decision(), "urgent", False, False, True),
        (_decision(), "urgent", True, False, False),  # the target's pause of a switch-only charger
        (_decision(), "urgent", False, True, False),  # the target's urgent lowering
        (_decision(), "dwell", False, False, False),
    ],
)
def test_which_writes_go_out_as_must_lower(decision, reason, target_pause, target_lowering, must) -> None:
    assert (
        d.write_must_lower(
            decision=decision, damping_reason=reason, target_pause=target_pause, target_lowering=target_lowering
        )
        is must
    )


@pytest.mark.parametrize(
    ("verdict", "proposed", "lowering", "ceiling", "expected"),
    [
        # The target's own lowering keeps only a stepper write lower still.
        (_verdict(current=7.0), 8.0, True, None, 7.0),
        (_verdict(current=9.0), 8.0, True, None, None),
        (_verdict("hold", None), 8.0, True, None, None),
        # Otherwise a write at or below the proposal is kept as it is.
        (_verdict(current=8.0), 8.0, False, 5.0, 8.0),
        (_verdict("hold", None), 8.0, False, 5.0, "same"),
        # Above it: no higher than the ceiling, taken at it in whole amps down.
        (_verdict(current=12.0), 8.0, False, None, 12.0),
        (_verdict(current=12.0), 8.0, False, 13.0, 12.0),
        (_verdict(current=12.0), 8.0, False, 10.6, 10.0),
        (_verdict(current=12.0), 8.0, False, 8.9, None),  # no step up at the ceiling
        (_verdict(current=12.0), 4.0, False, 5.5, None),  # below the minimum
    ],
)
def test_the_steppers_verdict_under_the_import_target(verdict, proposed, lowering, ceiling, expected) -> None:
    kept = d.verdict_under_target(
        verdict=verdict, proposed=proposed, target_lowering=lowering, ceiling_a=ceiling, min_current_a=6.0
    )
    if expected == "same":
        assert kept is verdict
    elif expected is None:
        assert kept is None
    else:
        assert kept is not None and kept.current_a == expected
        if expected != verdict.current_a:
            assert kept.reaches_request is False
    needs = d.needs_target_ceiling(verdict=verdict, proposed=proposed, target_lowering=lowering)
    if not needs:
        # Read nowhere it does not matter: no ceiling gives the same answer.
        assert d.verdict_under_target(
            verdict=verdict, proposed=proposed, target_lowering=lowering, ceiling_a=None, min_current_a=0.0
        ) == kept


@pytest.mark.parametrize(
    ("hour", "held", "proposed", "previous", "restores"),
    [
        (1, (1, 10.0), 9.0, 7.0, True),
        (1, (1, 10.0), 10.0, 7.0, True),
        (1, (1, 10.0), 11.0, 7.0, False),  # above what it held
        (1, (0, 10.0), 9.0, 7.0, False),  # another hour's
        (None, (1, 10.0), 9.0, 7.0, False),
        (1, None, 9.0, 7.0, False),
        (1, (1, 10.0), 7.0, 7.0, False),  # no raise
        (1, (1, 10.0), 9.0, None, False),
    ],
)
def test_a_raise_that_gives_back_the_targets_lowering(hour, held, proposed, previous, restores) -> None:
    assert (
        d.restores_target_lowering(budget_hour=hour, held=held, proposed=proposed, previous_setpoint=previous)
        is restores
    )


def test_the_batterys_charge_current_is_the_smallest_gain() -> None:
    assert d.battery_charge_a(("L1", "L2"), {"L1": 9.0, "L2": 6.0}, {"L1": 4.0, "L2": 5.0}) == 1.0
    assert d.battery_charge_a(("L1",), {"L1": 3.0}, {"L1": 4.0}) == 0.0  # never negative
    assert d.battery_charge_a(("L1", "L2"), {"L1": 9.0, "L2": None}, {"L1": 4.0, "L2": 5.0}) is None
    assert d.battery_charge_a((), {}, {}) is None


@pytest.mark.parametrize(
    ("proposed", "again", "previous", "measured", "on_charger", "expected"),
    [
        (8.0, 9.0, 12.0, 11.0, None, (8.0, 12.0, True)),
        (8.0, 7.0, 12.0, 11.0, None, (7.0, 12.0, True)),  # the fresh one is lower
        (12.0, 13.0, 12.0, 11.0, None, (12.0, 12.0, False)),  # not a lowering
        (8.0, 9.0, None, 11.0, None, (8.0, None, True)),  # from the charger's reading
        (8.0, 9.0, None, None, None, (8.0, None, False)),  # nothing known
        # The charger reads above what was written: never above what was written, lowered from the reading.
        (14.0, 14.0, 10.0, 15.0, 15.0, (10.0, 15.0, True)),
    ],
)
def test_a_lowering_on_the_magnitude(proposed, again, previous, measured, on_charger, expected) -> None:
    lowering = d.magnitude_lowering(
        proposed=proposed, again_a=again, previous_setpoint=previous, measured_a=measured, on_charger=on_charger
    )
    assert (lowering.setpoint, lowering.previous_setpoint, lowering.lowers) == expected


@pytest.mark.parametrize(
    ("drawn", "previous", "rooms", "reserved", "proposed", "again", "floor", "base", "setpoint"),
    [
        (8.0, None, [5.0, 6.0], [0.0, 0.0], 16.0, 16.0, 6.0, 8.0, 13),
        (8.0, 7.0, [5.0], [0.0], 16.0, 16.0, 6.0, 7.0, 12),  # from what was written, not the stale reading
        (8.0, None, [5.0], [2.5], 16.0, 16.0, 6.0, 8.0, 10),  # less what others' writes have not drawn
        (8.0, None, [1.0], [2.5], 16.0, 16.0, 6.0, 8.0, 8),  # a room taken up is no room, never less
        (8.0, None, [5.0], [0.0], 10.0, 11.0, 6.0, 8.0, 10),  # never above the proposal
        (8.0, None, [5.0, None], [0.0, 0.0], 16.0, 16.0, 6.0, 8.0, None),  # a room unknown
        (3.0, None, [2.5], [0.0], 16.0, 16.0, 3.77, 3.0, 5),
        (3.0, None, [0.8], [0.0], 16.0, 16.0, 3.77, 3.0, 3.77),  # a DC charger's floor as it is
    ],
)
def test_a_raise_on_the_magnitude(drawn, previous, rooms, reserved, proposed, again, floor, base, setpoint) -> None:
    raised = d.magnitude_raise(
        drawn_a=drawn,
        previous_setpoint=previous,
        rooms_a=rooms,
        reserved_a=reserved,
        proposed=proposed,
        again_a=again,
        floor_a=floor,
    )
    assert (raised.base, raised.setpoint) == (base, setpoint)


@pytest.mark.parametrize(
    ("setpoint", "base", "previous", "raises"),
    [(10, 8.0, None, True), (8, 8.0, None, False), (10, 8.0, 10.0, False), (11, 8.0, 10.0, True)],
)
def test_what_is_a_raise(setpoint, base, previous, raises) -> None:
    assert d.is_a_raise(setpoint, base=base, previous_setpoint=previous) is raises
