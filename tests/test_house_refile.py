"""The house's whole load checked against the statistics: hours that counted a car as the house are filed again.

The field case (#27): a zappi SpotNav could not read yet left every charging night in the house history as ~12 kW of
house load, so the battery plan saw no room at night for weeks. The zappi's own energy register kept its statistics.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.planning.demand_charge import HourMean
from custom_components.spotnav.runtime import site_controller_for
from custom_components.spotnav.site import house_forecast as house_forecast_module
from custom_components.spotnav.site.house_history import HourFlows, HouseHistory, PRODUCTION_WAIT_H

from .test_demand_site import pilot_site
from .test_house_forecast import seed, weather

NOW = datetime(2026, 12, 11, 9, 30, tzinfo=UTC)
#: Six hours of a charging night (UTC 23:00 to 05:00), a week back.
NIGHT = [datetime(2026, 12, 3, 23, 0, tzinfo=UTC) + timedelta(hours=index) for index in range(6)]


def _series(starts: list[datetime], kwh: float) -> dict[datetime, float]:
    return dict.fromkeys(starts, kwh)


def _flows(starts: list[datetime], grid_in: float) -> HourFlows:
    """A battery site at night: the grid's import, no export, no sun, the battery idle."""
    return HourFlows(
        grid_in=_series(starts, grid_in),
        grid_out=_series(starts, 0.0),
        solar=_series(starts, 0.0),
        battery_in=_series(starts, 0.0),
        battery_out=_series(starts, 0.0),
    )


def _polluted() -> HouseHistory:
    """The car's 11 kWh an hour filed as the house's, beside a measured import less the chargers that has it too."""
    history = HouseHistory()
    for start in NIGHT:
        history.gross[start] = (12.5, True)
        history.rows[start] = (12.5, -2.0)
    return history


def test_an_hour_that_counted_the_car_as_the_house_is_filed_again_without_it() -> None:
    history = _polluted()

    refiled = history.refile_gross(_flows(NIGHT, 12.5), _series(NIGHT, 11.0), history.check_hours(NOW, None), _series(NIGHT, 0.0))

    assert refiled == len(NIGHT)
    assert all(history.gross[start] == (pytest.approx(1.5), True) for start in NIGHT)
    assert history.refiled == set(NIGHT) and set(NIGHT) <= set(history.filled)
    # The import less the chargers had the car too: dropped, and not taken from the tracker again.
    assert not set(NIGHT) & set(history.rows)
    history.merge([HourMean(start=start, kw=12.5, house_kw=12.5, outdoor_c=-2.0) for start in NIGHT], NOW)
    assert not set(NIGHT) & set(history.rows)
    # The outdoor temperature the measured hour had stays with the hour.
    hours = {hour.start: hour for hour in history.gross_hours()}
    assert hours[NIGHT[0]].house_kw == pytest.approx(1.5) and hours[NIGHT[0]].outdoor_c == -2.0
    assert history.diagnostics()["gross_refiled"] == len(NIGHT)
    # Kept across a restart, and checked no more.
    again = HouseHistory()
    again.restore(history.as_dict())
    assert again.gross == history.gross and again.refiled == history.refiled
    assert not set(NIGHT) & set(again.check_hours(NOW, None))


def test_an_hour_that_took_the_car_out_is_left_as_it_was() -> None:
    history = HouseHistory()
    for start in NIGHT:
        history.gross[start] = (1.6, True)

    assert history.refile_gross(_flows(NIGHT, 12.5), _series(NIGHT, 11.0), NIGHT, _series(NIGHT, 0.0)) == 0
    assert all(history.gross[start] == (1.6, True) for start in NIGHT) and not history.refiled


def test_only_the_cars_own_meter_lowers_an_hour_and_never_raises_one() -> None:
    history = _polluted()
    hours = list(NIGHT)
    car = {
        NIGHT[0]: 0.5,  # too little to judge by
        NIGHT[1]: 30.0,  # a session register booking a whole charge late: the statistics' figure falls below 0
        # NIGHT[2]: no figure for the car at all
        NIGHT[3]: 11.0,
        NIGHT[4]: 11.0,
        NIGHT[5]: 11.0,
    }
    flows = _flows(NIGHT, 12.5)
    flows.grid_in.pop(NIGHT[3])  # a meter lacks the hour
    # NIGHT[4]: the car's own meter says it took 11 kWh, and the filed figure still holds it: the one filed again.
    flows.grid_in[NIGHT[5]] = 20.0  # the statistics see more house than was filed: never raised

    # NIGHT[4] alone qualifies, with no neighbour that does: a single hour is left (a register booking late).
    assert history.refile_gross(flows, car, hours, _series(NIGHT, 0.0)) == 0
    car[NIGHT[5]] = 11.0
    flows.grid_in[NIGHT[5]] = 12.5
    assert history.refile_gross(flows, car, hours, _series(NIGHT, 0.0)) == 2
    assert history.refiled == {NIGHT[4], NIGHT[5]}
    assert all(history.gross[start] == (12.5, True) for start in NIGHT[:4])


def test_check_hours_are_measured_hours_past_the_production_wait() -> None:
    history = _polluted()
    fresh = NOW.replace(minute=0) - timedelta(hours=PRODUCTION_WAIT_H - 1)
    history.gross[fresh] = (12.5, True)
    filled = NIGHT[0] - timedelta(hours=3)
    history.gross[filled] = (2.0, True)
    history.filled[filled] = None

    assert history.check_hours(NOW, None) == NIGHT
    assert history.check_hours(NOW, NIGHT[2]) == NIGHT[3:]


async def test_a_battery_site_files_its_charging_nights_again_once(
    hass: HomeAssistant, freezer, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The refresh checks the eight weeks once, then only the hours that pass the production wait; the dashboard's
    meters are read only for the hours the car charged in."""
    weather(hass, 4.0)
    hass.states.async_set("sensor.battery_power", "0", {"unit_of_measurement": "W"})
    entry = await pilot_site(hass, freezer, battery_aggregate_power_entity="sensor.battery_power")
    controller = site_controller_for(hass, entry.entry_id)
    house = controller.house_forecast
    seed(controller, kw=0.2)
    now = controller.demand.now()
    current = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    night = [current - timedelta(days=5, hours=index) for index in range(6)]
    quiet = current - timedelta(days=4)
    for start in night:
        house.history.gross[start] = (12.5, True)
    house.history.gross[quiet] = (0.9, True)
    prefs = {
        "energy_sources": [
            {"type": "grid", "stat_energy_from": "sensor.grid_in", "stat_energy_to": "sensor.grid_out"},
            {"type": "solar", "stat_energy_from": "sensor.pv"},
            {"type": "battery", "stat_energy_from": "sensor.bat_out", "stat_energy_to": "sensor.bat_in"},
        ]
    }

    async def energy_prefs(hass: Any) -> dict[str, Any]:
        return prefs

    async def ids(hass: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return ("sensor.pv",), ("sensor.grid_out",)

    reads: list[tuple[datetime, datetime]] = []

    async def statistics(hass: Any, wanted: Any, start: datetime, end: datetime, period: str) -> dict[str, Any]:
        reads.append((start, end))
        out: dict[str, Any] = {}
        for statistic_id in wanted:
            moment, rows = start, []
            while moment < end:
                change = (12.5 if moment in night else 0.9) if statistic_id == "sensor.grid_in" else 0.0
                rows.append({"start": moment.timestamp(), "change": change})
                moment += timedelta(hours=1)
            out[statistic_id] = rows
        return out

    asked: list[list[datetime]] = []

    async def car(starts: Any) -> dict[datetime, float]:
        asked.append(list(starts))
        return {start: (11.0 if start in night else 0.0) for start in starts}

    monkeypatch.setattr(house_forecast_module, "async_energy_prefs", energy_prefs)
    monkeypatch.setattr(house_forecast_module, "async_energy_ids", ids)
    monkeypatch.setattr(house_forecast_module, "async_statistics", statistics)
    house.car_kwh_by_hour = car
    await house.async_refresh()

    assert house.last_refiled == len(night)
    assert all(house.history.gross[start] == (pytest.approx(1.5), True) for start in night)
    assert house.history.gross[quiet] == (0.9, True)
    checked = [starts for starts in asked if quiet in starts]
    assert checked and set(night) <= set(checked[0])
    # The meters were read for the charging night only (and by the fill for its own gaps).
    assert (min(night), max(night) + timedelta(hours=1)) in reads
    # The next hour: nothing of the eight weeks is checked again.
    asked.clear()
    freezer.tick(timedelta(hours=1))
    await house.async_refresh()
    assert house.last_refiled == 0
    assert all(quiet not in starts and not set(night) & set(starts) for starts in asked)


def test_a_register_that_books_late_lowers_no_hour_the_tracker_measured() -> None:
    """A register that books late: 4 kWh in an hour the car took 1 kWh, which the tracker saw and took out; the hour
    after a charge with 4 kWh the car took in the last one; an hour the tracker does not hold. All left as filed."""
    history = HouseHistory()
    for start in NIGHT[:3]:
        history.gross[start] = (5.0, True)
    flows = _flows(NIGHT[:3], 6.0)

    assert history.refile_gross(flows, _series(NIGHT[:3], 4.0), NIGHT[:3], {NIGHT[0]: 1.0, NIGHT[1]: 0.0}) == 0
    assert all(history.gross[start] == (5.0, True) for start in NIGHT[:3]) and not history.refiled
