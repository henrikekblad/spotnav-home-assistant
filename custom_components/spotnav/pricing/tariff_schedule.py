"""A grid fee that changes by time band: which band an interval lies in, and the fee it charges there. Pure.

Many grid operators in Europe charge their energy fee in fixed bands of the local clock, by day of the week and by
season, and SpotNav prices the grid fee of each interval from them (`planning/planner.py:effective_minor_per_kwh`):

* Germany, §14a EnWG Module 3: a high, a standard and a low band (HT/ST/NT) on every day, set per grid operator and
  per calendar quarter (some operators only in Q1 and Q4).
* Austria: the cheaper summer band (SNAP, April to September 10-16) and, from October 2027, the winter night band
  (WiNAP, October to March 23-05) of the 2027 tariff regulation (BGBl. II Nr. 299/2026).
* Spain, 2.0TD: P1 10-14 and 18-22, P2 08-10, 14-18 and 22-24 on weekdays; P3 00-08 and all weekend and national
  holidays.
* Italy, F1-F3; Denmark's winter peak 17-21; Poland's G12/G13; Swiss HT/NT; Swedish high-load hours.

A schedule is a list of bands; the first band that holds an interval sets its grid fee, and an interval in no band
pays the ordinary grid fee. A band is:

* `days`: which days of the week (`DAY_SETS`). Where the site's public holidays are known (`site/holidays.py`), a
  holiday counts as a Sunday: it leaves a weekday band and takes a band that includes Sunday, as Spain's P3,
  Italy's F3 and the Swedish *helgfri vardag* windows bill it.
* `from_month`-`to_month`: the months, both included, wrapping over the new year (10 to 3 is October to March, equal
  is one month, 1 to 12 all year). A calendar quarter is three months.
* `start`-`end`: the local clock in quarter hours (`"HH:MM"`, the end `24:00` for midnight). An end before the start
  wraps over midnight, and those hours belong to the day the band starts on (its weekday and its month), as the
  Swedish high-load window does: weekdays 22:00-06:00 holds Friday night until Saturday 06:00 and not Sunday night.
* `fee`: the grid fee in the band, in the area's minor unit per kWh before VAT, in place of the ordinary one.

The single high-load window of earlier releases (`planning/planner.py:HighLoadWindow`) is a one-band schedule
(`band_from_window`), and the planner prices it as one: the stored settings keep their shape.

DST: the band is judged on the area's own clock at each interval's start (`zoneinfo`), so a 23- or 25-hour day needs
no case: the repeated hour of an October night lies in the same band twice, and the missing hour of a March night is
in no band.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, Final

from .. import time_zones

#: The day sets a band may name, as ISO weekdays (Monday 1, Sunday 7).
DAY_SETS: Final[Mapping[str, frozenset[int]]] = {
    "all": frozenset(range(1, 8)),
    "weekdays": frozenset(range(1, 6)),
    "mon_sat": frozenset(range(1, 7)),
    "weekends": frozenset({6, 7}),
    "saturday": frozenset({6}),
    "sunday": frozenset({7}),
}

#: The most bands one schedule may hold (Spain's 2.0TD is three bands of two or three ranges each).
MAX_BANDS: Final = 16
#: The longest band name kept.
MAX_NAME: Final = 24
#: Band edges lie on quarter hours.
STEP_MINUTES: Final = 15
#: The highest band fee accepted (minor unit per kWh): far above any grid fee, a typing slip refused.
MAX_FEE: Final = 10000.0
#: A band's stored keys.
BAND_KEYS: Final = frozenset({"name", "days", "from_month", "to_month", "start", "end", "fee"})

_CLOCK: Final = re.compile(r"^([0-2][0-9]):([0-5][0-9])$")


class TariffScheduleError(ValueError):
    """A band or schedule that is not one; the message names the field."""


def _minutes(text: Any, what: str, *, end: bool) -> int:
    """`"HH:MM"` on a quarter hour as minutes of the day; `24:00` only as an end."""
    match = _CLOCK.match(text) if isinstance(text, str) else None
    if match is None:
        raise TariffScheduleError(f"{what} must be a time as HH:MM")
    minutes = int(match.group(1)) * 60 + int(match.group(2))
    if minutes % STEP_MINUTES:
        raise TariffScheduleError(f"{what} must be on a quarter hour")
    if minutes > 24 * 60 or (minutes == 24 * 60 and not end) or (minutes == 0 and end):
        raise TariffScheduleError(f"{what} must be between {'00:15 and 24:00' if end else '00:00 and 23:45'}")
    return minutes


def clock_text(minutes: int) -> str:
    """Minutes of the day as `"HH:MM"` (1440 is `24:00`)."""
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


@dataclass(frozen=True, slots=True)
class TariffBand:
    """One band of a fee schedule (see the module). Minutes of the local day: `start_minute` 0-1425,
    `end_minute` 15-1440, an end at or before the start wrapping over midnight (equal is refused)."""

    fee: float
    days: str = "all"
    from_month: int = 1
    to_month: int = 12
    start_minute: int = 0
    end_minute: int = 24 * 60
    name: str = ""

    def validated(self, what: str = "band") -> TariffBand:
        if not isinstance(self.days, str) or self.days not in DAY_SETS:
            raise TariffScheduleError(f"{what}.days must be one of {sorted(DAY_SETS)}")
        for name, value in (("from_month", self.from_month), ("to_month", self.to_month)):
            if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 12:
                raise TariffScheduleError(f"{what}.{name} must be a whole number from 1 to 12")
        for name, value, low, high in (
            ("start", self.start_minute, 0, 24 * 60 - STEP_MINUTES),
            ("end", self.end_minute, STEP_MINUTES, 24 * 60),
        ):
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high or value % STEP_MINUTES:
                raise TariffScheduleError(f"{what}.{name} must be a quarter hour of the day")
        if self.start_minute == self.end_minute:
            raise TariffScheduleError(f"{what}.start and {what}.end must differ")
        if isinstance(self.fee, bool) or not isinstance(self.fee, (int, float)):
            raise TariffScheduleError(f"{what}.fee must be a number")
        fee = float(self.fee)
        if not 0 <= fee <= MAX_FEE:
            raise TariffScheduleError(f"{what}.fee must be at least 0 and at most {MAX_FEE:g}")
        if not isinstance(self.name, str) or len(self.name) > MAX_NAME:
            raise TariffScheduleError(f"{what}.name must be text of at most {MAX_NAME} characters")
        return TariffBand(fee, self.days, self.from_month, self.to_month, self.start_minute, self.end_minute, self.name)

    def band_day(self, local: datetime, holidays: frozenset[date] = frozenset()) -> date | None:
        """The day (on the local clock of [local]) whose band the interval starting at [local] lies in, or `None`.
        A wrapped band's hours after midnight belong to the day before; a holiday counts as a Sunday."""
        minute = local.hour * 60 + local.minute
        day = local.date()
        if self.start_minute < self.end_minute:
            if not self.start_minute <= minute < self.end_minute:
                return None
        elif minute < self.end_minute:
            day -= timedelta(days=1)
        elif minute < self.start_minute:
            return None
        weekday = 7 if day in holidays else day.isoweekday()
        if weekday not in DAY_SETS[self.days]:
            return None
        if self.from_month <= self.to_month:
            in_months = self.from_month <= day.month <= self.to_month
        else:
            in_months = day.month >= self.from_month or day.month <= self.to_month
        return day if in_months else None

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "days": self.days,
            "from_month": self.from_month,
            "to_month": self.to_month,
            "start": clock_text(self.start_minute),
            "end": clock_text(self.end_minute),
            "fee": self.fee,
        }

    @classmethod
    def from_dict(cls, raw: Any, what: str = "band") -> TariffBand:
        """A stored or sent band, exactly its keys, or `TariffScheduleError`. Never coerced."""
        if not isinstance(raw, Mapping) or set(raw) != BAND_KEYS:
            raise TariffScheduleError(f"{what} must carry exactly {sorted(BAND_KEYS)}")
        return cls(
            fee=raw["fee"],
            days=raw["days"],
            from_month=raw["from_month"],
            to_month=raw["to_month"],
            start_minute=_minutes(raw["start"], f"{what}.start", end=False),
            end_minute=_minutes(raw["end"], f"{what}.end", end=True),
            name=raw["name"],
        ).validated(what)


@dataclass(frozen=True, slots=True)
class TariffSchedule:
    """A grid fee by band: the first of [bands] that holds an interval sets its fee (see the module).

    `tz` is the area's zone and `holidays` the site's public holidays, both set when the fees are resolved for an
    area (as for `HighLoadWindow`) and never stored.
    """

    bands: tuple[TariffBand, ...]
    tz: str | None = None
    holidays: frozenset[date] = frozenset()

    def validated(self, *, needs_zone: bool = False) -> TariffSchedule:
        if not isinstance(self.bands, tuple) or not 1 <= len(self.bands) <= MAX_BANDS:
            raise TariffScheduleError(f"a fee schedule holds 1 to {MAX_BANDS} bands")
        if needs_zone and (not isinstance(self.tz, str) or time_zones.zone(self.tz) is None):
            raise TariffScheduleError("a fee schedule needs the area's time zone")
        bands = tuple(band.validated(f"fee_bands[{index}]") for index, band in enumerate(self.bands))
        return TariffSchedule(bands, self.tz, self.holidays)

    def band_at(self, start: datetime) -> TariffBand | None:
        """The band the interval starting at [start] (timezone-aware) lies in, `None` for none."""
        if self.tz is None:
            raise TariffScheduleError("a fee schedule needs the area's time zone")
        local = start.astimezone(time_zones.require_zone(self.tz))
        for band in self.bands:
            if band.band_day(local, self.holidays) is not None:
                return band
        return None

    def fee_at(self, start: datetime) -> float | None:
        """The grid fee in force at [start] by this schedule, `None` outside every band."""
        band = self.band_at(start)
        return None if band is None else band.fee

    def as_list(self) -> list[dict[str, Any]]:
        return [band.as_dict() for band in self.bands]

    @classmethod
    def from_list(cls, raw: Any) -> TariffSchedule:
        """A stored or sent list of bands, or `TariffScheduleError`."""
        if not isinstance(raw, list):
            raise TariffScheduleError("fee_bands must be a list")
        if not 1 <= len(raw) <= MAX_BANDS:
            raise TariffScheduleError(f"fee_bands holds 1 to {MAX_BANDS} bands")
        return cls(tuple(TariffBand.from_dict(item, f"fee_bands[{index}]") for index, item in enumerate(raw)))


#: The day sets of the high-load window (`planning/planner.py:HIGH_LOAD_DAYS`), which a band names the same way.
WINDOW_DAYS: Final = ("all", "weekdays", "mon_sat")


def band_from_window(window: Any, fee: float) -> TariffBand:
    """The high-load window (`HighLoadWindow`: days, months, whole hours) as one band charging [fee].

    The same hours on the same days: a window on weekdays or Monday to Saturday leaves a holiday out because a holiday
    counts as a Sunday, and a window on all days keeps it; a wrapped night belongs to the day it starts on in both.
    """
    return TariffBand(
        fee=fee,
        days=window.days,
        from_month=window.from_month,
        to_month=window.to_month,
        start_minute=window.from_hour * 60,
        end_minute=window.to_hour * 60,
        name="high_load",
    )
