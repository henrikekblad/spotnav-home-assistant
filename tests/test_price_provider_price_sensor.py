"""An area's prices from a picked sensor's attributes, in the shapes integrations without an action write.

The shapes, as their integrations write them:

* Frank Energie (HACS, `HiDiHo01/home-assistant-frank_energie` at `f976fa421d6b3a97ce63d16225c9d7f5d229d949`, library
  `python-frank-energie` at `fcc679766ecadd644cde249301dfd267011e71c2`, `PriceData.asdict`): `prices`, a list of
  `{"from", "till", "price"}` with Amsterdam datetimes, unit `€/kWh`;
* Nord Pool from HACS: `raw_today` and `raw_tomorrow`, lists of `{"start", "end", "value"}`, and `today` and
  `tomorrow`, plain number lists (both are written; the slot lists win);
* EPEX Spot (HACS): `data`, a list of `{"start_time", "end_time", "price_per_kwh"}`, its state's unit per MWh.

No network.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant

from custom_components.spotnav import time_zones
from custom_components.spotnav.pricing.area_catalogue import async_load_bundled
from custom_components.spotnav.pricing.providers import ProviderRouter
from custom_components.spotnav.pricing.providers.price_sensor import (
    PriceSensorProvider,
    read_curve,
    readable,
    unit_scale,
)
from custom_components.spotnav.pricing.relay_contract import parse_day

from .relay import Clock

UTC = timezone.utc
AMSTERDAM = ZoneInfo("Europe/Amsterdam")
QUARTER = timedelta(minutes=15)
NOW = datetime(2026, 12, 4, 11, 0, tzinfo=UTC)
TODAY = date(2026, 12, 4)
TOMORROW = date(2026, 12, 5)
ENTITY = "sensor.frank_energie_current_electricity_price"


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=AMSTERDAM).astimezone(UTC)


def frank(day: date, *, step: timedelta = QUARTER) -> list[dict[str, Any]]:
    moment, end, rows = midnight(day), midnight(day + timedelta(days=1)), []
    while moment < end:
        rows.append(
            {"from": moment.astimezone(AMSTERDAM), "till": (moment + step).astimezone(AMSTERDAM), "price": 0.2 + len(rows) / 1000}
        )
        moment += step
    return rows


class Choices:
    def __init__(self) -> None:
        self.picked: dict[str, str] = {}
        self.listeners: list[Any] = []

    def price_sensor(self, area_id: str) -> str | None:
        return self.picked.get(area_id)

    def add_price_sensor_listener(self, listener):
        self.listeners.append(listener)
        return lambda: None


@pytest.fixture
async def world(hass: HomeAssistant):
    await time_zones.async_resolve(["Europe/Amsterdam", "Europe/Brussels", "Europe/Stockholm"])
    bundled = await async_load_bundled(hass)
    choices = Choices()
    provider = PriceSensorProvider(hass, bundled, choices, None, now=Clock(NOW))
    return hass, bundled, choices, provider


def test_the_shapes_read_and_the_ones_that_are_not() -> None:
    curve, per_kwh = read_curve({"prices": frank(TODAY)})
    assert len(curve.slots) == 96 and not per_kwh
    nordpool = {
        "raw_today": [{"start": "2026-12-04T00:00:00+01:00", "end": "2026-12-04T01:00:00+01:00", "value": 1.0}],
        "raw_tomorrow": [],
        "today": [1.0] * 24,
        "tomorrow": [],
    }
    assert len(read_curve(nordpool)[0].slots) == 1
    epex = {"data": [{"start_time": "2026-12-04T00:00:00+01:00", "end_time": "2026-12-04T00:15:00+01:00", "price_per_kwh": 0.1}]}
    assert read_curve(epex)[1] is True
    assert read_curve({"today": [0.1] * 96, "tomorrow": []})[0].today == (0.1,) * 96
    # Two different lists are two shapes: which one is the price cannot be told.
    assert read_curve({"prices": frank(TODAY), "market": frank(TODAY)}) is None
    assert read_curve({"forecast": [{"start_date": "x", "price_tax_included": {"amount": 1}}]}) is None
    assert read_curve({"friendly_name": "Price"}) is None


def test_the_unit_must_be_the_areas_money_per_energy(world) -> None:
    _hass, bundled, _choices, _provider = world
    nl, se = bundled.catalogue.area("NL"), bundled.catalogue.area("SE3")
    assert unit_scale("€/kWh", nl, per_kwh=False) == 1.0
    assert unit_scale("EUR/MWh", nl, per_kwh=False) == 1 / 1000
    assert unit_scale("EUR/MWh", nl, per_kwh=True) == 1.0
    assert unit_scale("ct/kWh", nl, per_kwh=False) == 1 / 100
    assert unit_scale("kr/kWh", se, per_kwh=False) == 1.0 and unit_scale("öre/kWh", se, per_kwh=False) == 1 / 100
    assert unit_scale("SEK/kWh", nl, per_kwh=False) is None
    assert unit_scale("W", nl, per_kwh=False) is None and unit_scale(None, nl, per_kwh=False) is None


async def test_a_frank_energie_day_is_read_from_midnight(world) -> None:
    hass, _bundled, choices, provider = world
    hass.states.async_set(ENTITY, "0.25", {"unit_of_measurement": "€/kWh", "prices": frank(TODAY)})
    choices.picked["NL"] = ENTITY

    fetch = await provider.async_fetch_day("NL", TODAY)

    assert fetch.outcome == "fetched"
    assert fetch.document["res"] == 15 and fetch.document["prices"][:2] == [0.2, 0.201] and fetch.document["src"] == "sensor"
    assert parse_day(fetch.document, area_id="NL", day=TODAY).covers_whole_day()
    assert (await provider.async_fetch_day("NL", TOMORROW)).outcome == "not_published"


async def test_plain_lists_are_placed_from_local_midnight(world) -> None:
    hass, _bundled, choices, provider = world
    hass.states.async_set(ENTITY, "250", {"unit_of_measurement": "EUR/MWh", "today": [250.0] * 24, "tomorrow": []})
    choices.picked["NL"] = ENTITY
    fetch = await provider.async_fetch_day("NL", TODAY)
    assert fetch.outcome == "fetched" and fetch.document["res"] == 60 and fetch.document["prices"][0] == 0.25


async def test_a_sensor_in_another_currency_without_a_rate_is_refused(world) -> None:
    hass, _bundled, choices, provider = world
    hass.states.async_set(ENTITY, "1", {"unit_of_measurement": "SEK/kWh", "prices": frank(TODAY)})
    choices.picked["NL"] = ENTITY
    assert (await provider.async_fetch_day("NL", TODAY)).code == "provider_refused"
    choices.picked["SE3"] = ENTITY
    assert (await provider.async_fetch_day("SE3", TODAY)).code == "fx_missing"


async def test_the_picked_sensor_comes_first_and_only_while_it_is_there(world) -> None:
    hass, bundled, choices, provider = world
    router = ProviderRouter(price_sensor=provider)
    choices.picked["NL"] = ENTITY
    assert router.provider_for("NL") is None
    hass.states.async_set(ENTITY, "0.25", {"unit_of_measurement": "€/kWh", "prices": frank(TODAY)})
    assert router.provider_for("NL") is provider
    assert router.source_status("NL").key == "price_sensor" and router.source_status("NL").notice is None
    assert router.provider_for("BE") is None
    assert readable(hass.states.get(ENTITY), bundled.catalogue.area("NL"))
    assert not readable(hass.states.get(ENTITY), bundled.catalogue.area("SE3"))
