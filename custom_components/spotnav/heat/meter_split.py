"""Heat and hot water apart from the heat pump's meter alone (plan `plans/v3_heating_plan.md`, the notes after
section 15): a pump without a network gives no hot-water signal, but its hot-water runs show in its power as a
distinct step, about three times its heating level on the owner's NIBE (≈ 3 kW for 20–30 min against ≈ 1.1 kW).

Pure, on the recorder's 5-minute means (kW). Relative to what the meter itself shows, never fixed watts:

* **Running level**: a period counts as running when its mean is at least `RUN_SHARE` of the window's 90th
  percentile (the idle draw sits far below).
* **Heating baseline**: the median of the running periods of the window (the last day): what the pump draws when it
  heats. On a summer day without heating that is the idle draw, and every run above it is hot water, as it should.
* **Hot water**: at least `MIN_RUN_PERIODS` periods in a row at `HOT_WATER_FACTOR` × the baseline or more, and no
  longer than `MAX_RUN` (a longer high draw is the pump heating hard on a cold day). A lone period (a compressor
  start) is no run. The run's whole energy is hot water: the pump makes hot water instead of heat, not beside it.

* **The compressor's floor** (`floor_kw`): an inverter compressor does not stop when it is asked for less heat, it
  turns down to its least speed (a CTC GSi at 20 rps draws about 460 W against 600–700 W heating in mild weather).
  The floor is the lowest level the meter holds steady: `FLOOR_PERIODS` periods in a row each within `FLOOR_SPREAD`
  of their median, at least `FLOOR_IDLE_SHARE` of the heating baseline (the idle draw and a circulation pump sit
  below) and under the hot-water level, seen on `FLOOR_SEEN` periods of the window in all. It is known only where it
  lies at most `FLOOR_MAX_SHARE` of the heating baseline: a pump that runs at one level (on/off) has no floor apart
  from its running level, and is judged as before. A floor that is not seen (a cold day's window) is too high rather
  than too low only where a steadier level stands out; the check that uses it (`relay_control.Check`) still needs
  `POWER_PASSES` tries and the return.

* **The pump's own hot-water mode** (`DhwMode`, from the heat settings' `hot_water_sensors`, `heat/hot_water_sensor.py`):
  where it has read, it replaces the plateaus. Each time it read on is a run, its energy the meter's over that time
  (a 5-minute period counted by the share of it the mode was on); a plateau run that lies mostly where the mode read
  is dropped (the mode said what it was), one that lies mostly where it did not read stands.

What this cannot tell: on a cold day when heating draws as much as a hot-water run, no run stands out and all is
counted as heat (the split then says so through `baseline_kw`, which the view shows).
"""

from __future__ import annotations

import statistics
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final

PERIOD: Final = timedelta(minutes=5)
RUN_SHARE: Final = 0.35
HOT_WATER_FACTOR: Final = 1.6
MIN_RUN_PERIODS: Final = 2
MAX_RUN: Final = timedelta(minutes=120)
#: Fewer periods than this in the window: no baseline (too little seen).
MIN_PERIODS: Final = 24
#: The compressor's floor (see the module): a level held 15 minutes, each period within 10 % of the run's median.
FLOOR_PERIODS: Final = 3
FLOOR_SPREAD: Final = 0.1
#: Under this share of the heating baseline a steady level is the idle draw (standby, a circulation pump).
FLOOR_IDLE_SHARE: Final = 0.25
#: Periods of the window within `FLOOR_SPREAD` of the floor, at least: one steady quarter is no floor (30 minutes).
FLOOR_SEEN: Final = 6
#: A floor above this share of the heating baseline is the pump's one running level, not a floor it turns down to.
FLOOR_MAX_SHARE: Final = 0.85

STATE_IDLE: Final = "idle"
STATE_HEATING: Final = "heating"
STATE_HOT_WATER: Final = "hot_water"


@dataclass(frozen=True, slots=True)
class HotWaterRun:
    start: datetime
    end: datetime
    kwh: float

    def as_dict(self) -> dict[str, Any]:
        return {"start": self.start.isoformat(), "end": self.end.isoformat(), "kwh": round(self.kwh, 3)}


@dataclass(frozen=True, slots=True)
class DhwMode:
    """The pump's hot-water mode over a window: the spans it read on, and the spans it read at all (on or off), each
    merged and in time order."""

    on: tuple[tuple[datetime, datetime], ...] = ()
    known: tuple[tuple[datetime, datetime], ...] = ()

    def known_within(self, start: datetime, end: datetime) -> timedelta:
        return _within(self.known, start, end)


def _within(spans: tuple[tuple[datetime, datetime], ...], start: datetime, end: datetime) -> timedelta:
    total = timedelta(0)
    for begin, finish in spans:
        first, last = max(begin, start), min(finish, end)
        if last > first:
            total += last - first
    return total


@dataclass(frozen=True, slots=True)
class Levels:
    """What the window shows: the running level, the heating baseline and the compressor's floor (kW, `None` where
    none is known); `None` without enough periods."""

    running_kw: float
    baseline_kw: float
    floor_kw: float | None = None

    @property
    def hot_water_kw(self) -> float:
        return self.baseline_kw * HOT_WATER_FACTOR


def levels(periods: Mapping[datetime, float]) -> Levels | None:
    values = sorted(kw for kw in periods.values() if kw > 0)
    if len(values) < MIN_PERIODS:
        return None
    p90 = values[min(len(values) - 1, int(len(values) * 0.9))]
    running = p90 * RUN_SHARE
    on = [kw for kw in values if kw >= running]
    if not on:
        return None
    baseline = statistics.median(on)
    if baseline <= 0:
        return None
    return Levels(running, baseline, compressor_floor(periods, baseline))


def compressor_floor(periods: Mapping[datetime, float], baseline_kw: float) -> float | None:
    """The lowest level the meter holds steady while the compressor runs (see the module), `None` where none is
    known."""
    hot_water_kw = baseline_kw * HOT_WATER_FACTOR
    least = baseline_kw * FLOOR_IDLE_SHARE
    ordered = sorted(periods)
    values = [kw for kw in periods.values() if kw > 0]
    found: float | None = None
    for index in range(len(ordered) - FLOOR_PERIODS + 1):
        window = ordered[index : index + FLOOR_PERIODS]
        if window[-1] - window[0] != PERIOD * (FLOOR_PERIODS - 1):
            continue
        kws = [periods[start] for start in window]
        level = statistics.median(kws)
        if not least <= level < hot_water_kw or any(abs(kw - level) > level * FLOOR_SPREAD for kw in kws):
            continue
        if found is not None and level >= found:
            continue
        if sum(1 for kw in values if abs(kw - level) <= level * FLOOR_SPREAD) >= FLOOR_SEEN:
            found = level
    if found is None or found > baseline_kw * FLOOR_MAX_SHARE:
        return None
    return found


def hot_water_runs(periods: Mapping[datetime, float], found: Levels) -> list[HotWaterRun]:
    """The hot-water runs among the 5-minute means (see the module)."""
    runs: list[HotWaterRun] = []
    block: list[tuple[datetime, float]] = []

    def close() -> None:
        if len(block) >= MIN_RUN_PERIODS and len(block) * PERIOD <= MAX_RUN:
            kwh = sum(kw for _, kw in block) * PERIOD.total_seconds() / 3600.0
            runs.append(HotWaterRun(block[0][0], block[-1][0] + PERIOD, kwh))
        block.clear()

    for start in sorted(periods):
        kw = periods[start]
        if kw >= found.hot_water_kw and (not block or start - block[-1][0] == PERIOD):
            block.append((start, kw))
            continue
        close()
        if kw >= found.hot_water_kw:
            block.append((start, kw))
    close()
    return runs


def mode_runs(periods: Mapping[datetime, float], mode: DhwMode) -> list[HotWaterRun]:
    """The runs the hot-water mode read on, each with the meter's energy over it (see the module)."""
    runs: list[HotWaterRun] = []
    hours = PERIOD.total_seconds() / 3600.0
    for begin, finish in mode.on:
        kwh = 0.0
        seen = False
        for start, kw in periods.items():
            share = _within(((begin, finish),), start, start + PERIOD) / PERIOD
            if share > 0:
                seen = True
                kwh += kw * hours * share
        if seen:
            runs.append(HotWaterRun(begin, finish, kwh))
    return runs


def runs_with(periods: Mapping[datetime, float], found: Levels | None, mode: DhwMode | None) -> list[HotWaterRun]:
    """The hot-water runs: the plateaus' (`hot_water_runs`) without a mode, else the mode's and the plateaus' that lie
    mostly where the mode did not read (see the module)."""
    plateaus = [] if found is None else hot_water_runs(periods, found)
    if mode is None:
        return plateaus
    kept = [run for run in plateaus if mode.known_within(run.start, run.end) * 2 < run.end - run.start]
    return sorted([*mode_runs(periods, mode), *kept], key=lambda run: run.start)


@dataclass(frozen=True, slots=True)
class DaySplit:
    """A day's heat pump energy so far: heat, hot water and the runs (kWh); `hot_water_kwh` is `None` when the
    split cannot be made (no baseline yet), the energy then all heat."""

    total_kwh: float
    heat_kwh: float
    hot_water_kwh: float | None
    runs: tuple[HotWaterRun, ...]
    baseline_kw: float | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "total_kwh": round(self.total_kwh, 3),
            "heat_kwh": round(self.heat_kwh, 3),
            "hot_water_kwh": None if self.hot_water_kwh is None else round(self.hot_water_kwh, 3),
            "runs": [run.as_dict() for run in self.runs],
            "baseline_kw": None if self.baseline_kw is None else round(self.baseline_kw, 3),
        }


def split_day(window: Mapping[datetime, float], day_start: datetime, day_end: datetime, mode: DhwMode | None = None) -> DaySplit:
    """The day's periods (`day_start`..`day_end`) split, the levels learned on the whole `window` (the last day); with
    the pump's hot-water `mode`, its runs where it read (see the module)."""
    day = {start: kw for start, kw in window.items() if day_start <= start < day_end}
    total = sum(day.values()) * PERIOD.total_seconds() / 3600.0
    found = levels(window)
    if found is None and (mode is None or not mode.known):
        return DaySplit(total, total, None, (), None)
    runs = tuple(run for run in runs_with(window, found, mode) if day_start <= run.start < day_end)
    hot = sum(run.kwh for run in runs)
    return DaySplit(total, max(0.0, total - hot), hot, runs, None if found is None else found.baseline_kw)


def state_now(kw: float | None, found: Levels | None, last_period_kw: float | None = None) -> str | None:
    """What the pump does by its power now: `hot_water` (now and over the last 5-minute period: a compressor start
    is no run), `heating` or `idle`; `None` without a reading or levels."""
    if kw is None or found is None:
        return None
    if kw >= found.hot_water_kw and last_period_kw is not None and last_period_kw >= found.hot_water_kw:
        return STATE_HOT_WATER
    if kw >= found.running_kw:
        return STATE_HEATING
    return STATE_IDLE
