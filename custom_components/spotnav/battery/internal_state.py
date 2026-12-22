"""How long the battery spends in a state of its own upkeep (`commands.BrandControl.internal_states`: EcoFlow's battery
heating), for the diagnostics only: never told, never a reason in Repairs. While SpotNav acts on the battery the same
state may be SpotNav's own (EcoFlow's mode 7 under its Modbus command), so it is counted only while SpotNav acts on
nothing (the caller passes no states then).

Per state: the period now (its start), and the periods and minutes within the last `WINDOW` and since this start of
Home Assistant. Bounded: at most `PERIODS_KEPT` ended periods are kept for the window, and nothing is stored.
Pure: no Home Assistant import; times are aware datetimes from the caller.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

#: The window of the recent count.
WINDOW: Final = timedelta(hours=24)
#: The ended periods kept for it (a few a night are expected; more are cut, the oldest first).
PERIODS_KEPT: Final = 48


@dataclass(slots=True)
class _Total:
    periods: int = 0
    seconds: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {"periods": self.periods, "minutes": round(self.seconds / 60.0, 1)}


class InternalStateLog:
    """The battery's own upkeep periods (see the module)."""

    def __init__(self) -> None:
        self._open: dict[str, datetime] = {}
        self._ended: deque[tuple[str, datetime, datetime]] = deque(maxlen=PERIODS_KEPT)
        self._since_start: dict[str, _Total] = {}

    def observe(self, now: datetime, states: Iterable[str]) -> list[dict[str, Any]]:
        """One look: the upkeep states read now. The periods that began or ended (`kind` `started`/`ended`)."""
        current = set(states)
        events: list[dict[str, Any]] = []
        for state in sorted(set(self._open) - current):
            since = self._open.pop(state)
            seconds = max((now - since).total_seconds(), 0.0)
            self._ended.append((state, since, now))
            total = self._since_start.setdefault(state, _Total())
            total.periods += 1
            total.seconds += seconds
            events.append({
                "kind": "ended", "state": state, "since": since.isoformat(), "minutes": round(seconds / 60.0, 1),
            })
        for state in sorted(current - set(self._open)):
            self._open[state] = now
            events.append({"kind": "started", "state": state})
        return events

    def as_dict(self, now: datetime) -> dict[str, Any]:
        """Per state: `now_since` (the period now, `None` outside one), `last_24h` and `since_start` (periods and
        minutes; the period now counts with its minutes so far)."""
        start = now - WINDOW
        rows: dict[str, Any] = {}
        for state in sorted(set(self._open) | set(self._since_start)):
            recent = _Total()
            for name, since, until in self._ended:
                if name == state and until > start:
                    recent.periods += 1
                    recent.seconds += (until - max(since, start)).total_seconds()
            kept = self._since_start.get(state, _Total())
            total = _Total(kept.periods, kept.seconds)
            opened = self._open.get(state)
            if opened is not None:
                running = max((now - opened).total_seconds(), 0.0)
                recent.periods += 1
                recent.seconds += max((now - max(opened, start)).total_seconds(), 0.0)
                total.periods += 1
                total.seconds += running
            rows[state] = {
                "now_since": None if opened is None else opened.isoformat(),
                "last_24h": recent.as_dict(),
                "since_start": total.as_dict(),
            }
        return rows
