"""The Netherlands' day-ahead price through Home Assistant's own `energyzero` integration, with a fake action.

The fake `energyzero.get_energy_prices` answers what the real one does (Home Assistant core
`homeassistant/components/energyzero/services.py` at `d196f8e1c81f381e13aff5c16173a065e4d63d8a`, library
`energyzero` 5.1.1): `{"prices": [{"price", "timestamp", "start", "end"}]}` with `str(datetime)` times in UTC and
EUR per kWh, only the slots that overlap the asked `start`..`end`; `ServiceValidationError` with `no_data` for a day
EnergyZero has nothing for yet. The prices are shaped from the library's own recorded answer
(`tests/fixtures/rest/electricity_quarter_response.json`: market 0.10069, all-in 0.20223, all-in with VAT
0.2446983 for one quarter-hour). No network.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ServiceValidationError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav import time_zones
from custom_components.spotnav.pricing.area_catalogue import async_load_bundled
from custom_components.spotnav.pricing.providers import choose_provider, ProviderRouter
from custom_components.spotnav.pricing.providers.energyzero import EnergyZeroProvider, ha_supports_action, MIN_HA
from custom_components.spotnav.pricing.providers.nordpool import NordPoolProvider
from custom_components.spotnav.pricing.relay_contract import parse_day

from .relay import Clock, register_nordpool_action

UTC = timezone.utc
AMSTERDAM = ZoneInfo("Europe/Amsterdam")
QUARTER = timedelta(minutes=15)

#: 12:00 in Amsterdam: today is out, tomorrow not yet.
NOW = datetime(2026, 12, 4, 11, 0, tzinfo=UTC)
TODAY = date(2026, 12, 4)
TOMORROW = date(2026, 12, 5)


def midnight(day: date) -> datetime:
    return datetime.combine(day, time(0), tzinfo=AMSTERDAM).astimezone(UTC)


class FakeEnergyZero:
    """The action over a held market series: filters to the asked span as the real one does."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.held: dict[datetime, float] = {}
        self.error: BaseException | None = None

    def publish(self, day: date) -> None:
        moment, end = midnight(day), midnight(day + timedelta(days=1))
        while moment < end:
            self.held[moment] = round(0.10069 + len(self.held) / 100000, 5)
            moment += QUARTER

    async def handle(self, call: ServiceCall) -> dict[str, Any]:
        self.calls.append(dict(call.data))
        if self.error is not None:
            raise self.error
        start = dt_util.parse_datetime(call.data["start"])
        end = dt_util.parse_datetime(call.data["end"])
        for day in {start.astimezone(AMSTERDAM).date(), end.astimezone(AMSTERDAM).date()}:
            if not any(instant.astimezone(AMSTERDAM).date() == day for instant in self.held):
                raise ServiceValidationError(translation_domain="energyzero", translation_key="no_data")
        return {
            "prices": [
                {"price": value, "timestamp": str(instant), "start": str(instant), "end": str(instant + QUARTER)}
                for instant, value in sorted(self.held.items())
                if instant + QUARTER > start and instant < end
            ]
        }


class World:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.clock = Clock(NOW)
        self.service = FakeEnergyZero()
        self.entry = MockConfigEntry(domain="energyzero", title="EnergyZero", data={})
        self.supported = True

    async def start(self, *, register: bool = True, nordpool: bool = False) -> None:
        await time_zones.async_resolve(["Europe/Amsterdam", "Europe/Brussels"])
        if register:
            self.hass.services.async_register(
                "energyzero", "get_energy_prices", self.service.handle, supports_response=SupportsResponse.ONLY
            )
        self.entry.add_to_hass(self.hass)
        self.entry.mock_state(self.hass, ConfigEntryState.LOADED)
        bundled = await async_load_bundled(self.hass)
        assert bundled is not None
        self.bundled = bundled
        self.provider = EnergyZeroProvider(self.hass, bundled, now=self.clock, supported=lambda: self.supported)
        self.nordpool = MockConfigEntry(domain="nordpool", title="Nord Pool", data={})
        if nordpool:
            register_nordpool_action(self.hass)
            self.nordpool.add_to_hass(self.hass)
            self.nordpool.mock_state(self.hass, ConfigEntryState.LOADED)
        self.router = ProviderRouter(NordPoolProvider(self.hass, bundled, None, now=self.clock), energyzero=self.provider)
        self.router.async_start(self.hass)


@pytest.fixture
async def world(hass: HomeAssistant) -> World:
    instance = World(hass)
    yield instance
    if hasattr(instance, "router"):
        instance.router.async_stop()
    # Home Assistant would unload a loaded entry at teardown, which imports the integration's library.
    for entry in (instance.entry, instance.nordpool):
        if entry.state is ConfigEntryState.LOADED:
            entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_nl_is_the_only_energyzero_area(world: World) -> None:
    await world.start()
    assert [area for area, routes in world.bundled.routes.items() if routes.energyzero] == ["NL"]


async def test_a_day_is_the_market_price_without_vat_on_the_amsterdam_day(world: World) -> None:
    await world.start()
    world.service.publish(TODAY)

    fetch = await world.provider.async_fetch_day("NL", TODAY)

    assert fetch.outcome == "fetched"
    (call,) = world.service.calls
    assert call == {
        "config_entry": world.entry.entry_id,
        "incl_vat": False,
        "price_type": "market",
        "interval": "quarter",
        "start": "2026-12-03T23:00:00+00:00",
        "end": "2026-12-04T22:59:59+00:00",
    }
    document = fetch.document
    assert document["area"] == "NL" and document["start"] == "2026-12-04T00:00:00+01:00" and document["res"] == 15
    assert document["prices"][0] == 0.10069 and len(document["prices"]) == 96 and document["src"] == "energyzero.nl"
    assert parse_day(document, area_id="NL", day=TODAY).covers_whole_day()


async def test_today_is_asked_alone_while_tomorrow_is_not_out(world: World) -> None:
    # Asking up to the next midnight would ask for tomorrow too, and fail the whole call.
    await world.start()
    world.service.publish(TODAY)
    assert (await world.provider.async_fetch_day("NL", TODAY)).outcome == "fetched"
    assert (await world.provider.async_fetch_day("NL", TOMORROW)).outcome == "not_published"
    world.service.publish(TOMORROW)
    assert (await world.provider.async_fetch_day("NL", TOMORROW)).outcome == "fetched"


async def test_today_without_prices_and_energyzero_down_are_codes(world: World) -> None:
    await world.start()
    assert (await world.provider.async_fetch_day("NL", TODAY)).code == "energyzero_unavailable"
    world.service.error = TimeoutError()
    assert (await world.provider.async_fetch_day("NL", TODAY)).code == "energyzero_error"
    assert (await world.provider.async_fetch_day("BE", TODAY)).code == "source_missing"


async def test_an_older_home_assistant_is_not_asked(world: World) -> None:
    # Before 2026.10 the action has no price type or quarter-hours and its rows no end.
    world.supported = False
    await world.start()
    assert world.router.provider_for("NL") is None
    assert (await world.provider.async_fetch_day("NL", TODAY)).code == "energyzero_unavailable"
    assert world.service.calls == []
    assert MIN_HA == (2026, 10) and isinstance(ha_supports_action(), bool)


async def test_nord_pool_comes_first_and_energyzero_before_a_key(world: World) -> None:
    await world.start()
    assert world.router.provider_for("NL") is world.provider
    assert world.router.source_status("NL").notice is None
    common = {"nordpool_serves": True, "entsoe_serves": True, "entsoe_key_usable": True, "energyzero_serves": True}
    assert choose_provider(**common, nordpool_loaded=True) == "nordpool"
    assert choose_provider(**common, nordpool_loaded=False) == "energyzero"


async def test_with_nord_pool_loaded_it_is_used_for_nl(world: World) -> None:
    await world.start(nordpool=True)
    assert world.router.source_status("NL").key == "nordpool"


async def test_without_its_action_energyzero_does_not_count(world: World) -> None:
    await world.start(register=False)
    assert world.router.provider_for("NL") is None
    assert world.router.source_status("NL").notice.code == "add_nordpool"
