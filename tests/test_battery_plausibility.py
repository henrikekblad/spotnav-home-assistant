"""A battery level or power no battery can have is not fed to the plan (`battery/plausibility.py`): EcoFlow
PowerOcean's system SoC read 0 % for a while as its packs read 99 % (MaxGrmm/EF-PowerOcean-TcpModbus#200), and
Marstek's local API's power spiked to UINT32_MAX watts (jaapp/ha-marstek-local-api#150)."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

from custom_components.spotnav.battery.facts import BatteryFacts
from custom_components.spotnav.battery.plausibility import (
    HOLD_S,
    POWER_FLOOR_KW,
    BatterySanity,
    power_bound_kw,
    soc_rate_pct_per_h,
)

T0 = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
ECOFLOW = BatteryFacts(
    battery_entity_id="sensor.powerocean_battery_power", integration="ef_powerocean_tcpmodbus", brand="ecoflow",
    soc_pct=99.0, power_kw=-0.4, capacity_kwh=10.0, rated_charge_kw=5.0, rated_discharge_kw=5.0,
)


def _at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def test_a_false_zero_level_within_a_minute_is_held_then_unknown_never_fed_as_zero() -> None:
    sanity = BatterySanity()
    assert sanity.check(ECOFLOW, T0).soc_pct == 99.0
    # The system SoC drops to 0 % a minute later while the packs read 99 %: no battery empties in a minute.
    false_zero = replace(ECOFLOW, soc_pct=0.0)
    assert sanity.check(false_zero, _at(60)).soc_pct == 99.0
    assert sanity.check(false_zero, _at(HOLD_S - 1)).soc_pct == 99.0
    # Beyond the hold: unknown, never 0.
    assert sanity.check(false_zero, _at(HOLD_S + 10)).soc_pct is None
    # The level reads right again: taken at once.
    assert sanity.check(replace(ECOFLOW, soc_pct=98.0), _at(HOLD_S + 20)).soc_pct == 98.0
    assert sanity.rejected_soc == 3 and sanity.as_dict()["recent"][0]["kind"] == "soc"


def test_a_real_level_change_passes_and_a_real_jump_is_taken_once_the_time_explains_it() -> None:
    sanity = BatterySanity()
    sanity.check(replace(ECOFLOW, soc_pct=50.0), T0)
    # 5 kW into 10 kWh for 10 s is about 0.14 points: passes.
    assert sanity.check(replace(ECOFLOW, soc_pct=50.5), _at(10)).soc_pct == 50.5
    # A BMS recalibration 15 points up: held at first, taken once the bound grows past it, never stuck.
    jumped = replace(ECOFLOW, soc_pct=65.5)
    assert sanity.check(jumped, _at(20)).soc_pct == 50.5
    rate = soc_rate_pct_per_h(ECOFLOW)
    taken_after_s = (15.0 - 5.0) / rate * 3600.0 + 10.0
    assert sanity.check(jumped, _at(10 + taken_after_s + 1)).soc_pct == 65.5
    # After a long gap (Home Assistant down for an hour) any level is taken.
    assert sanity.check(replace(ECOFLOW, soc_pct=5.0), _at(10 + taken_after_s + 3600)).soc_pct == 5.0


def test_a_level_that_keeps_reading_is_taken_after_the_hold_and_is_never_unknown_in_between() -> None:
    sanity = BatterySanity()
    sanity.check(replace(ECOFLOW, soc_pct=50.0), T0)
    # A 40-point step (a level reported seldom), still moving a little while it is held back.
    seen = [sanity.check(replace(ECOFLOW, soc_pct=90.0 + s / 100), _at(10 + s)).soc_pct for s in range(0, int(HOLD_S), 10)]
    assert set(seen[:-1]) == {50.0}
    assert sanity.check(replace(ECOFLOW, soc_pct=91.2), _at(10 + HOLD_S)).soc_pct == 91.2
    # Readings that jump about are no level.
    sanity = BatterySanity()
    sanity.check(replace(ECOFLOW, soc_pct=50.0), T0)
    for look in range(1, 14):
        sanity.check(replace(ECOFLOW, soc_pct=90.0 if look % 2 else 20.0), _at(10 * look))
    assert sanity.soc is not None and sanity.soc.value == 50.0


def test_a_lasting_false_zero_is_not_taken_by_lasting_and_one_read_first_holds_nothing_back() -> None:
    sanity = BatterySanity()
    sanity.check(replace(ECOFLOW, soc_pct=60.0), T0)
    zero = replace(ECOFLOW, soc_pct=0.0)
    assert all(sanity.check(zero, _at(s)).soc_pct in (60.0, None) for s in range(10, 600, 10))
    # Read first after a start: the true level is taken on the next look.
    sanity = BatterySanity()
    sanity.check(zero, T0)
    assert sanity.check(replace(ECOFLOW, soc_pct=60.0), _at(10)).soc_pct == 60.0


def test_the_rate_of_the_level_is_the_ratings_where_both_are_known_and_two_c_otherwise() -> None:
    assert soc_rate_pct_per_h(replace(ECOFLOW, capacity_kwh=None)) == 200.0
    # 5 kW over 10 kWh is 50 %/h, times 2: below 2 C, so 2 C holds.
    assert soc_rate_pct_per_h(ECOFLOW) == 200.0
    # A small, fast battery: 2.5 kW over 1 kWh.
    assert soc_rate_pct_per_h(replace(ECOFLOW, capacity_kwh=1.0, rated_charge_kw=2.5, rated_discharge_kw=2.5)) == 500.0


def test_a_power_spike_beyond_any_rating_is_held_then_unknown() -> None:
    sanity = BatterySanity()
    assert sanity.check(ECOFLOW, T0).power_kw == -0.4
    spike = replace(ECOFLOW, power_kw=4.294967295e9)
    assert sanity.check(spike, _at(10)).power_kw == -0.4
    assert sanity.check(spike, _at(HOLD_S + 10)).power_kw is None
    assert sanity.check(replace(ECOFLOW, power_kw=float("nan")), _at(HOLD_S + 20)).power_kw is None
    assert sanity.rejected_power == 3
    # A real discharge above a rating estimated low is still a reading: the bound is never below the floor.
    cold = replace(ECOFLOW, rated_discharge_kw=3.7, rated_charge_kw=3.7)
    assert power_bound_kw(cold) == POWER_FLOOR_KW
    assert sanity.check(replace(cold, power_kw=8.0), _at(HOLD_S + 30)).power_kw == 8.0
    # A large plant's own rating raises it.
    assert power_bound_kw(replace(ECOFLOW, plant_max_kw=15.0)) == 45.0


def test_no_previous_reading_and_no_reading_pass_as_they_are() -> None:
    sanity = BatterySanity()
    empty = replace(ECOFLOW, soc_pct=None, power_kw=None)
    assert sanity.check(empty, T0) is empty
    # The first level read is taken as it is, whatever it is.
    assert sanity.check(replace(ECOFLOW, soc_pct=0.0), _at(10)).soc_pct == 0.0


async def test_the_shadow_the_plan_and_the_write_path_never_read_a_false_zero(
    hass, monkeypatch, hass_storage, freezer  # type: ignore[no-untyped-def]
) -> None:
    from homeassistant.util import dt as dt_util  # noqa: PLC0415

    from custom_components.spotnav.battery.control import BatteryControl  # noqa: PLC0415
    from tests.test_battery_control import _site  # noqa: PLC0415

    _site_entry, controller, _plant = await _site(hass, monkeypatch, hass_storage)
    shadow = controller.battery_shadow
    soc = shadow._read_facts().sources["soc"]
    attributes = dict(hass.states.get(soc).attributes)
    # The plant read 44.6 % a moment ago: an instant 99 % is no battery's either. An hour later it is.
    hass.states.async_set(soc, "99", attributes)
    assert shadow._read_facts().soc_pct == 44.6
    freezer.tick(timedelta(hours=1))
    assert shadow._read_facts().soc_pct == 99.0
    freezer.tick(timedelta(seconds=60))
    hass.states.async_set(soc, "0", attributes)
    control = BatteryControl(hass, controller)
    assert shadow.inputs(dt_util.now()).facts.soc_pct == 99.0
    assert control._read_facts().soc_pct == 99.0
    # The plan's look: the shadow's tick hands it the facts it read.
    shadow.tick(dt_util.now())
    assert shadow.facts.soc_pct == 99.0 and shadow.plan._facts.soc_pct == 99.0
    freezer.tick(timedelta(seconds=HOLD_S))
    assert shadow._read_facts().soc_pct is None and control._read_facts().soc_pct is None
    assert shadow.snapshot()["plausibility"]["rejected_soc"] >= 4


#: The read-only brands of the Europe round: their real readings (the fixtures' level, a power at the unit's own scale)
#: pass the filter as they are, look after look.
EU_BRANDS = {"sessy": -2.2, "rct_power": 6.0, "varta": -2.5, "luxpower": 5.0, "zonneplan": -10.0}


def test_the_europe_rounds_readings_pass_the_filter_as_they_are() -> None:
    from tests.test_battery_facts import _facts  # noqa: PLC0415 - the fixtures' facts, as the facts tests build them

    for name, power_kw in EU_BRANDS.items():
        sanity = BatterySanity()
        facts = replace(_facts(name), power_kw=power_kw)
        assert facts.soc_pct is not None, name
        for minute in range(0, 10):
            # The level moving a point a minute, faster than any of these units charges.
            looked = replace(facts, soc_pct=facts.soc_pct + minute)
            assert sanity.check(looked, _at(60 * minute)) == looked, name
        assert sanity.rejected_soc == 0 and sanity.rejected_power == 0, name
