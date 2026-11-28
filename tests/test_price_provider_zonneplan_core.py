"""Zonneplan's tariff through Home Assistant's own `zonneplan` integration, beside the HACS one.

The fake `zonneplan.get_electricity_prices` answers what the real one does (Home Assistant core
`homeassistant/components/zonneplan/services.py` at `d196f8e1c81f381e13aff5c16173a065e4d63d8a`, in 2026.12.0b0):
`{"prices": [{"start", "end", "price"}]}` with ISO strings and the tax-included price in EUR per kWh, for the
`interval` asked (`hour` or `quarter`); `ServiceValidationError` (`no_electricity_prices`) before the first fetch.
The coordinator's chart runs from today's midnight or from the current slot to the end of what is published. No
network.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav import time_zones
from custom_components.spotnav.pricing.area_catalogue import async_load_bundled
from custom_components.spotnav.pricing.providers import ProviderRouter
from custom_components.spotnav.pricing.providers.nordpool import NordPoolProvider
from custom_components.spotnav.pricing.providers.zonneplan import ZonneplanProvider
from custom_components.spotnav.pricing.relay_contract import parse_day

from .relay import Clock, register_nordpool_action

UTC = timezone.utc
AMSTERDAM = ZoneInfo("Europe/Amsterdam")
AREA = "NL-ZONNEPLAN"
QUARTER = timedelta(minutes=15)

#: 12:00 in Amsterdam: today's tariff is out, tomorrow's not yet.
NOW = datetime(2026, 12, 4, 11, 0, tzinfo=UTC)
TODAY = date(2026, 12, 4)
TOMORROW = date(2026, 12, 5)


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=AMSTERDAM).astimezone(UTC)


def chart(first: datetime, last: datetime, *, price=lambda index: 0.21 + index / 10000) -> list[dict[str, Any]]:
    """The action's rows from [first] to [last], quarter-hours, Amsterdam ISO strings."""
    rows = []
    moment = first
    while moment < last:
        rows.append(
            {
                "start": moment.astimezone(AMSTERDAM).isoformat(),
                "end": (moment + QUARTER).astimezone(AMSTERDAM).isoformat(),
                "price": price(len(rows)),
            }
        )
        moment += QUARTER
    return rows


class World:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.clock = Clock(NOW)
        self.entry = MockConfigEntry(domain="zonneplan", title="Zonneplan", data={})
        self.hacs_entry = MockConfigEntry(domain="zonneplan_one", title="Zonneplan (HACS)", data={})
        self.answer: Any = []
        self.calls: list[dict[str, Any]] = []

    async def handle(self, call: ServiceCall) -> dict[str, Any]:
        self.calls.append(dict(call.data))
        if isinstance(self.answer, BaseException):
            raise self.answer
        return {"prices": self.answer}

    async def start(self, *, action: bool = True, hacs: bool = False) -> None:
        await self.hass.config.async_set_time_zone("Europe/Amsterdam")
        await time_zones.async_resolve(["Europe/Amsterdam", "Europe/Brussels"])
        if action:
            self.hass.services.async_register(
                "zonneplan", "get_electricity_prices", self.handle, supports_response=SupportsResponse.ONLY
            )
        self.entry.add_to_hass(self.hass)
        self.entry.mock_state(self.hass, ConfigEntryState.LOADED)
        if hacs:
            self.hacs_entry.add_to_hass(self.hass)
            sensor = er.async_get(self.hass).async_get_or_create(
                "sensor",
                "zonneplan_one",
                "conn_current_quarter_hourly_electricity_tariff",
                config_entry=self.hacs_entry,
            )
            self.hacs_entry.mock_state(self.hass, ConfigEntryState.LOADED)
            rows = [
                {
                    "start_date": instant,
                    "end_date": instant + QUARTER,
                    "price_tax_included": {"amount": 9_990_000},
                }
                for instant in (midnight(TODAY) + QUARTER * index for index in range(96))
            ]
            self.hass.states.async_set(sensor.entity_id, "0.999", {"forecast": rows})
        bundled = await async_load_bundled(self.hass)
        assert bundled is not None
        self.provider = ZonneplanProvider(self.hass, bundled, now=self.clock)
        self.provider.refresh()
        register_nordpool_action(self.hass)
        self.nordpool = MockConfigEntry(domain="nordpool", title="Nord Pool", data={})
        self.nordpool.add_to_hass(self.hass)
        self.nordpool.mock_state(self.hass, ConfigEntryState.LOADED)
        self.router = ProviderRouter(NordPoolProvider(self.hass, bundled, None, now=self.clock), zonneplan=self.provider)
        self.router.async_start(self.hass)


@pytest.fixture
async def world(hass: HomeAssistant) -> World:
    instance = World(hass)
    yield instance
    if hasattr(instance, "router"):
        instance.router.async_stop()
    # Home Assistant would unload a loaded entry at teardown, which imports the integration's library.
    for entry in (instance.entry, instance.hacs_entry, getattr(instance, "nordpool", None)):
        if entry is not None and entry.state is ConfigEntryState.LOADED:
            entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_today_comes_from_the_core_action_in_quarter_hours(world: World) -> None:
    await world.start()
    world.answer = chart(midnight(TODAY), midnight(TOMORROW))

    fetch = await world.provider.async_fetch_day(AREA, TODAY)

    assert fetch.outcome == "fetched"
    assert world.calls == [{"config_entry": world.entry.entry_id, "interval": "quarter"}]
    document = fetch.document
    assert document["start"] == "2026-12-04T00:00:00+01:00" and document["res"] == 15
    assert document["prices"][:2] == [0.21, 0.2101] and document["src"] == "zonneplan.nl"
    assert parse_day(document, area_id=AREA, day=TODAY).covers_whole_day()


async def test_the_core_action_comes_before_the_hacs_sensor(world: World) -> None:
    await world.start(hacs=True)
    world.answer = chart(midnight(TODAY), midnight(TOMORROW))

    fetch = await world.provider.async_fetch_day(AREA, TODAY)

    assert fetch.outcome == "fetched" and fetch.document["prices"][0] == 0.21


async def test_a_core_entry_without_the_action_is_not_counted(world: World) -> None:
    # Home Assistant 2026.10 and 2026.11 have the integration but not its action.
    await world.start(action=False)
    assert not world.provider.serves(AREA)
    assert world.router.provider_for(AREA) is None
    # The notice still offers the HACS integration, the one that gives this Home Assistant a tariff.
    assert world.router.source_status(AREA).notice.code == "add_zonneplan"


async def test_without_the_action_the_hacs_sensor_is_read(world: World) -> None:
    await world.start(action=False, hacs=True)
    fetch = await world.provider.async_fetch_day(AREA, TODAY)
    assert fetch.outcome == "fetched" and fetch.document["prices"][0] == 0.999


async def test_tomorrow_follows_the_afternoon_and_a_mid_day_today_is_not_a_day(world: World) -> None:
    await world.start()
    # The chart starts at the current quarter-hour: today is not whole, tomorrow not out.
    world.answer = chart(NOW, midnight(TOMORROW))
    assert (await world.provider.async_fetch_day(AREA, TODAY)).code == "zonneplan_partial_day"
    assert (await world.provider.async_fetch_day(AREA, TOMORROW)).outcome == "not_published"
    world.answer = chart(NOW, midnight(TOMORROW + timedelta(days=1)))
    fetch = await world.provider.async_fetch_day(AREA, TOMORROW)
    assert fetch.outcome == "fetched" and len(fetch.document["prices"]) == 96


async def test_no_prices_yet_is_unavailable(world: World) -> None:
    await world.start()
    world.answer = ServiceValidationError(translation_domain="zonneplan", translation_key="no_electricity_prices")
    fetch = await world.provider.async_fetch_day(AREA, TODAY)
    assert (fetch.outcome, fetch.code) == ("failed", "zonneplan_unavailable")


async def test_the_router_serves_the_zonneplan_area_and_hints_on_nl_with_the_core_integration(world: World) -> None:
    await world.start()
    assert world.router.provider_for(AREA) is world.provider
    assert world.router.source_status(AREA).notice is None
    status = world.router.source_status("NL")
    assert status.key == "nordpool" and status.notice is not None and status.notice.code == "zonneplan_area"
