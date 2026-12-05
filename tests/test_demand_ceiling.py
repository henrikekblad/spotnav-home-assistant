"""The site's soft ceiling under its demand charge, in shadow (`site/demand_ceiling.py`): S_h and λ_h over the next
48 hours from the month's peaks and the house's own forecast, what the plans would cost against it, and the site
glue that refreshes it as its inputs move and logs the cost once a day.

Göteborg Energi's tidsindelad tariff (weekdays 07-20, November to March, mean of the 3 highest days at 135 kr/kW)
on Stockholm's clock; 2026-11-16 is a Monday.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from custom_components.spotnav.planning.auto_settings import DemandComponent
from custom_components.spotnav.planning.demand_charge import HourMean
from custom_components.spotnav.planning.demand_cost import HourCeiling
from custom_components.spotnav.planning.planner import HighLoadWindow
from custom_components.spotnav.site.demand_ceiling import (
    ceiling_state,
    HORIZON_H,
    horizon,
    p25_house,
    plan_cost,
    SiteDemandCeiling,
    with_cars,
)
from custom_components.spotnav.battery.demand_plan import peak_so_far

TZ = "Europe/Stockholm"
STOCKHOLM = ZoneInfo(TZ)
UTC = timezone.utc
GBG_WINDOW = HighLoadWindow(days="weekdays", from_month=11, to_month=3, from_hour=7, to_hour=20)
GBG_TID = DemandComponent(top_n=3, window=GBG_WINDOW, price_winter=135.0, price_summer=0.0)


def local(month: int, day: int, hour: int) -> datetime:
    return datetime(2026, month, day, hour, tzinfo=STOCKHOLM).astimezone(UTC)


def measured(day: int, hour: int, kw: float) -> HourMean:
    return HourMean(start=local(11, day, hour), kw=kw, floor_kw=kw, house_kw=kw)


def replace_hour(hour: HourMean, **changes: Any) -> HourMean:
    from dataclasses import replace

    return replace(hour, **changes)


NOW = local(11, 16, 6) + timedelta(minutes=30)
#: Three working days with peaks measured this month: 5, 4 and 3 kW.
MONTH = [measured(2, 18, 5.0), measured(3, 18, 4.0), measured(4, 18, 3.0), measured(5, 22, 9.0)]


def test_the_horizon_is_48_hours_within_the_running_month() -> None:
    assert len(horizon(NOW, TZ)) == HORIZON_H
    late = local(11, 30, 12)
    hours = horizon(late, TZ)
    assert hours[0] == late and hours[-1] == local(11, 30, 23)


def test_the_ceiling_is_the_third_highest_day_in_the_windows_hours_and_nothing_elsewhere() -> None:
    house = {local(11, 16, hour): 2.0 for hour in range(6, 24)}
    state = ceiling_state([GBG_TID], MONTH, [], house, NOW, TZ)
    (part,) = state.parts
    # λ = 135 / 3; T = the third highest of 5, 4, 3 and today's predicted 2 kW: 3 kW. The 9 kW night is not counted.
    assert part.marginal == pytest.approx(45.0)
    assert part.threshold_kw == pytest.approx(3.0)
    assert state.hours[local(11, 16, 9)] == HourCeiling(kw=pytest.approx(3.0), price=pytest.approx(45.0))
    assert local(11, 16, 6) not in state.hours and local(11, 16, 21) not in state.hours
    shown = state.as_dict()
    assert shown["band"] == "learning" and shown["house_quantile"] == 0.25
    assert shown["parts"][0]["measured"]["2026-11-02"] == 5.0
    # With the house's history the days beyond the forecast are its usual working-day peak, 4 kW: T rises to it.
    assert ceiling_state([GBG_TID], MONTH, MONTH, house, NOW, TZ).parts[0].threshold_kw == pytest.approx(4.0)
    assert [start for start, _kw, _price in shown["hours"]][0] == local(11, 16, 7).isoformat()


def test_a_summer_month_prices_nothing() -> None:
    july = local(7, 6, 10)
    state = ceiling_state([GBG_TID], [], [], {}, july, TZ)
    assert state.hours == {} and state.parts[0].marginal == 0


def test_the_plans_cost_is_the_days_worst_hour_over_its_ceiling() -> None:
    ceilings = {local(11, 16, 9): HourCeiling(3.0, 45.0), local(11, 16, 10): HourCeiling(3.0, 45.0)}
    planned = {local(11, 16, 9): 3.5, local(11, 16, 10): 4.0}
    (day,) = plan_cost(ceilings, planned.get, TZ)
    assert (day.at, day.peak_kw, day.cost) == (local(11, 16, 10), 4.0, pytest.approx(45.0))
    # Under the ceiling: the day's highest hour, at no cost.
    (calm,) = plan_cost(ceilings, {local(11, 16, 9): 2.0, local(11, 16, 10): 2.5}.get, TZ)
    assert (calm.at, calm.cost) == (local(11, 16, 10), 0.0)
    assert plan_cost(ceilings, lambda _start: None, TZ) == []


def test_the_cars_plans_are_in_the_predicted_peaks() -> None:
    # A car charging 11 kW from 18:30 to 20:00 today: the 18-19 hour gets half of it, 19-20 all of it.
    house = {local(11, 16, hour): 2.0 for hour in range(6, 24)}
    windows = [(local(11, 16, 18) + timedelta(minutes=30), local(11, 16, 20), 11.0)]
    loaded = with_cars(house, windows)
    assert loaded[local(11, 16, 18)] == pytest.approx(7.5) and loaded[local(11, 16, 19)] == pytest.approx(13.0)
    assert loaded[local(11, 16, 20)] == 2.0 and with_cars(house, []) == house
    # Today's predicted peak is the car's 13 kW, among the three highest days: T rises from 3 kW to 4 kW (the third
    # of 13, 5 and 4).
    state = ceiling_state([GBG_TID], MONTH, [], loaded, NOW, TZ)
    assert state.parts[0].predicted[local(11, 16, 12).astimezone(STOCKHOLM).date()] == pytest.approx(13.0)
    assert state.parts[0].threshold_kw == pytest.approx(4.0)
    # Each hour knows the day its peak counts toward.
    assert state.hours[local(11, 16, 9)].day == local(11, 16, 9).astimezone(STOCKHOLM).date()


def test_the_running_days_peak_so_far() -> None:
    month = [*MONTH, measured(16, 7, 3.5), measured(16, 8, 4.5)]
    state = ceiling_state([GBG_TID], month, [], {}, local(11, 16, 9), TZ)
    assert peak_so_far(state.parts, local(11, 16, 9), TZ) == pytest.approx(4.5)
    # A day that has only exported so far starts from 0.
    exported = ceiling_state([GBG_TID], [*MONTH, measured(16, 7, -2.0)], [], {}, local(11, 16, 9), TZ)
    assert peak_so_far(exported.parts, local(11, 16, 9), TZ) == 0.0
    # Outside the window's hours (a Sunday) no day counts: none.
    assert peak_so_far(state.parts, local(11, 15, 12), TZ) is None


def test_the_house_is_taken_down_to_its_low_quantile_only_with_a_band() -> None:
    by_hour = {local(11, 16, 9): 2.0}
    assert p25_house(by_hour, None) == by_hour
    assert p25_house(by_hour, lambda value, _start: value - 0.5) == {local(11, 16, 9): 1.5}


# ------------------------------------------------------------------ the site glue


class _Forecast:
    def __init__(self) -> None:
        self.forecast = SimpleNamespace(made_at=NOW)
        self.log = SimpleNamespace(hours=lambda _kind: {}, tz=TZ)
        self.holidays = None

    def plan_kw_by_hour(self, _now: datetime, *, heat: bool = True) -> dict[datetime, float]:
        return {local(11, 16, hour): 2.0 if not heat else 5.0 for hour in range(6, 24)}


def _site(components: tuple[DemandComponent, ...]) -> Any:
    tracker = SimpleNamespace(tz=TZ, hours=list(MONTH), previous=[], month_hours=lambda _now: list(MONTH))
    logged: list[dict[str, Any]] = []
    site = SimpleNamespace(
        hass=None,
        entry_id="site",
        demand=SimpleNamespace(tracker=tracker),
        house_forecast=_Forecast(),
        battery_shadow=SimpleNamespace(plan=None),
        _log_target=lambda charger, action, **fields: logged.append({"action": action, **fields}),
        logged=logged,
        components=components,
    )
    return site


@pytest.fixture
def patched(monkeypatch):
    def use(site: Any) -> SiteDemandCeiling:
        monkeypatch.setattr(
            "custom_components.spotnav.pricing.price_source.site_demand_components",
            lambda _hass, _entry_id: site.components,
        )
        monkeypatch.setattr("custom_components.spotnav.battery.plan_runtime.site_car_windows", lambda _hass, _site: [])
        return SiteDemandCeiling(site)

    return use


def test_the_site_refreshes_as_its_inputs_move_and_logs_the_cost_once_a_day(patched) -> None:
    site = _site((GBG_TID,))
    ceiling = patched(site)
    state = ceiling.refresh(NOW)
    assert state is not None and ceiling.reason is None
    # The plans count on 5 kW in the window's hours, a kW over the 4 kW ceiling (the usual working day's peak): 45 kr.
    (logged,) = site.logged
    assert logged["action"] == "demand_ceiling"
    monday = logged["days"][0]
    assert (monday["date"], monday["ceiling_kw"], monday["peak_kw"], monday["cost"]) == ("2026-11-16", 4.0, 5.0, 45.0)
    # The same inputs: the same state, nothing logged again.
    assert ceiling.refresh(NOW + timedelta(minutes=5)) is state
    site.demand.tracker.hours.append(measured(16, 6, 1.0))
    assert ceiling.refresh(NOW + timedelta(minutes=6)) is not state
    assert len(site.logged) == 1
    shown = ceiling.as_dict()
    assert shown["state"] == "shadow" and shown["plan_cost"][0]["cost"] == 45.0 and shown["hours"]


def test_a_site_without_parts_has_none_and_says_why(patched) -> None:
    ceiling = patched(_site(()))
    assert ceiling.refresh(NOW) is None
    assert ceiling.as_dict() == {"state": "shadow", "reason": "no_parts", "shadow_reason": "no_ceiling", "priced_since": None, "plan_cost": []}


async def test_a_measuring_site_shows_it_in_its_diagnostics_and_the_house_answer(hass, freezer, offline_relay) -> None:
    from custom_components.spotnav.api.house import house_answer
    from custom_components.spotnav.diagnostics import entry_diagnostics

    from .test_demand_site import pilot_site, run

    site = await pilot_site(hass, freezer, import_target_kw=6.0)
    await run(hass, freezer, 60, 4000.0)
    shown = entry_diagnostics(hass, site)["demand_ceiling"]
    # The pilot's day part (the highest hour, 23 kr/kW in September) and night part (8 kr/kW): every hour priced.
    assert shown["state"] == "shadow" and shown["reason"] is None
    assert len(shown["hours"]) == 48 and {price for _start, _kw, price in shown["hours"]} == {23.0, 8.0}
    assert house_answer(hass, site)["demand_ceiling"]["hours"] == shown["hours"]


# ------------------------------------------------------------------ the cars' days and the car's ceiling


def test_the_cars_predicted_charges_beyond_the_forecast_are_in_the_state(patched, monkeypatch) -> None:
    from custom_components.spotnav.planning.car_days import Charge

    # A car charging 18:00-20:00 on two Monday evenings before: 20 kWh, as much as two hours at 11 kW take.
    history = [
        Charge(local(11, day, 18), local(11, day, 20), 20.0, 11.0) for day in (2, 9)
    ]
    monkeypatch.setattr("custom_components.spotnav.site.demand_ceiling.past_charges", lambda _site, _now: history)
    site = _site((GBG_TID,))
    state = patched(site).refresh(NOW)
    assert state is not None
    # Tonight's charge is the installed plans' business once planned; the next two Mondays (23 and 30 November) lie
    # beyond the 48-hour forecast: 10 kW in 18-20 on top of the house's median working-day 18:00 (4 kW).
    plugged = [charge["plugged_at"] for charge in state.as_dict()["car_charges"]]
    assert plugged == [local(11, 16, 18).isoformat(), local(11, 23, 18).isoformat(), local(11, 30, 18).isoformat()]
    predicted = state.parts[0].predicted
    assert predicted[local(11, 23, 12).astimezone(STOCKHOLM).date()] == pytest.approx(10.0 + 4.0)
    # T rises to the third highest of 14, 14, 5, 4 …: 5 kW.
    assert state.parts[0].threshold_kw == pytest.approx(5.0)


def test_the_cars_ceiling_leaves_its_own_plan_out_and_counts_the_others(patched, monkeypatch) -> None:
    own = (local(11, 16, 9), local(11, 16, 10), 11.0)
    other = (local(11, 16, 10), local(11, 16, 11), 4.0)

    def windows(_hass, _site, exclude=None):
        return [other] if exclude == "car" else [own, other]

    # The month's single highest day counts.
    single = DemandComponent(top_n=1, window=GBG_WINDOW, price_winter=135.0, price_summer=0.0)
    site = _site((single,))
    ceiling = patched(site)
    monkeypatch.setattr("custom_components.spotnav.battery.plan_runtime.site_car_windows", windows)
    with_own = ceiling.refresh(NOW)
    inputs = ceiling.car_inputs("car", NOW)
    assert inputs is not None and inputs.tz == TZ
    # The site's state counts the car's own 11 kW at 09:00 (13 kW today, the month's highest); the car's ceiling
    # does not: the other car's 4 kW at 10:00 on the house's 2 kW (6 kW) is.
    assert with_own.parts[0].threshold_kw == pytest.approx(13.0)
    assert inputs.ceilings[local(11, 16, 9)].kw == pytest.approx(6.0)
    assert inputs.others_kw[local(11, 16, 10)] == pytest.approx(4.0) and inputs.others_kw[local(11, 16, 9)] == 0.0
    # The house as the car's plan counts on it (the forecast with the heat relay's change).
    assert inputs.house_kw[local(11, 16, 9)] == 5.0
    # No priced part: none.
    assert patched(_site(())).car_inputs("car", NOW) is None


def test_the_cars_ceiling_is_made_again_only_when_the_site_or_the_other_cars_move(patched, monkeypatch) -> None:
    own = (local(11, 16, 9), local(11, 16, 10), 11.0)
    others = [(local(11, 16, 10), local(11, 16, 11), 4.0)]

    def windows(_hass, _site, exclude=None):
        return list(others) if exclude == "car" else [own, *others]

    site = _site((DemandComponent(top_n=1, window=GBG_WINDOW, price_winter=135.0, price_summer=0.0),))
    ceiling = patched(site)
    monkeypatch.setattr("custom_components.spotnav.battery.plan_runtime.site_car_windows", windows)
    made: list[Any] = []
    real = SiteDemandCeiling._make

    def counted(self, *args):
        made.append(args)
        return real(self, *args)

    monkeypatch.setattr(SiteDemandCeiling, "_make", counted)
    first = ceiling.car_inputs("car", NOW)
    # The site's ceiling and the car's without its own plan.
    assert len(made) == 2
    # Every plan of the car asks again: nothing is made again on the event loop.
    assert ceiling.car_inputs("car", NOW + timedelta(minutes=5)) == first
    assert len(made) == 2
    # The other car's plan moves: the site's ceiling and the car's are made again.
    others[0] = (local(11, 16, 12), local(11, 16, 13), 4.0)
    moved = ceiling.car_inputs("car", NOW + timedelta(minutes=6))
    assert len(made) == 4 and moved != first


def test_past_charges_run_from_the_plug_in_to_the_departure(monkeypatch) -> None:
    from datetime import time

    from custom_components.spotnav.site.demand_ceiling import past_charges, session_max_kw

    piece = SimpleNamespace(start=local(11, 9, 1), end=local(11, 9, 1) + timedelta(minutes=15), kwh=2.5)
    session = SimpleNamespace(
        start=local(11, 9, 1),
        end=local(11, 9, 3),
        plugged_in_at=local(11, 8, 22),
        energy_kwh=20.0,
        intervals=(piece,),
    )
    old = SimpleNamespace(start=local(9, 1, 1), end=local(9, 1, 3), plugged_in_at=None, energy_kwh=20.0, intervals=())
    store = SimpleNamespace(closed_raw=lambda charger: (old, session) if charger == "car" else ())
    monkeypatch.setattr(
        "custom_components.spotnav.runtime.domain_data", lambda _hass: SimpleNamespace(session_store=store)
    )
    monkeypatch.setattr(
        "custom_components.spotnav.runtime.preview_for",
        lambda _hass, _id: SimpleNamespace(daily_departure=lambda: time(7)),
    )
    site = SimpleNamespace(
        hass=None, config={"charger_entry_ids": ["car"]}, demand=SimpleNamespace(tracker=SimpleNamespace(tz=TZ))
    )
    (charge,) = past_charges(site, NOW)
    assert (charge.plugged_at, charge.leaves_at) == (local(11, 8, 22), local(11, 9, 7))
    assert charge.max_kw == pytest.approx(10.0) and charge.energy_kwh == 20.0
    # Without intervals: the mean over the charge.
    assert session_max_kw(old) == pytest.approx(10.0)


# ------------------------------------------------------------------ don't add acts


def _days(count: int, kw: float = 1.0) -> list[HourMean]:
    """One measured hour (18:00) on each of `count` days up to 15 November."""
    last = local(11, 15, 18)
    return [HourMean(start=last - timedelta(days=offset), kw=kw, floor_kw=kw, house_kw=kw) for offset in range(count)]


def _priced_long_ago(ceiling: SiteDemandCeiling) -> SiteDemandCeiling:
    """The site's parts priced as they are since October."""
    from custom_components.spotnav.site.demand_ceiling import priced_keys
    from custom_components.spotnav.pricing.price_source import site_demand_components

    ceiling.priced_parts = priced_keys(site_demand_components(None, "site"))
    ceiling.priced_since = local(10, 1, 0)
    return ceiling


def test_dont_add_acts_after_two_weeks_of_the_sites_own_hours(patched) -> None:
    from custom_components.spotnav.site.demand_ceiling import ACT_AFTER_DAYS, SHADOW_LEARNING

    site = _site((GBG_TID,))
    site.demand.tracker.hours = [*MONTH, *_days(ACT_AFTER_DAYS - 5)]
    ceiling = _priced_long_ago(patched(site))
    ceiling.refresh(NOW)
    assert not ceiling.acting and ceiling.acting_reason == SHADOW_LEARNING
    assert ceiling.soft_level_kw(local(11, 16, 9)) is None
    # Hours read from Home Assistant's statistics do not count.
    imported = [replace_hour(hour, imported=True) for hour in _days(ACT_AFTER_DAYS + 5)]
    site.demand.tracker.previous = imported
    ceiling.refresh(NOW + timedelta(hours=1))
    assert not ceiling.acting
    site.demand.tracker.hours = [*MONTH, *_days(ACT_AFTER_DAYS)]
    ceiling.refresh(NOW + timedelta(hours=2))
    assert ceiling.acting and ceiling.acting_reason is None
    assert ceiling.as_dict()["state"] == "acting"


def test_the_soft_level_is_the_ceiling_or_the_houses_own_forecast_lifted_to_the_days_peak(patched) -> None:
    site = _site((GBG_TID,))
    site.demand.tracker.hours = [*MONTH, *_days(14, kw=4.0)]
    ceiling = _priced_long_ago(patched(site))
    ceiling.refresh(NOW)
    # S_h is the usual working day's 4 kW (the history's median peak); the house's own forecast (with the heat
    # relay's change) is 5 kW in the window's hours: S'_h = 5 kW.
    assert ceiling.state.hours[local(11, 16, 9)].kw == pytest.approx(4.0)
    assert ceiling.soft_level_kw(local(11, 16, 9) + timedelta(minutes=10)) == pytest.approx(5.0)
    # An hour no priced part counts (06:00, before the window): nothing.
    assert ceiling.soft_level_kw(NOW) is None
    # A day that has already reached 6.5 kW may go on up to it.
    site.demand.tracker.month_hours = lambda _now: [*MONTH, measured(16, 7, 6.5)]
    site.demand.tracker.hours.append(measured(16, 7, 6.5))
    ceiling.refresh(local(11, 16, 9))
    assert ceiling.soft_level_kw(local(11, 16, 9) + timedelta(minutes=10)) == pytest.approx(6.5)


def test_the_first_days_of_a_month_keep_most_of_last_months_house_peak() -> None:
    # Last month's third highest working-day peak 5 kW: on 2 December T is at least 4 kW (0.8 of it), though the
    # forecast alone predicts 2 kW.
    november = [measured(day, 18, kw) for day, kw in ((2, 6.0), (3, 5.5), (4, 5.0), (5, 3.0))]
    early = datetime(2026, 12, 2, 6, tzinfo=STOCKHOLM).astimezone(UTC)
    house = {early + timedelta(hours=offset): 2.0 for offset in range(18)}
    state = ceiling_state([GBG_TID], [], november, house, early, TZ)
    assert state.parts[0].threshold_kw == pytest.approx(4.0)
    # From the fourth day on, the predictions alone.
    later = datetime(2026, 12, 7, 6, tzinfo=STOCKHOLM).astimezone(UTC)
    assert ceiling_state([GBG_TID], [], [], house, later, TZ).parts[0].threshold_kw < 4.0


def test_the_cars_room_has_a_house_figure_for_every_hour_beyond_the_forecast(patched, monkeypatch) -> None:
    from custom_components.spotnav.site.demand_ceiling import house_for_every_hour

    site = _site((GBG_TID,))
    ceiling = patched(site)
    inputs = ceiling.car_inputs("car", NOW)
    assert inputs is not None
    # The forecast ends with Monday; Tuesday's 18:00 is the house's usual working-day 18:00 (5, 4 and 3 kW: 4 kW).
    tuesday = local(11, 17, 18)
    assert tuesday in inputs.ceilings and inputs.house_kw[tuesday] == pytest.approx(4.0)
    # An hour no history knows is left out; the forecast's own hours are kept.
    assert local(11, 17, 9) not in inputs.house_kw
    assert inputs.house_kw[local(11, 16, 9)] == 5.0
    assert house_for_every_hour({}, [tuesday], [], NOW, TZ) == {}


# ------------------------------------------------------------------ priced since, and parts with one peak a month


def test_dont_add_acts_only_two_weeks_after_a_part_is_priced_or_added(patched) -> None:
    from custom_components.spotnav.site.demand_ceiling import SHADOW_NEW_PRICE

    site = _site((GBG_TID,))
    site.demand.tracker.hours = [*MONTH, *_days(14)]
    ceiling = patched(site)
    # Nothing kept (a new price, or a site priced before the date was kept): from the first time it is seen.
    ceiling.refresh(NOW)
    assert ceiling.priced_since == NOW and not ceiling.acting and ceiling.acting_reason == SHADOW_NEW_PRICE
    later = NOW + timedelta(days=14)
    ceiling.refresh(later)
    assert ceiling.acting
    # A new price on the same part keeps the date; an added part starts it again.
    site.components = (replace_part(GBG_TID, price_winter=150.0),)
    ceiling.refresh(later + timedelta(hours=1))
    assert ceiling.priced_since == NOW and ceiling.acting
    night = DemandComponent(top_n=3, price_winter=20.0, price_summer=0.0)
    site.components = (GBG_TID, night)
    ceiling.refresh(later + timedelta(hours=2))
    assert ceiling.priced_since == later + timedelta(hours=2) and not ceiling.acting
    # A part removed keeps the date; so does a moment with no priced part (a price entry not set up for a moment):
    # only a part new to the kept ones starts it again.
    site.components = (GBG_TID,)
    ceiling.refresh(later + timedelta(hours=3))
    assert ceiling.priced_since == later + timedelta(hours=2)
    site.components = ()
    ceiling.refresh(later + timedelta(hours=4))
    assert ceiling.priced_since == later + timedelta(hours=2)
    site.components = (GBG_TID,)
    ceiling.refresh(later + timedelta(hours=5))
    assert ceiling.priced_since == later + timedelta(hours=2)


async def test_priced_since_survives_a_restart(hass, hass_storage) -> None:
    site = _site((GBG_TID,))
    site.hass, site.entry_id = hass, "site"
    hass_storage["spotnav.demand_priced.site"] = {
        "version": 1, "key": "spotnav.demand_priced.site",
        "data": {"since": local(10, 1, 0).isoformat(), "parts": ["x"]},
    }
    ceiling = SiteDemandCeiling(site)
    await ceiling.async_load()
    assert ceiling.priced_since == local(10, 1, 0) and ceiling.priced_parts == ("x",)
    # A date without its zone (never written so) reads as none, not as one that fails every refresh.
    hass_storage["spotnav.demand_priced.site"]["data"] = {"since": "2026-10-01T00:00:00", "parts": ["x"]}
    naive = SiteDemandCeiling(site)
    await naive.async_load()
    assert naive.priced_since is None
    hass_storage["spotnav.demand_priced.site"]["data"] = "garbage"
    fresh = SiteDemandCeiling(site)
    await fresh.async_load()
    assert fresh.priced_since is None
    await SiteDemandCeiling.async_remove_stored(hass, "site")


def test_a_part_with_one_peak_a_month_never_acts(patched) -> None:
    from custom_components.spotnav.site.demand_ceiling import SHADOW_TOP_ONE

    single = DemandComponent(top_n=1, window=GBG_WINDOW, price_winter=135.0, price_summer=0.0)
    site = _site((single,))
    site.demand.tracker.hours = [*MONTH, *_days(14)]
    ceiling = _priced_long_ago(patched(site))
    ceiling.refresh(NOW)
    assert not ceiling.acting and ceiling.acting_reason == SHADOW_TOP_ONE
    assert ceiling.soft_level_kw(local(11, 16, 9)) is None
    # Its ceiling is still made: the plans and reviews run in shadow.
    assert ceiling.state is not None and ceiling.state.hours


def replace_part(part: DemandComponent, **changes: Any) -> DemandComponent:
    from dataclasses import replace

    return replace(part, **changes)


def test_a_failing_soft_level_or_refresh_is_told_once_at_warning(patched, monkeypatch, caplog) -> None:
    """A bug in the acting path turns the demand charge off (the safe side), but never silently: one WARNING with
    the traceback per kind of failure, then DEBUG."""
    import custom_components.spotnav.battery.demand_plan as demand_plan

    site = _site((GBG_TID,))
    site.demand.tracker.hours = [*MONTH, *_days(14, kw=4.0)]
    ceiling = _priced_long_ago(patched(site))
    ceiling.refresh(NOW)
    assert ceiling.acting

    def broken(*_args: Any, **_kw: Any) -> Any:
        raise RuntimeError("a bug")

    monkeypatch.setattr(demand_plan, "peak_so_far", broken)
    for _ in range(3):
        assert ceiling.soft_level_kw(local(11, 16, 9) + timedelta(minutes=10)) is None
    monkeypatch.setattr(type(ceiling), "_refresh", broken)
    for _ in range(3):
        assert ceiling.refresh(NOW + timedelta(hours=1)) is None
    told = [r for r in caplog.records if r.levelname == "WARNING"]
    assert len(told) == 2 and all(r.exc_info is not None for r in told)
    assert not ceiling.acting
