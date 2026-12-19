"""Peblar: pauses are counted against the vendor's relay-protection budget.

The charge switch is the REST API's current limit (0 mA pauses, the last known limit resumes). Peblar's
OpenAPI says pausing must not happen more than three times in ten minutes (rolling window), to protect
the relays of the charger and the vehicle. A Stop beyond that budget does not pause: it lowers the
current limit to the 6 A floor, so the charge keeps running at the least the pilot allows, and the
next Stop after the window has room pauses again. Such a Stop answers `STOP_HELD_AT_FLOOR`, never a plain
`True`: the controller does not take it for a stop, and load balancing counts the 6 A still drawn. A Stop
while already paused counts for nothing.

Its own solar regulation: the core integration's smart charging select, where the charger has a power meter configured,
offers Pure solar (the surplus alone) beside Default. Found with the switch, the sun is handed to it under Solar and
Hybrid: the sun's start selects Pure solar and turns the switch on, so the charger follows the surplus by itself and
pauses for want of it by its own logic, none of the three pauses SpotNav counts. A start that is not the sun's selects
Default again where SpotNav selected Pure solar, or the sun is handed to the charger; a stop turns the switch off and
leaves the select as it is. Any other option of the select (Smart solar, Fast solar, Scheduled) is the person's and is
told as an own mode, never written over by a start.

Phases: the core integration's `force_single_phase` switch (on = one phase, off = three), which it creates only
when the charger allows forcing one phase and has more than one phase connected. It is found on the charger's
own device by its translation key or unique id (`<serial>_force_single_phase`); without it the charger has no
`PhaseSwitch`. A switch while it charges is made with the charge paused around it (`PhaseSwitch.pauses_itself` is
not set), which spends one pause of the budget; with none left the switch waits (`pauses_left`).
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Callable
from datetime import datetime
from typing import Any, Final

from homeassistant.const import STATE_OFF, STATE_ON
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from ...const import DEFAULT_MIN_CURRENT_A
from ..charger_profiles import PATH_SWITCH, PATH_SWITCH_BUDGET
from .base import (
    _entity_unavailable,
    _lower,
    MODE_OWN_SOLAR,
    MODE_START,
    MODE_STOP,
    _not_executed,
    call_service,
    path_description,
    PhaseSwitch,
    StartStopPath,
    STOP_HELD_AT_FLOOR,
)
from .generic import SwitchPath
from .phase_switches import force_single_phase
from .registry import ChargerContext, register_phase_switch, register_start_stop

_LOGGER = logging.getLogger(__name__)

PEBLAR_DOMAIN: Final = "peblar"

PAUSE_WINDOW_S = 600.0


class PauseBudgetSwitchPath(SwitchPath):
    """The charge switch, with at most `budget` pauses in any `PAUSE_WINDOW_S`."""

    kind = PATH_SWITCH_BUDGET
    writes_current = True

    def __init__(
        self,
        hass: HomeAssistant,
        entity_id: str,
        *,
        budget: int,
        floor_entity_id: str | None,
        now: Callable[[], datetime] = dt_util.utcnow,
        own_solar_select: str | None = None,
        own_solar_option: str | None = None,
        own_solar_off_option: str | None = None,
        own_solar_phase_entity_id: str | None = None,
        own_solar_one_phase_values: tuple[str, ...] = (),
        delegates_solar: Callable[[], bool] | None = None,
    ) -> None:
        super().__init__(hass, entity_id)
        self._budget = budget
        self._floor_entity_id = floor_entity_id
        self._now = now
        self._pauses: deque[datetime] = deque()
        #: The charger's own mode select, its own solar option (Pure solar) and the option that charges as commanded
        #: (Default); all three or none.
        complete = bool(own_solar_select and own_solar_option and own_solar_off_option)
        self.own_solar_select = own_solar_select if complete else None
        self.own_solar_option = own_solar_option if complete else None
        self.own_solar_off_option = own_solar_off_option if complete else None
        self.own_solar_phase_entity_id = own_solar_phase_entity_id
        self.own_solar_one_phase_values = tuple(value.lower() for value in own_solar_one_phase_values)
        self._delegates_solar = delegates_solar
        # SpotNav selected the own solar option and has not selected the other since: a start that is not the sun's,
        # and a hand-back, put the select back. Kept over a restart (`memory`).
        self._own_solar_selected = False

    def _pauses_in_window(self) -> int:
        now = self._now()
        while self._pauses and (now - self._pauses[0]).total_seconds() >= PAUSE_WINDOW_S:
            self._pauses.popleft()
        return len(self._pauses)

    def pauses_left(self) -> int | None:
        return max(0, self._budget - self._pauses_in_window())

    async def async_stop(self) -> bool | str:
        state = self.hass.states.get(self.entity_id)
        if state is not None and state.state != STATE_ON:
            return await super().async_stop()  # already paused: nothing is counted
        if self._pauses_in_window() < self._budget:
            executed = await super().async_stop()
            if executed:
                self._pauses.append(self._now())
            return executed
        # Out of pauses: hold at the floor instead of pausing once more.
        _LOGGER.warning(
            "The charger allows %s pauses in ten minutes, so the charge is not paused but held at %s A",
            self._budget,
            int(DEFAULT_MIN_CURRENT_A),
        )
        if self._floor_entity_id is None or _entity_unavailable(self.hass, self._floor_entity_id):
            return _not_executed(self._floor_entity_id or self.entity_id)
        await call_service(
            self.hass,
            "number",
            "set_value",
            {"entity_id": self._floor_entity_id, "value": int(DEFAULT_MIN_CURRENT_A)},
            blocking=True,
        )
        return STOP_HELD_AT_FLOOR

    # -- the charger's own solar regulation

    @property
    def offers_own_solar(self) -> bool:
        return self.own_solar_option is not None

    @property
    def delegates_solar(self) -> bool:
        return self.own_solar_option is not None and self._delegates_solar is not None and self._delegates_solar()

    def _select_reads_own_solar(self) -> bool | None:
        """Whether the select reads the own solar option; `None` while it cannot be read."""
        if self.own_solar_select is None or self.own_solar_option is None:
            return None
        text = _lower(self.hass.states.get(self.own_solar_select))
        return None if text is None else text == self.own_solar_option.lower()

    async def _select(self, option: str) -> bool:
        if self.own_solar_select is None:
            return False
        if _entity_unavailable(self.hass, self.own_solar_select):
            return _not_executed(self.own_solar_select)
        await call_service(
            self.hass,
            "select", "select_option", {"entity_id": self.own_solar_select, "option": option}, blocking=True
        )
        return True

    async def async_own_solar(self) -> bool:
        if self.own_solar_option is None:
            return False
        if self._select_reads_own_solar() is not True:
            if not await self._select(self.own_solar_option):
                return False
            self._own_solar_selected = True
        return await super().async_start()

    async def async_start(self, amps: int | None = None) -> bool:
        if (
            self.own_solar_off_option is not None
            and self._select_reads_own_solar() is True
            and (self._own_solar_selected or self.delegates_solar)
        ):
            # A charge that is not the sun's (a plan window, a person's Start) is the grid's too: Pure solar would
            # hold it to the surplus.
            if not await self._select(self.own_solar_off_option):
                return False
            self._own_solar_selected = False
        return await super().async_start(amps)

    async def async_leave_own_solar(self) -> bool:
        if not self._own_solar_selected or self.own_solar_off_option is None:
            return False
        if self._select_reads_own_solar() is not True:
            return False
        if not await self._select(self.own_solar_off_option):
            return False
        self._own_solar_selected = False
        return True

    def mode(self) -> str | None:
        """`MODE_STOP` with the switch off; with it on `MODE_OWN_SOLAR` on the own solar option and `MODE_START` on any
        other (the person's other options are own modes, told apart there). `None` where the charger has no own solar
        option or either entity cannot be read."""
        if self.own_solar_option is None:
            return None
        switch = _lower(self.hass.states.get(self.entity_id))
        if switch == STATE_OFF:
            return MODE_STOP
        if switch != STATE_ON:
            return None
        on_own_solar = self._select_reads_own_solar()
        if on_own_solar is None:
            return None
        return MODE_OWN_SOLAR if on_own_solar else MODE_START

    def own_solar_start_phases(self) -> int | None:
        if self.own_solar_option is None or self.own_solar_phase_entity_id is None:
            return None
        text = _lower(self.hass.states.get(self.own_solar_phase_entity_id))
        return 1 if text is not None and text in self.own_solar_one_phase_values else None

    def memory(self) -> dict[str, Any]:
        return {"own_solar_selected": True} if self._own_solar_selected else {}

    def restore_memory(self, memory: dict[str, Any]) -> None:
        self._own_solar_selected = self.own_solar_option is not None and memory.get("own_solar_selected") is True

    def entity_ids(self) -> tuple[str, ...]:
        if self.own_solar_select is None:
            return (self.entity_id,)
        return (self.entity_id, self.own_solar_select)

    def describe_state(self) -> dict[str, Any]:
        state: dict[str, Any] = {"pauses_in_window": self._pauses_in_window(), "pause_budget": self._budget}
        if self.own_solar_option is not None:
            state |= {"mode": self.mode(), "own_solar_selected": self._own_solar_selected}
        return state

    def describe(self) -> dict[str, Any]:
        # To a reader it is the switch it is built on.
        return path_description(PATH_SWITCH, entity_ids=(self.entity_id,), inverted=self.inverted)


def _budget_switch_path(context: ChargerContext) -> StartStopPath | None:
    entity_id = context.raw_path.get("entity_id")
    if not entity_id:
        return None
    raw = context.raw_path
    rule = context.profile.start_stop if context.profile is not None else None

    def text(key: str) -> str | None:
        value = raw.get(key)
        return str(value) if value else None

    return PauseBudgetSwitchPath(
        context.hass,
        str(entity_id),
        budget=context.policy.max_pauses_per_10min or 3,
        floor_entity_id=context.current_limit,
        now=context.now,
        own_solar_select=text("own_solar_select"),
        own_solar_option=text("own_solar_option"),
        own_solar_off_option=text("own_solar_off_option"),
        own_solar_phase_entity_id=text("own_solar_phase_entity"),
        own_solar_one_phase_values=rule.own_solar_one_phase_values if rule is not None else (),
        delegates_solar=context.delegates_solar,
    )


register_start_stop(PATH_SWITCH_BUDGET, _budget_switch_path)


def _force_single_phase(context: ChargerContext) -> PhaseSwitch | None:
    return force_single_phase(context, PEBLAR_DOMAIN)


register_phase_switch(PEBLAR_DOMAIN, _force_single_phase)
