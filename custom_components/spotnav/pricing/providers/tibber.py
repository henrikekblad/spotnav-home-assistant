"""Tibber's price per home through Home Assistant's own `tibber` integration.

SpotNav never calls Tibber itself: it asks the integration the person added, through its action `tibber.get_prices`.
What the action takes and answers (Home Assistant core `homeassistant/components/tibber/services.py` at commit
`d196f8e1c81f381e13aff5c16173a065e4d63d8a`, the same shape in 2026.9; library `pyTibber` 0.39.1,
`tibber/home.py` and `tibber/gql_queries.py`):

* `start` and `end` (optional strings, read as datetimes in Home Assistant's zone); no config entry, the first entry
  is asked. The answer is `{"prices": {home name: [{"start_time", "price"}]}}` for every active home: `start_time`
  the slot's start as Tibber states it (an ISO string with its offset), `price` Tibber's `total` in the home's own
  currency per kWh, no end. The home's name is its app nickname, else its first address line;
* the integration holds only today and tomorrow (`priceInfo(resolution: QUARTER_HOURLY)`, `today` and `tomorrow`,
  asked again when the held prices do not reach the current day or, from 13:00, tomorrow), in quarter-hours. A day
  it does not hold is an empty list; tomorrow before Tibber has it too;
* the answer does not say the currency. The integration's *Electricity price* sensor per home (platform `tibber`,
  translation key `electricity_price`, its device named after the home) has the unit `{currency}/kWh`; SpotNav reads
  each home's currency from it, so that sensor must be enabled (it is by default);
* Tibber's `total` is "energy + taxes", where its API documents the tax part as "guarantee of origin certificate,
  energy tax (Sweden only) and VAT". So the price is all-in retail, and each country's area says what it holds
  (`included`): Sweden VAT; Norway VAT (the electricity levy is on the grid bill); the Netherlands VAT
  and energy tax; Germany VAT, taxes and grid fees (Tibber Germany bills the network charges in its price). The last
  three are what Tibber's customers report, not read from Tibber's own documents. For Sweden's energy tax two sources
  disagree: the reference above says the tax part holds it, while a comparison of the API's answer with the market's
  price (github.com/switsys/Home-Energy, pull request 22) found it missing; Sweden's grid companies have collected
  that tax since 2018. Neither is confirmed here, so the tax is not locked: `SE-TIBBER` suggests it, with its VAT
  (nothing adds VAT to a fee where the price holds VAT), and the person checks the grid bill.

The areas are one per country Tibber sells in (`SE-TIBBER`, `NO-TIBBER`, `DE-TIBBER`, `NL-TIBBER`, `routes.tibber`),
each in the country's currency. The area is served by the Tibber home whose price sensor is in that currency; two
homes in one currency are pooled by instant and refused when their prices differ (a home must then be chosen in
Tibber, as SpotNav does not know which one charges). A day is the area's own calendar day. The prices are converted
to EUR with the day's ECB rate and written beside it, as for Octopus; without a rate the day is refused
(`fx_missing`) and asked again. The integration keeps no past day ([HISTORY_REACH]). `src` is `tibber.com`. Nothing
about the prices or the home is logged.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util

from ... import time_zones
from ..area_catalogue import BundledCatalogue
from ..day_document import build_day_document
from ..relay_contract import AreaPublication, PriceDocument
from . import DayFetch, market_today, ProviderKey
from .actions import action_ready, async_call, instant, loaded_entry_ids, price, Refusal, Slot, whole_day
from .rates import DayRate, FX_SRC, RateSource

_LOGGER = logging.getLogger(__name__)

DOMAIN: Final = "tibber"
ACTION: Final = "get_prices"

#: The per-home price sensor's translation key; its unit names the home's currency.
PRICE_SENSOR_KEY: Final = "electricity_price"
_UNIT = re.compile(r"^([A-Z]{3})/kWh$")

#: Tibber has the next day shortly after the 13:00 Brussels auction.
PUBLICATION: Final = AreaPublication(local_time=time(13, 0), tz="Europe/Brussels")

#: The integration holds today and tomorrow only: a past day cannot be asked for.
HISTORY_REACH: Final = timedelta(0)

#: Where the file says it came from (`src`).
SRC: Final = "tibber.com"


class TibberProvider:
    """Day files of one Tibber home's prices from the `tibber` integration's action, one call per file."""

    key: ProviderKey = "tibber"
    #: What the card and the app call it, and where it is (attribution).
    name: str = "Tibber"
    url: str = "https://tibber.com/"
    publication: AreaPublication = PUBLICATION
    history_reach: timedelta | None = HISTORY_REACH

    def __init__(
        self,
        hass: HomeAssistant,
        bundled: BundledCatalogue,
        fx: RateSource | None,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._hass = hass
        self._bundled = bundled
        self._now = now if now is not None else dt_util.utcnow
        self._rate = DayRate(fx, self._now)

    def has_route(self, area_id: str) -> bool:
        """Whether the area is a Tibber country's area."""
        routes = self._bundled.routes.get(area_id)
        return routes is not None and routes.tibber

    def loaded(self) -> bool:
        """Whether Home Assistant's Tibber is there to ask: an entry loaded and its action registered."""
        return action_ready(self._hass, DOMAIN, ACTION)

    def serves(self, area_id: str) -> bool:
        """Whether a Tibber home in the area's currency is there to read."""
        entry = self._bundled.catalogue.area(area_id)
        return self.has_route(area_id) and entry is not None and self.loaded() and bool(self.homes(entry.currency))

    def homes(self, currency: str) -> list[str]:
        """The names of the Tibber homes priced in [currency], from their price sensors, in order."""
        registry = er.async_get(self._hass)
        devices = dr.async_get(self._hass)
        found: set[str] = set()
        for entry_id in loaded_entry_ids(self._hass, DOMAIN):
            for entity in er.async_entries_for_config_entry(registry, entry_id):
                if entity.platform != DOMAIN or entity.domain != "sensor" or entity.disabled:
                    continue
                if entity.translation_key != PRICE_SENSOR_KEY or entity.device_id is None:
                    continue
                device = devices.async_get(entity.device_id)
                if device is None or not device.name:
                    continue
                if _currency(self._unit(entity)) == currency:
                    found.add(device.name)
        return sorted(found)

    def _unit(self, entity: er.RegistryEntry) -> Any:
        state = self._hass.states.get(entity.entity_id)
        unit = None if state is None else state.attributes.get("unit_of_measurement")
        return unit if unit is not None else entity.unit_of_measurement

    def market_calendar(self, area_id: str) -> str | None:
        routes = self._bundled.routes.get(area_id)
        return None if routes is None else routes.cet_market_tz

    def wants_again(self, area_id: str, document: PriceDocument) -> bool:
        """A day is refused without its rate, so a held one never lacks it."""
        return False

    async def async_fetch_day(self, area_id: str, market_day: date) -> DayFetch:
        """One day of the area's Tibber home; every expected failure is a code, never an exception."""
        routes = self._bundled.routes.get(area_id)
        entry = self._bundled.catalogue.area(area_id)
        if routes is None or not routes.tibber or entry is None:
            return DayFetch("failed", code="source_missing")
        homes = self.homes(entry.currency) if self.loaded() else []
        if not homes:
            return DayFetch("failed", code="tibber_unavailable")
        zone = time_zones.require_zone(routes.cet_market_tz)
        start = datetime.combine(market_day, time(0), tzinfo=zone).astimezone(dt_util.UTC)
        end = datetime.combine(market_day + timedelta(days=1), time(0), tzinfo=zone).astimezone(dt_util.UTC)
        now = self._now()
        future = market_day > market_today(now, routes.cet_market_tz)
        data = {"start": start.isoformat(), "end": end.isoformat()}
        try:
            answer = await async_call(
                self._hass, DOMAIN, ACTION, data, unavailable="tibber_unavailable", error="tibber_error"
            )
            res, prices = whole_day(_slots(answer, homes), start, end, future=future, missing="tibber_unavailable")
        except Refusal as err:
            _LOGGER.debug("Tibber %s %s: %s", area_id, market_day, err.code)
            if err.code == "not_published":
                return DayFetch("not_published", code="not_published")
            return DayFetch("failed", code=err.code)
        fx, fx_date = await self._rate.async_rate(entry.currency, market_day)
        rate = None if not fx else fx.get(entry.currency)
        if entry.currency != "EUR" and not rate:
            # A EUR price is the contract, and a guessed rate would be a wrong price: refused, asked again.
            return DayFetch("failed", code="fx_missing")
        document = build_day_document(
            area_id=area_id,
            market_day=market_day,
            tz=entry.tz,
            market_tz=routes.cet_market_tz,
            start=start,
            res=res,
            prices_eur_kwh=[value / rate if rate else value for value in prices],
            fx=fx,
            fx_date=fx_date,
            fx_src=FX_SRC if fx else None,
            src=SRC,
            published=None,
            retrieved=now,
        )
        return DayFetch("fetched", document=document)


def _currency(unit: Any) -> str | None:
    match = _UNIT.match(unit) if isinstance(unit, str) else None
    return None if match is None else match.group(1)


def _slots(answer: Any, homes: list[str]) -> list[Slot]:
    """The slots of the homes asked for; a home the answer lacks has none (it has no prices now)."""
    by_home = answer.get("prices") if isinstance(answer, dict) else None
    if not isinstance(by_home, dict):
        raise Refusal("provider_refused")
    slots: list[Slot] = []
    for home in homes:
        rows = by_home.get(home, [])
        if not isinstance(rows, list):
            raise Refusal("provider_refused")
        for row in rows:
            if not isinstance(row, dict):
                raise Refusal("provider_refused")
            slots.append(Slot(instant(row.get("start_time")), None, price(row.get("price"))))
    return slots
