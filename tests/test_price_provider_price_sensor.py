"""An area's prices from a picked sensor's attributes, in the shapes integrations without an action write.

The shapes, as their integrations write them:

* Frank Energie (HACS, `HiDiHo01/home-assistant-frank_energie` at `f976fa421d6b3a97ce63d16225c9d7f5d229d949`, library
  `python-frank-energie` at `fcc679766ecadd644cde249301dfd267011e71c2`, `PriceData.asdict`): `prices`, a list of
  `{"from", "till", "price"}` with Amsterdam datetimes, unit `€/kWh`;
* Nord Pool from HACS: `raw_today` and `raw_tomorrow`, lists of `{"start", "end", "value"}`, and `today` and
  `tomorrow`, plain number lists (both are written; the slot lists win);
* ENTSO-E (HACS): `prices_today`, `prices_tomorrow` and `prices`, lists of `{"time", "price"}`, the last holding both
  days;
* EPEX Spot (HACS): `data`, a list of `{"start_time", "end_time", "price_per_kwh"}`, its state's unit per MWh.

No network.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from custom_components.spotnav import time_zones
from custom_components.spotnav.flows.price import sensor_allowed
from custom_components.spotnav.pricing.area_catalogue import async_load_bundled
from custom_components.spotnav.pricing.day_document import build_day_document
from custom_components.spotnav.pricing.price_refresh import PriceRefreshManager
from custom_components.spotnav.pricing.price_repository import PriceRepository
from custom_components.spotnav.pricing.price_store import PriceSourceStore
from custom_components.spotnav.pricing.providers import DayFetch, ProviderRouter, TRANSPORT_CODES
from custom_components.spotnav.pricing.providers.price_sensor import (
    PriceSensorProvider,
    read_curve,
    readable,
    unit_scale,
)
from custom_components.spotnav.pricing.relay_contract import DEFAULT_PUBLICATION, parse_day

from .relay import Clock, FakeScheduler, StoreDouble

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

    def price_sensors(self) -> dict[str, str]:
        return dict(self.picked)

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


async def test_the_picked_sensor_comes_first_also_while_it_is_not_there(world) -> None:
    hass, bundled, choices, provider = world
    router = ProviderRouter(price_sensor=provider)
    choices.picked["NL"] = ENTITY
    # Not there yet (a template sensor at a start): the area waits for it, no other source steps in.
    assert router.provider_for("NL") is provider
    for state in (None, "unavailable", "unknown"):
        if state is not None:
            hass.states.async_set(ENTITY, state)
        fetch = await provider.async_fetch_day("NL", TODAY)
        assert (fetch.outcome, fetch.code) == ("not_published", "price_sensor_unavailable")
    hass.states.async_set(ENTITY, "0.25", {"unit_of_measurement": "€/kWh", "prices": frank(TODAY)})
    assert router.provider_for("NL") is provider
    assert router.source_status("NL").key == "price_sensor" and router.source_status("NL").notice is None
    assert router.provider_for("BE") is None
    assert readable(hass.states.get(ENTITY), bundled.catalogue.area("NL"), NOW)
    assert not readable(hass.states.get(ENTITY), bundled.catalogue.area("SE3"), NOW)
    assert not readable(hass.states.get("sensor.gone"), bundled.catalogue.area("NL"), NOW)


# ------------------------------------------------------------------ what may be picked


async def test_spotnavs_own_sensors_and_a_partial_today_are_refused(world, freezer) -> None:
    hass, bundled, choices, provider = world
    nl = bundled.catalogue.area("NL")
    own = er.async_get(hass).async_get_or_create("sensor", "spotnav", "price_now", suggested_object_id="price_now")
    other = er.async_get(hass).async_get_or_create("sensor", "frank_energie", "price", suggested_object_id="price")
    unit = {"unit_of_measurement": "€/kWh"}
    for entity_id in (own.entity_id, other.entity_id):
        hass.states.async_set(entity_id, "0.25", {**unit, "prices": frank(TODAY)})
    # Both hold the whole of today; SpotNav's own is told apart by the registry.
    freezer.move_to(NOW)
    assert readable(hass.states.get(own.entity_id), nl, NOW)
    assert not sensor_allowed(hass, own.entity_id, nl)
    assert sensor_allowed(hass, other.entity_id, nl)

    # A list that starts now, as a forecast does: not the whole of today, whatever it holds of tomorrow.
    ahead = [row for row in frank(TODAY) if row["till"] > NOW] + frank(TOMORROW)
    hass.states.async_set(other.entity_id, "0.25", {**unit, "forecast": ahead})
    assert not readable(hass.states.get(other.entity_id), nl, NOW)
    choices.picked["NL"] = other.entity_id
    fetch = await provider.async_fetch_day("NL", TODAY)
    assert (fetch.outcome, fetch.code) == ("not_published", "price_sensor_partial_day")
    assert (await provider.async_fetch_day("NL", TOMORROW)).outcome == "fetched"
    # Nothing was asked over the network: neither code may make the whole installation back off.
    assert not {"price_sensor_partial_day", "price_sensor_unavailable"} & TRANSPORT_CODES
    # One position list that ends early is no whole day either.
    hass.states.async_set(other.entity_id, "0.25", {**unit, "today": [0.2] * 10})
    assert not readable(hass.states.get(other.entity_id), nl, NOW)


@pytest.mark.parametrize("state", ["partial", "missing"])
async def test_a_sensor_with_no_whole_today_never_makes_the_installation_back_off(world, state: str) -> None:
    hass, bundled, choices, provider = world
    choices.picked["NL"] = ENTITY
    if state == "partial":
        ahead = [row for row in frank(TODAY) if row["till"] > NOW]
        hass.states.async_set(ENTITY, "0.25", {"unit_of_measurement": "€/kWh", "prices": ahead})
    repository = PriceRepository(
        hass, now=Clock(NOW), store=StoreDouble(), bundled=bundled, router=ProviderRouter(price_sensor=provider)
    )
    scheduler = FakeScheduler()
    manager = PriceRefreshManager(hass, repository, now=Clock(NOW), jitter=lambda: 0.5, scheduler=scheduler)
    await manager.async_subscribe(owner_id="a", area_id="NL")
    await hass.async_block_till_done()
    assert manager._backoff_step == 0  # noqa: SLF001
    held = repository.file_snapshot("NL", TODAY)
    assert held.attempt_at is not None and held.attempt_error is None
    assert repository.worth_asking("NL", TODAY) is True
    await manager.async_shutdown()


async def test_a_picked_sensor_that_appears_is_asked_at_once(world) -> None:
    hass, _bundled, choices, provider = world
    choices.picked["NL"] = ENTITY
    router = ProviderRouter(price_sensor=provider)
    stop = router.async_start(hass)
    heard: list[str] = []
    router.add_listener(lambda: heard.append("moved"))
    hass.states.async_set("sensor.other", "1")
    hass.states.async_set(ENTITY, "unavailable")
    await hass.async_block_till_done()
    assert heard == []
    hass.states.async_set(ENTITY, "0.25", {"prices": frank(TODAY)})
    await hass.async_block_till_done()
    assert heard == ["moved"]
    hass.states.async_set(ENTITY, "0.26", {"prices": frank(TODAY)})
    await hass.async_block_till_done()
    assert heard == ["moved"]
    stop()


# ------------------------------------------------------------------ the shapes and the units


def entsoe(day: date, *, plus: float = 0.0) -> list[dict[str, Any]]:
    return [{"time": str(row["from"]), "price": row["price"] + plus} for row in frank(day, step=timedelta(hours=1))]


async def test_entsoe_from_hacs_is_read_when_its_three_lists_agree(world) -> None:
    hass, _bundled, choices, provider = world
    choices.picked["NL"] = ENTITY
    unit = {"unit_of_measurement": "EUR/kWh"}
    lists = {
        "prices_today": entsoe(TODAY),
        "prices_tomorrow": entsoe(TOMORROW),
        "prices": entsoe(TODAY) + entsoe(TOMORROW),
    }
    hass.states.async_set(ENTITY, "0.2", {**unit, **lists})
    for day in (TODAY, TOMORROW):
        fetch = await provider.async_fetch_day("NL", day)
        assert fetch.outcome == "fetched" and fetch.document["res"] == 60 and fetch.document["prices"][1] == 0.201
    # Before tomorrow is out.
    early = {**lists, "prices_tomorrow": [], "prices": entsoe(TODAY)}
    assert read_curve(early) is not None
    # One slot that differs, or no slot in common: which list is the price cannot be told.
    assert read_curve({**lists, "prices": [*entsoe(TODAY)[:-1], {**entsoe(TODAY)[-1], "price": 9.0}]}) is None
    assert read_curve({**early, "prices": entsoe(TOMORROW)}) is None
    # Any other list beside them is another shape still, equal or not.
    assert read_curve({**lists, "market": lists["prices"]}) is None
    assert read_curve({"raw_today": entsoe(TODAY), "prices": entsoe(TODAY)}) is None


def test_a_minor_unit_must_be_the_areas_own(world) -> None:
    _hass, bundled, _choices, _provider = world
    area = bundled.catalogue.area
    reads = {
        "NL": {"ct", "cent", "cents", "c"},
        "SE3": {"öre", "Öre"},
        "NO1": {"øre"},
        "DK1": {"øre"},
        "GB-C": {"p"},
        "PL": {"gr"},
    }
    for area_id, own in reads.items():
        for unit in {"ct", "cent", "cents", "c", "öre", "Öre", "øre", "p", "gr", "ore"}:
            scale = unit_scale(f"{unit}/kWh", area(area_id), per_kwh=False)
            assert scale == (1 / 100 if unit in own else None), (area_id, unit)


# ------------------------------------------------------------------ one source's prices only


class Spot:
    """Another source of `NL`'s files (as Nord Pool is), whose answer a test can hold."""

    key = "nordpool"
    name = "Nord Pool"
    url = "https://example.test"
    publication = DEFAULT_PUBLICATION
    history_reach = None

    def __init__(self) -> None:
        self.gate: asyncio.Event | None = None
        self.asked: list[date] = []

    def market_calendar(self, area_id: str) -> str:
        return "Europe/Amsterdam"

    def wants_again(self, area_id: str, document: Any) -> bool:
        return False

    async def async_fetch_day(self, area_id: str, market_day: date) -> DayFetch:
        self.asked.append(market_day)
        if self.gate is not None:
            await self.gate.wait()
        start, end = midnight(market_day), midnight(market_day + timedelta(days=1))
        document = build_day_document(
            area_id=area_id, market_day=market_day, tz="Europe/Amsterdam", market_tz="Europe/Amsterdam", start=start,
            res=60, prices_eur_kwh=[0.05] * int((end - start) / timedelta(hours=1)), fx=None, fx_date=None,
            fx_src=None, src="nordpool", published=None, retrieved=NOW,
        )
        return DayFetch("fetched", document=document)


class SpotRouter(ProviderRouter):
    """The real router with [Spot] behind it, where it has no source."""

    def __init__(self, spot: Spot, sensor: PriceSensorProvider) -> None:
        super().__init__(price_sensor=sensor)
        self.spot = spot

    def provider_for(self, area_id: str) -> Any:
        return super().provider_for(area_id) or (self.spot if area_id == "NL" else None)


SENSOR_A, SENSOR_B = "sensor.price_a", "sensor.price_b"


class Prices:
    def __init__(self, hass: HomeAssistant, bundled: Any, payload: Any = None, sensors: dict[str, str] | None = None):
        self.hass = hass
        self.spot = Spot()
        self.choices = PriceSourceStore(hass)
        self.choices._price_sensors = dict(sensors or {})  # noqa: SLF001
        self.router = SpotRouter(self.spot, PriceSensorProvider(hass, bundled, self.choices, None, now=Clock(NOW)))
        self.store = StoreDouble(payload)
        self.repository = PriceRepository(
            hass, now=Clock(NOW), store=self.store, bundled=bundled, router=self.router
        )
        self.router.async_start(hass)
        hass.states.async_set(SENSOR_A, "1", {"unit_of_measurement": "€/kWh", "prices": self.flat(0.31)})
        hass.states.async_set(SENSOR_B, "1", {"unit_of_measurement": "€/kWh", "prices": self.flat(0.42)})

    @staticmethod
    def flat(price: float) -> list[dict[str, Any]]:
        return [{**row, "price": price} for row in frank(TODAY)]

    async def pick(self, entity_id: str | None) -> None:
        await self.choices.async_set_price_sensor("NL", entity_id)
        await self.hass.async_block_till_done()

    def shown(self, day: date = TODAY) -> float | None:
        document = self.repository.day_snapshot("NL", day, provisional=True).document
        return None if document is None else document.prices[0]

    async def get(self, day: date = TODAY) -> float | None:
        await self.repository.async_get_file("NL", day)
        return self.shown(day)

    def stored(self) -> set[tuple[str, str | None]]:
        return {(item["provider"], item.get("sensor")) for item in self.store.payload["days"].values()}


async def test_picking_changing_and_dropping_a_sensor_never_leaves_another_sources_prices(world) -> None:
    hass, bundled, _choices, _provider = world
    prices = Prices(hass, bundled)
    past = [TODAY - timedelta(days=back) for back in range(27, 0, -1)]
    for day in past:
        await prices.repository.async_fetch_history("NL", [day])
    assert await prices.get() == 0.05
    assert prices.repository.profile_for("NL") is not None
    assert prices.stored() == {("nordpool", None)}
    assert all("sensor" not in item for item in prices.store.payload["days"].values())
    await prices.repository.async_get_archive_day("NL", TODAY - timedelta(days=60))

    # Picked: no spot day is left, held, in the profile, in the archive or stored.
    await prices.pick(SENSOR_A)
    assert prices.shown() is None and not prices.store.payload["days"]
    assert all(prices.shown(day) is None for day in past)
    assert prices.repository.profile_for("NL") is None
    assert await prices.repository.async_get_archive_day("NL", TODAY - timedelta(days=60)) is None
    assert await prices.get() == 0.31 and prices.stored() == {("price_sensor", SENSOR_A)}

    # Picked again unchanged: nothing is dropped and nothing written.
    saves = prices.store.saves
    await prices.pick(SENSOR_A)
    prices.router._notify()  # noqa: SLF001 - any other move of the choice
    await hass.async_block_till_done()
    assert prices.shown() == 0.31 and prices.store.saves == saves

    # Another sensor, the same provider: the first one's day is gone.
    await prices.pick(SENSOR_B)
    assert prices.shown() is None
    assert await prices.get() == 0.42 and prices.stored() == {("price_sensor", SENSOR_B)}

    await prices.pick(None)
    assert prices.shown() is None and not prices.store.payload["days"]
    assert await prices.get() == 0.05


async def test_a_held_day_is_judged_by_the_choice_at_the_moment_it_is_read(world) -> None:
    """Also before anything has heard that the choice moved."""
    hass, bundled, _choices, _provider = world
    prices = Prices(hass, bundled)
    assert await prices.get() == 0.05
    prices.choices._price_sensors = {"NL": SENSOR_A}  # noqa: SLF001 - moved, with no listener told
    assert prices.shown() is None and prices.repository.holds_file("NL", TODAY) is False


async def test_a_fetch_under_way_when_the_choice_moves_is_not_kept(world) -> None:
    hass, bundled, _choices, _provider = world
    prices = Prices(hass, bundled)
    prices.spot.gate = asyncio.Event()
    waiting = hass.async_create_task(prices.repository.async_get_file("NL", TODAY))
    archive = hass.async_create_task(prices.repository.async_get_archive_day("NL", TODAY - timedelta(days=60)))
    history = hass.async_create_task(prices.repository.async_fetch_history("NL", [TODAY - timedelta(days=3)]))
    while len(prices.spot.asked) < 3:
        await asyncio.sleep(0)

    await prices.choices.async_set_price_sensor("NL", SENSOR_A)
    # Asked again while the old request is still out: the sensor's answer, not the old request's.
    assert await prices.get() == 0.31
    prices.spot.gate.set()
    await waiting
    assert await archive is None and (await history).switched is True
    assert prices.shown() == 0.31 and prices.shown(TODAY - timedelta(days=3)) is None
    await hass.async_block_till_done()
    assert prices.stored() == {("price_sensor", SENSOR_A)}


async def test_a_provisional_day_is_not_left_by_the_source_before(world) -> None:
    hass, bundled, _choices, _provider = world
    prices = Prices(hass, bundled)

    async def provisional(area_id: str, day: date) -> DayFetch:
        return await Spot().async_fetch_day(area_id, day)

    async def nothing(area_id: str, day: date) -> DayFetch:
        return DayFetch("not_published", code="not_published")

    prices.spot.async_fetch_day = nothing  # type: ignore[method-assign]
    prices.spot.async_provisional_day = provisional  # type: ignore[attr-defined]
    assert await prices.get() == 0.05
    await prices.choices.async_set_price_sensor("NL", SENSOR_A)
    assert prices.shown() is None
    await prices.pick(None)
    assert prices.shown() is None


async def test_a_restart_keeps_only_the_present_choices_days(world) -> None:
    hass, bundled, _choices, _provider = world
    before = Prices(hass, bundled)
    assert await before.get() == 0.05
    spot_days = before.store.payload
    await before.pick(SENSOR_A)
    await before.get()
    sensor_days = before.store.payload

    async def after(payload: Any, sensors: dict[str, str]) -> Prices:
        prices = Prices(hass, bundled, payload, sensors)
        await prices.repository.async_restore()
        return prices

    # b9's days without a sensor, and a sensor's days while it is still the one picked, are kept ...
    assert (await after(spot_days, {})).shown() == 0.05
    assert (await after(sensor_days, {"NL": SENSOR_A})).shown() == 0.31
    # ... also while the sensor is not there yet, and another area's pick changes nothing.
    assert (await after(spot_days, {"BE": SENSOR_A})).shown() == 0.05
    # A choice that moved without its write: neither source's days stand in for the other's.
    for payload, sensors in ((spot_days, {"NL": SENSOR_A}), (sensor_days, {"NL": SENSOR_B}), (sensor_days, {})):
        assert (await after(payload, sensors)).shown() is None

    # Nor do they come back with the next write: what the choice does not cover leaves the store too.
    moved = await after(spot_days, {"NL": SENSOR_A})
    await moved.repository.async_persist_history()
    assert moved.store.payload["days"] == {}

    # A picked sensor missing at the start: the area waits for it, the spot source is never asked.
    hass.states.async_remove(SENSOR_A)
    waiting = Prices(hass, bundled, None, {"NL": "sensor.late_template"})
    assert await waiting.get() is None and waiting.spot.asked == []


async def test_a_choice_that_moves_before_the_restore_loses_no_other_areas_days(world) -> None:
    hass, bundled, _choices, _provider = world
    before = Prices(hass, bundled)
    await before.get()
    prices = Prices(hass, bundled, before.store.payload)
    prices.store.gate = asyncio.Event()
    await prices.choices.async_set_price_sensor("BE", SENSOR_A)
    await prices.store.entered.wait()
    assert prices.store.saves == 0
    prices.store.gate.set()
    await hass.async_block_till_done()
    assert prices.store.saves == 1 and prices.stored() == {("nordpool", None)} and prices.shown() == 0.05
