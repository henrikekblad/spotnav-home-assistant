"""The Netherlands' day-ahead price through Home Assistant's own `energyzero` integration, without a key.

SpotNav never calls EnergyZero itself: it asks the integration the person added (EnergyZero, or ANWB Energie,
which Home Assistant lists as a brand of the same integration) through its action `energyzero.get_energy_prices`.
What the action takes and answers (Home Assistant core `homeassistant/components/energyzero/services.py` at commit
`d196f8e1c81f381e13aff5c16173a065e4d63d8a`, the same shape since 2026.10; library `energyzero` 5.1.1):

* `config_entry` (required; one entry is allowed), `incl_vat` (required), `start` and `end` (dates or aware
  datetimes; the answer keeps only the slots that overlap them), `price_type` (`market` or `all_in`) and
  `interval` (`hour` or `quarter`). `price_type` and `interval` came in Home Assistant 2026.10; before it the action
  answered market hours only, without `start` and `end` per row, so SpotNav asks it from 2026.10 on ([MIN_HA]);
* the answer is `{"prices": [{"price", "timestamp", "start", "end"}]}`, the times as `str(datetime)` in UTC, the
  price in EUR per kWh;
* a day EnergyZero has no prices for yet is a `ServiceValidationError` with the key `no_data`.

What the price types hold, read from EnergyZero's own answer (`tests/fixtures/rest/electricity_quarter_response.json`
of the library): `market` is the day-ahead price without VAT; `all_in` is the market price plus the energy tax,
nothing else (no supplier's purchase fee), and `all_in` with VAT is that times 1.21. So EnergyZero adds nothing the
area `NL`'s own fees do not hold already (its VAT and energy-tax suggestions): SpotNav reads `market` without VAT and
files it as the spot price of `NL`, the same day Nord Pool and ENTSO-E give, with the person's fees on top. Where Nord
Pool is set up it is used first; EnergyZero comes before an ENTSO-E key.

The day is the Amsterdam day (`routes.cet_market_tz`), in quarter-hours. The answer becomes the relay's `"v": 1` day
document (`pricing/day_document.py`) in EUR (no rate), `src` `energyzero.nl`. Nothing about the answer is logged.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import date, datetime, time, timedelta
from typing import Any, Final

from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ... import time_zones
from ..area_catalogue import BundledCatalogue
from ..day_document import build_day_document
from ..relay_contract import AreaPublication, PriceDocument
from . import DayFetch, market_today, ProviderKey
from .actions import action_ready, async_call, instant, loaded_entry_id, price, Refusal, rows_of, Slot, whole_day

_LOGGER = logging.getLogger(__name__)

DOMAIN: Final = "energyzero"
ACTION: Final = "get_energy_prices"

#: The first Home Assistant whose action takes `price_type` and `interval` and states each row's end.
MIN_HA: Final[tuple[int, int]] = (2026, 10)

#: EnergyZero follows the day-ahead auction (13:00 Brussels).
PUBLICATION: Final = AreaPublication(local_time=time(13, 0), tz="Europe/Brussels")

#: EnergyZero answers past days too; a year back is all SpotNav asks.
HISTORY_REACH: Final = timedelta(days=365)

#: Where the file says it came from (`src`).
SRC: Final = "energyzero.nl"


def ha_supports_action() -> bool:
    """Whether this Home Assistant's EnergyZero action has the price type and the quarter-hours SpotNav asks."""
    running: tuple[int, int] = (int(MAJOR_VERSION), int(MINOR_VERSION))
    return running >= MIN_HA


class EnergyZeroProvider:
    """Day files of the area NL from the `energyzero` integration's action, one call per file."""

    key: ProviderKey = "energyzero"
    #: What the card and the app call it, and where it is (attribution).
    name: str = "EnergyZero"
    url: str = "https://www.energyzero.nl/"
    publication: AreaPublication = PUBLICATION
    history_reach: timedelta | None = HISTORY_REACH

    def __init__(
        self,
        hass: HomeAssistant,
        bundled: BundledCatalogue,
        *,
        now: Callable[[], datetime] | None = None,
        supported: Callable[[], bool] = ha_supports_action,
    ) -> None:
        self._hass = hass
        self._bundled = bundled
        self._now = now if now is not None else dt_util.utcnow
        self._supported = supported

    def has_route(self, area_id: str) -> bool:
        """Whether EnergyZero prices the area (an EnergyZero route in the bundled catalogue: NL)."""
        routes = self._bundled.routes.get(area_id)
        return routes is not None and routes.energyzero

    def loaded(self) -> bool:
        """Whether Home Assistant's EnergyZero is there to ask: an entry loaded, its action registered, and a Home
        Assistant whose action answers quarter-hours."""
        return self._supported() and action_ready(self._hass, DOMAIN, ACTION)

    def serves(self, area_id: str) -> bool:
        return self.has_route(area_id) and self.loaded()

    def market_calendar(self, area_id: str) -> str | None:
        routes = self._bundled.routes.get(area_id)
        return None if routes is None else routes.cet_market_tz

    def wants_again(self, area_id: str, document: PriceDocument) -> bool:
        """An EnergyZero day is in EUR and needs no rate: never asked for twice."""
        return False

    async def async_fetch_day(self, area_id: str, market_day: date) -> DayFetch:
        """One Amsterdam day for NL; every expected failure is a code, never an exception."""
        routes = self._bundled.routes.get(area_id)
        entry = self._bundled.catalogue.area(area_id)
        if routes is None or not routes.energyzero or entry is None:
            return DayFetch("failed", code="source_missing")
        config_entry = loaded_entry_id(self._hass, DOMAIN)
        if config_entry is None or not self.loaded():
            return DayFetch("failed", code="energyzero_unavailable")
        zone = time_zones.require_zone(routes.cet_market_tz)
        start = datetime.combine(market_day, time(0), tzinfo=zone).astimezone(dt_util.UTC)
        end = datetime.combine(market_day + timedelta(days=1), time(0), tzinfo=zone).astimezone(dt_util.UTC)
        now = self._now()
        future = market_day > market_today(now, routes.cet_market_tz)
        data = {
            "config_entry": config_entry,
            "incl_vat": False,
            "price_type": "market",
            "interval": "quarter",
            # The day's first and last instant: an end at the next midnight would ask for the next day as well,
            # which fails the whole call while that day is not out.
            "start": start.isoformat(),
            "end": (end - timedelta(seconds=1)).isoformat(),
        }
        try:
            answer = await async_call(
                self._hass, DOMAIN, ACTION, data, unavailable="energyzero_unavailable", error="energyzero_error"
            )
            res, prices = whole_day(
                _slots(rows_of(answer, "prices")), start, end, future=future, missing="energyzero_unavailable"
            )
        except Refusal as err:
            _LOGGER.debug("EnergyZero %s %s: %s", area_id, market_day, err.code)
            if err.code == "not_published" or (err.key == "no_data" and future):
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
