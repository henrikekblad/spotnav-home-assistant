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
  given up to someone else) and the battery has not read as not charging for `SILENCE_GRACE_S` since.
* `battery_stop`: the executor is blocked with a restore given up (`restore_failed`) or one the plant did not keep
  (`restore_not_held`).

**It ends** when the hand-back was read back in full with nothing left watched (the executor's own `clean`, or its
`unblocked` once a role not kept reads as found), or when the executor holds nothing any more (a person reset the
block) and the battery reads as not charging. Nothing is told for one write not taken, or where the plant's own import
limit guards the fuse. No notice can be sent if Home Assistant itself stops.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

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
    }


def _accepted(control: Any, executor: Any, now: datetime) -> bool:
    options = control.options()
    cap = control._charge_limits(now, options, phased=executor.control.phased)[0]  # noqa: SLF001
    return control._cap_rule(options, cap, False, None) == "accepted"  # noqa: SLF001


def watch(control: Any, executor: Any, inputs: Any, events: Any) -> None:
    """One step of the battery's executor: set, follow or end the watch (see the module)."""
    state, now = executor.state, inputs.now
    kept = control.uncapped_charge
    if state.phase == "active" and state.action == ACTION_GRID_CHARGE:
        if _accepted(control, executor, now):
            control.uncapped_charge = {
                "since": now.isoformat() if kept is None else kept["since"], "stage": None if kept is None else kept["stage"],
                "ended": None, "clean": False, "quiet": False, "gave_up": False,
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
    state = executor.state
    stage = kept["stage"]
    blocked = state.blocked or ""
    if state.phase == "active" and state.action == ACTION_GRID_CHARGE:
        found = None  # running and watched again
    elif state.phase == "blocked" and blocked.startswith(_STANDING):
        found = CASE_BATTERY_STOP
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
