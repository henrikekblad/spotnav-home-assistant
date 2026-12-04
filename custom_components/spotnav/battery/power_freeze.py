"""A home battery's power reading that keeps reporting the same value while SpotNav's command to the battery moved:
frozen, so stale.

The battery's reading is fresh by its report age (`control.exec_inputs.Inputs._battery_power`: a value re-reported
unchanged counts), so a link that re-serves a cached value would be taken as the battery's power for as long as it
lasts. The battery moves when SpotNav writes to it, which tells the two apart, as the grid meter's rule does with
SpotNav's own loads (`site/meter_freeze.py`, its thresholds).

**Frozen** when, since the reading last changed (`last_updated`, which an unchanged re-report leaves alone),

* SpotNav's command changed: a grid charge's rate (+) or a sale's (-) that the executor runs and the plant read back
  (`BatteryCommand`); a hold, the house's discharge and the plant's own mode name no power and give no judgement;
* that command asks the battery for at least `STEP_W` more or less than its reading showed (the move expected), the
  command first bounded by what the battery can take or give (`BatteryCommand.limit_kw`): a command the battery
  already runs at, or one beyond its limit that it already runs at its limit, expects no move;
* the battery is not at the end it is asked to move towards: charging with its level below `CEILING_PCT`, or
  selling with its level above its floor (`floor_pct`, else `FLOOR_PCT`) by `LEVEL_MARGIN_PCT`; a level not known
  gives no judgement;
* that lasted `MIN_S`, and Home Assistant heard from the reading `MIN_REPORTS` times after the command changed (per
  entity: the most any one of a pair's entities reported).

Once frozen it stays frozen until the reading changes. The battery's existing stale path takes it from there: a
running command rides it out within its grace and is then handed back (`stale_data`), a new one does not start.
Pure: the battery control feeds what it read.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from ..site.meter_freeze import MIN_REPORTS, MIN_S, STEP_W, Episodes, Reports, heard_after

#: Charging is not expected to move a battery at or above this level (%): the BMS tapers or stops.
CEILING_PCT: Final = 97.0
#: The floor when the battery's own reserve is not read (%).
FLOOR_PCT: Final = 0.0
#: How far from its floor a battery must be for a sale to be expected to move it (%).
LEVEL_MARGIN_PCT: Final = 3.0


@dataclass(frozen=True, slots=True)
class BatteryCommand:
    """SpotNav's command to the battery now, as power: + charge, - discharge (kW), and the most the battery can do
    that way (kW, `None` when no limit is read)."""

    kw: float
    limit_kw: float | None = None

    def bounded_kw(self) -> float:
        if self.limit_kw is None or self.limit_kw <= 0:
            return self.kw
        return max(-self.limit_kw, min(self.limit_kw, self.kw))


@dataclass(frozen=True, slots=True)
class BatteryLook:
    #: The reading's `last_updated` (the newest of an import/export pair); `None` when it has no state.
    changed_at: datetime | None
    #: When Home Assistant heard from it (`last_reported`, changed or not), any order: per entity id (an import/export
    #: pair's two, counted each on its own, `meter_freeze.heard_after`), or one sequence for a single entity.
    reports: Reports
    #: The reading (kW, + charge), `None` when it cannot be read.
    power_kw: float | None
    #: SpotNav's command now, `None` when it names no power (nothing run, a hold, the plant's own mode, a write not
    #: read back).
    command: BatteryCommand | None
    soc_pct: float | None
    floor_pct: float | None = None


class BatteryFreezeWatch:
    """The frozen battery-reading rule (see the module), one per battery control."""

    def __init__(self) -> None:
        self._changed_at: datetime | None = None
        self._command: BatteryCommand | None = None
        self._commanded_at: datetime | None = None
        self.frozen_since: datetime | None = None
        self.episodes = 0
        self.log = Episodes()

    @property
    def frozen(self) -> bool:
        return self.frozen_since is not None

    def _expected_kw(self, look: BatteryLook) -> float | None:
        """The move the command asks of the reading (kW), `None` when none is expected."""
        command, power, soc = look.command, look.power_kw, look.soc_pct
        if command is None or power is None or soc is None:
            return None
        expected = command.bounded_kw() - power
        if abs(expected) * 1000.0 < STEP_W:
            return None
        if expected > 0 and soc >= CEILING_PCT:
            return None
        floor = FLOOR_PCT if look.floor_pct is None else look.floor_pct
        if expected < 0 and soc <= floor + LEVEL_MARGIN_PCT:
            return None
        return expected

    def observe(self, now: datetime, look: BatteryLook) -> bool:
        """Note one look; whether the reading is taken for frozen now."""
        if look.changed_at is None or look.changed_at != self._changed_at:
            self._changed_at = look.changed_at
            self._command = look.command
            self._commanded_at = None
            if self.frozen_since is not None:
                self.log.end(now, self.frozen_since)
                self.frozen_since = None
            return False
        if self.frozen:
            return True
        if look.command != self._command:
            # A command that changed since the reading last did: from here the reading should move.
            self._command = look.command
            self._commanded_at = now if look.command is not None else None
        expected = self._expected_kw(look)
        if self._commanded_at is None or expected is None:
            return False
        heard = heard_after(look.reports, self._commanded_at)
        if heard >= MIN_REPORTS and (now - self._commanded_at).total_seconds() >= MIN_S:
            self.frozen_since = now
            self.episodes += 1
            assert look.command is not None and look.power_kw is not None
            self.log.start(now, {
                "power_kw": round(look.power_kw, 3),
                "command_kw": round(look.command.kw, 3),
                "limit_kw": None if look.command.limit_kw is None else round(look.command.limit_kw, 3),
                "expected_move_kw": round(expected, 3),
                "soc_pct": look.soc_pct,
                "commanded_for_s": round((now - self._commanded_at).total_seconds()),
                "reports_after_command": heard,
                "unchanged_since": look.changed_at.isoformat(),
            })
            return True
        return False

    def snapshot(self) -> dict[str, Any]:
        return {
            "frozen": self.frozen,
            "frozen_since": None if self.frozen_since is None else self.frozen_since.isoformat(),
            "episodes": self.episodes,
            "recent": self.log.snapshot(),
        }
