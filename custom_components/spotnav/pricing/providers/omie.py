"""Spain's and Portugal's day-ahead prices through Home Assistant's own `omie` integration.

SpotNav never calls OMIE itself: it asks the integration the person added, through its action
`omie.get_prices_for_date`, that installation's own client. No key is needed, where ENTSO-E needs one. What the
action takes and answers (Home Assistant core `homeassistant/components/omie/services.py` at commit
`d196f8e1c81f381e13aff5c16173a065e4d63d8a`, the same since 2026.9; library `pyomie` 1.1.3):

* `date` (required, the CET market day) and `countries` (`es`, `pt` or both); the integration allows one entry
  (`single_config_entry`), and the action reads the first loaded one;
* the answer is `{country: [{"start", "end", "price"}]}`: one entry per quarter-hour of the CET day (92, 96 or 100),
  `start` and `end` ISO strings in CET, `price` in EUR per kWh (the integration divides OMIE's EUR/MWh by 1000);
* a day OMIE has no file for yet (tomorrow before the auction's results) is a `ServiceValidationError` with the
  key `data_not_available`; no loaded entry is `entry_not_loaded`; a day before OMIE's quarter-hour market
  (1 October 2025) is `date_before_market_start`; OMIE unreachable is a `HomeAssistantError` (`cannot_connect`).

The areas are `ES` and `PT` (`routes.omie`: `es`, `pt`), whose day is the CET day (`Europe/Madrid`, the calendar
both areas are filed on). OMIE's day-ahead price is the same market coupling result ENTSO-E publishes for these
zones, so the files are the spot price with the person's own fees, like Nord Pool's. The answer becomes the relay's
`"v": 1` day document (`pricing/day_document.py`) in EUR (no rate), `src` `omie.es`. Nothing about the answer is
logged.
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
from .actions import action_ready, async_call, instant, price, Refusal, rows_of, Slot, whole_day

_LOGGER = logging.getLogger(__name__)

DOMAIN: Final = "omie"
ACTION: Final = "get_prices_for_date"

#: OMIE's day-ahead results follow the European market coupling (about 12:45 to 13:00 CET).
PUBLICATION: Final = AreaPublication(local_time=time(13, 0), tz="Europe/Brussels")

#: OMIE keeps every day since its quarter-hour market began; a year back is all SpotNav asks.
HISTORY_REACH: Final = timedelta(days=365)

#: Where the file says it came from (`src`).
SRC: Final = "omie.es"


class OmieProvider:
    """Day files from the `omie` integration's action, one call per file."""

    key: ProviderKey = "omie"
    #: What the card and the app call it, and where it is (attribution).
    name: str = "OMIE"
    url: str = "https://www.omie.es/"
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
        """Whether OMIE prices the area (it has an OMIE country in the bundled catalogue)."""
        routes = self._bundled.routes.get(area_id)
        return routes is not None and routes.omie is not None

    def loaded(self) -> bool:
        """Whether Home Assistant's OMIE is there to ask: an entry loaded and its action registered."""
        return action_ready(self._hass, DOMAIN, ACTION)

    def serves(self, area_id: str) -> bool:
        return self.has_route(area_id) and self.loaded()

    def market_calendar(self, area_id: str) -> str | None:
        routes = self._bundled.routes.get(area_id)
        return None if routes is None else routes.cet_market_tz

    def wants_again(self, area_id: str, document: PriceDocument) -> bool:
        """An OMIE day is in EUR and needs no rate: never asked for twice."""
        return False

    async def async_fetch_day(self, area_id: str, market_day: date) -> DayFetch:
        """One CET day for ES or PT; every expected failure is a code, never an exception."""
        routes = self._bundled.routes.get(area_id)
        entry = self._bundled.catalogue.area(area_id)
        if routes is None or routes.omie is None or entry is None:
            return DayFetch("failed", code="source_missing")
        if not self.loaded():
            return DayFetch("failed", code="omie_unavailable")
        zone = time_zones.require_zone(routes.cet_market_tz)
        start = datetime.combine(market_day, time(0), tzinfo=zone).astimezone(dt_util.UTC)
        end = datetime.combine(market_day + timedelta(days=1), time(0), tzinfo=zone).astimezone(dt_util.UTC)
        now = self._now()
        future = market_day > market_today(now, routes.cet_market_tz)
        try:
            answer = await async_call(
                self._hass,
                DOMAIN,
                ACTION,
                {"date": market_day.isoformat(), "countries": [routes.omie]},
                unavailable="omie_unavailable",
                error="omie_error",
            )
            res, prices = whole_day(
                _slots(rows_of(answer, routes.omie)), start, end, future=future, missing="omie_unavailable"
            )
        except Refusal as err:
            _LOGGER.debug("OMIE %s %s: %s", area_id, market_day, err.code)
            if err.key == "data_not_available" and future:
                return DayFetch("not_published", code="not_published")
            if err.key == "date_before_market_start":
                return DayFetch("failed", code="history_out_of_reach")
            if err.code == "not_published":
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
    slots: list[Slot] = []
    for row in rows:
        if not isinstance(row, dict):
            raise Refusal("provider_refused")
        slots.append(Slot(instant(row.get("start")), instant(row.get("end")), price(row.get("price"))))
    return slots
