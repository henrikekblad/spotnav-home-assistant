"""The site's heat settings (SpotNav 3.0 heat card, plan `plans/v3_heat_card.md`): the wanted house temperature, home
or away, the cooler night, the sensors, the control paths and the zones. Pure: read from and written to the site
entry's data under `CONF_HEAT` (`api/heat.py`), judged here.

These settings say what SpotNav aims for and which entities it would steer. Nothing here writes to a heat pump, a
thermostat or a relay; only `control_enabled` lets the heat control (`heat/control.py`) steer the pump through the
chosen path (a relay, SG Ready's contacts, the SG Ready API's mode, a curve offset: `heat/paths.py`).

An indoor sensor's offset is its room's own aim against the house target (a cooler upstairs at -1.5, a sensor that
reads half a degree too warm at +0.5): the coldest-room rule and the comfort review compare each sensor's reading less
its offset with the house's band.

Stored shape (every key optional in storage; a missing or broken one reads as its default, so an older entry or a
hand-edited one never fails a read):

    {target_c: 16..25 in 0.5 steps (21),
     mode: "home" | "away", away_until: ISO instant with offset | null (set while away),
     away_delta_c: 1..6 in 0.5 steps (3: the setback while away, never below 16 °C),
     night: {on: bool, delta_c: 0.5..3 in 0.5 steps, start: "HH:MM", end: "HH:MM"} (off, 1, 23:00, 06:00),
     indoor_sensors: [sensor ids] (up to 8), outdoor_sensor: sensor id | null (null: the house forecast's own),
     indoor_offsets: [{entity_id: one of the indoor sensors, offset_c: -3..3 in 0.5 steps, never 0}] (none),
     control_enabled: bool (false: SpotNav's opt-in to switch the relay itself, `heat/control.py`),
     control_path: "none" | "relay" | "sg_ready" | "sg_ready_api" | "offset" | "setpoint", control_entity: id | null
     (the relay or contact A, the SG Ready API's mode number, the offset number, the climate entity),
     control_entity_b: id | null (SG Ready's second contact; the SG Ready API's activation switch),
     hot_water_entity: id | null,
     hot_water_sensors: [binary_sensor id (the pump's hot-water mode), temperature sensor id (the tank)] (each
     optional, at most one of each kind; an older entry's single `hot_water_sensor` id reads as a list of it),
     zones: [{entity_id: climate id, offset_c: -3..3 in 0.5 steps, control: bool}] (up to 8),
     water_heater: {entity_id: switch id, control: bool, tank_sensor: sensor id | null} | null,
     pool: the pool's block (`pool/config.py`) | null, spa: the spa's block (`spa/config.py`) | null,
     sauna: the sauna's block (`sauna/config.py`) | null,
     heat_notifications: {targets: [notify services], events: ["plan_at_risk", "pool_season"]}
     (`notifications/heat_settings.py`)}

A zone's `control` is the person's opt-in that lets SpotNav set that thermostat (`heat/zones_control.py`, relative to
the person's own setpoint: the zone's `offset_c` is kept but no longer acts). `water_heater` is a plain water heater
switched by a `switch` (an immersion element on its own thermostat): chosen alone it is watched, `control` lets
SpotNav switch it inside the legionella rules (`heat/water_heater.py`); `tank_sensor` an optional tank temperature.
`hot_water_entity` is the hot-water boost (a pulse switch or a button); `hot_water_sensors` is what the pump says of
its hot water where SpotNav has no adapter for it (`heat/hot_water_sensor.py`): a binary sensor is its hot-water mode,
a temperature sensor its tank; both may be chosen, each for its own part. `as_dict` also gives `hot_water_sensor`,
the one of them a reader of a single sensor shows (the mode, else the tank); a write may still name it, one id or
`null`, and it then replaces both. `pool`, `spa`, `sauna` and `heat_notifications` are judged by their own modules; each is an administrator's in `update_heat`
(the household's own pool and spa controls go through `spotnav/pool` and `spotnav/spa`). Their field errors name the
key inside the block (`pool.target_c`, `spa.baths`).
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final

from ..core.parse import finite_number
from ..notifications.heat_settings import (
    F_HEAT_NOTIFICATIONS,
    HeatNotifications,
    judge_heat_notifications,
    read_heat_notifications,
)
from ..pool.config import F_POOL, PoolConfig, apply_pool, read_pool
from ..sauna.config import F_SAUNA, SaunaConfig, apply_sauna, read_sauna
from ..spa.config import F_SPA, SpaConfig, apply_spa, read_spa

TARGET_MIN_C: Final = 16.0
TARGET_MAX_C: Final = 25.0
DEFAULT_TARGET_C: Final = 21.0
#: The comfort band around the target (plan section 15: fixed ±0.5 °C first).
BAND_C: Final = 0.5
#: Away: this far below the target (the site's `away_delta_c`, 1..6 in half degrees), never below the floor.
AWAY_DELTA_MIN_C: Final = 1.0
AWAY_DELTA_MAX_C: Final = 6.0
DEFAULT_AWAY_DELTA_C: Final = 3.0
AWAY_FLOOR_C: Final = TARGET_MIN_C
#: How far ahead an away date may be.
AWAY_MAX_DAYS: Final = 90
NIGHT_MIN_C: Final = 0.5
NIGHT_MAX_C: Final = 3.0
DEFAULT_NIGHT_C: Final = 1.0
DEFAULT_NIGHT_START: Final = "23:00"
DEFAULT_NIGHT_END: Final = "06:00"
OFFSET_MIN_C: Final = -3.0
OFFSET_MAX_C: Final = 3.0
MAX_SENSORS: Final = 8
MAX_ZONES: Final = 8
STEP_C: Final = 0.5

MODE_HOME: Final = "home"
MODE_AWAY: Final = "away"
MODES: Final = (MODE_HOME, MODE_AWAY)

PATH_NONE: Final = "none"
PATH_RELAY: Final = "relay"
PATH_SG_READY: Final = "sg_ready"
#: SG Ready written through the integration (NIBE S series): a mode number and the switch that lets it act.
PATH_SG_READY_API: Final = "sg_ready_api"
PATH_OFFSET: Final = "offset"
PATH_SETPOINT: Final = "setpoint"
PATHS: Final = (PATH_NONE, PATH_RELAY, PATH_SG_READY, PATH_SG_READY_API, PATH_OFFSET, PATH_SETPOINT)
#: The domains each control path's entity may be in.
PATH_DOMAINS: Final[dict[str, tuple[str, ...]]] = {
    PATH_RELAY: ("switch", "input_boolean"),
    PATH_SG_READY: ("switch", "input_boolean"),
    PATH_SG_READY_API: ("number", "input_number"),
    PATH_OFFSET: ("number", "input_number"),
    PATH_SETPOINT: ("climate",),
}
#: The paths with a second entity and its domains: SG Ready's contact B, the SG Ready API's activation switch.
PATH_DOMAINS_B: Final[dict[str, tuple[str, ...]]] = {
    PATH_SG_READY: ("switch", "input_boolean"),
    PATH_SG_READY_API: ("switch", "input_boolean"),
}
HOT_WATER_DOMAINS: Final = ("switch", "input_boolean", "button", "input_button")
#: The plain water heater's switch, and its optional tank sensor.
WATER_HEATER_DOMAINS: Final = ("switch", "input_boolean")
TANK_SENSOR_DOMAINS: Final = ("sensor",)
#: The heat pump's own hot-water sensors: its hot-water mode (a binary sensor) and its tank's temperature (a sensor).
HOT_WATER_SENSOR_DOMAINS: Final = ("binary_sensor", "sensor")
#: At most one of each kind.
MAX_HOT_WATER_SENSORS: Final = len(HOT_WATER_SENSOR_DOMAINS)

# The fields, as the write names them.
F_TARGET: Final = "target_c"
F_MODE: Final = "mode"
F_AWAY_UNTIL: Final = "away_until"
F_NIGHT: Final = "night"
F_AWAY_DELTA: Final = "away_delta_c"
F_INDOOR: Final = "indoor_sensors"
F_OUTDOOR: Final = "outdoor_sensor"
F_PATH: Final = "control_path"
F_CONTROL: Final = "control_entity"
F_CONTROL_B: Final = "control_entity_b"
F_HOT_WATER: Final = "hot_water_entity"
F_HOT_WATER_SENSOR: Final = "hot_water_sensor"
F_HOT_WATER_SENSORS: Final = "hot_water_sensors"
F_ZONES: Final = "zones"
F_INDOOR_OFFSETS: Final = "indoor_offsets"
F_CONTROL_ENABLED: Final = "control_enabled"
F_WATER_HEATER: Final = "water_heater"
FIELDS: Final = (
    F_TARGET, F_MODE, F_AWAY_UNTIL, F_AWAY_DELTA, F_NIGHT, F_INDOOR, F_OUTDOOR, F_PATH, F_CONTROL, F_CONTROL_B, F_HOT_WATER,
    F_HOT_WATER_SENSOR, F_HOT_WATER_SENSORS, F_ZONES,
    F_INDOOR_OFFSETS, F_CONTROL_ENABLED, F_WATER_HEATER, F_POOL, F_SPA, F_SAUNA, F_HEAT_NOTIFICATIONS,
)
#: What anyone who can see the card may change (the dial and home/away, a thermostat's own controls); the rest is an
#: administrator's.
USER_FIELDS: Final = frozenset({F_TARGET, F_MODE, F_AWAY_UNTIL})

# Field error codes (stable, the card words them).
ERR_INVALID: Final = "invalid_value"
ERR_RANGE: Final = "out_of_range"
ERR_STEP: Final = "not_a_step"
ERR_UNKNOWN_ENTITY: Final = "entity_not_found"
ERR_WRONG_KIND: Final = "wrong_kind"
ERR_TOO_MANY: Final = "too_many"
ERR_DUPLICATE: Final = "duplicate"
#: Two hot-water sensors of the same kind (two binary sensors, or two temperature sensors).
ERR_SAME_KIND: Final = "same_kind"
ERR_AWAY_PAST: Final = "away_in_past"
ERR_AWAY_FAR: Final = "away_too_far"
ERR_AWAY_MISSING: Final = "away_until_required"
ERR_UNKNOWN_FIELD: Final = "unknown_field"

_CLOCK: Final = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


@dataclass(frozen=True, slots=True)
class Night:
    on: bool = False
    delta_c: float = DEFAULT_NIGHT_C
    start: str = DEFAULT_NIGHT_START
    end: str = DEFAULT_NIGHT_END

    def as_dict(self) -> dict[str, Any]:
        return {"on": self.on, "delta_c": self.delta_c, "start": self.start, "end": self.end}

    def minutes(self) -> tuple[int, int]:
        """Start and end as minutes after midnight."""
        return clock_minutes(self.start), clock_minutes(self.end)

    def covers(self, minute_of_day: int) -> bool:
        """Whether a minute of the day lies in the night (it may run over midnight)."""
        start, end = self.minutes()
        if start == end:
            return False
        if start < end:
            return start <= minute_of_day < end
        return minute_of_day >= start or minute_of_day < end


@dataclass(frozen=True, slots=True)
class Zone:
    entity_id: str
    offset_c: float = 0.0
    #: The person's opt-in: SpotNav sets this thermostat (off: watched only).
    control: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {"entity_id": self.entity_id, "offset_c": self.offset_c, "control": self.control}


@dataclass(frozen=True, slots=True)
class WaterHeater:
    """A plain water heater's switch, the person's opt-in to let SpotNav switch it, and an optional tank sensor."""

    entity_id: str
    control: bool = False
    tank_sensor: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {"entity_id": self.entity_id, "control": self.control, "tank_sensor": self.tank_sensor}


@dataclass(frozen=True, slots=True)
class SensorOffset:
    """An indoor sensor's room aim against the house target (°C)."""

    entity_id: str
    offset_c: float

    def as_dict(self) -> dict[str, Any]:
        return {"entity_id": self.entity_id, "offset_c": self.offset_c}


@dataclass(frozen=True, slots=True)
class HeatConfig:
    target_c: float = DEFAULT_TARGET_C
    mode: str = MODE_HOME
    away_until: str | None = None
    away_delta_c: float = DEFAULT_AWAY_DELTA_C
    night: Night = field(default_factory=Night)
    indoor_sensors: tuple[str, ...] = ()
    outdoor_sensor: str | None = None
    control_path: str = PATH_NONE
    control_entity: str | None = None
    control_entity_b: str | None = None
    hot_water_entity: str | None = None
    #: The pump's hot-water mode (binary sensor) and its tank temperature (sensor), each optional, the mode first.
    hot_water_sensors: tuple[str, ...] = ()
    zones: tuple[Zone, ...] = ()
    indoor_offsets: tuple[SensorOffset, ...] = ()
    control_enabled: bool = False
    water_heater: WaterHeater | None = None
    pool: PoolConfig | None = None
    spa: SpaConfig | None = None
    sauna: SaunaConfig | None = None
    heat_notifications: HeatNotifications = field(default_factory=HeatNotifications)

    @property
    def mode_sensor(self) -> str | None:
        """The hot-water mode sensor (a binary sensor), `None` without one."""
        return next((item for item in self.hot_water_sensors if item.startswith("binary_sensor.")), None)

    @property
    def tank_sensor(self) -> str | None:
        """The tank's temperature sensor, `None` without one."""
        return next((item for item in self.hot_water_sensors if item.startswith("sensor.")), None)

    @property
    def hot_water_sensor(self) -> str | None:
        """The one hot-water sensor a reader of a single one shows: the mode, else the tank."""
        return self.mode_sensor or self.tank_sensor

    def offset_of(self, entity_id: str) -> float:
        """An indoor sensor's offset (0 when it has none)."""
        return next((item.offset_c for item in self.indoor_offsets if item.entity_id == entity_id), 0.0)

    def as_dict(self) -> dict[str, Any]:
        return {
            F_TARGET: self.target_c,
            F_MODE: self.mode,
            F_AWAY_UNTIL: self.away_until,
            F_AWAY_DELTA: self.away_delta_c,
            F_NIGHT: self.night.as_dict(),
            F_INDOOR: list(self.indoor_sensors),
            F_OUTDOOR: self.outdoor_sensor,
            F_PATH: self.control_path,
            F_CONTROL: self.control_entity,
            F_CONTROL_B: self.control_entity_b,
            F_HOT_WATER: self.hot_water_entity,
            F_HOT_WATER_SENSOR: self.hot_water_sensor,
            F_HOT_WATER_SENSORS: list(self.hot_water_sensors),
            F_ZONES: [zone.as_dict() for zone in self.zones],
            F_INDOOR_OFFSETS: [item.as_dict() for item in self.indoor_offsets],
            F_CONTROL_ENABLED: self.control_enabled,
            F_WATER_HEATER: None if self.water_heater is None else self.water_heater.as_dict(),
            F_POOL: None if self.pool is None else self.pool.as_dict(),
            F_SPA: None if self.spa is None else self.spa.as_dict(),
            F_SAUNA: None if self.sauna is None else self.sauna.as_dict(),
            F_HEAT_NOTIFICATIONS: self.heat_notifications.as_dict(),
        }

    def away_end(self) -> datetime | None:
        """The return time while away (`None` at home or without a readable one)."""
        if self.mode != MODE_AWAY or self.away_until is None:
            return None
        return parse_instant(self.away_until)


def clock_minutes(text: str) -> int:
    match = _CLOCK.match(text)
    if match is None:
        raise ValueError(text)
    return int(match.group(1)) * 60 + int(match.group(2))


def parse_instant(text: Any) -> datetime | None:
    """An ISO instant with its offset, else `None`."""
    if not isinstance(text, str):
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else None


def _on_step(value: float) -> bool:
    return abs(value / STEP_C - round(value / STEP_C)) < 1e-9


def _step_in(value: Any, low: float, high: float) -> float | None:
    number = finite_number(value)
    if number is None or not low <= number <= high or not _on_step(number):
        return None
    return number


def _entity(value: Any, domains: tuple[str, ...]) -> str | None:
    if isinstance(value, str) and "." in value and value.split(".", 1)[0] in domains:
        return value
    return None


def _by_kind(entity_ids: list[str]) -> tuple[str, ...]:
    """The hot-water sensors in their order: the mode (binary sensor) first, then the tank."""
    return tuple(sorted(entity_ids, key=lambda item: HOT_WATER_SENSOR_DOMAINS.index(item.split(".", 1)[0])))


def _hot_water_sensors(raw: Any) -> tuple[str, ...]:
    """The stored hot-water sensors: a list, or an older entry's single id; the first of each kind is kept."""
    items = [raw] if isinstance(raw, str) else raw if isinstance(raw, list) else []
    kept: dict[str, str] = {}
    for item in items:
        entity_id = _entity(item, HOT_WATER_SENSOR_DOMAINS)
        if entity_id is not None:
            kept.setdefault(entity_id.split(".", 1)[0], entity_id)
    return _by_kind(list(kept.values()))


def _judge_hot_water_sensors(errors: list[FieldError], name: str, raw: Any, check: EntityCheck) -> tuple[str, ...] | None:
    """A write's hot-water sensors (`None` or `[]` clears them; one id is a list of it), or `None` with the errors
    added: at most one binary sensor and one temperature sensor, each a known entity of its kind."""
    if raw is None:
        return ()
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        errors.append(FieldError(name, ERR_INVALID))
        return None
    if len(raw) > MAX_HOT_WATER_SENSORS:
        errors.append(FieldError(name, ERR_TOO_MANY))
        return None
    if len(set(map(str, raw))) != len(raw):
        errors.append(FieldError(name, ERR_DUPLICATE))
        return None
    before = len(errors)
    for item in raw:
        _check_entity(errors, name, item, "hot_water_sensor", HOT_WATER_SENSOR_DOMAINS, check)
    if len(errors) != before:
        return None
    domains = [item.split(".", 1)[0] for item in raw]
    if len(set(domains)) != len(domains):
        errors.append(FieldError(name, ERR_SAME_KIND))
        return None
    return _by_kind(raw)


def _night(raw: Any) -> Night:
    if not isinstance(raw, Mapping):
        return Night()
    delta = _step_in(raw.get("delta_c"), NIGHT_MIN_C, NIGHT_MAX_C)
    start, end = raw.get("start"), raw.get("end")
    return Night(
        on=raw.get("on") is True,
        delta_c=DEFAULT_NIGHT_C if delta is None else delta,
        start=start if isinstance(start, str) and _CLOCK.match(start) else DEFAULT_NIGHT_START,
        end=end if isinstance(end, str) and _CLOCK.match(end) else DEFAULT_NIGHT_END,
    )


def _zones(raw: Any) -> tuple[Zone, ...]:
    if not isinstance(raw, list):
        return ()
    zones: list[Zone] = []
    for item in raw[:MAX_ZONES]:
        if not isinstance(item, Mapping):
            continue
        entity_id = _entity(item.get("entity_id"), ("climate",))
        if entity_id is None or any(zone.entity_id == entity_id for zone in zones):
            continue
        offset = _step_in(item.get("offset_c"), OFFSET_MIN_C, OFFSET_MAX_C)
        zones.append(Zone(entity_id, 0.0 if offset is None else offset, item.get("control") is True))
    return tuple(zones)


def _water_heater(raw: Any) -> WaterHeater | None:
    if not isinstance(raw, Mapping):
        return None
    entity_id = _entity(raw.get("entity_id"), WATER_HEATER_DOMAINS)
    if entity_id is None:
        return None
    return WaterHeater(entity_id, raw.get("control") is True, _entity(raw.get("tank_sensor"), TANK_SENSOR_DOMAINS))


def _offsets(raw: Any, sensors: tuple[str, ...]) -> tuple[SensorOffset, ...]:
    """The stored offsets of the chosen sensors, a zero, broken or duplicate one left out."""
    if not isinstance(raw, list):
        return ()
    out: dict[str, SensorOffset] = {}
    for item in raw:
        if not isinstance(item, Mapping):
            continue
        entity_id = item.get("entity_id")
        offset = _step_in(item.get("offset_c"), OFFSET_MIN_C, OFFSET_MAX_C)
        if entity_id in sensors and entity_id not in out and offset is not None and offset != 0:
            out[entity_id] = SensorOffset(entity_id, offset)
    return tuple(out[entity_id] for entity_id in sensors if entity_id in out)


def read_config(raw: Any) -> HeatConfig:
    """The stored settings, every missing or broken key read as its default (see the module)."""
    if not isinstance(raw, Mapping):
        return HeatConfig()
    target = _step_in(raw.get(F_TARGET), TARGET_MIN_C, TARGET_MAX_C)
    mode = raw.get(F_MODE) if raw.get(F_MODE) in MODES else MODE_HOME
    away_until = raw.get(F_AWAY_UNTIL) if parse_instant(raw.get(F_AWAY_UNTIL)) is not None else None
    if mode == MODE_AWAY and away_until is None:
        mode = MODE_HOME
    sensors = raw.get(F_INDOOR)
    indoor = tuple(dict.fromkeys(s for s in sensors if _entity(s, ("sensor",)))) if isinstance(sensors, list) else ()
    path = raw.get(F_PATH) if raw.get(F_PATH) in PATHS else PATH_NONE
    domains = PATH_DOMAINS.get(path, ())
    control = _entity(raw.get(F_CONTROL), domains) if path != PATH_NONE else None
    control_b = _entity(raw.get(F_CONTROL_B), PATH_DOMAINS_B[path]) if path in PATH_DOMAINS_B else None
    away_delta = _step_in(raw.get(F_AWAY_DELTA), AWAY_DELTA_MIN_C, AWAY_DELTA_MAX_C)
    return HeatConfig(
        target_c=DEFAULT_TARGET_C if target is None else target,
        away_delta_c=DEFAULT_AWAY_DELTA_C if away_delta is None else away_delta,
        mode=mode,
        away_until=away_until if mode == MODE_AWAY else None,
        night=_night(raw.get(F_NIGHT)),
        indoor_sensors=indoor[:MAX_SENSORS],
        indoor_offsets=_offsets(raw.get(F_INDOOR_OFFSETS), indoor[:MAX_SENSORS]),
        control_enabled=raw.get(F_CONTROL_ENABLED) is True,
        outdoor_sensor=_entity(raw.get(F_OUTDOOR), ("sensor", "weather")),
        control_path=path,
        control_entity=control,
        control_entity_b=control_b,
        hot_water_entity=_entity(raw.get(F_HOT_WATER), HOT_WATER_DOMAINS),
        hot_water_sensors=_hot_water_sensors(raw.get(F_HOT_WATER_SENSORS, raw.get(F_HOT_WATER_SENSOR))),
        zones=_zones(raw.get(F_ZONES)),
        water_heater=_water_heater(raw.get(F_WATER_HEATER)),
        pool=read_pool(raw.get(F_POOL)),
        spa=read_spa(raw.get(F_SPA)),
        sauna=read_sauna(raw.get(F_SAUNA)),
        heat_notifications=read_heat_notifications(raw.get(F_HEAT_NOTIFICATIONS)),
    )


def away_target(target_c: float, delta_c: float = DEFAULT_AWAY_DELTA_C) -> float:
    """The temperature held while away: `delta_c` below the target, never below the floor."""
    return max(AWAY_FLOOR_C, target_c - delta_c)


# ------------------------------------------------------------------------------------------------ the write


@dataclass(frozen=True, slots=True)
class FieldError:
    field: str
    code: str

    def as_dict(self) -> dict[str, str]:
        return {"field": self.field, "code": self.code}


#: What an entity id is, for the judge: `None` when Home Assistant knows no such entity, else whether it fits the
#: role named (`indoor`, `outdoor`, `zone`, a control path's own name for its first entity and `<path>_b` for its
#: second, `hot_water`, `hot_water_sensor`, `water_heater`, `tank`; the pool's `pool_heat_pump`, `pool_switch`, `pool_number`,
#: `pool_circulation`, `pool_water`; `spa`; `sauna`, `sauna_lock`).
EntityCheck = Callable[[str, str], bool | None]


def _check_entity(errors: list[FieldError], name: str, value: Any, role: str, domains: tuple[str, ...], check: EntityCheck) -> None:
    if _entity(value, domains) is None:
        errors.append(FieldError(name, ERR_WRONG_KIND if isinstance(value, str) else ERR_INVALID))
        return
    fits = check(value, role)
    if fits is None:
        errors.append(FieldError(name, ERR_UNKNOWN_ENTITY))
    elif not fits:
        errors.append(FieldError(name, ERR_WRONG_KIND))


def apply_changes(
    current: HeatConfig,
    changes: Mapping[str, Any],
    *,
    now: datetime,
    check: EntityCheck,
    setpoint_of: Callable[[str], float | None] = lambda _entity_id: None,
) -> tuple[HeatConfig, list[FieldError]]:
    """`current` with `changes` applied, and every field error (nothing applies unless there is none).

    A field set to `null` returns to its default (`away_until`, the sensors and entities: none). Entities are judged
    by `check` (the shell asks Home Assistant). Going away needs `away_until` in the future, within `AWAY_MAX_DAYS`;
    going home clears it. Changing the control path clears the entities of the old one unless they are named too.
    `setpoint_of` reads an entity's setpoint now: a new spa's idle temperature starts at it."""
    errors: list[FieldError] = []
    updated = current
    for name in changes:
        if name not in FIELDS:
            errors.append(FieldError(name, ERR_UNKNOWN_FIELD))
    if errors:
        return current, errors

    if F_TARGET in changes:
        value = changes[F_TARGET]
        number = finite_number(value)
        if number is None:
            errors.append(FieldError(F_TARGET, ERR_INVALID))
        elif not TARGET_MIN_C <= number <= TARGET_MAX_C:
            errors.append(FieldError(F_TARGET, ERR_RANGE))
        elif not _on_step(number):
            errors.append(FieldError(F_TARGET, ERR_STEP))
        else:
            updated = replace(updated, target_c=number)

    if F_MODE in changes or F_AWAY_UNTIL in changes:
        mode = changes.get(F_MODE, current.mode)
        until_raw = changes.get(F_AWAY_UNTIL, current.away_until if mode == MODE_AWAY else None)
        if mode not in MODES:
            errors.append(FieldError(F_MODE, ERR_INVALID))
        elif mode == MODE_HOME:
            updated = replace(updated, mode=MODE_HOME, away_until=None)
        elif until_raw is None:
            errors.append(FieldError(F_AWAY_UNTIL, ERR_AWAY_MISSING))
        else:
            until = parse_instant(until_raw)
            if until is None:
                errors.append(FieldError(F_AWAY_UNTIL, ERR_INVALID))
            elif until <= now:
                errors.append(FieldError(F_AWAY_UNTIL, ERR_AWAY_PAST))
            elif until - now > timedelta(days=AWAY_MAX_DAYS):
                errors.append(FieldError(F_AWAY_UNTIL, ERR_AWAY_FAR))
            else:
                updated = replace(updated, mode=MODE_AWAY, away_until=until.isoformat())

    if F_AWAY_DELTA in changes:
        value = changes[F_AWAY_DELTA]
        number = finite_number(value)
        if value is None:
            updated = replace(updated, away_delta_c=DEFAULT_AWAY_DELTA_C)
        elif number is None:
            errors.append(FieldError(F_AWAY_DELTA, ERR_INVALID))
        elif not AWAY_DELTA_MIN_C <= number <= AWAY_DELTA_MAX_C:
            errors.append(FieldError(F_AWAY_DELTA, ERR_RANGE))
        elif not _on_step(number):
            errors.append(FieldError(F_AWAY_DELTA, ERR_STEP))
        else:
            updated = replace(updated, away_delta_c=number)

    if F_NIGHT in changes:
        raw = changes[F_NIGHT]
        if raw is None:
            updated = replace(updated, night=Night())
        elif not isinstance(raw, Mapping) or set(raw) - {"on", "delta_c", "start", "end"}:
            errors.append(FieldError(F_NIGHT, ERR_INVALID))
        else:
            night = current.night
            before = len(errors)
            if "on" in raw and not isinstance(raw["on"], bool):
                errors.append(FieldError(F_NIGHT, ERR_INVALID))
            if "delta_c" in raw and _step_in(raw["delta_c"], NIGHT_MIN_C, NIGHT_MAX_C) is None:
                errors.append(FieldError(F_NIGHT, ERR_RANGE))
            for key in ("start", "end"):
                if key in raw and not (isinstance(raw[key], str) and _CLOCK.match(raw[key])):
                    errors.append(FieldError(F_NIGHT, ERR_INVALID))
            if len(errors) == before:
                night = Night(
                    on=raw.get("on", night.on),
                    delta_c=float(raw.get("delta_c", night.delta_c)),
                    start=raw.get("start", night.start),
                    end=raw.get("end", night.end),
                )
                if night.start == night.end:
                    errors.append(FieldError(F_NIGHT, ERR_INVALID))
                else:
                    updated = replace(updated, night=night)

    if F_INDOOR in changes:
        raw = changes[F_INDOOR]
        if raw is None:
            updated = replace(updated, indoor_sensors=())
        elif not isinstance(raw, list):
            errors.append(FieldError(F_INDOOR, ERR_INVALID))
        elif len(raw) > MAX_SENSORS:
            errors.append(FieldError(F_INDOOR, ERR_TOO_MANY))
        elif len(set(map(str, raw))) != len(raw):
            errors.append(FieldError(F_INDOOR, ERR_DUPLICATE))
        else:
            before = len(errors)
            for item in raw:
                _check_entity(errors, F_INDOOR, item, "indoor", ("sensor",), check)
            if len(errors) == before:
                updated = replace(updated, indoor_sensors=tuple(raw))

    if F_OUTDOOR in changes:
        raw = changes[F_OUTDOOR]
        if raw is None:
            updated = replace(updated, outdoor_sensor=None)
        else:
            before = len(errors)
            _check_entity(errors, F_OUTDOOR, raw, "outdoor", ("sensor", "weather"), check)
            if len(errors) == before:
                updated = replace(updated, outdoor_sensor=raw)

    if F_PATH in changes or F_CONTROL in changes or F_CONTROL_B in changes:
        path = changes.get(F_PATH, current.control_path)
        if path not in PATHS:
            errors.append(FieldError(F_PATH, ERR_INVALID))
        else:
            moved = path != current.control_path
            first = changes.get(F_CONTROL, None if moved else current.control_entity)
            second = changes.get(F_CONTROL_B, None if moved else current.control_entity_b)
            if path == PATH_NONE:
                updated = replace(updated, control_path=PATH_NONE, control_entity=None, control_entity_b=None)
            else:
                before = len(errors)
                domains = PATH_DOMAINS[path]
                if first is not None:
                    _check_entity(errors, F_CONTROL, first, path, domains, check)
                if path in PATH_DOMAINS_B and second is not None:
                    _check_entity(errors, F_CONTROL_B, second, f"{path}_b", PATH_DOMAINS_B[path], check)
                    if second == first:
                        errors.append(FieldError(F_CONTROL_B, ERR_DUPLICATE))
                elif path not in PATH_DOMAINS_B:
                    second = None
                if len(errors) == before:
                    updated = replace(updated, control_path=path, control_entity=first, control_entity_b=second)

    if F_HOT_WATER in changes:
        raw = changes[F_HOT_WATER]
        if raw is None:
            updated = replace(updated, hot_water_entity=None)
        else:
            before = len(errors)
            _check_entity(errors, F_HOT_WATER, raw, "hot_water", HOT_WATER_DOMAINS, check)
            if len(errors) == before:
                updated = replace(updated, hot_water_entity=raw)

    # The list, or (a writer of a single sensor) one id or `null` in its place: both, or that one alone.
    for name in (F_HOT_WATER_SENSORS, F_HOT_WATER_SENSOR):
        if name in changes:
            raw = changes[name]
            if name == F_HOT_WATER_SENSOR and raw is not None and not isinstance(raw, str):
                errors.append(FieldError(name, ERR_INVALID))
                break
            sensors = _judge_hot_water_sensors(errors, name, raw, check)
            if sensors is not None:
                updated = replace(updated, hot_water_sensors=sensors)
            break

    if F_ZONES in changes:
        raw = changes[F_ZONES]
        if raw is None:
            updated = replace(updated, zones=())
        elif not isinstance(raw, list):
            errors.append(FieldError(F_ZONES, ERR_INVALID))
        elif len(raw) > MAX_ZONES:
            errors.append(FieldError(F_ZONES, ERR_TOO_MANY))
        else:
            zones: list[Zone] = []
            before = len(errors)
            stored = {zone.entity_id: zone.control for zone in current.zones}
            for item in raw:
                if not isinstance(item, Mapping) or set(item) - {"entity_id", "offset_c", "control"} or "entity_id" not in item:
                    errors.append(FieldError(F_ZONES, ERR_INVALID))
                    continue
                entity_id = item["entity_id"]
                _check_entity(errors, F_ZONES, entity_id, "zone", ("climate",), check)
                offset = item.get("offset_c", 0.0)
                number = finite_number(offset)
                # A zone named without `control` keeps its opt-in (an offsets-only write, the app's).
                control = item.get("control", stored.get(entity_id, False) if isinstance(entity_id, str) else False)
                if not isinstance(control, bool):
                    errors.append(FieldError(F_ZONES, ERR_INVALID))
                elif number is None:
                    errors.append(FieldError(F_ZONES, ERR_INVALID))
                elif not OFFSET_MIN_C <= number <= OFFSET_MAX_C:
                    errors.append(FieldError(F_ZONES, ERR_RANGE))
                elif not _on_step(number):
                    errors.append(FieldError(F_ZONES, ERR_STEP))
                elif any(zone.entity_id == entity_id for zone in zones):
                    errors.append(FieldError(F_ZONES, ERR_DUPLICATE))
                else:
                    zones.append(Zone(str(entity_id), number, control))
            if len(errors) == before:
                updated = replace(updated, zones=tuple(zones))

    if F_INDOOR_OFFSETS in changes:
        raw = changes[F_INDOOR_OFFSETS]
        if raw is None:
            updated = replace(updated, indoor_offsets=())
        elif not isinstance(raw, list):
            errors.append(FieldError(F_INDOOR_OFFSETS, ERR_INVALID))
        else:
            offsets: list[SensorOffset] = []
            before = len(errors)
            for item in raw:
                if not isinstance(item, Mapping) or set(item) != {"entity_id", "offset_c"}:
                    errors.append(FieldError(F_INDOOR_OFFSETS, ERR_INVALID))
                    continue
                number = finite_number(item["offset_c"])
                if item["entity_id"] not in updated.indoor_sensors:
                    errors.append(FieldError(F_INDOOR_OFFSETS, ERR_INVALID))
                elif any(offset.entity_id == item["entity_id"] for offset in offsets):
                    errors.append(FieldError(F_INDOOR_OFFSETS, ERR_DUPLICATE))
                elif number is None:
                    errors.append(FieldError(F_INDOOR_OFFSETS, ERR_INVALID))
                elif not OFFSET_MIN_C <= number <= OFFSET_MAX_C:
                    errors.append(FieldError(F_INDOOR_OFFSETS, ERR_RANGE))
                elif not _on_step(number):
                    errors.append(FieldError(F_INDOOR_OFFSETS, ERR_STEP))
                elif number != 0:
                    offsets.append(SensorOffset(str(item["entity_id"]), number))
            if len(errors) == before:
                updated = replace(updated, indoor_offsets=tuple(offsets))

    if F_WATER_HEATER in changes:
        raw = changes[F_WATER_HEATER]
        if raw is None:
            updated = replace(updated, water_heater=None)
        elif not isinstance(raw, Mapping) or set(raw) - {"entity_id", "control", "tank_sensor"}:
            errors.append(FieldError(F_WATER_HEATER, ERR_INVALID))
        else:
            # Each key named changes; one left out keeps its stored value (a new switch starts watched only).
            old = current.water_heater
            entity_id = raw.get("entity_id", None if old is None else old.entity_id)
            moved = old is None or entity_id != old.entity_id
            control = raw.get("control", False if moved or old is None else old.control)
            tank = raw.get("tank_sensor", None if old is None else old.tank_sensor)
            before = len(errors)
            if entity_id is None:
                errors.append(FieldError(F_WATER_HEATER, ERR_INVALID))
            else:
                _check_entity(errors, F_WATER_HEATER, entity_id, "water_heater", WATER_HEATER_DOMAINS, check)
            if not isinstance(control, bool):
                errors.append(FieldError(F_WATER_HEATER, ERR_INVALID))
            if tank is not None:
                _check_entity(errors, F_WATER_HEATER, tank, "tank", TANK_SENSOR_DOMAINS, check)
            if len(errors) == before:
                updated = replace(updated, water_heater=WaterHeater(str(entity_id), control, tank))

    if F_CONTROL_ENABLED in changes:
        if not isinstance(changes[F_CONTROL_ENABLED], bool):
            errors.append(FieldError(F_CONTROL_ENABLED, ERR_INVALID))
        else:
            updated = replace(updated, control_enabled=changes[F_CONTROL_ENABLED])

    if F_POOL in changes:
        pool, found = apply_pool(current.pool, changes[F_POOL], check)
        errors.extend(FieldError(name, code) for name, code in found)
        if not found:
            updated = replace(updated, pool=pool)

    if F_SPA in changes:
        spa, found = apply_spa(current.spa, changes[F_SPA], check, now=now, setpoint_of=setpoint_of)
        errors.extend(FieldError(name, code) for name, code in found)
        if not found:
            updated = replace(updated, spa=spa)

    if F_SAUNA in changes:
        sauna, found = apply_sauna(current.sauna, changes[F_SAUNA], check, now=now)
        errors.extend(FieldError(name, code) for name, code in found)
        if not found:
            updated = replace(updated, sauna=sauna)

    if F_HEAT_NOTIFICATIONS in changes:
        phones, code = judge_heat_notifications(current.heat_notifications, changes[F_HEAT_NOTIFICATIONS])
        if code is not None:
            errors.append(FieldError(F_HEAT_NOTIFICATIONS, code))
        else:
            updated = replace(updated, heat_notifications=phones)

    heater = updated.water_heater
    if heater is not None:
        # The water heater's switch is never the heat pump's relay, its second contact or its hot-water boost: the
        # water heater's rules hold its switch on for hours, which on the relay would hold the heat pump lowered.
        clash = next(
            (
                name
                for name, entity in ((F_CONTROL, updated.control_entity), (F_CONTROL_B, updated.control_entity_b), (F_HOT_WATER, updated.hot_water_entity))
                if entity == heater.entity_id
            ),
            None,
        )
        if clash is not None and F_WATER_HEATER in changes:
            errors.append(FieldError(F_WATER_HEATER, ERR_DUPLICATE))
        elif clash is not None and (clash in changes or F_PATH in changes):
            errors.append(FieldError(clash, ERR_DUPLICATE))

    if errors:
        return current, _unique(errors)
    # A sensor no longer chosen takes its offset with it; the offsets follow the sensors' order.
    kept = {item.entity_id: item for item in updated.indoor_offsets if item.entity_id in updated.indoor_sensors}
    return replace(updated, indoor_offsets=tuple(kept[s] for s in updated.indoor_sensors if s in kept)), []


def _unique(errors: list[FieldError]) -> list[FieldError]:
    return list(dict.fromkeys(errors))


def comparable(name: str, value: Any) -> Any:
    """A field's value as the compare-and-set compares it (numbers as floats, lists as tuples)."""
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, list):
        return tuple(comparable(name, item) for item in value)
    if isinstance(value, Mapping):
        return tuple(sorted((key, comparable(key, item)) for key, item in value.items()))
    return value
