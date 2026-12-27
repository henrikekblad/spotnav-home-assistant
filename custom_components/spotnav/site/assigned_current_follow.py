"""An OCPP charger that does not follow a lower `AssignedCurrent`: counted, and once offered the switch to its
connector's session current limit number in Repairs.

The site stops a charge whose lowering the charger reports as taken while it goes on drawing above it
(`site_capacity_controller/lowering.py`, `drawn_above_written`). On a charger whose current is set through OCPP's
`ChangeConfiguration` that is the charge point storing AssignedCurrent without applying it (a Charge Amps Luna on
firmware 2.0.1). `NOT_FOLLOWED_STOPS_FOR_ISSUE` such stops in one plug-in raise one fixable issue for that charger,
when its connector has a session current limit number to switch to; the fix saves the entry as Configure does
(`flows/options.py` `async_save_charger_choices`).

Offered once per charger entry (`CONF_SESSION_NUMBER_OFFERED` in its data): an issue ignored, fixed or gone is never
raised again for it. The issue goes when the charger no longer sets its current through AssignedCurrent, or its entry
is removed (`repairs.async_sync_resolution_repairs`). Every stop is counted for the debug report
(`follow_diagnostics`), with or without an issue.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import callback, HomeAssistant
from homeassistant.helpers import issue_registry as ir
from homeassistant.util.hass_dict import HassKey

from ..const import (
    ASSIGNED_CURRENT_NOT_FOLLOWED_ISSUE,
    CONF_CHARGE_CONTROL,
    CONF_CURRENT_CONTROL,
    CONF_SESSION_NUMBER_OFFERED,
    CURRENT_CONTROL_CHANGE_CONFIGURATION,
    DOMAIN,
)
from ..vehicles.ocpp_identity import discover_controls, resolve_target

_LOGGER = logging.getLogger(__name__)

#: Stops for a lowering not followed, within one plug-in, that raise the issue.
NOT_FOLLOWED_STOPS_FOR_ISSUE: Final = 2


@dataclass
class _ChargerCount:
    """One charger's stops for a lowering not followed: the plug-in counted, its stops, and all since the start."""

    plug_in: datetime | None = None
    this_plug_in: int = 0
    total: int = 0
    last_at: datetime | None = None


@dataclass
class _FollowWatch:
    counts: dict[str, _ChargerCount] = field(default_factory=dict)


_DATA: HassKey[_FollowWatch] = HassKey(f"{DOMAIN}_assigned_current_follow")


def _watch(hass: HomeAssistant) -> _FollowWatch:
    watch = hass.data.get(_DATA)
    if watch is None:
        watch = hass.data[_DATA] = _FollowWatch()
    return watch


def follow_issue_id(charger_entry_id: str) -> str:
    """The id of a charger's Repairs issue for an AssignedCurrent it does not follow."""
    return f"{ASSIGNED_CURRENT_NOT_FOLLOWED_ISSUE}_{charger_entry_id}"


def issue_entry_id(issue_id: str) -> str | None:
    """The charger entry id an issue of this kind names, or `None` for another issue."""
    prefix = f"{ASSIGNED_CURRENT_NOT_FOLLOWED_ISSUE}_"
    if not issue_id.startswith(prefix):
        return None
    return issue_id[len(prefix) :] or None


def sets_assigned_current(entry: ConfigEntry | None) -> bool:
    """Whether a charger entry sets its current through OCPP's ChangeConfiguration (AssignedCurrent)."""
    return entry is not None and entry.data.get(CONF_CURRENT_CONTROL) == CURRENT_CONTROL_CHANGE_CONFIGURATION


def session_number_for(hass: HomeAssistant, entry: ConfigEntry) -> str | None:
    """The charger's connector's session current limit number, or `None` when it has none (or no connector is
    known)."""
    resolution = resolve_target(hass, charge_control=entry.data.get(CONF_CHARGE_CONTROL))
    if resolution.target is None:
        return None
    return discover_controls(hass, resolution.target).session_limit_entity


@callback
def note_not_followed_stop(hass: HomeAssistant, charger_entry_id: str, *, plug_in: datetime | None, now: datetime) -> None:
    """The site stopped this charger's charge because it went on drawing above a lowering it reported as taken.
    Counted per plug-in (`plug_in`: when the car was plugged in, as the charger has it); the second in one plug-in of
    a charger that sets AssignedCurrent raises the issue once, when there is a session number to switch to."""
    count = _watch(hass).counts.setdefault(charger_entry_id, _ChargerCount())
    if count.plug_in != plug_in:
        count.plug_in, count.this_plug_in = plug_in, 0
    count.this_plug_in += 1
    count.total += 1
    count.last_at = now
    entry = hass.config_entries.async_get_entry(charger_entry_id)
    if not sets_assigned_current(entry) or count.this_plug_in < NOT_FOLLOWED_STOPS_FOR_ISSUE:
        return
    assert entry is not None
    if entry.data.get(CONF_SESSION_NUMBER_OFFERED):
        return
    number = session_number_for(hass, entry)
    if number is None:
        # Nothing to switch to: the stops stay counted (`follow_diagnostics`).
        return
    _LOGGER.warning(
        "SpotNav charger %s did not lower its current when AssignedCurrent was lowered (%s stops in this plug-in); "
        "Repairs offers to set the current through %s instead",
        charger_entry_id,
        count.this_plug_in,
        number,
    )
    try:
        ir.async_create_issue(
            hass,
            DOMAIN,
            follow_issue_id(charger_entry_id),
            is_fixable=True,
            is_persistent=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ASSIGNED_CURRENT_NOT_FOLLOWED_ISSUE,
            translation_placeholders={"charger": entry.title},
            data={"entry_id": charger_entry_id},
        )
    except Exception:  # noqa: BLE001 - the offer is words only: never in a decision's way
        _LOGGER.debug("SpotNav charger %s: the Repairs offer could not be raised", charger_entry_id, exc_info=True)
        return
    # Recorded only once the issue stands, so an offer that failed is made again at the next stops.
    hass.config_entries.async_update_entry(entry, data={**entry.data, CONF_SESSION_NUMBER_OFFERED: True})


def follow_issue_wanted(hass: HomeAssistant, charger_entry_id: str) -> bool:
    """Whether a raised issue stands: its charger is still there and still sets AssignedCurrent."""
    return sets_assigned_current(hass.config_entries.async_get_entry(charger_entry_id))


def follow_diagnostics(hass: HomeAssistant, entry: ConfigEntry) -> dict[str, Any]:
    """For a charger's debug report: its stops for a lowering not followed (all since the start, in the plug-in
    counted, the last), and whether the session number was offered."""
    count = _watch(hass).counts.get(entry.entry_id) or _ChargerCount()
    return {
        "not_followed_stops": count.total,
        "this_plug_in": count.this_plug_in,
        "last_at": None if count.last_at is None else count.last_at.isoformat(),
        "session_number_offered": bool(entry.data.get(CONF_SESSION_NUMBER_OFFERED)),
    }
