"""A Tibber home's price through Home Assistant's own `tibber` integration, with a fake action and price sensors.

The fake `tibber.get_prices` answers what the real one does (Home Assistant core
`homeassistant/components/tibber/services.py` at `d196f8e1c81f381e13aff5c16173a065e4d63d8a`, library `pyTibber`
0.39.1): `{"prices": {home name: [{"start_time", "price"}]}}`, `start_time` as Tibber's API states `startsAt`
(`2026-12-04T00:00:00.000+01:00`), `price` Tibber's `total` in the home's currency, only the slots from `start` to
before `end`, today and tomorrow only, quarter-hours (`priceInfo(resolution: QUARTER_HOURLY)`). Each home has the
integration's *Electricity price* sensor (`sensor.py`: platform `tibber`, translation key `electricity_price`, unique
id the home id, its device named after the home, unit `{currency}/kWh`). No network.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav import time_zones
from custom_components.spotnav.planning.auto_settings import AreaAutoSettings, FiscalOverride
from custom_components.spotnav.planning.planner import effective_minor_per_kwh
from custom_components.spotnav.pricing.area_catalogue import async_load_bundled
from custom_components.spotnav.pricing.price_points import default_fee_mode, fiscal_for
from custom_components.spotnav.pricing.providers import ProviderRouter
from custom_components.spotnav.pricing.providers.tibber import TibberProvider
from custom_components.spotnav.pricing.relay_contract import parse_day

from .relay import Clock

UTC = timezone.utc
STOCKHOLM = ZoneInfo("Europe/Stockholm")
QUARTER = timedelta(minutes=15)
SEK_RATE = 11.0
RATE_DAY = date(2026, 12, 3)

#: 12:00 in Stockholm: today is out, tomorrow not yet.
NOW = datetime(2026, 12, 4, 11, 0, tzinfo=UTC)
TODAY = date(2026, 12, 4)
TOMORROW = date(2026, 12, 5)


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=STOCKHOLM).astimezone(UTC)


def starts_at(instant: datetime) -> str:
    """Tibber's `startsAt`: local time with milliseconds and the offset."""
    return instant.astimezone(STOCKHOLM).isoformat(timespec="milliseconds")


class FakeRates:
    def __init__(self) -> None:
        self.rates = {"SEK": SEK_RATE}

    def rate_for(self, currency: str, day: date) -> tuple[float, date] | None:
        rate = self.rates.get(currency)
        return None if rate is None else (rate, RATE_DAY)

    async def async_start(self) -> None:
        return None

    async def async_refresh(self) -> bool:
        return False


class FakeTibber:
    """The action over the homes' held prices (today and tomorrow, as `price_total`)."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.homes: dict[str, dict[str, float]] = {}
        self.error: BaseException | None = None

    def publish(self, home: str, day: date, base: float = 1.25) -> None:
        held = self.homes.setdefault(home, {})
        moment, end = midnight(day), midnight(day + timedelta(days=1))
        while moment < end:
            held[starts_at(moment)] = round(base + len(held) / 1000, 4)
            moment += QUARTER

    async def handle(self, call: ServiceCall) -> dict[str, Any]:
        self.calls.append(dict(call.data))
        if self.error is not None:
            raise self.error
        start = dt_util.as_local(dt_util.parse_datetime(call.data["start"]))
        end = dt_util.as_local(dt_util.parse_datetime(call.data["end"]))
        return {
            "prices": {
                home: [
                    {"start_time": key, "price": value}
                    for key, value in held.items()
                    if start <= datetime.fromisoformat(key) < end
                ]
                for home, held in self.homes.items()
            }
        }


class World:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.clock = Clock(NOW)
        self.service = FakeTibber()
        self.rates = FakeRates()
        self.entry = MockConfigEntry(domain="tibber", title="Tibber", data={})

    def home(self, name: str, unit: str, home_id: str) -> str:
        """One home's price sensor, registered as the integration registers it."""
        device = dr.async_get(self.hass).async_get_or_create(
            config_entry_id=self.entry.entry_id, identifiers={("tibber", home_id)}, name=name
        )
        entity = er.async_get(self.hass).async_get_or_create(
            "sensor",
            "tibber",
            home_id,
            config_entry=self.entry,
            device_id=device.id,
            translation_key="electricity_price",
            unit_of_measurement=unit,
        )
        self.hass.states.async_set(entity.entity_id, "1.3", {"unit_of_measurement": unit})
        return entity.entity_id

    async def start(self, *, register: bool = True) -> None:
        await time_zones.async_resolve(["Europe/Stockholm", "Europe/Oslo", "Europe/Berlin", "Europe/Brussels"])
        await self.hass.config.async_set_time_zone("Europe/Stockholm")
        if register:
            self.hass.services.async_register(
                "tibber", "get_prices", self.service.handle, supports_response=SupportsResponse.ONLY
            )
        self.entry.add_to_hass(self.hass)
        self.entry.mock_state(self.hass, ConfigEntryState.LOADED)
        bundled = await async_load_bundled(self.hass)
        assert bundled is not None
        self.bundled = bundled
        self.provider = TibberProvider(self.hass, bundled, self.rates, now=self.clock)
        self.router = ProviderRouter(tibber=self.provider)


@pytest.fixture
async def world(hass: HomeAssistant) -> World:
    instance = World(hass)
    yield instance
    # Home Assistant would unload a loaded entry at teardown, which imports the integration's library.
    if instance.entry.state is ConfigEntryState.LOADED:
        instance.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_one_area_per_tibber_country_in_its_currency(world: World) -> None:
    await world.start()
    found = {
        area: (world.bundled.catalogue.area(area).currency, world.bundled.catalogue.area(area).included)
        for area, routes in world.bundled.routes.items()
        if routes.tibber
    }
    assert found == {
        "SE-TIBBER": ("SEK", ("vat",)),
        "NO-TIBBER": ("NOK", ("vat",)),
        "DE-TIBBER": ("EUR", ("vat", "tax", "grid_fee")),
        "NL-TIBBER": ("EUR", ("vat", "tax")),
    }


async def test_a_swedish_home_is_read_in_kronor_and_filed_in_euro_with_the_rate(world: World) -> None:
    await world.start()
    world.home("Villan", "SEK/kWh", "home-1")
    world.service.publish("Villan", TODAY)

    fetch = await world.provider.async_fetch_day("SE-TIBBER", TODAY)

    assert fetch.outcome == "fetched"
    assert world.service.calls == [{"start": "2026-12-03T23:00:00+00:00", "end": "2026-12-04T23:00:00+00:00"}]
    document = fetch.document
    assert document["area"] == "SE-TIBBER" and document["tz"] == "Europe/Stockholm" and document["res"] == 15
    assert document["fx"] == {"SEK": SEK_RATE} and document["fx_date"] == "2026-12-03" and document["src"] == "tibber.com"
    assert document["prices"][0] == round(1.25 / SEK_RATE, 5) and len(document["prices"]) == 96
    assert parse_day(document, area_id="SE-TIBBER", day=TODAY).covers_whole_day()


async def test_a_home_in_another_currency_does_not_serve_the_area(world: World) -> None:
    await world.start()
    world.home("Hytta", "NOK/kWh", "home-2")
    world.service.publish("Hytta", TODAY)
    assert world.router.provider_for("SE-TIBBER") is None
    assert world.router.provider_for("NO-TIBBER") is world.provider
    assert (await world.provider.async_fetch_day("SE-TIBBER", TODAY)).code == "tibber_unavailable"
    # Kronor without a rate: refused, never guessed.
    assert (await world.provider.async_fetch_day("NO-TIBBER", TODAY)).code == "fx_missing"


async def test_two_homes_in_one_currency_must_agree(world: World) -> None:
    await world.start()
    world.home("Villan", "SEK/kWh", "home-1")
    world.home("Stugan", "SEK/kWh", "home-3")
    world.service.publish("Villan", TODAY)
    world.service.publish("Stugan", TODAY)
    assert (await world.provider.async_fetch_day("SE-TIBBER", TODAY)).outcome == "fetched"
    world.service.homes["Stugan"] = {}
    world.service.publish("Stugan", TODAY, base=2.0)
    assert (await world.provider.async_fetch_day("SE-TIBBER", TODAY)).code == "provider_refused"


async def test_tomorrow_before_tibber_has_it_is_not_published(world: World) -> None:
    await world.start()
    world.home("Villan", "SEK/kWh", "home-1")
    world.service.publish("Villan", TODAY)
    assert (await world.provider.async_fetch_day("SE-TIBBER", TOMORROW)).outcome == "not_published"
    world.service.publish("Villan", TOMORROW)
    assert (await world.provider.async_fetch_day("SE-TIBBER", TOMORROW)).outcome == "fetched"
    # Yesterday is gone from the integration.
    fetch = await world.provider.async_fetch_day("SE-TIBBER", TODAY - timedelta(days=1))
    assert (fetch.outcome, fetch.code) == ("failed", "tibber_unavailable")


async def test_tibber_down_is_a_code(world: World) -> None:
    await world.start()
    world.home("Villan", "SEK/kWh", "home-1")
    world.service.error = HomeAssistantError(translation_domain="tibber", translation_key="get_prices_timeout")
    assert (await world.provider.async_fetch_day("SE-TIBBER", TODAY)).code == "tibber_error"


async def test_the_router_and_notice_follow_the_integration(world: World) -> None:
    await world.start(register=False)
    world.home("Villan", "SEK/kWh", "home-1")
    assert world.router.provider_for("SE-TIBBER") is None
    assert world.router.source_status("SE-TIBBER").notice.code == "source_missing"
    world.hass.services.async_register("tibber", "get_prices", world.service.handle, supports_response=SupportsResponse.ONLY)
    status = world.router.source_status("SE-TIBBER")
    assert (status.key, status.notice) == ("tibber", None)
    # The spot areas are not Tibber's.
    assert world.router.provider_for("SE3") is None


async def test_swedens_energy_tax_is_added_once_with_its_vat_and_no_more(world: World) -> None:
    """The price holds VAT, so the suggested tax is 36 öre with 25 % VAT, and nothing is added on top of it."""
    await world.start()
    area = world.bundled.catalogue.area("SE-TIBBER")
    assert area.suggested_tax == 45 and area.vat_percent is None
    # As a new price starts: the area's suggestions where it has one, and everything else off.
    assert {name: default_fee_mode(area, name) for name in ("vat", "tax", "transfer")} == {
        "vat": "off", "tax": "suggested", "transfer": "off",
    }
    on = FiscalOverride(enabled=True, value=None)
    row = AreaAutoSettings(area_id=area.id, vat=FiscalOverride(enabled=True, value=25.0), tax=on, transfer=FiscalOverride())
    fiscal = fiscal_for(row, area)
    # 1 kr from Tibber and 45 öre: 145 öre, with VAT left out even where a VAT rate is stored.
    assert fiscal is not None and effective_minor_per_kwh(1.0, fiscal) == pytest.approx(145.0)
    own = fiscal_for(replace(row, tax=FiscalOverride(enabled=True, value=31.25)), area)
    assert own is not None and effective_minor_per_kwh(1.0, own) == pytest.approx(131.25)
