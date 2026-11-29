"""One charger's promises, read once a minute and kept (`execution/promises.py`): log and diagnostics only.

It only reads: whether the charger reads as charging (`charging_observation`: unknown when nothing readable says it),
the plan on the charger and the planner's last answer. A failure here is a debug line and the look is lost."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..debug_day import DayStore
from .promises import MET_BUT_PLANNED, Facts, Hit, Promises

if TYPE_CHECKING:
    from ..runtime import ChargerData

_LOGGER = logging.getLogger(__name__)

LOOK: Final = timedelta(minutes=1)


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.promises.{entry_id}"


def read_facts(data: ChargerData, now: datetime) -> Facts:
    """What the promises read now."""
    controller = data.controller
    plan = controller.plan
    snapshot = None if data.preview is None else data.preview.snapshot()
    met = None if snapshot is None else (snapshot.state == "nothing_to_charge" and snapshot.reason == "already_at_target")
    window = waiting = None
    if plan is not None and plan.auto_owned and data.executor is not None and not data.executor.paused:
        window = next(((start, end) for start, end in plan.windows if start <= now < end), None)
        if window is None and any(start > now for start, _end in plan.windows):
            waiting = plan.auto_identity
    return Facts(met=met, waiting_plan=waiting, window=window, charging=controller.adapter.charging_observation())


class ChargerPromises:
    """The promises of one charger (see the module)."""

    def __init__(self, hass: HomeAssistant, entry_id: str, facts: Callable[[datetime], Facts]) -> None:
        self._hass = hass
        self._entry_id = entry_id
        self._facts = facts
        self.promises = Promises()
        self._store = DayStore(hass, store_key(entry_id), self.promises.stored)
        self._cancel: Callable[[], None] | None = None

    async def async_start(self) -> None:
        try:
            self.promises.restore(await self._store.async_load())
        except Exception:  # noqa: BLE001 - counted anew: a setup never fails on it
            _LOGGER.debug("SpotNav promises: what %s kept could not be read", self._entry_id, exc_info=True)
        self._cancel = async_track_time_interval(self._hass, self._async_look, LOOK)

    async def async_shutdown(self) -> None:
        if self._cancel is not None:
            self._cancel()
            self._cancel = None
        await self._store.async_close()

    @staticmethod
    async def async_remove_stored(hass: HomeAssistant, entry_id: str) -> None:
        await DayStore.async_remove(hass, store_key(entry_id))

    @callback
    def _async_look(self, _now: datetime) -> None:
        self.look(dt_util.utcnow())

    def look(self, now: datetime) -> None:
        """One look. Never raises."""
        try:
            pauses = len(self.promises.pauses)
            hits = self.promises.look(self._facts(now), now, dt_util.as_local(now).date())
            for hit in hits:
                _LOGGER.info("SpotNav promise missed (counted only): %s", _line(hit))
            if hits or len(self.promises.pauses) != pauses:
                self._store.changed()
        except Exception:  # noqa: BLE001 - a diagnostic must never disturb the charger
            _LOGGER.debug("SpotNav promises: a look at %s failed", self._entry_id, exc_info=True)

    def diagnostics(self) -> dict[str, Any]:
        return self.promises.as_dict()


def _line(hit: Hit) -> str:
    since = hit.since.isoformat(timespec="minutes")
    if hit.key == MET_BUT_PLANNED:
        return f"the need has been met since {since}, and a plan still waits on the charger"
    return f"{hit.count} pauses of the charge since {since}, each inside one window of the plan"
