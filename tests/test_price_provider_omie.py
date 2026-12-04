"""Spain's and Portugal's day-ahead prices through Home Assistant's own `omie` integration, with a fake action.

The fake `omie.get_prices_for_date` answers what the real one does (Home Assistant core
`homeassistant/components/omie/services.py` at `d196f8e1c81f381e13aff5c16173a065e4d63d8a`, library `pyomie` 1.1.3):
`{country: [{"start", "end", "price"}]}` for the CET day, ISO strings in CET, EUR per kWh, one row per
quarter-hour; `ServiceValidationError` with `data_not_available` for a day OMIE has no file for yet, and
`HomeAssistantError` with `cannot_connect` when OMIE is down. No network.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.spotnav import time_zones
from custom_components.spotnav.pricing.area_catalogue import async_load_bundled
from custom_components.spotnav.pricing.providers import choose_provider, ProviderRouter
from custom_components.spotnav.pricing.providers.notices import source_notice, SourceFacts
from custom_components.spotnav.pricing.providers.omie import OmieProvider
from custom_components.spotnav.pricing.relay_contract import parse_day

from .relay import Clock

UTC = timezone.utc
CET = ZoneInfo("CET")
MADRID = ZoneInfo("Europe/Madrid")

#: 11:00 in Madrid on a Friday: today is out, tomorrow not yet.
NOW = datetime(2026, 10, 30, 10, 0, tzinfo=UTC)
TODAY = date(2026, 10, 30)
TOMORROW = date(2026, 10, 31)
#: The autumn clock change in the CET zone: a day of 100 quarter-hours.
LONG_DAY = date(2026, 10, 25)


def rows(day: date, *, price=None) -> list[dict[str, Any]]:
    """One CET day as the action lists it: CET ISO strings, EUR/kWh (OMIE's EUR/MWh over 1000)."""
    start = datetime(day.year, day.month, day.day, tzinfo=MADRID).astimezone(UTC)
    following = day + timedelta(days=1)
    end = datetime(following.year, following.month, following.day, tzinfo=MADRID).astimezone(UTC)
    out: list[dict[str, Any]] = []
    moment = start
    while moment < end:
        index = len(out)
        out.append(
            {
                "start": moment.astimezone(CET).isoformat(),
                "end": (moment + timedelta(minutes=15)).astimezone(CET).isoformat(),
                "price": (85.12 + index) / 1000 if price is None else price(index),
            }
        )
        moment += timedelta(minutes=15)
    return out


class FakeOmie:
    """`omie.get_prices_for_date`: answers per (country, date); records every call's data."""

    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []
        self.answers: dict[tuple[str, str], Any] = {}

    def serve(self, country: str, day: date, answer: Any) -> None:
        self.answers[(country, day.isoformat())] = answer

    async def handle(self, call: ServiceCall) -> dict[str, Any]:
        self.calls.append(dict(call.data))
        day = call.data["date"]
        out: dict[str, Any] = {}
        for country in call.data["countries"]:
            answer = self.answers.get((country, day))
            if answer is None:
                raise ServiceValidationError(translation_domain="omie", translation_key="data_not_available")
            if isinstance(answer, BaseException):
                raise answer
            out[country] = answer
        return out


class World:
    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.clock = Clock(NOW)
        self.service = FakeOmie()
        self.entry = MockConfigEntry(domain="omie", title="OMIE", data={})

    async def start(self, *, loaded: bool = True, register: bool = True) -> None:
        await time_zones.async_resolve(["Europe/Madrid", "Europe/Lisbon", "Europe/Brussels"])
        if register:
            self.hass.services.async_register(
                "omie", "get_prices_for_date", self.service.handle, supports_response=SupportsResponse.ONLY
            )
        self.entry.add_to_hass(self.hass)
        if loaded:
            self.entry.mock_state(self.hass, ConfigEntryState.LOADED)
        bundled = await async_load_bundled(self.hass)
        assert bundled is not None
        self.bundled = bundled
        self.provider = OmieProvider(self.hass, bundled, now=self.clock)
        self.router = ProviderRouter(omie=self.provider)


@pytest.fixture
async def world(hass: HomeAssistant) -> World:
    instance = World(hass)
    yield instance
    # Home Assistant would unload a loaded entry at teardown, which imports the integration's library.
    instance.entry.mock_state(hass, ConfigEntryState.NOT_LOADED)


async def test_the_bundled_routes_send_spain_and_portugal_to_omie(world: World) -> None:
    await world.start()
    assert world.bundled.routes["ES"].omie == "es" and world.bundled.routes["PT"].omie == "pt"
    assert world.bundled.routes["ES-PVPC"].omie is None and world.bundled.routes["FR"].omie is None


async def test_a_spanish_day_is_the_cet_day_in_euro(world: World) -> None:
    await world.start()
    world.service.serve("es", TODAY, rows(TODAY))

    fetch = await world.provider.async_fetch_day("ES", TODAY)

    assert fetch.outcome == "fetched"
    document = fetch.document
    assert world.service.calls == [{"date": "2026-10-30", "countries": ["es"]}]
    assert document["area"] == "ES" and document["date"] == "2026-10-30" and document["tz"] == "Europe/Madrid"
    assert document["start"] == "2026-10-30T00:00:00+01:00" and document["res"] == 15
    assert document["prices"][:2] == [0.08512, 0.08612] and len(document["prices"]) == 96
    assert document["fx"] == {} and document["src"] == "omie.es"
    assert parse_day(document, area_id="ES", day=TODAY).covers_whole_day()


async def test_a_portuguese_day_is_filed_on_the_madrid_calendar(world: World) -> None:
    await world.start()
    world.service.serve("pt", TODAY, rows(TODAY))

    fetch = await world.provider.async_fetch_day("PT", TODAY)

    assert fetch.outcome == "fetched"
    assert fetch.document["tz"] == "Europe/Lisbon" and fetch.document["market_tz"] == "Europe/Madrid"
    assert parse_day(fetch.document, area_id="PT", day=TODAY).covers_whole_day()


async def test_the_long_autumn_day_has_a_hundred_quarter_hours(world: World) -> None:
    await world.start()
    world.service.serve("es", LONG_DAY, rows(LONG_DAY))

    fetch = await world.provider.async_fetch_day("ES", LONG_DAY)

    assert fetch.outcome == "fetched" and len(fetch.document["prices"]) == 100
    assert parse_day(fetch.document, area_id="ES", day=LONG_DAY).covers_whole_day()


async def test_tomorrow_before_the_auction_is_not_published_yet(world: World) -> None:
    await world.start()
    fetch = await world.provider.async_fetch_day("ES", TOMORROW)
    assert (fetch.outcome, fetch.code) == ("not_published", "not_published")
    # Today with no file is no "not yet": it is out, so it is a failure.
    fetch = await world.provider.async_fetch_day("ES", TODAY)
    assert (fetch.outcome, fetch.code) == ("failed", "omie_unavailable")


async def test_omie_down_and_omie_not_set_up_are_codes(world: World) -> None:
    await world.start()
    world.service.serve("es", TODAY, HomeAssistantError(translation_domain="omie", translation_key="cannot_connect"))
    assert (await world.provider.async_fetch_day("ES", TODAY)).code == "omie_error"
    world.entry.mock_state(world.hass, ConfigEntryState.NOT_LOADED)
    assert (await world.provider.async_fetch_day("ES", TODAY)).code == "omie_unavailable"
    assert (await world.provider.async_fetch_day("FR", TODAY)).code == "source_missing"


async def test_a_day_before_the_quarter_hour_market_is_out_of_reach(world: World) -> None:
    await world.start()
    world.service.serve(
        "es",
        date(2025, 9, 1),
        ServiceValidationError(translation_domain="omie", translation_key="date_before_market_start"),
    )
    assert (await world.provider.async_fetch_day("ES", date(2025, 9, 1))).code == "history_out_of_reach"


@pytest.mark.parametrize(
    "damage",
    [
        lambda day: day[:10] + day[11:],  # a gap
        lambda day: [{**row, "price": "cheap"} for row in day],
        lambda day: [{**row, "start": "yesterday"} for row in day],
        lambda day: [*day[:-1], {**day[-1], "end": day[-1]["start"]}],  # a mixed step
    ],
)
async def test_an_answer_that_is_no_whole_day_is_refused(world: World, damage) -> None:
    await world.start()
    world.service.serve("es", TODAY, damage(rows(TODAY)))
    assert (await world.provider.async_fetch_day("ES", TODAY)).code == "provider_refused"


async def test_the_router_takes_omie_before_a_key_and_only_while_it_is_there(world: World) -> None:
    await world.start(loaded=False)
    assert world.router.provider_for("ES") is None
    world.entry.mock_state(world.hass, ConfigEntryState.LOADED)
    assert world.router.provider_for("ES") is world.provider
    assert world.router.provider_for("PT") is world.provider
    assert world.router.provider_for("ES-PVPC") is None and world.router.provider_for("FR") is None
    assert world.router.source_status("ES").key == "omie" and world.router.source_status("ES").notice is None


async def test_omie_from_another_integration_without_its_action_does_not_count(world: World) -> None:
    await world.start(register=False)
    assert world.router.provider_for("ES") is None


def test_the_rule_puts_omie_after_nord_pool_and_before_entsoe() -> None:
    common = {"nordpool_serves": False, "nordpool_loaded": False, "entsoe_serves": True, "entsoe_key_usable": True}
    assert choose_provider(**common, omie_serves=True) == "omie"
    assert choose_provider(**common, omie_serves=False) == "entsoe"


def test_without_omie_spain_keeps_its_key_notice() -> None:
    spain = {"entsoe_route": True, "omie_route": True}
    assert source_notice(SourceFacts(**spain, omie_ready=True)) is None
    assert source_notice(SourceFacts(**spain)).code == "add_entsoe_key"
    assert source_notice(SourceFacts(**spain, entsoe_key="ok")) is None
