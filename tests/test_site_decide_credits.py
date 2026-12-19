"""The start and raise credits' bookkeeping as pure decisions (`site/site_capacity_controller/decide/credits.py`)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from custom_components.spotnav.core.electric import PHASE_V
from custom_components.spotnav.site.site_capacity import DirectPhaseMeasurement, PhaseValue
from custom_components.spotnav.site.site_capacity_controller import state
from custom_components.spotnav.site.site_capacity_controller.decide import credits as d

_IDLE = 1.0


def _reading(l1: float | None = 0.0, l2: float | None = 0.0, l3: float | None = 0.0, age: float = 1.0):
    return DirectPhaseMeasurement(
        l1=PhaseValue(l1, age_s=age, problem=None if l1 is not None else "unavailable"),
        l2=PhaseValue(l2, age_s=age, problem=None if l2 is not None else "unavailable"),
        l3=PhaseValue(l3, age_s=age, problem=None if l3 is not None else "unavailable"),
    )


def test_the_records_are_the_controllers() -> None:
    assert state.StartCredit is d.StartCredit and state.RaiseCredit is d.RaiseCredit


def test_what_a_charger_draws() -> None:
    reading = _reading(10.0, None, 2.0)
    assert d.drawn_a(reading, ("L1", "L2", "L3")) == {"L1": 10.0, "L2": 0.0, "L3": 2.0}
    assert d.drawn_a(reading, ("L1", "L3"), [{"L1": 12.0}, {"L3": 1.0}]) == {"L1": 12.0, "L3": 2.0}
    assert d.drawn_a(None, ("L1",), [{"L1": 6.0}]) == {"L1": 6.0}
    assert d.drawn_a(reading, ()) == {}


def test_what_the_others_began_to_draw() -> None:
    drawn = {"a": {"L1": 10.0}, "b": {"L1": 8.0}, "c": {"L1": 2.0}}
    then = {"b": {"L1": 3.0}, "c": {"L1": 5.0}}
    # a is the credited one; b rose by 5, c fell (counts nothing).
    assert d.others_rise_a(drawn, then, "a", "L1") == 5.0
    assert d.others_rise_a(drawn, then, "a", "L2") == 0.0


def test_a_reading_shows_the_car() -> None:
    assert d.shows_car([PhaseValue(0.4), PhaseValue(1.0)], _IDLE)
    assert not d.shows_car([PhaseValue(0.9), PhaseValue(None, problem="unavailable")], _IDLE)
    assert not d.shows_car([], _IDLE)


def _start(battery_w=None, battery_phase_a=None, baseline=None) -> d.StartCredit:
    return d.StartCredit(
        amps=16.0,
        since=0.0,
        baseline_a=baseline or {"L1": 5.0, "L2": 5.0, "L3": 5.0},
        others_a={},
        seq=1,
        battery_w=battery_w,
        battery_phase_a=battery_phase_a,
    )


def test_the_battery_fall_credit_needs_a_reading_then_and_now() -> None:
    site = {"L1": 10.0, "L2": 10.0, "L3": 10.0}
    assert d.battery_fall_credit(_start(), (2000.0, None), site, {}, ("L1",)) is None
    assert d.battery_fall_credit(_start(2000.0), (None, None), site, {}, ("L1",)) is None
    assert d.battery_fall_credit(_start(2000.0), (2000.0, None), {"L1": None}, {}, ("L1",)) is None


def test_the_battery_fall_credit_shares_the_fall_over_the_cars_phases() -> None:
    # The site rose 2 A on each phase while the battery fell by 3 * 230 * 10 W: the car drew 12 A on each.
    fall_w = 3 * PHASE_V * 10.0
    site = {"L1": 7.0, "L2": 7.0, "L3": 7.0}
    bound = d.battery_fall_credit(_start(fall_w), (0.0, None), site, {}, ("L1", "L2", "L3"))
    assert bound == pytest.approx({"L1": 12.0, "L2": 12.0, "L3": 12.0})
    # A single-phase site and car: the whole fall on L1.
    bound = d.battery_fall_credit(_start(PHASE_V * 10.0), (0.0, None), site, {}, ("L1",), ("L1",))
    assert bound == pytest.approx({"L1": 12.0})
    # A battery that began to draw more credits no more than the phase's own rise.
    bound = d.battery_fall_credit(_start(0.0), (PHASE_V * 3.0, None), site, {}, ("L1", "L2", "L3"))
    assert bound is not None and all(value <= 2.0 for value in bound.values())


def test_the_battery_fall_credit_per_phase() -> None:
    site = {"L1": 7.0, "L2": 5.0, "L3": 5.0}
    bound = d.battery_fall_credit(
        _start(5000.0, {"L1": 10.0, "L2": 0.0, "L3": 0.0}),
        (0.0, {"L1": 0.0, "L2": 0.0, "L3": 0.0}),
        site,
        {"L1": 1.0},
        ("L1",),
    )
    assert bound == {"L1": 2.0 - 1.0 + 10.0}


@pytest.mark.parametrize(
    ("given", "in_force", "cap"),
    [([16.0], None, 16.0), ([16.0, 10.0], None, 10.0), ([16.0], 8.0, 8.0), ([16.0], 0.0, 16.0), ([-1.0], None, 0.0)],
)
def test_a_start_credits_no_more_than_it_was_given(given, in_force, cap) -> None:
    assert d.start_credit_cap(given, in_force) == cap


@pytest.mark.parametrize(
    ("value", "now", "before", "theirs", "bound", "credited"),
    [
        (PhaseValue(0.0), 15.0, 5.0, 0.0, None, 10.0),
        (PhaseValue(0.0), 15.0, 5.0, 3.0, None, 7.0),  # less what another charger began to draw
        (PhaseValue(0.0), 30.0, 5.0, 0.0, None, 16.0),  # never above the cap
        (PhaseValue(0.0), 5.5, 5.0, 0.0, None, None),  # a flicker
        (PhaseValue(8.0), 12.0, 5.0, 0.0, None, None),  # no more than the reading
        (PhaseValue(0.0), 5.0, 5.0, 0.0, 9.0, 9.0),  # the battery's bound decides
        (PhaseValue(None, problem="unavailable"), 15.0, 5.0, 0.0, None, None),
        (PhaseValue(0.0), None, 5.0, 0.0, None, None),
        (PhaseValue(0.0), 15.0, None, 0.0, None, None),
    ],
)
def test_a_starts_credit_on_one_phase(value, now, before, theirs, bound, credited) -> None:
    assert (
        d.start_credit_a(
            value=value,
            cap_a=16.0,
            now_a=now,
            before_a=before,
            theirs_a=theirs,
            battery_bound_a=bound,
            idle_below_a=_IDLE,
        )
        == credited
    )


_T = datetime(2026, 11, 28, 3, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize(
    ("written", "last", "reading_at", "shown"),
    [
        (None, (_T, 7.0, 11.0), _T, None),
        (7.0, None, _T, 7.0),
        (7.0, (_T, 7.0, 11.0), None, 7.0),
        (7.0, (_T, 7.0, 11.0), _T - timedelta(seconds=1), 11.0),  # the reading is from before the write
        (7.0, (_T, 7.0, 11.0), _T, 7.0),  # of the same moment: in it
        (7.0, (_T, 7.0, None), _T - timedelta(seconds=1), None),  # what was before is not known
        (7.0, (_T, 6.0, 11.0), _T - timedelta(seconds=1), 7.0),  # another write's record
    ],
)
def test_the_written_current_as_a_reading_shows_it(written, last, reading_at, shown) -> None:
    assert d.written_at_reading(written, last, reading_at) == shown


def test_a_raise_is_credited_only_on_a_charger_drawing_on_several_phases() -> None:
    assert d.raise_credit_begun(_reading(8.0, 8.0, 8.0), ("L1", "L2", "L3"), _IDLE) == {"L1": 8.0, "L2": 8.0, "L3": 8.0}
    assert d.raise_credit_begun(_reading(8.0, 0.5, 8.0), ("L1", "L2", "L3"), _IDLE) is None  # idle on one
    assert d.raise_credit_begun(_reading(8.0, None, 8.0), ("L1", "L2", "L3"), _IDLE) is None
    assert d.raise_credit_begun(_reading(8.0), ("L1",), _IDLE) is None  # single phase
    assert d.raise_credit_begun(None, ("L1", "L2"), _IDLE) is None
    assert d.raise_credit_begun(_reading(8.0, 8.0), None, _IDLE) is None


def _raise(writes=((100.0, 16.0),), delivered=None) -> d.RaiseCredit:
    return d.RaiseCredit(100.0, writes, {"L1": 10.0, "L2": 10.0}, delivered or {"L1": 8.0, "L2": 8.0}, {})


def test_a_raise_credit_follows_every_write() -> None:
    credit = _raise()
    assert d.raise_credit_writes(credit, None, None, 120.0) is None  # a start: not known any more
    assert d.raise_credit_writes(credit, 16.0, None, 120.0) is credit  # nothing new
    assert d.raise_credit_writes(credit, 10.0, 110.0, 120.0).writes == ((100.0, 16.0), (110.0, 10.0))
    assert d.raise_credit_writes(credit, 10.0, None, 120.0).writes == ((100.0, 16.0), (120.0, 10.0))  # now
    assert d.raise_credit_writes(credit, 10.0, 90.0, 95.0).writes == ((100.0, 16.0), (100.0, 10.0))  # never before


def test_the_current_in_force_on_a_reading() -> None:
    credit = _raise(((100.0, 16.0), (110.0, 6.0), (130.0, 0.0)))
    assert d.raise_credit_in_force(credit, 100.0, 15.0) is None  # same moment: not yet
    assert d.raise_credit_in_force(credit, 101.0, 15.0) == 16.0
    assert d.raise_credit_in_force(credit, 125.0, 15.0) == 16.0  # the lowering has not settled
    assert d.raise_credit_in_force(credit, 126.0, 15.0) == 6.0
    assert d.raise_credit_in_force(credit, 146.0, 15.0) == 0.0


def test_the_chargers_reading_catches_up_with_a_raise() -> None:
    credit = _raise()
    fresh = {"L1": PhaseValue(8.0, age_s=1.0), "L2": PhaseValue(8.0, age_s=1.0)}
    assert not d.raise_reading_caught_up(fresh, credit, 110.0, idle_below_a=_IDLE, catch_up_s=20.0)
    # Taken 20 s after the raise: it has had the time.
    assert d.raise_reading_caught_up(fresh, credit, 121.0, idle_below_a=_IDLE, catch_up_s=20.0)
    # Its last report is newer than its last change.
    reported = {"L1": PhaseValue(8.0, age_s=30.0, report_age_s=0.5), "L2": PhaseValue(8.0, age_s=1.0)}
    assert d.raise_reading_caught_up(reported, credit, 121.0, idle_below_a=_IDLE, catch_up_s=20.0)
    for broken in (PhaseValue(None, problem="unavailable"), PhaseValue(0.2, age_s=1.0), PhaseValue(8.0)):
        assert d.raise_reading_caught_up(
            {"L1": broken, "L2": fresh["L2"]}, credit, 105.0, idle_below_a=_IDLE, catch_up_s=20.0
        )
    assert d.raise_reading_caught_up(
        {"L3": PhaseValue(8.0, age_s=1.0)}, credit, 105.0, idle_below_a=_IDLE, catch_up_s=20.0
    )  # no reading from before the raise


def test_a_lowering_made_on_the_credit() -> None:
    assert d.last_lowered_at(((100.0, 16.0),)) is None
    assert d.last_lowered_at(((100.0, 10.0), (110.0, 16.0))) is None  # a raise
    assert d.last_lowered_at(((100.0, 16.0), (110.0, 8.0), (120.0, 12.0))) == 120.0  # below the 16 A before it
    assert d.last_lowered_at(((100.0, 16.0), (110.0, 8.0), (120.0, 16.0))) == 110.0
    reading_at = {"L1": 130.0, "L2": 112.0}
    assert d.lowered_still_over(110.0, ("L1", "L2"), reading_at, {"L1": -0.5, "L2": 3.0}, 15.0)
    assert not d.lowered_still_over(110.0, ("L1", "L2"), reading_at, {"L1": 0.5, "L2": -3.0}, 15.0)  # L2 too soon
    assert not d.lowered_still_over(None, ("L1",), reading_at, {"L1": -0.5}, 15.0)
    assert not d.lowered_still_over(110.0, ("L1",), reading_at, {"L1": None}, 15.0)


@pytest.mark.parametrize(
    ("steps", "rises", "count", "open_", "matches"),
    [
        ({"L1": 8.0, "L2": 8.0}, {"L1": 8.0, "L2": 8.0}, 2, 1, True),
        ({"L1": 8.0, "L2": 8.0}, {"L1": 7.0, "L2": 7.5}, 2, 1, True),  # within the tolerance
        ({"L1": 8.0, "L2": 8.0}, {"L1": 6.0, "L2": 8.0}, 2, 1, False),  # short on one phase
        ({"L1": 8.0, "L2": 8.0}, {"L1": 12.0, "L2": 8.5}, 2, 1, True),  # a house load on one phase is no matter
        ({"L1": 8.0, "L2": 8.0}, {"L1": 12.0, "L2": 12.0}, 2, 1, False),  # a load came on with the raise
        ({"L1": 8.0, "L2": 8.0}, {"L1": 8.0, "L2": 8.0}, 2, 2, False),  # two raises open
        ({"L1": 8.0}, {"L1": 8.0}, 2, 1, False),  # a step unknown on a phase
        ({"L1": 0.5, "L2": 0.5}, {"L1": 0.5, "L2": 0.5}, 2, 1, False),  # no real step
    ],
)
def test_a_rise_that_is_the_cars_raise(steps, rises, count, open_, matches) -> None:
    assert (
        d.raise_matches(steps, rises, phase_count=count, open_credits=open_, idle_below_a=_IDLE, tolerance_a=1.0)
        is matches
    )


def test_a_matched_raises_credit() -> None:
    assert d.raise_credit_a(8.0, 8.0, 7.0, 8.0) == 15.0
    assert d.raise_credit_a(8.0, 8.0, 12.0, 8.0) == 16.0  # never more than the step
    assert d.raise_credit_a(8.0, 8.0, -2.0, 7.0) == 8.0  # a fall counts as nothing
    assert d.raise_credit_a(8.0, 8.0, 7.0, 15.0) is None  # the reading shows it already
    assert d.raise_credit_a(8.0, 8.0, 7.0, None) is None


def test_what_a_start_may_be_given() -> None:
    margins = {"L1": 4.0, "L2": 6.0, "L3": None}
    reading = _reading(2.0, 2.0, 0.0)
    assert d.start_allowance_a(("L1", "L2"), margins, reading, None, {}) == 6.0
    assert d.start_allowance_a(("L1", "L2"), margins, reading, 1.0, {}) == 5.0  # no more than was written
    assert d.start_allowance_a(("L1", "L2"), margins, reading, None, {"L1": 3.0}) == 3.0
    assert d.start_allowance_a(("L1",), margins, None, None, {"L1": 9.0}) == 0.0  # never below nothing
    assert d.start_allowance_a(("L1", "L3"), margins, reading, None, {}) is None  # a margin unknown
    assert d.start_allowance_for_battery(16.0, minimum_a=6.0, start_needs_a=0.0) == 6.0
    assert d.start_allowance_for_battery(16.0, minimum_a=3.77, start_needs_a=4.5) == 4.5
    assert d.start_allowance_for_battery(4.0, minimum_a=3.77, start_needs_a=4.5) == 4.0


@pytest.mark.parametrize(
    ("floor", "need", "needs"),
    [(3.77, 4.5, 4.5), (6.0, 7.0, 0.0), (None, 4.5, 0.0), (3.77, None, 0.0), (True, 4.5, 0.0)],
)
def test_a_dc_chargers_start_need(floor, need, needs) -> None:
    assert d.start_needs_a(floor, need) == needs


def test_the_reservations_on_their_way() -> None:
    starts = {"a": (10.0, ("L1",), 50.0), "b": (6.0, ("L1", "L2"), 200.0)}
    assert d.expired_reservations(starts, 50.0) == ["a"]
    assert d.expired_reservations(starts, 49.0) == []
    delivered = {"a": _reading(4.0), "b": None}
    assert d.undrawn_a([starts], delivered, None) == {"L1": 6.0 + 6.0, "L2": 6.0}
    assert d.undrawn_a([starts], delivered, "b") == {"L1": 6.0}
    assert d.undrawn_a([starts, {"a": (2.0, ("L3",), 99.0)}], {"a": _reading(4.0, 0.0, 5.0)}, "b") == {
        "L1": 6.0,
        "L3": 0.0,
    }


def test_how_long_a_start_of_ours_may_go_unreported() -> None:
    # A charger reporting every 30 s: its acknowledgement time and one report; every 5 s: about as before.
    assert d.start_report_lag_s(30.0, ack_s=30.0, life_s=90.0) == 60.0
    assert d.start_report_lag_s(5.0, ack_s=30.0, life_s=90.0) == 35.0
    assert d.start_report_lag_s(0.0, ack_s=30.0, life_s=90.0) == 30.0
    # Never longer than the credit lasts.
    assert d.start_report_lag_s(90.0, ack_s=30.0, life_s=120.0) == 120.0


def test_how_long_a_start_credit_lasts() -> None:
    assert d.start_credit_life_s(5.0, ack_s=30.0, least_s=90.0, most_s=120.0) == 90.0
    assert d.start_credit_life_s(30.0, ack_s=30.0, least_s=90.0, most_s=120.0) == 90.0
    assert d.start_credit_life_s(40.0, ack_s=30.0, least_s=90.0, most_s=120.0) == 110.0
    assert d.start_credit_life_s(90.0, ack_s=30.0, least_s=90.0, most_s=120.0) == 120.0
