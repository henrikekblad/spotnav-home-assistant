"""Whether a charger refused a start out of its stop option, for a charger that may learn to rest.

A zappi whose operator authorises each session (OCPP, a PIN or a charge card at the charger) ends that session on
Stopped, and takes no command out of it: the mode a command selected reads Stopped again at the charger's next
report. `ChargingController._look_at_stop_exit` watches each start it sends to a charger that read its stop option,
and asks here what became of it. Refused `STOP_EXIT_REFUSALS` times in a row, the charger has learnt to rest
(`StartStopPath.learn_rest`): from then on SpotNav's stops put it in its own solar mode instead.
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

REFUSED: Final = "refused"
TAKEN: Final = "taken"
VOID: Final = "void"


def judge(
    *, elapsed_s: float, at_stop: bool | None, charging: bool, stopped_since: bool, connected: bool | None
) -> str | None:
    """What became of a start sent `elapsed_s` ago to a charger that read its stop option, or `None` while nothing
    says yet.

    `VOID` (nothing is learnt from it): a stop of SpotNav's went out since (`stopped_since`), the car is unplugged, or
    the watch has run its time. `TAKEN`: the charger charges, or still reads off its stop option after
    `STOP_EXIT_TAKEN_S`. `REFUSED`: it reads its stop option again (`at_stop`; `None` while the control cannot be
    read, which says nothing), no sooner than `STOP_EXIT_SETTLE_S` after the command.
    """
    if stopped_since or connected is False or elapsed_s > STOP_EXIT_WATCH_S:
        return VOID
    if charging:
        return TAKEN
    if at_stop is None:
        return None
    if at_stop:
        return REFUSED if elapsed_s >= STOP_EXIT_SETTLE_S else None
    return TAKEN if elapsed_s >= STOP_EXIT_TAKEN_S else None
