"""An Emaldo box under Local control for Emaldo, as Home Assistant's MQTT sees it: the topics its entities do not
show (its published override table, its replies, its role), mirrored for the recipe's roles, and the `mqtt.publish`
that writes its table (`emaldo_table.py` says what is written and how it reads back; `commands.EMALDO_LOCAL_CONTROL`).

**Topics, never guessed.** The box's base topic comes from its own retained discovery configs under Home Assistant's
MQTT discovery prefix, for the device id in the Optimizer's unique id (`<prefix>:<device id>:optimizer`): the Work mode
select's `cmd_t` without `/cmd/set_mode` and the Optimizer's `stat_t` without `/policy/mode`. Both must be read and
agree; until then no base is known, every mirrored role reads nothing and nothing can be written.

**Read-back.** `override` reads the published table (`<base>/policy/override`, `emaldo_table.decode`) only while it is
fresh (`STALE_S`). Once SpotNav published to the box, a table counts only when the box answered that publish with
`ok` (`<base>/resp/set_override`, received after it) and the table itself was received after that answer (so a table
published before the box took the command is never read as its result); a one-shot table must carry the `until` sent,
and SpotNav's one-shot value of another kind reads `other`. No answer, or `ok: false`: no reading (the write is not
taken). Every publish carries an `id` (ignored by 0.5.5 to 0.6.0); a reply that echoes another `id` is not taken, and
once the box has echoed one of SpotNav's, a reply without SpotNav's last `id` is not taken either. A hand-back clear (a
box whose `override_default` covers the house) is taken only while that default still reads 101.

**Guards.** `box_role`: `driver` only while `<base>/role` (retained) reads `driver`, `<base>/status` `online`, and no
`bridge` was seen on the role topic since this mirror started (a bridge on the same prefix publishes a table of its
own); `bridge`, `offline` or no reading otherwise. `box_version`: the device's `sw_version` at least
`emaldo_table.MIN_VERSION` (`ok`, else `too_old`). `box_writes`: the Optimizer's attribute `writes_enabled` (`on`,
`off`). `box_baseline`: the box as found covers the house by itself (`emaldo_table.baseline`: its daily table of
96 x 101, or an empty table with `<base>/policy/override_default` 101; `ok`, else `none`). `box_clock`: the box's quarter and byte in the Optimizer's `reason` against Home Assistant's clock and the
published table (`ok`, `mismatch`).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Final

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import emaldo_table as table
from .commands import Native

_LOGGER = logging.getLogger(__name__)

_DATA: Final = "spotnav_emaldo_mqtt"
#: A published table older than this (s) is no reading: the box republishes it on every telemetry change.
STALE_S: Final = 120.0
_SELECT_SUFFIX: Final = "/cmd/set_mode"
_MODE_SUFFIX: Final = "/policy/mode"


@dataclass
class Box:
    """One box's mirrored topics and SpotNav's last publish to it."""

    device_id: str
    select_base: str | None = None
    mode_base: str | None = None
    base: str | None = None
    role: str | None = None
    status: str | None = None
    bridge_seen: bool = False
    table: dict[str, Any] | None = None
    table_at: float | None = None
    resp_ok: bool | None = None
    resp_at: float | None = None
    #: The `id` the last reply taken echoed (`None`: it echoed none), and whether the box ever echoed one of SpotNav's.
    resp_id: str | None = None
    echoes_id: bool = False
    #: The box's `override_default` (`emaldo_table.default_code`) and when it was read; `None`: never published.
    default: int | None = None
    default_at: float | None = None
    sent_at: float | None = None
    sent_value: str | None = None
    sent_until: int | None = None
    sent_id: str | None = None
    sent_count: int = 0
    discovery_unsubs: list[Any] = field(default_factory=list)
    base_unsubs: list[Any] = field(default_factory=list)


class Mirror:
    """Every Emaldo box SpotNav reads on this Home Assistant, by the Optimizer sensor's entity id."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.boxes: dict[str, Box] = {}
        self._starting: set[str] = set()

    # --- reads -----------------------------------------------------------------------------------------------------

    def read(self, entity_id: str, key: str) -> str | None:
        """A mirrored role's reading (`emaldo_table.mirrored`); `None` until the box's topics are known."""
        box = self.boxes.get(entity_id)
        if box is None:
            self._start(entity_id)
            return None
        now = time.time()
        if key == "box_version":
            return table.OK if table.version_ok(self._sw_version(entity_id)) else "too_old"
        if key == "box_writes":
            state = self.hass.states.get(entity_id)
            if state is None:
                return None
            return table.ON if state.attributes.get("writes_enabled") is True else "off"
        if box.base is None:
            return None
        if key == "box_role":
            if box.bridge_seen or box.role == "bridge":
                return "bridge"
            if box.status != "online":
                return "offline"
            return table.DRIVER if box.role == table.DRIVER else None
        fresh = box.table if box.table_at is not None and now - box.table_at <= STALE_S else None
        if key == "box_baseline":
            if fresh is None:
                return None
            return table.OK if table.baseline(fresh, self._default(box, now), now) else "none"
        if key == "box_clock":
            state = self.hass.states.get(entity_id)
            if state is None or fresh is None:
                return None
            reason = state.attributes.get("reason")
            agrees = table.clock_agrees(reason, fresh, now, dt_util.get_default_time_zone())
            return table.OK if agrees else "mismatch"
        if key == "override":
            return self._override(box, fresh, now)
        return None

    @staticmethod
    def _default(box: Box, now: float) -> int | None:
        """The box's `override_default` while fresh (`STALE_S`); `None`: not published (today's firmware) or stale."""
        if box.default_at is None or now - box.default_at > STALE_S:
            return None
        return box.default

    def _override(self, box: Box, fresh: dict[str, Any] | None, now: float) -> str | None:
        if fresh is None:
            return None
        if box.sent_at is not None:
            # A publish of SpotNav's counts only once the box answered it `ok`, and the table after that answer.
            if box.resp_ok is not True or box.resp_at is None or box.resp_at < box.sent_at:
                return None
            if box.echoes_id and box.resp_id != box.sent_id:
                # A box that echoes the request's `id`: only the answer to SpotNav's own last command counts.
                return None
            if box.table_at is None or box.table_at < box.resp_at:
                return None
        value = table.decode(fresh, now)
        if (
            box.sent_value == table.CLEAR and value == table.CLEAR and fresh.get("slots") == []
            and self._default(box, now) != table.COVER
        ):
            # SpotNav's hand-back clear on a box whose own default covers the house: taken only while that default
            # still reads 101 (otherwise the empty table idles, which is not the box as found).
            return None
        if box.sent_at is not None and value in table.RUN_BYTES:
            if value != box.sent_value or fresh.get("until") != box.sent_until:
                return table.OTHER
        return value

    def _sw_version(self, entity_id: str) -> Any:
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None or entry.device_id is None:
            return None
        device = dr.async_get(self.hass).async_get(entry.device_id)
        return getattr(device, "sw_version", None)

    # --- the write ---------------------------------------------------------------------------------------------------

    def publish_data(self, entity_id: str | None, value: Native) -> dict[str, Any]:
        """The `mqtt.publish` call's data that writes `value` to the box (qos 1, never retained: a retained command
        would run again on every reconnect of the driver). Raises `ValueError` while the box's topic is not known."""
        box = None if entity_id is None else self.boxes.get(entity_id)
        if box is None or box.base is None:
            raise ValueError("the box's command topic is not known (its discovery configs disagree or are not read)")
        if not isinstance(value, str):
            raise ValueError(f"no table for {value!r}")
        now = time.time()
        box.sent_count += 1
        request_id = f"spotnav-{int(now)}-{box.sent_count}"
        body = table.payload(value, now, dt_util.get_default_time_zone(), request_id)
        box.sent_at, box.sent_value, box.sent_id = now, value, request_id
        box.sent_until = body.get("until")
        return {"topic": f"{box.base}/cmd/set_override", "payload": json.dumps(body), "qos": 1, "retain": False}

    # --- subscriptions -----------------------------------------------------------------------------------------------

    def _start(self, entity_id: str) -> None:
        if entity_id in self._starting:
            return
        self._starting.add(entity_id)
        self.hass.async_create_background_task(self._async_start(entity_id), f"spotnav emaldo mqtt {entity_id}")

    async def _async_start(self, entity_id: str) -> None:
        try:
            await self._async_subscribe_discovery(entity_id)
        except Exception as err:  # noqa: BLE001 - no topics: the box reads nothing and nothing is written
            _LOGGER.warning("SpotNav: the Emaldo box behind %s could not be followed over MQTT: %s", entity_id, err)
            self._starting.discard(entity_id)

    async def _async_subscribe_discovery(self, entity_id: str) -> None:
        from homeassistant.components import mqtt  # noqa: PLC0415 - only where an Emaldo box is read

        entry = er.async_get(self.hass).async_get(entity_id)
        parts = str(entry.unique_id if entry is not None else "").split(":")
        if len(parts) != 3 or not parts[1] or any(char in parts[1] for char in "#+/"):
            self._starting.discard(entity_id)
            return
        if not await mqtt.async_wait_for_mqtt_client(self.hass):
            self._starting.discard(entity_id)
            return
        box = Box(device_id=parts[1])
        self.boxes[entity_id] = box
        prefix = _discovery_prefix(self.hass)

        @callback
        def on_select(message: Any) -> None:
            box.select_base = _base_of(message.payload, "cmd_t", _SELECT_SUFFIX)
            self._agree(box)

        @callback
        def on_mode(message: Any) -> None:
            box.mode_base = _base_of(message.payload, "stat_t", _MODE_SUFFIX)
            self._agree(box)

        box.discovery_unsubs = [
            await mqtt.async_subscribe(self.hass, f"{prefix}/select/{box.device_id}/work_mode/config", on_select, 1),
            await mqtt.async_subscribe(self.hass, f"{prefix}/sensor/{box.device_id}/optimizer/config", on_mode, 1),
        ]

    @callback
    def _agree(self, box: Box) -> None:
        base = box.select_base if box.select_base is not None and box.select_base == box.mode_base else None
        if base == box.base:
            return
        for unsub in box.base_unsubs:
            unsub()
        box.base_unsubs = []
        box.base, box.role, box.status, box.table, box.table_at = base, None, None, None, None
        box.resp_ok = box.resp_at = box.resp_id = None
        box.default = box.default_at = None
        if base is not None:
            self.hass.async_create_background_task(self._async_subscribe_base(box, base), "spotnav emaldo base")

    async def _async_subscribe_base(self, box: Box, base: str) -> None:
        from homeassistant.components import mqtt  # noqa: PLC0415 - only where an Emaldo box is read

        @callback
        def on_role(message: Any) -> None:
            role = _text(message.payload)
            box.role = role
            if role == "bridge":
                box.bridge_seen = True

        @callback
        def on_status(message: Any) -> None:
            box.status = _text(message.payload)

        @callback
        def on_table(message: Any) -> None:
            parsed = _json(message.payload)
            box.table = parsed if isinstance(parsed, dict) else None
            box.table_at = time.time()

        @callback
        def on_resp(message: Any) -> None:
            parsed = _json(message.payload)
            echoed = parsed.get("id") if isinstance(parsed, dict) else None
            if echoed is not None and echoed != box.sent_id:
                # Another command's answer (or an older one of SpotNav's): never taken for the last one.
                return
            if echoed is not None:
                box.echoes_id = True
            box.resp_ok = isinstance(parsed, dict) and parsed.get("ok") is True
            box.resp_at = time.time()
            box.resp_id = echoed if isinstance(echoed, str) else None

        @callback
        def on_default(message: Any) -> None:
            box.default = table.default_code(_json(message.payload))
            if box.default is None:
                box.default = table.default_code(_text(message.payload))
            box.default_at = time.time()

        unsubs = []
        for topic, handler in (
            ("role", on_role), ("status", on_status), ("policy/override", on_table), ("resp/set_override", on_resp),
            ("policy/override_default", on_default),
        ):
            unsubs.append(await mqtt.async_subscribe(self.hass, f"{base}/{topic}", handler, 1))
        if box.base != base:
            # The configs changed while subscribing: these topics are no longer the box's.
            for unsub in unsubs:
                unsub()
            return
        box.base_unsubs = unsubs

    def release(self) -> None:
        """Every subscription ended (the integration unloads)."""
        for box in self.boxes.values():
            for unsub in (*box.discovery_unsubs, *box.base_unsubs):
                unsub()
        self.boxes.clear()
        self._starting.clear()


def _discovery_prefix(hass: HomeAssistant) -> str:
    """Home Assistant's MQTT discovery prefix (its entry's data and options, as core reads them)."""
    for entry in hass.config_entries.async_entries("mqtt"):
        conf = dict(entry.data) | dict(entry.options)
        prefix = conf.get("discovery_prefix")
        if isinstance(prefix, str) and prefix:
            return prefix
    return "homeassistant"


def _text(payload: Any) -> str | None:
    if isinstance(payload, bytes):
        try:
            payload = payload.decode()
        except UnicodeDecodeError:
            return None
    return payload.strip() if isinstance(payload, str) else None


def _json(payload: Any) -> Any:
    text = _text(payload)
    if text is None:
        return None
    try:
        return json.loads(text)
    except ValueError:
        return None


def _base_of(payload: Any, key: str, suffix: str) -> str | None:
    """The base topic in a discovery config's `key`, which must end with `suffix`; `None` otherwise."""
    config = _json(payload)
    topic = config.get(key) if isinstance(config, dict) else None
    if not isinstance(topic, str) or not topic.endswith(suffix) or len(topic) == len(suffix):
        return None
    base = topic[: -len(suffix)]
    return None if any(char in base for char in "#+") else base


def mirror(hass: HomeAssistant) -> Mirror:
    """This Home Assistant's mirror, made and installed as the roles' reader on first use."""
    found = hass.data.get(_DATA)
    if not isinstance(found, Mirror):
        found = Mirror(hass)
        hass.data[_DATA] = found
    table.set_reader(found.read)
    return found


def publish_call(hass: HomeAssistant, entity_id: str | None, value: Native) -> tuple[str, str, dict[str, Any]]:
    """The service call that writes a `publish` role (`commands.Role.method`): `mqtt.publish` to the box."""
    return "mqtt", "publish", mirror(hass).publish_data(entity_id, value)

