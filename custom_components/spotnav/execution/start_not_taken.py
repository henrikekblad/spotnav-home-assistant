"""A start the car did not take: the card says so, once it is clear, until the car charges or is unplugged.

Pure: no Home Assistant imports, the clock is passed in. A charger can take a Start and the car still never draw: a Zaptec
whose charge was ended with its final stop reads `connected_finished`, takes `resume_charging`, and the car (or the
charger) never begins again; Zaptec then takes its charge switch away, so every later start of the night is not sent at
all (`not_executed`). Nothing else told the person: the start's result is only in the command log.

The watch says the start was not taken (`StartNotTakenWatch.since`) when, in this plug-in:

* a start SpotNav sent went out and the charger has not been seen charging for `NOT_TAKEN_AFTER_S` since, with no stop
  of SpotNav's after it; or
* a start could not be sent because the charge control was unavailable while the charger's own status said the charge
  was finished (`control_at_rest` with a finished charge): the charger takes no start then.

It is forgotten the moment the charger is seen charging, the car is unplugged, a stop of SpotNav's or a person's goes
out, or another start goes out (which is watched afresh). The caller leaves it unsaid where another line says why the car
takes nothing (the charger's own hold, its enable switch off, the car refusing the offered current, load balancing's
pause, the car ending the charge by itself). Not kept over a restart: a restart watches the next start.

What the person can do is in the card's sentence: check the car's own charge timer or schedule, or unplug and plug in
again, which ends a charger's finished state.
"""

from __future__ import annotations

from datetime import datetime
from typing import Final

#: How long (s) a start that went out may go without the charger charging before it counts as not taken: past a cloud
#: charger's slow report and a car that wakes slowly (a Zaptec reports through its cloud every minute or so).
NOT_TAKEN_AFTER_S: Final = 600.0


class StartNotTakenWatch:
    """One charger's watch (see the module)."""

    def __init__(self) -> None:
        #: When the start being watched went out, `None` with none watched.
        self._sent_at: datetime | None = None
        #: When a start could not be sent to a finished charger, `None` when none.
        self._refused_at: datetime | None = None

    def note_start(self, at: datetime, *, executed: bool, finished_at_rest: bool) -> None:
        """A start was asked of the charger at `at`: `executed` it went out (watched afresh), else it could not be sent,
        which counts only where the charger's control was away while its status said the charge was finished."""
        if executed:
            self._sent_at = at
            self._refused_at = None
        elif finished_at_rest:
            if self._refused_at is None:
                self._refused_at = at
        # Any other start not sent (the charger offline, still loading) is the charger's own fault line's.

    def note_stop(self) -> None:
        """A stop went out, SpotNav's or a person's: no start is being waited on."""
        self.reset()

    def observe(self, *, charging: bool, connected: bool | None) -> None:
        """What the charger reports: charging, or the car unplugged, ends the watch."""
        if charging or connected is False:
            self.reset()

    def reset(self) -> None:
        self._sent_at = None
        self._refused_at = None

    def since(self, now: datetime, *, charging: bool, connected: bool | None) -> datetime | None:
        """When the start that was not taken was asked, or `None`: nothing to say now (no car known to be plugged in,
        the charger charging, or a start that went out less than `NOT_TAKEN_AFTER_S` ago)."""
        if charging or connected is not True:
            return None
        if self._refused_at is not None:
            return self._refused_at if self._sent_at is None else min(self._sent_at, self._refused_at)
        sent = self._sent_at
        if sent is not None and (now - sent).total_seconds() >= NOT_TAKEN_AFTER_S:
            return sent
        return None
