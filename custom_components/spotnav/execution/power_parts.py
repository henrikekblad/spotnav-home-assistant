"""A charger's power sensor that is a sum of others: the parts stand in while the sum cannot be read.

A zappi's power (`power-ct_internal_load`, `PlatformProfile.energy_power_keys`) is ha-myenergi adding up every CT
named Internal Load. That sum is made only when the integration starts, and only when the CT names came through: after
one restart they read "None", no sum was made, and a night's charge (69 kWh) was never counted. The CTs themselves
(`<entry>-<serial>-ctN.power`, `PlatformProfile.energy_power_parts`) kept reporting. Their names cannot be trusted, so
which of them make up the sum is learnt from the sum itself:

* While the sum reads a charge (at least `LEARN_MIN_W`) and every part is fresh, each new reading of the sum marks
  the sets of parts that add up to it (within `MATCH_W`, or `MATCH_SHARE` of it). After `LEARN_SAMPLES` readings,
  the smallest set that matched every one is the charger's, stored per sum sensor (`DECISION_DOMAIN_POWER_PARTS`), so
  it survives the restart that loses the sum. Two smallest sets that both matched learn nothing yet.
* While the sum cannot be read, the learnt parts are added up in its place: only when every one of them is fresh,
  and, for a sum above zero, only while one of them changed within `CHARGER_POWER_MAX_AGE_S` (a hub that loses its
  link keeps reporting the last values, which must not be counted on).
* `FORGET_AFTER` readings of the sum in a row that the learnt parts do not add up to forget them, and learning
  starts again (a CT moved, a charger wired again).

Nothing is asked of the person and nothing is shown: a measurement only, as the sum is.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime
from itertools import combinations
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er

from ..runtime import domain_data
from ..vehicles.discovery_decisions import DECISION_DOMAIN_POWER_PARTS
from .power_energy import CHARGER_POWER_MAX_AGE_S, fresh_power_w

_LOGGER = logging.getLogger(__name__)

#: A reading of the sum this high is a charge: the parts it is made of read something.
LEARN_MIN_W: Final = 1000.0
#: How near the parts must add up to the sum: this many watts, or this share of it, whichever is more.
MATCH_W: Final = 150.0
MATCH_SHARE: Final = 0.05
#: Readings of the sum, each a new one, before the parts are learnt.
LEARN_SAMPLES: Final = 5
#: Readings in a row the learnt parts miss before they are forgotten.
FORGET_AFTER: Final = 3

_STORE_ERRORS: Final = (OSError, ValueError, TypeError, RuntimeError)


def find_parts(hass: HomeAssistant, total_entity_id: str | None, pattern: str | None) -> list[str]:
    """The sensors on the sum's device whose unique id matches `pattern` (`PlatformProfile.energy_power_parts`)."""
    if not total_entity_id or not pattern:
        return []
    registry = er.async_get(hass)
    total = registry.async_get(total_entity_id)
    if total is None or total.device_id is None:
        return []
    matcher = re.compile(pattern)
    return sorted(
        entry.entity_id
        for entry in er.async_entries_for_device(registry, total.device_id)
        if entry.domain == "sensor"
        and entry.platform == total.platform
        and entry.entity_id != total_entity_id
        and matcher.search(entry.unique_id or "")
    )


def _matches(parts_w: float, total_w: float) -> bool:
    return abs(parts_w - total_w) <= max(MATCH_W, MATCH_SHARE * total_w)


class PowerParts:
    """One charger's sum sensor and the parts that may stand in for it."""

    def __init__(self, hass: HomeAssistant, total_entity_id: str, parts: list[str]) -> None:
        self.hass = hass
        self.total_entity_id = total_entity_id
        self.parts = list(parts)
        registered = er.async_get(hass).async_get(total_entity_id)
        #: The key the learnt parts are stored under: the sum's unique id, which a rename keeps.
        self.key = (registered.unique_id if registered is not None else None) or total_entity_id
        self.learnt: list[str] | None = self._stored()
        self._candidates: set[tuple[str, ...]] | None = None
        self._samples = 0
        self._misses = 0
        self._last_total_at: datetime | None = None
        self.stood_in = False

    # ---- reading

    def power_w(self, now: datetime, max_age_s: float) -> float | None:
        """The sum's power (W) while it is fresh, learning from it; else the learnt parts' or `None`."""
        total = fresh_power_w(self.hass, self.total_entity_id, now, max_age_s)
        if total is not None:
            self.stood_in = False
            self._look(now, total, max_age_s)
            return total
        return self._parts_w(now, max_age_s)

    def _parts_w(self, now: datetime, max_age_s: float) -> float | None:
        learnt = self.learnt
        if not learnt:
            return None
        values = [fresh_power_w(self.hass, part, now, max_age_s) for part in learnt]
        if any(value is None for value in values):
            return None
        total = sum(value for value in values if value is not None)
        if total > 0:
            changed = [state.last_changed for part in learnt if (state := self.hass.states.get(part)) is not None]
            if not changed or (now - max(changed)).total_seconds() > CHARGER_POWER_MAX_AGE_S:
                return None
        if not self.stood_in:
            self.stood_in = True
            _LOGGER.info("%s cannot be read: its parts %s are counted in its place", self.total_entity_id, learnt)
        return total

    # ---- learning

    def _look(self, now: datetime, total_w: float, max_age_s: float) -> None:
        state = self.hass.states.get(self.total_entity_id)
        reported = state.last_reported if state is not None else now
        if self._last_total_at is not None and reported <= self._last_total_at:
            return
        self._last_total_at = reported
        if total_w < LEARN_MIN_W:
            return
        values = {part: fresh_power_w(self.hass, part, now, max_age_s) for part in self.parts}
        if any(value is None for value in values.values()):
            return
        read = {part: float(value) for part, value in values.items() if value is not None}
        if self.learnt:
            if _matches(sum(read.get(part, 0.0) for part in self.learnt), total_w):
                self._misses = 0
                return
            self._misses += 1
            if self._misses >= FORGET_AFTER:
                _LOGGER.info("%s: its parts %s no longer add up to it; learning again", self.total_entity_id, self.learnt)
                self.learnt = None
                self._misses = 0
                self._note(None)
            return
        matched = {
            subset
            for size in range(1, len(self.parts) + 1)
            for subset in combinations(self.parts, size)
            if _matches(sum(read[part] for part in subset), total_w)
        }
        self._candidates = matched if self._candidates is None else self._candidates & matched
        self._samples += 1
        if not self._candidates:
            self._candidates = None
            self._samples = 0
            return
        if self._samples < LEARN_SAMPLES:
            return
        smallest = min(len(subset) for subset in self._candidates)
        best = [subset for subset in self._candidates if len(subset) == smallest]
        if len(best) != 1:
            return
        self.learnt = list(best[0])
        self._candidates = None
        self._samples = 0
        _LOGGER.info("%s is learnt to be the sum of %s", self.total_entity_id, self.learnt)
        self._note(self.learnt)

    # ---- the store

    def _stored(self) -> list[str] | None:
        store = domain_data(self.hass).decision_store
        payload = None if store is None else store.confirmed_payload(DECISION_DOMAIN_POWER_PARTS, self.key)
        parts = None if payload is None else payload.get("parts")
        if not isinstance(parts, list) or not parts or not all(isinstance(part, str) for part in parts):
            return None
        known = [part for part in parts if part in self.parts]
        return known if len(known) == len(parts) else None

    def _note(self, parts: list[str] | None) -> None:
        self.hass.add_job(self._async_note, parts)

    async def _async_note(self, parts: list[str] | None) -> None:
        store = domain_data(self.hass).decision_store
        if store is None:
            return
        try:
            if parts is None:
                await store.async_unconfirm(DECISION_DOMAIN_POWER_PARTS, self.key)
            else:
                await store.async_confirm(DECISION_DOMAIN_POWER_PARTS, self.key, {"parts": parts})
        except _STORE_ERRORS as err:
            _LOGGER.debug("Storing the parts of %s failed: %s", self.total_entity_id, type(err).__name__)

    def snapshot(self) -> dict[str, Any]:
        return {
            "total": self.total_entity_id,
            "parts": self.parts,
            "learnt": self.learnt,
            "stood_in": self.stood_in,
            "samples": self._samples,
        }


def charger_power_w(
    hass: HomeAssistant, controller: Any, entity_id: str | None, now: datetime, max_age_s: float
) -> float | None:
    """A charger's power sensor read fresh (`power_energy.fresh_power_w`), with its parts standing in for a sum that
    cannot be read (`PowerParts`)."""
    parts = getattr(controller, "power_parts", None)
    if isinstance(parts, PowerParts) and entity_id is not None and entity_id == parts.total_entity_id:
        return parts.power_w(now, max_age_s)
    return fresh_power_w(hass, entity_id, now, max_age_s)
