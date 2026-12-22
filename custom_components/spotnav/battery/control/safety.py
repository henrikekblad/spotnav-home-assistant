"""What cannot be verified of a grid charge under the accepted HA-down risk, for the safety notices
(`notifications/safety.py`).

**The watch** (`BatteryControl.uncapped_charge`, kept in the gate's record): set while the executor runs a grid charge
with the acceptance in force (`_cap_rule` says `accepted`: the charge is not capped for the house). It then says, at
every step of the executor (`watch`) and whatever the executor's own state forgets, that what is being handed back
was that charge: a hand-back that is written again after the plant did not keep it (`restore_not_held`) runs with no
action, one whose write landed late too, and a restart or a person turning control off change nothing of it.

**The case** (`cases`), one occurrence (`group`), whose words only ever move from "contact lost" to "cannot stop":

* `battery_contact`: the hand-back is running and `RESTORE_TOLD_TRIES` of a role's writes were not taken (the battery
  or the meter went silent, which the executor hands back for after its own `SILENCE_GRACE_S`, or no longer answers);
  or the hand-back ended without every role read back (a command left alone because its role does not read, a role
  given up to someone else) and the battery has not read as not charging for `SILENCE_GRACE_S` since. Never for a
  grid charge that did not take (`_took`: only a part of its writes went out, never all it wants, and the battery
  never read as charging) while the battery reads as not charging on a fresh reading: no charge ran to lose contact
  over. Without a fresh reading it is told as any other.
* `battery_stop`: the executor is blocked with a restore given up (`restore_failed`) or one the plant did not keep
  (`restore_not_held`).

**It ends** when the hand-back was read back in full with nothing left watched (the executor's own `clean`, or its
`unblocked` once a role not kept reads as found), or when the executor holds nothing any more (a person reset the
block) and the battery reads as not charging. With control turned off or the acceptance withdrawn (no step follows the
watch then) it stands until the battery reads as not charging, read at each look: nothing says the charge stopped
before that. It also ends, said once in the log, when the battery entity it watched or the plant whose controls the
grid charge held is gone from Home Assistant's registries (removed or replaced): nothing is left to read or to tell
about. Nothing is told for one write not taken, or where the plant's own import limit guards the fuse. No notice can
be sent if Home Assistant itself stops.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from typing import Any

from homeassistant.helpers import entity_registry as er

from ...const import CONF_BATTERY_AGGREGATE_POWER_ENTITY
from ...core.parse import aware_instant
from ...notifications.safety import BATTERY_CASES, CASE_BATTERY_CONTACT, CASE_BATTERY_STOP, SafetyCase
from ..executor.const import SILENCE_GRACE_S
from ..gate import MIN_RATE_KW
from ..plan_model import ACTION_GRID_CHARGE
from .const import RESTORE_TOLD_TRIES

#: The occurrence both cases belong to (`SafetyCase.group`).
GROUP = "battery"
_STAGES = (None, CASE_BATTERY_CONTACT, CASE_BATTERY_STOP)
_STANDING = ("restore_failed", "restore_not_held")

_LOGGER = logging.getLogger(__name__)


def _texts(raw: Any) -> list[str] | None:
    return [item for item in raw if isinstance(item, str)] if isinstance(raw, list) else None


def read_watch(raw: Any) -> dict[str, Any] | None:
    """The kept watch, or `None` for none or one that cannot be read."""
    if not isinstance(raw, dict) or aware_instant(raw.get("since")) is None:
        return None
    stage = raw.get("stage")
    return {
        "since": raw["since"],
        "stage": stage if stage in _STAGES else None,
        "ended": raw.get("ended") if aware_instant(raw.get("ended")) is not None else None,
        "clean": raw.get("clean") is True,
        "quiet": raw.get("quiet") is True,
        "gave_up": raw.get("gave_up") is True,
        # Whether the grid charge took (`_took`); a watch kept before this was recorded counts as one that did.
        "took": raw.get("took") is not False,
        # The battery entity watched (entity id, domain, platform, unique id) and the plant's config entries.
        "battery": battery if (battery := _texts(raw.get("battery"))) is not None and len(battery) == 4 else None,
        "plant": _texts(raw.get("plant")) or [],
    }


def _watched(control: Any, executor: Any) -> tuple[list[str] | None, list[str]]:
    """Where the registries have the battery entity the watch reads and the plant whose controls the charge holds."""
    hass = getattr(control, "hass", None)
    site = getattr(control, "site", None)
    if hass is None or site is None:
        return None, []
    registry = er.async_get(hass)
    entity_id = site.config.get(CONF_BATTERY_AGGREGATE_POWER_ENTITY)
    entry = registry.async_get(entity_id) if isinstance(entity_id, str) else None
    battery = None if entry is None else [entry.entity_id, entry.domain, entry.platform, entry.unique_id]
    plant = sorted({
        held.config_entry_id for entity_id in executor.state.entities.values()
        if (held := registry.async_get(entity_id)) is not None and held.config_entry_id
    })
    return battery, plant


def _gone(control: Any, kept: dict[str, Any]) -> str | None:
    """What the watch rests on that is gone from the registries (the battery entity, or every config entry of the
    plant), or `None`."""
    hass = getattr(control, "hass", None)
    if hass is None:
        return None
    battery = kept.get("battery")
    if battery and er.async_get(hass).async_get_entity_id(battery[1], battery[2], battery[3]) is None:
        return battery[0]
    plant = kept.get("plant") or []
    if plant and all(hass.config_entries.async_get_entry(entry_id) is None for entry_id in plant):
        return "the plant"
    return None


def _released(control: Any, executor: Any, now: datetime) -> bool:
    """Control turned off, or the HA-down acceptance withdrawn: no step follows the watch any more."""
    return not getattr(control.options(), "enabled", True) or not _accepted(control, executor, now)


def _not_charging(control: Any) -> bool:
    """The battery reads as not charging now, on a fresh reading."""
    power, age = control._battery_power()  # noqa: SLF001
    return power is not None and age is not None and age < SILENCE_GRACE_S and power < MIN_RATE_KW


def _accepted(control: Any, executor: Any, now: datetime) -> bool:
    options = control.options()
    cap = control._charge_limits(now, options, phased=executor.control.phased)[0]  # noqa: SLF001
    return control._cap_rule(options, cap, False, None) == "accepted"  # noqa: SLF001


def _took(executor: Any, inputs: Any) -> bool:
    """Whether the grid charge may have started at this step: the battery reads as charging on a fresh reading, or
    every write the charge wants has been sent or reads as wanted (nothing it owes is still to be sent). Until then
    only a part of it was written, and nothing that starts it went out."""
    power, age = inputs.facts.power_kw, inputs.battery_age_s
    if power is not None and age is not None and age < SILENCE_GRACE_S and power >= MIN_RATE_KW:
        return True
    state = executor.state
    reads = getattr(inputs, "reads", None) or {}
    for name, wanted in state.target.items():
        if name in state.sent or name == state.pending or name in state.in_flight:
            continue
        try:
            role = executor.control.role(name)
        except KeyError:
            return True  # a role this version cannot judge: taken as sent
        if not executor._satisfied(role, wanted, reads.get(name), restoring=False):  # noqa: SLF001
            return False
    return True


def watch(control: Any, executor: Any, inputs: Any, events: Any) -> None:
    """One step of the battery's executor: set, follow or end the watch (see the module)."""
    state, now = executor.state, inputs.now
    kept = control.uncapped_charge
    if state.phase == "active" and state.action == ACTION_GRID_CHARGE:
        if _accepted(control, executor, now):
            battery, plant = _watched(control, executor)
            control.uncapped_charge = {
                "since": now.isoformat() if kept is None else kept["since"], "stage": None if kept is None else kept["stage"],
                "ended": None, "clean": False, "quiet": False, "gave_up": False,
                "took": (kept is not None and kept.get("took") is not False) or _took(executor, inputs),
                "battery": battery or (None if kept is None else kept.get("battery")),
                "plant": plant or ([] if kept is None else kept.get("plant") or []),
            }
        elif kept is not None and kept["stage"] is None:
            # The acceptance was taken back while it ran: the charge is capped for the house again.
            control.uncapped_charge = None
        return
    if kept is None:
        return
    kept = dict(kept)
    if state.phase == "restoring":
        # (A role given up to someone else, or a command left alone unread, is not written back.)
        kept["ended"], kept["clean"], kept["gave_up"] = None, False, kept["gave_up"] or bool(state.given_up)
    for event in events:
        kind = event.get("kind")
        if kind == "handed_back":
            # Read back in full: the executor's own `clean`, or all of it written back with only its watch left
            # (`settle`, `late`), which `cases` waits out, or every role read back and only the day's write cap
            # blocking what comes next (the executor's `clean` counts no block, but that one says nothing of the
            # hand-back). Whichever action's hand-back it is: one that replaced the grid charge ends the watch too.
            watched = bool(state.settle) or bool(state.late)
            capped = state.phase == "blocked" and state.blocked == "daily_write_cap"
            whole = (watched or capped) and not kept["gave_up"] and not state.given_up and (
                state.phase == "idle" or capped
            )
            kept["ended"], kept["clean"] = now.isoformat(), event.get("clean") is True or whole
        elif kind == "unblocked" and str(event.get("reason") or "").startswith("restore_not_held"):
            kept["ended"], kept["clean"] = now.isoformat(), True
    power, age = inputs.facts.power_kw, inputs.battery_age_s
    kept["quiet"] = power is not None and age is not None and age < SILENCE_GRACE_S and power < MIN_RATE_KW
    control.uncapped_charge = kept
    cases(control, now)


def cases(control: Any, now: datetime) -> list[SafetyCase] | None:
    """The battery's case now (`control`: the `BatteryControl`), from the watch and the executor's state; `None` (not
    judged) until the control has started: the watch is in its store, not read yet."""
    if not control._started:  # noqa: SLF001
        return None
    kept = control.uncapped_charge
    executor = control.executor
    if kept is None or executor is None:
        return []
    gone = _gone(control, kept)
    if gone is not None:
        _LOGGER.warning(
            "SpotNav battery control: %s, which the grid charge's safety notice watched, is gone from Home Assistant;"
            " the notice ends", gone,
        )
        control.uncapped_charge = None
        return []
    state = executor.state
    stage = kept["stage"]
    blocked = state.blocked or ""
    running = state.phase == "active" and state.action == ACTION_GRID_CHARGE
    if not running and _released(control, executor, now) and _not_charging(control):
        # No step follows the watch any more: it ends once the battery reads as not charging, and only then.
        control.uncapped_charge = None
        return []
    if running:
        found = None  # running and watched again
    elif state.phase == "blocked" and blocked.startswith(_STANDING):
        found = CASE_BATTERY_STOP
    elif not kept.get("took", True) and kept["quiet"]:
        # The grid charge never took (only a part of it was written, nothing that starts it went out) and the battery
        # reads as not charging on a fresh reading: no contact was lost over a running charge. Without a fresh
        # reading it is told as any other.
        found = None
    elif state.phase == "restoring":
        tried = any(attempts >= RESTORE_TOLD_TRIES for attempts, _at in state.retries.values())
        found = CASE_BATTERY_CONTACT if tried else None
    else:
        watched = bool(state.settle) or bool(state.late)
        if not watched and (kept["clean"] or (kept["quiet"] and not state.holds_snapshot)):
            control.uncapped_charge = None
            return []
        ended = aware_instant(kept["ended"])
        late = ended is not None and not kept["clean"] and now - ended >= timedelta(seconds=SILENCE_GRACE_S)
        # (While what was written back is still watched for holding, that watch gives the verdict.)
        found = CASE_BATTERY_CONTACT if late and not (watched and kept["clean"]) else None
    if _STAGES.index(found) > _STAGES.index(stage):
        stage = found
        control.uncapped_charge = {**kept, "stage": stage}
    return [] if stage is None else [SafetyCase(stage, group=GROUP)]


def stored(control: Any) -> dict[str, Any] | None:
    """The watch as kept in the gate's record."""
    kept = control.uncapped_charge
    return None if kept is None else dict(kept)


def failed(control: Any) -> None:
    """The watch could not be followed at a step: said once, never in the way of the step's writes."""
    control._look_failed("safety_watch")  # noqa: SLF001


def view(control: Any) -> list[dict[str, Any]]:
    """The battery's cases standing now, with the words the phones got (`SafetyNotice.view`)."""
    notice = getattr(control.site, "safety_notice", None)
    return [] if notice is None else notice.view(codes=BATTERY_CASES)
