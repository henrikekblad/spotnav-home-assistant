"""Hybrid on a house's load per hour and a trust that goes with the forecast, in the pure core.

`forecast_credit` (`planning/hybrid_plan.py`) reckons an hour with the house's load of that hour and with the flat
baseline where it knows none, and the trust that goes with a corrected forecast holds back its own share.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from custom_components.spotnav.planning.hybrid_plan import (
    CONFIDENCE_CORRECTED,
    CONFIDENCE_RAW,
    HybridConfig,
    PriceSlot,
    forecast_credit,
    plan_hybrid,
)

UTC = timezone.utc
START = datetime(2026, 6, 10, 0, 0, tzinfo=UTC)
NOON = START + timedelta(hours=12)
MAX_CHARGE_KW = 3.0
CONFIG = HybridConfig(solar_start_w=1500.0)


def _credit(forecast: dict[datetime, float], house_w: dict[datetime, float] | None = None) -> float:
    return forecast_credit(
        forecast,
        now=START,
        departure=START + timedelta(hours=24),
        config=CONFIG,
        max_charge_kw=MAX_CHARGE_KW,
        house_w=house_w,
    ).kwh


# ------------------------------------------------------------------- the house per hour


def test_an_hour_is_reckoned_with_the_houses_load_of_that_hour() -> None:
    forecast = {NOON: 4000.0}
    # The flat baseline: 4000 - 500 = 3500 W, capped at the charger's 3 kW.
    assert _credit(forecast) == pytest.approx(3.0)
    # A house that takes 1.7 kW at noon leaves 2.3 kW.
    assert _credit(forecast, {NOON: 1700.0}) == pytest.approx(2.3)


def test_a_house_above_the_baseline_can_leave_an_hour_under_the_start_power() -> None:
    forecast = {NOON: 2500.0}
    assert _credit(forecast) == pytest.approx(2.0)
    # 2500 - 1700 = 800 W: the car cannot start on that.
    assert _credit(forecast, {NOON: 1700.0}) == 0.0


def test_a_house_below_the_baseline_credits_an_hour_the_baseline_left_out() -> None:
    forecast = {NOON: 1900.0}
    # 1900 - 500 = 1400 W is under the start power; 1900 - 200 = 1700 W is not.
    assert _credit(forecast) == 0.0
    assert _credit(forecast, {NOON: 200.0}) == pytest.approx(1.7)


def test_an_hour_the_house_does_not_know_keeps_the_flat_baseline() -> None:
    later = NOON + timedelta(hours=1)
    forecast = {NOON: 4000.0, later: 4000.0}
    # Noon at the learnt 1.7 kW (2.3 kW left), the next hour at the 500 W (3.5 kW, capped at 3).
    assert _credit(forecast, {NOON: 1700.0}) == pytest.approx(2.3 + 3.0)


def test_a_forecast_slot_off_the_hour_takes_the_house_of_the_hour_it_starts_in() -> None:
    # A provider's irregular slot (a sunrise or sunset point) is kept as it is read.
    forecast = {NOON + timedelta(minutes=40): 4000.0}
    assert _credit(forecast, {NOON: 1700.0}) == pytest.approx(2.3)


def test_a_houses_hours_on_the_half_hour_are_found_by_the_instant_they_hold() -> None:
    # The house's hours are the local clock's: in a zone on the half hour they start at :30 in UTC.
    half = timedelta(minutes=30)
    house = {NOON - half: 1700.0, NOON + half: 200.0}
    # The forecast's noon hour starts in the house's 11:30 hour.
    assert _credit({NOON: 4000.0}, house) == pytest.approx(2.3)
    # An hour of the house that ended before the forecast's hour began says nothing of it.
    assert _credit({NOON: 4000.0}, {NOON - timedelta(hours=2): 1700.0}) == pytest.approx(3.0)


def test_the_house_hours_may_be_in_any_zone_and_never_count_below_zero() -> None:
    plus_two = timezone(timedelta(hours=2))
    forecast = {NOON: 4000.0}
    assert _credit(forecast, {NOON.astimezone(plus_two): 1700.0}) == pytest.approx(2.3)
    # A negative load is no load: the sun is not made larger than the forecast.
    assert _credit({NOON: 2000.0}, {NOON: -5000.0}) == pytest.approx(2.0)


def test_a_naive_house_hour_is_refused() -> None:
    with pytest.raises(ValueError):
        _credit({NOON: 4000.0}, {NOON.replace(tzinfo=None): 1700.0})


# ------------------------------------------------------------------- the trust


def test_the_two_trusts() -> None:
    assert CONFIDENCE_RAW == 0.5
    assert CONFIDENCE_CORRECTED == 0.7
    assert HybridConfig(solar_start_w=1500.0).confidence == CONFIDENCE_RAW


@pytest.mark.parametrize(("confidence", "held_back"), [(CONFIDENCE_RAW, 3.0), (CONFIDENCE_CORRECTED, 4.2)])
def test_the_trust_is_the_share_of_the_credit_held_back(confidence: float, held_back: float) -> None:
    """Two sunny hours of 3 kW to the car are 6 kWh of forecast credit; at one price for every hour the price rule
    lets all of the trusted share through, so what is held back is the credit times the trust."""
    slots = tuple(PriceSlot(start=START + timedelta(hours=h), duration_s=3600.0, price=5.0) for h in range(24))
    result = plan_hybrid(
        now=START,
        departure=START + timedelta(hours=24),
        remaining_need_kwh=6.0,
        max_charge_kw=MAX_CHARGE_KW,
        config=HybridConfig(solar_start_w=1500.0, confidence=confidence),
        price_slots=slots,
        forecast_wh={NOON: 4000.0, NOON + timedelta(hours=1): 4000.0},
    )
    assert result.forecast_credit_kwh == pytest.approx(6.0)
    assert result.credit_kwh == pytest.approx(held_back)
    assert result.grid_kwh == pytest.approx(6.0 - held_back)


def test_the_plan_counts_the_house_it_is_handed() -> None:
    slots = tuple(PriceSlot(start=START + timedelta(hours=h), duration_s=3600.0, price=5.0) for h in range(24))
    result = plan_hybrid(
        now=START,
        departure=START + timedelta(hours=24),
        remaining_need_kwh=6.0,
        max_charge_kw=MAX_CHARGE_KW,
        config=HybridConfig(solar_start_w=1500.0, confidence=CONFIDENCE_CORRECTED),
        price_slots=slots,
        forecast_wh={NOON: 4000.0},
        house_w={NOON: 1700.0},
    )
    assert result.forecast_credit_kwh == pytest.approx(2.3)
    assert result.credit_kwh == pytest.approx(2.3 * CONFIDENCE_CORRECTED)
