"""An area's prices from a sensor the person picks, whose attributes list the prices ahead (a "price sensor").

Many price integrations without an action keep the day's prices, and tomorrow's once out, in a sensor's attributes:
Frank Energie, the Nord Pool and ENTSO-E integrations from HACS, EPEX Spot, Energi Data Service, Ostrom and others.
Their attribute shapes differ, so SpotNav reads only the shapes it can read without guessing ([read_curve]):

* **a list of slots**: one attribute (any name) whose value is a list of mappings, each with a start
  (`start`, `start_time`, `startsAt`, `from`, `time`), optionally an end (`end`, `end_time`, `till`, `until`) and a
  number (`value`, `price`, `price_per_kwh`, `total`); a `…today` and `…tomorrow` pair (`raw_today` and
  `raw_tomorrow`, `prices_today` and `prices_tomorrow`) counts as one list, and `prices` beside the latter pair (the
  ENTSO-E integration from HACS holds all three) is the same list when they share slots and agree on each of them
  ([_same_prices]). Starts are aware ISO strings or datetimes;
* **a pair of plain number lists** `today` and `tomorrow` (the Nord Pool integration from HACS): positions from the
  area's local midnight, the step being the day's length over their count, read only when that is 15 or 60 minutes
  exactly.

Two different lists of slots, or none, is no shape: the sensor is refused when it is picked (the flow says so),
never read halfway. The unit is the sensor's `unit_of_measurement` ([unit_scale]): the area's currency (`EUR`, `€`,
`SEK`, or `kr` for a krona area) or its own minor unit (`ct`, `cent`, `c` for the euro, `öre` for the Swedish krona,
`øre` for the Norwegian and the Danish one, `p` for the pound) per kWh or MWh; a list whose
number is named `price_per_kwh` is per kWh whatever the state's unit. Anything else is refused. A non-euro day is
converted to EUR with the day's ECB rate, as Nord Pool's are.

The price is taken as the area's own price before its fees: for a spot sensor, the area's fees are added as for any
spot area. A sensor whose price is already all-in (a supplier's) needs the area's fees turned off; SpotNav cannot
tell the two apart from the attributes, and takes a price with no VAT on top as all-in: it says nothing of what a
sold kWh earns (`pricing/price_source.py:PriceSource.fiscal`). The sensor is chosen per area in the electricity price's settings and kept in
the installation's price store; it comes before every other source for that area (it is the person's own choice),
also while it is not there: the area then waits for it, and the files of another source or another sensor never count
(`pricing/price_repository.py`). A sensor that is not there, or holds today only from now on, gives no day and is no
failure: nothing was asked over the network, so nothing backs off (`price_sensor_unavailable`,
`price_sensor_partial_day`, as `zonneplan_partial_day`). A sensor is picked only if it holds the whole of today, and
never one of SpotNav's own ([readable]).
`src` is `sensor`. Nothing about the prices or the entity is logged.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Final, Protocol

from homeassistant.const import STATE_UNAVAILABLE, STATE_UNKNOWN
from homeassistant.core import HomeAssistant, State
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ... import time_zones
from ...const import DOMAIN
from ..area_catalogue import BundledCatalogue
from ..day_document import build_day_document
from ..relay_contract import AreaEntry, AreaPublication, PriceDocument
from . import DayFetch, market_today, ProviderKey
from .actions import instant, Refusal, Slot, whole_day
from .rates import DayRate, FX_SRC, RateSource

_LOGGER = logging.getLogger(__name__)

#: The names a slot's start, end and number go by in the integrations read.
START_KEYS: Final = ("start", "start_time", "startsAt", "from", "time")
END_KEYS: Final = ("end", "end_time", "till", "until")
VALUE_KEYS: Final = ("value", "price", "price_per_kwh", "total")
#: The `…today`/`…tomorrow` attribute pairs read as one list.
DAY_PAIRS: Final = (("raw_today", "raw_tomorrow"), ("prices_today", "prices_tomorrow"))
#: The one list that may stand beside a pair (named by its today) without being another shape: the pair's own slots.
WHOLE_LIST: Final = "prices"
WHOLE_LIST_PAIR: Final = "prices_today"

#: Currency signs as a sensor's unit may write them.
_SIGNS: Final = {"€": "EUR", "£": "GBP"}
#: Minor units, a hundredth of the major one, and the currencies each belongs to. A spelling that could be more than
#: one country's (`ore`) is not listed: it is refused, as any other unit.
_MINOR: Final[Mapping[str, frozenset[str]]] = {
    "ct": frozenset({"EUR"}),
    "cent": frozenset({"EUR"}),
    "cents": frozenset({"EUR"}),
    "c": frozenset({"EUR"}),
    "öre": frozenset({"SEK"}),
    "øre": frozenset({"NOK", "DKK"}),
    "p": frozenset({"GBP"}),
}

#: When a sensor's tomorrow is expected: the day-ahead auction (13:00 Brussels).
PUBLICATION: Final = AreaPublication(local_time=time(13, 0), tz="Europe/Brussels")

#: A sensor keeps no past day worth asking for.
HISTORY_REACH: Final = timedelta(0)

SRC: Final = "sensor"


@dataclass(frozen=True, slots=True)
class Curve:
    """What a sensor's attributes hold: slots (UTC starts), or plain daily lists keyed by `today`/`tomorrow`."""

    slots: tuple[Slot, ...] = ()
    today: tuple[float, ...] = ()
    tomorrow: tuple[float, ...] = ()


def _number(raw: Any) -> float | None:
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw):
        return None
    return float(raw)


def _slot_list(raw: Any) -> list[Slot] | None:
    """[raw] as slots when every item is a mapping with a start and a number; `None` when it is not such a list."""
    if not isinstance(raw, list) or not raw or not all(isinstance(item, Mapping) for item in raw):
        return None
    slots: list[Slot] = []
    for item in raw:
        start_key = next((key for key in START_KEYS if key in item), None)
        value_key = next((key for key in VALUE_KEYS if _number(item.get(key)) is not None), None)
        if start_key is None or value_key is None:
            return None
        end_key = next((key for key in END_KEYS if key in item), None)
        try:
            start = instant(item[start_key])
            end = None if end_key is None else instant(item[end_key])
        except Refusal:
            return None
        value = _number(item[value_key])
        assert value is not None
        slots.append(Slot(start, end, value))
    return slots


def _per_kwh_named(raw: Any) -> bool:
    return isinstance(raw, list) and bool(raw) and all(isinstance(item, Mapping) and "price_per_kwh" in item for item in raw)


def _same_prices(one: list[Slot], other: list[Slot]) -> bool:
    """Whether two lists share slots and say the same price (and end) for every slot they share."""
    held = {slot.start: slot for slot in one}
    shared = [(held[slot.start], slot) for slot in other if slot.start in held]
    return bool(shared) and all(
        mine.price == theirs.price and (mine.end is None or theirs.end is None or mine.end == theirs.end)
        for mine, theirs in shared
    )


def read_curve(attributes: Mapping[str, Any]) -> tuple[Curve, bool] | None:
    """The one shape the attributes hold, and whether its numbers are named per kWh; `None` when there is no shape
    or more than one."""
    paired = {name for pair in DAY_PAIRS for name in pair}
    families: list[tuple[list[Slot], bool]] = []
    for today, tomorrow in DAY_PAIRS:
        first = _slot_list(attributes.get(today))
        if first is None:
            continue
        slots = first + (_slot_list(attributes.get(tomorrow)) or [])
        per_kwh = _per_kwh_named(attributes.get(today))
        whole = _slot_list(attributes.get(WHOLE_LIST)) if today == WHOLE_LIST_PAIR else None
        if whole is not None and per_kwh == _per_kwh_named(attributes.get(WHOLE_LIST)) and _same_prices(slots, whole):
            slots, paired = slots + whole, paired | {WHOLE_LIST}
        families.append((slots, per_kwh))
    for name, raw in attributes.items():
        if name in paired:
            continue
        slots = _slot_list(raw)
        if slots is not None:
            families.append((slots, _per_kwh_named(raw)))
    if len(families) == 1:
        slots, per_kwh = families[0]
        return Curve(slots=tuple(slots)), per_kwh
    if families:
        return None
    today = attributes.get("today")
    if isinstance(today, list) and today and all(_number(value) is not None for value in today):
        tomorrow = attributes.get("tomorrow")
        later = (
            tuple(float(value) for value in tomorrow)
            if isinstance(tomorrow, list) and all(_number(value) is not None for value in tomorrow)
            else ()
        )
        return Curve(today=tuple(float(value) for value in today), tomorrow=later), False
    return None


def unit_scale(unit: Any, area: AreaEntry, *, per_kwh: bool) -> float | None:
    """The factor from the sensor's number to the area's currency per kWh, or `None` when the unit is not the
    area's money per kWh or MWh."""
    if not isinstance(unit, str) or "/" not in unit:
        return None
    money, _, energy = (part.strip() for part in unit.partition("/"))
    if per_kwh:
        energy = "kWh"
    if energy == "kWh":
        per = 1.0
    elif energy == "MWh":
        per = 1 / 1000
    else:
        return None
    money = _SIGNS.get(money, money)
    if money == area.currency or (money == "kr" and area.currency in ("SEK", "NOK", "DKK")):
        return per
    if area.currency in _MINOR.get(money.lower(), ()) or money == area.minor_unit:
        return per / 100
    return None


def day_bounds(area: AreaEntry, day: date) -> tuple[datetime, datetime]:
    """The area's local day, in UTC."""
    zone = time_zones.require_zone(area.tz)
    start = datetime.combine(day, time(0), tzinfo=zone)
    end = datetime.combine(day + timedelta(days=1), time(0), tzinfo=zone)
    return start.astimezone(dt_util.UTC), end.astimezone(dt_util.UTC)


def day_prices(state: State | None, area: AreaEntry, day: date, today: date) -> tuple[int, list[float]]:
    """The day's step in minutes and its prices in the area's currency per kWh, from a sensor's state. A sensor that
    is not there is `price_sensor_unavailable`, a today it does not hold whole is `price_sensor_partial_day`, a later
    day like that `not_published`; another shape or unit refuses it (`provider_refused`)."""
    if state is None:
        raise Refusal("price_sensor_unavailable")
    found = read_curve(state.attributes)
    if found is None:
        # A sensor that is down has lost its attributes: not another shape, nothing to read yet.
        down = state.state in (STATE_UNAVAILABLE, STATE_UNKNOWN)
        raise Refusal("price_sensor_unavailable" if down else "provider_refused")
    scale = unit_scale(state.attributes.get("unit_of_measurement"), area, per_kwh=found[1])
    if scale is None:
        raise Refusal("provider_refused")
    start, end = day_bounds(area, day)
    res, prices = whole_day(
        _slots(found[0], day, today, start, end),
        start,
        end,
        future=day > today,
        missing="price_sensor_partial_day",
    )
    return res, [value * scale for value in prices]


def readable(hass: HomeAssistant, entity_id: str, area: AreaEntry, now: datetime) -> bool:
    """Whether a sensor can be the area's price source (the flow's check): a shape and a unit SpotNav reads, holding
    the whole of the area's today, and not one of SpotNav's own sensors, which show the prices SpotNav holds and
    would wait for themselves."""
    entry = er.async_get(hass).async_get(entity_id)
    if entry is not None and entry.platform == DOMAIN:
        return False
    today = market_today(now, area.tz)
    try:
        day_prices(hass.states.get(entity_id), area, today, today)
    except Refusal:
        return False
    return True


class SensorChoices(Protocol):
    """Which sensor the person picked for an area (the price store)."""

    def price_sensor(self, area_id: str) -> str | None: ...

    def price_sensors(self) -> Mapping[str, str]: ...

    def add_price_sensor_listener(self, listener: Callable[[], None]) -> Callable[[], None]: ...


class PriceSensorProvider:
    """Day files from the attributes of the sensor picked for the area; no request of its own."""

    key: ProviderKey = "price_sensor"
    name: str = "Home Assistant sensor"
    url: str = "https://www.home-assistant.io/integrations/sensor/"
    publication: AreaPublication = PUBLICATION
    history_reach: timedelta | None = HISTORY_REACH

    def __init__(
        self,
        hass: HomeAssistant,
        bundled: BundledCatalogue,
        choices: SensorChoices,
        fx: RateSource | None,
        *,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self._hass = hass
        self._bundled = bundled
        self._choices = choices
        self._now = now if now is not None else dt_util.utcnow
        self._rate = DayRate(fx, self._now)

    def add_choice_listener(self, listener: Callable[[], None]) -> Callable[[], None]:
        return self._choices.add_price_sensor_listener(listener)

    def entity_for(self, area_id: str) -> str | None:
        return self._choices.price_sensor(area_id)

    def picked(self) -> Mapping[str, str]:
        """The sensor picked per area."""
        return self._choices.price_sensors()

    def serves(self, area_id: str) -> bool:
        """Whether a sensor is picked for the area. While it is not there (a template sensor still starting, an
        integration down) the area waits for it: no other source steps in, whose prices would mean something else."""
        return self.entity_for(area_id) is not None and self._bundled.catalogue.area(area_id) is not None

    def market_calendar(self, area_id: str) -> str | None:
        entry = self._bundled.catalogue.area(area_id)
        return None if entry is None else entry.tz

    def wants_again(self, area_id: str, document: PriceDocument) -> bool:
        return False

    async def async_fetch_day(self, area_id: str, market_day: date) -> DayFetch:
        entry = self._bundled.catalogue.area(area_id)
        entity_id = self.entity_for(area_id)
        if entry is None or entity_id is None:
            return DayFetch("failed", code="source_missing")
        now = self._now()
        try:
            res, prices = day_prices(self._hass.states.get(entity_id), entry, market_day, market_today(now, entry.tz))
        except Refusal as err:
            _LOGGER.debug("Price sensor %s %s: %s", area_id, market_day, err.code)
            if err.code in ("not_published", "price_sensor_unavailable", "price_sensor_partial_day"):
                # Nothing to read yet, and no request failed: no reason for the installation to back off.
                return DayFetch("not_published", code=err.code)
            return DayFetch("failed", code=err.code)
        start, _end = day_bounds(entry, market_day)
        fx, fx_date = await self._rate.async_rate(entry.currency, market_day)
        rate = None if not fx else fx.get(entry.currency)
        if entry.currency != "EUR" and not rate:
            return DayFetch("failed", code="fx_missing")
        document = build_day_document(
            area_id=area_id,
            market_day=market_day,
            tz=entry.tz,
            market_tz=entry.tz,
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


def _slots(curve: Curve, day: date, today: date, start: datetime, end: datetime) -> Iterable[Slot]:
    """The curve's slots; plain lists are placed from the local midnight of the day they belong to."""
    if curve.slots:
        return curve.slots
    values = curve.today if day == today else curve.tomorrow if day == today + timedelta(days=1) else ()
    if not values:
        return ()
    step = (end - start) / len(values)
    if step.total_seconds() % 60 or step.total_seconds() / 60 not in (15, 60):
        raise Refusal("provider_refused")
    return [Slot(start + step * index, start + step * (index + 1), value) for index, value in enumerate(values)]
