"""The heat settings' optional hot-water sensor (`hot_water_sensor`) on a heat pump without an adapter: what it reads
now and what it read over a window. Read only; nothing here writes.

A pump steered through a relay, SG Ready or a number of its own that SpotNav has no adapter for says nothing of its
hot water but through its meter's plateaus (`meter_split`), which a cold day or a long run can mislead. One entity
of the pump's own tells it better, and which kind it is says what it means:

* **A `binary_sensor`** (the pump's hot-water mode): while it reads on, the pump makes hot water. It stands in for
  the meter's plateaus wherever it has read (`meter_split.DhwMode`: the runs and their energy, the history, the hot
  water's peaks, the blocks measured), and while on it counts as the pump making hot water for the heat control
  (`relay_control.SAFETY_HOT_WATER`: no block starts or goes on).
* **A temperature `sensor`** (the tank): the tank's reading for the tank rule (`dhw_level_a.TankGuard`, no block
  under `TANK_LOW_C` until `TANK_BACK_C`) and the day's cap, as an adapter's hot-water temperature feeds them.

A reading that is missing, unavailable or older than its freshness (`MODE_FRESH`, `TANK_FRESH`) is no reading:
what holds then is what holds without a sensor (the plateaus; the tank rule as without a tank), never "not making
hot water". The time the mode sensor did not read is left to the plateaus too.
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from sqlalchemy.exc import SQLAlchemyError

from .config import HeatConfig
from .meter_split import DhwMode

_LOGGER = logging.getLogger(__name__)

KIND_MODE: Final = "mode"
KIND_TANK: Final = "tank"
#: A mode sensor that has not reported for this long is no reading (a pump's integration polls in minutes; a mode
#: that changes a few times a day and is reported only on change still shows within this).
MODE_FRESH: Final = timedelta(hours=2)
#: A tank sensor that has not reported for this long is no reading (as an adapter's, `dhw_runtime.TANK_FRESH`).
TANK_FRESH: Final = timedelta(minutes=30)
#: The states a mode sensor reads that say what the pump does; any other is no reading.
ON: Final = "on"
OFF: Final = "off"


def kind_of(entity_id: str | None) -> str | None:
    """`mode` for a binary sensor, `tank` for a sensor, `None` without one."""
    if not entity_id or "." not in entity_id:
        return None
    domain = entity_id.split(".", 1)[0]
    return KIND_MODE if domain == "binary_sensor" else KIND_TANK if domain == "sensor" else None


def _fresh(state: Any, now: datetime, within: timedelta) -> bool:
    reported = getattr(state, "last_reported", None) or getattr(state, "last_updated", None)
    return isinstance(reported, datetime) and now - reported <= within


def mode_now(hass: HomeAssistant, config: HeatConfig, now: datetime) -> bool | None:
    """Whether the pump's hot-water mode reads on now; `None` without a mode sensor or without a fresh reading."""
    entity_id = config.hot_water_sensor
    if kind_of(entity_id) != KIND_MODE or entity_id is None:
        return None
    state = hass.states.get(entity_id)
    if state is None or state.state not in (ON, OFF) or not _fresh(state, now, MODE_FRESH):
        return None
    return state.state == ON


def tank_now(hass: HomeAssistant, config: HeatConfig, now: datetime) -> float | None:
    """The tank's temperature now (°C); `None` without a tank sensor or without a fresh reading."""
    entity_id = config.hot_water_sensor
    if kind_of(entity_id) != KIND_TANK or entity_id is None:
        return None
    from ..site.house_forecast import to_celsius  # noqa: PLC0415 - the site imports the heat package

    state = hass.states.get(entity_id)
    if state is None or not _fresh(state, now, TANK_FRESH):
        return None
    return to_celsius(state.state, state.attributes.get("unit_of_measurement"))


def mode_from_states(states: Sequence[tuple[datetime, str | None]], start: datetime, end: datetime) -> DhwMode:
    """The mode over `[start, end)` from its states in time order (each from its change to the next): the time it
    read on, and the time it read at all (on or off)."""
    on: list[tuple[datetime, datetime]] = []
    known: list[tuple[datetime, datetime]] = []
    ordered = sorted(states, key=lambda item: item[0])
    for index, (since, value) in enumerate(ordered):
        until = ordered[index + 1][0] if index + 1 < len(ordered) else end
        begin, finish = max(since, start), min(until, end)
        if finish <= begin or value not in (ON, OFF):
            continue
        known.append((begin, finish))
        if value == ON:
            on.append((begin, finish))
    return DhwMode(tuple(_merged(on)), tuple(_merged(known)))


def _merged(spans: list[tuple[datetime, datetime]]) -> list[tuple[datetime, datetime]]:
    out: list[tuple[datetime, datetime]] = []
    for begin, finish in sorted(spans):
        if out and begin <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], finish))
        else:
            out.append((begin, finish))
    return out


async def async_mode_history(hass: HomeAssistant, config: HeatConfig, start: datetime, end: datetime) -> DhwMode | None:
    """The mode sensor's on and known time over `[start, end)` from the recorder; `None` without a mode sensor, a
    recorder or a readable history (the plateaus then stand alone)."""
    entity_id = config.hot_water_sensor
    if kind_of(entity_id) != KIND_MODE or entity_id is None or end <= start:
        return None
    if "recorder" not in hass.config.components:
        return None
    try:
        from homeassistant.components.recorder import history  # noqa: PLC0415 - only when loaded
        from homeassistant.helpers.recorder import get_instance  # noqa: PLC0415

        def read() -> dict[str, list[Any]]:
            return history.get_significant_states(
                hass, start, end, [entity_id], significant_changes_only=False, include_start_time_state=True
            )

        rows = await get_instance(hass).async_add_executor_job(read)
    except (HomeAssistantError, KeyError, OSError, RuntimeError, SQLAlchemyError, ValueError):  # without its history the plateaus stand alone
        _LOGGER.debug("SpotNav heat: the hot-water sensor's history could not be read", exc_info=True)
        return None
    states: list[tuple[datetime, str | None]] = []
    for state in rows.get(entity_id, ()):
        changed = getattr(state, "last_changed", None)
        if isinstance(changed, datetime):
            states.append((changed, getattr(state, "state", None)))
    return mode_from_states(states, start, end)
