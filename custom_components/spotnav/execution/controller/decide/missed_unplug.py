"""Whether a charger that reports seldom missed an unplug: the plug moved to another car between two of its reports.

A zappi reports once a minute. A plug taken out of one car and put into the other within that minute never reads
"disconnected", so to SpotNav the plug was never out: the first car's plug-in goes on, with its session, its target,
a person's Stop and a charge limit raised for it. What gives the swap away is the charger's own per-session energy
register, which falls back to zero while its status still reads connected.

`ChargingController._on_session_register` watches that register at a charger whose profile says it falls back at a
plug-in only (`PlatformProfile.session_register_falls_at_plug_in_only`), and asks here. A missed unplug is then told as
an unplug followed at once by a plug-in (`Connection._tell_missed_unplug`): the charger's status reads "no car" for
one report, so everything that hangs on an unplug and on a plug-in follows as for ones the charger reported.

What else makes the register read zero, each ruled out here:

* **Nothing was charged.** A register that read zero, or next to it, has nothing to fall from: a swap with nothing
  charged since the plug-in is not seen by this signal.
* **No reading before it.** The first state after a start of Home Assistant, or the first after `unavailable` or
  `unknown` (the charger or its integration restarting, a cloud outage), has no reading before it: what the register
  did meanwhile was not seen, so a zero then says nothing.
* **The unplug the charger did report.** The register may fall in the very report that says "disconnected", and its
  entity may be written before the status is: so the fall is looked at only once that report has settled
  (`SETTLE_S`), and only when the charger read connected before it and still does, with no plug-in, unplug or gap
  in between.
* **The plug-in the charger did report.** Where the register keeps the last session's energy until the next car is
  plugged in, it falls in the very report that says "connected": a fall within `SETTLE_S` of the plug-in the
  charger reported is that plug-in's own.
* **A zero read once.** A read that returned zero and then the energy again was no new session: the register is read
  again once the report has settled, and must still read zero.

What cannot be told apart here, and is why the flag is per profile: a charger that also zeroes the register at a new
charge within one plug-in, or at a restart of its own that its integration reads through. Nothing here reads Home
Assistant or a clock.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

#: The made-up unplug's source (`core.events.Unplug.source`, `PlugIn.source`) and its name in the log: the charger's
#: per-session energy register fell back to zero while the charger read connected.
SIGNAL_SESSION_REGISTER: Final = "session_register"

#: The register read at least this before it fell: clearly a session's energy, not a rounding of none.
CHARGED_KWH: Final = 0.1
#: How long after the fall it is looked at: the other entities of the same report are written by then, and a plug-in
#: this soon before the fall came with the same report.
SETTLE_S: Final = 5.0
#: The unplug is taken to be no longer than this before the fall (`unplug_not_before`): a register whose integration
#: writes it only when it changes says nothing of when the charger last reported.
LOOK_BACK_S: Final = 120.0


#: What the log says a signal saw.
SIGNAL_TEXT: Final = {
    SIGNAL_SESSION_REGISTER: "its session's energy fell back to zero while it read connected",
}


@dataclass(frozen=True, slots=True)
class RegisterFall:
    """A fall of the register as it was seen, kept until its report has settled (`SETTLE_S`)."""

    #: When it fell, and when the register was last reported with the energy it fell from.
    at: datetime
    reported_before: datetime | None
    #: The last connection the charger stated before it.
    connected_before: bool | None
    #: From the plug-in the charger reported to the fall (`None`: it reported none).
    since_plug_in_s: float | None
    #: The controller's count of plug-ins and unplugs then: another one since is a connection that moved.
    generation: int


def register_kwh(text: str | None, unit: str | None) -> float | None:
    """A per-session energy register's state in kWh, or `None` when it says nothing: no state, `unavailable`,
    `unknown`, not a number, below zero, or in a unit that is neither `Wh` nor `kWh`."""
    if text is None or unit not in ("Wh", "kWh"):
        return None
    try:
        value = float(text)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    return value / 1000.0 if unit == "Wh" else value


def register_fell(before_kwh: float | None, now_kwh: float | None) -> bool:
    """Whether the register fell back to zero from one report to the next: it read at least `CHARGED_KWH` and reads
    zero now. A reading on either side that says nothing (`None`) is no fall, so neither is the first reading after
    a start of Home Assistant or after `unavailable`; nor is a register that only went down (a correction), or one
    that had counted next to nothing."""
    if before_kwh is None or now_kwh is None:
        return False
    return before_kwh >= CHARGED_KWH and now_kwh == 0.0


def missed_unplug(
    *,
    fell: bool,
    connected_before: bool | None,
    connected_now: bool | None,
    reads_zero_now: bool,
    since_plug_in_s: float | None,
    connection_moved: bool,
) -> str | None:
    """The signal of an unplug the charger never reported (`SIGNAL_SESSION_REGISTER`), or `None`. Asked `SETTLE_S`
    after the register fell (`fell`, `register_fell`).

    `connected_before`: the last connection the charger stated before the fall; `connected_now`: its own reading
    once the report has settled. Both must say a car is plugged in: an unplug the charger reports itself needs no
    making up, and a status that says nothing (`None`: a fault, the charger offline) proves no car is there.
    `reads_zero_now`: the register, read again now, still reads zero; one that reads its energy again, or says
    nothing, was a zero read once.
    `since_plug_in_s`: from the plug-in the charger reported to the fall (`None`: it reported none, the car was
    found connected at a restart); within `SETTLE_S`, also a time before it (the clock stepped back), the fall came
    with that plug-in. `connection_moved`: the charger reported a plug-in or an unplug, or said nothing for a while,
    between the fall and now.
    """
    if not fell or not reads_zero_now or connection_moved:
        return None
    if connected_before is not True or connected_now is not True:
        return None
    if since_plug_in_s is not None and since_plug_in_s < SETTLE_S:
        return None
    return SIGNAL_SESSION_REGISTER


def unplug_not_before(fell_at: datetime, reported_before: datetime | None) -> datetime:
    """The earliest the unplug the charger never reported can have been: when the register was last reported with
    the energy it fell from (the plug was still in the first car then), and never more than `LOOK_BACK_S` before the
    fall (`reported_before` `None`, long ago, or after the fall: the clock stepped back). What the cars report from
    then on says which car is plugged in now (`vehicles/identification.py`, `_recheck`)."""
    earliest = fell_at - timedelta(seconds=LOOK_BACK_S)
    if reported_before is None or reported_before > fell_at:
        return earliest
    return max(reported_before, earliest)
