"""A battery reading that cannot be true is not a reading: the battery side's counterpart of the grid meter's bound
(`site.site_capacity.implausible_power`).

Integrations have been seen to report a level or a power no battery can have: EcoFlow PowerOcean's system SoC at 0 %
for a while as its packs read 99 % (MaxGrmm/EF-PowerOcean-TcpModbus#200), Solis's all-zero register image after a
logger's reconnect (a SoC of 0, Pho3niX90/solis_modbus#540), Marstek's local API's CT power at UINT32_MAX, about
4.29e12 W (jaapp/ha-marstek-local-api#150). Fed to the plan, a false 0 % is an empty battery to charge from the grid
or to hold.

Pure: the clock is passed in. Per look (`BatterySanity.check`):

* **The level.** A change from the last good level larger than the battery could move since then is rejected: at
  most `MAX_C_RATE` of its size an hour (or its rated power over its size, times `RATE_MARGIN`, where both are known),
  plus `SOC_SLACK_PCT` for a BMS's own steps. A rejected level that keeps reading (within `SOC_SLACK_PCT`) for
  `HOLD_S` is the battery's level after all: one reported seldom (a cloud, a slow poll) or a BMS recalibration. Never a
  0 %, which is what a fault reads: it waits for the bound, which grows with the time since the last good level. From a
  last level of 0 % any level is taken at once, so a false 0 % read first after a start holds nothing back.
* **The power.** One beyond `POWER_MARGIN` times the battery's largest rating, and never below `POWER_FLOOR_KW`, is
  rejected.

A rejected value is replaced by the last good one for `HOLD_S`; beyond that it is unknown (`None`: stale, never a
value), until a reading passes again. Rejections are counted for the diagnostics (`as_dict`) and logged at debug,
never shown to the person: there is nothing for them to do about it.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final

from .facts import BatteryFacts

#: The fastest a home battery's level is taken to move without a rating to go by: two times its size an hour.
MAX_C_RATE: Final = 2.0
#: The margin over a known rating's own rate of change of the level (a rating read low, a rounded size).
RATE_MARGIN: Final = 2.0
#: Points of level a reading may move beyond the bound (a BMS's steps, a level rounded to whole points).
SOC_SLACK_PCT: Final = 5.0
#: A power beyond this many times the battery's largest rating is a fault, not a reading.
POWER_MARGIN: Final = 3.0
#: The power bound is never below this (kW): a rating estimated low (a cold BMS's current limit) must not reject a
#: real discharge.
POWER_FLOOR_KW: Final = 30.0
#: How long (s) the last good value stands in for a rejected one; beyond it the reading is unknown.
HOLD_S: Final = 120.0
#: The most recent rejections kept for the diagnostics.
RECENT_MAX: Final = 10


def _finite(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) else None


def power_bound_kw(facts: BatteryFacts) -> float:
    """The largest battery power taken as a reading (kW): `POWER_MARGIN` times its largest rating, at least
    `POWER_FLOOR_KW`."""
    ratings = [
        value for value in (
            _finite(facts.rated_charge_kw), _finite(facts.rated_discharge_kw), _finite(facts.plant_max_kw),
            _finite(facts.inverter_charge_kw), _finite(facts.inverter_discharge_kw),
        )
        if value is not None and value > 0
    ]
    return max(POWER_FLOOR_KW, POWER_MARGIN * max(ratings, default=0.0))


def soc_rate_pct_per_h(facts: BatteryFacts) -> float:
    """How fast the level may move (points an hour): `MAX_C_RATE`, or the rated power over the size times
    `RATE_MARGIN` where both are known and that is faster (a rating read low never tightens the bound)."""
    size = _finite(facts.capacity_kwh)
    rating = max(
        (value for value in (_finite(facts.rated_charge_kw), _finite(facts.rated_discharge_kw)) if value is not None),
        default=None,
    )
    generic = MAX_C_RATE * 100.0
    if size is None or size <= 0 or rating is None or rating <= 0:
        return generic
    return max(generic, RATE_MARGIN * rating / size * 100.0)


@dataclass(slots=True)
class _Good:
    value: float
    at: datetime


@dataclass(slots=True)
class BatterySanity:
    """The last good level and power of one site's battery, and what was rejected (see the module)."""

    soc: _Good | None = None
    #: The rejected level that keeps reading, and since when.
    soc_candidate: _Good | None = None
    power: _Good | None = None
    rejected_soc: int = 0
    rejected_power: int = 0
    recent: list[dict[str, Any]] = field(default_factory=list)

    def check(self, facts: BatteryFacts, now: datetime) -> BatteryFacts:
        """The facts with an implausible level or power replaced by the last good one (for `HOLD_S`), else unknown."""
        soc = self._soc(facts, now)
        power = self._power(facts, now)
        if soc == facts.soc_pct and power == facts.power_kw:
            return facts
        return replace(facts, soc_pct=soc, power_kw=power)

    def _soc(self, facts: BatteryFacts, now: datetime) -> float | None:
        value = _finite(facts.soc_pct)
        if value is None:
            self.soc_candidate = None
            return facts.soc_pct
        good = self.soc
        if good is not None and good.value > 0:
            hours = max(0.0, (now - good.at).total_seconds()) / 3600.0
            allowed = SOC_SLACK_PCT + soc_rate_pct_per_h(facts) * hours
            if abs(value - good.value) > allowed and not self._persists(value, now):
                self.rejected_soc += 1
                self._note(now, "soc", value, good.value, allowed)
                return self._held(good, now)
        self.soc = _Good(value, now)
        self.soc_candidate = None
        return facts.soc_pct

    def _persists(self, value: float, now: datetime) -> bool:
        """Whether a level beyond the bound has kept reading for `HOLD_S`; a 0 % never counts."""
        if value <= 0:
            self.soc_candidate = None
            return False
        candidate = self.soc_candidate
        if candidate is None or abs(value - candidate.value) > SOC_SLACK_PCT:
            self.soc_candidate = _Good(value, now)
            return False
        return (now - candidate.at).total_seconds() >= HOLD_S

    def _power(self, facts: BatteryFacts, now: datetime) -> float | None:
        value = facts.power_kw
        if value is None:
            return None
        bound = power_bound_kw(facts)
        if not math.isfinite(value) or abs(value) > bound:
            self.rejected_power += 1
            self._note(now, "power", value, None if self.power is None else self.power.value, bound)
            return None if self.power is None else self._held(self.power, now)
        self.power = _Good(value, now)
        return value

    @staticmethod
    def _held(good: _Good, now: datetime) -> float | None:
        return good.value if (now - good.at).total_seconds() < HOLD_S else None

    def _note(self, now: datetime, kind: str, value: float, last: float | None, bound: float) -> None:
        self.recent.append({
            "at": now.isoformat(), "kind": kind, "value": value if math.isfinite(value) else str(value),
            "last_good": last, "bound": round(bound, 3),
        })
        del self.recent[:-RECENT_MAX]

    def as_dict(self) -> dict[str, Any]:
        """For the diagnostics: the counts and the most recent rejections."""
        return {"rejected_soc": self.rejected_soc, "rejected_power": self.rejected_power, "recent": list(self.recent)}
