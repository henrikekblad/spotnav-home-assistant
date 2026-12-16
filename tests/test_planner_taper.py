"""The end of a charge near full, counted at `TAPER_POWER_SHARE` of the power (`PlanRequest.taper_kwh`).

Pure arithmetic. Without a taper the plan is exactly the one before it; with one, the slots are counted for the energy
that takes as long at full power (`PlanRequest.full_power_kwh`), the last of them deliver the taper at the lower power,
and the latest-first choice at equal prices stays as it is.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from custom_components.spotnav.planning.planner import (
    AUTO_PERIODS,
    SLOT_HOURS,
    TAPER_POWER_SHARE,
    PlanRequest,
    PlannerInputError,
    calculate_plan,
    ending_at_need,
    plan_unpriced,
    power_kw,
)

from .planning import parse_documents

TZ = "Europe/Stockholm"
ZONE = ZoneInfo(TZ)
#: A three-phase 16 A car: about 11 kW, 2.77 kWh a quarter-hour.
CAR_KW = power_kw(16, 3)
PER_SLOT = CAR_KW * SLOT_HOURS
#: 80 % to 100 % of a 77 kWh battery from the wall, and the half of it above 90 %.
NEED = 19.1
TAPER = 9.55


def local(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 12, day, hour, minute, tzinfo=ZONE)


def night_tariff() -> tuple:
    """Dear by day, one flat price from 22:00 to 07:00: every quarter-hour of the night costs the same."""
    day10 = [0.30] * 24
    day11 = [0.30] * 24
    for hour in (22, 23):
        day10[hour] = 0.20
    for hour in range(7):
        day11[hour] = 0.20
    return parse_documents(
        [
            {"area": "SE4", "date": f"2026-12-{day}", "tz": TZ, "res": 60,
             "start": f"2026-12-{day}T00:00:00+01:00", "unit": "EUR/kWh", "prices": prices}
            for day, prices in ((10, day10), (11, day11))
        ]
    )


def request(**changes) -> PlanRequest:
    base = PlanRequest(
        area_id="SE4",
        timezone=TZ,
        currency="EUR",
        major_unit="EUR",
        minor_unit="cent",
        documents=night_tariff(),
        now=local(10, 18),
        phases=3,
        amps=16,
        requested_kwh=NEED,
        consumption_kwh_per_10km=1.5,
        max_periods=AUTO_PERIODS,
        departure=time(6, 30),
    )
    return replace(base, **changes)


def test_without_a_taper_the_plan_is_the_one_before_it() -> None:
    plain = calculate_plan(request())
    assert calculate_plan(request(taper_kwh=0.0)) == plain
    assert plain.slot_kwh == ()
    # The night as it was: seven quarter-hours ending at the departure.
    assert plain.periods == ((local(11, 4, 45), local(11, 6, 30)),)


def test_the_taper_starts_the_block_earlier_and_keeps_it_ending_at_the_departure() -> None:
    """19.1 kWh of which 9.55 above 90 %: as long as 28.65 kWh at full power, eleven quarter-hours instead of seven.
    The prices are the same all night, so the block still ends at the departure (latest first)."""
    tapered = calculate_plan(request(taper_kwh=TAPER))
    assert tapered.has_plan and not tapered.short_of_deadline
    assert tapered.slots_needed == 11
    assert tapered.periods == ((local(11, 3, 45), local(11, 6, 30)),)


def test_the_last_slots_deliver_the_taper_at_the_lower_power() -> None:
    tapered = calculate_plan(request(taper_kwh=TAPER))
    half = PER_SLOT * TAPER_POWER_SHARE
    assert len(tapered.slot_kwh) == len(tapered.slots)
    # From the end back: whole slots at half power for 9.55 kWh (6.9 of them), the slot it starts in partly so.
    whole = int(TAPER // half)
    assert tapered.slot_kwh[-whole:] == pytest.approx([half] * whole)
    assert tapered.slot_kwh[0] == pytest.approx(PER_SLOT)
    assert tapered.delivered_kwh == pytest.approx(sum(tapered.slot_kwh))
    assert tapered.delivered_kwh >= NEED
    # The cost counts each slot's own energy.
    assert tapered.estimated_cost == pytest.approx(
        sum(kwh * slot.effective_minor_per_kwh for kwh, slot in zip(tapered.slot_kwh, tapered.slots)) / 100
    )


def test_a_plan_that_stops_at_its_need_is_met_before_the_departure_at_the_taper_s_power() -> None:
    stopped = ending_at_need(calculate_plan(request(taper_kwh=TAPER)))
    assert stopped.delivered_kwh == pytest.approx(NEED)
    met = stopped.need_met_at
    assert met is not None and local(11, 6, 15) < met < local(11, 6, 30)
    # Charging now (18:00, the day's one price), stopped at the need, costs the need at that price.
    assert stopped.now_cost == pytest.approx(NEED * stopped.horizon[0].effective_minor_per_kwh / 100)


def test_a_need_all_above_the_taper_takes_twice_as_long() -> None:
    tapered = calculate_plan(request(requested_kwh=5.0, taper_kwh=5.0))
    assert tapered.slots_needed == 4  # 10 kWh at full power, 3.6 quarter-hours
    plain = calculate_plan(request(requested_kwh=5.0))
    assert plain.slots_needed == 2


def test_the_taper_is_never_more_than_the_need_and_never_negative() -> None:
    assert calculate_plan(request(requested_kwh=5.0, taper_kwh=50.0)) == calculate_plan(
        request(requested_kwh=5.0, taper_kwh=5.0)
    )
    with pytest.raises(PlannerInputError):
        calculate_plan(request(taper_kwh=-1.0))
    with pytest.raises(PlannerInputError):
        calculate_plan(request(taper_kwh=float("nan")))


def test_a_departure_too_close_is_short_by_the_time_the_taper_takes() -> None:
    """Two hours at 11 kW hold 22 kWh, more than the 19.1 needed, but not the 28.65 the taper takes as long as."""
    tapered = calculate_plan(request(now=local(11, 4, 30), taper_kwh=TAPER))
    assert tapered.short_of_deadline
    assert tapered.delivered_kwh < NEED
    assert not calculate_plan(request(now=local(11, 4, 30))).short_of_deadline


def test_unpriced_charging_counts_the_taper_too() -> None:
    unpriced = plan_unpriced(request(now=local(11, 0), taper_kwh=TAPER))
    assert unpriced.slots_needed == 11
    assert unpriced.delivered_kwh == pytest.approx(sum(unpriced.slot_kwh))
    assert unpriced.delivered_kwh >= NEED
    assert unpriced.slot_kwh[-1] == pytest.approx(PER_SLOT * TAPER_POWER_SHARE)


def test_per_hour_caps_count_the_taper_on_the_capped_slots() -> None:
    """A capped night: each slot's taper power is the lower of its own and half the planned power."""
    caps = {
        local(day, hour).astimezone(timezone.utc): 8.0 for day, hours in ((10, (22, 23)), (11, range(7))) for hour in hours
    }
    capped = calculate_plan(request(taper_kwh=TAPER, power_cap_kw_by_hour=caps))
    assert capped.has_plan and not capped.short_of_deadline
    assert capped.delivered_kwh >= NEED
    assert capped.slot_kwh[-1] == pytest.approx(PER_SLOT * TAPER_POWER_SHARE)
    assert capped.slot_kwh[0] == pytest.approx(8.0 * SLOT_HOURS)
    assert capped.periods[-1][1] == local(11, 6, 30)


@pytest.mark.parametrize("bought", [5.0, NEED - TAPER, 15.0, NEED + TAPER])
def test_the_first_part_of_a_charge_is_the_part_below_the_taper_first(bought: float) -> None:
    whole = request(taper_kwh=TAPER)
    part = whole.first_part(bought)
    # It takes as long at full power as was asked for, and never more than the whole.
    assert part.full_power_kwh == pytest.approx(bought)
    assert part.requested_kwh <= whole.requested_kwh + 1e-9
    assert part.taper_kwh == pytest.approx(max(0.0, bought - (NEED - TAPER)) * TAPER_POWER_SHARE)
    # Without a taper the part is the energy itself.
    assert request().first_part(bought).requested_kwh == bought


def test_the_whole_night_from_the_measurement() -> None:
    """The night the taper was measured on (80 % to 100 %, departure 06:30, a flat night): without it the block
    started at 04:45 and the car was not full at 06:30; with it the block starts an hour earlier, at the same price."""
    plain = calculate_plan(request())
    tapered = calculate_plan(request(taper_kwh=TAPER))
    assert tapered.periods[0][0] == plain.periods[0][0] - timedelta(hours=1)
    assert {slot.effective_minor_per_kwh for slot in tapered.slots} == {plain.slots[0].effective_minor_per_kwh}
