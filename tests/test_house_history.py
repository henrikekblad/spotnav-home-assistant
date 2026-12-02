"""The house card's history (`site/history_period.py`, `site/house_period.py`): periods on the site's clock, the energy
summed from per-period flows, the cost at the held prices, the battery's reviewed days and the forecasts' errors, and
the contract fixtures the card reads (`tests/fixtures/house_history/`, `SPOTNAV_WRITE_FIXTURES=1` rewrites them)."""

from __future__ import annotations

import json
import os
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

from custom_components.spotnav.api.house_history import read_archived_reviews
from custom_components.spotnav.battery.hindsight import CellTemperature
from custom_components.spotnav.battery.plan_shadow import DayReview, PriceSlot, Run
from custom_components.spotnav.day_record import review_part
from custom_components.spotnav.site.energy_flow import EnergyHour, inverter_use
from custom_components.spotnav.site.history_period import (
    PERIOD_DAY,
    PERIOD_MONTH,
    PERIOD_YEAR,
    bucket_key,
    bucket_keys,
    period_of,
    requested_period,
    shifted,
    utc_bounds,
)
from tests.test_house_view import facit_for

from custom_components.spotnav.site.spotnav_saving import DaySaving
from custom_components.spotnav.battery.stored_value import Flow
from custom_components.spotnav.site.sun_value import BASIS_QUARTER, SunDay
from custom_components.spotnav.site.perfect_view import perfect_block
from custom_components.spotnav.site.house_period import (
    BUCKET_KEYS,
    HISTORY_KEYS,
    HouseHistoryInputs,
    house_history,
    slot_prices,
)

TZ = "Europe/Stockholm"
FIXTURES = Path(__file__).parent / "fixtures" / "house_history"
NOW = datetime(2026, 11, 16, 13, 20, tzinfo=timezone.utc)
MONEY = ("SEK", "kr", "öre")


def _fixture(name: str, payload: dict[str, Any]) -> None:
    path = FIXTURES / name
    payload = json.loads(json.dumps(payload))
    if os.environ.get("SPOTNAV_WRITE_FIXTURES") == "1":
        FIXTURES.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
    assert json.loads(path.read_text(encoding="utf-8")) == payload, f"{name} drifted from the backend"


def hours_of(first: datetime, end: datetime) -> list[datetime]:
    out = []
    moment = first
    while moment < end:
        out.append(moment)
        moment += timedelta(hours=1)
    return out


def villa_hour(start: datetime) -> EnergyHour:
    """An hour of a villa with sun, a battery, a heat pump and an evening car: the sun at midday, the battery charged
    by it and given back in the evening, the car from 22."""
    hour = (start + timedelta(hours=1)).hour  # CET, close enough for the shape
    sun = 1.5 if 10 <= hour < 14 else 0.0
    return EnergyHour(
        start=start,
        grid_in=0.4 if sun else (1.2 if hour < 17 else 0.6),
        grid_out=0.2 if sun else 0.0,
        solar=sun,
        battery_in=0.5 if sun else 0.0,
        battery_out=0.6 if 17 <= hour < 21 else 0.0,
        car=3.0 if hour >= 22 else 0.0,
        heat=0.8,
    )


def flat_slots(first: datetime, end: datetime, buy: float = 150.0, sell: float = 60.0) -> list[PriceSlot]:
    out = []
    moment = first
    while moment < end:
        price = buy + (100.0 if (moment + timedelta(hours=1)).hour in (17, 18, 19) else 0.0)
        out.append(PriceSlot(moment, moment + timedelta(minutes=15), price, sell))
        moment += timedelta(minutes=15)
    return out


def review(day: date, cost: float = 3000.0, **extra: Any) -> DayReview:
    base = dict(
        day=day,
        reviewed_at=datetime.combine(day + timedelta(days=1), datetime.min.time(), timezone.utc),
        quarters=96,
        covered=96,
        unplanned=0,
        start_soc_pct=40.0,
        end_value=120.0,
        usable_kwh=40.0,
        actual=Run(cost, 40.0),
        plan=Run(cost - 100.0, 40.0),
        self_consumption=Run(cost + 50.0, 40.0),
        modes={"balanced": Run(cost - 100.0, 40.0), "max_profit": Run(cost - 150.0, 40.0)},
        mode="balanced",
        no_battery_cost=cost + 400.0,
        sun_gave=700.0,
        sun_quarters=96,
    )
    base.update(extra)
    return DayReview(**base)  # type: ignore[arg-type]


# ------------------------------------------------------------------------------------------------ periods


def test_periods_start_and_end_on_local_midnights() -> None:
    day = period_of(PERIOD_DAY, date(2026, 11, 15))
    month = period_of(PERIOD_MONTH, date(2026, 11, 15))
    year = period_of(PERIOD_YEAR, date(2026, 11, 15))
    assert (month.first, month.end) == (date(2026, 11, 1), date(2026, 12, 1))
    assert (year.first, year.end) == (date(2026, 1, 1), date(2027, 1, 1))
    start, end = utc_bounds(day, TZ)
    assert start == datetime(2026, 11, 14, 23, tzinfo=timezone.utc) and end - start == timedelta(hours=24)


def test_dst_days_have_23_and_25_hourly_buckets() -> None:
    autumn = period_of(PERIOD_DAY, date(2026, 10, 25))
    spring = period_of(PERIOD_DAY, date(2026, 3, 29))
    assert len(bucket_keys(autumn, TZ)) == 25 and len(set(bucket_keys(autumn, TZ))) == 25
    assert len(bucket_keys(spring, TZ)) == 23
    # The repeated 02:00 is two buckets, told apart by the offset.
    assert "2026-10-25T02:00:00+02:00" in bucket_keys(autumn, TZ)
    assert "2026-10-25T02:00:00+01:00" in bucket_keys(autumn, TZ)


def test_year_boundary_shifts_and_buckets() -> None:
    january = period_of(PERIOD_MONTH, date(2026, 1, 10))
    assert shifted(january, -1) == period_of(PERIOD_MONTH, date(2025, 12, 1))
    assert shifted(period_of(PERIOD_MONTH, date(2025, 12, 31)), 1) == january
    assert shifted(period_of(PERIOD_YEAR, date(2026, 6, 1)), -1).first == date(2025, 1, 1)
    # New Year's Eve 23:30 local is still December, though it is 22:30 UTC.
    late = datetime(2025, 12, 31, 22, 30, tzinfo=timezone.utc)
    assert bucket_key(period_of(PERIOD_YEAR, date(2025, 1, 1)), late, TZ) == "2025-12"
    assert bucket_key(period_of(PERIOD_MONTH, date(2026, 1, 1)), datetime(2025, 12, 31, 23, 30, tzinfo=timezone.utc), TZ) == "2026-01-01"


def test_requested_period_refuses_what_it_cannot_show() -> None:
    today = date(2026, 1, 5)
    assert requested_period("month", "2025-12-15", today) == period_of(PERIOD_MONTH, date(2025, 12, 1))
    assert requested_period("year", None, today).first == date(2026, 1, 1)
    for kind, raw in (("week", "2026-01-01"), ("day", "2026-01-06"), ("day", "2026-13-01"), ("day", 20260101), ("month", "2015-01-01")):
        with pytest.raises(ValueError):
            requested_period(kind, raw, today)


# ------------------------------------------------------------------------------------------------ energy and cost


#: The villa's arbitrage on each day from the 3rd to the 16th (öre): the evening's four hours and a morning hour sold
#: below what it was stored at.
ARBITRAGE_HOURS = {17: 120.0, 18: 140.0, 19: 90.0, 20: 40.0, 7: -15.0}
DAY_ARBITRAGE = sum(ARBITRAGE_HOURS.values())


def villa_arbitrage() -> tuple[dict[date, float], dict[datetime, float]]:
    days: dict[date, float] = {}
    hours: dict[datetime, float] = {}
    for day in range(3, 17):
        days[date(2026, 11, day)] = DAY_ARBITRAGE
        for local, value in ARBITRAGE_HOURS.items():
            hours[datetime(2026, 11, day, local - 1, tzinfo=timezone.utc)] = value
    return days, hours


def villa_flows() -> tuple[dict[date, Flow], dict[datetime, Flow]]:
    """Each arbitrage hour gave 1 kWh that cost 225, the day's mean, and charged 0.5 kWh, and a day's hours in all."""
    days: dict[date, Flow] = {}
    hours: dict[datetime, Flow] = {}
    for day in range(4, 17):
        total = Flow()
        for local, value in ARBITRAGE_HOURS.items():
            flow = Flow(1.0, 225.0 + value, 225.0, 0.5, 40.0)
            hours[datetime(2026, 11, day, local - 1, tzinfo=timezone.utc)] = flow
            total.add(flow)
        days[date(2026, 11, day)] = total
    return days, hours


def month_inputs(**extra: Any) -> HouseHistoryInputs:
    period = period_of(PERIOD_MONTH, date(2026, 11, 1))
    start, _end = utc_bounds(period, TZ)
    last = datetime(2026, 11, 16, 13, tzinfo=timezone.utc)
    hours = hours_of(start, last)
    base = dict(
        site_id="site_villa",
        now=NOW,
        tz=TZ,
        period=period,
        periods=[villa_hour(hour) for hour in hours],
        has_solar=True,
        has_battery=True,
        has_heat=True,
        prices=flat_slots(start - timedelta(days=1), last + timedelta(days=1)),
        money=MONEY,
        # The car's figure from the 10th; the battery under its own control (no part); the heat lowered on two days.
        savings={
            date(2026, 11, day): DaySaving(
                car=150.0 + 10 * day, heat=60.0 if day in (12, 13) else None, battery_share=0.0, car_planned=day in (12, 13)
            )
            for day in range(10, 17)
        },
        reviews=[
            review(
                date(2026, 11, day),
                # The 7th is partial (no share); on the 9th the perfect plan saved under 5 kr (too small to compare).
                facit=None
                if day < 6
                else facit_for(date(2026, 11, 9), 420.0, 300.0, 380.0, 360.0)
                if day == 9
                else facit_for(date(2026, 11, day), 900.0 + 20 * day, 700.0 + 15 * day, 820.0, 760.0, provisional=day == 15, measured=80 if day == 7 else 96),
                cell_temperature=None if day < 8 else CellTemperature(19.5 + day * 0.2, 23.0 + day * 0.3, 15 if day == 12 else 0, 1440),
            )
            for day in range(3, 16)
        ],
        archived=frozenset({date(2026, 11, 3)}),
        forecast_mae={"house_kw": {date(2026, 11, 14): 0.4, date(2026, 11, 15): 0.6, date(2026, 10, 31): 9.0}},
        arbitrage_days=villa_arbitrage()[0],
        arbitrage_hours=villa_arbitrage()[1],
        flow_days=villa_flows()[0],
        flow_hours=villa_flows()[1],
    )
    base.update(extra)
    return HouseHistoryInputs(**base)  # type: ignore[arg-type]


def test_month_buckets_sum_the_hours_and_the_flow_is_the_sum_of_the_hours() -> None:
    answer = house_history(month_inputs())
    assert tuple(answer) == HISTORY_KEYS
    buckets = answer["buckets"]
    assert len(buckets) == 30 and all(tuple(bucket) == BUCKET_KEYS for bucket in buckets)
    full = next(bucket for bucket in buckets if bucket["key"] == "2026-11-10")
    assert full["periods"] == 24
    assert full["heat"] <= 24 * 0.8 and full["heat"] == pytest.approx(full["use"] - full["house"] - full["car"], abs=0.01)
    assert full["solar"] == pytest.approx(4 * 1.5)
    # Today has its completed hours only, later days none.
    today = next(bucket for bucket in buckets if bucket["key"] == "2026-11-16")
    assert today["periods"] == 14
    assert next(bucket for bucket in buckets if bucket["key"] == "2026-11-20")["periods"] == 0
    flow = answer["energy_flow"]
    nodes = {node["id"]: node["kwh"] for node in flow["nodes"]}
    assert nodes["source.solar"] == pytest.approx(sum(bucket["solar"] or 0 for bucket in buckets), abs=0.05)
    assert nodes["use.heat"] == pytest.approx(sum(bucket["heat"] or 0 for bucket in buckets), abs=0.05)
    assert nodes["use.house"] == pytest.approx(sum(bucket["house"] for bucket in buckets), abs=0.05)
    # Allocated hour by hour, an hour that imported and exported is netted: never more than the meters.
    assert nodes["source.grid"] <= sum(bucket["grid_in"] for bucket in buckets)
    assert answer["period"] == "month" and answer["complete"] is False and answer["date"] == "2026-11-01"


def test_the_inverter_on_a_battery_read_at_the_battery_stays_in_the_house_and_is_the_sum_of_the_days() -> None:
    as_read = month_inputs()
    counted = month_inputs(periods=inverter_use(as_read.periods or [], (0.0346, 0.0431), 0.19))
    before, after = house_history(as_read), house_history(counted)
    assert before["energy_flow"]["inverter_kwh"] is None
    used = after["energy_flow"]["inverter_kwh"]
    assert used is not None and used > 0
    # The month's is its periods' summed, and the house still holds it.
    assert used == pytest.approx(sum(item.inverter or 0.0 for item in counted.periods or []), abs=0.01)

    def house(answer: dict[str, Any]) -> float:
        return next(node["kwh"] for node in answer["energy_flow"]["nodes"] if node["role"] == "house")

    assert house(before) == pytest.approx(house(after), abs=0.01)


def test_cost_prices_each_hour_and_counts_the_unpriced() -> None:
    inputs = month_inputs()
    answer = house_history(inputs)
    cost = answer["cost"]
    assert cost["periods"] == cost["priced"] == len(inputs.periods)
    expected = 0.0
    for item in inputs.periods:
        dear = (item.start + timedelta(hours=1)).hour in (17, 18, 19)
        expected += item.grid_in * (250.0 if dear else 150.0) - item.grid_out * 60.0
    assert cost["net"] == pytest.approx(expected, abs=0.05)
    assert sum(bucket["cost"] or 0 for bucket in answer["buckets"]) == pytest.approx(expected, abs=0.5)
    # Prices only from the 10th: the earlier hours are counted, not priced.
    start = datetime(2026, 11, 9, 23, tzinfo=timezone.utc)
    later = house_history(month_inputs(prices=flat_slots(start, NOW + timedelta(days=1))))
    assert later["cost"]["priced"] < later["cost"]["periods"]
    assert next(bucket for bucket in later["buckets"] if bucket["key"] == "2026-11-05")["cost"] is None


def test_a_bucket_has_the_batterys_arbitrage_by_the_hour_or_by_its_days() -> None:
    day = house_history(month_inputs(period=period_of(PERIOD_DAY, date(2026, 11, 10))))
    by_hour = {bucket["key"][11:13]: bucket["arbitrage"] for bucket in day["buckets"]}
    assert (by_hour["17"], by_hour["20"], by_hour["07"], by_hour["03"]) == (120.0, 40.0, -15.0, None)
    assert sum(value or 0 for value in by_hour.values()) == pytest.approx(DAY_ARBITRAGE)
    month = house_history(month_inputs())
    by_day = {bucket["key"]: bucket["arbitrage"] for bucket in month["buckets"]}
    assert by_day["2026-11-10"] == pytest.approx(DAY_ARBITRAGE) and by_day["2026-11-02"] is None
    year = house_history(month_inputs(period=period_of(PERIOD_YEAR, date(2026, 11, 1))))
    by_month = {bucket["key"]: bucket["arbitrage"] for bucket in year["buckets"]}
    assert by_month["2026-11"] == pytest.approx(14 * DAY_ARBITRAGE) and by_month["2026-10"] is None
    for alone in (month_inputs(arbitrage_days={}, arbitrage_hours={}), month_inputs(has_battery=False)):
        assert all(bucket["arbitrage"] is None for bucket in house_history(alone)["buckets"])


def test_a_days_hours_share_the_days_cost_per_kwh_and_keep_its_sum() -> None:
    """The stock leaves its losses on the last kWh, so their cost climbs through a discharge: the hours show every kWh
    at the day's mean cost (here 300), with the same sum, and an hour worth less than that is still below the line."""
    first = datetime(2026, 11, 13, 16, tzinfo=timezone.utc)  # 17:00 local
    flows = {
        first: Flow(2.0, 800.0, 560.0),
        first + timedelta(hours=1): Flow(1.0, 330.0, 340.0),
        first + timedelta(hours=2): Flow(1.0, 270.0, 300.0),
        first + timedelta(hours=3): Flow(charged=2.0, charge_cost=500.0),
        # The next local day's first hour is not this day's.
        datetime(2026, 11, 13, 23, tzinfo=timezone.utc): Flow(1.0, 500.0, 100.0),
    }
    values = {hour: flow.worth - flow.cost for hour, flow in flows.items() if flow.discharged}
    inputs = dict(period=period_of(PERIOD_DAY, date(2026, 11, 13)), savings={date(2026, 11, 13): DaySaving(battery_share=0.25)})

    def hours(**extra: Any) -> dict[str, Any]:
        answer = house_history(month_inputs(**{**inputs, "arbitrage_hours": values, "flow_hours": flows, **extra}))
        return {bucket["key"][11:13]: bucket for bucket in answer["buckets"]}

    even = hours()
    assert [even[hour]["arbitrage"] for hour in ("17", "18", "19")] == [pytest.approx(x) for x in (200.0, 30.0, -30.0)]
    assert sum(even[hour]["arbitrage"] or 0.0 for hour in even) == pytest.approx(240.0 - 10.0 - 30.0)
    for hour in ("17", "18", "19"):
        flow = even[hour]["battery_flow"]
        assert flow["worth"] - flow["cost"] == pytest.approx(even[hour]["arbitrage"])
        assert even[hour]["own_battery"] == pytest.approx(even[hour]["arbitrage"] * 0.75)
        assert even[hour]["saving_battery"] == pytest.approx(even[hour]["arbitrage"] * 0.25)
    assert even["20"]["arbitrage"] is None and even["20"]["battery_flow"]["charge_cost"] == 500.0
    assert even["00"]["arbitrage"] is None
    # What was kept is never changed.
    assert flows[first].cost == 560.0 and values[first] == 240.0
    # An hour without its parts, or whose parts do not make up its arbitrage: the whole day as it was kept.
    missing = hours(flow_hours={hour: flow for hour, flow in flows.items() if hour != first})
    assert [missing[hour]["arbitrage"] for hour in ("17", "18", "19")] == [240.0, -10.0, -30.0]
    partial = hours(arbitrage_hours={**values, first: 300.0})
    assert [partial[hour]["arbitrage"] for hour in ("17", "18", "19")] == [300.0, -10.0, -30.0]
    assert partial["18"]["battery_flow"]["cost"] == 340.0


def test_a_bucket_has_what_its_arbitrage_is_made_of_where_it_is_kept() -> None:
    day = house_history(month_inputs(period=period_of(PERIOD_DAY, date(2026, 11, 10))))
    hour = next(bucket for bucket in day["buckets"] if bucket["key"][11:13] == "17")
    assert hour["battery_flow"] == {"discharged": 1.0, "worth": 345.0, "cost": 225.0, "charged": 0.5, "charge_cost": 40.0}
    assert hour["arbitrage"] == 120.0
    assert next(bucket for bucket in day["buckets"] if bucket["key"][11:13] == "03")["battery_flow"] is None
    month = house_history(month_inputs())
    by_day = {bucket["key"]: bucket["battery_flow"] for bucket in month["buckets"]}
    assert by_day["2026-11-10"]["discharged"] == 5.0 and by_day["2026-11-10"]["charged"] == 2.5
    # The 3rd has an arbitrage but no breakdown: no part of it is shown; the month holds days without it too.
    assert by_day["2026-11-03"] is None and by_day["2026-11-02"] is None
    year = house_history(month_inputs(period=period_of(PERIOD_YEAR, date(2026, 11, 1))))
    assert next(bucket for bucket in year["buckets"] if bucket["key"] == "2026-11")["battery_flow"] is None
    for alone in (month_inputs(flow_days={}, flow_hours={}), month_inputs(has_battery=False)):
        assert all(bucket["battery_flow"] is None for bucket in house_history(alone)["buckets"])


def test_a_bucket_has_its_mean_prices_where_priced() -> None:
    day = house_history(month_inputs(period=period_of(PERIOD_DAY, date(2026, 11, 10))))
    by_hour = {bucket["key"][11:13]: bucket for bucket in day["buckets"]}
    assert (by_hour["17"]["buy"], by_hour["17"]["sell"]) == (250.0, 60.0)
    assert (by_hour["03"]["buy"], by_hour["03"]["sell"]) == (150.0, 60.0)
    month = house_history(month_inputs())
    full = next(bucket for bucket in month["buckets"] if bucket["key"] == "2026-11-10")
    # Three dear hours of 24.
    assert full["buy"] == pytest.approx((21 * 150.0 + 3 * 250.0) / 24, abs=0.01)
    assert next(bucket for bucket in month["buckets"] if bucket["key"] == "2026-11-20")["buy"] is None
    unpriced = house_history(month_inputs(money=None, prices=()))
    assert all(bucket["buy"] is None and bucket["sell"] is None for bucket in unpriced["buckets"])


def test_an_hour_priced_by_quarters_is_their_mean_and_a_gap_leaves_it_unpriced() -> None:
    start = datetime(2026, 11, 10, 10, tzinfo=timezone.utc)
    slots = [PriceSlot(start + timedelta(minutes=15 * q), start + timedelta(minutes=15 * (q + 1)), 100.0 + 40 * q, 50.0) for q in range(4)]
    hour = EnergyHour(start=start, grid_in=1.0, grid_out=0.0)
    assert slot_prices(hour, slots) == pytest.approx((160.0, 50.0))
    assert slot_prices(hour, slots[:3]) is None


def test_missing_meters_and_prices() -> None:
    answer = house_history(month_inputs(periods=None, reviews=None))
    assert answer["energy_flow"] is None and answer["buckets"] == [] and answer["cost"] is None
    assert answer["review"] is None
    unpriced = house_history(month_inputs(money=None, prices=()))
    assert unpriced["cost"] is None and unpriced["money"] is None
    assert all(bucket["cost"] is None for bucket in unpriced["buckets"])


def test_a_dst_day_allocates_all_25_hours() -> None:
    period = period_of(PERIOD_DAY, date(2026, 10, 25))
    start, end = utc_bounds(period, TZ)
    hours = hours_of(start, end)
    answer = house_history(month_inputs(period=period, periods=[villa_hour(hour) for hour in hours], now=end + timedelta(days=2)))
    assert len(answer["buckets"]) == 25
    assert all(bucket["periods"] == 1 for bucket in answer["buckets"])
    assert answer["energy_flow"]["hours"] == 25
    assert answer["complete"] is True


def test_a_year_buckets_by_month_across_new_year() -> None:
    period = period_of(PERIOD_YEAR, date(2025, 6, 1))
    hours = [datetime(2025, 12, 31, 22, tzinfo=timezone.utc), datetime(2025, 12, 31, 23, tzinfo=timezone.utc)]
    answer = house_history(month_inputs(period=period, periods=[villa_hour(hour) for hour in hours], reviews=[]))
    december = next(bucket for bucket in answer["buckets"] if bucket["key"] == "2025-12")
    assert december["periods"] == 1  # 23:00 local; midnight is 2026's
    assert [bucket["key"] for bucket in answer["buckets"]][0] == "2025-01"
    assert answer["review"] is None


# ------------------------------------------------------------------------------------------------ reviews


def test_reviews_sum_over_the_period_and_say_how_many_days() -> None:
    answer = house_history(month_inputs())
    block = answer["review"]
    assert block["days"] == 13 and block["period_days"] == 15 and block["archived"] == 1
    assert block["battery_saving"] == pytest.approx(13 * 400.0)
    assert block["sun_gave"] == pytest.approx(13 * 700.0)
    assert block["against_nothing"] == pytest.approx(13 * 1100.0)
    assert block["actual_cost"] == pytest.approx(13 * 3000.0)
    assert block["plan_saving"] == pytest.approx(13 * 150.0)
    assert block["own_saving"] == pytest.approx(13 * 50.0)
    assert block["modes"]["max_profit"] == {"saving": pytest.approx(13 * 200.0), "days": 13}
    assert block["modes"]["self_consumption"] == {"saving": None, "days": 0}
    assert block["mode"] == "balanced"


def test_reviews_outside_the_period_and_without_figures() -> None:
    reviews = [review(date(2026, 10, 31)), review(date(2026, 11, 2), no_battery_cost=None, sun_quarters=None)]
    block = house_history(month_inputs(reviews=reviews))["review"]
    assert block["days"] == 1
    assert block["battery_saving"] is None and block["battery_days"] == 0
    assert block["sun_gave"] is None and block["against_nothing"] is None


def test_a_bucket_carries_the_battery_money_of_its_reviewed_days() -> None:
    buckets = house_history(month_inputs())["buckets"]
    by_key = {bucket["key"]: bucket for bucket in buckets}
    assert by_key["2026-11-05"]["battery_saving"] == pytest.approx(400.0) and by_key["2026-11-05"]["battery_days"] == 1
    assert by_key["2026-11-02"]["battery_saving"] is None and by_key["2026-11-02"]["battery_days"] == 0
    # A reviewed day that made the battery dearer is kept negative.
    worse = house_history(month_inputs(reviews=[review(date(2026, 11, 5), no_battery_cost=2900.0)]))["buckets"]
    assert {bucket["key"]: bucket for bucket in worse}["2026-11-05"]["battery_saving"] == pytest.approx(-100.0)


def test_a_year_bucket_sums_the_month_and_the_hours_of_a_day_have_none() -> None:
    year = period_of(PERIOD_YEAR, date(2026, 1, 1))
    start, _end = utc_bounds(year, TZ)
    first = house_history(month_inputs(period=year, periods=[], reviews=[review(date(2026, 11, 3)), review(date(2026, 11, 4)), review(date(2026, 10, 30))]))
    by_key = {bucket["key"]: bucket for bucket in first["buckets"]}
    assert by_key["2026-11"]["battery_saving"] == pytest.approx(800.0) and by_key["2026-11"]["battery_days"] == 2
    assert by_key["2026-10"]["battery_days"] == 1 and by_key["2026-01"]["battery_saving"] is None
    day = period_of(PERIOD_DAY, date(2026, 11, 15))
    hourly = house_history(month_inputs(period=day, reviews=[review(date(2026, 11, 15))]))["buckets"]
    assert all(bucket["battery_saving"] is None and bucket["battery_days"] == 0 for bucket in hourly)


def test_a_bucket_has_the_suns_value_of_its_reviewed_days_and_the_period_the_reviews_sum() -> None:
    # Each day's figure is the review's `sun_value`, the same the Money section sums (`review.sun_gave`).
    reviews = [review(date(2026, 11, day), sun_gave=100.0 * day) for day in (3, 4, 5)] + [review(date(2026, 11, 6), sun_quarters=None)]
    answer = house_history(month_inputs(reviews=reviews))
    by_key = {bucket["key"]: bucket for bucket in answer["buckets"]}
    assert [by_key[f"2026-11-0{day}"]["sun_gave"] for day in (3, 4, 5)] == [pytest.approx(300.0), pytest.approx(400.0), pytest.approx(500.0)]
    assert by_key["2026-11-06"]["sun_gave"] is None and by_key["2026-11-07"]["sun_gave"] is None
    assert sum(bucket["sun_gave"] or 0.0 for bucket in answer["buckets"]) == pytest.approx(answer["review"]["sun_gave"]) == pytest.approx(1200.0)
    for item in reviews:
        if item.sun_value is not None:
            assert by_key[item.day.isoformat()]["sun_gave"] == pytest.approx(item.sun_value)
    # A year's month sums its days.
    year = house_history(month_inputs(period=period_of(PERIOD_YEAR, date(2026, 1, 1)), periods=[], reviews=reviews + [review(date(2026, 10, 30), sun_gave=50.0)]))
    months = {bucket["key"]: bucket for bucket in year["buckets"]}
    assert months["2026-11"]["sun_gave"] == pytest.approx(1200.0) and months["2026-10"]["sun_gave"] == pytest.approx(50.0)
    assert months["2026-01"]["sun_gave"] is None and year["review"]["sun_gave"] == pytest.approx(1250.0)
    day = house_history(month_inputs(period=period_of(PERIOD_DAY, date(2026, 11, 4)), reviews=reviews))
    # A day's hours have the sun's value from each hour's meters, the battery's charge and discharge taken out (the
    # review's sum is a whole day's per quarter hour, so the hours need not add up to it exactly).
    sunny = [bucket for bucket in day["buckets"] if bucket["solar"]]
    assert sunny and all(bucket["sun_gave"] is not None for bucket in sunny)
    assert all(bucket["sun_gave"] is None for bucket in day["buckets"] if bucket["solar"] is None)
    assert day["review"]["sun_gave"] == pytest.approx(400.0)
    # Without the sun's production, or without a battery's reviews, there is no sun figure anywhere.
    dark = house_history(month_inputs(reviews=[review(date(2026, 11, day), sun_quarters=None) for day in (3, 4)]))
    assert all(bucket["sun_gave"] is None for bucket in dark["buckets"]) and dark["review"]["sun_gave"] is None
    none = house_history(month_inputs(reviews=None, has_battery=False, has_solar=False))
    assert all(bucket["sun_gave"] is None for bucket in none["buckets"]) and none["review"] is None
    # Never inside what SpotNav saved.
    sunless = house_history(month_inputs(reviews=[replace(item, sun_quarters=None) for item in reviews]))
    assert answer["saving"] == sunless["saving"]
    assert [bucket["saving"] for bucket in answer["buckets"]] == [bucket["saving"] for bucket in sunless["buckets"]]


def test_forecast_errors_are_the_mean_over_the_period() -> None:
    forecast = house_history(month_inputs())["forecast"]
    assert forecast["house"] == {"mae": 0.5, "days": 2}
    assert forecast["sun"] is None and forecast["soc"] is None


def test_archived_reviews_are_read_from_exported_days(tmp_path: Path) -> None:
    kept = review(date(2026, 9, 3))
    (tmp_path / "2026-09-03.json").write_text(json.dumps({"battery_review": review_part(kept)}), encoding="utf-8")
    (tmp_path / "2026-09-04.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "2026-09-05.json").write_text(json.dumps({"battery_review": None}), encoding="utf-8")
    found = read_archived_reviews(tmp_path, [date(2026, 9, day) for day in range(1, 7)])
    assert list(found) == [date(2026, 9, 3)]
    assert found[date(2026, 9, 3)].battery_saving == pytest.approx(400.0)
    assert read_archived_reviews(tmp_path / "missing", [date(2026, 9, 3)]) == {}


def test_a_day_without_a_share_says_why_and_the_month_counts_whole_days() -> None:
    review = house_history(month_inputs())["review"]
    notes = {row["date"]: row["share_note"] for row in review["by_day"]}
    assert notes["2026-11-07"] == "partial" and notes["2026-11-09"] == "small" and notes["2026-11-05"] is None
    assert notes["2026-11-10"] is None
    shares = {row["date"]: row["own_share"] for row in review["by_day"]}
    assert shares["2026-11-07"] is None and shares["2026-11-09"] is None and shares["2026-11-10"] is not None
    perfect = review["perfect"]
    # Days 6 to 15 have a perfect plan; the 7th is partial and left out, the 9th counts in the sums.
    assert perfect["days"] == 9 and perfect["partial"] == 1 and perfect["shares"]["own"] is not None


def test_each_day_and_month_stands_against_no_battery_with_what_was_left_at_midnight() -> None:
    by_day = {row["date"]: row for row in house_history(month_inputs())["review"]["by_day"]}
    # A day with its perfect plan: the three ways from it, the real one the battery's own (no SpotNav control).
    tenth = by_day["2026-11-10"]
    assert tenth["real_vs_none"] == pytest.approx(850.0) and tenth["plan_vs_none"] == pytest.approx(820.0)
    assert tenth["perfect_vs_none"] == pytest.approx(1100.0) and tenth["controlled"] == 0.0
    # Before it is worked out: the review's runs against its no-battery cost, the change in the battery at its
    # end value (none here), and no perfect figure; nothing says who controlled the battery.
    fourth = by_day["2026-11-04"]
    assert fourth["real_vs_none"] == pytest.approx(400.0) and fourth["plan_vs_none"] == pytest.approx(500.0)
    assert fourth["perfect_vs_none"] is None and fourth["controlled"] is None
    filled = house_history(month_inputs(reviews=[review(date(2026, 11, 4), actual=Run(3000.0, 50.0))]))["review"]["by_day"][0]
    assert filled["real_vs_none"] == pytest.approx(400.0 + 0.1 * 40.0 * 120.0)
    bare = house_history(month_inputs(reviews=[review(date(2026, 11, 4), no_battery_cost=None)]))["review"]["by_day"][0]
    assert bare["real_vs_none"] is None and bare["plan_vs_none"] is None
    assert house_history(month_inputs())["review"]["by_month"] is None
    # A year: a row per month, summed over its reviewed days, its share over its whole days.
    year = house_history(month_inputs(period=period_of(PERIOD_YEAR, date(2026, 1, 1))))["review"]
    (november,) = year["by_month"]
    assert november["month"] == "2026-11" and november["days"] == 13 and november["month_days"] == 15
    assert november["real_vs_none"] == pytest.approx(sum(row["real_vs_none"] for row in by_day.values()))
    assert november["perfect_vs_none"] == pytest.approx(sum(row["perfect_vs_none"] or 0 for row in by_day.values()))
    assert november["own_share"] == house_history(month_inputs())["review"]["perfect"]["shares"]["own"]
    assert november["share_note"] is None and november["controlled"] == 0.0


def test_the_period_counts_the_days_spotnav_controlled_the_car() -> None:
    saving = house_history(month_inputs())["saving"]
    assert saving["car_days"] == 7 and saving["car_controlled_days"] == 2
    none = {day: replace(item, car_planned=False) for day, item in month_inputs().savings.items()}
    assert house_history(month_inputs(savings=none))["saving"]["car_controlled_days"] == 0


def test_own_control_days_say_what_the_battery_saved_and_what_the_plan_would_have() -> None:
    """The fixture's battery runs under its own control from the 10th (share 0): each reviewed such day has the Day by
    day table's two figures against no battery, what was left at midnight counted."""
    month = house_history(month_inputs())
    by_key = {bucket["key"]: bucket for bucket in month["buckets"]}
    rows = {row["date"]: row for row in month["review"]["by_day"] if row["date"] >= "2026-11-10"}
    assert len(rows) == 6 and rows["2026-11-12"]["real_vs_none"] == pytest.approx(880.0)
    for day, row in rows.items():
        assert by_key[day]["own_battery"] == pytest.approx(row["real_vs_none"])
        assert by_key[day]["would_battery"] == pytest.approx(row["plan_vs_none"])
    # The 16th (today) has no review yet: no figure, as for its `battery_saving`.
    assert by_key["2026-11-16"]["own_battery"] is None and by_key["2026-11-16"]["would_battery"] is None
    assert by_key["2026-11-16"]["battery_saving"] is None
    # Before the 10th nothing says who controlled the battery (no saving for the day): neither figure.
    assert by_key["2026-11-05"]["own_battery"] is None and by_key["2026-11-05"]["would_battery"] is None
    earned, would = (sum(row[name] for row in rows.values()) for name in ("real_vs_none", "plan_vs_none"))
    assert month["own_control"] == {
        "earned": pytest.approx(earned),
        "would": pytest.approx(would),
        "days": 6,
        "would_days": 6,
    }
    year = house_history(month_inputs(period=period_of(PERIOD_YEAR, date(2026, 11, 1))))
    november = {bucket["key"]: bucket for bucket in year["buckets"]}["2026-11"]
    assert november["own_battery"] == pytest.approx(earned) and november["would_battery"] == pytest.approx(would)
    # Before the perfect plan is worked out the review's own runs give both; a worse plan stays below the battery's own.
    worse = house_history(month_inputs(reviews=[review(date(2026, 11, 12), plan=Run(3200.0, 40.0), modes={})]))
    bucket = {b["key"]: b for b in worse["buckets"]}["2026-11-12"]
    assert bucket["own_battery"] == pytest.approx(400.0) and bucket["would_battery"] == pytest.approx(200.0)


def test_a_late_charge_for_the_next_day_is_neither_a_loss_nor_twice_the_gain() -> None:
    """The battery fills before midnight and empties the day after: what was left at midnight is counted on both days,
    while "batteriet sparade" follows the bill. Over the two days, at one end value, the sums agree."""
    filled = review(date(2026, 11, 12), start_soc_pct=0.0, no_battery_cost=3400.0, actual=Run(4600.0, 50.0))
    emptied = review(date(2026, 11, 13), start_soc_pct=50.0, no_battery_cost=3400.0, actual=Run(600.0, 0.0))
    month = house_history(month_inputs(reviews=[filled, emptied]))
    by_key = {bucket["key"]: bucket for bucket in month["buckets"]}
    assert [by_key[day]["battery_saving"] for day in ("2026-11-12", "2026-11-13")] == [pytest.approx(-1200.0), pytest.approx(2800.0)]
    assert [by_key[day]["own_battery"] for day in ("2026-11-12", "2026-11-13")] == [pytest.approx(1200.0), pytest.approx(400.0)]
    assert month["own_control"]["earned"] == pytest.approx(month["review"]["battery_saving"])


def test_controlled_days_have_no_own_control_and_a_mixed_day_splits_by_its_share() -> None:
    savings = {
        date(2026, 11, 12): DaySaving(battery=DAY_ARBITRAGE, battery_share=1.0),
        date(2026, 11, 13): DaySaving(battery=DAY_ARBITRAGE * 0.25, battery_share=0.25),
    }
    month = house_history(month_inputs(savings=savings))
    by_key = {bucket["key"]: bucket for bucket in month["buckets"]}
    assert by_key["2026-11-12"]["own_battery"] is None and by_key["2026-11-12"]["would_battery"] is None
    assert by_key["2026-11-13"]["own_battery"] == pytest.approx(895.0 * 0.75)
    assert by_key["2026-11-13"]["would_battery"] == pytest.approx(820.0 * 0.75)
    # SpotNav's part of the mixed day stays the arbitrage in its share.
    assert by_key["2026-11-13"]["saving_battery"] == pytest.approx(DAY_ARBITRAGE * 0.25)
    assert month["own_control"]["days"] == 1
    assert house_history(month_inputs(savings={date(2026, 11, 12): savings[date(2026, 11, 12)]}))["own_control"] is None
    assert house_history(month_inputs(has_battery=False))["own_control"] is None


def test_a_days_hours_have_the_battery_and_the_car_parts_and_the_heat_stays_a_days() -> None:
    day = period_of(PERIOD_DAY, date(2026, 11, 13))
    charge = datetime(2026, 11, 13, 21, tzinfo=timezone.utc)  # 22:00 local
    savings = {date(2026, 11, 13): DaySaving(battery=DAY_ARBITRAGE * 0.5, car=280.0, heat=60.0, battery_share=0.5)}
    answer = house_history(month_inputs(period=day, savings=savings, car_hours={charge: 280.0}))
    by_hour = {bucket["key"][11:13]: bucket for bucket in answer["buckets"]}
    assert by_hour["17"]["saving_battery"] == pytest.approx(60.0) and by_hour["17"]["own_battery"] == pytest.approx(60.0)
    assert by_hour["07"]["saving_battery"] == pytest.approx(-7.5) and by_hour["07"]["saving"] == pytest.approx(-7.5)
    assert by_hour["22"]["saving_car"] == pytest.approx(280.0) and by_hour["22"]["saving"] == pytest.approx(280.0)
    assert by_hour["12"]["saving"] is None and by_hour["12"]["saving_car"] is None
    assert all(bucket["saving_heat"] is None and bucket["would_battery"] is None for bucket in answer["buckets"])
    # The period's sums hold the heat too; the review's day gives the plan's figure for the whole day.
    assert answer["saving"]["heat"] == pytest.approx(60.0) and answer["saving"]["total"] == pytest.approx(DAY_ARBITRAGE * 0.5 + 340.0)
    # The day's own part is its saving against no battery, midnight's energy counted, in the own share; its hours stay the trade.
    assert answer["own_control"] == {
        "earned": pytest.approx(895.0 * 0.5),
        "would": pytest.approx(820.0 * 0.5),
        "days": 1,
        "would_days": 1,
    }
    assert sum(bucket["own_battery"] or 0.0 for bucket in answer["buckets"]) == pytest.approx(DAY_ARBITRAGE * 0.5)
    # Under SpotNav's control all day the hours are SpotNav's alone; a day without the car's figure has no car hour.
    own = house_history(month_inputs(period=day, savings={date(2026, 11, 13): DaySaving(battery=DAY_ARBITRAGE, battery_share=1.0)}, car_hours={charge: 280.0}))
    hours = {bucket["key"][11:13]: bucket for bucket in own["buckets"]}
    assert hours["17"]["saving_battery"] == pytest.approx(120.0) and hours["17"]["own_battery"] is None
    assert hours["22"]["saving_car"] is None and own["own_control"] is None


# ------------------------------------------------------------------------------------------------ fixtures


def test_contract_fixtures() -> None:
    _fixture("villa_month.json", house_history(month_inputs()))
    _fixture("villa_year.json", house_history(month_inputs(period=period_of(PERIOD_YEAR, date(2026, 11, 1)))))
    day = period_of(PERIOD_DAY, date(2026, 11, 15))
    start, end = utc_bounds(day, TZ)
    quarters = []
    for hour in hours_of(start, end):
        whole = villa_hour(hour)
        for q in range(4):
            quarters.append(
                EnergyHour(
                    start=hour + timedelta(minutes=15 * q),
                    minutes=15,
                    grid_in=whole.grid_in / 4,
                    grid_out=whole.grid_out / 4,
                    solar=(whole.solar or 0) / 4,
                    battery_in=(whole.battery_in or 0) / 4,
                    battery_out=(whole.battery_out or 0) / 4,
                    car=(whole.car or 0) / 4,
                    heat=(whole.heat or 0) / 4,
                )
            )
    _fixture(
        "villa_day.json",
        house_history(
            month_inputs(
                period=day,
                periods=quarters,
                step_min=15,
                # The evening's charge started at 22:00 local: the day's whole car figure in that hour.
                car_hours={datetime(2026, 11, 15, 21, tzinfo=timezone.utc): 300.0},
                forecast_mae={
                    "house_kw": {date(2026, 11, 15): 0.42},
                    "sun_kwh": {date(2026, 11, 15): 0.12},
                    "sun_kwh_corrected": {date(2026, 11, 15): 0.09},
                    "battery": {date(2026, 11, 15): 6.5},
                },
            )
        ),
    )
    # A site with the sun and no home battery: the sun's value of its own, by the hour in a day (here from the day's
    # quarter hours) and by the day in a month (the 14th from the night's review, the rest estimated by the hour).
    alone = dict(reviews=None, has_battery=False, arbitrage_days={}, arbitrage_hours={}, flow_days={}, flow_hours={}, savings={})
    plain = [replace(item, battery_in=None, battery_out=None) for item in quarters]
    _fixture("solar_alone_day.json", house_history(month_inputs(period=day, periods=plain, step_min=15, sun_stored={}, **alone)))
    reviewed = {date(2026, 11, 14): SunDay(date(2026, 11, 14), 912.5, 96, BASIS_QUARTER)}
    _fixture("solar_alone_month.json", house_history(month_inputs(periods=[replace(villa_hour(h), battery_in=None, battery_out=None) for h in hours_of(*utc_bounds(period_of(PERIOD_MONTH, date(2026, 11, 1)), TZ)) if h < NOW.replace(minute=0)], sun_stored=reviewed, **alone)))
    year = period_of(PERIOD_YEAR, date(2026, 1, 1))
    first, _ = utc_bounds(year, TZ)
    hours = [first + timedelta(hours=offset) for offset in range(0, 24 * 319, 3)]
    _fixture("house_alone_year.json", house_history(month_inputs(period=year, periods=[EnergyHour(start=h, grid_in=2.4, grid_out=0.0) for h in hours], has_solar=False, has_battery=False, has_heat=False, reviews=None)))


def test_a_day_the_battery_lost_money_says_loss_beside_its_zero_share() -> None:
    from custom_components.spotnav.site.house_period import SHARE_LOSS, _day_shares

    made = review(date(2026, 11, 12), facit=facit_for(date(2026, 11, 12), 900.0, -470.0, 820.0, 760.0))
    shares = _day_shares(made)
    assert shares["own_share"] == 0.0 and shares["share_note"] == SHARE_LOSS
    kept = review(date(2026, 11, 12), facit=facit_for(date(2026, 11, 12), 900.0, 470.0, 820.0, 760.0))
    assert _day_shares(kept)["share_note"] is None


def test_before_its_perfect_plan_a_days_spotnav_figure_is_its_mode_as_the_comparison_plans_it() -> None:
    from custom_components.spotnav.site.house_period import _day_against_none

    # The site's mode planned under the best rule (its comparison row) beside the plan in force, which ran capped.
    day = review(date(2026, 11, 3), modes={"balanced": Run(2700.0, 40.0)}, plan=Run(2950.0, 40.0), modes_basis="best")
    assert _day_against_none(day)["plan_vs_none"] == pytest.approx(3400.0 - 2700.0)
    # A day without the mode reviewed (it ran only part of the day) keeps the plan in force's figure.
    assert _day_against_none(replace(day, modes={}))["plan_vs_none"] == pytest.approx(3400.0 - 2950.0)


def test_a_day_has_the_week_up_to_it_beside_its_own_comparison_and_a_month_has_none() -> None:
    day = period_of(PERIOD_DAY, date(2026, 11, 12))
    review_part = house_history(month_inputs(period=day))["review"]
    own = review_part["perfect"]
    recent = review_part["perfect_recent"]
    # The day alone, and the 6th to the 12th: the 7th is partial, so six whole days.
    assert own["days"] == 1
    assert recent is not None and recent["days"] == 6 and recent["partial"] == 1
    # Nothing after the day enters the week.
    assert recent == perfect_block([r for r in month_inputs().reviews if date(2026, 11, 6) <= r.day <= date(2026, 11, 12)])
    assert house_history(month_inputs())["review"]["perfect_recent"] is None
    # A day with no reviewed day before it has no week.
    first = period_of(PERIOD_DAY, date(2026, 11, 3))
    assert house_history(month_inputs(period=first))["review"]["perfect_recent"] is None
