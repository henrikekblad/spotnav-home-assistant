"""The stop's decisions (the shell: `execution/controller/stop.py`): whether a stop goes out, is that of one already on
its way, or has nothing to do; whether an automatic stop is deferred while the charge control cannot be read; whose
the stopped state is once it went out; what follows an automatic stop the charger did not execute; and whether a boost
of the charger's own is ended, by a stop or under a person's Stop (the shell of the last:
`execution/controller/person_hold.py`)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from ..const import EXECUTION_STOP_HELD_AT_FLOOR


def stop_settling(settle_since: datetime | None, now: datetime, settle_s: float) -> bool:
    """Whether a stop of ours went out less than `settle_s` ago and nothing has started the charge since
    (`settle_since` is cleared then): another stop now is the same off decision. A stop stamped after now (the
    system clock stepped back) has not settled yet: the shell counts it from now (`_stop_settling`)."""
    if settle_since is None:
        return False
    elapsed = (now - settle_since).total_seconds()
    return elapsed < settle_s


def stop_deferred(*, defer_unready: bool, stop_needed: bool, control_observation: bool | None) -> bool:
    """Whether an automatic decision's stop is not done (and owed) because it would send nothing only for the charge
    control not being readable yet (its integration has not loaded, right after a restart)."""
    return defer_unready and not stop_needed and control_observation is None


StopSend = Literal["send", "settled", "unfed", "nothing"]


@dataclass(frozen=True, slots=True)
class StopPlan:
    """What a stop does: `send` the command, take it for the one already on its way (`settled`), send nothing while
    the control reads something (`unfed`: the core still hears of a stop), or `nothing` at all. `start_on_its_way`: it
    also answers a start of ours not answered yet; `unobserved`: it sends nothing because the control says nothing,
    so the core keeps the owner."""

    send: StopSend
    start_on_its_way: bool
    unobserved: bool


def plan_stop(
    *,
    stop_needed: bool,
    urgent: bool,
    start_pending: bool,
    control_observation: bool | None,
    settling: bool,
) -> StopPlan:
    """The stop's route. Any stop also goes out while a start of ours is unanswered (the control still reads off, and
    the start would land after a stop that sent nothing): a person's, a safety stop (`urgent`), load balancing's pause,
    and an automatic decision's (a window's end, a re-arm outside the windows, a target), so a start that lands late
    never runs past it. A stop of an automatic decision while another settles sends nothing; an urgent one always goes
    out."""
    start_on_its_way = not stop_needed and start_pending
    needed = stop_needed or start_on_its_way
    unobserved = not needed and control_observation is None
    if needed and not urgent and settling:
        send: StopSend = "settled"
    elif needed:
        send = "send"
    elif control_observation is not None:
        send = "unfed"
    else:
        send = "nothing"
    return StopPlan(send, start_on_its_way, unobserved)


def ends_boost(*, resting: bool, boosting: bool, can_end: bool, since_last_s: float | None, settle_s: float) -> bool:
    """Whether a stop of a charger at rest in its own solar mode has a boost of the charger's own to end there (a
    zappi's manual, smart or timer boost in Eco+): the charger charges, from the grid, and the mode it rests in does
    not end that. Only where the charger can be told to end it with its mode left as it is (`can_end`: its profile
    names the service), and not again while the charger may not have reported the last one yet (`since_last_s`
    less than `settle_s`; a time after now, the clock stepped back, counts as none)."""
    if not (resting and boosting and can_end):
        return False
    return since_last_s is None or since_last_s < 0 or since_last_s >= settle_s


def ends_boost_under_stop(
    *,
    held_off_by_person: bool,
    start_pending: bool,
    ended_this_plug_in: bool,
    resting: bool,
    boosting: bool,
    can_end: bool,
    since_last_s: float | None,
    settle_s: float,
) -> bool:
    """Whether a boost of the charger's own that is seen while a person's Stop holds is ended now. On a charger that
    has learnt to rest the Stop leaves it in its own solar mode, and a boost that begins there afterwards (started at
    the charger, or by its timer) charges from the grid against the Stop. It is ended once, when it is first seen, as
    a stop ends one (`ends_boost`, with the same wait for the charger's next report after the last ending: a boost the
    person's Stop itself just ended may still read as one). Not a second time in that plug-in (`ended_this_plug_in`):
    a boost that begins after the one ending is the person's own word at the charger, and stays. Never while a start
    of ours is on its way (`start_pending`: the person's Start, which replaces their Stop)."""
    if not held_off_by_person or start_pending or ended_this_plug_in:
        return False
    return ends_boost(
        resting=resting, boosting=boosting, can_end=can_end, since_last_s=since_last_s, settle_s=settle_s
    )


def own_stop_after_send(*, by_person: bool, held_off_by_person: bool, span_pause: bool) -> bool | None:
    """Whose the stopped state is once a stop went out: SpotNav's own for its own decision, not when it holds the
    charger off for a person's Stop or pause; `None` for a person's stop (theirs, set before it went out)."""
    if by_person:
        return None
    return not (held_off_by_person or span_pause)


def ends_top_off(*, top_off_running: bool, balancing: bool) -> bool:
    """Whether a stop ends the top-off and the plan with it: any stop but load balancing's pause."""
    return top_off_running and not balancing


AutomaticNotDone = Literal["floor_retry", "retry", "nothing_left", "owed_only"]


@dataclass(frozen=True, slots=True)
class AutomaticStopNotDone:
    """What follows an automatic stop the charger did not execute (`told`), and whether it is owed until the charger is
    ready (`owe`) and tried again in `STOP_RETRY_S` (`retry`)."""

    told: AutomaticNotDone
    owe: bool
    retry: bool


def automatic_stop_not_done(code: str, *, ready: bool, charging: bool, control_on: bool) -> AutomaticStopNotDone:
    """An automatic stop not done (`code`): held at the charger's floor, it is tried again until the charger has a
    pause to give; not executed, it is owed while the charger is not ready, tried again while it is seen charging
    (`charging`, or the control read on), and needs nothing more when a ready charger is not seen charging."""
    if code == EXECUTION_STOP_HELD_AT_FLOOR:
        return AutomaticStopNotDone("floor_retry", owe=False, retry=True)
    if charging or control_on:
        return AutomaticStopNotDone("retry", owe=not ready, retry=True)
    if ready:
        return AutomaticStopNotDone("nothing_left", owe=False, retry=False)
    return AutomaticStopNotDone("owed_only", owe=True, retry=False)
