"""The Energy chart's planned charge (`car_planned_kw`): the chargers' installed plans' windows as the Plan tab counts
them, the mean kW over each hour ahead, `null` where no plan can be known, and the running hour whole."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest

from custom_components.spotnav.api.site_webhook import _house as webhook_house
from custom_components.spotnav.site.house_view import HOUR_KEYS, PAST_HOURS, hours_view
from custom_components.spotnav.site.plan_view import _mean_in

from .test_house_view import NOW, TZ, full_inputs

HOUR = timedelta(hours=1)
CURRENT = NOW.replace(minute=0, second=0, microsecond=0)


def planned(windows: Any, **changes: Any) -> list[float | None]:
    inputs = replace(full_inputs(), car_windows=windows, **changes)
    return [row["car_planned_kw"] for row in hours_view(inputs)]


def test_the_key_is_in_every_hour_after_the_measured_car() -> None:
    assert HOUR_KEYS.index("car_planned_kw") == HOUR_KEYS.index("car_kw") + 1
    assert all(tuple(row) == HOUR_KEYS for row in hours_view(full_inputs()))


def test_several_chargers_add_and_a_part_hour_is_the_mean() -> None:
    windows = [
        (CURRENT + 2 * HOUR, CURRENT + 4 * HOUR, 7.4),
        (CURRENT + 3 * HOUR, CURRENT + 3 * HOUR + timedelta(minutes=30), 3.7),
        (CURRENT + 3 * HOUR + timedelta(minutes=45), CURRENT + 5 * HOUR, 1.0),
    ]
    got = planned(windows)[PAST_HOURS:]
    assert got[:6] == [0.0, 0.0, 7.4, pytest.approx(7.4 + 1.85 + 0.25), 1.0, 0.0]


def test_it_agrees_with_the_plan_tabs_hour_means() -> None:
    windows = [
        (CURRENT + HOUR + timedelta(minutes=10), CURRENT + 3 * HOUR + timedelta(minutes=20), 11.0),
        (CURRENT + 2 * HOUR, CURRENT + 2 * HOUR + timedelta(minutes=15), 4.1),
    ]
    got = planned(windows)[PAST_HOURS:]
    for offset, value in enumerate(got):
        start = CURRENT + offset * HOUR
        assert value == pytest.approx(round(_mean_in(start, start + HOUR, windows), 3))


@pytest.mark.parametrize("minute", [0, 1, 20, 45, 59])
def test_the_running_hour_is_the_whole_hours_mean_whatever_the_minute(minute: int) -> None:
    """The running hour has no measured `car_kw`, so nothing is counted twice: the planned figure is the whole hour's
    mean of the windows (the Plan tab's first hour) at every minute of it."""
    now = CURRENT + timedelta(minutes=minute)
    windows = [(CURRENT + timedelta(minutes=30), CURRENT + 2 * HOUR, 6.0)]
    rows = hours_view(replace(full_inputs(now), car_windows=windows))
    running = rows[PAST_HOURS]
    assert running["car_kw"] is None
    assert running["car_planned_kw"] == pytest.approx(3.0)
    assert rows[PAST_HOURS + 1]["car_planned_kw"] == 6.0


def test_no_plan_known_is_null_and_nothing_planned_is_zero() -> None:
    assert all(value is None for value in planned(None))
    ahead = planned(())[PAST_HOURS:]
    assert ahead and all(value == 0.0 for value in ahead)


def test_the_past_hours_and_a_past_day_have_none() -> None:
    windows = [(CURRENT - 5 * HOUR, CURRENT + 2 * HOUR, 7.4)]
    got = planned(windows)
    assert all(value is None for value in got[:PAST_HOURS]) and got[PAST_HOURS] == 7.4
    from datetime import date

    assert all(value is None for value in planned(windows, day=date(2026, 11, 12)))


def test_a_bad_window_power_counts_for_nothing() -> None:
    got = planned([(CURRENT, CURRENT + 2 * HOUR, float("nan")), (CURRENT, CURRENT + HOUR, -3.0)])
    assert got[PAST_HOURS] == 0.0


def test_the_hours_across_a_clock_change_are_still_whole_hours() -> None:
    """The night the clocks go back (Stockholm, 25 Oct 2026): 02:00 comes twice; every row is one real hour."""
    now = datetime(2026, 10, 24, 22, 20, tzinfo=timezone.utc)
    windows = [(datetime(2026, 10, 25, 0, 0, tzinfo=timezone.utc), datetime(2026, 10, 25, 4, 0, tzinfo=timezone.utc), 7.4)]
    rows = hours_view(replace(full_inputs(now), car_windows=windows))
    ahead = {row["start"]: row["car_planned_kw"] for row in rows[PAST_HOURS:]}
    assert ahead["2026-10-25T00:00:00+00:00"] == 7.4 and ahead["2026-10-25T03:00:00+00:00"] == 7.4
    assert ahead["2026-10-25T04:00:00+00:00"] == 0.0
    assert TZ == "Europe/Stockholm"


async def test_the_webhook_keeps_the_key_from_an_app_that_does_not_ask(monkeypatch: pytest.MonkeyPatch) -> None:
    from custom_components.spotnav.api import site_webhook

    answer = {"hours": [{"start": "x", "car_kw": None, "car_planned_kw": 7.4}], "other": 1}

    async def fake(hass: Any, site: Any, date: Any) -> dict[str, Any]:
        return answer

    monkeypatch.setattr(site_webhook, "async_house_answer", fake)
    older = await webhook_house(None, None, {})  # type: ignore[arg-type]
    assert older["hours"] == [{"start": "x", "car_kw": None}] and older["other"] == 1
    newer = await webhook_house(None, None, {"reads": ["car_planned"]})  # type: ignore[arg-type]
    assert newer["hours"][0]["car_planned_kw"] == 7.4
    assert answer["hours"][0]["car_planned_kw"] == 7.4
