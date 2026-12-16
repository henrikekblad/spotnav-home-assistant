"""The night's review planned again closed loop: each mode from its own simulated battery. Pure: no Home Assistant.

The night's review (`plan_shadow.review_day`) runs each quarter hour's first planned action on a simulated battery that
starts at the day's first measured SoC. That is right where the real battery followed the plans (SpotNav controls
it): the plans were made from the SoC the simulated one has. On a battery another controller runs (shadow), every plan
starts from the real SoC, which does not follow them: a grid charge the real battery never took is asked for again
each quarter hour and the simulated battery takes every one of them, then holds the surplus through the expensive
hours the plans meant to cover with the real battery's lower level (`plans/balanced_hold_investigation.md`).

Here each planning mode is planned again every local hour from the SoC its own replayed actions left, on the inputs
the day's plans had, and its actions in that hour are run on the measured quarter hours: what SpotNav would have done
had it run the battery (`tools/replay_day.py` and the benchmark do the same). The review then runs those actions in
place of the recorded ones (`review_day(..., replayed=...)`); so does the facit's run of each mode.

* **When** (`wants_replay`): the site does not control the battery (shadow), or the real SoC strayed from the plan's
  by more than `REPLAY_SOC_MAE_PCT` on average over the day (`DayReview.soc_mae`).
* **Inputs** (`ReplayInputs`): the day's prices as the quarter hours recorded them (the next day's where held, the
  days before for the end value's refill), the house and the sun as first forecast for each hour (the forecast log,
  a day hour without a house forecast takes the measured house), the cars as measured, the caps of the day.
* **The horizon** as live: to the day's end before `PUBLISH_HOUR`, to the next day's end from then where its prices
  are held (cut where its house forecast ends, `plan_shadow.build_slots`).
* **Cost**: one plan per planning mode and local hour (24 x 2 a night), run by the shell in the executor one hour
  at a time (`ClosedLoop.step`), within `REPLAY_BUDGET_S`; over it, the open-loop review stands.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from typing import Any, Final

from .. import time_zones
from ..planning.demand_charge import hour_start
from .hindsight import measured_slot
from .plan import action_power, plan_mode, run_slot, self_consumption
from .plan_model import MODE_DEFS, BatteryParams, PlanRequest, SlotDecision
from .plan_shadow import (
    BUCKET,
    KEEP_MIN_MINOR,
    Bucket,
    ChargeRoom,
    PriceSlot,
    build_slots,
    keep_min_gain,
)

#: The real SoC off the plan's by more than this on average over a day (percentage points) has the day planned again.
REPLAY_SOC_MAE_PCT: Final = 5.0
#: The local hour the next day's prices count as published (the live plans see them from then on).
PUBLISH_HOUR: Final = 13
#: The most a night's replay of one day may take (s, wall clock, between the executor's hours): over it the day keeps
#: its open-loop review.
REPLAY_BUDGET_S: Final = 900.0

Actions = dict[datetime, dict[str, tuple[str, float]]]


def wants_replay(controlled: bool, soc_mae: float | None) -> bool:
    """Whether a day's review is planned again closed loop (see the module)."""
    return not controlled or (soc_mae is not None and soc_mae > REPLAY_SOC_MAE_PCT)


def day_bounds(day: date, tz: str) -> tuple[datetime, datetime]:
    """The local [day]'s start and end in UTC."""
    zone = time_zones.require_zone(tz)
    following = day + timedelta(days=1)
    return (
        datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(timezone.utc),
        datetime(following.year, following.month, following.day, tzinfo=zone).astimezone(timezone.utc),
    )


def day_prices(buckets: Sequence[Bucket], held: Sequence[PriceSlot], start: datetime, end: datetime) -> list[PriceSlot]:
    """The prices the day's plans planned against: each quarter hour's own (`Bucket.buy`, `sell`), where it has none
    the price [held] for it; stops at the first quarter hour with neither."""
    by_start = {bucket.start: bucket for bucket in buckets}
    out: list[PriceSlot] = []
    moment = start
    while moment < end:
        bucket = by_start.get(moment)
        if bucket is not None and bucket.buy is not None:
            out.append(PriceSlot(moment, moment + BUCKET, float(bucket.buy), bucket.sell_counted, bucket.sell is not None))
        else:
            price = next((p for p in held if p.start <= moment < p.end), None)
            if price is None:
                break
            out.append(PriceSlot(moment, moment + BUCKET, price.buy, price.sell, price.sell_known))
        moment += BUCKET
    return out


@dataclass(frozen=True, slots=True)
class ReplayInputs:
    """What the day's plans are made from again (see the module). [prices] cover the day (`day_prices`) and the next
    day where held; [before] the days before it (the end value's refill, `PlanRequest.earlier_prices`);
    [house_by_hour] keyed by the local hour's start (UTC), [solar_wh_by_hour] by the UTC hour's start (`None`: no
    solar forecast); [buckets] the day's quarter hours as measured."""

    day: date
    tz: str
    battery: BatteryParams
    modes: tuple[str, ...]
    start_soc_pct: float
    wear: float
    sell_margin: float
    prices: tuple[PriceSlot, ...]
    house_by_hour: Mapping[datetime, float]
    solar_wh_by_hour: Mapping[datetime, float] | None
    buckets: tuple[Bucket, ...]
    before: tuple[PriceSlot, ...] = ()
    cap_kw: float | None = None
    grid_charge_cap_kw: float | None = None
    export_cap_kw: float | None = None
    charge_room: ChargeRoom | None = None
    keep_min: float = KEEP_MIN_MINOR


def house_with_measured(
    house_by_hour: Mapping[datetime, float], buckets: Sequence[Bucket], day: date, tz: str
) -> dict[datetime, float]:
    """[house_by_hour] with every hour of [day] that has no forecast filled with the measured house less the sun
    (`Bucket.net_house_kw`, at least 0), as `tools/replay_day.py` does."""
    out = dict(house_by_hour)
    measured: dict[datetime, list[float]] = {}
    for bucket in buckets:
        kw = bucket.net_house_kw
        if kw is not None:
            measured.setdefault(hour_start(bucket.start, tz), []).append(kw)
    start, end = day_bounds(day, tz)
    hour = hour_start(start, tz)
    while hour < end:
        if hour not in out and measured.get(hour):
            values = measured[hour]
            out[hour] = max(0.0, sum(values) / len(values))
        hour = hour_start(hour + timedelta(minutes=61), tz)
    return out


@dataclass(slots=True)
class _ModeRun:
    kwh: float
    keep: tuple[str, float] | None = None


@dataclass(slots=True)
class ClosedLoop:
    """The day planned again an hour at a time (`step`, see the module); `actions` per quarter hour and mode."""

    inputs: ReplayInputs
    actions: Actions = field(default_factory=dict)
    moment: datetime | None = None
    runs: dict[str, _ModeRun] = field(default_factory=dict)
    failed: bool = False
    _by_start: dict[datetime, Bucket] = field(default_factory=dict)
    _car: list[tuple[datetime, datetime, float]] = field(default_factory=list)
    _end: datetime | None = None
    _next_end: datetime | None = None

    def __post_init__(self) -> None:
        item = self.inputs
        battery = item.battery
        start, self._end = day_bounds(item.day, item.tz)
        self._next_end = day_bounds(item.day + timedelta(days=1), item.tz)[1]
        # A day measured from part way (SpotNav started then): planned from the hour its first measured quarter hour
        # falls in, where the review's runs start.
        measured = [b.start for b in item.buckets if start <= b.start < self._end and b.covered and b.buy is not None]
        self.moment = max(start, hour_start(min(measured), item.tz)) if measured else start
        kwh = min(battery.max_kwh, max(battery.min_kwh, battery.usable_kwh * item.start_soc_pct / 100))
        self.runs = {name: _ModeRun(kwh) for name in item.modes if MODE_DEFS[name].plans}
        self._by_start = {bucket.start: bucket for bucket in item.buckets}
        for bucket in item.buckets:
            if bucket.covered and bucket.car_kwh > 0:
                self._car.append((bucket.start, bucket.end, bucket.scaled(bucket.car_kwh) / (BUCKET.total_seconds() / 3600)))

    @property
    def done(self) -> bool:
        return self.failed or self.moment is None or self._end is None or self.moment >= self._end

    def step(self) -> bool:
        """Plan the next local hour for every mode and run it on the measured quarter hours; whether hours are left.
        A plan that cannot be made (no price, no house) fails the whole replay (`failed`)."""
        if self.done:
            return False
        item = self.inputs
        now = self.moment
        assert now is not None and self._end is not None and self._next_end is not None
        hour_end = min(hour_start(now + timedelta(minutes=61), item.tz), self._end)
        local = now.astimezone(time_zones.require_zone(item.tz))
        horizon_end = self._next_end if local.hour >= PUBLISH_HOUR else self._end
        prices = [price for price in item.prices if price.start < horizon_end]
        slots, _estimates = build_slots(
            now, prices, item.house_by_hour, item.solar_wh_by_hour, self._car, item.cap_kw, item.tz,
            grid_charge_cap_kw=item.grid_charge_cap_kw, export_cap_kw=item.export_cap_kw, charge_room=item.charge_room,
        )
        if not slots or slots[0].start != now or slots[-1].end < hour_end:
            self.failed = True
            return False
        earlier = tuple((p.start, min(p.end, now), p.buy) for p in (*item.before, *item.prices) if p.start < now)
        for name, run in self.runs.items():
            request = PlanRequest(
                slots=slots, battery=item.battery, soc_now_pct=min(100.0, max(0.0, run.kwh / item.battery.usable_kwh * 100)),
                earlier_prices=earlier,
            )
            baseline = self_consumption(request)
            made = plan_mode(
                request, MODE_DEFS[name], item.wear, sell_margin=item.sell_margin, keep=run.keep,
                keep_min_gain=keep_min_gain(baseline.cost, sum(slot.hours for slot in slots), item.keep_min),
                baseline=baseline,
            )
            self._run_hour(name, run, made.plan.decisions, now, hour_end)
        self.moment = hour_end
        return not self.done

    def _run_hour(
        self, name: str, run: _ModeRun, decisions: Sequence[SlotDecision], start: datetime, end: datetime
    ) -> None:
        """[decisions]' quarter hours from [start] to [end] noted and run on the measured ones (a quarter hour the
        meters lost leaves the battery as it was, as in the review)."""
        battery = self.inputs.battery
        moment = start
        last: SlotDecision | None = None
        while moment < end:
            decision = next((d for d in decisions if d.start <= moment < d.end), None)
            if decision is None:
                break
            last = decision
            self.actions.setdefault(moment, {})[name] = (decision.action, decision.battery_kw)
            bucket = self._by_start.get(moment)
            if bucket is not None and bucket.covered and bucket.buy is not None:
                slot = measured_slot(bucket)
                power = action_power(slot, battery, run.kwh, decision.action, decision.battery_kw)
                run.kwh = run_slot(slot, battery, run.kwh, decision.action, power).soc_end_pct / 100 * battery.usable_kwh
            moment += BUCKET
        if last is not None:
            run.keep = (last.action, last.battery_kw)


def replay(inputs: ReplayInputs) -> Actions | None:
    """The whole day at once (`ClosedLoop`); `None` where a plan could not be made. For tools and tests: the shell
    steps it an hour at a time in the executor."""
    loop = ClosedLoop(inputs)
    while loop.step():
        pass
    return None if loop.failed else loop.actions


def actions_as_rows(actions: Mapping[datetime, Mapping[str, tuple[str, float]]]) -> list[list[Any]]:
    """[actions] as stored (`PlanActuals.replayed`)."""
    return [
        [start.isoformat(), {name: [action, round(kw, 3)] for name, (action, kw) in sorted(chosen.items())}]
        for start, chosen in sorted(actions.items())
    ]
