"""The house battery plan: what to do with the battery in each slot of the next 24-48 h, and what it saves.

Pure: no `hass`, no clock, no storage. A shadow: it plans and prices, it writes nothing (wave 1 of 3.0).

* **Search.** Dynamic programming over the stored energy, backwards from the horizon. The stored energy between the
  floor (`min_soc_pct`) and the ceiling (`max_soc_pct`) is cut into `soc_steps` steps; the value of the energy a slot
  ends with is read off that grid by linear interpolation, so an action need not land on a step. Forwards, the plan
  then follows the exact energy from `soc_now_pct`, picking in each slot the action with the least cost now plus
  value-to-go.
* **Actions** (`plan_model.ACTIONS`): self-consumption, grid charge at a share of the rated charge power, hold (no
  discharge), discharge to the house only, and, behind `allow_export_discharge`, discharge for export. Actions that
  come to the same battery power are tried once, in that order, and a tie keeps the earlier one: the plan only
  leaves self-consumption for a real gain.
* **Bounds.** Never below the floor or above the ceiling; the AC power within the rated charge and discharge power
  and within what the energy left allows. Never an import above the slot's cap: an action that would break it is cut
  back (less charge, or more discharge), and a slot where even a full discharge cannot keep under it is marked
  `over_cap` (the house breaks the cap there, never the plan). An export above its cap is cut back the same way; sun
  that still does not fit is curtailed.
* **The demand charge** (`PlanSlot.soft_cap_kw`, `peak_price`, `peak_day`; `plans/v3_power_tariff.md` §3): the bill
  counts each day's highest hour, so the plan charges only what raises the day's peak: a slot whose import takes the
  day's highest so far (`PlanRequest.peak_now_kw` for the running day, else nothing) above both it and the slot's
  soft ceiling S costs `peak_price · (max(new peak, S) − max(old peak, S))`, on top of the energy (`PlanRun.demand`,
  reported apart like the wear but money). The search carries the day's peak as a second state from a day's second
  priced slot to its last, at `PlanRequest.peak_steps` steps between the day's lowest ceiling and the highest import
  its slots can reach, read off by linear interpolation as the energy is; forwards it follows the exact peak. A
  quarter's import stands for its hour's mean (the cautious side when the quarters of an hour differ). One action
  more in a priced slot, `ACTION_SHAVE`: discharge just enough to bring the grid down to the ceiling, or to the day's
  peak so far where that is higher. A request without a priced ceiling is planned exactly as before.
* **Money.** Import at `buy`, export at `sell`. The cycle cost (`cycle_cost` per kWh charged or discharged) steers the
  search against churn but is reported apart (`wear`), never as money; so does the spread gate's margin
  (`export_hurdle` per kWh the battery sells, reported as `hurdle`).
* **House first** (`export_reserve`, the spread gate's): a sale from the battery stops at what the house's deficit
  needs from the next slot until the next cheap hours (`house_reserve_kwh`: a slot whose buy price is among the
  horizon's cheapest `CHEAP_SHARE`), so only the surplus beyond it is sold.
* **Modes** (`plan_model.MODE_DEFS`, `plan_mode`): a mode sets the wear, and whether and how the battery may sell;
  Self-consumption does not plan at all (its plan is the baseline).
* **The horizon's end.** A kWh still stored at the end is worth `end_value`, so the plan neither empties the battery
  nor fills it for nothing at the horizon. By default (`default_end_value`) the lesser of two: what it gives back
  later (the horizon's median buy price times the round trip), and what putting it back would cost. The refill is
  priced on the last `REFILL_DAYS` days of prices before the horizon's end, the part of them that has passed
  included (`PlanRequest.earlier_prices`): each day's cheapest hours, the dearest of the days (at least
  `REFILL_MIN_DAYS` of them, else no refill is counted on), plus the wear of the charge, over the charge's
  efficiency. A tariff with the same cheap window every night gives that window's price, so the plan does not sit
  on a full battery through hours dearer than the window. Spot prices, whose cheap hours differ from day to day,
  seldom give less than the first. No sale price enters: a refill that comes before the sale bounds the value just
  the same.

  *The marginal kWh.* One value stands for every kWh left, so it is the price of the kWh the plan weighs at the
  margin: one kWh more left at the end is one kWh less that the next refill must buy, and the refill buys only what
  the next day takes from the battery, in its cheapest hours. So the hours priced are as many as put back the
  house's daily need (`daily_need_kwh`: its deficit after the sun over the horizon, per day, at most the battery from
  its floor; at least `REFILL_MIN_HOURS`), and the last of them is where the marginal kWh is bought; their mean is
  the refill's price. A house that empties the battery every day (a Nordic winter) prices the whole battery, as
  before; one that takes less prices fewer, cheaper hours, so a slow charger's window that cannot fill the whole
  battery is no longer priced as if it spilled into the day rate (a Victron Multi at 5.6 kW on a 30 kWh bank fills
  16 kWh in the three cheap hours of Octopus Flux, and the house takes less than that in a day).
  The prices are the buy prices with every fee, so a grid fee's night rate shapes the window. The power is what the
  site may draw for the refill (`refill_power_kw`): the rated charge power, cut in the horizon's cheap hours to what
  the fuse, the import target and a priced demand charge's ceiling leave above the site's own draw, so a ceiling
  that slows the refill widens its window (not the grid-charge cap, see `refill_power_kw`).
* **Baseline.** The same slots with self-consumption only; `BatteryPlan.savings` is the difference with the end
  values counted.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Callable, Iterable, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, NamedTuple

from ..planning.planner import FiscalChoice, effective_minor_per_kwh
from .plan_model import (
    ACTION_DISCHARGE_HOUSE,
    ACTION_EXPORT_DISCHARGE,
    ACTION_GRID_CHARGE,
    ACTION_HOLD,
    ACTION_SELF_CONSUME,
    ACTION_SHAVE,
    DEFAULT_SELL_MARGIN,
    EXPORT_OFF,
    BatteryFigures,
    BatteryMode,
    BatteryParams,
    BatteryPlan,
    PlanRequest,
    PlanRun,
    PlanSlot,
    SlotDecision,
    SlotFigures,
)

#: Two battery powers closer than this are the same action (kW).
_SAME_KW = 1e-6
#: A gain smaller than this does not move the plan off an earlier action (minor units).
_TIE = 1e-6
#: The next cheap hours for house first: a slot whose buy price is among this share of the horizon's cheapest.
CHEAP_SHARE = 0.25
#: The days of prices before the horizon's end whose refill price is looked at (`default_end_value`).
REFILL_DAYS = 3
#: A day of prices says what a refill costs only when it covers this many hours (a 23-hour day does).
REFILL_MIN_H = 22.5
#: A refill is counted on only when at least this many days show what it costs.
REFILL_MIN_DAYS = 2
#: The least a refill is sized for (hours of charge): the cheapest slot's price stands when the house needs nothing.
REFILL_MIN_HOURS = 0.25


#: A battery as the arithmetic below takes it: as given, or its figures worked out once for a whole plan.
_Battery = BatteryParams | BatteryFigures
#: A slot likewise: as given, or with its hours and net load worked out once.
_Slot = PlanSlot | SlotFigures


class _Outcome(NamedTuple):
    action: str
    battery_kw: float
    grid_kw: float
    soc_end_kwh: float
    cost: float
    wear: float
    over_cap: bool
    curtailed_kwh: float
    hurdle: float = 0.0
    peak: float = 0.0


def buy_prices(spot_major_per_kwh: Sequence[float], starts: Sequence[datetime], fiscal: FiscalChoice) -> list[float]:
    """The import price per slot as SpotNav plans a charger against it (minor per kWh, every fee and VAT)."""
    return [effective_minor_per_kwh(spot, fiscal, start) for spot, start in zip(spot_major_per_kwh, starts)]


def sell_prices(
    spot_major_per_kwh: Sequence[float], credit_minor_per_kwh: float = 0.0, fixed_minor_per_kwh: float | None = None
) -> list[float]:
    """What an exported kWh earns (minor per kWh): the spot price plus a fixed credit (negative for a fee), or a fixed
    price for every kWh (a feed-in tariff, `FiscalChoice.sell_fixed_minor_per_kwh`) in place of both where given."""
    if fixed_minor_per_kwh is not None:
        return [fixed_minor_per_kwh for _spot in spot_major_per_kwh]
    return [spot * 100 + credit_minor_per_kwh for spot in spot_major_per_kwh]


def refill_price(
    priced: Sequence[tuple[float, float]],
    battery: BatteryParams,
    charge_kw: float | None = None,
    need_kwh: float | None = None,
) -> float | None:
    """What a refill costs per kWh bought over [priced] (`(buy, hours)` pairs): the mean buy price of its cheapest
    hours, as many as put back [need_kwh] (stored; the whole battery from its floor when not given, and never more)
    at [charge_kw] (the power the site may draw for it, `refill_power_kw`; the rated charge power when not given),
    at least `REFILL_MIN_HOURS`: the marginal kWh's price (see the module). `None` when [priced] covers less than
    `REFILL_MIN_H` (a part of a day does not show the day's cheap hours), and `None` for a battery that cannot
    charge (no charge power or efficiency: no refill to price)."""
    if sum(hours for _buy, hours in priced) < REFILL_MIN_H:
        return None
    power = battery.max_charge_kw if charge_kw is None else min(battery.max_charge_kw, charge_kw)
    if power <= 0 or battery.charge_efficiency <= 0:
        return None
    room = battery.max_kwh - battery.min_kwh
    stored = room if need_kwh is None else max(0.0, min(room, need_kwh))
    need = max(REFILL_MIN_HOURS, stored / (power * battery.charge_efficiency))
    cost = seen = 0.0
    for buy, hours in sorted(priced):
        take = min(hours, need - seen)
        if take <= 0:
            break
        cost += buy * take
        seen += take
    return cost / seen if seen > 0 else None


def end_worth(
    typical_buy: float,
    days: Iterable[Sequence[tuple[float, float]]],
    battery: BatteryParams,
    cycle_cost: float = 0.0,
    charge_kw: float | None = None,
    need_kwh: float | None = None,
) -> float:
    """What a kWh still stored when the prices end is worth (minor per kWh stored), see the module.

    The lesser of what it gives back ([typical_buy] times the round trip) and what putting it back would cost: the
    refill price of each of [days] (`refill_price`, each a day of `(buy, hours)` pairs), the dearest of them (the
    refill the site can count on), never below nothing, with [cycle_cost] for the charge, over the charge's
    efficiency. A day too short to say is left out; with fewer than `REFILL_MIN_DAYS` left (one day's cheap hours
    are no refill to count on), only the first counts. [charge_kw] and [need_kwh]: the power the refill may draw
    and the energy it puts back (`refill_price`)."""
    use = typical_buy * battery.round_trip_efficiency
    refills = [price for price in (refill_price(day, battery, charge_kw, need_kwh) for day in days) if price is not None]
    if len(refills) < REFILL_MIN_DAYS:
        return use
    return min(use, (max(0.0, max(refills)) + cycle_cost) / battery.charge_efficiency)


def default_end_value(
    slots: Sequence[PlanSlot],
    battery: BatteryParams,
    cycle_cost: float = 0.0,
    earlier: Sequence[tuple[datetime, datetime, float]] = (),
) -> float:
    """A kWh left at the horizon (`end_worth`): the horizon's median buy price less the round trip's loss, at
    most what a refill costs on each of the `REFILL_DAYS` days of prices before the horizon's end. [earlier] is the
    prices before the horizon as `(start, end, buy)`, for the part of those days that has passed."""
    last = slots[-1].end
    days: list[list[tuple[float, float]]] = [[] for _ in range(REFILL_DAYS)]
    spans = [(slot.start, slot.end, slot.buy) for slot in slots]
    for start, end, buy in (*earlier, *spans):
        index = int((last - end).total_seconds() // 86400)
        if 0 <= index < REFILL_DAYS and end > start and math.isfinite(buy):
            days[index].append((buy, (end - start).total_seconds() / 3600.0))
    typical = statistics.median(slot.buy for slot in slots)
    power, need = refill_power_kw(slots, battery), daily_need_kwh(slots, battery)
    return end_worth(typical, days, battery, cycle_cost, power, need)


def daily_need_kwh(slots: Sequence[PlanSlot], battery: BatteryParams) -> float:
    """What the house takes from a battery in a day (kWh stored): its deficit after the sun (`house_kw` less
    `solar_kw`, the car left out: not every plant discharges into it) over the horizon, per 24 hours, over the
    discharge's efficiency; at most the battery from its floor."""
    hours = sum((slot.end - slot.start).total_seconds() for slot in slots) / 3600.0
    if hours <= 0:
        return battery.max_kwh - battery.min_kwh
    deficit = sum(max(0.0, slot.house_kw - slot.solar_kw) * (slot.end - slot.start).total_seconds() / 3600.0
                  for slot in slots)
    efficiency = battery.discharge_efficiency if battery.discharge_efficiency > 0 else 1.0
    return min(battery.max_kwh - battery.min_kwh, deficit * 24.0 / hours / efficiency)


def refill_power_kw(slots: Sequence[PlanSlot], battery: BatteryParams) -> float:
    """The charge power a refill can count on (kW): in each of the horizon's cheap slots (the `CHEAP_SHARE` of them
    with the lowest buy price), the rated charge power cut to what the site's ceilings leave once its own draw (house
    and car less sun) is met: the import cap (fuse or import target; the charge's own where the slot has one,
    `PlanSlot.charge_import_cap_kw`: the tightest phase less the fuse guard's margin, as the live clamp sizes a
    charge) and, under a priced demand charge, the hour's soft ceiling; the mean of those, weighted by the slots' hours. A site without ceilings gets the rated charge power.
    The grid-charge cap (`PlanSlot.grid_charge_cap_kw`) is left out: it is what SpotNav's own control may command now,
    laid over every slot (0 where no control is set up), not what the site can draw for next night's refill, which
    the battery's own schedule may do as well."""
    ranked = sorted(slots, key=lambda slot: slot.buy)
    cheap = ranked[: max(1, math.ceil(len(ranked) * CHEAP_SHARE))]
    power = hours = 0.0
    for slot in cheap:
        draw = slot.house_kw + slot.car_kw - slot.solar_kw
        room = battery.max_charge_kw
        cap = slot.import_cap_kw if slot.charge_import_cap_kw is None else slot.charge_import_cap_kw
        if cap is not None:
            room = min(room, cap - draw)
        if slot.soft_cap_kw is not None and slot.peak_price > 0:
            room = min(room, slot.soft_cap_kw - draw)
        span = (slot.end - slot.start).total_seconds() / 3600.0
        power += max(0.0, room) * span
        hours += span
    return power / hours if hours > 0 else battery.max_charge_kw


def _limits(slot: _Slot, battery: _Battery, soc_kwh: float) -> tuple[float, float]:
    """The AC charge and discharge power open in [slot] at [soc_kwh]: rated power (the sun's part of a charge at most
    `BatteryParams.sun_charge_cap_kw`), bounded by the energy left (the room counted with the sun's surplus charged
    first, at its own share, `BatteryParams.sun_charge_efficiency`)."""
    hours = slot.hours
    surplus = max(0.0, -slot.net_kw)
    room = battery.charge_for_room(battery.max_kwh - soc_kwh, surplus, hours)
    charge_lim = max(0.0, min(battery.charge_limit_kw(surplus), room))
    discharge_lim = max(
        0.0, min(battery.max_discharge_kw, (soc_kwh - battery.min_kwh) * battery.discharge_efficiency / hours)
    )
    return charge_lim, discharge_lim


def action_power(
    slot: _Slot,
    battery: _Battery,
    soc_kwh: float,
    action: str,
    charge_kw: float = 0.0,
    limits: tuple[float, float] | None = None,
) -> float:
    """The AC battery power [action] asks for in [slot] at [soc_kwh], before the grid's caps.

    Every action but a grid charge follows the slot's load and sun, so a plan made on a forecast is run against
    what really happens by calling this with the real slot. A grid charge asks for [charge_kw] (or the sun's whole
    surplus, if more). A discharge for export asks for all it can, or at most [charge_kw]'s size when one is given
    (the planned kW, which house first may have held below that). A shave discharges into the deficit above the
    slot's soft ceiling, or (replaying a plan, where [charge_kw] is the planned kW) as much as was planned, never more
    than the deficit; with nothing to shave it stores a sun surplus as a hold does.

    [limits] is `_limits` of the same slot, battery and energy where the caller already has it (the search asks for
    several actions from one point).
    """
    charge_lim, discharge_lim = _limits(slot, battery, soc_kwh) if limits is None else limits
    net = slot.net_kw
    surplus = max(0.0, -net)
    deficit = max(0.0, net)
    if action == ACTION_SELF_CONSUME:
        return min(surplus, charge_lim) if net <= 0 else -min(deficit, discharge_lim)
    if action == ACTION_HOLD:
        return min(surplus, charge_lim)
    if action == ACTION_DISCHARGE_HOUSE:
        return -min(deficit, discharge_lim)
    if action == ACTION_GRID_CHARGE:
        want = max(charge_kw, surplus)
        # What control would run: it commands the battery at most the cap in all (`gate.restricted`), the sun's
        # surplus included. Under the cap the charge is the cap; where the cap is not above the surplus it is the
        # surplus alone, a hold, and the search drops the duplicate. The sun's own charge is never held back.
        if slot.grid_charge_cap_kw is not None:
            want = max(surplus, min(want, slot.grid_charge_cap_kw))
        # What the fuse guard lets the charge take (`PlanSlot.charge_import_cap_kw`): the grid at most the cap.
        if slot.charge_import_cap_kw is not None:
            want = max(surplus, min(want, slot.charge_import_cap_kw - net))
        return min(charge_lim, want)
    if action == ACTION_EXPORT_DISCHARGE:
        return -min(discharge_lim, abs(charge_kw)) if charge_kw else -discharge_lim
    if action == ACTION_SHAVE:
        if charge_kw:
            want = abs(charge_kw)
        elif slot.soft_cap_kw is not None:
            want = max(0.0, net - slot.soft_cap_kw)
        else:
            want = 0.0
        return -min(deficit, want, discharge_lim) if want > 0 else min(surplus, charge_lim)
    raise ValueError(f"unknown action {action!r}")


def house_reserve_kwh(slots: Sequence[PlanSlot], battery: BatteryParams) -> list[float]:
    """Per slot: the stored kWh the house's deficit needs after it until the next cheap hours (the first later slot
    whose buy price is among the horizon's cheapest `CHEAP_SHARE`; the horizon's end when none), at most the
    battery's span. A slot's own deficit is not in it: a discharge for export covers that as it runs."""
    buys = sorted(slot.buy for slot in slots)
    cheap = buys[max(0, math.ceil(len(buys) * CHEAP_SHARE) - 1)] if buys else 0.0
    eff = battery.discharge_efficiency
    span = battery.max_kwh - battery.min_kwh
    out = [0.0] * len(slots)
    need = 0.0
    for index in range(len(slots) - 1, -1, -1):
        out[index] = min(span, need)
        slot = slots[index]
        need = 0.0 if slot.buy <= cheap else need + max(0.0, slot.net_kw) * slot.hours / eff
    return out


def _reserves(request: PlanRequest) -> list[float] | None:
    """House first's reserve per slot when the request keeps one, else `None`."""
    if request.allow_export_discharge and request.export_reserve:
        return house_reserve_kwh(request.slots, request.battery)
    return None


def _candidates(
    slot: _Slot,
    battery: _Battery,
    soc_kwh: float,
    request: PlanRequest,
    reserve: float | None = None,
    limits: tuple[float, float] | None = None,
) -> list[tuple[str, float]]:
    """The actions open in [slot] at [soc_kwh], as (action, wanted AC battery power), duplicates dropped. With a
    [reserve] (house first), a discharge for export leaves at least that much stored above the floor, and is not
    open where that leaves nothing beyond the slot's own deficit. [limits] as in `action_power`."""
    if limits is None:
        limits = _limits(slot, battery, soc_kwh)
    wanted = [
        (action, action_power(slot, battery, soc_kwh, action, 0.0, limits))
        for action in (ACTION_SELF_CONSUME, ACTION_HOLD, ACTION_DISCHARGE_HOUSE)
    ]
    for share in request.charge_shares:
        power = action_power(slot, battery, soc_kwh, ACTION_GRID_CHARGE, share * battery.max_charge_kw, limits)
        wanted.append((ACTION_GRID_CHARGE, power))
    if request.allow_export_discharge:
        power = action_power(slot, battery, soc_kwh, ACTION_EXPORT_DISCHARGE, 0.0, limits)
        if reserve is not None:
            room = max(0.0, (soc_kwh - battery.min_kwh - reserve) * battery.discharge_efficiency / slot.hours)
            power = max(power, -room)
        if reserve is None or -power > max(0.0, slot.net_kw) + _SAME_KW:
            wanted.append((ACTION_EXPORT_DISCHARGE, power))
    if slot.priced_ceiling and slot.net_kw > (slot.soft_cap_kw or 0.0):
        wanted.append((ACTION_SHAVE, action_power(slot, battery, soc_kwh, ACTION_SHAVE, 0.0, limits)))

    out: list[tuple[str, float]] = []
    for candidate in wanted:
        power = candidate[1]
        for _, seen in out:
            if not abs(power - seen) > _SAME_KW:
                break
        else:
            out.append(candidate)
    return out


def _apply(
    slot: _Slot,
    battery: _Battery,
    soc_kwh: float,
    action: str,
    power: float,
    cycle_cost: float,
    export_hurdle: float = 0.0,
    limits: tuple[float, float] | None = None,
) -> _Outcome:
    """Run [action] at [power] for one slot, with the grid's caps enforced, and price it. [limits] as in
    `action_power`."""
    hours = slot.hours
    _charge_lim, discharge_lim = _limits(slot, battery, soc_kwh) if limits is None else limits
    net = slot.net_kw
    over_cap = False
    curtailed = 0.0

    grid = net + power
    cap = slot.import_cap_kw
    if cap is not None and grid > cap:
        power = max(power - (grid - cap), -discharge_lim)
        grid = net + power
        over_cap = grid > cap + _SAME_KW
    cap = slot.export_cap_kw
    if cap is not None and grid < -cap:
        if power < 0:
            power = min(0.0, power + (-cap - grid))
            grid = net + power
        if grid < -cap:
            curtailed = (-cap - grid) * hours
            grid = -cap

    # A charge takes the sun's surplus first (the sun's round trip on a DC bus), the grid's for the rest.
    stored = battery.stored_kwh(power, -net, hours)
    soc_end = min(battery.max_kwh, max(min(soc_kwh, battery.min_kwh), soc_kwh + stored))
    if grid >= 0:
        cost = grid * hours * slot.buy
    else:
        cost = grid * hours * slot.sell
    wear = abs(power) * hours * cycle_cost
    # What the battery itself sold: its discharge beyond the site's own deficit.
    sold = max(0.0, min(-power, -grid)) * hours
    return _Outcome(action, power, grid, soc_end, cost, wear, over_cap, curtailed, sold * export_hurdle)


def _kept_action(slot: _Slot, action: str, power: float) -> str:
    """The action a kept first slot runs: a grid charge the slot's grid charge cap leaves nothing of (its power is the
    sun's surplus alone) is a hold, as control would run it."""
    if (
        action == ACTION_GRID_CHARGE
        and (slot.grid_charge_cap_kw is not None or slot.charge_import_cap_kw is not None)
        and power <= max(0.0, -slot.net_kw) + _SAME_KW
    ):
        return ACTION_HOLD
    return action


def run_slot(
    slot: PlanSlot, battery: BatteryParams, soc_kwh: float, action: str, power_kw: float, cycle_cost: float = 0.0
) -> SlotDecision:
    """[action] at [power_kw] run for one slot from [soc_kwh], with the grid's caps enforced: what it costs and
    where it leaves the battery (`soc_end_pct`). For replaying a plan against what really happened."""
    return _decision(slot, battery, _apply(slot, battery, soc_kwh, action, power_kw, cycle_cost))


class _Grid:
    """The stored-energy grid the search runs on, with linear interpolation between its points."""

    def __init__(self, battery: BatteryParams, steps: int) -> None:
        self.low = battery.min_kwh
        self.high = battery.max_kwh
        self.steps = steps
        self.step = (self.high - self.low) / steps
        self.points = [self.low + self.step * k for k in range(steps + 1)]

    def value(self, values: Sequence[float], soc_kwh: float) -> float:
        position = (soc_kwh - self.low) / self.step
        if position <= 0:
            return values[0]
        if position >= self.steps:
            return values[-1]
        k = int(position)
        frac = position - k
        return values[k] + (values[k + 1] - values[k]) * frac


def _best(
    slot: _Slot,
    request: PlanRequest,
    soc_kwh: float,
    after: Sequence[float],
    grid: _Grid,
    reserve: float | None = None,
    figures: BatteryFigures | None = None,
) -> tuple[_Outcome, float]:
    battery = request.battery.figures() if figures is None else figures
    best: _Outcome | None = None
    best_total = 0.0
    limits = _limits(slot, battery, soc_kwh)
    cycle_cost, hurdle = request.cycle_cost, request.export_hurdle
    value = grid.value
    for action, power in _candidates(slot, battery, soc_kwh, request, reserve, limits):
        outcome = _apply(slot, battery, soc_kwh, action, power, cycle_cost, hurdle, limits)
        total = outcome.cost + outcome.wear + outcome.hurdle + outcome.peak + value(after, outcome.soc_end_kwh)
        if best is None or total < best_total - _TIE:
            best, best_total = outcome, total
    assert best is not None  # self-consumption is always open
    return best, best_total


def _decision(slot: _Slot, battery: BatteryParams, outcome: _Outcome) -> SlotDecision:
    return SlotDecision(
        start=slot.start,
        end=slot.end,
        action=outcome.action,
        battery_kw=outcome.battery_kw,
        grid_kw=outcome.grid_kw,
        soc_end_pct=outcome.soc_end_kwh / battery.usable_kwh * 100,
        cost=outcome.cost,
        over_cap=outcome.over_cap,
        curtailed_kwh=outcome.curtailed_kwh,
        demand=outcome.peak,
    )


def _run(decisions: list[SlotDecision], outcomes: list[_Outcome], battery: BatteryParams, soc_kwh: float) -> PlanRun:
    return PlanRun(
        decisions=tuple(decisions),
        cost=sum(o.cost for o in outcomes),
        wear=sum(o.wear for o in outcomes),
        end_soc_pct=soc_kwh / battery.usable_kwh * 100,
        hurdle=sum(o.hurdle for o in outcomes),
        demand=sum(o.peak for o in outcomes),
    )


def _slot_figures(request: PlanRequest) -> tuple[SlotFigures, ...]:
    """The request's slots with their hours and net load worked out once, for a pass over the horizon."""
    return tuple(slot.figures() for slot in request.slots)


def self_consumption(request: PlanRequest) -> PlanRun:
    """The baseline: every slot left to self-consumption, with the same caps and prices."""
    request.validate()
    battery = request.battery
    figures = battery.figures()
    soc = battery.usable_kwh * request.soc_now_pct / 100
    days = _PeakDays(request) if _priced(request) else None
    peak = 0.0
    decisions: list[SlotDecision] = []
    outcomes: list[_Outcome] = []
    for index, slot in enumerate(_slot_figures(request)):
        # Self-consumption alone: the first of `_candidates`, without working out the rest.
        limits = _limits(slot, figures, soc)
        power = action_power(slot, figures, soc, ACTION_SELF_CONSUME, 0.0, limits)
        outcome = _apply(slot, figures, soc, ACTION_SELF_CONSUME, power, request.cycle_cost, 0.0, limits)
        if days is not None:
            peak = days.start(index, peak)
            charge, peak = _raise(slot, peak, outcome.grid_kw)
            outcome = outcome._replace(peak=charge)
        decisions.append(_decision(slot, battery, outcome))
        outcomes.append(outcome)
        soc = outcome.soc_end_kwh
    return _run(decisions, outcomes, battery, soc)


def _end_value(request: PlanRequest) -> float:
    """The request's own end value, else `default_end_value` on its slots, wear and earlier prices."""
    if request.end_value is not None:
        return request.end_value
    return default_end_value(request.slots, request.battery, request.cycle_cost, request.earlier_prices)


def objective(run: PlanRun, battery: BatteryParams, end_value: float) -> float:
    """What the search minimises over a run: its money, wear, gate margin and demand charge above the soft ceilings,
    less the stored energy it leaves at `end_value`."""
    return run.cost + run.wear + run.hurdle + run.demand - run.end_kwh(battery) * end_value


def plan_battery(
    request: PlanRequest,
    *,
    keep: tuple[str, float] | None = None,
    keep_min_gain: float = 0.0,
    baseline: PlanRun | None = None,
) -> BatteryPlan:
    """The cheapest way through the horizon, and the baseline it is measured against.

    `keep` is the action (and, for a grid charge, its kW) a plan made before has for the first slot, the one running
    now. The new plan replaces it only when it is better by more than `keep_min_gain` (minor units, on the
    objective): a running action does not flip for a few öre (Predbat's `metric_min_improvement`). The plan then
    says whether it kept the action (`kept`) and what the new one would have gained (`keep_gain`).
    `baseline` is the self-consumption run to measure against (a mode's plan is measured against the battery's own
    floor, not the mode's); by default the request's own.
    """
    request.validate()
    battery = request.battery
    end_value = _end_value(request)
    grid = _Grid(battery, request.soc_steps)
    reserves = _reserves(request)
    if _priced(request):
        return _plan_peaks(request, keep, keep_min_gain, baseline, end_value, grid, reserves)

    values = _values_to_go(request, end_value, grid, reserves)
    best = _forward(request, values, grid, reserves=reserves)
    kept = False
    keep_gain: float | None = None
    if keep is not None:
        held = _forward(request, values, grid, first=keep, reserves=reserves)
        keep_gain = objective(held, battery, end_value) - objective(best, battery, end_value)
        if keep_gain <= keep_min_gain:
            best, kept = held, True
    return BatteryPlan(
        plan=best,
        baseline=self_consumption(request) if baseline is None else baseline,
        end_value=end_value,
        battery=battery,
        kept=kept,
        keep_gain=keep_gain,
    )


def _values_to_go(
    request: PlanRequest, end_value: float, grid: _Grid, reserves: Sequence[float] | None
) -> list[list[float]]:
    """Backwards: the value-to-go at each grid point before each slot (and, last, at the horizon: its end value).
    On numpy where Home Assistant has it (`_values_to_go_numpy`), else point by point; the same numbers either way."""
    figures = request.battery.figures()
    slots = _slot_figures(request)
    np = _numpy()
    if np is not None:
        return _values_to_go_numpy(np, request, slots, figures, end_value, grid, reserves)
    values: list[list[float]] = [[] for _ in range(len(slots) + 1)]
    values[-1] = [-end_value * point for point in grid.points]
    for index in range(len(slots) - 1, -1, -1):
        slot = slots[index]
        after = values[index + 1]
        reserve = None if reserves is None else reserves[index]
        values[index] = [_best(slot, request, point, after, grid, reserve, figures)[1] for point in grid.points]
    return values


#: numpy once looked for: the module, or `None` where it is not installed.
_NUMPY: list[Any] = []


def _numpy() -> Any:
    """numpy if this Python has it, looked for on the first plan (in the executor, not at import: its import is
    slow). The integration does not require it: Home Assistant's images ship it, a bare install may not."""
    if not _NUMPY:
        try:
            import numpy  # noqa: PLC0415
        except ImportError:
            _NUMPY.append(None)
        else:
            _NUMPY.append(numpy)
    return _NUMPY[0]


class _Tried(NamedTuple):
    """Every action of every slot at every grid point, on numpy (`_tried_numpy`): arrays of slot x action x point."""

    #: Where the action is tried at all: open there, and not the same power as an earlier one.
    kept: Any
    #: Per slot and action, whether it is tried at any point.
    live: list[list[bool]]
    grid_kw: Any
    #: Cost, wear and the gate's margin.
    money: Any
    #: Where the end energy falls on the grid: the step below (`_soc_at`), and the share of the way to the next.
    lower: Any
    share: Any
    #: The discharge open per slot and point (`_limits`).
    discharge_lim: Any
    #: `_apply` and `_soc_at` for powers of slot x anything x point, of the slots given: grid, money, lower, share.
    run: Callable[..., tuple[Any, Any, Any, Any]]


def _tried_numpy(
    np: Any,
    request: PlanRequest,
    slots: Sequence[SlotFigures],
    battery: BatteryFigures,
    grid: _Grid,
    reserves: Sequence[float] | None,
) -> _Tried:
    """What `_limits`, `_candidates` and `_apply` do, written over arrays of slot x action x grid point.

    Nothing of an action's power, cost and end energy depends on the value-to-go, so those are worked out for the
    whole horizon before the walk backwards. Each number comes from the same operations in the same order as point by
    point (IEEE doubles both ways). What is fixed per slot is worked out in plain Python, as there.
    """
    count = len(slots)
    points = np.array(grid.points)
    steps = grid.steps

    def column(values: Iterable[float]) -> Any:
        return np.array(list(values), dtype=float).reshape(count, 1)

    hours_of = [slot.hours for slot in slots]
    net_of = [slot.net_kw for slot in slots]
    surplus_of = [max(0.0, -net) for net in net_of]
    deficit_of = [max(0.0, net) for net in net_of]
    hours = column(hours_of)
    net = column(net_of)
    surplus = column(surplus_of)
    deficit = column(deficit_of)

    # `_limits`: `BatteryFigures.charge_for_room` and `charge_limit_kw`, then the discharge the energy left allows.
    sun_eff, grid_eff, out_eff = battery.sun_charge_efficiency, battery.charge_efficiency, battery.discharge_efficiency
    room_kwh = battery.max_kwh - points
    sun_room = column(sun * sun_eff * h for sun, h in zip(surplus_of, hours_of))
    room = np.where(
        room_kwh <= sun_room,
        room_kwh / column(sun_eff * h for h in hours_of),
        surplus + (room_kwh - sun_room) / column(grid_eff * h for h in hours_of),
    )
    room = np.where((room_kwh <= 0) | (hours <= 0), 0.0, room)
    charge_lim = np.maximum(0.0, np.minimum(column(battery.charge_limit_kw(sun) for sun in surplus_of), room))
    above_floor = points - battery.min_kwh
    discharge_lim = np.maximum(0.0, np.minimum(battery.max_discharge_kw, above_floor * out_eff / hours))

    # `_candidates`: each action's wanted power (`action_power`), in its order.
    hold = np.minimum(surplus, charge_lim)
    to_house = -np.minimum(deficit, discharge_lim)
    wanted = [np.where(net <= 0, hold, to_house), hold, to_house]
    for share in request.charge_shares:
        charge_kw = share * battery.max_charge_kw
        want_of = []
        for slot, sun in zip(slots, surplus_of):
            want = max(charge_kw, sun)
            if slot.grid_charge_cap_kw is not None:
                want = max(sun, min(want, slot.grid_charge_cap_kw))
            if slot.charge_import_cap_kw is not None:
                want = max(sun, min(want, slot.charge_import_cap_kw - slot.net_kw))
            want_of.append(want)
        wanted.append(np.minimum(charge_lim, column(want_of)))
    open_: list[Any] = [None] * len(wanted)  # where an action is open at all; `None` is everywhere
    if request.allow_export_discharge:
        power = -discharge_lim
        if reserves is not None:
            left = np.maximum(0.0, (above_floor - column(reserves)) * out_eff / hours)
            power = np.maximum(power, -left)
            open_.append(-power > column(need + _SAME_KW for need in deficit_of))
        else:
            open_.append(None)
        wanted.append(power)
    # A shave down to the soft ceiling, in the slots above a priced one (there the deficit above it is more than nil).
    shaves = [slot.priced_ceiling and slot.net_kw > (slot.soft_cap_kw or 0.0) for slot in slots]
    if any(shaves):
        want_of = [
            min(need, max(0.0, slot.net_kw - slot.soft_cap_kw)) if shave else 0.0  # type: ignore[operator]
            for slot, need, shave in zip(slots, deficit_of, shaves)
        ]
        wanted.append(-np.minimum(column(want_of), discharge_lim))
        open_.append(column(shaves) > 0)
    tried = len(wanted)
    power = np.stack(wanted, axis=1)  # slot x action x point

    # Duplicates dropped: an action within `_SAME_KW` of an earlier one that was kept.
    kept = np.ones(power.shape, dtype=bool)
    for later in range(1, tried):
        far = np.abs(power[:, :later] - power[:, later : later + 1]) > _SAME_KW
        keep = (far | ~kept[:, :later]).all(axis=1)
        kept[:, later] = keep if open_[later] is None else keep & open_[later]

    net = net.reshape(count, 1, 1)
    hours = hours.reshape(count, 1, 1)
    surplus = surplus.reshape(count, 1, 1)
    limit = discharge_lim.reshape(count, 1, -1)
    import_capped = any(slot.import_cap_kw is not None for slot in slots)
    capped_in = column(slot.import_cap_kw is not None for slot in slots).reshape(count, 1, 1) > 0
    cap_in = column(slot.import_cap_kw or 0.0 for slot in slots).reshape(count, 1, 1)
    export_capped = any(slot.export_cap_kw is not None for slot in slots)
    capped_out = column(slot.export_cap_kw is not None for slot in slots).reshape(count, 1, 1) > 0
    floor_out = -column(slot.export_cap_kw or 0.0 for slot in slots).reshape(count, 1, 1)
    buy = column(slot.buy for slot in slots).reshape(count, 1, 1)
    sell = column(slot.sell for slot in slots).reshape(count, 1, 1)
    cycle_cost, hurdle = request.cycle_cost, request.export_hurdle
    low, step, max_kwh, min_kwh = grid.low, grid.step, battery.max_kwh, battery.min_kwh

    def run(power: Any, rows: slice = slice(None)) -> tuple[Any, Any, Any, Any]:
        # `_apply`: the grid's caps, the energy the action ends with, and its cost, wear and margin.
        net_, hours_ = net[rows], hours[rows]
        grid_kw = net_ + power
        if import_capped:
            cap = cap_in[rows]
            over = capped_in[rows] & (grid_kw > cap)
            power = np.where(over, np.maximum(power - (grid_kw - cap), -limit[rows]), power)
            grid_kw = net_ + power
        if export_capped:
            floor = floor_out[rows]
            under = capped_out[rows] & (grid_kw < floor)
            power = np.where(under & (power < 0), np.minimum(0.0, power + (floor - grid_kw)), power)
            grid_kw = net_ + power
            grid_kw = np.where(under & (grid_kw < floor), floor, grid_kw)

        sun = np.minimum(power, surplus[rows])
        stored = np.where(power <= 0, power / out_eff * hours_, (sun * sun_eff + (power - sun) * grid_eff) * hours_)
        soc_end = np.minimum(max_kwh, np.maximum(np.minimum(points, min_kwh), points + stored))
        energy = grid_kw * hours_
        cost = np.where(grid_kw >= 0, energy * buy[rows], energy * sell[rows])
        wear = np.abs(power) * hours_ * cycle_cost
        sold = np.maximum(0.0, np.minimum(-power, -grid_kw)) * hours_
        money = cost + wear + sold * hurdle

        # `_Grid.value`: where each end energy falls on the grid. The values get one more point past the ceiling, so
        # an end at or above it reads the ceiling's value as it stands (share 0 of the way on).
        position = (soc_end - low) / step
        below, above = position <= 0, position >= steps
        lower = np.where(below, 0, np.where(above, steps, position.astype(np.int64)))
        share = np.where(below | above, 0.0, position - lower)
        return grid_kw, money, lower, share

    grid_kw, money, lower, share = run(power)
    return _Tried(kept, kept.any(axis=2).tolist(), grid_kw, money, lower, share, discharge_lim, run)


def _values_to_go_numpy(
    np: Any,
    request: PlanRequest,
    slots: Sequence[SlotFigures],
    battery: BatteryFigures,
    end_value: float,
    grid: _Grid,
    reserves: Sequence[float] | None,
) -> list[list[float]]:
    """`_values_to_go` with every grid point of a slot at once: the actions as `_tried_numpy` has them, then what
    `_best` does over them.

    The walk backwards only reads the value of each end energy off the slot after and takes the best, in
    `_candidates`'s order with `_best`'s tie rule: the same floats as point by point, which `test_battery_plan_numpy`
    holds it to.
    """
    count = len(slots)
    steps = grid.steps
    tried = _tried_numpy(np, request, slots, battery, grid, reserves)
    kept, live, money, lower, share = tried.kept, tried.live, tried.money, tried.lower, tried.share
    upper = lower + 1
    actions = kept.shape[1]

    values = np.empty((count + 1, steps + 2))
    values[count, : steps + 1] = -end_value * np.array(grid.points)
    values[count, steps + 1] = values[count, steps]
    for index in range(count - 1, -1, -1):
        after = values[index + 1]
        at_lower = after.take(lower[index])
        total = money[index] + (at_lower + (after.take(upper[index]) - at_lower) * share[index])
        best = total[0].copy()  # self-consumption is always open
        for action in range(1, actions):
            if live[index][action]:
                np.copyto(best, total[action], where=kept[index, action] & (total[action] < best - _TIE))
        values[index, : steps + 1] = best
        values[index, steps + 1] = best[steps]
    return values[:, : steps + 1].tolist()


def _forward(
    request: PlanRequest,
    values: list[list[float]],
    grid: _Grid,
    first: tuple[str, float] | None = None,
    reserves: Sequence[float] | None = None,
) -> PlanRun:
    """Forwards: the exact energy from now, each slot's best action against the value-to-go; with `first`, the first
    slot runs that action (at its kW, for a grid charge) instead of its best."""
    battery = request.battery
    figures = battery.figures()
    soc = battery.usable_kwh * request.soc_now_pct / 100
    decisions: list[SlotDecision] = []
    outcomes: list[_Outcome] = []
    for index, slot in enumerate(_slot_figures(request)):
        if index == 0 and first is not None:
            action, charge_kw = first
            power = action_power(slot, figures, soc, action, charge_kw)
            action = _kept_action(slot, action, power)
            outcome = _apply(slot, figures, soc, action, power, request.cycle_cost, request.export_hurdle)
        else:
            reserve = None if reserves is None else reserves[index]
            outcome, _total = _best(slot, request, soc, values[index + 1], grid, reserve, figures)
        decisions.append(_decision(slot, battery, outcome))
        outcomes.append(outcome)
        soc = outcome.soc_end_kwh
    return _run(decisions, outcomes, battery, soc)


def mode_request(
    request: PlanRequest, mode: BatteryMode, wear: float, sell_margin: float = DEFAULT_SELL_MARGIN
) -> PlanRequest:
    """[request] as [mode] plans it with [wear] (minor per kWh each way, the currency's): its multiple of the wear,
    and whether and how the battery may sell (behind the gate: [sell_margin] per kWh, the currency's
    `plan_model.sell_margin_minor_per_kwh`, and the house first)."""
    return replace(
        request,
        cycle_cost=mode.wear(wear),
        allow_export_discharge=mode.export != EXPORT_OFF,
        export_hurdle=mode.hurdle(sell_margin),
        export_reserve=mode.house_first,
    )


def plan_mode(
    request: PlanRequest,
    mode: BatteryMode,
    wear: float,
    *,
    sell_margin: float = DEFAULT_SELL_MARGIN,
    keep: tuple[str, float] | None = None,
    keep_min_gain: float = 0.0,
    baseline: PlanRun | None = None,
) -> BatteryPlan:
    """[mode]'s plan on [request] (the battery at its own floor), measured against self-consumption at that floor.

    A mode that does not plan (Self-consumption) gives the baseline as its plan, so its saving is nil."""
    request.validate()
    base = self_consumption(request) if baseline is None else baseline
    if not mode.plans:
        return BatteryPlan(plan=base, baseline=base, end_value=_end_value(request), battery=request.battery)
    return plan_battery(mode_request(request, mode, wear, sell_margin), keep=keep, keep_min_gain=keep_min_gain, baseline=base)


# ------------------------------------------------------------------------------------------------ the demand charge


def _priced(request: PlanRequest) -> bool:
    return any(slot.priced_ceiling for slot in request.slots)


def _raise(slot: _Slot, peak: float, grid_kw: float) -> tuple[float, float]:
    """What an import of [grid_kw] in [slot] adds to the demand charge when the day's peak so far is [peak], and the
    day's peak after it (see the module). A slot without a priced ceiling adds nothing and leaves the peak."""
    if not slot.priced_ceiling:
        return 0.0, peak
    floor = max(peak, slot.soft_cap_kw)  # type: ignore[type-var]
    charge = slot.peak_price * (grid_kw - floor) if grid_kw > floor else 0.0
    return charge, grid_kw if grid_kw > peak else peak


def _reach(slot: PlanSlot, battery: BatteryParams) -> float:
    """The highest import [slot] can come to: a full grid charge, held to the import cap unless even a full
    discharge breaks it."""
    high = slot.net_kw + battery.max_charge_kw
    if slot.charge_import_cap_kw is not None:
        high = min(high, max(slot.charge_import_cap_kw, slot.net_kw))
    cap = slot.import_cap_kw
    if cap is not None:
        high = max(min(high, cap), slot.net_kw - battery.max_discharge_kw)
    return high


class _PeakDays:
    """The days a demand charge counts, as the search tracks their peaks (see the module): per slot, the peaks its
    value-to-go is kept at (`levels`): every step from a day's second priced slot to its last, the day's starting peak
    up to its first, and a single row (the peak changes nothing) after its last."""

    def __init__(self, request: PlanRequest) -> None:
        slots = request.slots
        battery = request.battery
        self.keys: list[object] = [
            slot.peak_day if slot.peak_day is not None else index for index, slot in enumerate(slots)
        ]
        low: dict[object, float] = {}
        high: dict[object, float] = {}
        first: dict[object, int] = {}
        last: dict[object, int] = {}
        for index, slot in enumerate(slots):
            if not slot.priced_ceiling:
                continue
            key = self.keys[index]
            low[key] = min(low.get(key, math.inf), slot.soft_cap_kw)  # type: ignore[type-var]
            high[key] = max(high.get(key, -math.inf), _reach(slot, battery))
            first.setdefault(key, index)
            last[key] = index
        self.init = dict(low)
        head = self.keys[0]
        if request.peak_now_kw is not None and head in low:
            self.init[head] = max(low[head], request.peak_now_kw)
        steps = request.peak_steps
        self.levels: list[tuple[float, ...]] = []
        for index, key in enumerate(self.keys):
            if key in first and first[key] < index <= last[key]:
                bottom, top = low[key], max(high[key], self.init[key])
                if top - bottom > _SAME_KW:
                    self.levels.append(tuple(bottom + (top - bottom) * k / steps for k in range(steps + 1)))
                else:
                    self.levels.append((bottom,))
            elif key in first and index <= first[key]:
                self.levels.append((self.init[key],))
            else:
                self.levels.append((0.0,))

    def start(self, index: int, peak: float) -> float:
        """The day's peak entering slot [index]: its day's starting peak where a new day begins, else [peak]."""
        if index == 0 or self.keys[index] != self.keys[index - 1]:
            return self.init.get(self.keys[index], 0.0)
        return peak


def _soc_at(grid: _Grid, soc_kwh: float) -> tuple[int, float]:
    """Where [soc_kwh] falls on the energy grid: the step below and the share of the way to the next."""
    position = (soc_kwh - grid.low) / grid.step
    if position <= 0:
        return 0, 0.0
    if position >= grid.steps:
        return grid.steps, 0.0
    k = int(position)
    return k, position - k


def _row_value(row: Sequence[float], k: int, frac: float) -> float:
    return row[k] + (row[k + 1] - row[k]) * frac if frac else row[k]


def _shave_to(
    slot: _Slot, battery: _Battery, soc_kwh: float, peak: float, limits: tuple[float, float] | None = None
) -> float | None:
    """The discharge that brings [slot]'s import down to the day's [peak] where that is above its soft ceiling;
    `None` where there is nothing of the kind to try."""
    if not slot.priced_ceiling or slot.net_kw <= peak + _SAME_KW:
        return None
    if peak <= slot.soft_cap_kw + _SAME_KW:  # type: ignore[operator]
        return None
    _charge_lim, discharge_lim = _limits(slot, battery, soc_kwh) if limits is None else limits
    power = -min(slot.net_kw - peak, discharge_lim)
    return power if power < -_SAME_KW else None


def _best_peak(
    slot: _Slot,
    request: PlanRequest,
    soc_kwh: float,
    peaks: Sequence[float],
    after: Sequence[Sequence[float]],
    after_levels: Sequence[float],
    grid: _Grid,
    reserve: float | None,
    figures: BatteryFigures | None = None,
) -> list[tuple[_Outcome, float]]:
    """Per day's peak in [peaks]: the best outcome from [soc_kwh], and its total with the value-to-go."""
    battery = request.battery.figures() if figures is None else figures
    cycle_cost, hurdle = request.cycle_cost, request.export_hurdle
    limits = _limits(slot, battery, soc_kwh)
    tried = []
    for action, power in _candidates(slot, battery, soc_kwh, request, reserve, limits):
        outcome = _apply(slot, battery, soc_kwh, action, power, cycle_cost, hurdle, limits)
        tried.append((outcome, outcome.cost + outcome.wear + outcome.hurdle, *_soc_at(grid, outcome.soc_end_kwh)))
    priced = slot.priced_ceiling
    soft, price = slot.soft_cap_kw, slot.peak_price
    # The value-to-go between the peak levels of the slot after: linear, as between the energy points.
    top = len(after_levels) - 1
    low = after_levels[0]
    span = after_levels[-1] - low
    out: list[tuple[_Outcome, float]] = []
    for peak in peaks:
        options = tried
        power = _shave_to(slot, battery, soc_kwh, peak, limits)
        if power is not None:
            outcome = _apply(slot, battery, soc_kwh, ACTION_SHAVE, power, cycle_cost, hurdle, limits)
            extra = (outcome, outcome.cost + outcome.wear + outcome.hurdle, *_soc_at(grid, outcome.soc_end_kwh))
            options = [*tried, extra]
        floor = max(peak, soft) if priced else peak  # type: ignore[type-var]
        best: _Outcome | None = None
        best_total = 0.0
        best_charge = 0.0
        for outcome, money, k, frac in options:
            # `_raise`: what the import adds to the demand charge, and the day's peak after it.
            charge, new = 0.0, peak
            if priced:
                grid_kw = outcome.grid_kw
                if grid_kw > floor:
                    charge = price * (grid_kw - floor)
                if grid_kw > peak:
                    new = grid_kw
            position = (new - low) / span * top if top else 0.0
            if position <= 0:
                value = _row_value(after[0], k, frac)
            elif position >= top:
                value = _row_value(after[-1], k, frac)
            else:
                j = int(position)
                share = position - j
                value = _row_value(after[j], k, frac)
                if share:
                    value += (_row_value(after[j + 1], k, frac) - value) * share
            total = money + charge + value
            if best is None or total < best_total - _TIE:
                best, best_total, best_charge = outcome, total, charge
        assert best is not None  # self-consumption is always open
        out.append((best._replace(peak=best_charge), best_total))
    return out


def _values_to_go_peaks(
    request: PlanRequest,
    levels: Sequence[Sequence[float]],
    end_value: float,
    grid: _Grid,
    reserves: Sequence[float] | None,
) -> list[list[list[float]]]:
    """Backwards with the day's peak as a second state: the value-to-go before each slot, per peak level of the slot
    ([levels], with the horizon's single one last) and grid point. On numpy where Home Assistant has it
    (`_values_to_go_peaks_numpy`), else point by point; the same numbers either way."""
    figures = request.battery.figures()
    slots = _slot_figures(request)
    np = _numpy()
    if np is not None:
        return _values_to_go_peaks_numpy(np, request, slots, figures, levels, end_value, grid, reserves)
    count = len(slots)
    values: list[list[list[float]]] = [[] for _ in range(count + 1)]
    values[-1] = [[-end_value * point for point in grid.points]]
    for index in range(count - 1, -1, -1):
        slot = slots[index]
        reserve = None if reserves is None else reserves[index]
        peaks = levels[index]
        after, after_levels = values[index + 1], levels[index + 1]
        rows: list[list[float]] = [[] for _ in peaks]
        for point in grid.points:
            found = _best_peak(slot, request, point, peaks, after, after_levels, grid, reserve, figures)
            for row, (_outcome, total) in zip(rows, found):
                row.append(total)
        values[index] = rows
    return values


#: The slots whose actions per peak level are worked out together on numpy: enough to make the calls few, few enough
#: to keep the arrays small (a slot is levels x actions x points numbers in each).
_PEAK_CHUNK = 8


def _values_to_go_peaks_numpy(
    np: Any,
    request: PlanRequest,
    slots: Sequence[SlotFigures],
    battery: BatteryFigures,
    levels: Sequence[Sequence[float]],
    end_value: float,
    grid: _Grid,
    reserves: Sequence[float] | None,
) -> list[list[list[float]]]:
    """`_values_to_go_peaks` with every peak level and grid point of a slot at once: the actions as `_tried_numpy` has
    them, then what `_best_peak` does over them, written over arrays of slot x level x action x point.

    What an action adds to the demand charge at each level, and where the day's peak after it falls between the
    levels of the slot after, depend on nothing in the value-to-go either: they are worked out before the walk, a run
    of slots with the same number of levels at a time (`_PEAK_CHUNK`). The shave down to the day's peak, which has its
    own power per level, is run and priced the same way and tried last, as there. The same operations in the same
    order as point by point, so the same floats, which `test_battery_plan_numpy` holds it to.
    """
    count = len(slots)
    steps = grid.steps
    width = steps + 2  # one more point past the ceiling, as in `_tried_numpy`
    tried = _tried_numpy(np, request, slots, battery, grid, reserves)
    actions = tried.kept.shape[1]

    priced_of = [slot.priced_ceiling for slot in slots]
    soft_of = [slot.soft_cap_kw if priced else 0.0 for slot, priced in zip(slots, priced_of)]
    price_of = [slot.peak_price if priced else 0.0 for slot, priced in zip(slots, priced_of)]
    net_of = [slot.net_kw for slot in slots]
    # Between the peak levels of the slot after (`_best_peak`); a single level reads its one row whatever the peak.
    top_of = [len(levels[index + 1]) - 1 for index in range(count)]
    low_of = [levels[index + 1][0] for index in range(count)]
    span_of = [levels[index + 1][-1] - levels[index + 1][0] if top_of[index] else 1.0 for index in range(count)]

    # The values, per slot one row more than the most levels and one point more than the grid: a slot's last row and
    # point repeated, so the step above the last reads it as it stands (share 0 of the way on).
    most = max(len(peaks) for peaks in levels)
    values = np.empty((count + 1, most + 1, width))
    values[count, :, : steps + 1] = -end_value * np.array(grid.points)
    values[count, :, steps + 1] = values[count, :, steps]
    out: list[list[list[float]]] = [[] for _ in range(count + 1)]
    out[count] = [values[count, 0, : steps + 1].tolist()]

    def between(first: int, last: int, grid_kw: Any, money: Any, lower: Any, peaks: Any, ndim: int) -> Any:
        """Per level in [peaks], for the outcomes of slots [first]..[last]: the money with what the import adds to the
        demand charge (`_raise`), the place of the lower energy step in the rows of the slot after at the peak level
        below the day's new peak, and the share of the way to the level above."""

        def column(of: Sequence[Any]) -> Any:
            return np.array(of[first : last + 1]).reshape((-1,) + (1,) * (ndim - 1))

        priced, top = column(priced_of), column(top_of)
        floor = np.maximum(peaks, column(soft_of))
        charge = np.where(priced & (grid_kw > floor), column(price_of) * (grid_kw - floor), 0.0)
        new = np.where(priced & (grid_kw > peaks), grid_kw, peaks)
        position = (new - column(low_of)) / column(span_of) * top
        below, above = position <= 0, position >= top
        level = np.where(below, 0, np.where(above, top, position.astype(np.int64)))
        return money + charge, level * width + lower, np.where(below | above, 0.0, position - level)

    def value(after: Any, levelled: bool, place: Any, frac: Any, share: Any) -> Any:
        """`_row_value` in the rows [after] at the level below, and on toward the one above where there are levels."""
        at_lower = after.take(place)
        below = at_lower + (after.take(place + 1) - at_lower) * frac
        if not levelled:
            return below
        place = place + width
        at_lower = after.take(place)
        return below + ((at_lower + (after.take(place + 1) - at_lower) * frac) - below) * share

    last = count - 1
    while last >= 0:
        size = len(levels[last])
        first = last
        while first > 0 and last - first + 1 < _PEAK_CHUNK and len(levels[first - 1]) == size:
            first -= 1
        rows = slice(first, last + 1)
        peaks = np.array([levels[index] for index in range(first, last + 1)])  # slot x level
        base, place, share = between(
            first,
            last,
            tried.grid_kw[rows, None],
            tried.money[rows, None],
            tried.lower[rows, None],
            peaks.reshape(-1, size, 1, 1),
            4,
        )
        frac = tried.share[rows, None]
        # `_shave_to`: the discharge down to the day's peak, where the slot is priced and above it and the peak above
        # the soft ceiling.
        peaks = peaks.reshape(-1, size, 1)
        net = np.array(net_of[first : last + 1]).reshape(-1, 1, 1)
        soft = np.array(soft_of[first : last + 1]).reshape(-1, 1, 1)
        shaved = np.array(priced_of[first : last + 1]).reshape(-1, 1, 1) & (net > peaks + _SAME_KW)
        shaved = shaved & (peaks > soft + _SAME_KW)
        shave_live = shaved.any(axis=(1, 2)).tolist()
        if any(shave_live):
            power = -np.minimum(net - peaks, tried.discharge_lim[rows, None])
            shaved = shaved & (power < -_SAME_KW)
            grid_kw, money, lower, shave_frac = tried.run(power, rows)
            shave_base, shave_place, shave_share = between(first, last, grid_kw, money, lower, peaks, 3)

        for index in range(last, first - 1, -1):
            at = index - first
            after = values[index + 1].reshape(-1)
            levelled = top_of[index] > 0
            total = base[at] + value(after, levelled, place[at], frac[at], share[at])  # level x action x point
            best = total[:, 0].copy()  # self-consumption is always open
            for action in range(1, actions):
                if tried.live[index][action]:
                    option = total[:, action]
                    np.copyto(best, option, where=tried.kept[index, action] & (option < best - _TIE))
            if shave_live[at]:
                option = shave_base[at] + value(after, levelled, shave_place[at], shave_frac[at], shave_share[at])
                np.copyto(best, option, where=shaved[at] & (option < best - _TIE))
            values[index, :size, : steps + 1] = best
            values[index, size:, : steps + 1] = best[size - 1]
            values[index, :, steps + 1] = values[index, :, steps]
            out[index] = best.tolist()
        last = first - 1
    return out


def _plan_peaks(
    request: PlanRequest,
    keep: tuple[str, float] | None,
    keep_min_gain: float,
    baseline: PlanRun | None,
    end_value: float,
    grid: _Grid,
    reserves: Sequence[float] | None,
) -> BatteryPlan:
    """`plan_battery` with the day's peak as a second state (see the module)."""
    battery = request.battery
    figures = battery.figures()
    days = _PeakDays(request)
    slots = _slot_figures(request)
    levels: list[Sequence[float]] = [*days.levels, (0.0,)]
    values = _values_to_go_peaks(request, levels, end_value, grid, reserves)

    def forward(first: tuple[str, float] | None) -> PlanRun:
        soc = battery.usable_kwh * request.soc_now_pct / 100
        peak = 0.0
        decisions: list[SlotDecision] = []
        outcomes: list[_Outcome] = []
        for index, slot in enumerate(slots):
            peak = days.start(index, peak)
            if index == 0 and first is not None:
                action, charge_kw = first
                power = action_power(slot, figures, soc, action, charge_kw)
                action = _kept_action(slot, action, power)
                outcome = _apply(slot, figures, soc, action, power, request.cycle_cost, request.export_hurdle)
                charge, _new = _raise(slot, peak, outcome.grid_kw)
                outcome = outcome._replace(peak=charge)
            else:
                reserve = None if reserves is None else reserves[index]
                found = _best_peak(
                    slot, request, soc, (peak,), values[index + 1], levels[index + 1], grid, reserve, figures
                )
                outcome = found[0][0]
            _charge, peak = _raise(slot, peak, outcome.grid_kw)
            decisions.append(_decision(slot, battery, outcome))
            outcomes.append(outcome)
            soc = outcome.soc_end_kwh
        return _run(decisions, outcomes, battery, soc)

    best = forward(None)
    kept = False
    keep_gain: float | None = None
    if keep is not None:
        held = forward(keep)
        keep_gain = objective(held, battery, end_value) - objective(best, battery, end_value)
        if keep_gain <= keep_min_gain:
            best, kept = held, True
    return BatteryPlan(
        plan=best,
        baseline=self_consumption(request) if baseline is None else baseline,
        end_value=end_value,
        battery=battery,
        kept=kept,
        keep_gain=keep_gain,
    )
