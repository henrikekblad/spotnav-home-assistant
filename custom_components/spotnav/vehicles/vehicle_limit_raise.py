"""Raising the car's own charge limit to a person's target above it, and putting it back at the unplug.

A target above the car's own limit is the person's own ask. For a car whose limit SpotNav can write
(`vehicle_charge_limit.charge_limit_range`), the limit is raised to it while the plan's charge runs; for any other car
the limit caps the target, as before. The target is planned past the limit only while that raise can still come in
this plug-in (`raise_possible_max`, asked by the charger, which knows the plug-in and the car at it); once raised, the
car's own limit reads the target, and a raise that cannot come any more leaves the limit capping it.

* **Raise, once per plug-in.** Only for the car confirmed to be at this charger (`vehicle_charge_start.car_here`),
  while SpotNav runs the plan's charge for it, once its level (read or estimated) is within `RAISE_WITHIN_PCT` of
  its own limit. To the target, never above what the limit can be written to. A charge that does not come near the
  limit writes nothing. At most `RAISE_DAILY_CAP` raises in a car in a day, whatever the plug-ins. A car already
  that near its limit when a window opens is raised as soon as the window's charge starts. SpotNav calls no wake,
  but a vehicle integration may wake a sleeping car to deliver the write (Tesla's do). That is meant, and the docs
  say so (`docs/target-soc.md`): at its limit the car takes nothing until the limit is raised, nothing here reads
  whether a car is awake, and waiting for it to wake by itself would lose the window.
* **Put it back at the unplug.** The limit replaced is written again when the car of that plug-in is unplugged, when
  it is awake anyway. A write that fails, and a car first seen unplugged after a restart (it may be away and asleep),
  is put back at that car's next plug-in at a charger instead, once: SpotNav wakes nothing of its own.
* **Let go when someone else changes it.** A limit that reads anything but what SpotNav wrote, at two looks a minute
  apart, is the person's: nothing more is raised in this plug-in, and nothing is put back. Until the limit has read
  the value written once (`read_back_at`), a limit that still reads the value before the raise is a write that has
  not landed, not a person's change. That holds at the unplug too: such a raise stays owed, and is put back at the
  car's next plug-in if the limit reads the value written by then. If it still reads the value before the raise
  there, nothing landed and the record ends, nothing written.
* **Given up for the plan when it is never read back.** A raise stands for the plan (`raised_this_plug_in`) from
  the write on, before the limit reads it. When the limit has still not read the value written `UNREAD_FOR_S` after
  the write was asked (it reads nothing, or the value before), the raise no longer stands: the car's own limit caps
  the target again, so the plan does not wait for energy the car will not take. The record stays owed: a limit that
  reads the value later counts from then, and the unplug still puts it back.
* **The latest change wins.** The limit is raised only when the person's target was set after the car's own limit
  last changed. A limit changed later, in the car or its app, is the person's ceiling for the plug-in: the target is
  capped by it, as for a car whose limit SpotNav cannot write, until the person sets a target again. SpotNav keeps
  when the target was last set (`target_set_at`, `note_target_set`) and the limit as last seen with when it changed
  (`limit_seen`, `limit_changed_at`), in a record of their own (`DECISION_DOMAIN_VEHICLE_LIMIT_TIMES`). SpotNav's own raise and putting back are no change of the person's: a limit that
  reads what SpotNav wrote or replaced keeps the time it had. A change first seen when the limit is first read, or
  before either time is known, decides nothing: the raise is made as before.
* **A write that lands late counts.** A raise whose call timed out is not taken as made. Once the limit reads the
  value SpotNav asked for, in the same plug-in, it is (`async_look_for_change`): planned to, SpotNav's to stop at,
  and put back at the unplug. The look runs while a plan for the car is in force: a write that lands after the plan
  ended starts nothing, is counted at the first look of a later plan in the plug-in, and is put back at the unplug
  either way.

Every write goes through `vehicle_charge_limit.async_set_charge_limit` (the resolved entity, its range, the
interval per car). The record (`DECISION_DOMAIN_VEHICLE_LIMIT_RAISE`: the limit replaced, the value written, when,
the result, and the putting back) is stored before each call, so a restart repeats nothing, and it is what
diagnostics show.

Never an error: a write that fails, times out or cannot be made is logged and noted, and the charge goes on as it
would without it.
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from typing import Any, Final

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util

from ..runtime import domain_data
from . import vehicle_charge_limit as _limit
from .discovery_decisions import DECISION_DOMAIN_VEHICLE_LIMIT_RAISE, DECISION_DOMAIN_VEHICLE_LIMIT_TIMES
from .vehicle_discovery import select_option_percent, vehicle_charge_limit_entity_id

_LOGGER = logging.getLogger(__name__)

#: How close (percentage points) the car's level must come to its own limit before the limit is raised: a charge
#: that stays further below writes nothing to the car.
RAISE_WITHIN_PCT: Final = 5.0

#: At most this many raises in one car in `RAISE_DAY_S`: a connection that flaps (each a new plug-in) is no reason
#: for a pair of writes each time.
RAISE_DAILY_CAP: Final = 3
RAISE_DAY_S: Final = 24 * 3600.0

#: How long a write is waited for before it counts as timed out (the vehicle integration may reach the car first).
WRITE_TIMEOUT_S: Final = 2 * 60.0

#: How long after a write the limit may still read the value before it: a vehicle integration that reads the car
#: again only later is no person changing the limit.
SETTLE_S: Final = 5 * 60.0

#: How long a limit must go on reading another value before it is taken as a person's: one passing reading (a glitch
#: in the car's cloud) is not.
CHANGED_FOR_S: Final = 60.0

#: How long after the write a raise stands for the plan without the limit having read the value written: as long as
#: a limit that reads another value takes to be let go (`SETTLE_S`, then `CHANGED_FOR_S`). No scale of its own.
#: Counted, as those are, from when the write was asked (the record's `at`, stamped before the call), not from the
#: call's answer: a call that took its full `WRITE_TIMEOUT_S` leaves four of the six minutes.
UNREAD_FOR_S: Final = SETTLE_S + CHANGED_FOR_S

#: How far (percentage points) the limit may read from what was written and still be SpotNav's.
SAME_PCT: Final = 0.5

#: Results, as stored and shown in diagnostics.
RESULT_ASKED: Final = "asked"
RESULT_OK: Final = "ok"
RESULT_FAILED: Final = "failed"
RESULT_TIMEOUT: Final = "timeout"
RESULT_REFUSED: Final = "refused"  # the write could not be made (the range, the entity gone)
#: An unplug found after a restart, or one with the raise's write not landed yet: put back at the car's next plug-in.
PUT_BACK_PENDING: Final = "pending"
PUT_BACK_AFTER_CALL: Final = "after_call"  # unplugged while the raise's call was on its way: put back when it answers

#: Why a raise is not made now (not stored).
SKIP_NOT_WRITABLE: Final = "not_writable"
SKIP_NO_PLUG_IN: Final = "no_plug_in"
SKIP_SAME_PLUG_IN: Final = "same_plug_in"
SKIP_PUT_BACK_PENDING: Final = "put_back_pending"
SKIP_NOT_ABOVE: Final = "not_above"
SKIP_TOO_SOON: Final = "too_soon"
SKIP_BUSY: Final = "busy"
SKIP_DAILY_CAP: Final = "daily_cap"
#: The car's own limit was changed after the person's target was set: it caps the target (`limit_newer_than_target`).
SKIP_LIMIT_NEWER: Final = "limit_newer"

#: The errors a store write, or reading what is stored, can raise (`_note`'s own `RuntimeError` without a store).
_STORE_ERRORS: Final = (HomeAssistantError, OSError, RuntimeError, ValueError, TypeError)

_IN_FLIGHT: Final = "spotnav_vehicle_limit_raise_in_flight"
_CHANGED_SINCE: Final = "spotnav_vehicle_limit_raise_changed_since"
#: Per car, the limit as last seen and when it changed (ISO, or `None` when not known), ahead of the store's write.
_SEEN: Final = "spotnav_vehicle_limit_seen"
#: Per car, when the person's target was last set (ISO), ahead of the store's write.
_TARGET_SET: Final = "spotnav_vehicle_target_set_at"


def limit_raise_record(hass: HomeAssistant, vehicle_id: str) -> dict[str, Any] | None:
    """This car's record as stored, or `None`.

    `{"entry_id", "plug_in", "replaced", "written", "at", "result", "read_back_at", "calls", "active", "let_go",
    "put_back", "put_back_at"}`, each key once it was written. `active`: the raise's limit is not put back yet (and
    was not let go). `read_back_at`: when the car's limit first read the value written.
    """
    store = domain_data(hass).decision_store
    return None if store is None else store.confirmed_payload(DECISION_DOMAIN_VEHICLE_LIMIT_RAISE, vehicle_id)


async def _note(hass: HomeAssistant, vehicle_id: str, changes: dict[str, Any]) -> None:
    """Merge `changes` into the car's record. Raises when there is no store: nothing is sent that is not recorded."""
    store = domain_data(hass).decision_store
    if store is None:
        raise RuntimeError("no decision store")
    await store.async_confirm(
        DECISION_DOMAIN_VEHICLE_LIMIT_RAISE, vehicle_id, {**(limit_raise_record(hass, vehicle_id) or {}), **changes}
    )


def _put_back_owed(record: dict[str, Any] | None) -> bool:
    """Whether the record still owes the car its old limit."""
    return (
        record is not None
        and bool(record.get("active"))
        and not record.get("let_go")
        and record.get("result") in (RESULT_OK, RESULT_TIMEOUT, RESULT_ASKED)
        and isinstance(record.get("replaced"), (int, float))
    )


def _calls_today(record: dict[str, Any] | None, now: Any) -> list[str]:
    """The raises of the last `RAISE_DAY_S` as stored (`calls`, ISO instants)."""
    calls = [] if record is None else record.get("calls")
    if not isinstance(calls, list):
        return []
    kept = []
    for value in calls:
        at = dt_util.parse_datetime(value) if isinstance(value, str) else None
        if at is not None and at.tzinfo is not None and (now - at).total_seconds() < RAISE_DAY_S:
            kept.append(value)
    return kept


def _times(hass: HomeAssistant, vehicle_id: str) -> dict[str, Any]:
    """The car's target and limit times as stored (`DECISION_DOMAIN_VEHICLE_LIMIT_TIMES`), or an empty record."""
    store = domain_data(hass).decision_store
    payload = None if store is None else store.confirmed_payload(DECISION_DOMAIN_VEHICLE_LIMIT_TIMES, vehicle_id)
    return payload if isinstance(payload, dict) else {}


async def _async_note_times(hass: HomeAssistant, vehicle_id: str, changes: dict[str, Any]) -> None:
    store = domain_data(hass).decision_store
    if store is None:
        return
    try:
        await store.async_confirm(DECISION_DOMAIN_VEHICLE_LIMIT_TIMES, vehicle_id, {**_times(hass, vehicle_id), **changes})
    except _STORE_ERRORS as err:
        _LOGGER.debug("Noting the car's limit or target time failed: %s", type(err).__name__)


def _instant(value: object) -> Any:
    at = dt_util.parse_datetime(value) if isinstance(value, str) else None
    return at if at is not None and at.tzinfo is not None else None


def note_target_set(hass: HomeAssistant, vehicle_id: str) -> None:
    """The person set this car's target now (`vehicle_target.note_target`): stored with the car's record."""
    now = dt_util.utcnow().isoformat()
    hass.data.setdefault(_TARGET_SET, {})[vehicle_id] = now
    hass.add_job(_async_note_times, hass, vehicle_id, {"target_set_at": now})


def _target_set_at(hass: HomeAssistant, vehicle_id: str) -> Any:
    held = hass.data.get(_TARGET_SET, {}).get(vehicle_id)
    return _instant(held if held is not None else _times(hass, vehicle_id).get("target_set_at"))


def limit_changed_at(hass: HomeAssistant, vehicle_id: str) -> Any:
    """When the car's own limit was last changed by anyone but SpotNav, as far as SpotNav saw it, or `None` when not
    known. A new reading is noted here: the time is the limit entity's own last change (at most now; after a restart
    that is the restart, never earlier than the change), and SpotNav's own raise or putting back keeps the time it
    had. The first reading of a car's limit knows no time."""
    read = limit_reading(hass, vehicle_id)
    record = limit_raise_record(hass, vehicle_id) or {}
    seen = hass.data.setdefault(_SEEN, {}).get(vehicle_id)
    if seen is None:
        stored = _times(hass, vehicle_id).get("limit_seen")
        if isinstance(stored, list) and len(stored) == 2 and isinstance(stored[0], (int, float)) and not isinstance(
            stored[0], bool
        ):
            seen = (float(stored[0]), stored[1] if isinstance(stored[1], str) else None)
    if read is None:
        return None if seen is None else _instant(seen[1])
    if seen is not None and abs(seen[0] - read) <= SAME_PCT:
        return _instant(seen[1])
    own = record.get("at") is not None and any(
        isinstance(value, (int, float)) and not isinstance(value, bool) and abs(read - value) <= SAME_PCT
        for value in (record.get("written"), record.get("replaced"))
    )
    if seen is None:
        at = None
    elif own:
        at = seen[1]
    else:
        entity_id = vehicle_charge_limit_entity_id(hass, vehicle_id)
        state = None if entity_id is None else hass.states.get(entity_id)
        now = dt_util.utcnow()
        at = (now if state is None else min(now, state.last_changed)).isoformat()
    hass.data[_SEEN][vehicle_id] = (read, at)
    hass.add_job(_async_note_times, hass, vehicle_id, {"limit_seen": [read, at]})
    return _instant(at)


def limit_newer_than_target(hass: HomeAssistant, vehicle_id: str) -> bool:
    """Whether the car's own limit was changed after the person last set its target: the limit then caps the target
    (the latest change wins). `False` while either time is unknown."""
    changed = limit_changed_at(hass, vehicle_id)
    target_set = _target_set_at(hass, vehicle_id)
    return changed is not None and target_set is not None and changed > target_set


def limit_writable(hass: HomeAssistant, vehicle_id: str | None) -> bool:
    """Whether SpotNav can write this car's limit (and so raises it for a target above it)."""
    return bool(vehicle_id) and _limit.charge_limit_range(hass, vehicle_id) is not None


def raise_possible_max(hass: HomeAssistant, vehicle_id: str | None, plug_in: str | None) -> float | None:
    """The highest the car's limit can still be raised to in this plug-in (`charge_limit_range`'s top), or `None`
    when no raise can come: a limit SpotNav cannot write, no plug-in known, this plug-in's raise already made (its
    limit reads it then), let go or failed, the day's raises used up, or a limit changed after the person's target
    (`limit_newer_than_target`). The caller (the charger) has confirmed the car is at it."""
    if not vehicle_id or plug_in is None:
        return None
    span = _limit.charge_limit_range(hass, vehicle_id)
    if span is None:
        return None
    record = limit_raise_record(hass, vehicle_id)
    if record is not None and record.get("plug_in") == plug_in:
        return None
    if limit_newer_than_target(hass, vehicle_id):
        return None
    if len(_calls_today(record, dt_util.utcnow())) >= RAISE_DAILY_CAP:
        return None
    return span["max"]


def raised_this_plug_in(hass: HomeAssistant, vehicle_id: str | None, plug_in: str | None) -> float | None:
    """The limit SpotNav wrote to this car in this plug-in while it stands (asked or written, not let go), or `None`.
    The car's own limit may still read the old value until its integration reads the car again: the raise stands
    unread for `UNREAD_FOR_S` from the write, and after that only once the limit has read the value written
    (`read_back_at`). A limit that reads nothing, or never takes the write, is so given up, and counts again from
    the moment it does read it."""
    if not vehicle_id or plug_in is None:
        return None
    record = limit_raise_record(hass, vehicle_id)
    written = None if record is None else record.get("written")
    if (
        record is None
        or record.get("plug_in") != plug_in
        or not record.get("active")
        or record.get("let_go")
        or record.get("result") not in (RESULT_OK, RESULT_ASKED)
        or not isinstance(written, (int, float))
    ):
        return None
    if record.get("read_back_at") is None:
        at = dt_util.parse_datetime(record.get("at") or "")
        if at is None or at.tzinfo is None or (dt_util.utcnow() - at).total_seconds() >= UNREAD_FOR_S:
            return None
    return float(written)


def ceiling_for(
    limit_percent: float | None, target_percent: float | None, raise_max: float | None
) -> float | None:
    """The highest level a target is planned to: the car's own limit, or, for a target above it that SpotNav can
    still raise the limit to (`raise_max` not `None`), the target up to `raise_max`. Once raised, the car's own limit
    is that target, so a charge to it is one the car ends at its limit, as for any target at the limit."""
    if limit_percent is None or target_percent is None or raise_max is None:
        return limit_percent
    if target_percent <= math.floor(limit_percent):
        return limit_percent
    return max(limit_percent, min(float(target_percent), raise_max))


def raise_to_percent(hass: HomeAssistant, vehicle_id: str, span: dict[str, float], target_percent: float) -> float:
    """The limit written for `target_percent`: up to the range's top, the target rounded up to the range's steps, or,
    for a percent picker, its lowest option at or above it (a car never stops short of the target)."""
    value = min(float(target_percent), span["max"])
    entity_id = vehicle_charge_limit_entity_id(hass, vehicle_id)
    state = None if entity_id is None else hass.states.get(entity_id)
    if entity_id is not None and entity_id.startswith("select.") and state is not None:
        options = sorted(
            percent
            for option in state.attributes.get("options") or []
            if (percent := select_option_percent(option)) is not None and math.isfinite(percent)
        )
        fitting = [percent for percent in options if percent >= value - 1e-9]
        return fitting[0] if fitting else span["max"]
    step = span["step"]
    stepped = span["min"] + math.ceil((value - span["min"]) / step - 1e-9) * step
    return round(max(span["min"], min(span["max"], stepped)), 6)


def limit_reading(hass: HomeAssistant, vehicle_id: str) -> float | None:
    """The limit the car's limit entity reads now (no cache, no plausibility hold), or `None`."""
    entity_id = vehicle_charge_limit_entity_id(hass, vehicle_id)
    state = None if entity_id is None else hass.states.get(entity_id)
    if state is None:
        return None
    value = _limit._limit_percent(state)
    return value if value is not None and math.isfinite(value) else None


def _reads(hass: HomeAssistant, vehicle_id: str, percent: float) -> bool:
    """Whether the car's limit reads `percent` now, to within `SAME_PCT`."""
    read = limit_reading(hass, vehicle_id)
    return read is not None and abs(read - percent) <= SAME_PCT


def raise_wanted(level_percent: float | None, limit_percent: float | None, target_percent: float | None) -> bool:
    """Whether the level is near enough the car's limit, and the target above it, for the limit to be raised now."""
    if level_percent is None or limit_percent is None or target_percent is None:
        return False
    return target_percent > math.floor(limit_percent) and level_percent >= limit_percent - RAISE_WITHIN_PCT


def raise_skip_reason(
    hass: HomeAssistant, vehicle_id: str, plug_in: str | None, limit_percent: float, target_percent: float
) -> str | None:
    """Why the limit is not raised in this car now, or `None` when it may be."""
    span = _limit.charge_limit_range(hass, vehicle_id)
    if span is None:
        return SKIP_NOT_WRITABLE
    if plug_in is None:
        # Nothing names the plug-in, so nothing could keep a restart from raising it again.
        return SKIP_NO_PLUG_IN
    if vehicle_id in hass.data.setdefault(_IN_FLIGHT, set()):
        return SKIP_BUSY
    record = limit_raise_record(hass, vehicle_id)
    if record is not None and record.get("plug_in") == plug_in:
        return SKIP_SAME_PLUG_IN
    if record is not None and record.get("active"):
        return SKIP_PUT_BACK_PENDING
    if len(_calls_today(record, dt_util.utcnow())) >= RAISE_DAILY_CAP:
        return SKIP_DAILY_CAP
    if limit_newer_than_target(hass, vehicle_id):
        return SKIP_LIMIT_NEWER
    if raise_to_percent(hass, vehicle_id, span, target_percent) <= limit_percent + SAME_PCT:
        return SKIP_NOT_ABOVE
    if _limit.limiter_for(hass).retry_after_s(vehicle_id) is not None:
        return SKIP_TOO_SOON
    return None


async def _write(hass: HomeAssistant, vehicle_id: str, percent: float, *, wait_for_interval: bool = False) -> str:
    """One write of the limit, its result (never raises). `wait_for_interval`: a write within the interval of the
    last (a put-back right after the raise) waits it out rather than being refused."""
    retry_after_s = _limit.limiter_for(hass).retry_after_s(vehicle_id)
    if wait_for_interval and retry_after_s is not None:
        await asyncio.sleep(retry_after_s)
    try:
        async with asyncio.timeout(WRITE_TIMEOUT_S):
            await _limit.async_set_charge_limit(hass, vehicle_id, percent)
        return RESULT_OK
    except TimeoutError:
        return RESULT_TIMEOUT
    except (ValueError, _limit.VehicleChargeLimitLimited):
        return RESULT_REFUSED
    except Exception as err:  # noqa: BLE001 - another integration's service may raise anything; never ours to raise
        _LOGGER.info("Writing the car's charge limit failed: %s", type(err).__name__)
        return RESULT_FAILED


async def async_raise_limit(
    hass: HomeAssistant,
    vehicle_id: str,
    entry_id: str,
    plug_in: str | None,
    target_percent: float,
    limit_percent: float,
) -> str:
    """Raise the car's limit from `limit_percent` (its limit as the charger reads it, the value put back later) to
    `target_percent` when it may be (`raise_skip_reason`); return the result or the reason it was not. Never raises.
    The record is stored before the call."""
    reason = raise_skip_reason(hass, vehicle_id, plug_in, limit_percent, target_percent)
    if reason is not None:
        _LOGGER.debug("Not raising the car's charge limit: %s", reason)
        return reason
    span = _limit.charge_limit_range(hass, vehicle_id)
    assert span is not None
    percent = raise_to_percent(hass, vehicle_id, span, target_percent)
    store = domain_data(hass).decision_store
    if store is None:
        return RESULT_FAILED
    in_flight: set[str] = hass.data.setdefault(_IN_FLIGHT, set())
    in_flight.add(vehicle_id)
    now = dt_util.utcnow()
    try:
        # A new raise: the record of the one before (put back, or let go) is replaced whole.
        await store.async_confirm(
            DECISION_DOMAIN_VEHICLE_LIMIT_RAISE,
            vehicle_id,
            {
                "entry_id": entry_id,
                "plug_in": plug_in,
                "replaced": limit_percent,
                "written": percent,
                "at": now.isoformat(),
                "result": RESULT_ASKED,
                "calls": [*_calls_today(limit_raise_record(hass, vehicle_id), now), now.isoformat()],
                "active": True,
            },
        )
        _LOGGER.info(
            "The car's level nears its own limit of %.0f %% below the target: raising the limit to %.0f %% for this "
            "charge",
            limit_percent,
            percent,
        )
        result = await _write(hass, vehicle_id, percent)
        if result != RESULT_OK:
            _LOGGER.info("Raising the car's charge limit did not go out (%s)", result)
        # Not raised (refused, failed): nothing owed, and the car's own limit caps this plug-in's target again. A
        # call that timed out may still land: owed, and counted once the limit reads it (`async_look_for_change`).
        changes: dict[str, Any] = {"result": result, "active": result in (RESULT_OK, RESULT_TIMEOUT)}
        if result == RESULT_OK and _reads(hass, vehicle_id, percent):
            changes["read_back_at"] = dt_util.utcnow().isoformat()
        await _note(hass, vehicle_id, changes)
    except _STORE_ERRORS as err:
        _LOGGER.debug("Noting the raise of the car's charge limit failed: %s", type(err).__name__)
        result = RESULT_FAILED
    finally:
        in_flight.discard(vehicle_id)
    record = limit_raise_record(hass, vehicle_id)
    if record is not None and record.get("put_back") == PUT_BACK_AFTER_CALL:
        # The car was unplugged while the call was on its way: put back now, as the unplug would have.
        in_flight.add(vehicle_id)
        try:
            await _async_put_back_one(hass, vehicle_id, at_unplug=True)
        except _STORE_ERRORS as err:
            _LOGGER.debug("Putting the car's charge limit back failed: %s", type(err).__name__)
        finally:
            in_flight.discard(vehicle_id)
    return result


async def async_look_for_change(hass: HomeAssistant, vehicle_id: str, plug_in: str | None) -> bool:
    """One look at the limit of this plug-in's raise. Returns whether the raise was let go. Never raises.

    * **It reads the value SpotNav wrote:** the first time, the record says so (`read_back_at`), and a raise whose
      call timed out is made after all (`result` `ok`): it counts as raised in this plug-in from here on
      (`raised_this_plug_in`).
    * **It reads another value** (a person moved it in the car or its app) for `CHANGED_FOR_S`, once the write had
      `SETTLE_S` to be read back: the raise is let go. Until the limit has read the value written once, the value
      before the raise is not another value: the write has not landed (yet), and the raise stays owed.

    What tells SpotNav's own late write from a person setting the very same value in the car's app: nothing in the
    reading can. It is taken as SpotNav's when the record is this plug-in's, still owed and not let go, and the limit
    reads what SpotNav asked for; a limit that held any third value for a minute in between was let go for good.
    That errs on SpotNav's side: a person who sets the limit to exactly the target SpotNav was raising it to, in
    that plug-in, has it put back at the unplug, as the card said it would be. The other side would leave SpotNav's
    own late raise in the car after the unplug, and the charger on at the plan's end."""
    changed: dict[str, float] = hass.data.setdefault(_CHANGED_SINCE, {})
    record = limit_raise_record(hass, vehicle_id)
    written = None if record is None else record.get("written")
    if (
        not _put_back_owed(record)
        or record is None
        or record.get("plug_in") != plug_in
        or not isinstance(written, (int, float))
        or vehicle_id in hass.data.setdefault(_IN_FLIGHT, set())
    ):
        changed.pop(vehicle_id, None)
        return False
    read = limit_reading(hass, vehicle_id)
    read_back = record.get("read_back_at") is not None
    if read is not None and abs(read - written) <= SAME_PCT:
        changed.pop(vehicle_id, None)
        if not read_back:
            if record.get("result") == RESULT_TIMEOUT:
                _LOGGER.info("The car's charge limit reads the %.0f %% asked for after the call timed out", written)
            try:
                await _note(hass, vehicle_id, {"result": RESULT_OK, "read_back_at": dt_util.utcnow().isoformat()})
            except _STORE_ERRORS as err:
                _LOGGER.debug("Noting the car's limit read back failed: %s", type(err).__name__)
        return False
    at = dt_util.parse_datetime(record.get("at") or "")
    if at is None or (dt_util.utcnow() - at).total_seconds() < SETTLE_S:
        return False
    if read is None or (not read_back and abs(read - float(record["replaced"])) <= SAME_PCT):
        # Nothing read, or still the limit from before a write that never read back: no person's change.
        changed.pop(vehicle_id, None)
        return False
    first = changed.setdefault(vehicle_id, time.monotonic())
    if time.monotonic() - first < CHANGED_FOR_S:
        return False
    changed.pop(vehicle_id, None)
    _LOGGER.info("The car's charge limit was changed after SpotNav raised it: it is left as it is")
    try:
        await _note(hass, vehicle_id, {"let_go": True})
    except _STORE_ERRORS as err:
        _LOGGER.debug("Noting the car's changed limit failed: %s", type(err).__name__)
        return False
    return True


async def _async_put_back_one(hass: HomeAssistant, vehicle_id: str, *, at_unplug: bool) -> str | None:
    """Write the replaced limit back to one car, when it is still owed and the limit still reads what SpotNav
    wrote; the result, or `None` when nothing was written. Raises a store's errors.

    A limit that reads another value is the person's, and the raise is let go. Until the limit has read the value
    written once (`read_back_at`), the value before the raise is not another value: the write has not landed (yet),
    as in `async_look_for_change`. At the unplug (`at_unplug`) such a raise stays owed (`put_back` `pending`), so a
    write that lands after it is put back at the car's next plug-in, as an unplug found after a restart is. At that
    next plug-in a limit that still reads the value before the raise ends the record: nothing landed, nothing is
    written, and nothing is owed any more."""
    record = limit_raise_record(hass, vehicle_id)
    if record is None or not record.get("active"):
        return None
    if not _put_back_owed(record):
        # Let go, or never written: nothing to put back.
        await _note(hass, vehicle_id, {"active": False})
        return None
    read = limit_reading(hass, vehicle_id)
    written = record.get("written")
    replaced = float(record["replaced"])
    if read is not None and isinstance(written, (int, float)) and abs(read - written) > SAME_PCT:
        if record.get("read_back_at") is not None or abs(read - replaced) > SAME_PCT:
            # Changed by someone since: the limit is the person's.
            await _note(hass, vehicle_id, {"active": False, "let_go": True})
        elif at_unplug:
            # Never read back, and still the limit from before the raise: the write may yet land. Owed on.
            _LOGGER.info(
                "The car's charge limit never read the %.0f %% asked for: put back at its next plug-in if it reads "
                "it by then",
                written,
            )
            await _note(hass, vehicle_id, {"put_back": PUT_BACK_PENDING})
        else:
            # The next plug-in, and the write still has not landed: the car has its own limit, nothing is owed.
            await _note(hass, vehicle_id, {"active": False})
        return None
    replaced = float(record["replaced"])
    await _note(hass, vehicle_id, {"put_back": RESULT_ASKED, "put_back_at": dt_util.utcnow().isoformat()})
    result = await _write(hass, vehicle_id, replaced, wait_for_interval=True)
    if result == RESULT_OK:
        _LOGGER.info("Put the car's charge limit back to %.0f %%", replaced)
        await _note(hass, vehicle_id, {"put_back": result, "active": False})
    else:
        _LOGGER.info("Putting the car's charge limit back did not go out (%s); tried again at its next plug-in", result)
        await _note(hass, vehicle_id, {"put_back": result})
    return result


async def async_put_back_at_unplug(hass: HomeAssistant, entry_id: str, plug_in: str | None, *, seen: bool) -> None:
    """The plug-in `plug_in` at this charger ended: the limit raised in it is put back, to that car only. `seen`
    `False`: the unplug was only found after a restart, when the car may be away and asleep; nothing is written, it is
    put back at the car's next plug-in. Never raises."""
    store = domain_data(hass).decision_store
    if store is None or plug_in is None:
        return
    for vehicle_id in list(store.confirmed_ids(DECISION_DOMAIN_VEHICLE_LIMIT_RAISE)):
        record = limit_raise_record(hass, vehicle_id)
        if (
            record is None
            or not record.get("active")
            or record.get("entry_id") != entry_id
            or record.get("plug_in") != plug_in
        ):
            continue
        in_flight: set[str] = hass.data.setdefault(_IN_FLIGHT, set())
        if vehicle_id in in_flight:
            # The raise's call is on its way: it puts the limit back itself once it answers (`async_raise_limit`).
            try:
                await _note(hass, vehicle_id, {"put_back": PUT_BACK_AFTER_CALL})
            except _STORE_ERRORS as err:
                _LOGGER.debug("Noting the unplug for the car's limit failed: %s", type(err).__name__)
            continue
        in_flight.add(vehicle_id)
        try:
            if seen:
                await _async_put_back_one(hass, vehicle_id, at_unplug=True)
            elif _put_back_owed(record):
                await _note(hass, vehicle_id, {"put_back": PUT_BACK_PENDING})
            else:
                await _note(hass, vehicle_id, {"active": False})
        except _STORE_ERRORS as err:
            _LOGGER.debug("Putting the car's charge limit back failed: %s", type(err).__name__)
        finally:
            in_flight.discard(vehicle_id)


def put_back_due(hass: HomeAssistant, vehicle_id: str | None, plug_in: str | None) -> bool:
    """Whether this car, now plugged in at a charger, still owes the limit of an earlier plug-in."""
    if not vehicle_id or plug_in is None:
        return False
    record = limit_raise_record(hass, vehicle_id)
    return record is not None and bool(record.get("active")) and record.get("plug_in") != plug_in


async def async_put_back_at_plug_in(hass: HomeAssistant, vehicle_id: str) -> None:
    """A car that still owes the limit of an earlier plug-in is at a charger again (`put_back_due`): put it back
    now, once. Never raises."""
    in_flight: set[str] = hass.data.setdefault(_IN_FLIGHT, set())
    if vehicle_id in in_flight:
        return
    in_flight.add(vehicle_id)
    try:
        result = await _async_put_back_one(hass, vehicle_id, at_unplug=False)
        if result is not None and result != RESULT_OK:
            # Once at the plug-in: a car whose limit cannot be written back is left as it is.
            await _note(hass, vehicle_id, {"active": False})
    except _STORE_ERRORS as err:
        _LOGGER.debug("Putting the car's charge limit back failed: %s", type(err).__name__)
    finally:
        in_flight.discard(vehicle_id)


def limit_raise_diagnostics(hass: HomeAssistant) -> dict[str, Any]:
    """Every car's last raise of its own limit, by vehicle id, with whether the limit can be written now."""
    store = domain_data(hass).decision_store
    if store is None:
        return {}
    return {
        vehicle_id: {"last": limit_raise_record(hass, vehicle_id), "writable": limit_writable(hass, vehicle_id)}
        for vehicle_id in store.confirmed_ids(DECISION_DOMAIN_VEHICLE_LIMIT_RAISE)
    }
