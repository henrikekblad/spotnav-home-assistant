"""A charger's phase switching between one and three phases, as the charging controller keeps it.

Pure: no Home Assistant imports, every clock is passed in. The solar controller decides a switch
(`site/solar_surplus.py`); the charging controller carries it out through the adapter's `PhaseSwitch` and keeps
what follows here, per plug-in:

* `switched_phases`: 1 while the charger is forced to one phase by us, else `None` (on the phases it is wired for).
  It is what the charger's read-back confirmed, never what was only asked for: a switch to one phase counts once it
  is confirmed, a switch to three at once (three is the conservative answer for the sun's current and for the site's
  reckoning both).
* The settle window: for `SETTLE_S` after a switch was sent the charge may show nothing (the charger interrupts it
  itself), and nothing that would read that as the car ending the charge, a start that did not take, a phase
  measurement or a new phase decision acts on it (`settling`). A charger that then waits out a minimum pause of its
  own and says so (go-e) settles on for as long, up to `PAUSE_AFTER_SWITCH_S` after the switch (`pause_is_switch`).
* The pause around a switch (`pause_step`): a charger that switches live, under the car's current, and does not
  interrupt the charge for it by itself (`PhaseSwitch.pauses_itself`) has the charge stopped first, the switch sent
  once it reads not charging (or `PAUSE_STOP_WAIT_S` passed), and the charge started again `PAUSE_S` after the switch.
  Some cars do not take a switch under load (they fault, or stay paused); none minds a short stop and a new start.
  The whole of it counts as the switch's settle, and as one switch of the budget. A start again that does not take
  (no room on the fuse, a command that failed) is tried again every `PAUSE_START_RETRY_S` (`starting`, no settle)
  until it takes or something else ends the hold. A restart in the middle of it starts the charge again
  (`restored_pause`), never leaves it stopped.
* The confirmation: the read-back must show the new phases within `CONFIRM_S`. If it does not, switching is given
  up for this plug-in (`given_up`): the charge goes on, by the rules without switching, on whatever phases the
  read-back shows (unknown: three).
* The switch budget's count and the last switch, for the diagnostics and a rebuilt solar controller; all of it
  starts afresh with a new plug-in (`new_plug_in`), never on a passing reading of no car.

`switched_phases`, the count, the last switch and the give-up are stored with the charger's record (`to_store`,
`from_store`), so a restart knows the charger is forced to one phase; at the restore the read-back wins over the
stored value (`reconcile`).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal

#: For this long (seconds) after a switch the charge is settling: not charging is not the car ending it.
SETTLE_S: Final = 90.0
#: The read-back must show a switch within this long (seconds), or switching is given up for the plug-in.
CONFIRM_S: Final = 30.0
#: While the charger itself reports that it is switching (`PhaseSwitch.switching`), a wait on the settle looks again
#: after this long (seconds).
CHARGER_SWITCHING_RECHECK_S: Final = 10.0
#: For this long (seconds) after a switch of ours, the charger's own minimum pause (`PhaseSwitch.pausing`: go-e's
#: "not charging because of minimum pause duration", its `mcpd`, 120 s on some units against a default of 0)
#: is the switch's and settles too: the settle plus the longest pause reported, with a margin.
PAUSE_AFTER_SWITCH_S: Final = 300.0

#: A charge stopped for a switch (`pause_step` `stopping`) is waited for to read not charging this long (seconds) at
#: most: Peblar's and Lektrico's integrations poll every 10 s or so, so this is three of their reports. Still charging
#: after it, the switch is not sent and the charge goes on as it is.
PAUSE_STOP_WAIT_S: Final = 30.0
#: How often (seconds) the charge stopped for a switch is looked at while it is waited for.
PAUSE_POLL_S: Final = 3.0
#: After the switch the charge stays stopped this long (seconds) before it is started again: the car's onboard charger
#: sees a whole charge end and a new one begin on the new phases, rather than its phases changing under it. A minute
#: is long enough for an onboard charger to power down and wake again (a go-e's own minimum pause, `mcpd`, is set
#: from 0 to 120 s), and short against the sun's decisions: the stop delay and the up delay run for minutes, and
#: switches are `MIN_BETWEEN_S` (15 min) apart, so the pause never meets the next one.
PAUSE_S: Final = 60.0

#: A start again after the pause that did not take is tried again this often (seconds), until it takes or the hold
#: ends. A start spends none of a charger's pauses (Peblar counts its stops only).
PAUSE_START_RETRY_S: Final = 30.0

#: The key the charger's record keeps this under (only while there is something to keep).
STORE_KEY: Final = "phase_switching"


def _parse_aware(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


@dataclass(slots=True)
class PhaseSwitchState:
    """One charger's phase switching, per plug-in (module docstring)."""

    switched_phases: Literal[1] | None = None
    switches: int = 0
    last_switch_at: datetime | None = None
    given_up: bool = False
    #: Switches given up since this controller started (diagnostics only, in memory).
    given_up_count: int = 0
    #: Since when a switch settles (in memory: a restart does not wait it out).
    sent_at: datetime | None = None
    #: The phases a switch on its way asked for, and by when the read-back must show them (in memory).
    confirming: Literal[1, 3] | None = None
    confirm_by: datetime | None = None
    #: The pause around a switch (module docstring): `stopping` from the charge's stop until the switch goes out,
    #: `pausing` from the switch until the charge is started again, `starting` while a start again that did not take
    #: is tried again; `None` when none runs. Stored, so a restart starts the charge again.
    pause_step: Literal["stopping", "pausing", "starting"] | None = None
    #: The phases the pause switches to.
    pause_phases: Literal[1, 3] | None = None
    #: The end of the step: the stop's wait (`PAUSE_STOP_WAIT_S`), the start again (`PAUSE_S`), or its next try
    #: (`PAUSE_START_RETRY_S`).
    pause_until: datetime | None = None
    #: Load balancing stopped the charge too while the pause ran: its regulator gives it back, not the pause's end.
    pause_to_balancing: bool = False

    def settling(self, now: datetime) -> bool:
        """Whether a switch sent less than `SETTLE_S` ago settles, or a pause around a switch runs (bounded: until
        `SETTLE_S` past its step's end, should nothing end it)."""
        if self.sent_at is not None and now < self.sent_at + timedelta(seconds=SETTLE_S):
            return True
        return self._pause_settles(now)

    def _pause_settles(self, now: datetime) -> bool:
        return (
            self.pause_step in ("stopping", "pausing")
            and self.pause_until is not None
            and now < self.pause_until + timedelta(seconds=SETTLE_S)
        )

    @property
    def pause_running(self) -> bool:
        """Whether a pause around a switch runs: the charge is stopped for it (not a start again that is being tried
        again, which waits for room as any charge load balancing holds back)."""
        return self.pause_step in ("stopping", "pausing")

    @property
    def start_owed(self) -> bool:
        """Whether a start again after the pause did not take and is tried again (`starting`)."""
        return self.pause_step == "starting"

    def starting(self, now: datetime, *, first: bool) -> None:
        """The start again goes out (`first`: the pause's end, which settles from now as a switch does), or did not
        take and is tried again in `PAUSE_START_RETRY_S`. No settle runs for the tries: load balancing's regulator may
        give the charge back meanwhile too."""
        if first:
            self.sent_at = now
        self.pause_step = "starting"
        self.pause_until = now + timedelta(seconds=PAUSE_START_RETRY_S)

    def begin_pause(self, phases: Literal[1, 3], now: datetime) -> None:
        """The charge was stopped for a switch to `phases`: the stop is waited for, and it is one switch of the
        budget (counted now, the switch itself is not counted again). Up to three, it is reckoned on three at once."""
        self.pause_step = "stopping"
        self.pause_phases = phases
        if phases == 3:
            # Three from now, as at a switch sent: the start again must never find the charge reckoned on one phase.
            self.switched_phases = None
        self.pause_until = now + timedelta(seconds=PAUSE_STOP_WAIT_S)
        self.pause_to_balancing = False
        self.switches += 1
        self.last_switch_at = now

    def pause_after_switch(self, now: datetime) -> None:
        """The switch went out (or was not sent): the charge is started again in `PAUSE_S`."""
        self.pause_step = "pausing"
        self.pause_until = now + timedelta(seconds=PAUSE_S)

    def end_pause(self, now: datetime, *, resumed: bool) -> None:
        """The pause is over: `resumed` when the charge is started again now, which settles from now as a switch
        does (the car takes a moment to draw again)."""
        self.pause_step = None
        self.pause_phases = None
        self.pause_until = None
        self.pause_to_balancing = False
        if resumed:
            self.sent_at = now

    def restored_pause(self, now: datetime) -> float | None:
        """After a restart in the middle of a pause: the charge is started again at the pause's end, at the latest
        `PAUSE_S` from now (a stored end further ahead is a clock that stepped). A stop still waited for may not have
        had its switch sent: it is not sent now, the sun decides again. Returns the seconds to wait, `None` when no
        pause ran."""
        if self.pause_step is None:
            return None
        until = self.pause_until
        latest = now + timedelta(seconds=PAUSE_S)
        if self.pause_step in ("stopping", "starting") or until is None or until > latest:
            until = now if self.pause_step in ("stopping", "starting") else latest
        self.pause_step = "pausing"
        self.pause_until = max(until, now)
        return (self.pause_until - now).total_seconds()

    def pause_is_switch(self, now: datetime) -> bool:
        """Whether a pause the charger itself reports (`PhaseSwitch.pausing`) belongs to a switch of ours: one sent
        less than `PAUSE_AFTER_SWITCH_S` ago."""
        return self.sent_at is not None and now < self.sent_at + timedelta(seconds=PAUSE_AFTER_SWITCH_S)

    def settle_left_s(self, now: datetime) -> float:
        """How long (seconds) the settle still runs, 0 when it does not. While a pause runs, until its step's end:
        it is looked at again then."""
        left = 0.0
        if self.sent_at is not None:
            left = max(0.0, (self.sent_at + timedelta(seconds=SETTLE_S) - now).total_seconds())
        if self._pause_settles(now) and self.pause_until is not None:
            left = max(left, (self.pause_until - now).total_seconds(), 1.0)
        return left

    def sent(self, phases: Literal[1, 3], now: datetime, *, counted: bool) -> None:
        """A switch to `phases` went out: it settles and waits for its confirmation. `counted` against the budget."""
        self.sent_at = now
        self.confirming = phases
        self.confirm_by = now + timedelta(seconds=CONFIRM_S)
        if phases == 3:
            # Three at once, before the read-back: the conservative reckoning for the sun's current and the site's.
            self.switched_phases = None
        if counted:
            self.switches += 1
            self.last_switch_at = now

    def counted_attempt(self, now: datetime) -> None:
        """A decided switch that did not go out: it spends the budget all the same."""
        self.switches += 1
        self.last_switch_at = now

    def confirm(self, read_back: int | None, now: datetime) -> Literal["confirmed", "given_up"] | None:
        """Look at the read-back for a switch on its way: `confirmed` once it shows the phases asked for, `given_up`
        once `CONFIRM_S` passed without (`give_up`), `None` while waiting or with nothing on its way."""
        target = self.confirming
        if target is None:
            return None
        if read_back == target:
            self.switched_phases = 1 if target == 1 else None
            self.confirming = None
            self.confirm_by = None
            return "confirmed"
        if self.confirm_by is not None and now >= self.confirm_by:
            self.give_up(read_back)
            return "given_up"
        return None

    def give_up(self, read_back: int | None) -> None:
        """Switching is over for this plug-in: the charge is on what the read-back shows (unknown: three)."""
        if not self.given_up:
            # One give-up per plug-in: setting three back after it does not count again.
            self.given_up_count += 1
        self.given_up = True
        self.confirming = None
        self.confirm_by = None
        self.switched_phases = 1 if read_back == 1 else None

    def reconcile(self, read_back: int | None) -> bool:
        """The read-back wins over what is kept, while no switch is on its way and it says 1 or 3. Returns whether
        `switched_phases` changed."""
        if self.confirming is not None or read_back not in (1, 3):
            return False
        switched: Literal[1] | None = 1 if read_back == 1 else None
        if switched == self.switched_phases:
            return False
        self.switched_phases = switched
        return True

    def new_plug_in(self) -> None:
        """A new plug-in (or an unplug): the whole budget again, and switching no longer given up. What the charger
        is set to stays: nothing is sent at an unplug, so a charger forced to one phase is still forced."""
        self.switches = 0
        self.last_switch_at = None
        self.given_up = False

    def facts(self, now: datetime, *, allowed: bool) -> dict[str, Any]:
        """For the diagnostics."""
        return {
            "allowed": allowed,
            "switched_phases": self.switched_phases,
            "switches_this_plug_in": self.switches,
            "last_switch_at": None if self.last_switch_at is None else self.last_switch_at.isoformat(),
            "settling": self.settling(now),
            "given_up": self.given_up,
            "given_up_count": self.given_up_count,
            "pause_step": self.pause_step,
            "pause_phases": self.pause_phases,
            "pause_until": None if self.pause_until is None else self.pause_until.isoformat(),
        }

    def to_store(self) -> dict[str, Any] | None:
        """What the charger's record keeps, `None` when there is nothing to keep (a charger that never switched)."""
        if self.switched_phases is None and self.switches == 0 and not self.given_up and self.pause_step is None:
            return None
        record: dict[str, Any] = {
            "switched_phases": self.switched_phases,
            "switches": self.switches,
            "last_switch_at": None if self.last_switch_at is None else self.last_switch_at.isoformat(),
            "given_up": self.given_up,
        }
        if self.pause_step is not None:
            record["pause"] = {
                "step": self.pause_step,
                "phases": self.pause_phases,
                "until": None if self.pause_until is None else self.pause_until.isoformat(),
            }
        return record

    @classmethod
    def from_store(cls, record: Any) -> PhaseSwitchState:
        """Read back what `to_store` kept; storage is untrusted, so a field of the wrong kind reads as absent."""
        if not isinstance(record, dict):
            return cls()
        switches = record.get("switches")
        pause = record.get("pause")
        step = pause.get("step") if isinstance(pause, dict) else None
        phases = pause.get("phases") if isinstance(pause, dict) else None
        running = step in ("stopping", "pausing", "starting")
        return cls(
            switched_phases=1 if record.get("switched_phases") == 1 else None,
            switches=switches if isinstance(switches, int) and not isinstance(switches, bool) and switches > 0 else 0,
            last_switch_at=_parse_aware(record.get("last_switch_at")),
            given_up=record.get("given_up") is True,
            pause_step=step if running else None,  # type: ignore[arg-type]
            pause_phases=phases if running and phases in (1, 3) else None,  # type: ignore[arg-type]
            pause_until=_parse_aware(pause.get("until")) if running and isinstance(pause, dict) else None,
        )
