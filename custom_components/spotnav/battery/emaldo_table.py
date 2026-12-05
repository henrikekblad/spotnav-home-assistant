"""An Emaldo Power Core's override table under the community firmware "Local control for Emaldo" (formerly
emaldo-local, johanneswilm/local-control-for-emaldo, driver role 0.5.5 or later): what SpotNav writes to it and how a
published table reads back (pure; the MQTT side is `emaldo_mqtt.py`, the recipe `commands.EMALDO_LOCAL_CONTROL`).

Read at v0.6.0 (`922c4fa`, 2026-12-04; `app/src/commands.rs`, `policy.rs`, `discovery.rs`, `main.rs`):

* `<base>/cmd/set_override` takes `{"slots": [96 bytes], "repeat": bool, "until": <unix s>}`; `until` only for a
  one-shot table; `{"slots": []}` clears. A slot is a local quarter of the box's day (`localtime_r`, as Home
  Assistant's local time, DST days included): `0x80` no override (in `auto` with a table: setpoint 0 W), `0x00` idle,
  `1..=100` charge to N % at the box's `charge_limit_w` (stopped at its `override_high`), `101` cover the house,
  `0x81..=0xFF` discharge to (256 - N) % at its `discharge_limit_w` (the box's reserve clamps).
* `<base>/policy/override` (republished on every telemetry change, not retained): `{slots, repeat, until, high, low}`.
* `<base>/resp/set_override` (qos 1, not retained): `{"ok": true, ...}` or `{"ok": false, "error": ...}`.
* `<base>/role` (retained) `driver` or `bridge`; `<base>/status` (retained) `online`, last will `offline`.

**The one-shot deadline does not write 0 W** (`policy.rs`: at `until` the table is cleared, and `auto` with an empty
table writes nothing, so the inverter keeps the last setpoint). SpotNav's table therefore ends its action at a quarter
boundary at least `TAIL_S` before `until`: the quarters after it are `0x80`, which the box drives at 0 W (written and
verified each tick) before the clear, so the setpoint latched after the clear is 0 W (`one_shot`).

The values a table reads as (`decode`): `cover_daily` (the person's own daily table of 96 x 101, the box's normal under
SpotNav), `hold`, `charge` (SpotNav's one-shot tables), `clear` (empty, or a one-shot past its `until`: the lease's
fallback) and `other` (anything else: another writer's table, a discharge table among them, never written over).

**0.9.0** (read at `bfb192f9`/`553ed111`, 2026-12-05; `CHANGES.md`, `policy.rs`, `commands.rs`, `discovery.rs`): the
one-shot expiry in `auto` writes the gated 0 W as the command clear does (SpotNav's tail stays: it does not rely on
it); slot 101's law covers the house (`battery.power_w - grid.net_w`); `override_default` (0x80 idle or 101 cover the
house) at `<base>/policy/override_default`; a renewal that only moves `until` is kept in RAM; a command's `"id"` is
echoed in `resp/<cmd>` (matched from the first reply on: `echoes_id`); and `<base>/policy/mode` is published retained,
one of `auto`, `quick` (its greedy planner), `optimal` (its DP planner), `idle`, `charge`, `discharge` (before 0.9.0
both planners read `optimize`). In `quick` and `optimal` the box plans for itself and an override slot wins over its
plan for that quarter (`schedule_slot` + `override_setpoint`); a `0x80` quarter, an empty table and a slot 101 are the
planner's (`override_setpoint` ignores 101..=127 there), and the `reason` carries no `slot[i]` but the override's own
text (`schedule override: idle`, `charge to N%`, `charge target N% reached`): `override_byte`. 0.7.x and 0.8.x had both
planners under one `optimize` and none of the above: refused (`version_reading` `update`).

No sale: a discharge slot runs at the box's own `discharge_limit_w`, which nothing in SpotNav bounds by the export
cap (the cap lowers only a commanded rate). A later sale needs the grid charge's rule: a fixed rate, the box's limit,
refused while unread or above the export cap.
"""

from __future__ import annotations

import math
import re
from collections.abc import Callable, Mapping
from datetime import datetime, tzinfo
from typing import Any, Final

from .integration_versions import below

#: The firmware's own slot bytes.
NEUTRAL: Final = 0x80
COVER: Final = 101
SLOTS: Final = 96
QUARTER_S: Final = 900

#: The values the override role reads and is written.
COVER_DAILY: Final = "cover_daily"
HOLD: Final = "hold"
CHARGE: Final = "charge"
SALE: Final = "sale"
CLEAR: Final = "clear"
OTHER: Final = "other"
#: SpotNav's one-shot values and the byte each runs: idle, charge to 100 % (at the box's own charge limit). A
#: discharge (`SALE`, 0xFF: to 1 %, the reserve clamps) is not among them: no sale yet (see the module).
RUN_BYTES: Final[Mapping[str, int]] = {HOLD: 0x00, CHARGE: 100}
_BYTE_VALUES: Final = {byte: value for value, byte in RUN_BYTES.items()}

#: A one-shot table's lease (s): `until` is the write plus this.
LEASE_S: Final = 1800
#: The action stops at the last quarter boundary at least this long (s) before `until`: the box writes 0 W in the
#: neutral quarters after it before the clear (its loop ticks every 5 s and retries an unverified write every ~10 s).
TAIL_S: Final = 180
#: How often SpotNav renews its table (s): every renewal leaves the action at least `LEASE_S - TAIL_S - QUARTER_S`
#: (12 min) ahead.
RENEW_S: Final = 300
#: The most quarters a SpotNav table marks (the write's quarter and the next one).
MAX_RUN: Final = 2
#: The first driver release with the read-back, the reply and the absolute deadline (issue #4).
MIN_VERSION: Final = "0.5.5"
#: The release lines the recipe was read against: 0.5.5 to 0.6.x (read at 0.6.0), and 0.9.x (read at 0.9.0).
#: Between them, 0.7.0 up to 0.9.0 (its pre-releases too), the box has its own planners under one `optimize` and no
#: retained mode, its expiry leaves the last setpoint standing and its slot 101 swings: `update` (shadow only, the
#: person told to update). After 0.9.x (0.10.0 and its pre-releases on): unverified until the recipe names it.
TESTED_UP_TO: Final = (0, 6)
MODE_FROM: Final = "0.9.0"
TESTED_LATEST: Final = (0, 9)
#: The version guard's readings (`version_reading`).
TOO_OLD: Final = "too_old"
UPDATE: Final = "update"
UNTESTED: Final = "untested"
#: Why a driver of 0.7.0 up to 0.9.0 is refused, as the card's existing need says it ("Control of this battery waits
#: for ... 0.9.0 or newer", `integration_versions.NEED_TOO_OLD`), told in the status (`commands.TOLD_ACTION_REASONS`).
UPDATE_REASON: Final = f"integration_too_old:Local control for Emaldo:{MODE_FROM}"
#: The policy modes 0.9.0 publishes (`policy/mode`), and the two in which the box plans for itself.
MODES: Final = frozenset({"auto", "quick", "optimal", "idle", "charge", "discharge"})
PLANNERS: Final = frozenset({"quick", "optimal"})
#: The tail of SpotNav's lease, as the hardware test's dead-man step requires it (`Expiry.fallback_confirm`): the
#: box's neutral quarter seen at setpoint 0 W, and the battery near 0 W after the clear (W).
TAIL_IDLE_W: Final = 100.0
TAIL_ZERO: Final = "zero"
#: A box whose `override_default` covers the house: its neutral quarters cover it, no 0 W tail to see.
TAIL_COVERS: Final = "covers"
#: A box in its own planner (`quick`, `optimal`): its neutral quarters are the planner's, which writes its own
#: setpoint every tick, so nothing of SpotNav's is left standing after the clear.
TAIL_PLANNER: Final = "planner"
#: How near a quarter boundary (s) the box's quarter may be the one before or after HA's.
CLOCK_SLACK_S: Final = 60

#: The guard readings of the mirrored sensor roles (`commands.EMALDO_LOCAL_CONTROL`).
DRIVER: Final = "driver"
OK: Final = "ok"
ON: Final = "on"


def quarter_start(ts: float) -> int:
    """The start (unix s) of the quarter `ts` is in: local quarters fall on whole 15 minutes of UTC in every zone."""
    return int(math.floor(ts / QUARTER_S)) * QUARTER_S


def slot_index(ts: float, tz: tzinfo) -> int:
    """The table slot of the local quarter `ts` is in, as the box finds it (`localtime_r`)."""
    local = datetime.fromtimestamp(ts, tz)
    return (local.hour * 60 + local.minute) // 15


def one_shot(value: str, now_ts: float, tz: tzinfo) -> dict[str, Any]:
    """SpotNav's one-shot table for `value` written at `now_ts`: the run's byte from the quarter now up to the last
    quarter boundary at least `TAIL_S` before `until`, every other slot neutral; `until` is `now_ts + LEASE_S`."""
    byte = RUN_BYTES[value]
    until = int(now_ts) + LEASE_S
    end = quarter_start(until - TAIL_S)
    slots = [NEUTRAL] * SLOTS
    start = quarter_start(now_ts)
    while start < end:
        slots[slot_index(start, tz)] = byte
        start += QUARTER_S
    return {"slots": slots, "repeat": False, "until": until}


def payload(value: str, now_ts: float, tz: tzinfo, request_id: str | None = None) -> dict[str, Any]:
    """The `set_override` payload for a value: the daily cover table (the box's normal, written by a hand-back), an
    empty clear (the hand-back of a box whose `override_default` covers the house), or one of SpotNav's one-shot
    tables. Never `high` or `low` (the person's). `request_id` goes in as `id`: 0.5.5 to 0.6.0 read only the fields
    they know (`commands.rs`, `args["slots"]` and the like, no unknown-field check), so it is ignored there, and a
    firmware that echoes it in its reply lets the reply be matched to this command."""
    if value == COVER_DAILY:
        body: dict[str, Any] = {"slots": [COVER] * SLOTS, "repeat": True}
    elif value == CLEAR:
        body = {"slots": []}
    elif value in RUN_BYTES:
        body = one_shot(value, now_ts, tz)
    else:
        raise ValueError(f"no table for {value!r}")
    if request_id is not None:
        body["id"] = request_id
    return body


def _slots(raw: Any) -> list[int] | None:
    if not isinstance(raw, list) or any(isinstance(item, bool) or not isinstance(item, int) for item in raw):
        return None
    if any(not 0 <= item <= 255 for item in raw):
        return None
    return list(raw)


def _run(slots: list[int]) -> tuple[int, int] | None:
    """The byte and count of the table's non-neutral slots, `None` when they are not all one byte. They need not be
    next to each other: on a DST night SpotNav's two quarters are two slots apart (spring: 01:45 and 03:00) or run
    backwards (autumn: 02:45 CEST, then 02:00 CET). The mirror compares a table to the exact slots SpotNav sent
    (`emaldo_mqtt`); this shape is all that is checked after a restart, with nothing sent to compare to."""
    marked = [index for index, byte in enumerate(slots) if byte != NEUTRAL]
    if not marked or len({slots[index] for index in marked}) != 1:
        return None
    return slots[marked[0]], len(marked)


def decode(table: Mapping[str, Any] | None, now_ts: float) -> str | None:
    """A published table (`policy/override`) as the override role reads it; `None` when it is not one."""
    if not isinstance(table, Mapping):
        return None
    slots = _slots(table.get("slots"))
    if slots is None:
        return None
    if not slots:
        return CLEAR
    if len(slots) != SLOTS:
        return OTHER
    repeat = table.get("repeat")
    if repeat is True:
        return COVER_DAILY if all(byte == COVER for byte in slots) else OTHER
    if repeat is not False:
        return None
    until = table.get("until")
    if isinstance(until, bool) or not isinstance(until, int) or until <= 0:
        return OTHER
    if until <= now_ts:
        # Past its deadline: the box clears it on its next tick (the lease's fallback).
        return CLEAR
    run = _run(slots)
    if run is None or run[1] > MAX_RUN:
        return OTHER
    return _BYTE_VALUES.get(run[0], OTHER)


_REASON_SLOT: Final = re.compile(r"slot\[(\d+)\]=0x([0-9a-fA-F]{1,2})")


def reason_slot(reason: Any) -> tuple[int, int] | None:
    """The box's own quarter index and that slot's byte from the Optimizer's `reason` (`mode=..; slot[i]=0x..;`),
    present in `auto` with a table; `None` without."""
    if not isinstance(reason, str):
        return None
    match = _REASON_SLOT.search(reason)
    return None if match is None else (int(match.group(1)), int(match.group(2), 16))


_REASON_OVERRIDE: Final = re.compile(
    r"schedule override: (?:(idle)|(dis)?charge (?:to|target) (\d{1,3})%)"
)


def override_byte(reason: Any) -> int | None:
    """The slot byte a box in its own planner applies now, from the `reason` of its override (`override_setpoint`:
    `schedule override: idle`, `charge to N%`, `charge target N% reached`, `discharge to N%`); `None` when the
    quarter is the planner's (no override text; also under the absolute-minimum defence's `(was: ...)`)."""
    if not isinstance(reason, str):
        return None
    match = _REASON_OVERRIDE.search(reason)
    if match is None:
        return None
    if match.group(1):
        return 0x00
    percent = int(match.group(3))
    if not 0 <= percent <= 255:
        return None
    return (256 - percent) & 0xFF if match.group(2) else percent


def _expected(slots: list[int], index: int) -> int | None:
    """The byte a box in its own planner shows an override for at `index`; `None`: the planner's quarter (`0x80`, and
    101..=127, which `override_setpoint` leaves to the planner)."""
    byte = slots[index] if 0 <= index < len(slots) else NEUTRAL
    if byte == NEUTRAL or 101 <= byte <= 127:
        return None
    return byte


def clock_agrees(
    reason: Any, table: Mapping[str, Any] | None, now_ts: float, tz: tzinfo, *, any_byte: bool = False,
    planner: bool = False,
) -> bool:
    """Whether the box's quarter (from `reason`) is HA's quarter now, the one before or after only within
    `CLOCK_SLACK_S` of a boundary, and the byte it applies is its published table's at that index (`any_byte`: not
    compared, the table having just changed: the box applies it on its next tick). An empty table shows no quarter
    (`reason` has no slot then): nothing to compare, so it agrees; the first table SpotNav writes shows it, and a
    running action whose quarter disagrees is handed back (the guard is an `action_requires`).

    `planner`: the box is in its own planner (0.9.0's `quick`, `optimal`), whose `reason` names no quarter. It agrees
    when what it shows (an override's byte, `override_byte`, or none: the planner's quarter) is what the table holds
    at HA's quarter (or the one on either side near a boundary); `any_byte`: only whether an override shows. A box
    whose clock is a quarter or two off can still agree inside SpotNav's two marked quarters; one further off shows
    the planner's quarter where SpotNav's override is due, and is handed back."""
    slots = _slots(None if table is None else table.get("slots"))
    if slots == []:
        return True
    if not slots or len(slots) != SLOTS:
        return False
    allowed = {slot_index(now_ts, tz)}
    if now_ts - quarter_start(now_ts) <= CLOCK_SLACK_S:
        allowed.add(slot_index(now_ts - CLOCK_SLACK_S, tz))
    if quarter_start(now_ts) + QUARTER_S - now_ts <= CLOCK_SLACK_S:
        allowed.add(slot_index(now_ts + CLOCK_SLACK_S, tz))
    if planner:
        until = None if table is None else table.get("until")
        if table is not None and table.get("repeat") is False and isinstance(until, int) and until <= now_ts:
            # Past its deadline the box applies none of it (`schedule_slot`).
            slots = [NEUTRAL] * SLOTS
        shown = override_byte(reason)
        for index in allowed:
            wanted = _expected(slots, index)
            if (wanted is None) == (shown is None) and (any_byte or wanted == shown):
                return True
        return False
    found = reason_slot(reason)
    if found is None:
        return False
    index, byte = found
    if not 0 <= index < SLOTS or (slots[index] != byte and not any_byte):
        return False
    return index in allowed


def version_ok(sw_version: Any) -> bool:
    """Whether the driver's version is `MIN_VERSION` or later; an unreadable one is not (fail closed)."""
    if not isinstance(sw_version, str) or not sw_version.strip():
        return False
    return below(sw_version.strip(), MIN_VERSION) is False


_MAJOR_MINOR: Final = re.compile(r"^\s*v?(\d+)\.(\d+)")


def version_tested(sw_version: Any) -> bool:
    """Whether the driver's release line is one the recipe names (0.5.5 to 0.6.x, or 0.9.x); unreadable: not."""
    return version_reading(sw_version) == OK


def version_reading(sw_version: Any) -> str:
    """The version guard's reading: `too_old` (before `MIN_VERSION`, or unreadable), `ok` (a line the recipe names:
    `TESTED_UP_TO` or older, or from `MODE_FROM` up to `TESTED_LATEST`), `update` (0.7.0 up to `MODE_FROM`, its
    pre-releases too: planners the box does not tell apart, see the module) or `untested` (newer than
    `TESTED_LATEST`)."""
    if not version_ok(sw_version):
        return TOO_OLD
    match = _MAJOR_MINOR.match(sw_version)
    if match is None:
        return TOO_OLD
    line = (int(match.group(1)), int(match.group(2)))
    if line <= TESTED_UP_TO:
        return OK
    if below(sw_version.strip(), MODE_FROM) is not False:
        return UPDATE
    return OK if line <= TESTED_LATEST else UNTESTED


def has_mode(sw_version: Any) -> bool:
    """Whether the driver publishes its retained mode with the planners apart, echoes a command's `id` and has
    `override_default` (`MODE_FROM` or later)."""
    return isinstance(sw_version, str) and below(sw_version.strip(), MODE_FROM) is False


def default_code(raw: Any) -> int | None:
    """The box's `override_default` (`<base>/policy/override_default`, asked of the author; not in 0.6.0): what an
    empty table or a 0x80 slot runs, 0x80 idle (today's behaviour) or 101 cover the house. A number, or its text in
    decimal or `0x` hex; `None` for anything else."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if 0 <= raw <= 255 else None
    if isinstance(raw, str):
        text = raw.strip().lower()
        try:
            value = int(text, 16) if text.startswith("0x") else int(text)
        except ValueError:
            return None
        return value if 0 <= value <= 255 else None
    return None


def baseline(table: Mapping[str, Any] | None, default: int | None, now_ts: float, *, planner: bool = False) -> bool:
    """Whether the box, as found, runs by itself what SpotNav hands back to: its own daily table of 96 x 101, or an
    empty table on a box whose `override_default` is 101 (absent: an empty table idles in `auto`), or, `planner`, an
    empty table on a box in its own planner (`quick`, `optimal`: the planner runs every quarter SpotNav leaves; its
    daily table of 101 is the planner's too there)."""
    value = decode(table, now_ts)
    if value == COVER_DAILY:
        return True
    slots = _slots(None if table is None else table.get("slots"))
    return value == CLEAR and slots == [] and (default == COVER or planner)


# --- the mirror's hook: Home Assistant's side (`emaldo_mqtt.py`) registers it ----------------------------------------

_READER: list[Callable[[str, str], str | None]] = []


def set_reader(reader: Callable[[str, str], str | None] | None) -> None:
    """Install (or remove) the reader of mirrored values (`emaldo_mqtt.Mirror.read`)."""
    _READER.clear()
    if reader is not None:
        _READER.append(reader)


def mirrored(entity_id: str | None, key: str) -> str | None:
    """A mirrored role's reading (`commands.Role.mirror`): `None` (no reading) without a reader or an entity."""
    if entity_id is None or not _READER:
        return None
    try:
        return _READER[0](entity_id, key)
    except Exception:  # noqa: BLE001 - a broken mirror is no reading, never a value
        return None
