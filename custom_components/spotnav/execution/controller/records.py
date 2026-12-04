"""The charging controller's record: its store's key, and the shapes the core's car-ended record and the ownership keys
of an older release are read in."""

from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from ...const import DOMAIN
from ..ownership_state import CarEndedRecord
from ...core import events as core_events
from ...core.session import CarEnded as EndedRecord, CarEndedWait
from .const import OWNERSHIP_KEYS, STORE_VERSION


def _record_view(record: EndedRecord | None) -> CarEndedRecord:
    """The core's car-ended record as the controller reads it (`_car_ended`): nothing ended is all `None`."""
    if record is None:
        return CarEndedRecord(at=None, soc=None, vehicle=None, wait=None)
    wait = record.wait
    return CarEndedRecord(
        at=record.at,
        soc=record.soc,
        vehicle=record.vehicle,
        wait=None if wait is None else wait.to_dict(),
        plan_done_until=record.plan_done_until,
    )


def _carries_ownership_keys(saved: Any) -> bool:
    """Whether a stored record still carries any of the ownership keys a 2.x release wrote (`OWNERSHIP_KEYS`)."""
    return isinstance(saved, dict) and any(key in saved for key in OWNERSHIP_KEYS)


def _earlier_keys_newer(marks: Any) -> bool:
    """Whether an earlier build's order marks (`SESSION_ORDER_KEY`) say the ownership keys were written after its record."""
    if not isinstance(marks, dict):
        return False
    session, keys = marks.get("session"), marks.get("keys")
    if not all(isinstance(mark, int) and not isinstance(mark, bool) and mark >= 0 for mark in (session, keys)):
        return False
    return keys > session


def _ended_record(view: CarEndedRecord) -> EndedRecord | None:
    """The controller's car-ended record as the core's session keeps it (`None`: nothing ended; a car kept with no end,
    as today's fields keep it after a plug-in, is no record)."""
    if view.at is None:
        return None
    wait = view.wait
    return EndedRecord(
        at=view.at,
        soc=view.soc,
        vehicle=view.vehicle,
        wait=None
        if wait is None
        else CarEndedWait(target=float(wait["target"]), level=wait["level"], estimated=bool(wait["estimated"])),
        plan_done_until=view.plan_done_until,
    )


def _report_kind(observed: bool | None) -> str | None:
    """The kind of a charger's report of its control, as the core names it (`None`: it said nothing to feed)."""
    if observed is True:
        return core_events.ChargerReportedOn.kind
    if observed is False:
        return core_events.ChargerReportedOff.kind
    return None


def store_key(entry_id: str) -> str:
    """The controller's own store (what it remembers across a restart): one file per charger entry."""
    return f"{DOMAIN}.{entry_id}"


async def async_remove_controller_store(hass: HomeAssistant, entry_id: str) -> None:
    """The charger entry is gone for good: forget what its controller kept."""
    await Store(hass, STORE_VERSION, store_key(entry_id)).async_remove()
