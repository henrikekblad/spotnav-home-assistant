"""The battery plan's next day as time-of-use windows, and the table that runs them (see the package).

Only the plan's grid charges and sales become windows; everything else is a neutral slot in which the battery covers
the house down to its floor as in its own mode (a hold, and a discharge for the house without storing, stay the
limits recipe's live writes, `commands.DEYE_CONTROL`). The six slots form a daily ring from 00:00: a window is its
start and its end, so at most five boundaries besides midnight. Windows are rounded inward to the table's five
minutes, those shorter than `MIN_WINDOW_MIN` dropped, and while the boundaries do not fit the window with the least
energy is dropped (the plan then runs less of what it planned, never more)."""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final

from ..plan_model import ACTION_EXPORT_DISCHARGE, ACTION_GRID_CHARGE
from .registers import LV_MAX_V, SLOTS, STEP_MIN, TouMap
from .table import MASK_ON, Table, hhmm, minute_of, with_grid_bits, with_mask_days

#: How far ahead windows are taken from the plan.
HORIZON: Final = timedelta(hours=24)
#: The shortest window kept (minutes).
MIN_WINDOW_MIN: Final = 10
DAY_MIN: Final = 1440


@dataclass(frozen=True, slots=True)
class PlanStep:
    """One step of the plan as the compiler reads it (`plan_model.SlotDecision`'s fields)."""

    start: datetime
    end: datetime
    action: str
    battery_kw: float
    soc_end_pct: float


@dataclass(frozen=True, slots=True)
class Window:
    """A grid charge or sale on the day's ring: minutes of the day, `end` after `start` (never across midnight)."""

    kind: str
    start: int
    end: int
    #: The SoC the window charges up to or sells down to (%).
    soc_pct: float
    #: The largest power the plan asks for in it (kW).
    kw: float
    energy_kwh: float


def windows(steps: Iterable[PlanStep], now: datetime) -> list[Window]:
    """The plan's grid charges and sales in the next `HORIZON`, merged where they run on, split at midnight, rounded
    inward to the table's step, short ones dropped."""
    until = now + HORIZON
    runs: list[list[PlanStep]] = []
    for step in sorted(steps, key=lambda item: item.start):
        if step.action not in (ACTION_GRID_CHARGE, ACTION_EXPORT_DISCHARGE) or step.end <= now or step.start >= until:
            continue
        if runs and runs[-1][-1].action == step.action and runs[-1][-1].end == step.start:
            runs[-1].append(step)
        else:
            runs.append([step])
    out: list[Window] = []
    for run in runs:
        start, end = max(run[0].start, now), min(run[-1].end, until)
        kw = max(abs(step.battery_kw) for step in run)
        energy = sum(
            abs(step.battery_kw) * (min(step.end, end) - max(step.start, start)).total_seconds() / 3600.0
            for step in run if step.end > start and step.start < end
        )
        local_start = start.astimezone(now.tzinfo)
        first = local_start.hour * 60 + local_start.minute + local_start.second / 60.0
        length = (end - start).total_seconds() / 60.0
        pieces = [(first, min(first + length, DAY_MIN))]
        if first + length > DAY_MIN:
            pieces.append((0.0, first + length - DAY_MIN))
        for low, high in pieces:
            rounded_start = int(math.ceil(low / STEP_MIN - 1e-9)) * STEP_MIN
            rounded_end = int(math.floor(high / STEP_MIN + 1e-9)) * STEP_MIN
            if rounded_end - rounded_start < MIN_WINDOW_MIN:
                continue
            share = (rounded_end - rounded_start) / length if length > 0 else 0.0
            out.append(Window(run[0].action, rounded_start, rounded_end, run[-1].soc_end_pct, kw, energy * share))
    return _fit(out)


def _boundaries(items: Sequence[Window]) -> set[int]:
    return {0} | {window.start for window in items} | {window.end % DAY_MIN for window in items}


def _fit(items: list[Window]) -> list[Window]:
    """Windows that do not overlap on the ring (the later one is cut, or dropped), then as many as fit in six slots."""
    kept: list[Window] = []
    for window in sorted(items, key=lambda item: (item.start, item.end)):
        if kept and window.start < kept[-1].end:
            window = Window(window.kind, kept[-1].end, window.end, window.soc_pct, window.kw, window.energy_kwh)
            if window.end - window.start < MIN_WINDOW_MIN:
                continue
        kept.append(window)
    while len(_boundaries(kept)) > SLOTS:
        kept.remove(min(kept, key=lambda item: item.energy_kwh))
    return kept


@dataclass(frozen=True, slots=True)
class Limits:
    """What bounds the table now (see `build`)."""

    #: The grid charge's HA-down cap (kW, `gate.grid_charge_cap_kw` with the acceptance never counted).
    charge_cap_kw: float
    #: The sale's bound (kW): the export side's fuse rule now and the battery's rating.
    sale_cap_kw: float
    #: The most the inverter may export in all, sun and battery (W): the fuse less the margin on its phases; max sell
    #: power is lowered to it while SpotNav sells, never raised.
    export_bound_w: int
    #: The SoC floor of a neutral slot (%): the battery's own low SoC and the plan's floor, whichever is higher.
    floor_pct: float


def charge_current_a(kw: float, tou_map: TouMap) -> int:
    """A grid charge power as the grid charge current (A, rounded down) at the highest LV voltage (`LV_MAX_V`)."""
    if not math.isfinite(kw) or kw <= 0:
        return 0
    from .registers import CURRENT_MAX_A  # noqa: PLC0415 - one table, read here only

    return max(0, min(int(math.floor(kw * 1000.0 / LV_MAX_V)), CURRENT_MAX_A[tou_map.family]))


def owner_slot(found: Table, minute: int) -> int | None:
    """The slot of the table as found (the owner's) that runs at `minute`, `None` when the owner's table was off
    (its mask's bit 0): its values then meant nothing and a neutral slot is the floor at the largest power."""
    if not found.mask & MASK_ON:
        return None
    starts = [minute_of(value) for value in found.times]
    best: int | None = None
    for index, start in enumerate(starts):
        if start <= minute and (best is None or start >= starts[best]):
            best = index
    if best is None:
        # Before the first start: the slot that started last the day before runs on.
        best = max(range(len(starts)), key=lambda index: starts[index])
    return best


def build(
    found: Table, tou_map: TouMap, items: Sequence[Window], limits: Limits, today: datetime,
    keep_times: Sequence[int] | None = None, sell_bit: int = 0,
) -> Table:
    """The table that runs `items` (see the module), from `found`, the table as the owner left it (the snapshot):
    slot 1 at 00:00, the boundaries in order, a long neutral span split to fill six slots; a charge slot with the
    grid bit and its target, a sale slot with its power and target, every other slot neutral: no grid bit, and the
    owner's own target and power at that hour where the owner's table was on (`owner_slot`), else the floor at the
    largest power found. Each slot keeps the found slot's other source bits (generator, mode, sell). The grid charge
    current at the charge cap (0 without a charge window), max sell at most the export bound while a sale is planned
    (else as found), and the mask on for today and tomorrow by the inverter's clock (`today`). `keep_times`: the
    times as written, kept where every boundary of `items` is one of them (no time is written for a window that only
    ended). `sell_bit`: the per-slot sell flag set on a sale slot, where the hardware test's sale step found it
    needed."""
    points = sorted(_boundaries(items))
    if keep_times is not None and len(keep_times) == SLOTS and set(points) <= {minute_of(t) for t in keep_times}:
        # The slots as written: only their values change (a window that ended, a renewal), never the times.
        points = [minute_of(value) for value in keep_times]
    while len(points) < SLOTS:
        spans = [((points[(i + 1) % len(points)] - points[i]) % DAY_MIN or DAY_MIN, i) for i in range(len(points))]
        length, index = max(spans)
        middle = (points[index] + (length // 2) // STEP_MIN * STEP_MIN) % DAY_MIN
        if middle in points:
            break
        points = sorted({*points, middle})
    neutral_power = max(found.powers) if found.powers else 0
    floor = int(math.ceil(min(max(limits.floor_pct, 0.0), 100.0)))
    socs: list[int] = []
    powers: list[int] = []
    grid: list[bool] = []
    for point in points:
        window = next((item for item in items if item.start <= point < item.end), None)
        if window is None:
            own = owner_slot(found, point)
            if own is None:
                socs.append(floor)
                powers.append(neutral_power)
            else:
                # The owner's own table ran: outside SpotNav's windows the battery does what it did at this hour.
                socs.append(max(floor, min(100, found.socs[own])))
                powers.append(found.powers[own])
            grid.append(False)
        elif window.kind == ACTION_GRID_CHARGE:
            socs.append(max(floor, min(100, int(math.floor(window.soc_pct)))))
            powers.append(neutral_power)
            grid.append(True)
        else:
            socs.append(max(floor, min(100, int(math.ceil(window.soc_pct)))))
            powers.append(max(0, int(math.floor(min(window.kw, limits.sale_cap_kw) * 1000.0))))
            grid.append(False)
    charging = any(item.kind == ACTION_GRID_CHARGE for item in items)
    selling = any(item.kind == ACTION_EXPORT_DISCHARGE for item in items)
    sources = with_grid_bits(found.sources, tuple(grid))
    if sell_bit:
        sale_slot = [
            any(item.kind == ACTION_EXPORT_DISCHARGE and item.start <= point < item.end for item in items)
            for point in points
        ]
        sources = tuple(source | sell_bit if sale else source for source, sale in zip(sources, sale_slot))
    return Table(
        mask=with_mask_days(found.mask, (today.date(), (today + timedelta(days=1)).date())),
        times=tuple(hhmm(point) for point in points),
        powers=tuple(powers), socs=tuple(socs),
        sources=sources,
        grid_current=charge_current_a(limits.charge_cap_kw, tou_map) if charging else 0,
        max_sell=min(found.max_sell, max(limits.export_bound_w, 0)) if selling else found.max_sell,
    )
