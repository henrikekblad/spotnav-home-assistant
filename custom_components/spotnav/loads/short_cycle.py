"""Short-cycle protection for every relay SpotNav switches, pure: no Home Assistant.

One guard (`held_back`) for the heat pump's relay (`heat/relay_control.py`, lowering and SG Ready's raise), the pool's
heat pump and circulation (`pool/control.py`), the spa's heater and the sauna (`spa/control.py`), the plain water
heater (`heat/water_heater_control.py`) and a switch-only charger's resume after a load-balancing pause
(`site/site_capacity_controller/resume.py`). It answers whether a switching SpotNav's own plan asks for is held back
now, and until when:

* **Minimum on time** (`CycleRules.min_on`): an off of SpotNav's comes only once the load has been on this long.
* **Minimum off time** (`CycleRules.min_off`): an on of SpotNav's comes only once the load has been off this long.
* **Starts** (`CycleRules.starts_hour`, `CycleRules.starts_day`): at most this many starts in any rolling hour and
  day.
* **Never over a safety stop or a person.** A switching that a hard rule needs (a fuse or import cap, an interlock, a
  fault, a door open, the spa's frost floor, the water heater's fail-safe on, the heat pump's safety reasons) or that a
  person asked for (a "now" press, a hand-back) is `override`: never held back. Off for safety is always at once.

Each device keeps its own values where they are stricter (`CycleRules.stricter`): the defaults below are a floor, so
no device switches more often than its kind allows. **The defaults are conservative choices, not a citation**: a
compressor (a heat pump, a pool heat pump) is not stopped within 10 minutes of a start nor started within 10 minutes
of a stop, and starts at most 3 times an hour, which keeps clear of the oil-return and pressure-equalisation time
compressor makers ask for (a common anti-short-cycle delay is 3 to 5 minutes); a circulation pump's motor 5 minutes
each way and 4 starts an hour; a resistive heater behind a contactor (a water heater, a spa heater, a sauna) 2 minutes
each way and 6 starts an hour, which only spares the contactor; a charger switched whole (its contactor and the car's
on-board charger) 2 minutes off before a resume of SpotNav's.

`CycleTrack` follows a load from its readings for a device that keeps no times of its own (the spa, the sauna, the
water heater): a restart begins with nothing known, which holds nothing back.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from ..core.parse import aware_instant

HOUR: Final = timedelta(hours=1)
DAY: Final = timedelta(days=1)

#: Why a switching is held back.
HOLD_MIN_ON: Final = "min_on"
HOLD_MIN_OFF: Final = "min_off"
HOLD_STARTS_HOUR: Final = "starts_hour"
HOLD_STARTS_DAY: Final = "starts_day"


@dataclass(frozen=True, slots=True)
class CycleRules:
    """A load's minimum on and off times and its starts per rolling hour and day (`None`: no cap)."""

    min_on: timedelta = timedelta(0)
    min_off: timedelta = timedelta(0)
    starts_hour: int | None = None
    starts_day: int | None = None

    def stricter(self, other: CycleRules) -> CycleRules:
        """The stricter of the two in each figure: the longer minimum, the lower cap."""
        return CycleRules(
            min_on=max(self.min_on, other.min_on),
            min_off=max(self.min_off, other.min_off),
            starts_hour=_lower(self.starts_hour, other.starts_hour),
            starts_day=_lower(self.starts_day, other.starts_day),
        )

    def at_least(self, other: CycleRules) -> bool:
        """Whether these rules are at least as strict as [other] in every figure."""
        return self.stricter(other) == self

    def as_dict(self) -> dict[str, Any]:
        return {
            "min_on_s": self.min_on.total_seconds(),
            "min_off_s": self.min_off.total_seconds(),
            "starts_hour": self.starts_hour,
            "starts_day": self.starts_day,
        }


def _lower(a: int | None, b: int | None) -> int | None:
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)


#: The defaults per kind of load (see the module): conservative floors, not a citation.
COMPRESSOR: Final = CycleRules(min_on=timedelta(minutes=10), min_off=timedelta(minutes=10), starts_hour=3)
PUMP: Final = CycleRules(min_on=timedelta(minutes=5), min_off=timedelta(minutes=5), starts_hour=4)
HEATER: Final = CycleRules(min_on=timedelta(minutes=2), min_off=timedelta(minutes=2), starts_hour=6)
#: A charger switched whole: only the off before a resume of SpotNav's; its pause is load balancing's, a safety stop.
CHARGER: Final = CycleRules(min_off=timedelta(minutes=2))


@dataclass(frozen=True, slots=True)
class CycleHold:
    """A switching held back: why (`HOLD_*`) and when it may go out at the earliest by this rule."""

    reason: str
    until: datetime


def _cap(starts: Iterable[datetime], now: datetime, span: timedelta, cap: int | None, reason: str) -> CycleHold | None:
    if cap is None:
        return None
    recent = sorted(moment for moment in starts if now - span < moment <= now)
    if len(recent) < cap:
        return None
    return CycleHold(reason, recent[len(recent) - cap] + span)


def held_back(
    *,
    want_on: bool,
    on_since: datetime | None,
    off_since: datetime | None,
    starts: Iterable[datetime] = (),
    now: datetime,
    rules: CycleRules,
    override: bool = False,
) -> CycleHold | None:
    """Whether a switching to [want_on] is held back now (see the module), or `None` when it may go out.

    [on_since]: since when the load has been on (`None` while it is off, or not known); [off_since] likewise for
    off; [starts]: the instants it was started (the last day is enough). An [override] (a safety stop, a hard rule,
    a person's command) is never held back."""
    if override:
        return None
    if not want_on:
        if on_since is not None and now - on_since < rules.min_on:
            return CycleHold(HOLD_MIN_ON, on_since + rules.min_on)
        return None
    if off_since is not None and now - off_since < rules.min_off:
        return CycleHold(HOLD_MIN_OFF, off_since + rules.min_off)
    starts = list(starts)
    return _cap(starts, now, HOUR, rules.starts_hour, HOLD_STARTS_HOUR) or _cap(
        starts, now, DAY, rules.starts_day, HOLD_STARTS_DAY
    )


@dataclass(slots=True)
class CycleTrack:
    """A load followed from its readings (see the module): on or off, since when (`None` until a change is seen) and
    the starts seen in the last day."""

    on: bool | None = None
    since: datetime | None = None
    starts: list[datetime] = field(default_factory=list)

    def see(self, on: bool | None, now: datetime) -> None:
        """One reading (`None`: unreadable, nothing learnt)."""
        if on is None:
            return
        if self.on is not None and on != self.on:
            self.since = now
            if on:
                self.starts.append(now)
        self.on = on
        self.starts = [moment for moment in self.starts if now - moment < DAY]

    def held_back(self, want_on: bool, now: datetime, rules: CycleRules, *, override: bool = False) -> CycleHold | None:
        """`held_back` on what was seen."""
        return held_back(
            want_on=want_on,
            on_since=self.since if self.on else None,
            off_since=self.since if self.on is False else None,
            starts=self.starts,
            now=now,
            rules=rules,
            override=override,
        )

    def as_dict(self) -> dict[str, Any]:
        return {
            "on": self.on,
            "since": None if self.since is None else self.since.isoformat(),
            "starts": [moment.isoformat() for moment in self.starts],
        }

    @classmethod
    def from_dict(cls, raw: Any) -> CycleTrack:
        if not isinstance(raw, Mapping):
            return cls()
        on = raw.get("on")
        starts = raw.get("starts")
        return cls(
            on=on if isinstance(on, bool) else None,
            since=aware_instant(raw.get("since")),
            starts=[m for m in (aware_instant(v) for v in starts) if m is not None] if isinstance(starts, list) else [],
        )
