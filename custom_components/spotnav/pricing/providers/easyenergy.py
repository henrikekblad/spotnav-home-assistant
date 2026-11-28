"""easyEnergy's dynamic tariff in the Netherlands through Home Assistant's own `easyenergy` integration.

SpotNav never calls easyEnergy itself: it asks the integration the person added, through its action
`easyenergy.get_energy_usage_prices`. What the action takes and answers (Home Assistant core
`homeassistant/components/easyenergy/services.py` at commit `d196f8e1c81f381e13aff5c16173a065e4d63d8a`, the same
fields since 2026.6; library `easyenergy` 3.0.1):

* `config_entry` (required), `incl_vat`, `start` and `end` (dates or aware datetimes, read on the Amsterdam day; with
  a datetime the answer keeps the slots that overlap the span), `granularity` (`hour` or `quarter`) and
  `price_type` (`market` or `invoice`);
* the answer is `{"prices": [{"timestamp", "price"}]}`: `timestamp` the slot's start as `str(datetime)` in UTC, no
  end (the step is the distance between starts), `price` in EUR per kWh;
* any failure of easyEnergy's API, "no prices for this period" (tomorrow before it is out) included, is one
  `HomeAssistantError` with the key `fetch_prices_error`.

What the price types hold, read from easyEnergy's own answer (`tests/fixtures/energy.json` of the library, one hour:
`price` 0.11549, `priceIncVat` 0.13975, `energyTax` 0.11085, `purchasePrice` 0.02178, `invoicePrice` 0.27238):
`invoice` is what an easyEnergy customer is billed per kWh, the market price with VAT plus the energy tax and
easyEnergy's purchase fee, both with VAT (0.13975 + 0.11085 + 0.02178). That is the number read, for the area
`NL-EASYENERGY` (`routes.easyenergy`); the catalogue says what it includes (`included: ["vat", "tax"]`), so nothing
is added for them, and the spot area `NL` keeps its own days. `incl_vat` does not change the invoice price.

A day is the Amsterdam day, in quarter-hours. Since a missing day and an unreachable API look alike, a day after
today that fails is "not published yet" (it drives no backoff); today that fails is a failure. The answer becomes
the relay's `"v": 1` day document (`pricing/day_document.py`) in EUR (no rate), `src` `easyenergy.com`. Nothing about
the answer is logged.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ... import time_zones
from ..area_catalogue import BundledCatalogue
from ..day_document import build_day_document
from ..relay_contract import AreaPublication, PriceDocument
from . import DayFetch, market_today, ProviderKey
from .actions import action_ready, async_call, instant, loaded_entry_id, price, Refusal, rows_of, Slot, whole_day

_LOGGER = logging.getLogger(__name__)

DOMAIN: Final = "easyenergy"
ACTION: Final = "get_energy_usage_prices"

#: easyEnergy's next day follows the day-ahead auction (13:00 Brussels).
PUBLICATION: Final = AreaPublication(local_time=time(13, 0), tz="Europe/Brussels")

#: easyEnergy answers past days too; a year back is all SpotNav asks.
HISTORY_REACH: Final = timedelta(days=365)

#: Where the file says it came from (`src`).
SRC: Final = "easyenergy.com"


class EasyEnergyProvider:
    """Day files of easyEnergy's tariff from the `easyenergy` integration's action, one call per file."""

    key: ProviderKey = "easyenergy"
    #: What the card and the app call it, and where it is (attribution).
    name: str = "easyEnergy"
    url: str = "https://www.easyenergy.com/"
    publication: AreaPublication = PUBLICATION
    history_reach: timedelta | None = HISTORY_REACH

    def __init__(
        self,
        hass: HomeAssistant,
        bundled: BundledCatalogue,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._hass = hass
        self._bundled = bundled
        self._now = now if now is not None else dt_util.utcnow

    def has_route(self, area_id: str) -> bool:
        """Whether the area is easyEnergy's tariff (`NL-EASYENERGY`)."""
        routes = self._bundled.routes.get(area_id)
        return routes is not None and routes.easyenergy

    def loaded(self) -> bool:
        """Whether Home Assistant's easyEnergy is there to ask: an entry loaded and its action registered."""
        return action_ready(self._hass, DOMAIN, ACTION)

    def serves(self, area_id: str) -> bool:
        return self.has_route(area_id) and self.loaded()

    def market_calendar(self, area_id: str) -> str | None:
        routes = self._bundled.routes.get(area_id)
        return None if routes is None else routes.cet_market_tz

    def wants_again(self, area_id: str, document: PriceDocument) -> bool:
        """An easyEnergy day is in EUR and needs no rate: never asked for twice."""
        return False

    async def async_fetch_day(self, area_id: str, market_day: date) -> DayFetch:
        """One Amsterdam day of easyEnergy's tariff; every expected failure is a code, never an exception."""
        routes = self._bundled.routes.get(area_id)
        entry = self._bundled.catalogue.area(area_id)
        if routes is None or not routes.easyenergy or entry is None:
            return DayFetch("failed", code="source_missing")
        config_entry = loaded_entry_id(self._hass, DOMAIN)
        if config_entry is None or not self.loaded():
            return DayFetch("failed", code="easyenergy_unavailable")
        zone = time_zones.require_zone(routes.cet_market_tz)
        start = datetime.combine(market_day, time(0), tzinfo=zone).astimezone(dt_util.UTC)
        end = datetime.combine(market_day + timedelta(days=1), time(0), tzinfo=zone).astimezone(dt_util.UTC)
        now = self._now()
        future = market_day > market_today(now, routes.cet_market_tz)
        data = {
            "config_entry": config_entry,
            "incl_vat": True,
            "price_type": "invoice",
            "granularity": "quarter",
            # The day's first and last instant: the action reads `end` as a day and asks easyEnergy through it.
            "start": start.isoformat(),
            "end": (end - timedelta(seconds=1)).isoformat(),
        }
        try:
            answer = await async_call(
                self._hass, DOMAIN, ACTION, data, unavailable="easyenergy_unavailable", error="easyenergy_error"
            )
            res, prices = whole_day(
                _slots(rows_of(answer, "prices")), start, end, future=future, missing="easyenergy_unavailable"
            )
        except Refusal as err:
            _LOGGER.debug("easyEnergy %s %s: %s", area_id, market_day, err.code)
            if err.code == "not_published" or (future and err.key == "fetch_prices_error"):
                return DayFetch("not_published", code="not_published")
            return DayFetch("failed", code=err.code)
        document = build_day_document(
            area_id=area_id,
            market_day=market_day,
            tz=entry.tz,
            market_tz=routes.cet_market_tz,
            start=start,
            res=res,
            prices_eur_kwh=prices,
            fx=None,
            fx_date=None,
            fx_src=None,
            src=SRC,
            published=None,
            retrieved=now,
        )
        return DayFetch("fetched", document=document)


def _slots(rows: list[Any]) -> list[Slot]:
    """The answer's rows; their end is the next one's start ([whole_day] reads the step from the starts)."""
    slots: list[Slot] = []
    for row in rows:
        if not isinstance(row, dict):
            raise Refusal("provider_refused")
        slots.append(Slot(instant(row.get("timestamp")), None, price(row.get("price"))))
    return slots
