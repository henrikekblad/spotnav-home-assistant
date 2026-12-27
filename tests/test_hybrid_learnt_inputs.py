"""Hybrid on the site's learnt figures: the corrected sun with its own trust, and the house's learnt load per hour.

Three layers, each pinned where it lives:

* the pure core (`planning/hybrid_plan.py`): `forecast_credit` reckons an hour with the house's load of that hour
  and with the flat baseline where it knows none, and the trust that goes with a corrected forecast;
* the glue (`hybrid_execution.hybrid_inputs`): which sun, which house and which trust a site gives, from a site that
  has learnt both down to no site at all;
* the wiring (`async_plan_hybrid`): the plan is made on those three, remembers them and records them;
* the whole stack: the site's `hybrid` row in the diagnostics names all three, before and after the site has learnt.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from types import SimpleNamespace
from typing import Any

import pytest
from freezegun import freeze_time
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.spotnav.execution import hybrid_execution
from custom_components.spotnav.execution.hybrid_execution import (
    HOUSE_ASSUMED,
    HOUSE_LEARNT,
    SUN_CORRECTED,
    SUN_RAW,
    HybridInputs,
    ReplanMemory,
    async_plan_hybrid,
    charge_power_limits,
    hybrid_inputs,
    hybrid_needs_replan,
    record_hybrid_state,
)
from custom_components.spotnav.planning.auto_settings import STRATEGY_HYBRID, AutoSettings
from custom_components.spotnav.planning.hybrid_forecast import ForecastReadResult
from custom_components.spotnav.planning.hybrid_plan import (
    CONFIDENCE_CORRECTED,
    CONFIDENCE_RAW,
    HybridConfig,
    PriceSlot,
    forecast_credit,
    plan_hybrid,
)
from custom_components.spotnav.planning.planner import CONTRACT_VERSION, FiscalChoice
from custom_components.spotnav.pricing.relay_contract import parse_day
from custom_components.spotnav.runtime import preview_for
from custom_components.spotnav.site.house_forecast import SURPLUS_NO_FORECAST, SURPLUS_OK
from custom_components.spotnav.site.solar_correction import KIND_CLEAR, KIND_CLOUDY, KINDS, HourMeta, SolarCorrection

from .relay import SE4, TODAY, TOMORROW, StubTransport
from .relay import serve as serve_prices
from .world import controller_of, go_auto, solar_setup

pytestmark = pytest.mark.usefixtures("offline_relay", "chargers_not_switch_only")

UTC = timezone.utc
START = datetime(2026, 6, 10, 0, 0, tzinfo=UTC)
NOON = START + timedelta(hours=12)
MAX_CHARGE_KW = 3.0
CONFIG = HybridConfig(solar_start_w=1500.0)
ENERGY_ENTITY = "sensor.solar_charger_energy_register"


def _credit(forecast: dict[datetime, float], house_w: dict[datetime, float] | None = None) -> float:
    return forecast_credit(
        forecast,
        now=START,
        departure=START + timedelta(hours=24),
        config=CONFIG,
        max_charge_kw=MAX_CHARGE_KW,
        house_w=house_w,
    ).kwh


# ------------------------------------------------------------------- the house per hour


def test_an_hour_is_reckoned_with_the_houses_load_of_that_hour() -> None:
    forecast = {NOON: 4000.0}
    # The flat baseline: 4000 - 500 = 3500 W, capped at the charger's 3 kW.
    assert _credit(forecast) == pytest.approx(3.0)
    # A house that takes 1.7 kW at noon leaves 2.3 kW.
    assert _credit(forecast, {NOON: 1700.0}) == pytest.approx(2.3)


def test_a_house_above_the_baseline_can_leave_an_hour_under_the_start_power() -> None:
    forecast = {NOON: 2500.0}
    assert _credit(forecast) == pytest.approx(2.0)
    # 2500 - 1700 = 800 W: the car cannot start on that.
    assert _credit(forecast, {NOON: 1700.0}) == 0.0


def test_a_house_below_the_baseline_credits_an_hour_the_baseline_left_out() -> None:
    forecast = {NOON: 1900.0}
    # 1900 - 500 = 1400 W is under the start power; 1900 - 200 = 1700 W is not.
    assert _credit(forecast) == 0.0
    assert _credit(forecast, {NOON: 200.0}) == pytest.approx(1.7)


def test_an_hour_the_house_does_not_know_keeps_the_flat_baseline() -> None:
    later = NOON + timedelta(hours=1)
    forecast = {NOON: 4000.0, later: 4000.0}
    # Noon at the learnt 1.7 kW (2.3 kW left), the next hour at the 500 W (3.5 kW, capped at 3).
    assert _credit(forecast, {NOON: 1700.0}) == pytest.approx(2.3 + 3.0)


def test_a_forecast_slot_off_the_hour_takes_the_house_of_the_hour_it_starts_in() -> None:
    # A provider's irregular slot (a sunrise or sunset point) is kept as it is read.
    forecast = {NOON + timedelta(minutes=40): 4000.0}
    assert _credit(forecast, {NOON: 1700.0}) == pytest.approx(2.3)


def test_a_houses_hours_on_the_half_hour_are_found_by_the_instant_they_hold() -> None:
    # The house's hours are the local clock's: in a zone on the half hour they start at :30 in UTC.
    half = timedelta(minutes=30)
    house = {NOON - half: 1700.0, NOON + half: 200.0}
    # The forecast's noon hour starts in the house's 11:30 hour.
    assert _credit({NOON: 4000.0}, house) == pytest.approx(2.3)
    # An hour of the house that ended before the forecast's hour began says nothing of it.
    assert _credit({NOON: 4000.0}, {NOON - timedelta(hours=2): 1700.0}) == pytest.approx(3.0)


def test_the_house_hours_may_be_in_any_zone_and_never_count_below_zero() -> None:
    plus_two = timezone(timedelta(hours=2))
    forecast = {NOON: 4000.0}
    assert _credit(forecast, {NOON.astimezone(plus_two): 1700.0}) == pytest.approx(2.3)
    # A negative load is no load: the sun is not made larger than the forecast.
    assert _credit({NOON: 2000.0}, {NOON: -5000.0}) == pytest.approx(2.0)


def test_a_naive_house_hour_is_refused() -> None:
    with pytest.raises(ValueError):
        _credit({NOON: 4000.0}, {NOON.replace(tzinfo=None): 1700.0})


# ------------------------------------------------------------------- the trust


def test_the_two_trusts() -> None:
    assert CONFIDENCE_RAW == 0.5
    assert CONFIDENCE_CORRECTED == 0.7
    assert HybridConfig(solar_start_w=1500.0).confidence == CONFIDENCE_RAW


@pytest.mark.parametrize(("confidence", "held_back"), [(CONFIDENCE_RAW, 3.0), (CONFIDENCE_CORRECTED, 4.2)])
def test_the_trust_is_the_share_of_the_credit_held_back(confidence: float, held_back: float) -> None:
    """Two sunny hours of 3 kW to the car are 6 kWh of forecast credit; at one price for every hour the price rule
    lets all of the trusted share through, so what is held back is the credit times the trust."""
    slots = tuple(PriceSlot(start=START + timedelta(hours=h), duration_s=3600.0, price=5.0) for h in range(24))
    result = plan_hybrid(
        now=START,
        departure=START + timedelta(hours=24),
        remaining_need_kwh=6.0,
        max_charge_kw=MAX_CHARGE_KW,
        config=HybridConfig(solar_start_w=1500.0, confidence=confidence),
        price_slots=slots,
        forecast_wh={NOON: 4000.0, NOON + timedelta(hours=1): 4000.0},
    )
    assert result.forecast_credit_kwh == pytest.approx(6.0)
    assert result.credit_kwh == pytest.approx(held_back)
    assert result.grid_kwh == pytest.approx(6.0 - held_back)


def test_the_plan_counts_the_house_it_is_handed() -> None:
    slots = tuple(PriceSlot(start=START + timedelta(hours=h), duration_s=3600.0, price=5.0) for h in range(24))
    result = plan_hybrid(
        now=START,
        departure=START + timedelta(hours=24),
        remaining_need_kwh=6.0,
        max_charge_kw=MAX_CHARGE_KW,
        config=HybridConfig(solar_start_w=1500.0, confidence=CONFIDENCE_CORRECTED),
        price_slots=slots,
        forecast_wh={NOON: 4000.0},
        house_w={NOON: 1700.0},
    )
    assert result.forecast_credit_kwh == pytest.approx(2.3)
    assert result.credit_kwh == pytest.approx(2.3 * CONFIDENCE_CORRECTED)


# ------------------------------------------------------------------- which sun and which house a site gives


def _learnt_correction(factor: float = 0.8) -> SolarCorrection:
    """A correction with three days of evidence for both kinds of hour: its status reads learnt."""
    return SolarCorrection(factors=dict.fromkeys(KINDS, factor), days=dict.fromkeys(KINDS, 3))


def _site(
    correction: SolarCorrection, house_kw: dict[datetime, float], status: str = SURPLUS_OK
) -> Any:
    return SimpleNamespace(
        solar_correction=SimpleNamespace(state=correction, observed_max_kwh=None, array_kwp=None),
        house_forecast=SimpleNamespace(surplus_house_by_hour=lambda _now: (house_kw, status)),
    )


def test_without_a_forecast_there_is_nothing_to_name() -> None:
    assert hybrid_inputs(_site(_learnt_correction(), {NOON: 1.7}), None, START) == HybridInputs()


def test_without_a_site_the_forecast_is_counted_as_read() -> None:
    inputs = hybrid_inputs(None, {NOON: 4000.0}, START)
    assert inputs == HybridInputs(
        sun_wh={NOON: 4000.0}, house_w={}, sun=SUN_RAW, house=HOUSE_ASSUMED, confidence=CONFIDENCE_RAW
    )


def test_a_site_that_has_learnt_nothing_is_planned_as_before() -> None:
    inputs = hybrid_inputs(_site(SolarCorrection(), {}, SURPLUS_NO_FORECAST), {NOON: 4000.0}, START)
    assert (inputs.sun, inputs.house, inputs.confidence) == (SUN_RAW, HOUSE_ASSUMED, CONFIDENCE_RAW)
    assert inputs.sun_wh == {NOON: 4000.0}
    assert inputs.house_w == {}


def test_a_site_that_has_learnt_both_gives_the_corrected_sun_its_trust_and_the_house_per_hour() -> None:
    inputs = hybrid_inputs(_site(_learnt_correction(0.8), {NOON: 1.7}), {NOON: 4000.0}, START)
    assert (inputs.sun, inputs.house, inputs.confidence) == (SUN_CORRECTED, HOUSE_LEARNT, CONFIDENCE_CORRECTED)
    assert inputs.sun_wh == {NOON: pytest.approx(3200.0)}
    assert inputs.house_w == {NOON: pytest.approx(1700.0)}


def test_the_sun_and_the_house_are_learnt_apart() -> None:
    # The house's whole load is known before the correction has its three days: the house counts, the trust waits.
    early = hybrid_inputs(_site(SolarCorrection(), {NOON: 1.7}), {NOON: 4000.0}, START)
    assert (early.sun, early.house, early.confidence) == (SUN_RAW, HOUSE_LEARNT, CONFIDENCE_RAW)
    assert early.house_w == {NOON: pytest.approx(1700.0)}
    # The correction has learnt on a site without the whole load: the baseline stands under the corrected sun.
    late = hybrid_inputs(_site(_learnt_correction(), {}, SURPLUS_NO_FORECAST), {NOON: 4000.0}, START)
    assert (late.sun, late.house, late.confidence) == (SUN_CORRECTED, HOUSE_ASSUMED, CONFIDENCE_CORRECTED)
    assert late.house_w == {}


def test_a_curtailed_sites_correction_is_off_and_the_forecast_stays_raw() -> None:
    correction = _learnt_correction()
    correction.curtailed = "export_limit"
    inputs = hybrid_inputs(_site(correction, {NOON: 1.7}), {NOON: 4000.0}, START)
    assert (inputs.sun, inputs.confidence) == (SUN_RAW, CONFIDENCE_RAW)
    assert inputs.sun_wh == {NOON: 4000.0}


def test_a_kind_of_hour_not_learnt_yet_passes_through_under_the_corrected_trust() -> None:
    """The trust goes by the correction's status, as the battery plan's sun does: clear hours have learnt, cloudy ones
    have not, so a cloudy hour comes back as read while the forecast as a whole counts as corrected."""
    correction = SolarCorrection(factors={KIND_CLEAR: 0.8, KIND_CLOUDY: 1.0}, days={KIND_CLEAR: 3, KIND_CLOUDY: 0})
    cloudy_hour = NOON + timedelta(hours=1)
    correction.meta[cloudy_hour] = HourMeta(cloud_pct=90.0)
    inputs = hybrid_inputs(_site(correction, {}), {NOON: 4000.0, cloudy_hour: 4000.0}, START)
    assert (inputs.sun, inputs.confidence) == (SUN_CORRECTED, CONFIDENCE_CORRECTED)
    assert inputs.sun_wh == {NOON: pytest.approx(3200.0), cloudy_hour: pytest.approx(4000.0)}


def test_figures_that_cannot_be_read_leave_the_plan_as_before() -> None:
    def broken(_now: datetime) -> Any:
        raise RuntimeError("the house forecast is not there")

    site = _site(_learnt_correction(), {NOON: 1.7})
    site.house_forecast = SimpleNamespace(surplus_house_by_hour=broken)
    assert hybrid_inputs(site, {NOON: 4000.0}, START) == hybrid_inputs(None, {NOON: 4000.0}, START)


def test_the_suns_names_are_the_battery_plans() -> None:
    from custom_components.spotnav.battery.plan_runtime import SOLAR_CORRECTED, SOLAR_RAW

    assert (SUN_RAW, SUN_CORRECTED) == (SOLAR_RAW, SOLAR_CORRECTED)


def test_a_house_that_changed_counts_as_a_replan() -> None:
    forecast = {NOON: 4000.0}
    previous = ReplanMemory(10.0, forecast, "waiting_for_sun", house_w={NOON: 1700.0})
    same = ReplanMemory(10.0, dict(forecast), "waiting_for_sun", house_w={NOON: 1700.0})
    moved = ReplanMemory(10.0, dict(forecast), "waiting_for_sun", house_w={NOON: 900.0})
    assert hybrid_needs_replan(previous, same, CONFIG) is False
    assert hybrid_needs_replan(previous, moved, CONFIG) is True


# ------------------------------------------------------------------- the plan is made on them


def _flat_day(day: date) -> Any:
    """One 15-minute EUR document at one price, so the price rule lets all of the trusted share through."""
    body = {
        "v": CONTRACT_VERSION,
        "area": "SE4",
        "date": day.isoformat(),
        "tz": "Europe/Stockholm",
        "res": 15,
        "start": f"{day.isoformat()}T00:00:00+02:00",
        "unit": "EUR/kWh",
        "prices": [0.10] * 96,
    }
    return parse_day(body, area_id="SE4", day=day)


@pytest.mark.parametrize(
    ("correction", "sun", "trust"),
    [(SolarCorrection(), SUN_RAW, CONFIDENCE_RAW), (_learnt_correction(1.0), SUN_CORRECTED, CONFIDENCE_CORRECTED)],
)
async def test_the_plan_is_made_on_the_sites_sun_house_and_trust(
    hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch, correction: SolarCorrection, sun: str, trust: float
) -> None:
    now = datetime(2026, 9, 28, 6, 0, tzinfo=UTC)
    sunny_hour = datetime(2026, 9, 28, 10, 0, tzinfo=UTC)
    documents = (_flat_day(date(2026, 9, 28)), _flat_day(date(2026, 9, 29)))
    settings = AutoSettings(area_id="SE4", amps=10, departure_enabled=True, departure=time(20, 0))
    forecast: dict[datetime, float] | None = {sunny_hour: 6000.0}

    async def read(_hass: Any, _entries: Any, **_kw: Any) -> ForecastReadResult:
        return ForecastReadResult(wh_hours=forecast, sources_read=("fake_entry",) if forecast else ())

    site = _site(correction, {sunny_hour: 0.3})
    site.config = {}
    site.charger_min_current_a = lambda _charger: 6.0
    data = SimpleNamespace(
        hybrid_memory=None,
        hybrid_state=None,
        controller=SimpleNamespace(
            adapter=SimpleNamespace(min_start_current_a=6.0), own_solar_start_phases=lambda: None
        ),
    )
    monkeypatch.setattr(hybrid_execution, "async_read_forecast_wh", read)
    monkeypatch.setattr(hybrid_execution, "site_controller_for_charger", lambda _hass, _charger: site)
    monkeypatch.setattr(hybrid_execution, "charger_data", lambda _hass, _charger: data)

    async def plan() -> Any:
        return await async_plan_hybrid(
            hass, "no-such-charger", settings, documents=documents, tz="Europe/Stockholm",
            currency="EUR", fiscal=FiscalChoice(), now=now, remaining_need_kwh=5.0,
        )

    outcome = await plan()
    max_charge_kw, _start_w = charge_power_limits(hass, "no-such-charger", settings, sun=True)
    # The hour's 6 kW less the house's learnt 300 W (not the flat 500 W), up to what the charger takes.
    credit_kwh = min(5.7, max_charge_kw)
    assert outcome.result.forecast_credit_kwh == pytest.approx(credit_kwh)
    # At one price for every slot, what is held back is the credit times the trust that goes with the sun.
    assert outcome.result.credit_kwh == pytest.approx(credit_kwh * trust)
    assert (outcome.inputs.sun, outcome.inputs.house, outcome.inputs.confidence) == (sun, HOUSE_LEARNT, trust)
    # The next calculation compares with what this one counted on.
    assert data.hybrid_memory.forecast_wh == {sunny_hour: 6000.0}
    assert data.hybrid_memory.house_w == {sunny_hour: pytest.approx(300.0)}

    record_hybrid_state(hass, "no-such-charger", outcome, plan_window_active=False)
    assert (data.hybrid_state.sun, data.hybrid_state.house, data.hybrid_state.confidence) == (sun, HOUSE_LEARNT, trust)

    # Without a forecast there is no sun, no house and no trust to name.
    forecast = None
    record_hybrid_state(hass, "no-such-charger", await plan(), plan_window_active=False)
    assert data.hybrid_state.state == "no_forecast"
    assert (data.hybrid_state.sun, data.hybrid_state.house, data.hybrid_state.confidence) == (None, None, None)


# ------------------------------------------------------------------- the whole stack


async def test_the_sites_diagnostics_name_the_sun_the_house_and_the_trust(
    hass: HomeAssistant, transport: StubTransport, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve_prices(transport, days=(TODAY, TOMORROW), rising=True)
    with freeze_time("2026-09-21 22:00:00"):  # 2026-09-22 00:00 local
        charger, site_entry, controller, *_ = await solar_setup(hass, strategy=STRATEGY_HYBRID, main_fuse_a=32.0)
        site = controller_of(hass, site_entry.entry_id)
        # An amount of energy is planned on the sun only with an energy register to count what was delivered.
        controller.energy_register_entity_id = ENERGY_ENTITY
        hass.states.async_set(
            ENERGY_ENTITY, "0.0", {"unit_of_measurement": "kWh", "device_class": "energy", "state_class": "total_increasing"}
        )
        sunrise = dt_util.utcnow() + timedelta(hours=10)
        forecast = {sunrise + timedelta(hours=h): 6000.0 for h in range(4)}

        async def read(_hass: Any, _entries: Any, **_kw: Any) -> ForecastReadResult:
            return ForecastReadResult(wh_hours=forecast, sources_read=("fake_forecast_entry",))

        monkeypatch.setattr(hybrid_execution, "async_read_forecast_wh", read)
        await go_auto(
            hass, charger.entry_id, strategy=STRATEGY_HYBRID, area_id=SE4, amps=10, phases=3,
            requested_kwh=25.0, departure_enabled=True, departure=time(18, 0),
        )

        before = site.hybrid_snapshot[charger.entry_id]
        assert (before["sun"], before["house"], before["confidence"]) == (SUN_RAW, HOUSE_ASSUMED, CONFIDENCE_RAW)
        assert before["forecast_credit_kwh"] > 0.0

        # The site has learnt: the correction takes a fifth off the forecast, and the house takes 300 W by day.
        site.solar_correction.state = _learnt_correction(0.8)
        house_kw = {hour: 0.3 for hour in forecast}
        monkeypatch.setattr(site.house_forecast, "surplus_house_by_hour", lambda _now: (house_kw, SURPLUS_OK))
        preview = preview_for(hass, charger.entry_id)
        assert preview is not None
        await preview.async_recalculate()

        after = site.hybrid_snapshot[charger.entry_id]
        assert (after["sun"], after["house"], after["confidence"]) == (
            SUN_CORRECTED, HOUSE_LEARNT, CONFIDENCE_CORRECTED,
        )
        # 6000 W less the flat 500 W for four hours, against 4800 W less the learnt 300 W.
        assert before["forecast_credit_kwh"] == pytest.approx(4 * 5.5)
        assert after["forecast_credit_kwh"] == pytest.approx(4 * 4.5)
