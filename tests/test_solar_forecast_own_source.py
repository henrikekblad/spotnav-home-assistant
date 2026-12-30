"""SpotNav's own solar forecast as a site's forecast source (`const.SOLAR_FORECAST_OWN`): the solar shadow keeps it for
the plans' horizon, the reader reads it only with the site and never beside a provider, Hybrid takes it as made at the
raw trust, the pickers offer it on a solar-capable site, and the correction shows it without learning from it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from homeassistant.core import HomeAssistant
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav.api import dashboard as dashboard_api
from custom_components.spotnav.api.house import _sun as house_sun
from custom_components.spotnav.const import (
    CONF_SOLAR_FORECAST_ENTRIES,
    SOLAR_FORECAST_OWN,
    SOLAR_FORECAST_OWN_TITLE,
)
from custom_components.spotnav.execution.hybrid_execution import HOUSE_LEARNT, SUN_RAW, hybrid_inputs
from custom_components.spotnav.planning import hybrid_forecast
from custom_components.spotnav.planning.hybrid_forecast import (
    async_read_forecast_wh,
    own_forecast_read,
    without_own_beside_provider,
)
from custom_components.spotnav.planning.hybrid_plan import CONFIDENCE_RAW
from custom_components.spotnav.runtime import domain_data
from custom_components.spotnav.site.forecast_log import KIND_SUN, KIND_SUN_CORRECTED
from custom_components.spotnav.site.house_forecast import SURPLUS_OK
from custom_components.spotnav.site.solar_correction import KINDS, SolarCorrection
from custom_components.spotnav.site.solar_correction_shadow import STATUS_OWN, SUN_BASIS_OWN
from custom_components.spotnav.site.solar_shadow import OWN_HOURS

from .test_solar_shadow import World, _site

pytestmark = pytest.mark.usefixtures("offline_relay")

NOW = datetime(2026, 6, 10, 6, 0, tzinfo=UTC)
NOON = NOW + timedelta(hours=6)


def _shadow_site(own_kwh: dict[datetime, float]) -> Any:
    return SimpleNamespace(solar_shadow=SimpleNamespace(usable_own_hours=lambda _now: dict(own_kwh)))


@pytest.fixture
def _provider(hass: HomeAssistant, monkeypatch: pytest.MonkeyPatch) -> MockConfigEntry:
    domain_data(hass).forecast_platforms = None
    entry = MockConfigEntry(domain="forecast_solar", entry_id="roof", title="Roof")
    entry.add_to_hass(hass)

    async def forecast(_hass: HomeAssistant, _entry_id: str) -> dict[str, Any]:
        return {"wh_hours": {NOON.isoformat(): 3000.0}}

    async def platforms(_hass: HomeAssistant) -> dict[str, Any]:
        return {"forecast_solar": forecast}

    monkeypatch.setattr(hybrid_forecast, "_async_forecast_platforms", platforms)
    return entry


# ---------------------------------------------------------------------------------------------- the reader


async def test_the_own_source_with_the_site_reads_its_own_hours(hass: HomeAssistant, _provider: Any) -> None:
    read = await async_read_forecast_wh(hass, [SOLAR_FORECAST_OWN], now=NOW, site=_shadow_site({NOON: 1.5}))
    assert read.wh_hours == {NOON: pytest.approx(1500.0)}
    assert read.sources_read == (SOLAR_FORECAST_OWN,)
    assert own_forecast_read(read)


async def test_the_own_source_without_the_site_reads_nothing(hass: HomeAssistant, _provider: Any) -> None:
    read = await async_read_forecast_wh(hass, [SOLAR_FORECAST_OWN], now=NOW)
    assert read.wh_hours is None and read.sources_read == ()
    empty = await async_read_forecast_wh(hass, [SOLAR_FORECAST_OWN], now=NOW, site=_shadow_site({}))
    assert empty.wh_hours is None


async def test_a_provider_beside_the_own_source_is_read_alone(hass: HomeAssistant, _provider: Any) -> None:
    read = await async_read_forecast_wh(
        hass, [SOLAR_FORECAST_OWN, _provider.entry_id], now=NOW, site=_shadow_site({NOON: 1.5})
    )
    assert read.wh_hours == {NOON: 3000.0}
    assert read.sources_read == (_provider.entry_id,)
    assert not own_forecast_read(read)


def test_the_own_source_beside_a_provider_is_not_stored() -> None:
    assert without_own_beside_provider([SOLAR_FORECAST_OWN, "roof"]) == ["roof"]
    assert without_own_beside_provider([SOLAR_FORECAST_OWN]) == [SOLAR_FORECAST_OWN]
    assert without_own_beside_provider(["roof"]) == ["roof"]


# ---------------------------------------------------------------------------------------------- Hybrid


def test_hybrid_takes_the_own_forecast_as_made_at_the_raw_trust_even_with_a_learnt_correction() -> None:
    learnt = SolarCorrection(factors=dict.fromkeys(KINDS, 0.5), days=dict.fromkeys(KINDS, 3))
    site = SimpleNamespace(
        solar_correction=SimpleNamespace(state=learnt, observed_max_kwh=None, array_kwp=None),
        house_forecast=SimpleNamespace(surplus_house_by_hour=lambda _now: ({NOON: 1.0}, SURPLUS_OK)),
    )
    inputs = hybrid_inputs(site, {NOON: 4000.0}, NOW, own=True)
    assert inputs.sun_wh == {NOON: 4000.0}
    assert (inputs.sun, inputs.confidence, inputs.house) == (SUN_RAW, CONFIDENCE_RAW, HOUSE_LEARNT)
    # The same forecast from a provider is corrected.
    assert hybrid_inputs(site, {NOON: 4000.0}, NOW).sun_wh == {NOON: pytest.approx(2000.0)}


# ---------------------------------------------------------------------------------------------- the pickers


def test_the_card_offers_the_own_source_only_on_a_solar_capable_site(hass: HomeAssistant) -> None:
    capable = dashboard_api.solar_forecast_choices(hass, frozenset(), [], solar_capable=True)
    assert (SOLAR_FORECAST_OWN, SOLAR_FORECAST_OWN_TITLE) in capable
    assert dashboard_api.solar_forecast_choices(hass, frozenset(), [], solar_capable=False) == ()
    # A stored choice stays selectable, under its title.
    stored = dashboard_api.solar_forecast_choices(hass, frozenset(), [SOLAR_FORECAST_OWN], solar_capable=False)
    assert stored == ((SOLAR_FORECAST_OWN, SOLAR_FORECAST_OWN_TITLE),)


async def test_the_options_flow_offers_the_own_source_on_a_solar_capable_site_only(
    hass: HomeAssistant, freezer, monkeypatch: pytest.MonkeyPatch
) -> None:
    from custom_components.spotnav.flows import options as options_module

    from .helpers import make_site_entry

    async def domains(_hass: HomeAssistant) -> frozenset[str]:
        return frozenset()

    monkeypatch.setattr(options_module, "async_forecast_capable_domains", domains)
    entry, _controller = await _site(hass, freezer)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    offered = result["data_schema"].schema[CONF_SOLAR_FORECAST_ENTRIES].config["options"]
    assert {"value": SOLAR_FORECAST_OWN, "label": SOLAR_FORECAST_OWN_TITLE} in offered
    hass.config_entries.options.async_abort(result["flow_id"])

    plain = make_site_entry(hass, entry_id="no_sun", charger_entry_ids=[])
    assert await hass.config_entries.async_setup(plain.entry_id)
    await hass.async_block_till_done()
    result = await hass.config_entries.options.async_init(plain.entry_id)
    offered = result["data_schema"].schema[CONF_SOLAR_FORECAST_ENTRIES].config["options"]
    assert all(option["value"] != SOLAR_FORECAST_OWN for option in offered)


# ---------------------------------------------------------------------------------------------- on a site


async def test_a_site_on_its_own_forecast_plans_shows_and_learns_nothing_from_it(
    hass: HomeAssistant, freezer, monkeypatch: pytest.MonkeyPatch
) -> None:
    entry, controller = await _site(hass, freezer, **{CONF_SOLAR_FORECAST_ENTRIES: [SOLAR_FORECAST_OWN]})
    shadow = controller.solar_shadow
    world = World(shadow, monkeypatch)
    start = datetime(2026, 6, 1, 4, 5, tzinfo=UTC)
    moment = await world.hours(shadow, start, 2, freezer)

    # The own forecast reaches beyond the diagnostics' 24 hours, night hours as no sun.
    own = shadow.own_hours
    assert 24 < len(own) <= OWN_HOURS
    assert any(kwh > 0 for kwh in own.values()) and any(kwh == 0 for kwh in own.values())
    assert shadow.snapshot()["own_hours"] == len(own)
    # The hour in progress is in it: a plan counts the sun left in it, as it does a provider's.
    assert any(begin <= moment < begin + timedelta(hours=1) for begin in own), (moment, min(own))

    correction = controller.solar_correction

    async def energy_ids() -> tuple[tuple[str, ...], tuple[str, ...]]:
        return ("sensor.pv",), ()

    async def statistics(ids: Any, first: datetime, end: datetime, _period: str) -> dict[str, list[dict[str, Any]]]:
        rows, at = [], first
        while at < end:
            rows.append({"start": at.timestamp(), "change": 1.0})
            at += timedelta(hours=1)
        return {"sensor.pv": rows}

    monkeypatch.setattr(correction, "_async_energy_ids", energy_ids)
    monkeypatch.setattr(correction, "_async_statistics", statistics)
    now = moment - timedelta(hours=1)
    await correction.async_refresh(now)

    hour = now.replace(minute=0, second=0, microsecond=0)
    assert correction.status == STATUS_OWN
    assert correction.sun_basis == SUN_BASIS_OWN
    assert correction.sun_kwh == {start: kwh for start, kwh in own.items() if start >= hour}
    assert correction.next_hours and all(row["raw_kwh"] == row["corrected_kwh"] for row in correction.next_hours)
    # Nothing learnt, nothing logged or scored as a provider's forecast.
    assert correction.state.as_dict() == SolarCorrection().as_dict()
    log = controller.house_forecast.log
    assert not log.hours(KIND_SUN) and not log.hours(KIND_SUN_CORRECTED)
    # The house view has the sun, under its name, and the measured hours from the solar shadow.
    sun = house_sun(hass, controller)
    assert sun is not None and sun.forecast_names == (SOLAR_FORECAST_OWN_TITLE,)
    assert sun.corrected == sun.raw and sun.raw
    assert sun.measured

    # The plans read it from the site.
    read = await async_read_forecast_wh(hass, [SOLAR_FORECAST_OWN], now=now, site=controller)
    assert own_forecast_read(read)
    assert read.wh_hours == {start: pytest.approx(kwh * 1000.0) for start, kwh in own.items()}
