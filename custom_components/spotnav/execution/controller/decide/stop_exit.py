"""Whether a charger refused a start out of its stop option, for a charger that may learn to rest.

A zappi whose operator authorises each session (OCPP, a PIN or a charge card at the charger) ends that session on
Stopped, and takes no command out of it: the mode a command selected reads Stopped again at the charger's next
report. `ChargingController._look_at_stop_exit` watches each start it sends to a charger that read its stop option,
and asks here what became of it. Refused `STOP_EXIT_REFUSALS` times in a row, the charger has learnt to rest
(`StartStopPath.learn_rest`): from then on SpotNav's stops put it in its own solar mode instead. A later start out
of its stop option that it takes unlearns that (`StartStopPath.forget_rest`): what was read as refusals was something
else (Stopped chosen twice in the charger's own app, commands its cloud dropped), or the charger needs no
authorisation any more. That takes `STOP_EXIT_TAKEN_STARTS` such starts in a row, none of them sent just after a
plug-in (`counts_as_taken`): a person who releases the charger at the charger (the PIN, a charge card) within its
report interval after a start of SpotNav's makes that start read as taken, and that happens at a plug-in above all.
"""

from __future__ import annotations

from typing import Final

#: A read this soon after the command may be the state from before it.
STOP_EXIT_SETTLE_S: Final = 5.0
#: Still off its stop option this long after the command, the charger took it: past the integration's own polls, so no
#: longer the select's own echo of what was asked.
STOP_EXIT_TAKEN_S: Final = 180.0
#: A start is watched no longer than this: a stop option read later is somebody else's doing.
STOP_EXIT_WATCH_S: Final = 600.0
#: Refusals in a row before the charger has learnt to rest. One alone may be a command the cloud dropped, or a person
#: choosing the stop in the charger's own app within that minute; the retries that exist bring the second.
STOP_EXIT_REFUSALS: Final = 2
#: Two refusals count as in a row only this close together: the retries of one failed start come within minutes, and
#: a stop somebody chose at the charger on another day is no part of it.
STOP_EXIT_ROW_S: Final = 1800.0

#: Starts taken in a row before a charger that has learnt to rest unlearns it, as refusals teach it: one alone may
#: be the person releasing the charger at the charger within its report interval after the command.
STOP_EXIT_TAKEN_STARTS: Final = 2
#: A start sent this soon after a plug-in does not count as taken: the person stands at the charger then and
#: releases it there, so a charger that leaves its stop says nothing about the command.
STOP_EXIT_PLUG_IN_S: Final = 900.0

REFUSED: Final = "refused"
TAKEN: Final = "taken"
VOID: Final = "void"


def judge(
    *,
    elapsed_s: float,
    at_stop: bool | None,
    left_stop: bool,
    charging: bool,
    stopped_since: bool,
    connected: bool | None,
) -> str | None:
    """What became of a start sent `elapsed_s` ago to a charger that read its stop option, or `None` while nothing
    says yet.

    `VOID` (nothing is learnt from it): a stop of SpotNav's went out since (`stopped_since`), the car is unplugged, or
    the watch has run its time. `TAKEN`: the charger charges, or still reads off its stop option after
    `STOP_EXIT_TAKEN_S`. `REFUSED`: the control showed the mode that was asked for and then reads its stop option
    again (`left_stop`, then `at_stop`; `None` while the control cannot be read, which says nothing), no sooner than
    `STOP_EXIT_SETTLE_S` after the command. A control that never left its stop option says nothing either way: an
    integration that shows a new mode only at its next poll reads so for a start the charger took as well.
    """
    if stopped_since or connected is False or elapsed_s > STOP_EXIT_WATCH_S:
        return VOID
    if charging:
        return TAKEN
    if at_stop is None:
        return None
    if at_stop:
        return REFUSED if left_stop and elapsed_s >= STOP_EXIT_SETTLE_S else None
    return TAKEN if elapsed_s >= STOP_EXIT_TAKEN_S else None


def refusals_in_a_row(count: int, since_last_s: float | None) -> int:
    """The count a new refusal brings: one more than before when the one before it is at most `STOP_EXIT_ROW_S` old,
    else the first of a new row (`since_last_s` is `None` when there was none)."""
    if count <= 0 or since_last_s is None or since_last_s > STOP_EXIT_ROW_S:
        return 1
    return count + 1


def counts_as_taken(since_plug_in_s: float | None) -> bool:
    """Whether a start the charger took out of its stop option counts toward unlearning the rest: not one sent within
    `STOP_EXIT_PLUG_IN_S` of the plug-in (`since_plug_in_s` at the command; `None` where no plug-in was seen, which
    counts, and a time before the plug-in, the clock stepped back, does not)."""
    return since_plug_in_s is None or since_plug_in_s >= STOP_EXIT_PLUG_IN_S
