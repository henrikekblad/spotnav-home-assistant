"""The night's review on a battery another controller runs (shadow): the plans are made from the real battery's SoC,
which does not follow them, and the review replays each quarter hour's first action on a simulated battery that does.

Found (plans/balanced_hold_investigation.md): a grid charge planned again every quarter hour because the real battery
never filled is run in full by the simulated one, which then holds the surplus through the expensive hours where the
plans meant only the real battery's level. The recorded actions are still what the review runs where the battery
followed the plans (pinned below); on a shadow day it plans each mode again from its own simulated SoC
(`battery/review_replay.py`), which ends no higher than the plans asked for."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from custom_components.spotnav.battery.plan_model import ACTION_GRID_CHARGE, ACTION_HOLD, BatteryParams
from custom_components.spotnav.battery.plan_shadow import BUCKET, Bucket, PriceSlot, review_day
from custom_components.spotnav.battery.review_replay import ReplayInputs, replay

UTC = timezone.utc
TZ = "Europe/Stockholm"
MIDNIGHT = datetime(2026, 11, 12, 23, 0, tzinfo=UTC)
BATTERY = BatteryParams(usable_kwh=10, max_charge_kw=5, max_discharge_kw=5, min_soc_pct=10, max_soc_pct=100)
REAL_SOC = 40.0
#: The SoC each night plan expects after its first quarter hour: one quarter at 1 kW from the real battery's 40 %.
PLANNED_AFTER_CHARGE = 42.5


def _shadow_day() -> list[Bucket]:
    """The real battery idles at 40 % all day (its own controller); the house draws 1 kW. Every plan, made from 40 %,
    starts with a 1 kW grid charge in the 6 cheap night hours, and with a hold (keep the 40 %) in the dear rest."""
    buckets: list[Bucket] = []
    for index in range(96):
        hour = index // 4
        night = hour < 6
        bucket = Bucket(MIDNIGHT + BUCKET * index, buy=20.0 if night else 300.0, sell=0.0, covered_s=900)
        bucket.import_kwh, bucket.export_kwh, bucket.battery_kwh = 0.25, 0.0, 0.0
        bucket.soc_start = bucket.soc_end = REAL_SOC
        bucket.ran_action, bucket.ran_kw = (ACTION_GRID_CHARGE, 1.0) if night else (ACTION_HOLD, 0.0)
        bucket.ran_soc = PLANNED_AFTER_CHARGE if night else REAL_SOC
        buckets.append(bucket)
    return buckets


def test_the_open_loop_replay_fills_the_simulated_battery_as_found() -> None:
    review = review_day(date(2026, 11, 13), _shadow_day(), BATTERY, TZ, MIDNIGHT + timedelta(days=1, hours=1))
    assert review is not None
    # 24 quarter hours of 1 kW at the charge's efficiency: about 6 kWh on a 10 kWh battery, held all day.
    assert review.plan.end_soc_pct > 90.0
    # The real battery's plans never meant more than 42.5 %; self-consumption ends at the floor.
    assert review.self_consumption.end_soc_pct == pytest.approx(BATTERY.min_soc_pct)


def test_the_review_does_not_hold_more_than_the_plans_asked_for() -> None:
    day = date(2026, 11, 13)
    buckets = _shadow_day()
    # The day's inputs as the plans had them: its prices, the house as forecast (1 kW), no sun.
    house = {MIDNIGHT + timedelta(hours=hour): 1.0 for hour in range(24)}
    inputs = ReplayInputs(
        day=day,
        tz=TZ,
        battery=BATTERY,
        modes=("balanced", "max_profit"),
        start_soc_pct=REAL_SOC,
        wear=0.0,
        sell_margin=100.0,
        prices=tuple(PriceSlot(b.start, b.end, float(b.buy or 0.0), 0.0) for b in buckets),
        house_by_hour=house,
        solar_wh_by_hour=None,
        buckets=tuple(buckets),
    )
    actions = replay(inputs)
    assert actions is not None
    review = review_day(
        day, buckets, BATTERY, TZ, MIDNIGHT + timedelta(days=1, hours=1), ["balanced", "max_profit"], "balanced",
        replayed=actions,
    )
    assert review is not None and review.replanned
    assert review.plan.end_soc_pct <= PLANNED_AFTER_CHARGE + 1.0
    # Charged in the cheap night and spent in the expensive day: it beats self-consumption, which only has the 40 %.
    assert review.saving > 0
