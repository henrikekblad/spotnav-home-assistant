"""What the providers that ask a Home Assistant integration's own action for prices share.

OMIE, Tibber, EnergyZero, easyEnergy and Zonneplan's built-in integration each register an action that answers a
list of prices for a span of time. SpotNav asks it for one market day at a time, as it asks Nord Pool, and builds
the day file from the answer:

* [async_call]: one call, bounded in time, every expected failure a [Refusal] with a stable code (never the
  answer's or the error's text); a refusal the integration words itself keeps its translation key, so the provider
  can read "no data for that day yet" as not published rather than as a failure;
* [whole_day]: the answer's slots, cut to the market day, back to back from midnight to the day's end, in one
  step. A day after today with nothing, or only part, is not published yet; a gap inside the day, a mixed step, a
  price that is not a number or two prices for one slot refuse the answer. SpotNav never fills in a price;
* [loaded_entry_id], [action_ready]: whether the integration is there to ask (a loaded entry, its action
  registered).

Pure apart from the `hass` handed in; nothing about an answer is logged.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

import voluptuous as vol
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceNotFound, ServiceValidationError
from homeassistant.util import dt as dt_util

from . import FailureCode

#: One call, bounded: the integration's own client has its timeout, this bounds the wait for it.
REQUEST_TIMEOUT_S: Final = 30.0

#: The steps a day may come in, in minutes.
RESOLUTIONS: Final = (15, 30, 60)

#: A price beyond this (in the answer's currency per kWh) is not a price.
MAX_ABS_PRICE: Final = 1000.0


class Refusal(Exception):
    """An answer that is not a day file: its stable code, and the integration's own translation key if it gave one."""

    def __init__(self, code: FailureCode, key: str | None = None) -> None:
        super().__init__(code)
        self.code: FailureCode = code
        self.key = key


@dataclass(frozen=True, slots=True)
class Slot:
    """One priced interval as an answer lists it: its start (UTC), its end when the answer gives one, its price."""

    start: datetime
    end: datetime | None
    price: float


def loaded_entry_id(hass: HomeAssistant, domain: str) -> str | None:
    """The first loaded config entry of an integration, or `None`."""
    for entry in hass.config_entries.async_entries(domain):
        if entry.state is ConfigEntryState.LOADED:
            return entry.entry_id
    return None


def loaded_entry_ids(hass: HomeAssistant, domain: str) -> list[str]:
    """Every loaded config entry of an integration, in Home Assistant's order."""
    entries = hass.config_entries.async_entries(domain)
    return [entry.entry_id for entry in entries if entry.state is ConfigEntryState.LOADED]


def action_ready(hass: HomeAssistant, domain: str, action: str) -> bool:
    """Whether an integration is there to ask: an entry loaded and its action registered."""
    return loaded_entry_id(hass, domain) is not None and hass.services.has_service(domain, action)


async def async_call(
    hass: HomeAssistant,
    domain: str,
    action: str,
    data: dict[str, Any],
    *,
    unavailable: FailureCode,
    error: FailureCode,
) -> Any:
    """The action's answer. A missing action or entry is [unavailable]; no answer in time, or the integration's own
    failure, is [error]; a request the action's schema refuses is `provider_refused`. A `ServiceValidationError`
    keeps its translation key (the provider decides what "no data" means for the day it asked)."""
    try:
        async with asyncio.timeout(REQUEST_TIMEOUT_S):
            return await hass.services.async_call(domain, action, data, blocking=True, return_response=True)
    except TimeoutError as err:
        raise Refusal(error) from err
    except ServiceNotFound as err:
        raise Refusal(unavailable) from err
    except ServiceValidationError as err:
        raise Refusal(unavailable, getattr(err, "translation_key", None)) from err
    except vol.Invalid as err:
        raise Refusal("provider_refused") from err
    except HomeAssistantError as err:
        raise Refusal(error, getattr(err, "translation_key", None)) from err


def instant(raw: Any) -> datetime:
    """An aware instant from an answer (an ISO string or a datetime), in UTC; anything else refuses it."""
    if isinstance(raw, str):
        raw = dt_util.parse_datetime(raw)
    if not isinstance(raw, datetime) or raw.tzinfo is None:
        raise Refusal("provider_refused")
    return raw.astimezone(dt_util.UTC)


def price(raw: Any) -> float:
    """A finite number within reason; anything else refuses the answer."""
    if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(raw) or abs(raw) > MAX_ABS_PRICE:
        raise Refusal("provider_refused")
    return float(raw)


def rows_of(answer: Any, key: str) -> list[Any]:
    """The list an answer holds under [key]; any other shape refuses it."""
    if not isinstance(answer, dict) or not isinstance(answer.get(key), list):
        raise Refusal("provider_refused")
    return answer[key]


def whole_day(
    slots: Iterable[Slot],
    start: datetime,
    end: datetime,
    *,
    future: bool,
    missing: FailureCode,
) -> tuple[int, list[float]]:
    """The market day `[start, end)` from an answer's slots: its step in minutes and its prices from midnight.

    Slots outside the day are left out. The step is each slot's own length where the answer gives an end, else the
    distance between starts; it must be one of [RESOLUTIONS] and the same for the whole day. A day after today with
    nothing held, or not yet to its end, is `not_published`; today (or a past day) like that is [missing]. A slot
    that does not start on the step from midnight, a gap inside the day or two prices for one slot refuse it.
    """
    inside: dict[datetime, Slot] = {}
    for slot in slots:
        if not start <= slot.start < end:
            continue
        held = inside.get(slot.start)
        if held is not None and held.price != slot.price:
            raise Refusal("provider_refused")
        inside[slot.start] = slot
    if not inside:
        raise Refusal("not_published" if future else missing)
    order = sorted(inside)
    steps = {slot.end - slot.start for slot in inside.values() if slot.end is not None}
    if not steps:
        steps = {later - earlier for earlier, later in zip(order, order[1:], strict=False)}
        if not steps:
            # One slot and no end: its length cannot be told, so the day cannot be whole.
            raise Refusal("not_published" if future else missing)
        steps = {min(steps)}
    if len(steps) != 1:
        raise Refusal("provider_refused")
    step = steps.pop()
    minutes = step.total_seconds() / 60
    if minutes not in RESOLUTIONS:
        raise Refusal("provider_refused")
    if (order[0] - start) % step:
        raise Refusal("provider_refused")
    if order[0] != start:
        # The day's first slots are not there: a day is never published from mid-day, so the answer is partial.
        raise Refusal("provider_refused" if future else missing)
    prices: list[float] = []
    moment = start
    for slot_start in order:
        if slot_start != moment:
            raise Refusal("provider_refused")
        prices.append(inside[slot_start].price)
        moment += step
    if moment != end:
        if moment > end:
            raise Refusal("provider_refused")
        raise Refusal("not_published" if future else missing)
    return int(minutes), prices
