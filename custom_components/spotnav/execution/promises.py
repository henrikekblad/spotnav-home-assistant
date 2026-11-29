"""Promises: what must not happen at a charger, judged afterwards from what did (log and diagnostics only).

A promise says what a person would call wrong, whatever decided it, so a fault in the deciding code cannot hide it
(`plans/research_integrations/climate_advisor_2026-11-29.md`; tried on saved data in `plans/benchmark/promises`).
It looks at what happened: whether the car charges, the plan on the charger and what the planner answers. It decides
nothing, writes nothing, tells no one and has no setting. A hit is one line in the log (info) and a count per local day
in the charger's diagnostics, which the debug info and a beta tester's nightly reports carry: how often it happens,
and how often it is a false alarm, is learned there before anything more is made of it.

* **`met_but_planned`**: the planner says the need is met (`nothing_to_charge`, `already_at_target`) while a plan's
  window still lies ahead on the charger, for `MET_FOR` or longer. Counted once per plan. (2026-11-29: a plan made for
  41 kWh stayed after the target was met, and the card waited for it.)
* **`many_pauses`**: `PAUSES` pauses or more within `PAUSES_WITHIN`, each in an open window of the plan: the charge ran,
  stopped for `PAUSE_MIN` or longer and ran again, the same window open all along. Counted once, then from none again.
  (2026-11-08: a car and a battery at the fuse.) It says what happened, not who did it: a pause of another system
  (Tibber Grid Rewards, `notifications/outside_pause.py`) or a slow phase switch counts too. A charge that stays
  paused is not one of these.

Every reading may be unknown (`None`): then nothing is judged, and an open pause is let go. Read once a minute, so
every time here is to the minute. Pure: no Home Assistant; times are aware datetimes from the caller.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Final

from ..core.parse import aware_instant

MET_BUT_PLANNED: Final = "met_but_planned"
MANY_PAUSES: Final = "many_pauses"
KEYS: Final = (MET_BUT_PLANNED, MANY_PAUSES)

#: How long the need is met with a plan still ahead before it counts.
MET_FOR: Final = timedelta(minutes=10)
#: A break in the charge at least this long is a pause.
PAUSE_MIN: Final = timedelta(minutes=2)
PAUSES: Final = 3
PAUSES_WITHIN: Final = timedelta(hours=8)
#: Looks further apart than this (a restart, a blocked loop) say nothing about the time between them.
MAX_GAP: Final = timedelta(minutes=3)
#: The local days with counts kept, and the last hits kept in full.
DAYS_KEPT: Final = 30
RECENT: Final = 10


@dataclass(frozen=True, slots=True)
class Facts:
    """What one look reads."""

    #: The need is met by the planner's answer.
    met: bool | None
    #: The plan on the charger (any text that names it) with a window still ahead and none open, else `None`.
    waiting_plan: str | None
    #: The start and end of the plan's window open now, `None` when none is (or a person's pause holds).
    window: tuple[datetime, datetime] | None
    charging: bool | None


@dataclass(frozen=True, slots=True)
class Hit:
    key: str
    at: datetime
    since: datetime
    #: How many pauses (`many_pauses`).
    count: int | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"key": self.key, "at": self.at.isoformat(), "since": self.since.isoformat()}
        if self.count is not None:
            out["count"] = self.count
        return out


class Promises:
    """One charger's promises (see the module)."""

    def __init__(self) -> None:
        # Kept.
        self.days: dict[str, dict[str, int]] = {}
        self.recent: deque[dict[str, Any]] = deque(maxlen=RECENT)
        #: The plan `met_but_planned` was last counted for.
        self.told_plan: str | None = None
        #: When each pause of the last `PAUSES_WITHIN` began (none after a hit).
        self.pauses: list[datetime] = []
        # Seen.
        self._at: datetime | None = None
        self._met_since: datetime | None = None
        self._met_plan: str | None = None
        self._window: tuple[datetime, datetime] | None = None
        self._ran = False
        self._stopped: datetime | None = None

    def look(self, facts: Facts, now: datetime, today: date) -> list[Hit]:
        """One look. The hits it found, counted on [today] (the local day)."""
        if self._at is not None and not timedelta(0) <= now - self._at <= MAX_GAP:
            self._forget()
        self._at = now
        hits = [hit for hit in (self._met(facts, now), self._pause(facts, now)) if hit is not None]
        for hit in hits:
            counts = self.days.setdefault(today.isoformat(), {})
            counts[hit.key] = counts.get(hit.key, 0) + 1
            self.recent.append(hit.as_dict())
        if hits:
            oldest = (today - timedelta(days=DAYS_KEPT - 1)).isoformat()
            self.days = {day: counts for day, counts in self.days.items() if day >= oldest}
        return hits

    def _forget(self) -> None:
        self._met_since = self._met_plan = None
        self._window, self._ran, self._stopped = None, False, None

    def _met(self, facts: Facts, now: datetime) -> Hit | None:
        plan = facts.waiting_plan
        if facts.met is not True or plan is None:
            self._met_since = self._met_plan = None
            return None
        if plan != self._met_plan or self._met_since is None:
            self._met_since, self._met_plan = now, plan
        if plan == self.told_plan or now - self._met_since < MET_FOR:
            return None
        self.told_plan = plan
        return Hit(MET_BUT_PLANNED, now, self._met_since)

    def _pause(self, facts: Facts, now: datetime) -> Hit | None:
        if facts.window is None or facts.charging is None or facts.window != self._window:
            # A window that was made anew may have moved for any reason: only breaks inside one window count.
            self._window, self._ran, self._stopped = facts.window, facts.charging is True, None
            return None
        if not facts.charging:
            if self._ran and self._stopped is None:
                self._stopped = now
            return None
        stopped, self._ran, self._stopped = self._stopped, True, None
        if stopped is None or now - stopped < PAUSE_MIN:
            return None
        self.pauses = [at for at in self.pauses if stopped - at <= PAUSES_WITHIN]
        self.pauses.append(stopped)
        if len(self.pauses) < PAUSES:
            return None
        hit = Hit(MANY_PAUSES, now, self.pauses[0], len(self.pauses))
        self.pauses = []
        return hit

    # ---- kept, and shown

    def stored(self) -> dict[str, Any]:
        return {
            "days": {day: dict(counts) for day, counts in self.days.items()},
            "recent": [dict(hit) for hit in self.recent],
            "told_plan": self.told_plan,
            "pauses": [at.isoformat() for at in self.pauses],
        }

    def restore(self, raw: Any) -> None:
        """What was kept; anything else in it is left out."""
        if not isinstance(raw, Mapping):
            return
        days = raw.get("days")
        if isinstance(days, Mapping):
            for day, counts in days.items():
                if isinstance(day, str) and isinstance(counts, Mapping):
                    kept = {k: n for k, n in counts.items() if k in KEYS and type(n) is int and n > 0}
                    if kept:
                        self.days[day] = kept
        recent = raw.get("recent")
        if isinstance(recent, list):
            self.recent.extend(dict(hit) for hit in recent if isinstance(hit, Mapping) and hit.get("key") in KEYS)
        told = raw.get("told_plan")
        self.told_plan = told if isinstance(told, str) else None
        pauses = raw.get("pauses")
        if isinstance(pauses, list):
            self.pauses = [at for at in (aware_instant(item) for item in pauses) if at is not None][-PAUSES:]

    def as_dict(self) -> dict[str, Any]:
        """For the diagnostics: the counts per local day (days without any left out) and the last hits."""
        return {
            "days": {day: dict(counts) for day, counts in sorted(self.days.items())},
            "recent": [dict(hit) for hit in self.recent],
        }
