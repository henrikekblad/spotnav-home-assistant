"""What the sun's execution keeps on the controller (its battery-credit back-off, its wait after a charge the car
ended) and the sun's own write of its current."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import Any, TYPE_CHECKING

from ..chargers.base import ASSIGN_BELOW_MINIMUM, WRITE_SOLAR
from .const import REGULATED_SHUT_DOWN, REGULATED_STOPPING

if TYPE_CHECKING:
    from .host import ChargerHost
else:
    ChargerHost = object


class Solar(ChargerHost):
    """A mixin of `ChargingController`, on its state (see the module)."""

    @property
    def solar_credit_backoff(self) -> tuple[datetime | None, float | None]:
        """Solar's battery-credit back-off: until when a charging battery is not counted, and the next
        back-off's length (`None` for the default)."""
        return self._credit_backoff_until, self._credit_backoff_next_s

    async def async_set_solar_credit_backoff(self, until: datetime | None, next_s: float | None) -> None:
        """Record solar's battery-credit back-off, saved when it changes."""
        if not self._restored or (until, next_s) == (self._credit_backoff_until, self._credit_backoff_next_s):
            return
        async with self._lock:
            self._credit_backoff_until, self._credit_backoff_next_s = until, next_s
            await self._async_save_quietly()

    @property
    def solar_car_ended(self) -> dict[str, Any] | None:
        """Solar's wait after a charge the car ended by itself, as the solar coordinator recorded it."""
        return None if self._solar_car_ended is None else dict(self._solar_car_ended)

    async def async_set_solar_car_ended(self, record: dict[str, Any] | None) -> None:
        """Record solar's wait after a charge the car ended (plain JSON values), saved when it changes."""
        if not self._restored or record == self._solar_car_ended:
            return
        async with self._lock:
            self._solar_car_ended = None if record is None else dict(record)
            await self._async_save_quietly()

    async def async_write_solar_current(self, amps: int, *, cap_a: int) -> str:
        """The sun's own write of its current, on a site where active control does not write it
        (`execution/solar_execution.py`), or a code naming why nothing was written.

        Never more than `cap_a`, the amps the person set for this charger: the sun only ever lowers a charge from
        what a plain start at those amps already allows, so this write adds no load beyond it, and the fuse stays
        as safe as with a plain start; and, like a start, never more than the site allows now (`_site_capped_amps`),
        told to the site once written. Never below the charger's floor (`min_current_a`; below it the sun stops
        instead). Under the
        operation lock, so it never lands inside a Start, a Stop or a plan replacement, and never while a stop is on
        its way or after shut-down. Through the adapter's own policy for repeated writes (`MODULATION_WRITES`): its
        rate limit, a paused charger that would be lifted by a current, a flash-stored setting.
        """
        amps = min(amps, cap_a)
        if amps < self.running_min_current_a - 1e-9:
            return ASSIGN_BELOW_MINIMUM
        async with self._lock:
            if self._shut_down:
                return REGULATED_SHUT_DOWN
            if self._stop_in_flight:
                return REGULATED_STOPPING
            return await self._async_assign_current_outcome(amps, reason=WRITE_SOLAR, capped=True)

    def set_solar_hold_probe(self, probe: Callable[[], bool] | None) -> None:
        """The sun's part of the hold guard (`set_hold_guard`), told apart for the core, which decides the pause's part
        itself. Set after the guard."""
        self._solar_hold_probe = probe
