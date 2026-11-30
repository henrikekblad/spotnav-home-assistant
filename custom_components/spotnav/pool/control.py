"""SpotNav setting the pool's circulation pump and heat pump, the spa and the sauna (spec `plans/v3_pool_spa_spec.md`
stages 9 to 14, the owner's decisions of 2026-11-23: low-risk loads, only the hard rules that protect the hardware and
the water). Owned by the site controller beside the pool and spa shadow (`pool/runtime.py`), whose plan it follows;
kept in its own store (`spotnav.pool_spa_control.<entry>`).

**Behind a per-load opt-in** (`pool.control_circulation`, `pool.control_heat_pump`, `spa.control`, `sauna.control`,
administrator, one tap): without it nothing is written and the card says what SpotNav would do (`would`).

**The pool's hard rules** (`PoolPart`, pure constants in `pool/rules.py`):

1. **Circulation before the heat pump.** The heat pump is turned on only after the circulation has read on for
   `CIRC_LEAD_S` and, where a flow sensor is on the pump's device, it reads flow. The heat pump goes off first; the
   circulation goes off only once the heat pump has read off for `RUN_ON_MIN`. The circulation reading off (or no
   flow, or the pump's problem sensor on) while SpotNav runs the heat pump turns the heat pump off at once; a fault
   keeps it off for `FAULT_HOLD`. With only the heat pump's opt-in, the person's circulation decides when it may run.
   That off is written again until the pump reads off, also while a write that did not show has paused the plan
   (`_async_interlock`): three times at once, then every ten minutes.
2. **Season closed: handed back, then no writes at all.** What SpotNav still holds is handed back first, as at an
   opt-out (the heat pump before the circulation, the run-on respected, only where the device still reads SpotNav's
   value); a heat that would wait for the water to move is left off. After that nothing is written, and the person
   owns the pool until it is reopened.
3. **Minimum times and budgets**, through the shared short-cycle guard (`loads/short_cycle.py`, `HEAT_PUMP_CYCLE`,
   `CIRCULATION_CYCLE`): the heat pump `HEAT_PUMP_MIN_ON_MIN`/`MIN_OFF`, at most `HEAT_PUMP_STARTS_DAY` starts in a
   day (and a compressor's 3 an hour); the circulation `CIRCULATION_MIN_ON_MIN`/`MIN_OFF`, `CIRCULATION_STARTS_HOUR`
   and `CIRCULATION_STARTS_DAY`; the setpoint at most `SETPOINT_WRITES_DAY` writes a day, on/off `ON_OFF_WRITES_DAY`. A
   write that a hard rule needs (the interlock's off, the run-on's on) is never held back by them.
4. Only `heat` and `off` are written to a climate pump (and the dial's setpoint, once per change); a pump found in
   another mode (cool, auto) is watched until it reads `heat` or `off` again.

**Common to every load** (`loads/hold_part.py`): the person's values are the snapshot taken while SpotNav holds
nothing, written back at the opt-out, a pause, Home Assistant's stop and at the next start after a stop that could
not (only where SpotNav's value still reads); a change SpotNav did not make hands the load back to the next local
day; every write is read back within 90 s (300 s through a cloud) and a failure is counted, shown and pauses the load
to the next day; an enabled automation that steers an entity keeps SpotNav off it. A cloud route (core Tuya,
Aquatemp, WarmLink, Fairland, iAquaLink, SmartTub, MSpa, Bestway, Huum, Harvia) acts on the plan only: it is never a
live step of the shed order (`offers`).

**Another device, or none, in the settings** (`_follow`, before every look and the stop): what SpotNav held on the old
one goes to a part of its own (`former`, kept), which hands it back at each look as at the opt-out, whatever the
settings say now, for `FORMER_FOR` at most (then let go and logged). Nothing is written to the new device for the old
one's sake. An entity still being handed back is only watched if it is chosen again, by any of the loads (`_watched`).
Each of the pool's two devices goes alone, and the one that stays keeps its hold and its rules:

* An old heat pump is never started: where SpotNav holds it off and the person's value is heat, it is left off
  (logged once). One SpotNav runs is turned off. The circulation that stays runs on for it, also where its heat is the
  person's own and nothing is written to it (`runs_on_for_another`): until it has been off for the run-on, for
  `FORMER_FOR` at most, also where it cannot be read.
* An old circulation goes back to the person's value after the run-on of the heat pump it ran for, within the same
  limit. Where that pump stays and is controlled, it goes on under the new one, and the old one goes as soon as the new
  one runs as its interlock asks for a start (`taken_over`): from then on the interlock turns the pump off at once
  where the new one stops.

**The shed order** (`site/shed_order.py`): a live step of the pool's heat pump, the circulation beyond the day's need
(taking the heat pump with it), the spa's idle heat, a booked bath or a sauna session turns that load off for the step;
each offers what it gives at each look (`offers`), the hard rules first (the spa's floor, the circulation's run-on).
"""

from __future__ import annotations

import asyncio
import copy
import logging
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from typing import TYPE_CHECKING, Any, Final

from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ..const import DOMAIN
from ..core.parse import aware_instant, finite_number, number_from_state
from ..heat.automations import steering_automations
from ..heat.config import HeatConfig
from ..sauna.config import SaunaConfig
from ..spa.config import SpaConfig
from ..loads.entity_ref import Device
from ..loads.hold import KIND_SETTING, KIND_SWITCH, OBSERVED_FOREIGN, Held, Lapse, READ_BACK_CLOUD, READ_BACK_LOCAL, Value, same
from ..loads.hold_part import (
    HOME_RETRY,
    REASON_AUTOMATION,
    REASON_NO_READ_BACK,
    REASON_CLOUD,
    REASON_FAULT,
    REASON_FOREIGN_CHANGE,
    REASON_FOREIGN_MODE,
    REASON_STARTS_CAP,
    REASON_UNAVAILABLE,
    REASON_WRITE_CAP,
    STATE_CONTROLLED,
    STATE_HANDED_BACK,
    STATE_OFF,
    STATE_PAUSED,
    STATE_SEASON_CLOSED,
    HoldPart,
    shown_name,
)
from ..notifications.safety import CASE_POOL_NO_FLOW, SafetyCase
from .config import SHAPE_CLIMATE, SHAPES, PoolConfig, PoolHeatPump
from .detect import CLOUD_DOMAINS
from .plan import DEFAULT_CIRCULATION_KW, DEFAULT_HEAT_PUMP_KW
from ..loads.short_cycle import HOLD_MIN_OFF, held_back
from .rules import (
    CIRC_LEAD_S,
    CIRCULATION_CYCLE,
    HEAT_PUMP_CYCLE,
    LOAD_POOL_CIRCULATION,
    LOAD_POOL_HEAT,
    ON_OFF_WRITES_DAY,
    RUN_ON_MIN,
    SETPOINT_WRITES_DAY,
)

if TYPE_CHECKING:
    from ..site.shed_order import Offer
    from ..spa.control import DeadlinePart
    from .runtime import PoolSpaShadow

_LOGGER = logging.getLogger(__name__)

LOOK_S: Final = 30.0
STORE_VERSION: Final = 1
_SAVE_DELAY_S: Final = 60.0
SHUTDOWN_WAIT_S: Final = 5.0
#: The longest a write waits for its record to be stored.
KEEP_TIMEOUT_S: Final = 2.0
LOG_SIZE: Final = 100
#: A fault on the heat pump's device keeps it off this long.
FAULT_HOLD: Final = timedelta(hours=1)
#: Platforms of a switch read through a cloud (the circulation's relay): slow planned actions only.
CLOUD_PLATFORMS: Final = frozenset({*CLOUD_DOMAINS, "smartthings"})

#: Why the heat pump waits or is held off by the interlock (the card's line).
REASON_INTERLOCK: Final = "interlock"
#: A climate that cannot be set to `heat` and `off`.
REASON_UNSUPPORTED: Final = "unsupported"
REASON_RUN_ON: Final = "run_on"
#: The heat pump is not SpotNav's and does not say whether it runs.
REASON_PUMP_NOT_OURS: Final = "pump_not_ours"
#: The person's heat is written back once the circulation runs (an exit with the water still).
REASON_RESTORE_WAITS: Final = "restore_waits"
#: What the pool would do is older than this: the control holds what is there.
STALE_PLAN: Final = timedelta(minutes=5)
#: How long a device no longer chosen is handed back (tried again while it cannot be reached, or does not take it).
FORMER_FOR: Final = timedelta(days=7)

KEY_CIRC: Final = "circulation"
KEY_HP: Final = "heat_pump"
KEY_HP_SET: Final = "heat_pump_setpoint"

_UNREADABLE: Final = frozenset({"unavailable", "unknown"})


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.pool_spa_control.{entry_id}"


def _held_settings(raw: Any, path: str = "") -> list[str]:
    """Each setting a kept record says SpotNav still holds, as `<load>.<setting> back to <the person's value>`."""
    if not isinstance(raw, Mapping):
        return []
    found: list[str] = []
    helds = raw.get("helds")
    device = Device.from_stored(raw.get("device"))
    on = "" if device is None else f" ({', '.join(ref.entity_id for ref in device.refs.values())})"
    if isinstance(helds, Mapping):
        for key, item in helds.items():
            if isinstance(key, str) and ((held := Held.from_stored(key, item)).holds() or held.late is not None):
                found.append(f"{path}{key}{on} back to {held.person if held.person is not None else 'unknown'}")
    for key, value in raw.items():
        if key != "helds" and isinstance(key, str) and isinstance(value, Mapping):
            found.extend(_held_settings(value, f"{path}{key}."))
    former = raw.get("former")
    for item in former if isinstance(former, list) else ():
        if isinstance(item, Mapping):
            found.extend(_held_settings(item.get("kept"), f"{path}{item.get('kind')}."))
    return found


def _entities(load: PoolPart | DeadlinePart) -> str:
    """The entities of what is still held on a device no longer chosen, for the log."""
    return ", ".join(
        ref.entity_id for part in load.parts() if part.owes() and part.device is not None for ref in part.device.refs.values()
    )


def to_unit(celsius: float, unit: Any) -> float:
    """A °C figure in the entity's unit (°F where it says so)."""
    if unit == UnitOfTemperature.FAHRENHEIT:
        return round(celsius * 9.0 / 5.0 + 32.0)
    return celsius


def platform_of(hass: HomeAssistant, entity_id: str | None) -> str | None:
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    if entity_id is None:
        return None
    entry = er.async_get(hass).async_get(entity_id)
    return None if entry is None else entry.platform


def device_binary_sensors(hass: HomeAssistant, entity_id: str | None) -> tuple[list[str], list[str]]:
    """`(flow, fault)`: the flow sensors (on: water flows) and the problem sensors (on: a fault, or no flow) on the
    entity's device."""
    from homeassistant.helpers import entity_registry as er  # noqa: PLC0415

    if entity_id is None:
        return [], []
    registry = er.async_get(hass)
    entry = registry.async_get(entity_id)
    if entry is None or entry.device_id is None:
        return [], []
    flow: list[str] = []
    fault: list[str] = []
    for item in er.async_entries_for_device(registry, entry.device_id):
        if item.domain != "binary_sensor" or item.disabled_by is not None:
            continue
        device_class = item.device_class or item.original_device_class
        words = f"{item.translation_key or ''} {item.original_name or ''} {item.name or ''} {item.unique_id}".casefold()
        if device_class == "problem":
            fault.append(item.entity_id)
        elif "flow" in words or "flöde" in words:
            flow.append(item.entity_id)
    return flow, fault


class PoolPart:
    """The pool's circulation and heat pump under control (see the module)."""

    def __init__(self, control: PoolSpaControl) -> None:
        self.control = control
        self.hass = control.hass
        self.circ = HoldPart(control.hass, "pool circulation", control.tz, control.log, control.async_keep)
        self.hp = HoldPart(control.hass, "pool heat pump", control.tz, control.log, control.async_keep)
        # Seen.
        self.circ_on_since: datetime | None = None
        self.circ_off_since: datetime | None = None
        self.hp_on_since: datetime | None = None
        #: Since when the heat pump reads off (from the first look reading it off: its past is not known), and when it
        #: was last seen to stop (the minimum off time counts from a stop seen).
        self.hp_off_since: datetime | None = None
        self.hp_stopped_at: datetime | None = None
        self.circ_stopped_at: datetime | None = None
        self.fault_until: datetime | None = None
        self.circ_read: str | None = None
        self.hp_read: str | None = None
        self.has_pump = False
        #: Whether the pump's state holds the circulation on (`None`: unreadable), when it last went idle, and a pump
        #: SpotNav does not control that does not say whether it runs.
        self.hp_holds: bool | None = None
        self.hp_idle_at: datetime | None = None
        self.pump_not_ours = False
        # Kept: the dial last written to the pump (°C), and whether SpotNav controlled it (how its running is told,
        # `_see`: one only watched may stand in heat all summer, idle).
        self.dial_written: float | None = None
        self.controls_pump = False
        #: The interlock's off has not shown after its tries, or the pump does not answer (`unverified`), until a
        #: reading says it is over (kept: a restart says the same); and since when the pump has not read (memory).
        self._unverified = False
        self._unread_since: datetime | None = None

    def stored(self) -> dict[str, Any]:
        return {
            "circulation": self.circ.stored(),
            "heat_pump": self.hp.stored(),
            "dial_written": self.dial_written,
            "controls_pump": self.controls_pump,
            "unverified": self._unverified,
        }

    def restore(self, raw: Any) -> None:
        if not isinstance(raw, dict):
            return
        self.circ.restore(raw.get("circulation"))
        self.hp.restore(raw.get("heat_pump"))
        self.dial_written = finite_number(raw.get("dial_written"))
        self.controls_pump = raw.get("controls_pump") is True
        self._unverified = raw.get("unverified") is True

    # ---- another device in the settings

    def parts(self) -> tuple[HoldPart, ...]:
        return (self.hp, self.circ)

    def follow(self, pool: PoolConfig | None, now: datetime) -> PoolPart | None:
        """The part that hands the old device or devices back, or waits for the old heat pump's run-on, where the
        settings name another one or none (see the module)."""
        circ = pump = None
        if pool is not None and pool.circulation_id is not None:
            circ = Device.of(self.hass, "switch", entity_id=pool.circulation_id)
        if pool is not None and (found := pool.heat_pump) is not None:
            if found.shape == SHAPE_CLIMATE:
                pump = Device.of(self.hass, found.shape, entity_id=found.entity_id)
            else:
                # Its `entity_id` only names it: never written.
                pump = Device.of(self.hass, found.shape, switch_id=found.switch_id, number_id=found.number_id)
        circ_moved, pump_moved = self.circ.moved(circ), self.hp.moved(pump)
        old = None
        if circ_moved or pump_moved:
            old = PoolPart(self.control)
            old.controls_pump = self.controls_pump or self.hp.owes()
            for name in ("hp_on_since", "hp_off_since", "hp_stopped_at", "hp_idle_at", "hp_holds"):
                setattr(old, name, getattr(self, name))
            # Each is read for the other's sake, also where it stays.
            old.circ.device, old.hp.device = self.circ.device, self.hp.device
            if pump_moved:
                old.hp = self.hp.leave(pump)
                old._never_start(now)
                self.dial_written = self.hp_on_since = self.hp_off_since = None
            if circ_moved:
                old.circ = self.circ.leave(circ)
                self.circ_on_since = self.circ_off_since = self.circ_stopped_at = None
            found = old.own_config()
            old._see(found, now)
            runs_on = pump_moved and not circ_moved and old.pump_runs_on(now, found)
            if not runs_on and not any(part.owes() for part in old.parts()):
                old = None
        if pool is not None:
            self.controls_pump = pool.control_heat_pump
        return old

    def _never_start(self, now: datetime) -> None:
        """A heat pump no longer chosen: off is what it is handed back to, whatever the person's value was, as nothing
        starts the circulation for it any more."""
        held = self.hp.helds.get(KEY_HP)
        if held is None or not (held.holds() or held.late is not None):
            return
        if held.person not in (None, "off") and self.hp.device is not None:
            entities = ", ".join(self.hp.device.ids(self.hass).values())
            self.control.log(now, self.hp.name, "left_off", person=held.person)
            _LOGGER.warning("SpotNav pool heat pump: %s is no longer chosen and is not started again", entities)
        held.person = "off"
        if held.pending is not None and held.pending.value != "off":
            # The person's heat was on its way back: turned off if it shows, also late.
            held.pending.home = False

    def circulation_now(self) -> str | None:
        """The id now of the circulation the holds are for."""
        return None if self.circ.device is None else self.circ.device.ids(self.hass).get("entity_id")

    def own_config(self) -> PoolConfig:
        """The devices held, as settings: their entities as they are named now, nothing else."""
        pump = None
        if self.hp.device is not None and self.hp.device.how in SHAPES:
            ids = self.hp.device.ids(self.hass)
            if (entity_id := ids.get("entity_id") or ids.get("switch_id")) is not None:
                pump = PoolHeatPump(entity_id, self.hp.device.how, ids.get("switch_id"), ids.get("number_id"))
        return PoolConfig(heat_pump=pump, circulation_id=self.circulation_now(), control_heat_pump=self.controls_pump)

    async def async_leave(self, now: datetime) -> bool:
        """One look at devices no longer chosen: handed back, the heat pump first, as at the opt-out. `True` once
        nothing of SpotNav's is on them or may still show, and the heat pump's run-on is over."""
        if not self.hp.owes() and self.control.taken_over(self, now):
            self.hp.device, self.hp.helds = None, {}
        pool = self.own_config()
        self._observe(now, pool)
        await self._async_exit(now, pool)
        if not self.hp.owes() and not self.pump_runs_on(now, pool):
            # Run on for: what it does from here on (under another circulation) holds nothing here.
            self.hp.device, self.hp.helds = None, {}
        waited_for = self.hp.device is not None and self.control.shares_circulation(self)
        return not waited_for and not any(part.owes() for part in self.parts())

    def trusted_circulation(self, now: datetime, pool: PoolConfig) -> bool:
        """Whether the interlock would start the heat pump on this circulation, and has the pump."""
        lead = self.circ_on_since is not None and now - self.circ_on_since >= timedelta(seconds=CIRC_LEAD_S)
        has_pump = pool.control_heat_pump and self.hp.state == STATE_CONTROLLED and self.hp_read is not None
        return has_pump and self.circ_read == "on" and lead and self._flow_ok(pool)

    def settling(self, now: datetime) -> bool:
        """Whether the heat pump just went off: its run-on is never cut short."""
        return self.hp_off_since is not None and self.pump_runs_on(now, self.own_config())

    # ---- reads

    def _state(self, entity_id: str | None) -> Any:
        return None if entity_id is None else self.hass.states.get(entity_id)

    def _switch(self, entity_id: str | None) -> str | None:
        state = self._state(entity_id)
        if state is None or state.state in _UNREADABLE:
            return None
        return state.state

    def _hp_values(self, pool: PoolConfig) -> tuple[str | None, float | None, Any, tuple[float | None, float | None]]:
        """The heat pump's on/off reading (a climate's mode, the switch), its setpoint as read, the setpoint's unit and
        its range."""
        pump = pool.heat_pump
        if pump is None:
            return None, None, None, (None, None)
        if pump.shape == SHAPE_CLIMATE:
            state = self._state(pump.entity_id)
            if state is None or state.state in _UNREADABLE:
                return None, None, None, (None, None)
            attributes = state.attributes
            unit = self.hass.config.units.temperature_unit
            return (
                state.state,
                finite_number(attributes.get("temperature")),
                unit,
                (finite_number(attributes.get("min_temp")), finite_number(attributes.get("max_temp"))),
            )
        on = self._switch(pump.switch_id)
        number = self._state(pump.number_id)
        if number is None or number.state in _UNREADABLE:
            return on, None, None, (None, None)
        attributes = number.attributes
        return (
            on,
            number_from_state(number.state),
            attributes.get("unit_of_measurement"),
            (finite_number(attributes.get("min")), finite_number(attributes.get("max"))),
        )

    def _on_value(self, pool: PoolConfig) -> str:
        pump = pool.heat_pump
        return "heat" if pump is not None and pump.shape == SHAPE_CLIMATE else "on"

    def _hp_call(self, pool: PoolConfig, value: Value) -> tuple[str, str, dict[str, Any]] | None:
        pump = pool.heat_pump
        if pump is None:
            return None
        if pump.shape == SHAPE_CLIMATE:
            if value not in ("heat", "off"):
                # Cool, auto, heat_cool: never written.
                return None
            return ("climate", "set_hvac_mode", {"entity_id": pump.entity_id, "hvac_mode": value})
        if pump.switch_id is None or value not in ("on", "off"):
            return None
        return ("switch", "turn_on" if value == "on" else "turn_off", {"entity_id": pump.switch_id})

    def _set_call(self, pool: PoolConfig, value: Value) -> tuple[str, str, dict[str, Any]] | None:
        pump = pool.heat_pump
        if pump is None or isinstance(value, str):
            return None
        if pump.shape == SHAPE_CLIMATE:
            return ("climate", "set_temperature", {"entity_id": pump.entity_id, "temperature": value})
        if pump.number_id is None:
            return None
        return ("number", "set_value", {"entity_id": pump.number_id, "value": value})

    def _circ_call(self, pool: PoolConfig, value: Value) -> tuple[str, str, dict[str, Any]] | None:
        entity_id = pool.circulation_id
        if entity_id is None or value not in ("on", "off"):
            return None
        return (entity_id.split(".", 1)[0], "turn_on" if value == "on" else "turn_off", {"entity_id": entity_id})

    def hp_cloud(self, pool: PoolConfig) -> bool:
        pump = pool.heat_pump
        if pump is None:
            return False
        return platform_of(self.hass, pump.switch_id or pump.entity_id) in CLOUD_DOMAINS

    def circ_cloud(self, pool: PoolConfig) -> bool:
        return platform_of(self.hass, pool.circulation_id) in CLOUD_PLATFORMS

    def hp_running(self, pool: PoolConfig) -> bool:
        """Whether the heat pump may run: any mode but off (another mode may run the compressor too)."""
        return self.hp_read is not None and self.hp_read != "off"

    def _run_on(self, now: datetime, pool: PoolConfig | None = None) -> bool:
        """The circulation must run: the heat pump runs (or a write to start it is in flight), or stopped less than
        `RUN_ON_MIN` ago. A heat pump SpotNav controls runs while its mode is not off; one it does not control runs
        while its `hvac_action` says so, and only a stop seen starts its run-on (review S2). An unreadable pump counts
        as running unless its last reading was off for the run-on (review B4). Another part's heat pump that this circulation runs for counts too."""
        return self.pump_runs_on(now, pool) or self.control.runs_on_for_another(self, now)

    def pump_runs_on(self, now: datetime, pool: PoolConfig | None) -> bool:
        """`_run_on` of this part's own heat pump."""
        held = self.hp.helds.get(KEY_HP)
        starting = held is not None and held.pending is not None and held.pending.value in ("heat", "on")
        if starting or self.hp_holds is True:
            return True
        run_on = timedelta(minutes=RUN_ON_MIN)
        if self.hp_holds is None and self.has_pump:
            return not (self.hp_off_since is not None and now - self.hp_off_since >= run_on)
        controlled = pool is not None and pool.control_heat_pump
        if controlled:
            return self.hp_off_since is not None and now - self.hp_off_since < run_on
        stops = [moment for moment in (self.hp_stopped_at, self.hp_idle_at) if moment is not None]
        return bool(stops) and now - max(stops) < run_on

    # ---- each look

    def _see(self, pool: PoolConfig, now: datetime) -> None:
        self.circ_read = self._switch(pool.circulation_id)
        if self.circ_read == "on":
            self.circ_on_since = self.circ_on_since or now
            self.circ_off_since = None
        elif self.circ_read is not None:
            if self.circ_on_since is not None:
                self.circ_stopped_at = now
            self.circ_on_since = None
            self.circ_off_since = self.circ_off_since or now
        hp_read, _set, _unit, _range = self._hp_values(pool)
        self.hp_read = hp_read
        pump = pool.heat_pump
        self.has_pump = pump is not None
        if hp_read is not None and hp_read != "off":
            self.hp_on_since = self.hp_on_since or now
        elif hp_read is not None:
            if self.hp_on_since is not None:
                self.hp_stopped_at = now
            self.hp_on_since = None
        # Whether the pump's state holds the circulation on (`_run_on`).
        action = None
        if pump is not None and pump.shape == SHAPE_CLIMATE and (state := self._state(pump.entity_id)) is not None:
            action = state.attributes.get("hvac_action")
        self.pump_not_ours = False
        if hp_read is None:
            holds: bool | None = None
        elif pool.control_heat_pump or action is None and hp_read == "off":
            holds = hp_read != "off"
        elif action is not None:
            holds = str(action) not in ("idle", "off")
        else:
            # A pump SpotNav does not control and that does not say whether it runs: its own flow switch protects it.
            holds = False
            self.pump_not_ours = True
        if holds is True:
            self.hp_off_since = None
        elif holds is False:
            if self.hp_holds is True:
                self.hp_idle_at = now
            self.hp_off_since = self.hp_off_since or now
        self.hp_holds = holds

    def _faulted(self, pool: PoolConfig, now: datetime) -> bool:
        pump = pool.heat_pump
        _flow, faults = device_binary_sensors(self.hass, None if pump is None else (pump.switch_id or pump.entity_id))
        if any((state := self.hass.states.get(entity_id)) is not None and state.state == "on" for entity_id in faults):
            if self.fault_until is None or self.fault_until <= now:
                self.control.log(now, "pool heat pump", "fault")
            self.fault_until = now + FAULT_HOLD
        return self.fault_until is not None and self.fault_until > now

    def _flow_ok(self, pool: PoolConfig) -> bool:
        """No flow sensor, or every one reads flow."""
        pump = pool.heat_pump
        flows, _faults = device_binary_sensors(self.hass, None if pump is None else (pump.switch_id or pump.entity_id))
        return all((state := self.hass.states.get(entity_id)) is not None and state.state == "on" for entity_id in flows)

    def _observe(self, now: datetime, pool: PoolConfig) -> float | None:
        """Read the pool and judge every reading against what SpotNav wrote; the heat pump's setpoint."""
        self._see(pool, now)
        hp_set_read = self._hp_values(pool)[1]
        read_back_hp = READ_BACK_CLOUD if self.hp_cloud(pool) else READ_BACK_LOCAL
        read_back_circ = READ_BACK_CLOUD if self.circ_cloud(pool) else READ_BACK_LOCAL
        self.circ.observe(KEY_CIRC, self.circ_read, now, read_back_circ)
        self.hp.observe(KEY_HP, self.hp_read, now, read_back_hp)
        if self.hp.observe(KEY_HP_SET, hp_set_read, now, read_back_hp) == OBSERVED_FOREIGN:
            # The person's setpoint at the panel is theirs: only a change of the dial writes again (review S1).
            self.dial_written = pool.target_c
        return hp_set_read

    async def async_look(self, now: datetime, pool: PoolConfig | None, action: str | None) -> None:
        """One look (see the module). `action` is what the plan does now (`heat`, `filter`, `off`)."""
        if pool is None:
            for part in (self.hp, self.circ):
                part.state, part.reason = STATE_OFF, None
            await self._async_exit(now, None)
            return
        hp_set_read = self._observe(now, pool)
        if not pool.season_open:
            # What SpotNav still holds is handed back first, as at an opt-out (the heat pump before the circulation,
            # the run-on respected); once nothing of SpotNav's is left, nothing is written at all.
            for part in (self.hp, self.circ):
                part.state, part.reason = STATE_SEASON_CLOSED, None
                part.restart_restore = False
            if self.hp.holds() or self.circ.holds():
                done = await self._async_exit(now, pool)
                if not done and self.hp.reason == REASON_RESTORE_WAITS:
                    # The person's heat would wait for the water to move; with the season closed the heat pump is
                    # left off (SpotNav's last value) rather than heated again.
                    held = self.hp.helds.get(KEY_HP)
                    if held is not None:
                        held.drop(self.hp_read)
                    self.hp.state, self.hp.reason = STATE_SEASON_CLOSED, None
                    done = not self.hp.holds() and not self.circ.holds()
                if done:
                    self.dial_written = None
                    for part in (self.hp, self.circ):
                        self.control.log(now, part.name, "let_go", why="season_closed")
            return
        for part in (self.hp, self.circ):
            part.trim(now)
        if self.hp.restart_restore or self.circ.restart_restore:
            await self._async_exit(now, pool)
            self.hp.restart_restore = self.hp.holds()
            self.circ.restart_restore = self.circ.holds()
            if self.hp.restart_restore or self.circ.restart_restore:
                return
        order = self.control.shed_until
        shed_heat = order(LOAD_POOL_HEAT, now) is not None
        shed_circ = order(LOAD_POOL_CIRCULATION, now) is not None
        if action is None:
            # No plan, or one gone stale (a look that failed): what is there is held, never read as off (review S5).
            hp_held, circ_held = self.hp.helds.get(KEY_HP), self.circ.helds.get(KEY_CIRC)
            keeping_hp = (self.hp_read if hp_held is None else hp_held.target(self.hp_read)) not in (None, "off")
            keeping_circ = (self.circ_read if circ_held is None else circ_held.target(self.circ_read)) == "on"
            want_hp = keeping_hp and not shed_heat and not shed_circ
            want_circ = keeping_circ and not shed_circ
        else:
            want_hp = action == "heat" and not shed_heat and not shed_circ
            want_circ = action in ("heat", "filter") and not shed_circ
        await self._async_heat_pump(now, pool, want_hp, hp_set_read)
        await self._async_circulation(now, pool, want_circ)

    def _blocked(self, part: HoldPart, entities: list[str | None], now: datetime) -> bool:
        """Kept off by a pause, an automation that steers the load, or an unreadable entity: `True` (the state set)."""
        part.automation = next(iter(steering_automations(self.hass, [e for e in entities if e])), None)
        if part.automation is not None:
            part.state, part.reason = STATE_PAUSED, REASON_AUTOMATION
            return True
        if part.paused(now):
            handed = part.paused_reason == REASON_FOREIGN_CHANGE
            part.state, part.reason = (STATE_HANDED_BACK if handed else STATE_PAUSED), part.paused_reason
            return True
        return False

    async def _async_heat_pump(self, now: datetime, pool: PoolConfig, want: bool, set_read: float | None) -> None:
        part = self.hp
        pump = pool.heat_pump
        if pump is None or not pool.control_heat_pump:
            part.state, part.reason = STATE_OFF, None
            await self._async_exit_hp(now, pool)
            return
        if self._blocked(part, [pump.entity_id, pump.switch_id, pump.number_id], now):
            # A write that did not show pauses the plan, never the interlock: the pump is turned off before anything
            # is handed back. An automation's or a person's pump is theirs.
            own_pause = part.automation is None and part.paused_reason == REASON_NO_READ_BACK
            if not (own_pause and self.hp_read is not None and await self._async_interlock(now, pool)):
                await self._async_exit_hp(now, pool)
            return
        if self.hp_read is None:
            part.state, part.reason = STATE_PAUSED, REASON_UNAVAILABLE
            return
        on_value = self._on_value(pool)
        if pump.shape == SHAPE_CLIMATE:
            state = self._state(pump.entity_id)
            modes = None if state is None else state.attributes.get("hvac_modes")
            if isinstance(modes, (list, tuple)) and not {"heat", "off"} <= {str(mode) for mode in modes}:
                # A climate that cannot be set to heat and off (a mapping of localtuya's, a panel's heater): never written.
                part.state, part.reason = STATE_PAUSED, REASON_UNSUPPORTED
                return
        if self.hp_read not in (on_value, "off"):
            # Another mode the person chose: watched until it reads heat or off again.
            part.state, part.reason = STATE_PAUSED, REASON_FOREIGN_MODE
            return
        part.state, part.reason = STATE_CONTROLLED, REASON_CLOUD if self.hp_cloud(pool) else None
        if await self._async_interlock(now, pool):
            return
        held = part.held(KEY_HP)
        heading_on = held.target(self.hp_read) == on_value
        faulted = self._faulted(pool, now)
        flow = self._flow_ok(pool)
        if want and not heading_on:
            if faulted:
                part.reason = REASON_FAULT
            elif self.circ_on_since is None or now - self.circ_on_since < timedelta(seconds=CIRC_LEAD_S) or not flow:
                part.reason = REASON_INTERLOCK
            elif (
                hold := held_back(
                    want_on=True,
                    on_since=None,
                    off_since=self.hp_stopped_at,
                    starts=part.budget.starts.get(KEY_HP, ()),
                    now=now,
                    rules=HEAT_PUMP_CYCLE,
                )
            ) is not None:
                # The short-cycle guard: the minimum off time waits quietly, a start over the cap says so.
                if hold.reason != HOLD_MIN_OFF:
                    part.reason = REASON_STARTS_CAP
            elif not await part.async_write(
                KEY_HP, self._hp_call(pool, on_value), on_value, now, kind=KIND_SWITCH, limit=ON_OFF_WRITES_DAY  # type: ignore[arg-type]
            ):
                part.reason = REASON_WRITE_CAP
            else:
                part.budget.note_start(KEY_HP, now)
        elif not want and heading_on and held.pending is None:
            if held_back(want_on=False, on_since=self.hp_on_since, off_since=None, now=now, rules=HEAT_PUMP_CYCLE) is None:
                # Off is never held back by the budget: the start counted the cycle.
                await part.async_write(KEY_HP, self._hp_call(pool, "off"), "off", now, kind=KIND_SWITCH, limit=None)  # type: ignore[arg-type]
        await self._async_dial(now, pool, set_read)

    async def _async_interlock(self, now: datetime, pool: PoolConfig) -> bool:
        """The interlock (or a fault): a heat pump that is on or heading there without the water moving is turned off
        at once, whoever started it and whatever the budget, the minimum on time or a pause of SpotNav's own say. An
        off that does not show is written again until the pump reads off (`HoldPart.hard_due`). `True` while it
        applies."""
        part = self.hp
        held = part.held(KEY_HP)
        if held.target(self.hp_read) != self._on_value(pool):
            return False
        faulted = self._faulted(pool, now)
        if not faulted and self.circ_read == "on" and self._flow_ok(pool):
            return False
        if (held.pending is None or held.pending.value != "off") and part.hard_due(KEY_HP, "off", now):
            await part.async_write(KEY_HP, self._hp_call(pool, "off"), "off", now, kind=KIND_SWITCH, limit=None)  # type: ignore[arg-type]
        part.reason = REASON_FAULT if faulted else REASON_INTERLOCK
        return True

    async def _async_dial(self, now: datetime, pool: PoolConfig, set_read: float | None) -> None:
        """The dial's water temperature written to the pump once per change, within its range."""
        part = self.hp
        if set_read is None or same(self.dial_written, pool.target_c) or part.state != STATE_CONTROLLED:
            return
        _on, _set, unit, (low, high) = self._hp_values(pool)
        value = to_unit(pool.target_c, unit)
        if (low is not None and value < low) or (high is not None and value > high):
            self.dial_written = pool.target_c
            return
        held = part.held(KEY_HP_SET)
        if held.pending is not None:
            return
        if same(set_read, value):
            self.dial_written = pool.target_c
            return
        call = self._set_call(pool, value)
        if call is None:
            return
        if await part.async_write(KEY_HP_SET, call, value, now, kind=KIND_SETTING, limit=SETPOINT_WRITES_DAY):
            self.dial_written = pool.target_c
        else:
            part.reason = REASON_WRITE_CAP

    async def _async_circulation(self, now: datetime, pool: PoolConfig, want: bool) -> None:
        part = self.circ
        if pool.circulation_id is None or not pool.control_circulation:
            part.state, part.reason = STATE_OFF, None
            await self._async_exit_circ(now, pool)
            return
        if self._blocked(part, [pool.circulation_id], now):
            await self._async_exit_circ(now, pool)
            return
        if self.circ_read is None:
            part.state, part.reason = STATE_PAUSED, REASON_UNAVAILABLE
            return
        part.state, part.reason = STATE_CONTROLLED, REASON_CLOUD if self.circ_cloud(pool) else None
        if self.pump_not_ours:
            # The heat pump is the person's and does not say when it runs: the circulation follows the plan only, the
            # pump's own flow switch protects it (turn on the heat pump's control too).
            part.reason = REASON_PUMP_NOT_OURS
        held = part.held(KEY_CIRC)
        heading_on = held.target(self.circ_read) == "on"
        run_on = self._run_on(now, pool)
        if (want or run_on) and not heading_on:
            if run_on:
                # The heat pump needs the water moving: on at once.
                await part.async_write(KEY_CIRC, self._circ_call(pool, "on"), "on", now, kind=KIND_SWITCH, limit=None)  # type: ignore[arg-type]
                part.budget.note_start(KEY_CIRC, now)
                return
            hold = held_back(
                want_on=True,
                on_since=None,
                off_since=self.circ_stopped_at,
                starts=part.budget.starts.get(KEY_CIRC, ()),
                now=now,
                rules=CIRCULATION_CYCLE,
            )
            if hold is not None:
                # The short-cycle guard: the minimum off time waits quietly, a start over a cap says so.
                if hold.reason != HOLD_MIN_OFF:
                    part.reason = REASON_STARTS_CAP
                return
            if await part.async_write(KEY_CIRC, self._circ_call(pool, "on"), "on", now, kind=KIND_SWITCH, limit=ON_OFF_WRITES_DAY):  # type: ignore[arg-type]
                part.budget.note_start(KEY_CIRC, now)
            else:
                part.reason = REASON_WRITE_CAP
        elif not want and heading_on and held.pending is None:
            if run_on:
                part.reason = REASON_RUN_ON
                return
            if held_back(want_on=False, on_since=self.circ_on_since, off_since=None, now=now, rules=CIRCULATION_CYCLE):
                return
            await part.async_write(KEY_CIRC, self._circ_call(pool, "off"), "off", now, kind=KIND_SWITCH, limit=None)  # type: ignore[arg-type]

    # ---- exits

    async def _async_exit_hp(self, now: datetime, pool: PoolConfig | None) -> bool:
        """The person's mode and setpoint back where the pump still reads SpotNav's; their `heat` only while the
        circulation reads on (the interlock holds at an exit too). `True` when nothing of SpotNav's is left."""
        if pool is None or pool.heat_pump is None:
            for held in self.hp.helds.values():
                held.drop(None)
            return True
        circulating = self.circ_read == "on"
        held = self.hp.helds.get(KEY_HP)
        if (
            held is not None
            and held.pending is None
            and held.ours(self.hp_read)
            and self.hp_read not in (None, "off")
            and held.person != "off"
            and not circulating
        ):
            # The person's value is on, but the water is not moving: SpotNav's on is turned off first (the interlock
            # holds at an exit too); the person's on is then not written back.
            await self.hp.async_write(KEY_HP, self._hp_call(pool, "off"), "off", now, kind=KIND_SWITCH, limit=None)  # type: ignore[arg-type]
            return False
        if (
            held is not None
            and held.pending is None
            and held.ours(self.hp_read)
            and held.person not in (None, "off")
            and not circulating
        ):
            # The person's heat waits for the water to move: kept, shown, and written back at the first look the
            # circulation reads on (never dropped; review S3).
            self.hp.state, self.hp.reason = STATE_PAUSED, REASON_RESTORE_WAITS
            return False

        def mode_call(value: Value) -> tuple[str, str, dict[str, Any]] | None:
            if value != "off" and not circulating:
                return None
            return self._hp_call(pool, value)

        done = await self.hp.async_give_back(KEY_HP, self.hp_read, mode_call, now)
        done = await self.hp.async_give_back(KEY_HP_SET, self._hp_values(pool)[1], lambda v: self._set_call(pool, v), now) and done
        if done and not pool.control_heat_pump:
            self.dial_written = None
        return done

    async def _async_exit_circ(self, now: datetime, pool: PoolConfig | None) -> bool:
        """The person's circulation back where it still reads SpotNav's; an off only once the heat pump's run-on is
        over."""
        if pool is None or pool.circulation_id is None:
            for held in self.circ.helds.values():
                held.drop(None)
            return True
        held = self.circ.helds.get(KEY_CIRC)
        if held is not None and held.person == "off" and held.ours(self.circ_read) and self._run_on(now, pool):
            return False
        return await self.circ.async_give_back(KEY_CIRC, self.circ_read, lambda v: self._circ_call(pool, v), now)

    async def _async_exit(self, now: datetime, pool: PoolConfig | None) -> bool:
        """Both handed back, the heat pump first."""
        if pool is not None:
            self._see(pool, now)
        hp = await self._async_exit_hp(now, pool)
        circ = await self._async_exit_circ(now, pool)
        return hp and circ

    # ---- the shed order

    def offers(self, now: datetime, pool: PoolConfig, *, beyond: bool, until_max: datetime | None) -> dict[str, Offer]:
        """The live offers of the loads SpotNav controls locally (cloud routes and watched loads: none here)."""
        from ..site.shed_order import Offer  # noqa: PLC0415

        out: dict[str, Offer] = {}
        order = self.control.shed_until
        running = self.hp_running(pool)
        hp_give = (pool.heat_pump_kw or DEFAULT_HEAT_PUMP_KW) * 1000.0
        if pool.season_open and pool.control_heat_pump and self.hp.state == STATE_CONTROLLED and not self.hp_cloud(pool):
            if order(LOAD_POOL_HEAT, now) is not None:
                out[LOAD_POOL_HEAT] = Offer(live=True, ready=True, give_w=hp_give, drawing=running, held=not running, pending=running)
            else:
                settled = self.hp_on_since is not None and now - self.hp_on_since >= HEAT_PUMP_CYCLE.min_on
                ready = running and settled
                out[LOAD_POOL_HEAT] = Offer(
                    live=True, ready=ready, give_w=hp_give if running else 0.0, drawing=running,
                    why=None if ready else ("min_on" if running else "off"),
                )
        # A live circulation step would turn a cloud heat pump off with it: never (review S4).
        cloud_pump_on = pool.control_heat_pump and self.hp_cloud(pool) and running
        if (
            pool.season_open
            and pool.control_circulation
            and self.circ.state == STATE_CONTROLLED
            and not self.circ_cloud(pool)
            and not cloud_pump_on
        ):
            on = self.circ_read == "on"
            give = (pool.circulation_kw or DEFAULT_CIRCULATION_KW) * 1000.0 + (hp_give if running else 0.0)
            if order(LOAD_POOL_CIRCULATION, now) is not None:
                # Held once it reads off; the heat pump's run-on comes first (a slow step).
                out[LOAD_POOL_CIRCULATION] = Offer(
                    live=True, ready=True, give_w=give, drawing=on, held=not on, pending=on, until_max=until_max
                )
            else:
                settled = self.circ_on_since is not None and now - self.circ_on_since >= CIRCULATION_CYCLE.min_on
                fits = beyond or (until_max is not None and until_max > now)
                ready = on and settled and fits
                why = None if ready else ("off" if not on else "min_on" if not settled else "need")
                out[LOAD_POOL_CIRCULATION] = Offer(
                    live=True, ready=ready, give_w=give if on else 0.0, drawing=on, why=why,
                    until_max=None if beyond else until_max,
                )
        return out

    def unverified(self, now: datetime, pool: PoolConfig | None) -> SafetyCase | None:
        """The heat pump may run without circulation and cannot be turned off, for the safety notices
        (`notifications/safety.py`): the interlock's off (`_async_interlock`) has not shown after its tries
        (`HoldPart.hard_failed`) and the pump still reads on; or the pump SpotNav controls read on last, with the
        circulation not on when last read, and has not read for `HOME_RETRY`. `None` while all is well, also after
        one lost answer or a short time unreadable. Once it stands it stays (kept, so a restart says the same) until
        the pump reads off or the water moves again with no fault, or the pump is no longer chosen."""
        pump = None if pool is None else pool.heat_pump
        if pool is None or pump is None:
            self._unverified, self._unread_since = False, None
            return None
        self._unread_since = None if self.hp_read is not None else (self._unread_since or now)
        away = self._unread_since is not None and now - self._unread_since >= HOME_RETRY
        if self.hp_read == "off" or (
            self.hp_read is not None and self.circ_read == "on" and self._flow_ok(pool) and not self._faulted(pool, now)
        ):
            self._unverified = False
        elif self.hp_read not in (None, "off") and self.hp.hard_failed(KEY_HP, now) == "off":
            self._unverified = True
        elif away and pool.control_heat_pump and self.hp_on_since is not None and self.circ_on_since is None and self.circ_read != "on":
            self._unverified = True
        if not self._unverified:
            return None
        entity_id = pump.switch_id or pump.entity_id
        return SafetyCase(CASE_POOL_NO_FLOW, shown_name(self.hass, entity_id), key=entity_id, unreachable=self.hp_read is None)

    def status(self, now: datetime, pool: PoolConfig) -> dict[str, dict[str, Any]]:
        return {
            "heat_pump": self.hp.status(now, enabled=pool.control_heat_pump, live=not self.hp_cloud(pool)),
            "circulation": self.circ.status(now, enabled=pool.control_circulation, live=not self.circ_cloud(pool)),
        }


@dataclass(slots=True)
class Former:
    """A device no longer chosen that is being handed back (see the module)."""

    kind: str
    part: PoolPart | DeadlinePart
    lapse: Lapse


class PoolSpaControl:
    """The site's pool, spa and sauna control (see the module). Never raises into the site."""

    def __init__(self, hass: HomeAssistant, site: Any) -> None:
        from ..spa.control import DeadlinePart  # noqa: PLC0415 - the spa's part imports this module's helpers

        self.hass = hass
        self.site = site
        self._store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, store_key(site.entry_id))
        self.log_lines: deque[dict[str, Any]] = deque(maxlen=LOG_SIZE)
        self.pool = PoolPart(self)
        self.spa = DeadlinePart(self, "spa")
        self.sauna = DeadlinePart(self, "sauna")
        self.former: list[Former] = []
        #: What cannot be verified now, as of the last look that judged it (`safety_cases`; `None`: none has yet).
        self._unverified: tuple[SafetyCase, ...] | None = None
        #: The settings the parts follow now (`_follow`).
        self._followed: HeatConfig | None = None
        self._closed = False
        self._started = False
        self._looking = False
        self._again = False
        self._task: asyncio.Task[None] | None = None
        self._timer_cancel: Callable[[], None] | None = None
        self._saved: dict[str, Any] | None = None
        self._save_pending = False

    @property
    def shadow(self) -> PoolSpaShadow:
        return self.site.pool_spa

    def tz(self) -> str:
        return self.shadow.tz

    def config(self) -> HeatConfig:
        return self.shadow.config()

    def log(self, now: datetime, part: str, what: str, **extra: Any) -> None:
        self.log_lines.append({"at": now.isoformat(), "part": part, "what": what, **extra})

    def shed_until(self, load: str, now: datetime) -> datetime | None:
        order = getattr(self.site, "shed_order", None)
        return None if order is None else order.until(load, now)

    # ---- kept

    def _data(self) -> dict[str, Any]:
        return {
            "pool": self.pool.stored(),
            "spa": self.spa.stored(),
            "sauna": self.sauna.stored(),
            "former": [
                {"kind": item.kind, "since": item.lapse.since.isoformat(), "kept": item.part.stored()} for item in self.former
            ],
        }

    def _save(self) -> None:
        if self._save_pending or self._data() == self._saved:
            return
        self._save_pending = True
        self._store.async_delay_save(self._data_to_save, _SAVE_DELAY_S)

    def _data_to_save(self) -> dict[str, Any]:
        self._save_pending = False
        data = self._data()
        self._saved = copy.deepcopy(data)
        return data

    async def async_save(self) -> None:
        data = self._data()
        if data != self._saved:
            kept = copy.deepcopy(data)
            # The store drops a delayed save of its own here, so the next change must schedule one again.
            self._save_pending = False
            await self._store.async_save(data)
            self._saved = kept

    async def async_keep(self) -> bool:
        """Store everything now (before a write that is no hard rule's). `False` when it failed or took too long; a
        disk Home Assistant could not write to is only logged by its store."""
        try:
            async with asyncio.timeout(KEEP_TIMEOUT_S):
                await self.async_save()
        except (HomeAssistantError, OSError, TimeoutError, TypeError, ValueError):
            # The caller decides what may still be written.
            _LOGGER.warning("SpotNav pool and spa control: its record could not be saved", exc_info=True)
            return False
        return True

    @staticmethod
    async def async_remove_stored(hass: HomeAssistant, entry_id: str) -> None:
        """Forget the record when the site is removed. What the unload's hand-back could not give back (a circulation
        kept for its run-on, a write not read back) is the last record of it: logged first, so it can be set back by
        hand."""
        store: Store[dict[str, Any]] = Store(hass, STORE_VERSION, store_key(entry_id))
        try:
            kept = await store.async_load()
        except Exception:  # noqa: BLE001 - nothing to tell
            _LOGGER.debug("async_remove_stored: ignored failure (nothing to tell)", exc_info=True)
            kept = None
        held = _held_settings(kept)
        if held:
            _LOGGER.warning(
                "SpotNav pool and spa control: removed while a change of its was not handed back; set it back by hand: %s",
                "; ".join(held),
            )
        await store.async_remove()

    def restore_former(self, raw: Any) -> None:
        """The devices no longer chosen that were still being handed back. One whose record does not say which device
        it is is dropped: nothing could be written to it."""
        from ..spa.control import DeadlinePart  # noqa: PLC0415 - the spa's part imports this module's helpers

        self.former = []
        for item in raw if isinstance(raw, list) else ():
            if not isinstance(item, Mapping):
                continue
            kind, since = item.get("kind"), aware_instant(item.get("since"))
            if kind not in ("pool", "spa", "sauna") or since is None:
                continue
            part = PoolPart(self) if kind == "pool" else DeadlinePart(self, kind)
            part.restore(item.get("kept"))
            if any(held.owes() and held.device is None for held in part.parts()):
                _LOGGER.warning("SpotNav pool and spa control: a %s no longer chosen could not be told; let go", kind)
                continue
            self.former.append(Former(kind, part, Lapse(since)))

    # ---- devices no longer chosen

    def _follow(self, config: HeatConfig, now: datetime) -> None:
        """Each load's part follows the settings; what SpotNav held on a device they no longer name is handed back on
        its own."""
        self._followed = config
        for kind, old in (
            ("sauna", self.sauna.follow(config.sauna)),
            ("pool", self.pool.follow(config.pool, now)),
            ("spa", self.spa.follow(config.spa)),
        ):
            if old is None:
                continue
            self.former.append(Former(kind, old, Lapse(now)))
            self.log(now, kind, "no_longer_chosen")
            _LOGGER.info("SpotNav %s: no longer chosen; handed back: %s", kind, _entities(old) or "nothing held")

    async def _async_former(self, item: Former, now: datetime) -> None:
        item.lapse.look(now)
        over = item.lapse.over(now, FORMER_FOR, HOME_RETRY)
        done, ended = False, over
        try:
            done = await item.part.async_leave(now)
            # What its last look set off is seen to its end.
            busy = self._pending(item.part.parts()) or (isinstance(item.part, PoolPart) and item.part.settling(now))
            ended = done or (over and not busy)
        finally:
            if ended:
                self.former.remove(item)
        if done:
            self.log(now, item.kind, "handed_back_old")
        elif ended and (left := _entities(item.part)):
            _LOGGER.warning(
                "SpotNav %s: %s, no longer chosen, could not be handed back; check what it is set to",
                item.kind,
                left,
            )

    def _sharing(self, asking: PoolPart) -> list[tuple[PoolPart, PoolConfig]]:
        """The other pool parts, chosen or not, on the circulation of [asking], with their settings."""
        chosen = None if self._followed is None else self._followed.pool
        former = [(item.part, item.part.own_config()) for item in self.former if isinstance(item.part, PoolPart)]
        return [
            (part, pool)
            for part, pool in ((self.pool, chosen), *former)
            if part is not asking and pool is not None and part.circulation_now() == asking.circulation_now()
        ]

    def shares_circulation(self, asking: PoolPart) -> bool:
        """Whether another part may still turn off the circulation of [asking]."""
        return any(part is self.pool or part.circ.owes() for part, _pool in self._sharing(asking))

    def runs_on_for_another(self, asking: PoolPart, now: datetime) -> bool:
        """Whether the heat pump of another part, chosen or not, needs the circulation of [asking]."""
        for part, pool in self._sharing(asking):
            part._see(pool, now)
            if part.pump_runs_on(now, pool):
                return True
        return False

    def taken_over(self, old: PoolPart, now: datetime) -> bool:
        """Whether the heat pump [old] waits for has stayed, and the chosen circulation, another one, has taken over
        from the old one (see the module). Never at the stop: the interlock ends there."""
        new, pool = self.pool, None if self._followed is None else self._followed.pool
        if pool is None or self._closed or old.hp.device is None or new.hp.device is None:
            return False
        if old.hp.device.ids(self.hass) != new.hp.device.ids(self.hass) or old.circulation_now() == new.circulation_now():
            return False
        new._see(pool, now)
        return new.trusted_circulation(now, pool)

    def _watched(self, entities: tuple[str | None, ...]) -> bool:
        """Whether one of `entities` is still being handed back: its load only watches until that is done."""
        return any(
            entity_id in entities
            for item in self.former
            for part in item.part.parts()
            if part.owes() and part.device is not None
            for entity_id in part.device.ids(self.hass).values()
        )

    def _deadline_block[T: (SpaConfig, SaunaConfig)](self, block: T | None) -> T | None:
        return replace(block, control=False) if block is not None and self._watched((block.entity_id,)) else block

    def _pool_block(self, pool: PoolConfig | None) -> PoolConfig | None:
        if pool is not None and self._watched((pool.circulation_id,)):
            pool = replace(pool, control_circulation=False)
        if pool is not None and (pump := pool.heat_pump) and self._watched((pump.entity_id, pump.switch_id, pump.number_id)):
            pool = replace(pool, control_heat_pump=False)
        return pool

    # ---- life cycle

    async def async_start(self) -> None:
        try:
            raw = await self._store.async_load()
        except Exception:  # noqa: BLE001 - a record SpotNav cannot read: nothing held is known
            _LOGGER.warning("SpotNav pool and spa control: its record could not be read", exc_info=True)
            raw = None
        if isinstance(raw, dict):
            self.pool.restore(raw.get("pool"))
            self.spa.restore(raw.get("spa"))
            self.sauna.restore(raw.get("sauna"))
            self.restore_former(raw.get("former"))
            self._saved = copy.deepcopy(self._data())
        self._started = True
        self._timer_cancel = async_track_time_interval(self.hass, self._async_tick, timedelta(seconds=LOOK_S))
        self.request_look()

    @callback
    def halt(self) -> None:
        self._closed = True
        if self._timer_cancel is not None:
            self._timer_cancel()
            self._timer_cancel = None

    async def async_shutdown(self) -> None:
        """Hand everything back (bounded): the heat pump before the circulation, the circulation only once the heat
        pump's run-on is over (else kept, and handed back at the next start); the spa and the sauna side by side."""
        self.halt()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                async with asyncio.timeout(SHUTDOWN_WAIT_S):
                    await asyncio.wait({self._task})
            except TimeoutError:
                _LOGGER.warning("SpotNav pool and spa control: a look did not end at the stop")
        if not self._started:
            return
        now = dt_util.utcnow()
        try:
            config = self.config()
            self._follow(config, now)
        except Exception:  # noqa: BLE001 - nothing known to hand back by: kept for the next start
            config = None
        jobs = []
        if config is not None:
            if (self.pool.hp.holds() or self.pool.circ.holds()) and config.pool is not None:
                parts = (self.pool.hp, self.pool.circ)
                jobs.append(self._async_settle(lambda: self.pool._async_exit(now, config.pool), parts))
            for part, block in ((self.spa, config.spa), (self.sauna, config.sauna)):
                if part.part.holds():
                    jobs.append(self._async_settle(lambda part=part, block=block: part.async_exit(now, block), (part.part,)))
            jobs.extend(
                self._async_settle(lambda old=item.part: old.async_leave(now), item.part.parts())
                for item in self.former
                if any(part.holds() for part in item.part.parts())
            )
        if jobs:
            await asyncio.gather(*jobs, return_exceptions=True)
        try:
            await self.async_save()
        except Exception:  # noqa: BLE001 - what was stored before stands
            _LOGGER.warning("SpotNav pool and spa control: its record could not be saved", exc_info=True)

    async def _async_settle(self, exit_once: Callable[[], Any], parts: tuple[HoldPart, ...]) -> None:
        """One exit at the stop, then its writes read back for up to `SHUTDOWN_WAIT_S`; what does not show stays kept
        and is handed back at the next start."""
        try:
            async with asyncio.timeout(SHUTDOWN_WAIT_S):
                await exit_once()
                for _try in range(int(SHUTDOWN_WAIT_S / 0.2)):
                    await asyncio.sleep(0.2)
                    self._confirm_all(dt_util.utcnow())
                    if self._pending(parts):
                        continue  # its own writes only: another load's slow device never holds this one's hand-back
                    # A start on its way at the stop has read back now: it is handed back too. What wrote nothing
                    # more waits for something else (the run-on) or is done.
                    if await exit_once() or not self._pending(parts):
                        break
        except TimeoutError:
            _LOGGER.warning("SpotNav pool and spa control: a hand-back did not show by the stop")
        except Exception:  # noqa: BLE001 - kept for the next start
            _LOGGER.warning("SpotNav pool and spa control: a hand-back at the stop failed", exc_info=True)

    def _confirm_all(self, now: datetime) -> None:
        """Read every write still awaited."""
        config = self._followed or self.config()
        chosen = ((self.pool, config.pool), (self.spa, config.spa), (self.sauna, config.sauna))
        for part, block in (*chosen, *((item.part, item.part.own_config()) for item in self.former)):
            if isinstance(part, PoolPart) and isinstance(block, PoolConfig):
                part._see(block, now)
                part.circ.observe(KEY_CIRC, part.circ_read, now, READ_BACK_CLOUD)
                part.hp.observe(KEY_HP, part.hp_read, now, READ_BACK_CLOUD)
                part.hp.observe(KEY_HP_SET, part._hp_values(block)[1], now, READ_BACK_CLOUD)
            elif not isinstance(part, PoolPart) and isinstance(block, (SpaConfig, SaunaConfig)):
                part.observe(now, block)

    @staticmethod
    def _pending(parts: tuple[HoldPart, ...]) -> bool:
        return any(held.pending is not None for part in parts for held in part.helds.values())

    # ---- looks

    @callback
    def _async_tick(self, _now: datetime) -> None:
        self.request_look()

    @callback
    def request_look(self) -> None:
        if self._closed or not self._started:
            return
        if self._looking:
            self._again = True
            return
        self._looking = True
        self._task = self.hass.async_create_background_task(self._async_looks(), f"{DOMAIN} pool control {self.site.entry_id}")

    async def _async_looks(self) -> None:
        try:
            while True:
                self._again = False
                await self.async_look(dt_util.utcnow())
                if not self._again or self._closed:
                    break
        finally:
            self._looking = False

    async def async_look(self, now: datetime) -> None:
        """One look over the pool, the spa and the sauna. Never raises."""
        try:
            config = self.config()
            self._follow(config, now)
        except Exception:  # noqa: BLE001 - tried again at the next look
            _LOGGER.debug("SpotNav pool and spa control: the settings could not be read", exc_info=True)
            return
        shadow = self.shadow
        would = getattr(shadow, "would", None)
        would_at = getattr(shadow, "would_at", None)
        stale = would_at is not None and now - would_at > STALE_PLAN
        action = None if would is None or stale else would.get("action")
        # The sauna first: its lock's off never waits for another load's slow device. The pool after the devices no
        # longer chosen: its circulation runs on for a heat pump among them.
        looks: tuple[tuple[str, Callable[[], Awaitable[None]]], ...] = (
            ("sauna", lambda: self.sauna.async_look(now, self._deadline_block(config.sauna))),
            *((f"{item.kind} no longer chosen", partial(self._async_former, item, now)) for item in self.former),
            ("pool", lambda: self.pool.async_look(now, self._pool_block(config.pool), action)),
            ("spa", lambda: self.spa.async_look(now, self._deadline_block(config.spa))),
            ("safety cases", lambda: self._async_judge(now, config)),
        )
        for name, look in looks:
            try:
                await look()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - the next look tries again
                _LOGGER.warning("SpotNav pool and spa control: a look at the %s failed", name, exc_info=True)
        self._save()

    async def _async_judge(self, now: datetime, config: HeatConfig) -> None:
        """What cannot be verified after this look's writes, the devices no longer chosen included."""
        found = [
            self.sauna.unverified(now, self._deadline_block(config.sauna)),
            self.pool.unverified(now, self._pool_block(config.pool)),
            self.spa.unverified(now, self._deadline_block(config.spa)),
        ]
        for item in self.former:
            part = item.part
            if isinstance(part, PoolPart):
                found.append(part.unverified(now, part.own_config()))
            else:
                found.append(part.unverified(now, part.own_config()))
        self._unverified = tuple(case for case in found if case is not None)

    def safety_cases(self, _now: datetime) -> tuple[SafetyCase, ...] | None:
        """What the pool, the spa and the sauna cannot verify, as of the last look (`notifications/safety_notice.py`);
        `None` until a look has judged it after the start: what was told before then stands."""
        return self._unverified

    # ---- what the shadow, the shed order and the card read

    def holds_any(self) -> bool:
        loads = (self.pool, self.spa, self.sauna, *(item.part for item in self.former))
        return any(part.holds() for load in loads for part in load.parts())

    def diagnostics(self) -> dict[str, Any]:
        return {
            "pool": {
                "kept": self.pool.stored(),
                "circulation": {"state": self.pool.circ.state, "reason": self.pool.circ.reason, "read": self.pool.circ_read},
                "heat_pump": {"state": self.pool.hp.state, "reason": self.pool.hp.reason, "read": self.pool.hp_read},
                "fault_until": None if self.pool.fault_until is None else self.pool.fault_until.isoformat(),
            },
            "spa": self.spa.diagnostics(),
            "sauna": self.sauna.diagnostics(),
            "former": self._data()["former"],
            "log": list(self.log_lines),
        }
