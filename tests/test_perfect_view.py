"""The reviewed days against their perfect plans, summed for a card (`site/perfect_view.py`). Pure."""

from __future__ import annotations

from dataclasses import replace
from datetime import date

import pytest

from custom_components.spotnav.battery.hindsight import CellTemperature
from custom_components.spotnav.site.perfect_view import PERFECT_KEYS, TEMPERATURE_KEYS, WORK_KEYS, WORK_WAYS, perfect_block

from tests.test_house_history import review
from tests.test_house_view import facit_for


def test_days_are_summed_before_the_share_so_a_day_boundary_washes_out() -> None:
    # Day one ended with energy the next day used: low on the first day, high on the second.
    first = review(date(2026, 11, 3), facit=facit_for(date(2026, 11, 3), 1000.0, 300.0, 900.0, 800.0))
    second = review(date(2026, 11, 4), facit=facit_for(date(2026, 11, 4), 1000.0, 1000.0, 900.0, 800.0, provisional=True))
    block = perfect_block([first, second])
    assert block is not None and tuple(block) == PERFECT_KEYS
    assert block["days"] == 2 and block["provisional"] == 1 and block["mode"] == "balanced"
    assert block["saving"] == 2000.0
    assert block["shares"]["own"] == 65.0  # 1300 of 2000, not the mean of 30 % and 100 %
    assert block["savings"]["own"] == 1300.0
    assert set(block["work"]) == set(WORK_WAYS) and all(set(item) == set(WORK_KEYS) for item in block["work"].values())
    assert block["work"]["own"]["switches"] == 8 and block["work"]["perfect"]["discharged_kwh"] == 36.0
    assert block["temperature"] is None and block["clamped"] == []


def test_a_way_above_the_perfect_plan_or_below_no_battery_is_clamped_and_named() -> None:
    above = review(date(2026, 11, 3), facit=facit_for(date(2026, 11, 3), 1000.0, 1040.0, -300.0, 800.0))
    block = perfect_block([above])
    assert block["shares"]["own"] == 100.0 and block["shares"]["balanced"] == 0.0
    assert block["clamped"] == ["own", "balanced"]


def test_no_perfect_plan_and_no_temperature_is_no_block_and_temperature_alone_is_one() -> None:
    assert perfect_block([review(date(2026, 11, 3))]) is None
    assert perfect_block([]) is None
    warm = review(date(2026, 11, 3), cell_temperature=CellTemperature(22.0, 31.0, 20, 1440))
    cool = review(date(2026, 11, 4), cell_temperature=CellTemperature(20.0, 24.0, 0, 720))
    block = perfect_block([warm, cool])
    assert block["days"] == 0 and block["saving"] is None and block["mode"] is None
    assert all(value is None for value in block["shares"].values())
    assert tuple(block["temperature"]) == TEMPERATURE_KEYS
    assert block["temperature"] == {"days": 2, "mean_c": pytest.approx(21.3), "max_c": 31.0, "minutes_above": 20}


def test_a_mode_that_did_not_run_has_no_share() -> None:
    made = facit_for(date(2026, 11, 3), 1000.0, 500.0, 900.0, 800.0)
    made = replace(made, candidates={key: value for key, value in made.candidates.items() if key != "max_profit"})
    block = perfect_block([review(date(2026, 11, 3), facit=made)])
    assert block["shares"]["max_profit"] is None and block["work"]["max_profit"] is None
    assert block["savings"]["max_profit"] is None


def test_a_partial_day_is_left_out_of_every_figure_and_counted_apart() -> None:
    whole = review(date(2026, 11, 3), facit=facit_for(date(2026, 11, 3), 1000.0, 600.0, 900.0, 800.0))
    partial = review(date(2026, 11, 4), facit=facit_for(date(2026, 11, 4), 5000.0, 0.0, 900.0, 800.0, measured=80))
    block = perfect_block([whole, partial])
    assert block["days"] == 1 and block["partial"] == 1
    assert block["saving"] == 1000.0 and block["shares"]["own"] == 60.0 and block["savings"]["own"] == 600.0
    # A partial day alone: no share, said to be incomplete.
    alone = perfect_block([partial])
    assert alone["days"] == 0 and alone["partial"] == 1 and alone["saving"] is None
    assert all(value is None for value in alone["shares"].values())


def test_a_period_is_compared_only_where_the_perfect_plan_saved_five_kronor_a_day() -> None:
    # Three days at 4 kr each: summed (12 kr) but under 5 kr a day, too small a difference to compare.
    small = [review(date(2026, 11, d), facit=facit_for(date(2026, 11, d), 400.0, 300.0, 350.0, 350.0)) for d in (3, 4, 5)]
    block = perfect_block(small)
    assert block["days"] == 3 and block["saving"] == 1200.0
    assert block["shares"]["own"] is None and block["savings"]["own"] == 900.0
    # One good day lifts the period over 5 kr a day: the savings are summed first, then divided.
    good = review(date(2026, 11, 6), facit=facit_for(date(2026, 11, 6), 2000.0, 1500.0, 1800.0, 1700.0))
    block = perfect_block([*small, good])
    assert block["shares"]["own"] == round(2400 / 3200 * 100, 1)


def test_the_days_planned_under_the_best_rule_are_counted_and_the_need_is_passed_on() -> None:
    best = review(date(2026, 11, 3), facit=facit_for(date(2026, 11, 3), 1000.0, 600.0, 900.0, 800.0), modes_basis="best")
    mixed = review(date(2026, 11, 4), facit=facit_for(date(2026, 11, 4), 1000.0, 600.0, 900.0, 800.0), modes_basis="mixed")
    older = review(date(2026, 11, 5), facit=facit_for(date(2026, 11, 5), 1000.0, 600.0, 900.0, 800.0))
    unmade = review(date(2026, 11, 6), modes_basis="best")  # no perfect plan yet: not among `days`
    block = perfect_block([best, mixed, older, unmade], "phase_hold")
    # Only the best day counts beside days under the old cap; the other two are named as left out.
    assert block["days"] == 1 and block["best_days"] == 1 and block["older_days"] == 2
    assert block["best_needs"] == "phase_hold"
    assert perfect_block([best], "accepted")["best_needs"] == "accepted"
    assert perfect_block([best])["best_needs"] is None
    assert perfect_block([best], "something")["best_needs"] is None
    assert perfect_block([older])["best_days"] == 0


def test_beside_best_days_the_older_days_are_left_out_of_every_way_so_all_rows_cover_the_same_days() -> None:
    # Two older days where SpotNav could not charge (its rows saved little) and the battery's own way did well, then
    # one best day: every way is summed over the best day alone.
    old_one = review(date(2026, 11, 20), facit=facit_for(date(2026, 11, 20), 1000.0, 900.0, 100.0, 100.0))
    old_two = review(date(2026, 11, 21), facit=facit_for(date(2026, 11, 21), 1000.0, 900.0, 100.0, 100.0))
    best = review(date(2026, 12, 1), facit=facit_for(date(2026, 12, 1), 1000.0, 900.0, 800.0, 700.0), modes_basis="best")
    block = perfect_block([old_one, old_two, best])
    assert block["days"] == 1 and block["older_days"] == 2 and block["best_days"] == 1
    assert block["saving"] == 1000.0
    assert block["shares"]["own"] == 90.0 and block["savings"]["own"] == 900.0
    # All older: nothing is left out (there is nothing better to count), and best_days 0 says so.
    every = perfect_block([old_one, old_two])
    assert every["days"] == 2 and every["older_days"] == 0 and every["best_days"] == 0
    # All best: nothing is left out either.
    assert perfect_block([best])["older_days"] == 0
