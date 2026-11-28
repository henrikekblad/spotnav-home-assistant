"""easyEnergy's tariff through Home Assistant's own `easyenergy` integration, with a fake action.

The fake `easyenergy.get_energy_usage_prices` answers what the real one does (Home Assistant core
`homeassistant/components/easyenergy/services.py` at `d196f8e1c81f381e13aff5c16173a065e4d63d8a`, library
`easyenergy` 3.0.1): `{"prices": [{"timestamp", "price"}]}`, the slot's start as `str(datetime)` in UTC and no
end, only the slots that overlap the asked span; one `HomeAssistantError` (`fetch_prices_error`) for any failure,
"no prices yet" included. The invoice prices are shaped from the library's recorded answer
(`tests/fixtures/energy.json`: market 0.11549, with VAT 0.13975, energy tax 0.11085, purchase fee 0.02178, invoice
0.27238 for one hour). No network.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav import time_zones
from custom_components.spotnav.pricing.area_catalogue import async_load_bundled
from custom_components.spotnav.pricing.providers import ProviderRouter
from custom_components.spotnav.pricing.providers.easyenergy import EasyEnergyProvider
from custom_components.spotnav.pricing.relay_contract import parse_day

from .relay import Clock

UTC = timezone.utc
AMSTERDAM = ZoneInfo("Europe/Amsterdam")
QUARTER = timedelta(minutes=15)
AREA = "NL-EASYENERGY"

#: 12:00 in Amsterdam: today is out, tomorrow not yet.
NOW = datetime(2026, 12, 4, 11, 0, tzinfo=UTC)
TODAY = date(2026, 12, 4)
TOMORROW = date(2026, 12, 5)


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=AMSTERDAM).astimezone(UTC)


def invoice(index: int) -> float:
    """The invoice price: the market price with VAT, plus energy tax and purchase fee with VAT."""
    return round(0.13975 + index / 100000 + 0.11085 + 0.02178, 5)


class FakeEasyEnergy:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.held: dict[datetime, float] = {}
        self.error: BaseException | None = None

    def publish(self, day: date) -> None:
        moment, end = midnight(day), midnight(day + timedelta(days=1))
        while moment < end:
            self.held[moment] = invoice(len(self.held))
            moment += QUARTER

    async def handle(self, call: ServiceCall) -> dict[str, Any]:
        self.calls.append(dict(call.data))
        if self.error is not None:
            raise self.error
        start = dt_util.parse_datetime(call.data["start"])
        end = dt_util.parse_datetime(call.data["end"])
        rows = [(instant, value) for instant, value in sorted(self.held.items()) if start <= instant < end]
        if not rows:
            # easyEnergy's "no prices for this period" reaches the action as its one error.
            raise HomeAssistantError(translation_domain="easyenergy", translation_key="fetch_prices_error")
        return {"prices": [{"timestamp": str(instant), "price": value} for instant, value in rows]}


class World:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.clock = Clock(NOW)
        self.service = FakeEasyEnergy()
        self.entry = MockConfigEntry(domain="easyenergy", title="easyEnergy", data={})

    async def start(self, *, register: bool = True) -> None:
        await time_zones.async_resolve(["Europe/Amsterdam", "Europe/Brussels"])
        if register:
            self.hass.services.async_register(
                "easyenergy", "get_energy_usage_prices", self.service.handle, supports_response=SupportsResponse.ONLY
            )
        self.entry.add_to_hass(self.hass)
        self.entry.mock_state(self.hass, ConfigEntryState.LOADED)
        bundled = await async_load_bundled(self.hass)
        assert bundled is not None
        self.bundled = bundled
        self.provider = EasyEnergyProvider(self.hass, bundled, now=self.clock)
        self.router = ProviderRouter(easyenergy=self.provider)


@pytest.fixture
async def world(hass: HomeAssistant) -> World:
    instance = World(hass)
    yield instance
    # Home Assistant would unload a loaded entry at teardown, which imports the integration's library.
    if instance.entry.state is ConfigEntryState.LOADED:
        instance.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_the_area_is_all_in_and_apart_from_nl(world: World) -> None:
    await world.start()
    area = world.bundled.catalogue.area(AREA)
    assert area.name == "Netherlands – easyEnergy" and area.currency == "EUR" and area.included == ("vat", "tax")
    assert world.bundled.routes[AREA].easyenergy and not world.bundled.routes["NL"].easyenergy


async def test_a_day_is_the_invoice_price_on_the_amsterdam_day(world: World) -> None:
    await world.start()
    world.service.publish(TODAY)

    fetch = await world.provider.async_fetch_day(AREA, TODAY)

    assert fetch.outcome == "fetched"
    (call,) = world.service.calls
    assert call == {
        "config_entry": world.entry.entry_id,
        "incl_vat": True,
        "price_type": "invoice",
        "granularity": "quarter",
        "start": "2026-12-03T23:00:00+00:00",
        "end": "2026-12-04T22:59:59+00:00",
    }
    document = fetch.document
    assert document["start"] == "2026-12-04T00:00:00+01:00" and document["res"] == 15
    assert document["prices"][0] == 0.27238 and len(document["prices"]) == 96 and document["src"] == "easyenergy.com"
    assert parse_day(document, area_id=AREA, day=TODAY).covers_whole_day()


async def test_tomorrow_that_fails_is_not_out_yet_but_today_that_fails_is_a_failure(world: World) -> None:
    await world.start()
    assert (await world.provider.async_fetch_day(AREA, TOMORROW)).outcome == "not_published"
    fetch = await world.provider.async_fetch_day(AREA, TODAY)
    assert (fetch.outcome, fetch.code) == ("failed", "easyenergy_error")
    world.service.publish(TODAY)
    world.service.publish(TOMORROW)
    assert (await world.provider.async_fetch_day(AREA, TOMORROW)).outcome == "fetched"


async def test_a_day_in_hours_is_read_in_hours(world: World) -> None:
    await world.start()
    start = midnight(TODAY)
    world.service.held = {start + timedelta(hours=hour): 0.27 + hour / 1000 for hour in range(24)}
    fetch = await world.provider.async_fetch_day(AREA, TODAY)
    assert fetch.outcome == "fetched" and fetch.document["res"] == 60 and len(fetch.document["prices"]) == 24


async def test_a_gap_is_refused(world: World) -> None:
    await world.start()
    world.service.publish(TODAY)
    del world.service.held[midnight(TODAY) + timedelta(hours=5)]
    assert (await world.provider.async_fetch_day(AREA, TODAY)).code == "provider_refused"


async def test_the_router_serves_the_area_while_the_action_is_there(world: World) -> None:
    await world.start(register=False)
    assert world.router.provider_for(AREA) is None
    assert world.router.source_status(AREA).notice.code == "source_missing"
    assert (await world.provider.async_fetch_day(AREA, TODAY)).code == "easyenergy_unavailable"
    world.hass.services.async_register(
        "easyenergy", "get_energy_usage_prices", world.service.handle, supports_response=SupportsResponse.ONLY
    )
    assert world.router.provider_for(AREA) is world.provider
    assert world.router.source_status(AREA).key == "easyenergy" and world.router.source_status(AREA).notice is None
    assert world.router.provider_for("NL") is None
