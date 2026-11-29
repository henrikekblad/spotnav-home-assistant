"""An all-in buy price is never a sell price: on such a price, without the supplier's own export rates or a fixed
price for sold power, what a sold kWh earns is unknown, the battery never sells and nothing is counted as earned."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav.battery import plan as plan_module
from custom_components.spotnav.battery.export_curtail import curtails
from custom_components.spotnav.battery.hindsight import measured_slot
from custom_components.spotnav.battery.plan import plan_battery, plan_mode
from custom_components.spotnav.battery.plan_model import (
    ACTION_EXPORT_DISCHARGE,
    ACTION_SELF_CONSUME,
    MODE_DEFS,
    BatteryParams,
    PlanRequest,
    PlanSlot,
)
from custom_components.spotnav.battery.plan_shadow import (
    BUCKET,
    EST_SELL_UNKNOWN,
    Bucket,
    PlannedSlot,
    PriceSlot,
    bucket_start,
    build_slots,
    price_slots,
    review_day,
)
from custom_components.spotnav.battery.stored_value import StoredValue
from custom_components.spotnav.planning.planner import FiscalChoice
from custom_components.spotnav.pricing.export_rates import ExportRates
from custom_components.spotnav.pricing.price_source import site_price_source
from custom_components.spotnav.runtime import domain_data
from custom_components.spotnav.site.energy_flow import EnergyHour
from custom_components.spotnav.site.house_period import slot_prices
from custom_components.spotnav.site.house_view import hour_prices as house_hour_prices
from custom_components.spotnav.site.plan_view import PriceHour, hour_prices as plan_hour_prices
from custom_components.spotnav.year_review.compute import price_day_of

from .test_battery_runtime import _site
from .test_price_device import add_price

pytestmark = pytest.mark.usefixtures("offline_relay")

UTC = timezone.utc
HOUR = timedelta(hours=1)
T0 = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
OFF = {"enabled": False, "value": None}
BATTERY = BatteryParams(usable_kwh=10, max_charge_kw=5, max_discharge_kw=5, min_soc_pct=10, round_trip_efficiency=0.9)
ALL_IN = FiscalChoice(spot_price=False)


async def _source(hass: HomeAssistant, area: str, *, sensor: str | None = None, **fees: Any) -> Any:
    site, controller = await _site(hass)
    price = await add_price(hass, area=area, **fees)
    if sensor is not None:
        await domain_data(hass).price_store.async_set_price_sensor(area, sensor)
    source = site_price_source(hass, site.entry_id)
    assert source is not None and source.entry_id == price.entry_id and source.fiscal is not None
    return source, controller


# ------------------------------------------------------------------ the rule


@pytest.mark.parametrize("area", ["DE-TIBBER", "SE-TIBBER", "NL-ZONNEPLAN", "NL-EASYENERGY", "ES-PVPC", "GB-C"])
async def test_an_area_whose_price_includes_anything_has_no_sell_price(hass: HomeAssistant, area: str) -> None:
    source, controller = await _source(
        hass, area, vat=OFF, tax=OFF, transfer=OFF, sell_adjustment={"enabled": True, "value": 4.0}
    )
    # What a sold kWh earns beyond a price that is no spot price is not enough to know it.
    assert source.fiscal.sell_minor_per_kwh(0.40) is None
    assert controller.battery_shadow.plan.may_sell(T0) is False


async def test_the_fixed_price_for_sold_power_makes_the_sell_price_known(hass: HomeAssistant) -> None:
    source, controller = await _source(
        hass, "DE-TIBBER", vat=OFF, tax=OFF, transfer=OFF, sell_fixed={"enabled": True, "value": 8.1}
    )
    assert source.fiscal.sell_minor_per_kwh(0.40) == 8.1
    assert controller.battery_shadow.plan.may_sell(T0) is True


async def test_a_picked_sensor_without_vat_on_top_is_all_in_and_one_with_vat_is_a_spot_price(
    hass: HomeAssistant,
) -> None:
    source, _controller = await _source(hass, "NL", sensor="sensor.frank", vat=OFF, tax=OFF, transfer=OFF)
    assert source.fiscal.sell_minor_per_kwh(0.30) is None
    with_vat = replace(source, overrides=replace(source.overrides, vat=replace(source.overrides.vat, enabled=True)))
    assert with_vat.fiscal.sell_minor_per_kwh(0.30) == pytest.approx(30.0)
    # The same fees without a picked sensor: the area's own spot price, as before.
    assert replace(source, price_sensor=False).fiscal.sell_minor_per_kwh(0.30) == pytest.approx(30.0)


async def test_an_ordinary_spot_area_sells_at_spot_plus_its_figure_as_before(hass: HomeAssistant) -> None:
    source, controller = await _source(hass, "SE4", sell_adjustment={"enabled": True, "value": 5.0})
    assert source.fiscal.sell_minor_per_kwh(0.50) == pytest.approx(55.0)
    assert controller.battery_shadow.plan.may_sell(T0) is True


def test_export_rates_cover_only_some_slots_and_the_rest_stay_unknown() -> None:
    half = timedelta(minutes=30)
    rows = [(T0 + half * i, T0 + half * (i + 1), 0.30) for i in range(4)]
    slots = price_slots(rows, ALL_IN, ExportRates({T0: 15.0, T0 + half: -2.0}))
    assert [slot.shown_sell for slot in slots] == [15.0, -2.0, None, None]
    assert [slot.sell for slot in slots] == [15.0, -2.0, 0.0, 0.0]
    assert [slot.buy for slot in slots] == pytest.approx([30.0] * 4)
    fixed = price_slots(rows, replace(ALL_IN, sell_fixed_minor_per_kwh=8.0), ExportRates({T0: 15.0}))
    assert [slot.shown_sell for slot in fixed] == [15.0, 8.0, 8.0, 8.0]


# ------------------------------------------------------------------ the plan


def _prices(fiscal: FiscalChoice, spots: list[float], export: ExportRates | None = None) -> list[PriceSlot]:
    return price_slots([(T0 + HOUR * i, T0 + HOUR * (i + 1), spot) for i, spot in enumerate(spots)], fiscal, export)


def _request(prices: list[PriceSlot], *, house: float = 0.3, sun: float = 0.0, soc: float = 90.0) -> PlanRequest:
    slots, estimates = build_slots(
        T0, prices, {price.start: house for price in prices}, {price.start: sun * 1000 for price in prices}, [], 11.0, "UTC"
    )
    assert (EST_SELL_UNKNOWN in estimates) is any(not price.sell_known for price in prices)
    return PlanRequest(slots=slots, battery=BATTERY, soc_now_pct=soc)


def _sells(plan: Any) -> list[bool]:
    return [decision.action == ACTION_EXPORT_DISCHARGE for decision in plan.plan.decisions]


#: A spread a battery always sells into at its retail price, with a negative price later that asks for room.
SPOTS = [0.30, 0.30, 6.00, 6.00, 0.30, -0.50, -0.50, 0.30]


@pytest.mark.parametrize("numpy", [True, False])
@pytest.mark.parametrize("mode", sorted(MODE_DEFS))
def test_the_battery_never_sells_where_the_sell_price_is_unknown_in_any_mode(
    monkeypatch: pytest.MonkeyPatch, mode: str, numpy: bool
) -> None:
    if not numpy:
        monkeypatch.setattr(plan_module, "_numpy", lambda: None)
    for soc in (10.0, 55.0, 100.0):
        for sun in (0.0, 4.0):
            request = _request(_prices(ALL_IN, SPOTS), sun=sun, soc=soc)
            kept = plan_mode(
                request, MODE_DEFS[mode], 1.0, sell_margin=1.0, keep=(ACTION_EXPORT_DISCHARGE, -5.0), keep_min_gain=1e9
            )
            for plan in (plan_mode(request, MODE_DEFS[mode], 1.0, sell_margin=1.0), kept):
                assert not any(_sells(plan))
                # Nor by another name: no discharge beyond the house's own deficit.
                for slot, decision in zip(request.slots, plan.plan.decisions):
                    assert decision.battery_kw >= -max(0.0, slot.net_kw) - 1e-6
    if mode == "max_profit":
        # The same prices as spot: the plan sells, so the prices do tempt it.
        assert any(_sells(plan_mode(_request(_prices(FiscalChoice(), SPOTS)), MODE_DEFS[mode], 1.0)))


@pytest.mark.parametrize("numpy", [True, False])
def test_the_battery_sells_only_in_the_slots_the_export_rates_cover(
    monkeypatch: pytest.MonkeyPatch, numpy: bool
) -> None:
    if not numpy:
        monkeypatch.setattr(plan_module, "_numpy", lambda: None)
    half = timedelta(minutes=30)
    export = ExportRates({T0 + HOUR * 3: 600.0, T0 + HOUR * 3 + half: 600.0})
    plan = plan_mode(_request(_prices(ALL_IN, [0.30] * 6, export)), MODE_DEFS["max_profit"], 1.0)
    assert _sells(plan) == [False, False, False, True, False, False]


@pytest.mark.parametrize("house_first", [False, True])
def test_the_stored_energy_is_valued_the_same_with_numpy_where_only_some_slots_may_sell(
    monkeypatch: pytest.MonkeyPatch, house_first: bool
) -> None:
    """A sale that is not open must be out of the value of stored energy too, not only out of the plan's own steps."""
    half = timedelta(minutes=30)
    export = ExportRates({T0 + HOUR * 2: 90.0, T0 + HOUR * 2 + half: 90.0})
    # An unknown slot whose sell price a plan must not read: high, so that a sale valued there would show.
    slots = tuple(
        slot if slot.sell_known else replace(slot, sell=500.0)
        for slot in _request(_prices(ALL_IN, [0.30] * 6, export)).slots
    )
    request = PlanRequest(
        slots=slots, battery=BATTERY, soc_now_pct=90.0, allow_export_discharge=True, export_reserve=house_first
    )
    with_numpy = plan_battery(request)
    grid = plan_module._Grid(BATTERY, request.soc_steps)
    reserves = plan_module._reserves(request)
    values = plan_module._values_to_go(request, 0.0, grid, reserves)
    monkeypatch.setattr(plan_module, "_numpy", lambda: None)
    assert values == plan_module._values_to_go(request, 0.0, grid, reserves)
    assert with_numpy == plan_battery(request)


def test_the_sun_is_stored_first_where_the_sell_price_is_unknown() -> None:
    request = _request(_prices(ALL_IN, [0.30] * 6), sun=2.0, soc=10.0)
    plan = plan_mode(request, MODE_DEFS["max_profit"], 1.4)
    assert plan.plan.decisions[0].battery_kw == pytest.approx(1.7)
    assert plan.plan.decisions[0].cost == 0.0


def test_an_ordinary_spot_plan_is_the_plan_of_before() -> None:
    """The slots built with and without the new field are one and the same plan."""
    request = _request(_prices(FiscalChoice(sell_adjustment_minor_per_kwh=5.0), SPOTS), sun=2.0, soc=50.0)
    bare = replace(
        request,
        slots=tuple(
            PlanSlot(s.start, s.end, s.buy, spot * 100 + 5.0, s.house_kw, s.solar_kw, import_cap_kw=s.import_cap_kw,
                     export_cap_kw=s.export_cap_kw)
            for s, spot in zip(request.slots, SPOTS)
        ),
    )
    assert plan_battery(request) == plan_battery(bare)


# ------------------------------------------------------------------ the live control


async def test_the_control_never_runs_a_sale_whose_price_is_unknown(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sale in a plan from before (restored, or made on other fees) is left to self-consumption at the next look."""
    site, controller = await _site(hass)
    price = await add_price(
        hass, area="DE-TIBBER", vat=OFF, tax=OFF, transfer=OFF, sell_fixed={"enabled": True, "value": 60.0}
    )
    plan = controller.battery_shadow.plan
    start = bucket_start(T0)
    plan.plan = (PlannedSlot(start, start + BUCKET, ACTION_EXPORT_DISCHARGE, -3.0, 40.0),)
    control = controller.battery_control
    assert control._plan_now(T0) == (ACTION_EXPORT_DISCHARGE, 3.0, start + BUCKET)

    hass.config_entries.async_update_entry(price, data={**price.data, "sell_fixed": {"enabled": False, "value": 60.0}})
    assert control._plan_now(T0) == (ACTION_SELF_CONSUME, 0.0, start + BUCKET)
    # Every reader of the running slot goes through it: what control would run and the export limit's own look.
    assert control._merged_slot(T0)[0] == ACTION_SELF_CONSUME
    assert control.export._plan_sells(T0) is False

    # The supplier's export rates for the running quarter hour make it known again, and only then.
    monkeypatch.setattr(type(plan), "_export_rates", lambda self, source, provisional=False: ExportRates({start: 20.0}))
    assert plan.may_sell(T0) is True and plan.may_sell(T0 + HOUR) is False


async def test_the_export_limit_does_nothing_without_a_known_sell_price(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch
) -> None:
    _site_entry, controller = await _site(hass)
    plan = controller.battery_shadow.plan
    quarter = bucket_start(T0)
    unknown = PriceSlot(quarter, quarter + BUCKET, -20.0, 0.0, False)
    monkeypatch.setattr(type(plan), "_read_prices", lambda self, now: ("DE-TIBBER", [unknown]))
    assert plan.sell_at(T0) is None and curtails(plan.sell_at(T0)) is False


async def test_a_running_curtail_is_not_bridged_into_an_unknown_price(hass: HomeAssistant) -> None:
    from types import SimpleNamespace

    from custom_components.spotnav.battery.export_gate import ExportGate
    from custom_components.spotnav.battery.export_shell import ExportShell

    sell: dict[str, float | None] = {"now": 5.0}
    shell = ExportShell.__new__(ExportShell)
    shell.c = SimpleNamespace(_sell_now=lambda now: sell["now"], _plan_now=lambda now: None, executor=None)
    shell.gate = ExportGate(last_negative_at=T0)
    shell.gate._bridge_for, shell.gate._bridge = T0, True
    shell.waiting = None
    executor: Any = SimpleNamespace(state=SimpleNamespace(phase="active"))
    assert shell._action(T0 + BUCKET, executor, "k") == "curtail_export"
    sell["now"] = None
    assert shell._action(T0 + BUCKET, executor, "k") == ACTION_SELF_CONSUME


# ------------------------------------------------------------------ what is counted and shown


def _bucket(index: int, sell: float | None, **energy: float) -> Bucket:
    return Bucket(
        start=T0 + BUCKET * index, buy=30.0, sell=sell, covered_s=900.0, soc_start=50.0, soc_end=50.0, **energy
    )


def test_a_day_with_no_known_sell_price_is_reviewed_with_its_exports_at_nothing() -> None:
    quarters = [_bucket(index, None, export_kwh=0.5) for index in range(8)]
    review = review_day(T0.date(), quarters, BATTERY, "UTC", T0 + timedelta(days=1))
    assert review is not None and review.covered == 8
    assert review.actual.cost == 0.0 and review.no_battery_cost == 0.0 and review.curtail_kwh == 0.0
    assert measured_slot(quarters[0]).sell_known is False
    # A quarter hour as b9 stored it, with a sell price, is read as it was, and the new one after a restart too.
    b9 = [T0.isoformat(), 30.0, 30.0, None, 0.0, 0.5, 0.0, 0.0, 900.0, 50.0, 50.0, None, None, None, None, None, None, 0.0]
    again = Bucket.from_row(b9)
    assert again is not None and again.sell == 30.0 and measured_slot(again).sell_known is True
    assert Bucket.from_row(quarters[0].as_row()) == quarters[0]
    assert review_day(T0.date(), [again], BATTERY, "UTC", T0 + timedelta(days=1)).actual.cost == pytest.approx(-15.0)


def test_energy_sold_at_an_unknown_price_earns_nothing() -> None:
    stored = StoredValue()
    stored.run([_bucket(0, None, export_kwh=1.0), _bucket(1, None, export_kwh=1.0, battery_kwh=-1.0)], "UTC", 10.0)
    money = stored.days[T0.date()]
    assert money.quarters == 2 and money.sold == 0.0 and money.arbitrage <= 0.0


def test_the_card_and_the_app_are_shown_no_sell_price() -> None:
    quarter = [PriceSlot(T0 + BUCKET * i, T0 + BUCKET * (i + 1), 30.0, 0.0 if i == 3 else 8.0, i != 3) for i in range(8)]
    assert house_hour_prices(quarter, (), "UTC") == {T0: (30.0, None), T0 + HOUR: (30.0, 8.0)}
    assert house_hour_prices((), [_bucket(0, None)], "UTC") == {T0: (30.0, None)}
    hours = [PriceHour(s.start, s.end, s.buy, s.shown_sell) for s in quarter]
    assert plan_hour_prices(hours, [T0, T0 + HOUR]) == {T0: (30.0, None), T0 + HOUR: (30.0, 8.0)}
    assert slot_prices(EnergyHour(start=T0, grid_in=1.0, grid_out=1.0), quarter) == (30.0, None)
    # The year's review claims nothing for an hour with an unknown sell price.
    assert price_day_of(T0.date(), quarter, UTC).sells == (None, 8.0)
