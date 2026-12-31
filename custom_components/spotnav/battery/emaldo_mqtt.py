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
published before the box took the command is never read as its result). No answer, or `ok: false`: no reading for
`ANSWER_WAIT_S` (the write path's own deadline, `ledger.READBACK_DEADLINE_S`: the write is not taken); after it the
published table is read plainly again, so one lost reply never blinds the mirror (the executor retries its write or
its hand-back against what the box shows). A one-shot table is SpotNav's only when its slots and `until` are exactly
those of one of SpotNav's last `SENT_MEMORY` tables (an older lease of SpotNav's reads as its own value, not `other`);
any other one-shot table reads `other`. With nothing sent yet (after a restart) its shape alone is read
(`emaldo_table.decode`). `other` counts only when read on two looks (`OTHER_CONFIRM_S`): one late table is no give-up.
Every publish carries an `id` (ignored by 0.5.5 to 0.6.0); a reply that echoes another `id` is not taken, and once the
box has echoed one of SpotNav's, a reply without SpotNav's last `id` is not taken either. A publish whose service call
raised is not waited for (`publish_failed`). A hand-back clear (a box whose `override_default` covers the house) is
taken only while that default still reads 101, or the box still plans for itself, or SpotNav took it from its planner
and the person switched it to `auto` since (the empty table idles there; not retried). Retained messages on the table, reply and default topics are ignored
(none of them is retained by the firmware: a retained one is someone else's, or stale).

**Subscriptions.** Made once per box through Home Assistant's `mqtt.async_subscribe`. A reload of the MQTT
integration's entry ends them (its client goes): the mirror drops its own when the entry starts to unload and makes
them again, for every box it follows, once the entry is loaded again; what it remembers of each box (SpotNav's tables)
stays. `release` ends them all when SpotNav's last site unloads.

**Guards.** `box_role`: `driver` only while `<base>/role` (retained) reads `driver`, `<base>/status` `online`, and no
`bridge` was seen on the role topic since this mirror started (a bridge on the same prefix publishes a table of its
own), unless the role has read `driver` and the status `online` for `BRIDGE_FORGET_S` since; `bridge`, `offline` or
no reading otherwise. `box_version`: the device's `sw_version` as `emaldo_table.version_reading` reads it: `ok` on a
release line the recipe names (0.5.5 to 0.6.x, 0.9.x); older or unreadable `too_old`; 0.7.0 up to 0.9.0 `update`;
newer `untested`. `box_mode`: on 0.9.0 or later, `ok` once the box's own `<base>/policy/mode` (retained) was received
with one of the modes it names (`emaldo_table.MODES`); never received, or another word: no reading (nothing is
written). Before 0.9.0 the Optimizer's state alone says the mode: `ok`. `box_writes`: the Optimizer's attribute `writes_enabled` (`on`,
`off`). `box_baseline`: the box as found covers the house by itself (`emaldo_table.baseline`: its daily table of
96 x 101, or an empty table with `<base>/policy/override_default` 101; `ok`, else `none`), or, on 0.9.0 in its own
planner (the Optimizer reads `quick` or `optimal`), an empty table: the planner is what a hand-back gives back to. `box_clock`: the box's quarter and byte in the Optimizer's `reason` against Home Assistant's clock and the
published table (`ok`, `mismatch`; in its own planner the `reason` names no quarter, so the override it shows, or
none, is compared with the table's slot at HA's quarter: `emaldo_table.clock_agrees`'s `planner`); the byte may disagree for `CLOCK_BYTE_SLACK_S` after the table changed (the box
applies a new table on its next tick). `box_tail`: the tail of SpotNav's last one-shot table as the hardware test's
dead-man step requires it (`Expiry.fallback_confirm`): `zero` once the Optimizer's `reason` showed one of its neutral
quarters (`slot[i]=0x80`) with `setpoint_w` 0 while it stood, and the battery's power is within
`emaldo_table.TAIL_IDLE_W` of 0 now; `covers` on a box whose `override_default` covers the house; `planner` on a box in its own planner (its quarters
are the planner's setpoints, written every tick: nothing of SpotNav's stands after the clear); `unseen` else.

**Replies on 0.9.0.** The box echoes a command's `id` (0.9.0's `CHANGES.md`), so from 0.9.0 on a reply counts only
with SpotNav's last `id`, from the first publish (`echoes_id`); before it, today's rule.
"""

from __future__ import annotations

import json
import logging
import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Final

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ..device_facts import device_fact
from . import emaldo_table as table
from .commands import Native

_LOGGER = logging.getLogger(__name__)

_DATA: Final = "spotnav_emaldo_mqtt"
#: A published table older than this (s) is no reading: the box republishes it on every telemetry change.
STALE_S: Final = 120.0
#: How long (s) a publish waits for the box's `ok` before the published table is read plainly again: the write path's
#: own deadline (`ledger.READBACK_DEADLINE_S`), after which the write counts as not taken anyway.
ANSWER_WAIT_S: Final = 60.0
#: How many of SpotNav's last one-shot tables are remembered (a renewal every 5 min: the last half hour, the lease).
SENT_MEMORY: Final = 8
#: `other` must still read this long (s) after it was first read: on the next look, not the same one.
OTHER_CONFIRM_S: Final = 5.0
#: How long (s) after the table changed the box's `reason` may still show the old byte.
CLOCK_BYTE_SLACK_S: Final = 15.0
#: How long (s) the role must read `driver` and the status `online` before a bridge seen earlier is forgotten.
BRIDGE_FORGET_S: Final = 600.0
_SELECT_SUFFIX: Final = "/cmd/set_mode"
#: The Optimizer sensor's state topic, also the retained mode of 0.9.0 (`box_mode`).
_MODE_SUFFIX: Final = "/policy/mode"


def _clock() -> float:
    """The mirror's clock (unix s); tests move it."""
    return time.time()


@dataclass(frozen=True, slots=True)
class Sent:
    """One of SpotNav's one-shot tables as published: its value, slots and deadline."""

    value: str
    slots: tuple[int, ...]
    until: int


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
    #: The last mode on `<base>/policy/mode` (retained from 0.9.0); `None`: none received.
    mode: str | None = None
    #: SpotNav wrote the box while it was in its own planner, and has not handed it back since: its hand-back clear is
    #: taken even after the person switched the box to `auto` meanwhile (where the empty table idles).
    from_planner: bool = False
    sent_at: float | None = None
    sent_value: str | None = None
    sent_until: int | None = None
    sent_id: str | None = None
    sent_count: int = 0
    #: The publish before the last one (`sent_at`, `sent_value`, `sent_until`, `sent_id`), put back when the last
    #: one's service call raised (`Mirror.publish_failed`).
    sent_before: tuple[float | None, str | None, int | None, str | None] | None = None
    #: SpotNav's last one-shot tables, kept even when a call raised (it may still have reached the box).
    sent: deque[Sent] = field(default_factory=lambda: deque(maxlen=SENT_MEMORY))
    #: When the table's content last changed, when `other` was first read, and since when the box has read driver and
    #: online (`BRIDGE_FORGET_S`).
    table_changed_at: float | None = None
    other_since: float | None = None
    driver_since: float | None = None
    #: The `until` of SpotNav's one-shot table whose neutral tail the box was seen to run at 0 W (`box_tail`).
    tail_until: int | None = None
    discovery_unsubs: list[Any] = field(default_factory=list)
    base_unsubs: list[Any] = field(default_factory=list)


class Mirror:
    """Every Emaldo box SpotNav reads on this Home Assistant, by the Optimizer sensor's entity id."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.boxes: dict[str, Box] = {}
        self._starting: set[str] = set()
        #: The MQTT entries whose state the mirror follows (a reload re-subscribes), by entry id.
        self._watched: dict[str, Any] = {}

    # --- reads -----------------------------------------------------------------------------------------------------

    def read(self, entity_id: str, key: str) -> str | None:
        """A mirrored role's reading (`emaldo_table.mirrored`); `None` until the box's topics are known."""
        box = self.boxes.get(entity_id)
        if box is None:
            self._start(entity_id)
            return None
        now = _clock()
        if key == "box_version":
            return table.version_reading(self._sw_version(entity_id))
        if key == "box_writes":
            state = self.hass.states.get(entity_id)
            if state is None:
                return None
            return table.ON if state.attributes.get("writes_enabled") is True else "off"
        if box.base is None:
            return None
        if key == "box_mode":
            if not table.has_mode(self._sw_version(entity_id)):
                return table.OK
            return table.OK if box.mode in table.MODES else None
        if key == "box_role":
            if (
                box.bridge_seen and box.role == table.DRIVER and box.driver_since is not None
                and now - box.driver_since >= BRIDGE_FORGET_S
            ):
                # The role has read driver, and the box online, for long enough: the bridge seen is gone.
                box.bridge_seen = False
            if box.bridge_seen or box.role == "bridge":
                return "bridge"
            if box.status != "online":
                return "offline"
            return table.DRIVER if box.role == table.DRIVER else None
        fresh = box.table if box.table_at is not None and now - box.table_at <= STALE_S else None
        if key == "box_baseline":
            if fresh is None:
                return None
            planner = self._planner(entity_id)
            return table.OK if table.baseline(fresh, self._default(box, now), now, planner=planner) else "none"
        if key == "box_clock":
            state = self.hass.states.get(entity_id)
            if state is None or fresh is None:
                return None
            reason = state.attributes.get("reason")
            settling = box.table_changed_at is not None and now - box.table_changed_at <= CLOCK_BYTE_SLACK_S
            agrees = table.clock_agrees(
                reason, fresh, now, dt_util.get_default_time_zone(), any_byte=settling,
                planner=self._planner(entity_id),
            )
            return table.OK if agrees else "mismatch"
        if key == "override":
            return self._override(box, entity_id, fresh, now)
        if key == "box_tail":
            return self._tail(box, entity_id, fresh, now)
        return None

    def _planner(self, entity_id: str) -> bool:
        """Whether the box plans for itself now: 0.9.0 or later, its Optimizer reading `quick` or `optimal`."""
        state = self.hass.states.get(entity_id)
        return (
            state is not None and state.state in table.PLANNERS and table.has_mode(self._sw_version(entity_id))
        )

    def _tail(self, box: Box, entity_id: str, fresh: dict[str, Any] | None, now: float) -> str:
        """`box_tail` (see the module); each read also looks for the tail of the table standing now."""
        if self._planner(entity_id):
            return table.TAIL_PLANNER
        if self._default(box, now) == table.COVER:
            return table.TAIL_COVERS
        state = self.hass.states.get(entity_id)
        own = None if fresh is None else _own(box, fresh)
        if state is not None and own is not None and own.until > now:
            found = table.reason_slot(state.attributes.get("reason"))
            setpoint = _number(state.attributes.get("setpoint_w"))
            if (
                found is not None and found[1] == table.NEUTRAL and 0 <= found[0] < len(own.slots)
                and own.slots[found[0]] == table.NEUTRAL and setpoint is not None and abs(setpoint) < 1.0
            ):
                box.tail_until = own.until
        last = box.sent[-1] if box.sent else None
        if last is None or box.tail_until != last.until:
            return "unseen"
        power = self._battery_w(entity_id)
        return table.TAIL_ZERO if power is not None and abs(power) <= table.TAIL_IDLE_W else "unseen"

    def _battery_w(self, entity_id: str) -> float | None:
        """The box's battery power (W) from its own `battery_power` sensor on the Optimizer's device."""
        registry = er.async_get(self.hass)
        entry = registry.async_get(entity_id)
        if entry is None or entry.device_id is None:
            return None
        for candidate in er.async_entries_for_device(registry, entry.device_id):
            if candidate.domain != "sensor" or not str(candidate.unique_id).endswith(":battery_power"):
                continue
            state = self.hass.states.get(candidate.entity_id)
            value = None if state is None else _number(state.state)
            if value is None or state is None:
                return None
            return value * 1000.0 if state.attributes.get("unit_of_measurement") == "kW" else value
        return None

    @staticmethod
    def _default(box: Box, now: float) -> int | None:
        """The box's `override_default` while fresh (`STALE_S`); `None`: not published (today's firmware) or stale."""
        if box.default_at is None or now - box.default_at > STALE_S:
            return None
        return box.default

    def _override(self, box: Box, entity_id: str, fresh: dict[str, Any] | None, now: float) -> str | None:
        if fresh is None:
            return None
        if box.sent_at is not None and not _answered(box) and now - box.sent_at < ANSWER_WAIT_S:
            # SpotNav's last publish is not answered `ok` (with the table after the answer) yet. Past the wait (a lost
            # reply, a refusal) the table is read plainly again below: never blind until a restart.
            return None
        value = table.decode(fresh, now)
        if (
            box.sent_value == table.CLEAR and value == table.CLEAR and fresh.get("slots") == []
            and self._default(box, now) != table.COVER and not self._planner(entity_id) and not box.from_planner
        ):
            # SpotNav's hand-back clear on a box whose own default covers the house, or that plans for itself: taken
            # only while that default still reads 101 or the planner still runs (otherwise the empty table idles,
            # which is not the box as found), or when SpotNav took the box from its planner and the person has
            # switched it to `auto` since (the empty table idles there: the person's choice, not retried).
            return None
        if value in table.RUN_BYTES or value == table.OTHER:
            own = _own(box, fresh)
            if own is not None:
                # One of SpotNav's own tables, the last or an older lease still standing.
                value = own.value
            elif box.sent:
                # A one-shot table SpotNav never sent: someone else's.
                value = table.OTHER
        if value != table.OTHER:
            box.other_since = None
            return value
        if box.other_since is None:
            box.other_since = now
        # `other` only on a later look: a single late or stale table is never a give-up.
        return table.OTHER if now - box.other_since >= OTHER_CONFIRM_S else None

    def _sw_version(self, entity_id: str) -> Any:
        entry = er.async_get(self.hass).async_get(entity_id)
        if entry is None or entry.device_id is None:
            return None
        devices = dr.async_get(self.hass)
        return device_fact(devices, devices.async_get(entry.device_id), "sw_version")

    # --- the write ---------------------------------------------------------------------------------------------------

    def publish_data(self, entity_id: str | None, value: Native) -> dict[str, Any]:
        """The `mqtt.publish` call's data that writes `value` to the box (qos 1, never retained: a retained command
        would run again on every reconnect of the driver). Raises `ValueError` while the box's topic is not known."""
        box = None if entity_id is None else self.boxes.get(entity_id)
        if box is None or box.base is None:
            raise ValueError("the box's command topic is not known (its discovery configs disagree or are not read)")
        if not isinstance(value, str):
            raise ValueError(f"no table for {value!r}")
        now = _clock()
        if entity_id is not None and table.has_mode(self._sw_version(entity_id)):
            # 0.9.0 echoes the `id`: a reply without SpotNav's own is never taken, from the first one on.
            box.echoes_id = True
        if value in table.RUN_BYTES:
            if entity_id is not None and self._planner(entity_id):
                box.from_planner = True
            elif box.sent_value not in table.RUN_BYTES:
                # A new take (not a renewal) of a box in `auto`: not from its planner.
                box.from_planner = False
        box.sent_count += 1
        request_id = f"spotnav-{int(now)}-{box.sent_count}"
        body = table.payload(value, now, dt_util.get_default_time_zone(), request_id)
        box.sent_before = (box.sent_at, box.sent_value, box.sent_until, box.sent_id)
        box.sent_at, box.sent_value, box.sent_id = now, value, request_id
        box.sent_until = body.get("until")
        if box.sent_until is not None:
            box.sent.append(Sent(value, tuple(body["slots"]), int(box.sent_until)))
        box.other_since = None
        return {"topic": f"{box.base}/cmd/set_override", "payload": json.dumps(body), "qos": 1, "retain": False}

    def publish_failed(self, entity_id: str | None, data: dict[str, Any]) -> None:
        """The service call that carried `data` (`publish_data`) raised: its answer is not waited for. The publish
        before it is the one awaited again; the table stays remembered as SpotNav's (it may have gone out)."""
        box = None if entity_id is None else self.boxes.get(entity_id)
        body = _json(data.get("payload"))
        request_id = body.get("id") if isinstance(body, dict) else None
        if box is None or request_id is None or box.sent_id != request_id or box.sent_before is None:
            return
        box.sent_at, box.sent_value, box.sent_until, box.sent_id = box.sent_before
        box.sent_before = None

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
        self._watch_mqtt()
        await self._async_follow(box)

    async def _async_follow(self, box: Box) -> None:
        """Subscribe to the box's discovery configs (which find its base topics: `_agree`)."""
        from homeassistant.components import mqtt  # noqa: PLC0415 - only where an Emaldo box is read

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
        box.mode = None
        box.table_changed_at = box.other_since = box.driver_since = None
        if base is not None:
            self.hass.async_create_background_task(self._async_subscribe_base(box, base), "spotnav emaldo base")

    async def _async_subscribe_base(self, box: Box, base: str) -> None:
        from homeassistant.components import mqtt  # noqa: PLC0415 - only where an Emaldo box is read

        def handler(on: Any) -> Any:
            @callback
            def handle(message: Any) -> None:
                on(box, message)

            return handle

        unsubs = []
        for topic, on in (
            ("role", self.on_role), ("status", self.on_status), ("policy/override", self.on_table),
            ("resp/set_override", self.on_resp), ("policy/override_default", self.on_default),
            ("policy/mode", self.on_mode),
        ):
            unsubs.append(await mqtt.async_subscribe(self.hass, f"{base}/{topic}", handler(on), 1))
        if box.base != base:
            # The configs changed while subscribing: these topics are no longer the box's.
            for unsub in unsubs:
                unsub()
            return
        box.base_unsubs = unsubs

    # --- the box's topics (`_async_subscribe_base`) ------------------------------------------------------------------

    @staticmethod
    def _driving(box: Box) -> None:
        if box.role == table.DRIVER and box.status == "online":
            if box.driver_since is None:
                box.driver_since = _clock()
        else:
            box.driver_since = None

    def on_role(self, box: Box, message: Any) -> None:
        role = _text(message.payload)
        box.role = role
        if role == "bridge":
            box.bridge_seen = True
        self._driving(box)

    def on_status(self, box: Box, message: Any) -> None:
        box.status = _text(message.payload)
        self._driving(box)

    def on_table(self, box: Box, message: Any) -> None:
        if getattr(message, "retain", False):
            return
        parsed = _json(message.payload)
        parsed = parsed if isinstance(parsed, dict) else None
        now = _clock()
        if parsed != box.table:
            box.table_changed_at = now
        box.table, box.table_at = parsed, now

    def on_resp(self, box: Box, message: Any) -> None:
        if getattr(message, "retain", False):
            return
        parsed = _json(message.payload)
        echoed = parsed.get("id") if isinstance(parsed, dict) else None
        if echoed is not None and echoed != box.sent_id:
            # Another command's answer (or an older one of SpotNav's): never taken for the last one.
            return
        if echoed is not None:
            box.echoes_id = True
        box.resp_ok = isinstance(parsed, dict) and parsed.get("ok") is True
        box.resp_at = _clock()
        box.resp_id = echoed if isinstance(echoed, str) else None

    def on_default(self, box: Box, message: Any) -> None:
        if getattr(message, "retain", False):
            return
        box.default = table.default_code(_json(message.payload))
        if box.default is None:
            box.default = table.default_code(_text(message.payload))
        box.default_at = _clock()

    def on_mode(self, box: Box, message: Any) -> None:
        # Retained on purpose from 0.9.0 (the box's mode as it stands), so a retained one is taken.
        box.mode = _text(message.payload)

    # --- the MQTT entry's reloads ---------------------------------------------------------------------------------------

    def _watch_mqtt(self) -> None:
        for entry in self.hass.config_entries.async_entries("mqtt"):
            if entry.entry_id not in self._watched:
                self._watched[entry.entry_id] = entry.async_on_state_change(self._state_watcher(entry))

    def _state_watcher(self, entry: ConfigEntry) -> Any:
        @callback
        def changed() -> None:
            if entry.state is ConfigEntryState.LOADED:
                self.hass.async_create_background_task(self._async_resubscribe(), "spotnav emaldo mqtt resubscribe")
            else:
                # Unloading (or failed): its client and every subscription made through it go.
                self._drop_subscriptions()

        return changed

    def _drop_subscriptions(self) -> None:
        for box in self.boxes.values():
            for unsub in (*box.discovery_unsubs, *box.base_unsubs):
                _unsubscribe(unsub)
            box.discovery_unsubs, box.base_unsubs = [], []

    async def _async_resubscribe(self) -> None:
        """The MQTT entry is loaded again: every box followed as before, its memory kept."""
        self._drop_subscriptions()
        for entity_id, box in list(self.boxes.items()):
            try:
                await self._async_follow(box)
                if box.base is not None:
                    await self._async_subscribe_base(box, box.base)
            except HomeAssistantError as err:
                # No topics: the box reads nothing and nothing is written.
                _LOGGER.warning("SpotNav: the Emaldo box behind %s could not be followed again: %s", entity_id, err)

    def release(self) -> None:
        """Every subscription and watch ended (SpotNav's last site unloads)."""
        self._drop_subscriptions()
        for unwatch in self._watched.values():
            _unsubscribe(unwatch)
        self._watched.clear()
        self.boxes.clear()
        self._starting.clear()


def _answered(box: Box) -> bool:
    """Whether SpotNav's last publish was answered `ok` (its own `id`, where the box echoes one), and the table read
    after that answer."""
    return (
        box.resp_ok is True and box.resp_at is not None and box.sent_at is not None and box.resp_at >= box.sent_at
        and (not box.echoes_id or box.resp_id == box.sent_id)
        and box.table_at is not None and box.table_at >= box.resp_at
    )


def _own(box: Box, fresh: dict[str, Any]) -> Sent | None:
    """The one of SpotNav's remembered one-shot tables the published one is exactly (slots and `until`), if any."""
    slots, until = fresh.get("slots"), fresh.get("until")
    if fresh.get("repeat") is not False or not isinstance(slots, list) or isinstance(until, bool):
        return None
    shown = tuple(slots)
    for sent in reversed(box.sent):
        if sent.until == until and sent.slots == shown:
            return sent
    return None


def _unsubscribe(unsub: Any) -> None:
    """End one subscription or watch; one whose client is already gone (a reloaded MQTT entry's) is ended already."""
    try:
        unsub()
    except (KeyError, ValueError):
        pass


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


def _number(raw: Any) -> float | None:
    """A finite number from a state or an attribute; `None` for anything else."""
    if isinstance(raw, bool):
        return None
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return None
    return value if math.isfinite(value) else None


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


def release(hass: HomeAssistant) -> None:
    """End this Home Assistant's mirror (SpotNav's last site unloads); the next read starts a new one."""
    found = hass.data.pop(_DATA, None)
    if isinstance(found, Mirror):
        found.release()
        table.set_reader(None)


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


def publish_failed(hass: HomeAssistant, entity_id: str | None, data: dict[str, Any] | None) -> None:
    """The `mqtt.publish` that carried `data` raised or was given up on (`Mirror.publish_failed`)."""
    if data is not None:
        mirror(hass).publish_failed(entity_id, data)

