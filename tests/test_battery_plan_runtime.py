"""The battery plan's shell on a site (`battery/plan_runtime.py`): it plans in shadow from the site's inputs, says why
there is no plan, plans again on its triggers, keeps what the battery did, reviews the day and survives a reload.
Nothing is ever written to the battery.

The prices are given directly (`_read_prices`); the rest is the real site with the Sigenergy plant of
`tests/fixtures/battery/brands.json` (in its AI mode: the plan runs as a benchmark).
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.battery import plan_runtime
from custom_components.spotnav.battery.plan_model import (
    ACTION_SELF_CONSUME,
    ACTION_SHAVE,
    MODE_BALANCED,
    MODE_MAX_PROFIT,
    MODE_SELF_CONSUMPTION,
    MODES,
)
from custom_components.spotnav.battery.plan_runtime import CHECK_S, BatteryPlanShadow
from custom_components.spotnav.battery.plan_shadow import (
    BUCKET,
    EST_HOUSE_COUNTS_BATTERY,
    EST_MIN_SOC,
    EST_ROUND_TRIP,
    EST_NO_SOLAR,
    KIND_BATTERY,
    NO_CAPACITY,
    NO_HOUSE_FORECAST,
    NO_PRICES,
    REASON_CODES,
    TRIGGER_FORECAST,
    TRIGGER_INPUTS,
    TRIGGER_PRICES,
    TRIGGER_START,
    VARIANT_DEFENSIVE,
    VARIANT_DEMAND,
    PriceSlot,
    bucket_start,
)
from custom_components.spotnav.battery.stored_value import StoredValue
from custom_components.spotnav.debug_bundle import async_build_debug_bundle
from custom_components.spotnav.diagnostics import async_get_config_entry_diagnostics
from custom_components.spotnav.planning.demand_charge import hour_start
from custom_components.spotnav.runtime import site_controller_for
from custom_components.spotnav.site import house_forecast
from custom_components.spotnav.site.forecast_log import KIND_HOUSE_MEDIAN, KIND_SUN
from custom_components.spotnav.site.house_history import MIN_GROSS_HOURS
from custom_components.spotnav.site.load_forecast import NO_TEMPERATURE, ForecastHour, LoadForecast

from tests.test_battery_runtime import _service_calls, _site
from tests.test_price_device import add_price


@pytest.fixture(autouse=True)
def _frozen_budget_clock(monkeypatch: pytest.MonkeyPatch, _frozen_wall_clock: Any) -> None:
    """The modes budget reads a frozen clock: how long the solve took on this machine never skips a mode.

    It depends on the wall clock fixture so it is patched after `freeze_time` has started: freezegun swaps every module
    attribute that is `time.monotonic` for its own clock, from a per-module cache that goes stale once an earlier test
    has frozen the clock while `budget_clock` was still the real one, and it would overwrite a patch made before."""
    monkeypatch.setattr(plan_runtime, "budget_clock", lambda: 0.0)


@pytest.fixture(autouse=True)
def _frozen_wall_clock(hass: HomeAssistant) -> Any:
    """The tests plan from "now": a fixed instant (a Tuesday at 10:20 Stockholm time), so where the real clock stands in
    its hour or its day never changes what the plan is made of."""
    with freeze_time("2026-09-22 08:20:00"):
        yield


pytestmark = pytest.mark.usefixtures("offline_relay")


def _prices(now: datetime, *, evening: float = 400.0, count: int = 96) -> list[PriceSlot]:
    """Quarter hours from the running one: cheap first, a dear stretch from the 8th hour."""
    first = bucket_start(now)
    return [
        PriceSlot(first + BUCKET * i, first + BUCKET * (i + 1), evening if 32 <= i < 48 else 60.0, 30.0)
        for i in range(count)
    ]


def _house_forecast(controller: Any, now: datetime, kw: float = 1.5, hours: int = 30) -> None:
    tz = controller.demand.tracker.tz
    first = hour_start(now, tz)
    controller.house_forecast.forecast = LoadForecast(
        made_at=now,
        hours=tuple(ForecastHour(first + timedelta(hours=i), kw, "profile") for i in range(hours)),
        samples=100,
        temperature=NO_TEMPERATURE,
        holidays=False,
    )
    controller.house_forecast.refreshes += 1


def _give_prices(monkeypatch: pytest.MonkeyPatch, prices: list[PriceSlot], key: Any = 1) -> None:
    monkeypatch.setattr(BatteryPlanShadow, "_read_prices", lambda self, now: ("SE4", prices))
    monkeypatch.setattr(BatteryPlanShadow, "_prices_key", lambda self, now: key)


async def _planned(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, **states: str):
    site, controller = await _site(hass, **states)
    now = dt_util.now()
    _give_prices(monkeypatch, _prices(now))
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    return site, controller, now


def _provisional_day(now: datetime, *, provisional: bool) -> Any:
    """Tomorrow's price document as the plan reads it: repeated from today's, or the published one."""
    start = bucket_start(now) + timedelta(hours=14)
    piece = SimpleNamespace(
        day=date(2026, 9, 23), provisional=provisional, start_instant=start, covers_until_instant=start + timedelta(hours=24)
    )
    return SimpleNamespace(pieces=lambda: (piece,), **vars(piece))


_PROVISIONAL_INFO = "planning 2026-09-23 on today's Octopus pattern"
_REPLACED_INFO = "published Octopus rates for 2026-09-23 replace"


async def test_a_provisional_next_day_is_shown_in_the_inputs_and_logged_once_until_the_real_rates_replace_it(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO", logger=plan_runtime.__name__)
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.plan
    assert plan.snapshot()["inputs"]["provisional"] is None
    assert not [r for r in caplog.records if "Octopus" in r.getMessage()]

    document = _provisional_day(now, provisional=True)
    monkeypatch.setattr(BatteryPlanShadow, "_price_days", lambda self, source, at: [document])
    for _ in range(3):
        await plan.async_plan(now, TRIGGER_INPUTS)
    provisional = plan.snapshot()["inputs"]["provisional"]
    assert provisional == {
        "from": document.start_instant.isoformat(),
        "until": document.covers_until_instant.isoformat(),
        "source": "repeat_today",
    }
    assert len([r for r in caplog.records if _PROVISIONAL_INFO in r.getMessage()]) == 1

    real = _provisional_day(now, provisional=False)
    monkeypatch.setattr(BatteryPlanShadow, "_price_days", lambda self, source, at: [real])
    for _ in range(2):
        await plan.async_plan(now, TRIGGER_INPUTS)
    assert plan.snapshot()["inputs"]["provisional"] is None
    assert len([r for r in caplog.records if _REPLACED_INFO in r.getMessage()]) == 1
    assert len([r for r in caplog.records if _PROVISIONAL_INFO in r.getMessage()]) == 1
    bundle = await async_build_debug_bundle(hass)
    assert bundle["sites"][0]["diagnostics"]["battery"]["plan"]["inputs"]["provisional"] is None


async def test_the_debug_bundle_carries_the_provisional_span(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, controller, now = await _planned(hass, monkeypatch)
    document = _provisional_day(now, provisional=True)
    monkeypatch.setattr(BatteryPlanShadow, "_price_days", lambda self, source, at: [document])
    await controller.battery_shadow.plan.async_plan(now, TRIGGER_INPUTS)
    bundle = await async_build_debug_bundle(hass)
    assert bundle["sites"][0]["diagnostics"]["battery"]["plan"]["inputs"]["provisional"]["source"] == "repeat_today"


async def test_the_plan_runs_in_shadow_as_a_benchmark_beside_a_battery_in_its_own_ai_mode(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _service_calls(hass)
    site, controller, _now = await _planned(hass, monkeypatch)

    plan = (await async_get_config_entry_diagnostics(hass, site))["battery"]["plan"]

    assert plan["state"] == "shadow" and plan["benchmark"] is True and plan["management"] == "self_managed"
    assert plan["status"] == "planned" and plan["trigger"] == TRIGGER_START and plan["runs"] == 1
    inputs = plan["inputs"]
    assert inputs["battery"]["usable_kwh"] == 40.3 and inputs["soc_pct"] == 44.6
    assert inputs["house"] == "site_forecast" and inputs["slots"] > 80 and inputs["sell_credit"] == 0.0
    assert {EST_HOUSE_COUNTS_BATTERY, EST_MIN_SOC, EST_NO_SOLAR} <= set(inputs["estimates"])
    slots = plan["plan"]["slots"]
    assert all(reason["code"] in REASON_CODES for slot in slots for reason in slot["reasons"])
    assert plan["plan"]["savings"] >= 0
    # Balanced is the plan in force; every mode ran on the same inputs, Self-consumption as the baseline.
    assert plan["mode"] == inputs["mode"] == MODE_BALANCED and plan["modes_skipped"] == []
    assert set(plan["modes"]) == set(MODES) and plan["modes"][MODE_BALANCED] == plan["plan"]
    assert len(plan["modes"][MODE_MAX_PROFIT]["slots"]) == len(slots)
    assert plan["modes"][MODE_SELF_CONSUMPTION]["baseline"] is True
    # The modes differ in arbitrage, not in floor: each keeps the battery's own.
    assert plan["plan"]["min_soc_pct"] == 10.0 and plan["modes"][MODE_MAX_PROFIT]["min_soc_pct"] == 10.0
    assert inputs["wear"] > 0
    assert plan["review_totals"]["days"] == 0
    # The first quarter hour knows what the plan said about it.
    assert plan["quarters"][-1]["first_planned"] is None
    bundle = await async_build_debug_bundle(hass)
    assert bundle["sites"][0]["diagnostics"]["battery"]["plan"]["status"] == "planned"
    # The planned SoC at each hour's end is in the site's forecast log.
    assert controller.house_forecast.log.kinds[KIND_BATTERY].hours
    # Nothing was written to any device.
    assert [call for call in calls if call.data.get("domain") not in ("system_log", "logger")] == []


async def test_what_a_sold_kwh_earns_beyond_spot_is_the_prices_own_figure(hass: HomeAssistant) -> None:
    _site_entry, controller = await _site(hass)
    assert controller.battery_shadow.plan._sell_credit() == 0.0
    await add_price(hass, sell_adjustment={"enabled": True, "value": -2.5})
    assert controller.battery_shadow.plan._sell_credit() == -2.5


async def test_the_old_hook_moves_to_the_price_once_and_leaves_the_site(hass: HomeAssistant) -> None:
    site, controller = await _site(hass)
    hass.config_entries.async_update_entry(site, data={**site.data, plan_runtime.SELL_CREDIT_KEY: 4.5})
    # No electricity price yet: the hook waits for one.
    assert plan_runtime.migrate_sell_credit(hass, site.entry_id) is False
    assert site.data[plan_runtime.SELL_CREDIT_KEY] == 4.5
    price = await add_price(hass)
    assert plan_runtime.migrate_sell_credit(hass, site.entry_id) is True
    assert plan_runtime.SELL_CREDIT_KEY not in site.data
    assert price.data["sell_adjustment"] == {"enabled": True, "value": 4.5}
    assert controller.battery_shadow.plan._sell_credit() == 4.5
    # Done once: nothing is left to move.
    assert plan_runtime.migrate_sell_credit(hass, site.entry_id) is False


async def test_the_old_hook_never_overwrites_a_figure_the_price_already_has(hass: HomeAssistant) -> None:
    site, _controller = await _site(hass)
    price = await add_price(hass, sell_adjustment={"enabled": False, "value": 7.0})
    hass.config_entries.async_update_entry(site, data={**site.data, plan_runtime.SELL_CREDIT_KEY: 4.5})
    assert plan_runtime.migrate_sell_credit(hass, site.entry_id) is True
    assert plan_runtime.SELL_CREDIT_KEY not in site.data
    assert price.data["sell_adjustment"] == {"enabled": False, "value": 7.0}


async def test_without_prices_there_is_no_plan_and_it_says_why(hass: HomeAssistant) -> None:
    _site_entry, controller = await _site(hass)
    now = dt_util.now()
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    plan = controller.battery_shadow.snapshot()["plan"]
    assert (plan["status"], plan["reason"], plan["plan"]) == ("no_plan", NO_PRICES, None)


async def test_without_a_house_forecast_there_is_no_plan(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    _site_entry, controller = await _site(hass)
    now = dt_util.now()
    _give_prices(monkeypatch, _prices(now))
    controller.battery_shadow.tick(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert controller.battery_shadow.snapshot()["plan"]["reason"] == NO_HOUSE_FORECAST


async def test_without_the_batterys_size_there_is_no_plan(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    _site_entry, controller = await _site(hass, **{"sensor.sigen_plant_rated_energy_capacity": "unavailable"})
    now = dt_util.now()
    _give_prices(monkeypatch, _prices(now))
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert controller.battery_shadow.snapshot()["plan"]["reason"] == NO_CAPACITY


async def test_it_plans_again_on_new_prices_and_a_forecast_refresh_and_not_in_between(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    shadow = controller.battery_shadow
    plan = shadow.plan

    shadow.tick(now + timedelta(seconds=10))
    shadow.tick(now + timedelta(seconds=CHECK_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert plan.runs == 1

    _house_forecast(controller, now)
    shadow.tick(now + timedelta(seconds=2 * CHECK_S + 2))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (plan.runs, plan.trigger) == (2, TRIGGER_FORECAST)

    _give_prices(monkeypatch, _prices(now, evening=500.0), key=2)
    shadow.tick(now + timedelta(seconds=3 * CHECK_S + 3))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (plan.runs, plan.trigger) == (3, TRIGGER_PRICES)


async def test_the_days_before_say_what_a_refill_costs_at_the_plans_end(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The same cheap window every day: the plan reads the days before it (`_prices_before`) and values the energy
    left at its end at what the window puts back for, the wear of the charge included; without them, at the median."""
    _site_entry, controller = await _site(hass)
    now = dt_util.now()
    first = bucket_start(now)

    def day(offset: int) -> list[PriceSlot]:
        start = first + timedelta(days=offset)
        return [PriceSlot(start + BUCKET * i, start + BUCKET * (i + 1), 10.0 if 8 <= i < 24 else 60.0, 30.0) for i in range(96)]

    before: list[PriceSlot] = []
    monkeypatch.setattr(BatteryPlanShadow, "_prices_before", lambda self, now: list(before))
    _give_prices(monkeypatch, day(0))
    _house_forecast(controller, now)
    shadow, plan = controller.battery_shadow, controller.battery_shadow.plan
    shadow.tick(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    alone = plan.view["end_value"]
    round_trip = alone / 60.0
    assert 0.8 < round_trip < 1.0

    before.extend([*day(-2), *day(-1)])
    _give_prices(monkeypatch, day(0), key=2)
    shadow.tick(now + timedelta(seconds=CHECK_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert plan.runs == 2
    # Balanced counts twice the wear (SEK: 15 öre each way); the charge's share of the round trip's loss.
    assert plan.view["end_value"] == pytest.approx((10.0 + 30.0) / round_trip**0.5, rel=0.03)
    assert plan.view["end_value"] < alone
    # The pure helper: the days before, then the passed part of the prices read, the running one cut at the start.
    cut = first + timedelta(minutes=5)
    earlier = plan_runtime.earlier_prices(day(0), day(-1), cut)
    assert len(earlier) == 97 and earlier[0] == (day(-1)[0].start, day(-1)[0].end, 60.0)
    assert earlier[-1] == (first, cut, 60.0)


def _plant_states(hass: HomeAssistant, unavailable: bool, saved: dict[str, Any]) -> None:
    """Every entity of the plant `unavailable` (its Modbus link silent), or back as it was."""
    for state in hass.states.async_all():
        if not state.entity_id.split(".", 1)[1].startswith("sigen_"):
            continue
        if unavailable:
            saved[state.entity_id] = (state.state, dict(state.attributes))
            hass.states.async_set(state.entity_id, "unavailable", dict(state.attributes))
        elif state.entity_id in saved:
            hass.states.async_set(state.entity_id, *saved[state.entity_id])


@pytest.mark.parametrize(("silent_s", "plans_again"), [(90, False), (300, True)])
async def test_a_plant_silent_a_minute_and_a_half_leaves_the_plan_in_force_and_plans_nothing_new(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, silent_s: int, plans_again: bool
) -> None:
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    shadow = controller.battery_shadow
    plan = shadow.plan
    kept = plan.plan
    assert plan.runs == 1 and kept
    saved: dict[str, Any] = {}
    _plant_states(hass, True, saved)
    for seconds in range(10, silent_s + 1, 10):
        shadow.tick(now + timedelta(seconds=seconds))
        await hass.async_block_till_done(wait_background_tasks=True)
    assert plan.plan == kept
    assert (plan.runs > 1) is plans_again
    assert (plan.snapshot()["status"] == "no_plan") is plans_again
    _plant_states(hass, False, saved)
    for seconds in range(silent_s + 10, silent_s + 2 * int(CHECK_S) + 10, 10):
        shadow.tick(now + timedelta(seconds=seconds))
        await hass.async_block_till_done(wait_background_tasks=True)
    # Back: a silence ridden out leaves nothing to plan again for (its inputs never changed); a longer one does.
    assert (plan.trigger == TRIGGER_INPUTS) is plans_again


async def test_one_plan_at_a_time(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.plan
    plan._running = True
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now + timedelta(seconds=CHECK_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert (plan.runs, plan.skipped_busy) == (1, 1)


async def test_the_plan_is_solved_in_the_executor(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    jobs: list[Any] = []
    original = hass.async_add_executor_job

    def spy(target: Any, *args: Any) -> Any:
        jobs.append(getattr(target, "func", target))
        return original(target, *args)

    monkeypatch.setattr(hass, "async_add_executor_job", spy)
    await _planned(hass, monkeypatch)
    assert plan_runtime._solve in jobs


async def test_the_other_modes_are_skipped_when_the_first_plan_took_too_long(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    ticks = iter(range(0, 1000, 10))
    monkeypatch.setattr(plan_runtime, "budget_clock", lambda: float(next(ticks)))
    _site_entry, controller, _now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.snapshot()["plan"]
    assert plan["status"] == "planned" and plan["modes_skipped"] == [MODE_MAX_PROFIT]
    assert plan["modes"][MODE_MAX_PROFIT] is None and plan["modes"][MODE_SELF_CONSUMPTION] is not None


async def test_the_site_mode_is_read_from_its_key(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    site, controller = await _site(hass)
    shadow = controller.battery_shadow.plan
    assert shadow._site_mode() == (MODE_BALANCED, False)
    hass.config_entries.async_update_entry(site, data={**site.data, plan_runtime.MODE_KEY: MODE_MAX_PROFIT})
    assert shadow._site_mode() == (MODE_MAX_PROFIT, False)
    hass.config_entries.async_update_entry(site, data={**site.data, plan_runtime.MODE_KEY: "export"})
    assert shadow._site_mode() == (MODE_BALANCED, True)


async def test_max_profit_as_the_site_mode_is_the_plan_in_force(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, controller = await _site(hass)
    hass.config_entries.async_update_entry(site, data={**site.data, plan_runtime.MODE_KEY: MODE_MAX_PROFIT})
    now = dt_util.now()
    _give_prices(monkeypatch, _prices(now))
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    plan = controller.battery_shadow.snapshot()["plan"]
    assert plan["mode"] == MODE_MAX_PROFIT and plan["plan"] == plan["modes"][MODE_MAX_PROFIT]
    assert plan["plan"]["min_soc_pct"] == 10.0
    shadow = controller.battery_shadow.plan
    assert set(shadow.mode_plans) == {MODE_BALANCED, MODE_MAX_PROFIT}
    assert [slot.action for slot in shadow.plan] == [slot.action for slot in shadow.mode_plans[MODE_MAX_PROFIT]]


async def test_a_written_mode_re_plans_at_once_and_moves_the_plan_in_force(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, controller, now = await _planned(hass, monkeypatch)
    shadow = controller.battery_shadow.plan
    assert shadow.mode == MODE_BALANCED
    hass.config_entries.async_update_entry(site, data={**site.data, plan_runtime.MODE_KEY: MODE_SELF_CONSUMPTION})
    shadow.mode_changed(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert shadow.mode == MODE_SELF_CONSUMPTION
    assert controller.battery_shadow.snapshot()["plan"]["mode"] == MODE_SELF_CONSUMPTION


async def test_a_written_wear_is_the_plans_own_re_plans_at_once_and_balanced_doubles_it(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spotnav.battery import gate, plan as plan_module

    site, controller, now = await _planned(hass, monkeypatch)
    shadow = controller.battery_shadow.plan
    assert shadow._wear()[0] == 15.0, "the default"
    weighed: dict[str, float] = {}
    original = plan_module.mode_request

    def spy(request, mode, wear, sell_margin=plan_module.DEFAULT_SELL_MARGIN):
        made = original(request, mode, wear, sell_margin)
        weighed[mode.name] = made.cycle_cost
        return made

    monkeypatch.setattr(plan_module, "mode_request", spy)
    hass.config_entries.async_update_entry(site, data={**site.data, gate.CONF_WEAR: 22.0})
    assert shadow._wear() == (22.0, False)
    shadow.mode_changed(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert controller.battery_shadow.snapshot()["plan"]["inputs"]["wear"] == 22.0
    assert weighed == {MODE_BALANCED: 44.0, MODE_MAX_PROFIT: 22.0}


async def test_the_quarter_hours_record_what_the_battery_did_and_the_day_is_reviewed(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.plan
    tz = controller.demand.tracker.tz
    # Yesterday, measured: an idle battery at 44.6 %, 1 kW from the grid all day.
    from custom_components.spotnav import time_zones

    zone = time_zones.require_zone(tz)
    yesterday = now.astimezone(zone).date() - timedelta(days=1)
    start = datetime.combine(yesterday, datetime.min.time(), zone).astimezone(dt_util.UTC)
    moment = start
    while moment.astimezone(zone).date() == yesterday:
        bucket = plan.actuals.open(moment, price=PriceSlot(moment, moment + BUCKET, 100.0, 40.0), cap_kw=None, ran=None)
        bucket.import_kwh, bucket.covered_s = 0.25, 900.0
        bucket.soc_start = bucket.soc_end = 44.6
        bucket.ran_action = ACTION_SELF_CONSUME
        moment += BUCKET
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)

    snapshot = controller.battery_shadow.snapshot()["plan"]
    [review] = snapshot["reviews"]
    assert review["date"] == yesterday.isoformat()
    assert review["actual"]["cost"] == pytest.approx(review["covered"] * 25.0)
    assert set(review) >= {"actual", "plan", "modes", "self_consumption", "saving", "mode_savings", "actual_saving"}
    assert snapshot["review_totals"]["days"] == 1
    assert len(plan.actuals.rows) >= 23
    # No battery and no sun here: the day costs what it cost, and without solar statistics the sun's figure is none.
    assert review["baselines"] == {"no_battery_cost": review["actual"]["cost"], "sun_gave": 0.0, "sun_quarters": 0}
    assert plan.reviews[0].battery_saving == pytest.approx(0.0) and plan.reviews[0].sun_value is None


async def test_the_sun_is_read_for_the_review_a_little_after_it(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.plan
    tz = controller.demand.tracker.tz
    from custom_components.spotnav import time_zones

    zone = time_zones.require_zone(tz)
    yesterday = now.astimezone(zone).date() - timedelta(days=1)
    start = datetime.combine(yesterday, datetime.min.time(), zone).astimezone(dt_util.UTC)
    reads: list[tuple[datetime, datetime]] = []
    moments: list[datetime] = []

    async def read(first: datetime, end: datetime) -> dict[datetime, float]:
        reads.append((first, end))
        return {moment: 0.5 for moment in moments[:40]}  # the statistics miss the rest of the day

    monkeypatch.setattr(plan, "_async_read_sun", read)
    moment = start
    while moment.astimezone(zone).date() == yesterday:
        bucket = plan.actuals.open(moment, price=PriceSlot(moment, moment + BUCKET, 100.0, 40.0), cap_kw=None, ran=None)
        bucket.import_kwh, bucket.covered_s = 0.25, 900.0
        bucket.soc_start = bucket.soc_end = 44.6
        moments.append(moment)
        moment += BUCKET
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert reads == [(start, start + timedelta(days=1))]
    [review] = plan.reviews
    # 0.5 kWh of sun that the house used: without it 0.5 kWh more is bought at 100.
    assert review.sun_quarters == 40 and review.covered == len(moments)
    assert review.sun_gave == pytest.approx(40 * 50.0)
    assert review.against_nothing is None
    # Asked once: the next quarter hour does not read it again.
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(minutes=16))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(reads) == 1


async def test_two_reviewed_days_survive_a_reload(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    site, controller, now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.plan
    tz = controller.demand.tracker.tz
    from custom_components.spotnav import time_zones

    zone = time_zones.require_zone(tz)
    yesterday = now.astimezone(zone).date() - timedelta(days=1)
    start = datetime.combine(yesterday, datetime.min.time(), zone).astimezone(dt_util.UTC)
    moment = start
    while moment.astimezone(zone).date() == yesterday:
        bucket = plan.actuals.open(moment, price=PriceSlot(moment, moment + BUCKET, 100.0, 40.0), cap_kw=None, ran=None)
        bucket.import_kwh, bucket.covered_s = 0.25, 900.0
        bucket.soc_start = bucket.soc_end = 44.6
        bucket.ran_action = ACTION_SELF_CONSUME
        moment += BUCKET
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    [review] = plan.reviews
    # A second, earlier day: sorting the reviews by day reads each one's day (one alone is never keyed).
    plan.reviews = [review, replace(review, day=yesterday - timedelta(days=1))]
    plan._save()
    await hass.async_block_till_done(wait_background_tasks=True)

    assert await hass.config_entries.async_reload(site.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    reloaded = site_controller_for(hass, site.entry_id)
    assert reloaded is not None
    assert [r.day for r in reloaded.battery_shadow.plan.reviews] == [yesterday - timedelta(days=1), yesterday]


async def test_the_record_and_the_running_slot_survive_a_reload(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, controller, now = await _planned(hass, monkeypatch)
    kept = controller.battery_shadow.plan.plan
    assert kept
    # The stored energy's running value is kept across the restart.
    stored = StoredValue(kwh=12.0, cost=1234.5, estimated=True, last=now + timedelta(days=1), estimate_left=3.0)
    controller.battery_shadow.plan.stored = stored

    assert await hass.config_entries.async_reload(site.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    reloaded = site_controller_for(hass, site.entry_id)
    assert reloaded is not None and reloaded is not controller
    plan = reloaded.battery_shadow.plan
    assert [(s.start, s.end, s.action) for s in plan.plan] == [(s.start, s.end, s.action) for s in kept]
    assert plan.soc_at_plan == 44.6
    assert plan.actuals.buckets
    assert plan.stored == stored
    assert plan.mode == MODE_BALANCED and set(plan.mode_plans) == {MODE_BALANCED, MODE_MAX_PROFIT}
    kept_profit = controller.battery_shadow.plan.mode_plans[MODE_MAX_PROFIT]
    assert [s.action for s in plan.mode_plans[MODE_MAX_PROFIT]] == [s.action for s in kept_profit]

    _house_forecast(reloaded, now)
    reloaded.battery_shadow.tick(now + timedelta(seconds=5))
    await hass.async_block_till_done(wait_background_tasks=True)
    snapshot = reloaded.battery_shadow.snapshot()["plan"]
    # The first plan after the reload weighed each mode's running slot against the one before.
    assert "kept" in snapshot["plan"] and "kept" in snapshot["modes"][MODE_MAX_PROFIT]


def _statistics(monkeypatch: pytest.MonkeyPatch, now: datetime, production: dict[datetime, float] | None) -> None:
    """The Energy dashboard's solar statistics as the site reads them: `production` kWh per hour, `None` none."""

    async def ids(hass: Any) -> tuple[tuple[str, ...], tuple[str, ...]]:
        return (("sensor.pv",), ()) if production is not None else ((), ())

    async def statistics(hass: Any, wanted: Any, start: datetime, end: datetime, period: str) -> dict[str, Any]:
        assert period == "hour" and end <= now
        rows = [{"start": moment.timestamp(), "change": kwh} for moment, kwh in (production or {}).items()]
        return {"sensor.pv": rows}

    monkeypatch.setattr(house_forecast, "async_energy_ids", ids)
    monkeypatch.setattr(house_forecast, "async_statistics", statistics)


async def _own_rows_handed_over(
    hass: HomeAssistant,
    monkeypatch: pytest.MonkeyPatch,
    production: dict[datetime, float] | None,
    *,
    sun: bool = False,
) -> tuple[Any, dict[str, Any]]:
    """The plan with its own rows of 0.8 kW (`grid - car - battery`) from before the site kept the whole load: the
    first plan hands them to the site, the site refreshes on them, and the next plan counts on its median.
    `production` `{}` gives 0.5 kWh in every hour but the last, `None` no solar statistics at all."""
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.plan
    current = hour_start(now, controller.demand.tracker.tz)
    hours = [current - timedelta(hours=index) for index in range(1, MIN_GROSS_HOURS + 3)]
    for start in hours:
        plan.actuals.rows[start] = 0.8
    if sun:
        _with_sun(monkeypatch, controller, now)
    if production == {}:
        production.update({start: 0.5 for start in hours[1:]})  # the last hour is not compiled yet
    _statistics(monkeypatch, now, production)
    _house_forecast(controller, now)  # a refresh: the plan runs again, and hands its rows over
    controller.battery_shadow.tick(now + timedelta(seconds=CHECK_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    await controller.house_forecast.async_refresh()
    controller.battery_shadow.tick(now + timedelta(seconds=2 * CHECK_S + 2))
    await hass.async_block_till_done(wait_background_tasks=True)
    return controller, controller.battery_shadow.snapshot()["plan"]


async def test_the_plans_own_rows_are_handed_to_the_site_once_and_its_whole_load_is_planned_on(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    controller, shown = await _own_rows_handed_over(hass, monkeypatch, None)
    history = controller.house_forecast.history
    assert history.gross_migrated_at is not None and len(history.gross) == MIN_GROSS_HOURS + 2
    assert controller.house_forecast.basis == house_forecast.BASIS_GROSS
    inputs = shown["inputs"]
    assert inputs["house"] == plan_runtime.HOUSE_GROSS and inputs["gross_hours"] == MIN_GROSS_HOURS + 2
    # No solar statistics and no solar forecast: the rows are the house less a sun it does not have.
    assert inputs["house_rows"] == plan_runtime.ROWS_NET
    assert EST_HOUSE_COUNTS_BATTERY not in inputs["estimates"]
    assert shown["plan"]["slots"][1]["house_kw"] == pytest.approx(0.8)
    # Once only: rows the plan keeps later are not taken again.
    plan = controller.battery_shadow.plan
    plan.actuals.rows[min(history.gross) - timedelta(hours=1)] = 5.0
    assert await controller.house_forecast.async_take_rows(sorted(plan.actuals.rows.items()), dt_util.now()) == 0
    assert len(history.gross) == MIN_GROSS_HOURS + 2


async def test_the_handed_over_rows_get_the_suns_production_back_before_the_forecast_is_added(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spotnav.battery.plan_shadow import EST_SOLAR_IN_HOUSE  # noqa: PLC0415

    controller, shown = await _own_rows_handed_over(hass, monkeypatch, {}, sun=True)
    inputs = shown["inputs"]
    assert inputs["house"] == plan_runtime.HOUSE_GROSS and inputs["house_rows"] == plan_runtime.ROWS_GROSS
    assert inputs["solar_statistics"] == ["sensor.pv"]
    # The hour without a production figure yet is left out, never counted net of the sun.
    assert inputs["gross_hours"] == MIN_GROSS_HOURS + 1
    assert EST_SOLAR_IN_HOUSE not in inputs["estimates"]
    assert shown["plan"]["slots"][1]["house_kw"] == pytest.approx(1.3)


async def test_without_production_statistics_the_whole_load_is_net_of_the_sun_and_it_is_said(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spotnav.battery.plan_shadow import EST_SOLAR_IN_HOUSE  # noqa: PLC0415

    _controller, shown = await _own_rows_handed_over(hass, monkeypatch, None, sun=True)
    inputs = shown["inputs"]
    assert inputs["house"] == plan_runtime.HOUSE_GROSS and inputs["house_rows"] == plan_runtime.ROWS_NET
    assert inputs["gross_hours"] == MIN_GROSS_HOURS + 2
    assert EST_SOLAR_IN_HOUSE in inputs["estimates"]


def _with_sun(monkeypatch: pytest.MonkeyPatch, controller: Any, now: datetime) -> None:
    """A solar forecast for the plan: 1 kWh in each of the next 30 hours."""
    from custom_components.spotnav.const import CONF_SOLAR_FORECAST_ENTRIES  # noqa: PLC0415
    from custom_components.spotnav.planning import hybrid_forecast  # noqa: PLC0415
    from custom_components.spotnav.planning.hybrid_forecast import ForecastReadResult  # noqa: PLC0415

    first = hour_start(now, controller.demand.tracker.tz)

    async def read(hass: Any, entries: Any, *, now: datetime, **_kw: Any) -> ForecastReadResult:
        return ForecastReadResult({first + timedelta(hours=i): 1000.0 for i in range(30)}, ("forecast_solar_1",))

    monkeypatch.setattr(hybrid_forecast, "async_read_forecast_wh", read)
    monkeypatch.setattr(controller, "config", {**controller.config, CONF_SOLAR_FORECAST_ENTRIES: ["forecast_solar_1"]})


async def test_the_plan_takes_the_plants_maximum_and_the_batterys_own_reserve(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _site_entry, controller, _now = await _planned(hass, monkeypatch)
    battery = controller.battery_shadow.snapshot()["plan"]["inputs"]["battery"]
    # The real plant: 13.2 kW out of the whole plant beside a battery rated 20.6/23.04 kW; no reserve readable.
    assert battery["plant_max_kw"] == 13.2
    assert battery["max_charge_kw"] == 13.2 and battery["max_discharge_kw"] == 13.2
    assert battery["reserve_soc_pct"] is None and battery["min_soc_pct"] == 10.0


def test_a_readable_reserve_replaces_the_assumed_floor() -> None:
    from custom_components.spotnav.battery.facts import BatteryFacts  # noqa: PLC0415
    from custom_components.spotnav.battery.plan_shadow import battery_params  # noqa: PLC0415

    facts = BatteryFacts(
        battery_entity_id="sensor.battery",
        soc_pct=50.0,
        capacity_kwh=10.0,
        rated_charge_kw=5.0,
        rated_discharge_kw=5.0,
        plant_max_kw=8.0,
        reserve_soc_pct=20.0,
    )
    params, reason, estimates = plan_runtime.limited_params(*battery_params(facts), facts)
    assert reason is None and params is not None
    assert (params.max_charge_kw, params.max_discharge_kw, params.min_soc_pct) == (5.0, 5.0, 20.0)
    assert EST_MIN_SOC not in estimates
    # A reserve at the ceiling cannot be a floor: the assumed one stays, and says so.
    params, _reason, estimates = plan_runtime.limited_params(
        *battery_params(facts), replace(facts, reserve_soc_pct=100.0)
    )
    assert params is not None and params.min_soc_pct == 10.0 and EST_MIN_SOC in estimates


def test_the_plans_sun_is_corrected_only_once_the_correction_has_learnt() -> None:
    from custom_components.spotnav.site.solar_correction import (  # noqa: PLC0415
        KIND_CLEAR,
        KIND_CLOUDY,
        MIN_DAYS,
        SolarCorrection,
    )

    start = datetime(2026, 11, 1, 10, tzinfo=dt_util.UTC)
    raw = {start: 2000.0, start + timedelta(hours=1): 4000.0}
    learning = SolarCorrection(factors={KIND_CLEAR: 0.5, KIND_CLOUDY: 0.5})
    assert plan_runtime.corrected_solar_wh(raw, learning, observed_max_kwh=None, array_kwp=None) == (
        raw,
        plan_runtime.SOLAR_RAW,
    )
    learnt = SolarCorrection(factors={KIND_CLEAR: 0.5, KIND_CLOUDY: 0.5}, days={KIND_CLEAR: MIN_DAYS, KIND_CLOUDY: 0})
    sun, basis = plan_runtime.corrected_solar_wh(raw, learnt, observed_max_kwh=3.0, array_kwp=None)
    assert basis == plan_runtime.SOLAR_CORRECTED
    assert sun == {start: pytest.approx(1000.0), start + timedelta(hours=1): pytest.approx(2000.0)}
    # A factor above 1 is capped by the highest hour observed (and the array's size), as the correction caps it.
    high = SolarCorrection(factors={KIND_CLEAR: 2.0, KIND_CLOUDY: 2.0}, days={KIND_CLEAR: MIN_DAYS, KIND_CLOUDY: 0})
    sun, _basis = plan_runtime.corrected_solar_wh(raw, high, observed_max_kwh=3.0, array_kwp=None)
    assert sun == {start: pytest.approx(3000.0), start + timedelta(hours=1): pytest.approx(4000.0)}
    # Off on a curtailed site: the forecast as read.
    curtailed = SolarCorrection(
        factors={KIND_CLEAR: 0.5, KIND_CLOUDY: 0.5}, days={KIND_CLEAR: MIN_DAYS, KIND_CLOUDY: 0}, curtailed="export_limit"
    )
    assert plan_runtime.corrected_solar_wh(raw, curtailed, observed_max_kwh=None, array_kwp=None)[1] == "raw"


async def test_the_plan_counts_on_the_corrected_sun_and_says_so(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spotnav.site.solar_correction import KIND_CLEAR, KIND_CLOUDY, MIN_DAYS  # noqa: PLC0415

    _site_entry, controller, now = await _planned(hass, monkeypatch)
    _with_sun(monkeypatch, controller, now)
    state = controller.solar_correction.state
    state.factors = {KIND_CLEAR: 0.5, KIND_CLOUDY: 0.5}
    state.days = {KIND_CLEAR: MIN_DAYS, KIND_CLOUDY: MIN_DAYS}
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now + timedelta(seconds=CHECK_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    shown = controller.battery_shadow.snapshot()["plan"]
    assert shown["inputs"]["solar"] == plan_runtime.SOLAR_CORRECTED
    assert shown["plan"]["slots"][1]["solar_kw"] == pytest.approx(0.5)


async def test_the_plans_house_forecast_is_the_sites_median_without_the_inday_adjustment(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spotnav.site import load_forecast  # noqa: PLC0415

    seen: list[dict[str, Any]] = []

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs)
        return load_forecast.forecast_house_load(*args, **kwargs)

    monkeypatch.setattr(house_forecast, "forecast_house_load", spy)
    controller, shown = await _own_rows_handed_over(hass, monkeypatch, None)
    assert shown["inputs"]["house"] == plan_runtime.HOUSE_GROSS
    assert controller.house_forecast.median is not None
    medians = [kwargs for kwargs in seen if kwargs.get("quantile") == plan_runtime.HOUSE_QUANTILE == 0.5]
    assert medians and all(kwargs["inday"] is False for kwargs in medians)


def _misses(controller: Any, now: datetime, kind: str, forecast: float, outcomes: tuple[float, ...]) -> None:
    """The site's forecast log with [kind]'s misses for every hour of the last 14 days: [forecast] against
    [outcomes] in turn."""
    log = controller.house_forecast.log
    current = hour_start(now, controller.demand.tracker.tz)
    for index in range(14 * 24, 0, -1):
        start = current - timedelta(hours=index)
        log.record_forecast(kind, {start: forecast}, start - timedelta(hours=1))
        log.record_actual(kind, start, outcomes[index % len(outcomes)])


async def test_the_band_is_learning_at_first_and_there_is_no_defensive_plan(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _site_entry, controller, _now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.snapshot()["plan"]
    assert plan["band"]["house"]["status"] == plan["band"]["sun"]["status"] == "learning"
    assert plan["defensive"] == {"status": "band_learning", "inputs": None, "plan": None}
    assert VARIANT_DEFENSIVE not in controller.battery_shadow.plan.mode_plans


async def test_a_learnt_band_is_shown_and_the_defensive_variant_is_planned_beside_the_modes(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _service_calls(hass)
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    # The house's median missed by -0.5 to +1.0 kW; the raw sun came in at 40-100 % of its forecast.
    _misses(controller, now, KIND_HOUSE_MEDIAN, 1.5, (1.0, 1.5, 2.0, 2.5))
    _misses(controller, now, KIND_SUN, 1.0, (0.4, 0.7, 1.0))
    _with_sun(monkeypatch, controller, now)
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now + timedelta(seconds=CHECK_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    shadow = controller.battery_shadow.plan
    plan = shadow.snapshot()
    house, sun = plan["band"]["house"], plan["band"]["sun"]
    assert house["status"] == sun["status"] == "learnt"
    first = house["hours"][0]
    assert first[1] < first[2] == 1.5 < first[3]
    assert sun["hours"][1][1] == pytest.approx(0.4) and sun["hours"][1][2] == 1.0
    defensive = plan["defensive"]
    assert defensive["status"] == "planned" and defensive["inputs"]["house_band"] and defensive["inputs"]["sun_band"]
    assert defensive["inputs"]["dear_hours"] > 0 and defensive["inputs"]["house_kwh_added"] > 0
    assert defensive["inputs"]["sun_kwh_removed"] > 0
    assert defensive["plan"]["slots"] and plan["plan"] != defensive["plan"]
    # The plan in force is the site's mode on the median; the variant is kept beside the modes, and never in force.
    assert plan["mode"] == MODE_BALANCED and set(plan["modes"]) == set(MODES)
    assert VARIANT_DEFENSIVE in shadow.mode_plans
    assert shadow.plan is not shadow.mode_plans[VARIANT_DEFENSIVE]
    # The next quarter hour records what the variant planned for it.
    later = bucket_start(now) + BUCKET + timedelta(seconds=1)
    controller.battery_shadow.tick(later)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert VARIANT_DEFENSIVE in shadow.actuals.buckets[bucket_start(later)].ran_modes
    assert [call for call in calls if call.data.get("domain") not in ("system_log", "logger")] == []


async def test_the_defensive_variant_is_skipped_when_the_modes_took_too_long(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    _misses(controller, now, KIND_HOUSE_MEDIAN, 1.5, (1.0, 2.5))
    # The solve's start and Max profit's check read 0; the defensive variant's check reads past the budget.
    ticks = iter([0.0] * 2 + [plan_runtime.MODES_BUDGET_S + 1.0] * 10)
    monkeypatch.setattr(plan_runtime, "budget_clock", lambda: next(ticks))
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now + timedelta(seconds=CHECK_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    plan = controller.battery_shadow.snapshot()["plan"]
    assert plan["modes_skipped"] == [VARIANT_DEFENSIVE] and plan["defensive"]["status"] == "skipped"
    assert plan["defensive"]["inputs"] is not None and plan["defensive"]["plan"] is None
    assert VARIANT_DEFENSIVE not in controller.battery_shadow.plan.mode_plans


async def test_the_defensive_variant_survives_a_reload(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    site, controller, now = await _planned(hass, monkeypatch)
    _misses(controller, now, KIND_HOUSE_MEDIAN, 1.5, (1.0, 2.5))
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now + timedelta(seconds=CHECK_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    kept = controller.battery_shadow.plan.mode_plans[VARIANT_DEFENSIVE]
    assert await hass.config_entries.async_reload(site.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    reloaded = site_controller_for(hass, site.entry_id)
    assert reloaded is not None
    assert [s.action for s in reloaded.battery_shadow.plan.mode_plans[VARIANT_DEFENSIVE]] == [s.action for s in kept]


async def test_a_battery_without_a_size_is_planned_once_its_size_is_learnt_and_it_survives_a_reload(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, controller = await _site(hass, **{"sensor.sigen_plant_rated_energy_capacity": "unavailable"})
    now = dt_util.now()
    _give_prices(monkeypatch, _prices(now))
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    plan = controller.battery_shadow.plan
    assert plan.view is None and controller.battery_shadow.snapshot()["plan"]["reason"] == NO_CAPACITY
    # Three steady runs yesterday of a 10 kWh battery (round trip 0.9, 20 points in each hour-long run).
    first = bucket_start(now) - timedelta(days=1)
    kw = 10.0 * 0.4 / 0.9**0.5 / 1.0
    for run in range(3):
        for i in range(4):
            bucket = plan.actuals.open(first + timedelta(hours=run * 2) + BUCKET * i, price=None, cap_kw=None, ran=None)
            bucket.battery_kwh, bucket.covered_s = kw * 0.25 / 2, 900.0
            bucket.soc_start, bucket.soc_end = 20.0 + 5.0 * i, 25.0 + 5.0 * i
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(seconds=1))
    controller.battery_shadow.tick(now + timedelta(seconds=CHECK_S + 2))
    await hass.async_block_till_done(wait_background_tasks=True)

    assert plan.learned.capacity_kwh == pytest.approx(10.0, abs=0.1)
    snapshot = controller.battery_shadow.snapshot()["plan"]
    assert snapshot["learned"]["capacity_kwh"] == pytest.approx(10.0, abs=0.1)
    assert snapshot["status"] == "planned" and "capacity_learned" in snapshot["inputs"]["estimates"]
    assert snapshot["inputs"]["battery"]["usable_kwh"] == pytest.approx(10.0, abs=0.1)

    assert await hass.config_entries.async_reload(site.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    reloaded = site_controller_for(hass, site.entry_id)
    assert reloaded is not None and reloaded is not controller
    assert reloaded.battery_shadow.plan.learned.capacity_kwh == pytest.approx(10.0, abs=0.1)


async def test_the_day_is_held_against_its_perfect_plan_once_reviewed_and_again_with_the_next_days_prices(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.plan
    from custom_components.spotnav import time_zones
    from custom_components.spotnav.site import energy_statistics

    zone = time_zones.require_zone(controller.demand.tracker.tz)
    yesterday = now.astimezone(zone).date() - timedelta(days=1)
    start = datetime.combine(yesterday, datetime.min.time(), zone).astimezone(dt_util.UTC)
    end = start + timedelta(days=1)
    reads: list[str] = []

    async def statistics(_hass: Any, entity_id: str, first: datetime, last: datetime):
        reads.append(entity_id)
        return [(first + timedelta(minutes=5 * i), 31.0 if i < 12 else 20.0, 32.0) for i in range(288)], 5

    monkeypatch.setattr(energy_statistics, "async_mean_max_statistics", statistics)
    ahead: list[PriceSlot] = []
    monkeypatch.setattr(BatteryPlanShadow, "_prices_after", lambda self, day: list(ahead))
    # Yesterday: an idle battery at 44.6 %, 1 kW from the grid; cheap until 06:00, dear after.
    moment = start
    while moment < end:
        price = 20.0 if (moment - start) < timedelta(hours=6) else 300.0
        bucket = plan.actuals.open(moment, price=PriceSlot(moment, moment + BUCKET, price, price - 60), cap_kw=None, ran=None)
        bucket.import_kwh, bucket.covered_s = 0.25, 900.0
        bucket.soc_start = bucket.soc_end = 44.6
        bucket.ran_action = ACTION_SELF_CONSUME
        moment += BUCKET
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)
    # A battery SpotNav does not control: the day's modes are planned again closed loop first, under the best rule.
    [review] = plan.reviews
    assert review.replanned and review.modes_basis == "best" and review.facit is None
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(minutes=16))
    await hass.async_block_till_done(wait_background_tasks=True)

    [review] = plan.reviews
    assert review.facit is not None
    # The next day's prices are not held: the energy left is valued at the day's own end value, said to be.
    assert review.facit.basis == "day_median" and review.facit.end_value == pytest.approx(review.end_value)
    assert review.facit.saving is not None and review.facit.saving > 0
    assert review.facit.candidates["own"].share is not None
    assert review.cell_temperature is not None and review.cell_temperature.minutes_above == 60
    assert reads == ["sensor.sigen_plant_ess_average_cell_temperature"]
    stored = plan.as_dict()["reviews"][0]
    assert stored["facit"]["basis"] == "day_median" and stored["cell_temperature"]["max_c"] == 32.0

    # The next day's prices come: worked out again on their mean, once.
    ahead.extend(PriceSlot(end + timedelta(hours=h), end + timedelta(hours=h + 1), 400.0 + 200 * (h % 2), 440.0) for h in range(24))
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(minutes=32))
    await hass.async_block_till_done(wait_background_tasks=True)
    [review] = plan.reviews
    assert review.facit is not None and review.facit.basis == "next_day"
    assert review.facit.end_value == pytest.approx(500.0 * 0.9)
    # The day's own figures are valued the same way from then on.
    assert review.end_value == pytest.approx(review.facit.end_value)
    assert plan.as_dict()["reviews"][0]["end_value"] == pytest.approx(450.0)
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(minutes=48))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert len(reads) == 2


def _shadow_yesterday(plan: Any, now: datetime, zone: Any) -> date:
    """Yesterday measured on a battery another controller ran: idle at 44.6 %, 1 kW from the grid; cheap until 06:00,
    expensive after. The plan in force asked for a 0.5 kW grid charge at night, the modes' best plans for 2 kW."""
    yesterday = now.astimezone(zone).date() - timedelta(days=1)
    start = datetime.combine(yesterday, datetime.min.time(), zone).astimezone(dt_util.UTC)
    moment = start
    while moment < start + timedelta(days=1):
        night = (moment - start) < timedelta(hours=6)
        price = 20.0 if night else 300.0
        bucket = plan.actuals.open(moment, price=PriceSlot(moment, moment + BUCKET, price, price - 60), cap_kw=None, ran=None)
        bucket.import_kwh, bucket.covered_s = 0.25, 900.0
        bucket.soc_start = bucket.soc_end = 44.6
        bucket.ran_action, bucket.ran_kw = ("grid_charge", 0.5) if night else ("hold", 0.0)
        best = ("grid_charge", 2.0) if night else ("hold", 0.0)
        bucket.ran_modes = {MODE_BALANCED: best, MODE_MAX_PROFIT: best}
        plan.actuals.best.add(moment)
        moment += BUCKET
    return yesterday


async def test_a_day_that_cannot_be_planned_again_in_time_keeps_its_open_loop_review_on_the_best_plans(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.plan
    from custom_components.spotnav import time_zones

    monkeypatch.setattr(BatteryPlanShadow, "_prices_after", lambda self, day: [])
    monkeypatch.setattr(plan_runtime, "REPLAY_BUDGET_S", -1.0)
    _shadow_yesterday(plan, now, time_zones.require_zone(controller.demand.tracker.tz))
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)

    [review] = plan.reviews
    assert not review.replanned and review.modes_basis == "best"
    # SpotNav did not control the battery: the headline is the site's mode as its best plan ran, not the plan in force
    # under the fail-safe cap.
    assert review.plan == review.modes[MODE_BALANCED]
    assert review.saving == pytest.approx(review.mode_savings[MODE_BALANCED])
    # Tried once: the perfect plan follows on the open-loop runs, and the day is not planned again.
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(minutes=16))
    await hass.async_block_till_done(wait_background_tasks=True)
    [review] = plan.reviews
    assert review.facit is not None and not review.replanned


async def test_a_day_spotnav_controlled_and_the_battery_followed_is_reviewed_on_its_recorded_actions(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.plan
    from custom_components.spotnav import time_zones

    monkeypatch.setattr(BatteryPlanShadow, "_prices_after", lambda self, day: [])
    monkeypatch.setattr(BatteryPlanShadow, "_day_controlled", lambda self, day: True)
    _shadow_yesterday(plan, now, time_zones.require_zone(controller.demand.tracker.tz))
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)

    [review] = plan.reviews
    # No SoC error is known (no planned SoC recorded): the recorded actions are what the battery did with the plans.
    assert not review.replanned and review.facit is not None
    # In control the headline is the plan in force, under the cap control obeys.
    assert review.plan != review.modes[MODE_BALANCED]
    assert not plan.actuals.replayed


async def test_a_shadow_day_is_planned_again_from_its_own_soc_and_kept_over_a_reload(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, controller, now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.plan
    from custom_components.spotnav import time_zones

    monkeypatch.setattr(BatteryPlanShadow, "_prices_after", lambda self, day: [])
    calls: list[Any] = []
    original = hass.async_add_executor_job

    def counted(target: Any, *args: Any) -> Any:
        calls.append(getattr(target, "__name__", target))
        return original(target, *args)

    monkeypatch.setattr(hass, "async_add_executor_job", counted)
    yesterday = _shadow_yesterday(plan, now, time_zones.require_zone(controller.demand.tracker.tz))
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)

    [review] = plan.reviews
    assert review.day == yesterday and review.replanned
    # In the executor, an hour of plans at a time.
    assert calls.count("step") >= 23
    # The headline is the site's mode planned again (under the best rule: SpotNav did not control the battery), from
    # its own SoC: one full charge in the cheap night, not the recorded 2 kW asked for again every quarter hour.
    assert review.plan == review.modes[MODE_BALANCED]
    charges = [start for start, chosen in plan.actuals.replayed.items() if chosen[MODE_BALANCED][0] == "grid_charge"]
    assert 0 < len(charges) < 24
    assert len(plan.actuals.replayed) == 96
    # The perfect plan runs the modes as planned again.
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(minutes=16))
    await hass.async_block_till_done(wait_background_tasks=True)
    [review] = plan.reviews
    assert review.facit is not None and review.replanned
    stored = plan.as_dict()
    assert stored["reviews"][0]["replanned"] is True and len(stored["actuals"]["replayed"]) == 96


# ------------------------------------------------------------------------------------------------ the demand variant


def _cheap_hour_ceilings(controller: Any, now: datetime, kw: float = 1.0, price: float = 4500.0) -> dict:
    """A soft ceiling of [kw] at [price] öre per kW in the first eight (cheap) hours, as the site's would be."""
    first = hour_start(now, controller.demand.tracker.tz)
    return {first + timedelta(hours=i): (kw, price) for i in range(8)}


async def test_without_a_priced_part_there_is_no_demand_variant(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    _site_entry, controller, _now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.snapshot()["plan"]
    assert plan["demand"] == {"status": "not_needed", "plan": None}
    assert VARIANT_DEMAND not in controller.battery_shadow.plan.mode_plans


async def test_a_priced_ceiling_plans_the_demand_variant_beside_the_plan_in_force_and_logs_its_shaves(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _service_calls(hass)
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    shadow = controller.battery_shadow.plan
    # Planned again at the same moment without and then with the ceiling (both keep the running slot's action).
    await shadow.async_plan(now, TRIGGER_INPUTS)
    before = shadow.snapshot()["plan"]
    logged: list[tuple[str, dict]] = []
    monkeypatch.setattr(controller, "_log_target", lambda charger, action, budget=None, **fields: logged.append((action, fields)))
    monkeypatch.setattr(plan_runtime, "site_ceilings", lambda site: _cheap_hour_ceilings(controller, now))
    await shadow.async_plan(now, TRIGGER_INPUTS)
    plan = shadow.snapshot()
    # The plan in force is exactly the one without the demand charge: only the variant prices it.
    assert plan["plan"] == before
    demand = plan["demand"]
    assert demand["status"] == "planned"
    actions = [slot["action"] for slot in demand["plan"]["slots"]]
    # The house's 1.5 kW is above the 1 kW ceiling in the cheap hours (the first 31 slots from 08:21 UTC): the variant
    # shaves there and charges nowhere.
    assert ACTION_SHAVE in actions[:31] and "grid_charge" not in actions[:31]
    assert all(slot["grid_kw"] <= 1.0 + 1e-6 for slot in demand["plan"]["slots"][:31])
    # Held under the ceiling throughout, it adds nothing to the demand charge (the field is left out at 0).
    assert demand["plan"].get("demand", 0.0) == 0.0
    assert any(reason["code"] == "shave_peak" for slot in demand["plan"]["slots"] for reason in slot["reasons"])
    assert VARIANT_DEMAND in shadow.mode_plans and shadow.plan is not shadow.mode_plans[VARIANT_DEMAND]
    [(action, fields)] = [item for item in logged if item[0] == "battery_shave"]
    assert fields["slots"] and fields["slots"][0][1] == pytest.approx(0.5, abs=0.01)
    # The same shaves planned again are not logged again.
    await shadow.async_plan(now, TRIGGER_INPUTS)
    assert len([item for item in logged if item[0] == "battery_shave"]) == 1
    # The next quarter hour records what the variant planned for it, and nothing is written to the battery.
    later = bucket_start(now) + BUCKET + timedelta(seconds=1)
    controller.battery_shadow.tick(later)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert VARIANT_DEMAND in shadow.actuals.buckets[bucket_start(later)].ran_modes
    assert [call for call in calls if call.data.get("domain") not in ("system_log", "logger")] == []


async def test_the_power_level_caps_the_variants_hours(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> None:
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    first = hour_start(now, controller.demand.tracker.tz)
    monkeypatch.setattr(
        plan_runtime, "site_hour_caps", lambda hass, site, now: {first + timedelta(hours=i): 1.0 for i in range(8)}
    )
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now + timedelta(seconds=CHECK_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    plan = controller.battery_shadow.snapshot()["plan"]
    assert plan["demand"]["status"] == "planned"
    # The house's 1.5 kW from the grid in the plan in force; held under the level's 1 kW by the battery in the variant.
    # (The first slot starts now, 08:21 UTC: the eight hours from 08:00 are its first 31 slots.)
    assert max(slot["grid_kw"] for slot in plan["plan"]["slots"][:31]) == pytest.approx(1.5)
    assert all(slot["grid_kw"] <= 1.0 + 1e-6 for slot in plan["demand"]["plan"]["slots"][:31])


async def test_the_demand_variant_is_skipped_when_the_modes_took_too_long(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _site_entry, controller, now = await _planned(hass, monkeypatch)
    monkeypatch.setattr(plan_runtime, "site_ceilings", lambda site: _cheap_hour_ceilings(controller, now))
    ticks = iter([0.0] * 2 + [plan_runtime.MODES_BUDGET_S + 1.0] * 10)
    monkeypatch.setattr(plan_runtime, "budget_clock", lambda: next(ticks))
    _house_forecast(controller, now)
    controller.battery_shadow.tick(now + timedelta(seconds=CHECK_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    plan = controller.battery_shadow.snapshot()["plan"]
    assert VARIANT_DEMAND in plan["modes_skipped"] and plan["demand"] == {"status": "skipped", "plan": None}


async def test_the_hard_cap_per_hour_follows_the_power_level_in_its_hours(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spotnav.planning.auto_settings import PowerLevel
    from custom_components.spotnav.pricing import price_source
    from custom_components.spotnav.site.import_target import held_level_kw

    _site_entry, controller, now = await _planned(hass, monkeypatch)
    # No import target and no power level: nothing holds any hour.
    assert plan_runtime.site_hour_caps(hass, controller, now) == {}
    monkeypatch.setattr(price_source, "site_power_level", lambda hass, entry_id: PowerLevel(level_kw=6.0))
    caps = plan_runtime.site_hour_caps(hass, controller, now)
    assert len(caps) == plan_runtime.HOUR_CAPS_H
    assert all(kw == pytest.approx(held_level_kw(6.0)) for kw in caps.values())
    assert min(caps) == hour_start(now, controller.demand.tracker.tz)


# --- a cold battery ------------------------------------------------------------------------------------------------


def _heater_rows(state: str = "off") -> tuple[dict[str, Any], ...]:
    """The `sigen` integration's preheating switch (enabled) and its schedule entities (disabled, as by default)."""
    def row(entity_id: str, key: str, value: str | None, disabled: bool) -> dict[str, Any]:
        return {"entity_id": entity_id, "unique_id": f"ENTRY_sigen_plant_{key}", "device": "battery", "state": value,
                "unit": None, "device_class": None, "disabled": disabled}

    rows = [row("switch.sigen_plant_ess_preheating_enable", "plant_ess_preheating_enable", state, False),
            row("select.sigen_plant_ess_preheating_mode", "plant_ess_preheating_mode", None, True),
            row("switch.sigen_plant_ess_preheating_advance_enable", "plant_ess_preheating_advance_enable", None, True)]
    for n in (1, 2):
        for field in ("start_time", "end_time", "target_power"):
            key = f"plant_ess_preheating_tou_{n}_{field}"
            rows.append(row(f"number.sigen_{key}", key, None, True))
    return tuple(rows)


async def test_cold_cells_leave_the_plan_in_force_as_it_was_and_the_derate_and_preheating_are_only_shown_and_logged(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _service_calls(hass)
    cells = "sensor.sigen_plant_ess_average_cell_temperature"
    # Nearly empty before a dear evening: the cheap hours charge it.
    _entry, controller = await _site(hass, extra=_heater_rows(), **{
        cells: "20.0", "sensor.sigen_plant_battery_state_of_charge": "12",
    })
    now = dt_util.now()
    _give_prices(monkeypatch, _prices(now))
    _house_forecast(controller, now)
    # The plant's own import limit guards the fuse (the owner's Sigenergy): no cap of the gate's kind.
    monkeypatch.setattr(controller.battery_control, "plan_grid_charge_cap", lambda _now: (None, "import_limit"))
    logged: list[tuple[str, dict]] = []
    monkeypatch.setattr(controller, "_log_target", lambda charger, action, budget=None, **fields: logged.append((action, fields)))
    controller.battery_shadow.tick(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    shadow = controller.battery_shadow.plan
    # Planned again at the same moment, so both plans keep the running slot alike.
    await shadow.async_plan(now, TRIGGER_INPUTS)
    warm = shadow.snapshot()
    assert warm["preheat"] == {"request": None, "derate": None}
    assert not [item for item in logged if item[0] == "battery_preheat"]
    keys = shadow.memory.inputs_key

    hass.states.async_set(cells, "2.0", {"unit_of_measurement": "°C"})
    controller.battery_shadow.tick(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert shadow.memory.inputs_key == keys, "cold cells are no input of the plan in force: no plan again for them"
    await shadow.async_plan(now, TRIGGER_INPUTS)
    cold = shadow.snapshot()
    # The plan in force, its inputs' charge power and what control runs are exactly as with warm cells.
    assert cold["plan"] == warm["plan"] and cold["modes"] == warm["modes"]
    assert cold["inputs"]["battery"]["max_charge_kw"] == 13.2 and cold["inputs"]["battery"]["cell_temperature_c"] == 2.0
    charging = [slot for slot in shadow.plan if slot.battery_kw >= 0.1]
    assert charging and max(slot.battery_kw for slot in charging) > 13.2 * 0.2
    derate = cold["preheat"]["derate"]
    assert derate["derate"] == 0.2 and derate["derated_max_kw"] == pytest.approx(2.64) and derate["short_kwh"] > 0
    assert all(row[3] == pytest.approx(2.64) and row[2] > row[3] for row in derate["slots"])
    preheat = cold["preheat"]["request"]
    assert preheat is not None and preheat["written"] is False and preheat["field_tested"] is False
    first = preheat["slots"][0]
    assert first["start"] == min(slot.start for slot in charging).isoformat()
    assert [write["register"] for write in preheat["writes"][:6]] == [50000, 50001, 50002, 50003, 50005, 50007]
    assert preheat["writes"][1]["value"] == "Manual" and preheat["writes"][5]["value"] == first["power_kw"]
    assert "mode" in preheat["missing"], "the schedule's entities are disabled by default"
    [(action, fields)] = [item for item in logged if item[0] == "battery_preheat"]
    assert fields["would_write"] is True and fields["written"] is False and fields["derate"] == 0.2
    assert fields["slots"][0][0] == first["start"] and fields["short_kwh"] == derate["short_kwh"]
    # The same planned again is not logged again; nothing is written to any device.
    await shadow.async_plan(now, TRIGGER_INPUTS)
    assert len([item for item in logged if item[0] == "battery_preheat"]) == 1
    assert [call for call in calls if call.data.get("domain") not in ("system_log", "logger")] == []


async def test_each_quarter_hour_feeds_the_round_trip_and_the_plan_uses_it_once_learnt(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    site, controller, now = await _planned(hass, monkeypatch)
    plan = controller.battery_shadow.plan
    plan._quarter = None
    controller.battery_shadow.tick(now + timedelta(seconds=1))
    await hass.async_block_till_done(wait_background_tasks=True)

    round_trip = plan.learned.round_trip
    assert round_trip.anchor is not None and round_trip.anchor.soc == 44.6
    diagnostics = (await async_get_config_entry_diagnostics(hass, site))["battery"]["plan"]
    assert diagnostics["learned"]["round_trip"]["efficiency"] is None
    assert diagnostics["inputs"]["battery"]["round_trip_efficiency"] == 0.90

    round_trip.efficiency = 0.83
    controller.battery_shadow.tick(now + timedelta(seconds=CHECK_S + 2))
    await hass.async_block_till_done(wait_background_tasks=True)

    # Sigenergy's battery power is read at the battery (DC): the plan takes the round trip on the AC side, with the
    # assumed conversion loss until one is learnt.
    assert plan.inputs["battery"]["round_trip_efficiency"] == round(0.83 * 0.95 / 1.03, 3)
    assert EST_ROUND_TRIP not in plan.inputs["estimates"]


async def test_the_plan_takes_the_cap_a_real_control_obeys_without_touching_the_executor(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spotnav.battery import gate

    _entry, controller = await _site(hass)
    now = dt_util.now()
    control = controller.battery_control
    options = control.options()
    assert control.executor is not None, "the guard below needs the executor"

    def _no_use_phases(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the planner must not change the executor")

    monkeypatch.setattr(control.executor, "use_phases", _no_use_phases)
    phased = control.executor.control.phased
    expected, _caps = control._charge_limits(now, options, phased=phased)
    if expected is not None and expected < gate.MIN_RATE_KW:
        expected = 0.0

    cap, rule = control.plan_grid_charge_cap(now)

    assert cap == expected and rule
    assert controller.battery_shadow.plan._grid_cap(now)[0] == expected


async def test_a_plan_is_made_under_the_cap_and_a_changed_cap_changes_the_trigger(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _entry, controller = await _site(hass)
    now = dt_util.now()
    _give_prices(monkeypatch, _prices(now))
    _house_forecast(controller, now)
    shadow = controller.battery_shadow.plan
    answer: list[tuple[float | None, str]] = [(2.0, "learned")]
    monkeypatch.setattr(controller.battery_control, "plan_grid_charge_cap", lambda _now: answer[0])
    controller.battery_shadow.tick(now)
    await hass.async_block_till_done(wait_background_tasks=True)
    seen: list[Any] = []
    real = plan_runtime._solve

    def spy(*args: Any, **kwargs: Any) -> Any:
        seen.append(kwargs.get("grid_charge_cap_kw", "missing"))
        return real(*args, **kwargs)

    monkeypatch.setattr(plan_runtime, "_solve", spy)

    await shadow.async_plan(now, TRIGGER_INPUTS)
    assert seen == [2.0] and shadow.grid_cap["cap_kw"] == 2.0
    before = shadow._keys(now, shadow._facts)["inputs_key"]
    answer[0] = (1.0, "learned")
    assert shadow._keys(now, shadow._facts)["inputs_key"] != before, "a lower cap plans again at once"
    answer[0] = (0.0, "conservative")
    await shadow.async_plan(now, TRIGGER_INPUTS)
    assert seen == [2.0, 0.0] and shadow.grid_cap["rule"] == "conservative"
    assert shadow.inputs["grid_charge_cap"] == shadow.grid_cap


async def test_the_get_plan_answer_has_the_battery_lane_and_what_the_cap_held_back(hass: HomeAssistant) -> None:
    from custom_components.spotnav.api.plan import _battery

    _entry, controller = await _site(hass)
    controller.battery_shadow.tick(dt_util.now())
    await hass.async_block_till_done(wait_background_tasks=True)
    lane = _battery(controller)
    assert lane is not None and lane.id == controller.battery_shadow.facts.battery_entity_id
    assert lane.grid_held_kwh is None
    controller.battery_shadow.plan.grid_cap = {"cap_kw": 0.0, "rule": "conservative", "held_kwh": 1.5, "held_from": None}
    assert _battery(controller).grid_held_kwh == 1.5


# --- the cars' windows: a car known to be unplugged plans nothing ---------------------------------------------------


def _charger(connected: bool | None, start: datetime) -> SimpleNamespace:
    """A charger whose installed plan has one 5 kW window from `start`, and whose adapter says `connected`."""
    plan = SimpleNamespace(power_kw=5.0, amps=16, phases=3, windows=[(start, start + timedelta(hours=5))])
    return SimpleNamespace(plan=plan, adapter=SimpleNamespace(vehicle_connected=lambda: connected))


@pytest.mark.parametrize(
    ("connected", "counted"),
    [(False, False), (None, True), (True, True)],
    ids=["unplugged_leaves_its_windows_out", "unknown_keeps_them", "plugged_keeps_them"],
)
def test_a_charger_whose_car_is_known_unplugged_adds_no_windows(
    monkeypatch: pytest.MonkeyPatch, connected: bool | None, counted: bool
) -> None:
    from custom_components.spotnav import runtime
    from custom_components.spotnav.const import CONF_CHARGER_ENTRY_IDS

    start = datetime(2026, 12, 22, 0, tzinfo=dt_util.UTC)
    chargers = {"zappi": _charger(connected, start), "other": _charger(True, start + timedelta(hours=1))}
    monkeypatch.setattr(runtime, "controller_for", lambda _hass, entry_id: chargers.get(entry_id))
    site = SimpleNamespace(config={CONF_CHARGER_ENTRY_IDS: ["zappi", "other", "gone"]})
    found = plan_runtime.site_car_windows(None, site)  # type: ignore[arg-type]
    other = (start + timedelta(hours=1), start + timedelta(hours=6), 5.0)
    assert found == ([(start, start + timedelta(hours=5), 5.0)] if counted else []) + [other]
    # `exclude` still leaves a named charger out, whatever its plug.
    assert plan_runtime.site_car_windows(None, site, exclude="other") == found[:-1]  # type: ignore[arg-type]
    # A charger without a readable adapter (or none at all) keeps its windows: the safe side.
    assert plan_runtime.car_known_unplugged(SimpleNamespace(plan=None)) is False
    assert plan_runtime.car_known_unplugged(SimpleNamespace(adapter=SimpleNamespace())) is False


def test_a_charger_whose_plan_is_done_for_the_plug_in_adds_no_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The car stopped taking the plan's charge by itself and the plan is done for the plug-in (`car_ended_done`): its
    windows reserve nothing in the battery plan. Once that reads `None` again (the car draws, a level shows room, a
    person's Start), they are back."""
    from custom_components.spotnav import runtime
    from custom_components.spotnav.const import CONF_CHARGER_ENTRY_IDS

    start = datetime(2026, 12, 22, 0, tzinfo=dt_util.UTC)
    zappi = _charger(True, start)
    zappi.car_ended_done = {"until": start + timedelta(hours=12)}
    monkeypatch.setattr(runtime, "controller_for", lambda _hass, entry_id: zappi if entry_id == "zappi" else None)
    site = SimpleNamespace(config={CONF_CHARGER_ENTRY_IDS: ["zappi"]})
    assert plan_runtime.site_car_windows(None, site) == []  # type: ignore[arg-type]
    zappi.car_ended_done = None
    assert plan_runtime.site_car_windows(None, site) == [(start, start + timedelta(hours=5), 5.0)]  # type: ignore[arg-type]
    # A charger that cannot say is not done: the safe side.
    assert plan_runtime.car_plan_done(SimpleNamespace()) is False


async def test_a_car_plugged_in_or_out_changes_the_battery_plan_s_inputs(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The plug changes the windows, and so the plan's `inputs_key`: the next check (within `CHECK_S`) plans again."""
    from custom_components.spotnav import runtime
    from custom_components.spotnav.const import CONF_CHARGER_ENTRY_IDS

    _site_entry, controller, now = await _planned(hass, monkeypatch)
    shadow = controller.battery_shadow.plan
    plug: list[bool | None] = [False]
    charger = _charger(None, now + timedelta(hours=2))
    charger.adapter.vehicle_connected = lambda: plug[0]
    monkeypatch.setattr(runtime, "controller_for", lambda _hass, entry_id: charger if entry_id == "car" else None)
    monkeypatch.setitem(controller.config, CONF_CHARGER_ENTRY_IDS, ["car"])
    assert shadow._car_windows() == []
    assert shadow._keys(now, shadow._facts)["inputs_key"] == shadow.memory.inputs_key, "unplugged: nothing new"
    runs = shadow.runs
    plug[0] = True
    assert len(shadow._car_windows()) == 1
    assert shadow._keys(now, shadow._facts)["inputs_key"] != shadow.memory.inputs_key
    controller.battery_shadow.tick(now + timedelta(seconds=CHECK_S + 1))
    await hass.async_block_till_done(wait_background_tasks=True)
    assert shadow.runs == runs + 1 and shadow.trigger == TRIGGER_INPUTS
