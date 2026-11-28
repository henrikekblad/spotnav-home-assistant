"""The grid fee by time band (`pricing/tariff_schedule.py`) and its place in the planner's price.

Pure: band lookup on the area's clock (quarter-hour edges, wraps over midnight, months and quarters, holidays as
Sundays, both DST days), the stored shape, the high-load window as a one-band schedule (the same hours as the window
itself, every quarter hour of a year), and `effective_minor_per_kwh` with bands and with a fixed sell price.
"""

from __future__ import annotations

import itertools
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from custom_components.spotnav.planning.planner import (
    FiscalChoice,
    HighLoadWindow,
    PlannerInputError,
    effective_minor_per_kwh,
)
from custom_components.spotnav.pricing.tariff_schedule import (
    band_from_window,
    TariffBand,
    TariffSchedule,
    TariffScheduleError,
)

BERLIN = ZoneInfo("Europe/Berlin")
MADRID = ZoneInfo("Europe/Madrid")


def _band(raw: dict[str, object]) -> TariffBand:
    return TariffBand.from_dict({"name": "", "days": "all", "from_month": 1, "to_month": 12, **raw})


#: A §14a Module 3 shape (an example, not one operator's figures): NT 00:00-06:00 and HT 17:00-20:45 in Q1 and Q4.
MODULE_3 = TariffSchedule(
    (
        _band({"name": "NT", "from_month": 10, "to_month": 3, "start": "00:00", "end": "06:00", "fee": 2.0}),
        _band({"name": "HT", "from_month": 10, "to_month": 3, "start": "17:00", "end": "20:45", "fee": 14.0}),
    ),
    tz="Europe/Berlin",
).validated(needs_zone=True)

#: Spain's 2.0TD periods with example fees: P3 at night and on weekends and holidays, P1 10-14 and 18-22.
TWO_TD = TariffSchedule(
    (
        _band({"name": "P3", "days": "weekends", "start": "00:00", "end": "24:00", "fee": 0.1}),
        _band({"name": "P3", "start": "00:00", "end": "08:00", "fee": 0.1}),
        _band({"name": "P1", "days": "weekdays", "start": "10:00", "end": "14:00", "fee": 4.0}),
        _band({"name": "P1", "days": "weekdays", "start": "18:00", "end": "22:00", "fee": 4.0}),
        _band({"name": "P2", "days": "weekdays", "start": "08:00", "end": "24:00", "fee": 1.0}),
    ),
    tz="Europe/Madrid",
    holidays=frozenset({date(2026, 12, 8)}),
).validated(needs_zone=True)


def _name(schedule: TariffSchedule, moment: datetime) -> str | None:
    band = schedule.band_at(moment)
    return None if band is None else band.name


def test_quarter_hour_edges_and_seasons() -> None:
    assert _name(MODULE_3, datetime(2026, 1, 14, 17, 0, tzinfo=BERLIN)) == "HT"
    assert _name(MODULE_3, datetime(2026, 1, 14, 20, 30, tzinfo=BERLIN)) == "HT"
    # 20:45 is the band's end: the quarter starting there is outside.
    assert _name(MODULE_3, datetime(2026, 1, 14, 20, 45, tzinfo=BERLIN)) is None
    assert _name(MODULE_3, datetime(2026, 1, 14, 16, 45, tzinfo=BERLIN)) is None
    assert _name(MODULE_3, datetime(2026, 1, 14, 5, 45, tzinfo=BERLIN)) == "NT"
    # Q2 and Q3 have no bands: the ordinary grid fee.
    assert _name(MODULE_3, datetime(2026, 4, 1, 18, 0, tzinfo=BERLIN)) is None
    assert _name(MODULE_3, datetime(2026, 9, 30, 3, 0, tzinfo=BERLIN)) is None
    assert _name(MODULE_3, datetime(2026, 10, 1, 3, 0, tzinfo=BERLIN)) == "NT"


def test_the_first_band_that_holds_wins_and_holidays_count_as_sundays() -> None:
    monday = datetime(2026, 12, 7, 11, 0, tzinfo=MADRID)
    assert _name(TWO_TD, monday) == "P1"
    assert _name(TWO_TD, monday.replace(hour=9)) == "P2"
    assert _name(TWO_TD, monday.replace(hour=7)) == "P3"
    assert _name(TWO_TD, monday.replace(hour=23)) == "P2"
    # Tuesday 8 December is a national holiday: P3 all day.
    assert _name(TWO_TD, datetime(2026, 12, 8, 11, 0, tzinfo=MADRID)) == "P3"
    assert _name(TWO_TD, datetime(2026, 12, 12, 19, 0, tzinfo=MADRID)) == "P3"


def test_a_wrapped_band_belongs_to_the_day_and_month_it_starts_on() -> None:
    night = TariffSchedule(
        (_band({"days": "weekdays", "from_month": 10, "to_month": 3, "start": "23:00", "end": "05:00", "fee": 1.0}),),
        tz="Europe/Vienna",
    )
    vienna = ZoneInfo("Europe/Vienna")
    # Friday night into Saturday holds; Sunday night into Monday does not.
    assert night.band_at(datetime(2027, 10, 9, 3, 0, tzinfo=vienna)) is not None
    assert night.band_at(datetime(2027, 10, 11, 3, 0, tzinfo=vienna)) is None
    # 31 March 23:00 holds the morning of 1 April too.
    assert night.band_at(datetime(2027, 4, 1, 4, 45, tzinfo=vienna)) is not None
    assert night.band_at(datetime(2027, 4, 1, 23, 0, tzinfo=vienna)) is None


@pytest.mark.parametrize(
    ("day", "quarters"),
    [(date(2026, 3, 29), 92), (date(2026, 10, 25), 100), (date(2026, 10, 26), 96)],
)
def test_dst_days_are_judged_on_the_local_clock(day: date, quarters: int) -> None:
    every = TariffSchedule((_band({"start": "02:00", "end": "03:00", "fee": 1.0}),), tz="Europe/Berlin")
    start = datetime(day.year, day.month, day.day, tzinfo=BERLIN).astimezone(timezone.utc)
    end = (datetime(day.year, day.month, day.day, tzinfo=BERLIN) + timedelta(days=1)).astimezone(timezone.utc)
    moments = [start + timedelta(minutes=15 * n) for n in range(int((end - start).total_seconds() // 900))]
    assert len(moments) == quarters
    held = sum(every.band_at(moment) is not None for moment in moments)
    # The spring day has no 02:00 hour; the autumn day has it twice.
    assert held == {92: 0, 100: 8, 96: 4}[quarters]


def test_the_stored_shape_reads_back_and_refuses_what_is_not_a_band() -> None:
    raw = TWO_TD.as_list()
    assert TariffSchedule.from_list(raw).bands == TWO_TD.bands
    assert raw[0] == {
        "name": "P3",
        "days": "weekends",
        "from_month": 1,
        "to_month": 12,
        "start": "00:00",
        "end": "24:00",
        "fee": 0.1,
    }
    for bad in (
        {**raw[0], "start": "07:10"},
        {**raw[0], "end": "00:00"},
        {**raw[0], "start": "24:00"},
        {**raw[0], "days": "fridays"},
        {**raw[0], "from_month": 13},
        {**raw[0], "fee": -1},
        {**raw[0], "fee": True},
        {**raw[0], "start": "08:00", "end": "08:00"},
        {key: value for key, value in raw[0].items() if key != "name"},
    ):
        with pytest.raises(TariffScheduleError):
            TariffSchedule.from_list([bad])
    with pytest.raises(TariffScheduleError):
        TariffSchedule.from_list([])
    with pytest.raises(TariffScheduleError):
        TariffSchedule((TWO_TD.bands[0],)).validated(needs_zone=True)


@pytest.mark.parametrize(
    ("days", "months", "hours"),
    list(itertools.product(("all", "weekdays", "mon_sat"), ((11, 3), (1, 12), (4, 4)), ((7, 19), (22, 6), (0, 24)))),
)
def test_the_high_load_window_is_the_same_hours_as_its_one_band(
    days: str, months: tuple[int, int], hours: tuple[int, int]
) -> None:
    holidays = frozenset({date(2026, 1, 6), date(2026, 4, 3), date(2026, 12, 25), date(2026, 12, 31)})
    window = HighLoadWindow(days, months[0], months[1], hours[0], hours[1], tz="Europe/Stockholm", holidays=holidays)
    schedule = TariffSchedule((band_from_window(window, 50.0),), tz="Europe/Stockholm", holidays=holidays)
    moment = datetime(2026, 1, 1, tzinfo=timezone.utc)
    while moment.year == 2026:
        assert window.contains(moment) == (schedule.band_at(moment) is not None), moment
        moment += timedelta(minutes=15)


def _fiscal(**extra: object) -> FiscalChoice:
    return FiscalChoice(
        transfer_enabled=True,
        transfer_minor_per_kwh=8.0,
        vat_enabled=True,
        vat_percent=19,
        **extra,  # type: ignore[arg-type]
    ).validated()


def test_a_band_fee_replaces_the_ordinary_grid_fee_before_vat() -> None:
    fiscal = _fiscal(fee_bands=MODULE_3)
    assert fiscal.needs_start
    ht = datetime(2026, 1, 14, 18, 0, tzinfo=BERLIN)
    assert effective_minor_per_kwh(0.10, fiscal, ht) == pytest.approx((10 + 14) * 1.19)
    assert effective_minor_per_kwh(0.10, fiscal, ht.replace(hour=12)) == pytest.approx((10 + 8) * 1.19)
    assert effective_minor_per_kwh(0.10, fiscal, ht.replace(month=6)) == pytest.approx((10 + 8) * 1.19)
    with pytest.raises(PlannerInputError):
        effective_minor_per_kwh(0.10, fiscal)


def test_bands_come_before_the_high_load_window() -> None:
    window = HighLoadWindow("all", 1, 12, 17, 21, tz="Europe/Berlin")
    fiscal = _fiscal(
        fee_bands=MODULE_3, transfer_high_enabled=True, transfer_high_minor_per_kwh=30.0, high_load_window=window
    )
    # 17:00 in January: the HT band holds before the window does.
    assert effective_minor_per_kwh(0.0, fiscal, datetime(2026, 1, 14, 17, 0, tzinfo=BERLIN)) == pytest.approx(14 * 1.19)
    # 20:45: past HT, still in the window.
    assert effective_minor_per_kwh(0.0, fiscal, datetime(2026, 1, 14, 20, 45, tzinfo=BERLIN)) == pytest.approx(30 * 1.19)
    # In June only the window holds.
    assert effective_minor_per_kwh(0.0, fiscal, datetime(2026, 6, 3, 17, 0, tzinfo=BERLIN)) == pytest.approx(30 * 1.19)


def test_a_schedule_without_the_area_zone_is_refused() -> None:
    with pytest.raises(PlannerInputError):
        _fiscal(fee_bands=TariffSchedule(MODULE_3.bands))


def test_a_fixed_sell_price_replaces_spot_and_the_sale_figure() -> None:
    spot = _fiscal(sell_adjustment_minor_per_kwh=2.0)
    assert spot.sell_minor_per_kwh(-0.05) == pytest.approx(-3.0)
    fixed = _fiscal(sell_adjustment_minor_per_kwh=2.0, sell_fixed_minor_per_kwh=7.86)
    assert fixed.sell_minor_per_kwh(-0.05) == pytest.approx(7.86)
    assert fixed.sell_minor_per_kwh(0.30) == pytest.approx(7.86)
    # The buy price is untouched by it.
    assert effective_minor_per_kwh(0.10, fixed) == effective_minor_per_kwh(0.10, spot)


def test_the_plans_sell_prices_take_the_fixed_price_and_the_buy_prices_take_the_bands() -> None:
    from custom_components.spotnav.battery.plan_shadow import price_slots

    fiscal = _fiscal(fee_bands=MODULE_3, sell_fixed_minor_per_kwh=7.86)
    start = datetime(2026, 1, 14, 16, 45, tzinfo=BERLIN)
    rows = [(start + timedelta(minutes=15 * n), start + timedelta(minutes=15 * (n + 1)), -0.02) for n in range(2)]
    slots = price_slots(rows, fiscal)
    assert [slot.sell for slot in slots] == [pytest.approx(7.86)] * 2
    assert [slot.buy for slot in slots] == [pytest.approx((-2 + 8) * 1.19), pytest.approx((-2 + 14) * 1.19)]
