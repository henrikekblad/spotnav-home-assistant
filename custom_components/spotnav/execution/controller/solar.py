"""What the sun's execution keeps on the controller (its battery-credit back-off, its wait after a charge the car
ended), the sun's own write of its current, and the sun handed to the charger's own solar regulation."""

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

    @property
    def own_solar_regulation(self) -> bool:
        """Whether the sun is handed to the charger's own solar regulation. No setting: the charger's profile names
        such a mode and its control was found with it (a zappi's Eco+), a status sensor says whether it charges
        (without one that mode would read as charging while it waits for surplus), and the site allows it
        (`set_own_solar_gate`). Under Solar and Hybrid the sun's start then selects that mode and the charger follows
        the surplus by itself; a plan window's start selects the start option as ever."""
        if not self.adapter.path.offers_own_solar or not self.adapter.status_entity_id:
            return False
        return self._own_solar_gate is None or self._own_solar_gate()

    def set_own_solar_gate(self, gate: Callable[[], bool] | None) -> None:
        """The site's say on `own_solar_regulation`: `False` where the charger's own regulation and a home battery
        would take the same surplus, each by its own reckoning."""
        self._own_solar_gate = gate

    @property
    def on_own_solar(self) -> bool:
        """Whether the sun is handed to the charger and its control reads its own solar regulation now: what it
        draws is then the surplus, not its switched current."""
        return self.adapter.on_own_solar()

    @property
    def own_solar_in_effect(self) -> bool:
        """Whether the charger's own solar mode is one of SpotNav's modes for it: the sun is handed to the charger, or
        the charger rests there (`ChargerAdapter.own_solar_in_effect`). What works against SpotNav in that mode (its
        own boost timer, a share it takes from the grid) is told in both."""
        return self.adapter.own_solar_in_effect

    @property
    def in_rest_mode(self) -> bool:
        """Whether the charger has learnt to rest in its own solar mode (`StartStopPath.rests`) and its control reads
        that mode now: on, with nothing running that anybody asked for, whether or not the sun is handed to it."""
        return self.adapter.rests and self.adapter.on_own_solar()

    @property
    def waits_in_own_solar(self) -> bool:
        """Whether the charger, on its own solar regulation, holds the car back for want of surplus."""
        return self.adapter.waits_in_own_solar()

    def own_solar_start_phases(self) -> int | None:
        """The phases a charge on the charger's own solar regulation starts on, where the sun is handed to it and
        its own phase setting says one phase or automatic: `1`, else `None` (the charger's phases)."""
        if not self.own_solar_regulation:
            return None
        return self.adapter.path.own_solar_start_phases()

    def set_solar_hold_probe(self, probe: Callable[[], bool] | None) -> None:
        """The sun's part of the hold guard (`set_hold_guard`), told apart for the core, which decides the pause's part
        itself. Set after the guard."""
        self._solar_hold_probe = probe
