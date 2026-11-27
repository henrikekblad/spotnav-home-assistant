"""The battery's reaction margin (`battery/reaction.py`) and the one margin the fuse guard sizes a grid charge with
(`ExecInputs.charge_margin_a`)."""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta

import pytest

from custom_components.spotnav.battery import reaction
from custom_components.spotnav.battery.commands import SIGENERGY_CONTROL, TESLA_CONTROL
from custom_components.spotnav.battery.executor import (
    HEADROOM_MARGIN_A,
    PEAK_COVER_A,
    PHASE_GRID_MARGIN_A,
    RESTORE_HEADROOM_A,
    ExecInputs,
)
from custom_components.spotnav.battery.executor.fuse import grid_charge_cap_kw, phase_charge_kw
from custom_components.spotnav.battery.facts import BatteryFacts
from custom_components.spotnav.battery.gate import EXPIRY_LOOK_S
from custom_components.spotnav.battery.reaction import HouseRise, ResponseLog, reaction_margin_a
from custom_components.spotnav.battery.tick import TICK_S

T0 = datetime(2026, 11, 27, 2, 0, tzinfo=UTC)


def _timed(log: ResponseLog, latency_s: float, *, at: datetime = T0) -> None:
    log.wrote(at, 5.0, 0.0)
    assert log.observe(at + timedelta(seconds=latency_s), 4.9) == pytest.approx(latency_s)


def test_a_rate_change_is_timed_until_the_battery_reads_within_its_tolerance() -> None:
    log = ResponseLog()
    log.wrote(T0, 6.0, 1.0)
    # 0.1 of the 5 kW step is 0.5 kW: 5.4 is not there yet, 5.6 is.
    assert log.observe(T0 + timedelta(seconds=4), 5.4) is None
    assert log.observe(T0 + timedelta(seconds=7), 5.6) == pytest.approx(7.0)
    assert list(log.latencies) == [7.0] and log.pending is None


def test_a_reading_counts_from_when_it_was_read_and_a_stale_one_not_at_all() -> None:
    log = ResponseLog()
    log.wrote(T0, 6.0, 1.0)
    assert log.observe(T0 + timedelta(seconds=40), 6.0, age_s=35.0) is None
    assert log.observe(T0 + timedelta(seconds=12), 6.0, age_s=4.0) == pytest.approx(8.0)


def test_a_change_cut_short_too_small_or_never_settled_is_not_counted() -> None:
    log = ResponseLog()
    log.wrote(T0, 6.0, 1.0)
    log.wrote(T0 + timedelta(seconds=3), 3.7, 4.0)  # the first cut short; the second within the noise
    assert log.pending is None and log.dropped == 1
    log.wrote(T0, 6.0, 1.0)
    assert log.observe(T0 + timedelta(seconds=reaction.MAX_WAIT_S + 1), 6.0) is None
    assert not log.latencies and log.dropped == 2
    log.wrote(T0, 6.0, None)
    assert log.pending is None


def test_the_latencies_are_kept_as_untrusted_and_bounded() -> None:
    log = ResponseLog()
    for value in range(reaction.KEPT + 5):
        _timed(log, float(value % 20))
    assert len(log.latencies) == reaction.KEPT
    back = ResponseLog.from_dict({"latencies": [1.0, "x", -2.0, math.inf, 3.0, True], "dropped": "no"})
    assert list(back.latencies) == [1.0, 3.0] and back.dropped == 0
    assert ResponseLog.from_dict(None).latencies == ResponseLog().latencies


def _house(rise: HouseRise, hours: float, step_a: float, every_s: float = 10.0) -> None:
    """A house that steps one phase up by `step_a` every minute and back, for `hours`."""
    count = int(hours * 3600 / every_s)
    for index in range(count):
        on = (index // 6) % 2 == 1
        rise.add(index * every_s, (5.0 + (step_a if on else 0.0), 3.0, 3.0))


def test_the_house_rise_needs_hours_of_samples_and_reads_the_largest_rise_on_a_phase() -> None:
    rise = HouseRise()
    _house(rise, 2.0, 6.0)
    assert rise.rise_a(30.0) is None
    _house(rise, 7.0, 6.0)
    assert rise.rise_a(30.0) == pytest.approx(6.0)
    # A quiet house: no rise.
    quiet = HouseRise()
    for index in range(int(7 * 360)):
        quiet.add(index * 10.0, (4.0, 4.0, 4.0))
    assert quiet.rise_a(30.0) == 0.0


def test_a_sample_without_the_house_per_phase_is_left_out() -> None:
    rise = HouseRise()
    rise.add(0.0, None)
    rise.add(1.0, (1.0, math.nan, 1.0))
    assert not rise.samples


def test_the_margin_before_measurements_follows_the_recipe() -> None:
    fast = reaction_margin_a(ResponseLog(), None, SIGENERGY_CONTROL)
    assert (fast.margin_a, fast.reason) == (0.0, reaction.WHY_LOCAL_DEFAULT)
    slow = reaction_margin_a(ResponseLog(), None, TESLA_CONTROL)
    assert (slow.margin_a, slow.reason) == (reaction.SLOW_DEFAULT_A, reaction.WHY_SLOW_DEFAULT)
    assert reaction_margin_a(ResponseLog(), None, None).margin_a == reaction.SLOW_DEFAULT_A


def test_a_battery_measured_within_a_look_needs_no_margin_whatever_its_recipe() -> None:
    log = ResponseLog()
    for _ in range(reaction.MIN_LATENCIES):
        _timed(log, 6.0)
    margin = reaction_margin_a(log, None, TESLA_CONTROL)
    assert (margin.margin_a, margin.reason, margin.samples) == (0.0, reaction.WHY_MEASURED_FAST, reaction.MIN_LATENCIES)
    assert margin.p95_s == pytest.approx(6.0)


def test_a_slow_battery_keeps_the_house_rise_within_its_latency_at_most_the_cap() -> None:
    log = ResponseLog()
    for _ in range(reaction.MIN_LATENCIES):
        _timed(log, 40.0)
    assert reaction_margin_a(log, HouseRise(), SIGENERGY_CONTROL).reason == reaction.WHY_MEASURED_NO_HOUSE
    rise = HouseRise()
    _house(rise, 7.0, 3.0)
    margin = reaction_margin_a(log, rise, SIGENERGY_CONTROL)
    assert (margin.margin_a, margin.reason) == (pytest.approx(3.0), reaction.WHY_MEASURED_SLOW)
    big = HouseRise()
    _house(big, 7.0, 9.0)
    assert reaction_margin_a(log, big, SIGENERGY_CONTROL).margin_a == reaction.MAX_MARGIN_A
    assert set(margin.as_dict()) >= {"margin_a", "reason", "latency_p50_s", "latency_p95_s", "latency_samples"}


def test_the_ladder_keeps_its_order_and_the_looks_one_figure() -> None:
    assert RESTORE_HEADROOM_A < PEAK_COVER_A < HEADROOM_MARGIN_A < PHASE_GRID_MARGIN_A
    assert EXPIRY_LOOK_S == TICK_S == reaction.LOOK_S


def _inputs(**overrides: object) -> ExecInputs:
    values: dict[str, object] = {
        "now": T0, "facts": BatteryFacts(power_kw=0.0), "reads": {}, "headroom_a": 10.0, "grid_import_kw": 2.0,
        "car_first": False, "rate_kw": 10.0, "volts_between_phases": 400.0,
    }
    values.update(overrides)
    return ExecInputs(**values)  # type: ignore[arg-type]


def test_the_live_clamp_keeps_the_charge_margin_and_never_less_than_the_guards_band() -> None:
    per_amp = math.sqrt(3.0) * 400.0 / 1000.0
    assert grid_charge_cap_kw(_inputs(), 0.0) == pytest.approx((10.0 - HEADROOM_MARGIN_A) * per_amp)
    assert grid_charge_cap_kw(_inputs(charge_margin_a=5.0), 0.0) == pytest.approx(5.0 * per_amp)
    for low in (0.0, -3.0, math.nan):
        assert grid_charge_cap_kw(_inputs(charge_margin_a=low), 0.0) == pytest.approx(8.0 * per_amp)


def test_a_charge_per_phase_keeps_the_charge_margin_on_each_phase() -> None:
    phases = (10.0, 6.0, 8.0)
    common = {"phase_headroom_a": phases, "phase_caps_kw": (9.0, 9.0, 9.0), "plant_phase_kw": (0.0, 0.0, 0.0)}
    wide, _ = phase_charge_kw(_inputs(**common), None)
    narrow, _ = phase_charge_kw(_inputs(charge_margin_a=4.0, **common), None)
    assert wide is not None and narrow is not None
    volts = 400.0 / math.sqrt(3.0) / 1000.0
    assert narrow[1] == pytest.approx(math.floor(2.0 + 0.02) * volts * 1.0, abs=0.01)
    assert sum(narrow) < sum(wide)
