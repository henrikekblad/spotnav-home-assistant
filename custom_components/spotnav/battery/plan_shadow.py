"""The house battery plan run in shadow on the site: its inputs, when it plans again, why each slot does what it
does, what the battery really did, and the night's review. Pure: no Home Assistant, the clock is passed in.

The shell (`battery/plan_runtime.py`) reads the sources and calls these; `battery/plan.py` makes the plan. Nothing here
or there writes to a device: the plan is a shadow and a benchmark (wave 2 of 3.0).

* **Inputs** (`build_slots`): the price slots with every fee SpotNav adds (`plan.buy_prices`) and the sell price
  (`sell_prices`; where it is not known, on an all-in price, the battery sells nothing and the sun's surplus is worth
  0, `EST_SELL_UNKNOWN`); the house's expected load per hour; the
  raw solar forecast per hour (Wh, the Hybrid strategy's source); the cars' installed plans as a fixed load; the import cap (the main fuse less
  the safety margin as three-phase power, and the import target's held level where one is set). The first slot is
  cut to start now. The horizon ends where the prices or the house forecast end, at most `plan_model.MAX_SLOTS`.
  A slot whose sell price is below zero exports nothing (`export_curtail.curtail_slots`): the rule beside the plan
  sets the site's export limit to 0 kW there, so the plan stores the sun it cannot sell.
* **House load.** The site's own forecast (`site/house_forecast.py`): on a battery site the house's whole load
  (`grid - car - battery` plus the sun's production), since the import less the chargers counts what the battery
  charged and discharged (Sigenergy's AI mode grid-charging at night would read as a heavy house). Until the site has
  enough hours of it, the plan takes the import less the chargers and says so (`house_counts_battery`). The plan's
  own hour rows of `grid - car - battery` (`PlanActuals.rows`) are kept only to hand them to the site once.
* **Battery** (`battery_params`): usable kWh, SoC and rated powers from `battery/facts.py`; without any of them there
  is no plan, and the reason is logged. The floor (`ASSUMED_MIN_SOC_PCT`) and the round trip are assumed, and said to be.
* **Plan again** (`replan_trigger`): at the start, when the prices change (the next day's at 13:00), when the house
  forecast refreshes (hourly) or the hour turns, when the cars' plans or the battery's facts change, and when the
  SoC is more than `SOC_DEVIATION_PCT` off the plan's (at most every `SOC_REPLAN_MIN_S`), and at the quarter hour
  after one whose grid charge delivered materially less than planned while SpotNav controlled the battery
  (`charge_short`: short by more than `CHARGE_SHORT_SHARE` and `CHARGE_SHORT_KWH`). The running slot's action still
  changes only for a gain above `keep_min_gain`.
* **Stability** (`keep_min_gain`): the running slot keeps the action the plan before gave it unless the new plan is
  better by more than `KEEP_MIN_MINOR` (5 öre; the same money in the area's currency, `plan_model.keep_min_minor`)
  or `KEEP_DAY_SHARE` of a day's cost.
* **Reasons** (`explain`): each slot's reasons as stable codes with typed params (the same pattern
  as `planning/status_compose.py`); a client words them.
* **Actuals** (`PlanActuals`): per quarter hour, what the meters say (import, export, the cars, the battery, its SoC),
  the slot's prices and cap, the first action planned for it and the action the plan had when it began. A battery
  that runs its own optimiser is planned all the same, as a benchmark: its quarter hours show what it really did
  (`actual_action`) beside what the plan would have done.
* **The modes side by side** (`plan_model.MODE_DEFS`): the site's mode (`battery_mode`, Balanced by default) is
  the plan in force; the others are planned on the same inputs as long as the CPU budget allows, so their figures
  are seen before a mode is ever chosen for real. Self-consumption does not plan: it is the baseline.
* **Review** (`review_day`), the night after, side by side over the same measured load and sun from the same
  measured SoC: what really happened, each mode's actions run against it (`plan.run_slot`, with that mode's floor),
  and plain self-consumption; `review_totals` sums the days kept (30). Each run is charged the change of its stored
  energy at the day's end value (the plan's own rule on the day's prices, `plan.end_worth`: its median buy price
  times the round trip, at most what a refill costs on the day and the days before it that are kept, at the true
  wear, the refill sized as the plan sizes it on the day's measured house, `hindsight.day_refill`), so one that
  empties the battery does not look cheap. `saving` (the site's mode
  against self-consumption) is the one figure to show, `mode_savings` the same per mode (and for the defensive
  variant, `VARIANT_DEFENSIVE`: the site's mode planned on the learnt error band's pessimistic side); `actual_saving` says
  what the battery's own way earned against the same baseline: the figure a battery in its own AI mode is judged
  by before SpotNav is ever given the battery. Where a demand-charge part is priced that month, each run also gets
  what its own day peak adds to the month's demand charge against the month's measured peaks before the day
  (`demand_plan.day_demand_cost`, `demand`), and the savings on the full bill (`bill_savings`, energy plus demand).

* **The battery on the AC side** (2026-11-24, `conversion_loss.py`): the house (`Bucket.net_house_kw`, the hour
  rows), the day with no battery (`review_baselines`) and every simulated way count the battery's energy on the AC
  side (`Bucket.battery_ac`), so a DC-side reading's inverter loss is the real battery's cost alone and not a house
  load every way pays. The sims run on the AC round trip (`learned.with_learned`). A review from before it
  (`DayReview.battery_ac` `None`) on a DC-side reading is reviewed again while all its quarter hours are still kept
  (`BUCKET_DAYS`), its quarter hours turned with the loss known then (`Bucket.fill_ac`); an older one is rebuilt from
  the recorder's statistics (`review_rebuild.py`).

What the review cannot tell: the battery's ramp limits (the sim's battery is ideal); a slot where the meters were
lost counts in no run.
"""

from __future__ import annotations

import math
import statistics
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from typing import Any, Final

from .. import time_zones
from ..core.electric import power_kw
from ..planning.demand_charge import hour_start
from ..planning.planner import FiscalChoice
from ..pricing.export_rates import ExportRates
from .export_curtail import curtail_slots, curtails, would_save
from .conversion_loss import ac_kw
from .facts import BatteryFacts
from .hindsight import IDLE_KW, CellTemperature, Facit, day_refill, measured_slot
from .plan import REFILL_DAYS, action_power, buy_prices, end_worth, run_slot
from .plan_model import (
    ACTION_DISCHARGE_HOUSE,
    ACTION_EXPORT_DISCHARGE,
    ACTION_GRID_CHARGE,
    ACTION_HOLD,
    ACTION_SELF_CONSUME,
    ACTION_SHAVE,
    ACTIONS,
    DEFAULT_ROUND_TRIP_EFFICIENCY,
    MAX_SLOTS,
    MODES,
    BatteryParams,
    BatteryPlan,
    PlanSlot,
    SlotDecision,
    keep_min_minor,
)
from .demand_plan import DemandBasis, day_demand_cost
from .review_baselines import no_battery_cost, sun_gave
from .shadow import parse_aware_datetime

#: The floor the plan keeps when the battery does not say its own (its reserve or cut-off is not read yet).
ASSUMED_MIN_SOC_PCT: Final = 10.0
#: The SoC off the plan's by more than this (percentage points) plans again.
SOC_DEVIATION_PCT: Final = 10.0
#: ... but at most this often (s): a battery that runs its own way is off the plan all day.
SOC_REPLAN_MIN_S: Final = 900.0
#: A price slot with less than this left (s) is not planned: a plan made in a quarter hour's last minute starts at the
#: next one (`build_slots`), and the control runs on the slot that was running until then (`slot_or_tail`).
MIN_SLOT_S: Final = 60.0
#: A running slot's action changes only for a gain above the larger of these (minor units, the SEK figure: the area's
#: currency's is `plan_model.keep_min_minor`; share of a day's cost).
KEEP_MIN_MINOR: Final = keep_min_minor("SEK")
KEEP_DAY_SHARE: Final = 0.02
#: The plan's own house rows (handed to the site's whole load once) are kept this many days.
ROWS_DAYS: Final = 42
#: Actuals are kept per quarter hour for this many days; reviews for this many.
BUCKET: Final = timedelta(minutes=15)
BUCKET_DAYS: Final = 3
REVIEW_DAYS: Final = 30
#: A reading gap longer than this (s) adds nothing to a quarter hour.
MAX_GAP_S: Final = 60.0
#: A quarter hour measured for less than this share counts in no run of the review.
MIN_COVERED_SHARE: Final = 0.5
#: The forecast log's kind for the plan's SoC (`site/forecast_log.py`): the SoC planned at each hour's end.
KIND_BATTERY: Final = "battery"

# Why a plan was made.
TRIGGER_START: Final = "start"
TRIGGER_PRICES: Final = "prices"
TRIGGER_FORECAST: Final = "forecast"
TRIGGER_HOUR: Final = "hour"
TRIGGER_INPUTS: Final = "inputs"
TRIGGER_SOC: Final = "soc_deviation"
TRIGGER_CHARGE_SHORT: Final = "charge_short"
#: A quarter hour's grid charge that delivered less than the plan's power by more than this share and this much
#: (kWh) plans again at the next quarter hour (`charge_short`): the fuse guard or the car held it back, and waiting
#: for the hour or `SOC_DEVIATION_PCT` keeps a plan that counts on energy the battery is not getting.
CHARGE_SHORT_SHARE: Final = 0.2
CHARGE_SHORT_KWH: Final = 0.5

# Why there is no plan.
NO_BATTERY: Final = "no_battery"
NO_SOC: Final = "no_soc"
NO_CAPACITY: Final = "no_capacity"
NO_RATED_POWER: Final = "no_rated_power"
NO_PRICES: Final = "no_prices"
NO_FEES: Final = "no_fees"
NO_HOUSE_FORECAST: Final = "no_house_forecast"
FAILED: Final = "failed"

# What the plan assumed (estimate markers).
EST_MIN_SOC: Final = "min_soc_assumed"
EST_ROUND_TRIP: Final = "round_trip_assumed"
EST_HOUSE_COUNTS_BATTERY: Final = "house_counts_battery"
EST_NO_SOLAR: Final = "no_solar_forecast"
EST_SOLAR_IN_HOUSE: Final = "solar_in_house_history"
EST_HORIZON_CUT: Final = "horizon_cut_by_forecast"
#: A slot's sell price is not known: the battery sells nothing there until the price has a fixed price for sold power.
EST_SELL_UNKNOWN: Final = "sell_price_unknown"

# How a review counted the battery on the AC side (`DayReview.battery_ac`).
BATTERY_AC_MEASURED: Final = "measured"
BATTERY_AC_STATISTICS: Final = "statistics"
BATTERY_AC: Final = (BATTERY_AC_MEASURED, BATTERY_AC_STATISTICS)
#: What a review's modes were planned under (`DayReview.modes_basis`).
MODES_BEST: Final = "best"
MODES_MIXED: Final = "mixed"
MODES_BASES: Final = (MODES_BEST, MODES_MIXED)

#: The defensive variant (`battery/defensive.py`): the site's mode planned on the learnt error band's pessimistic side
#: (the house's p90 in the dear hours, the sun's p10). Planned and reviewed beside the modes, never in force.
VARIANT_DEFENSIVE: Final = "defensive"
#: The demand variant (plan v3_power_tariff step 5): the site's mode planned with the demand charge priced in, the
#: soft ceiling per hour (`site/demand_ceiling.py`) as a penalty, the shave action, and the import target and the power
#: level as hard caps hour by hour. Planned and reviewed beside the modes while a part is priced, never in force: no
#: executor runs a shave.
VARIANT_DEMAND: Final = "demand"
#: Don't add (plan power_tariff_3_1_design §3.3): the site's mode planned with each priced slot's soft ceiling raised
#: to the site's own need there (`demand_plan.noadd_slots`), so only the battery's own grid charge above it is priced
#: and nothing is shaved; the import target and the power level as hard caps hour by hour. Planned and reviewed while
#: a part is priced; in force where the site's don't add acts (`site/demand_ceiling.SiteDemandCeiling.acting`).
VARIANT_NOADD: Final = "noadd"
#: The site's mode as planned without the demand charge, kept under its own name beside `VARIANT_NOADD` (the same
#: cap as the plan in force, never the best rule's): what don't add is reviewed against whichever of the two is in force.
VARIANT_UNPRICED: Final = "unpriced"
#: Every plan kept per quarter hour and reviewed beside the plan in force: the modes and the variants.
REVIEWED: Final = (*MODES, VARIANT_DEFENSIVE, VARIANT_DEMAND, VARIANT_NOADD, VARIANT_UNPRICED)

# Each slot's reasons: stable codes, params in fixed units (minor per kWh, kW, kWh, %).
REASON_CHARGE_FOR_LATER: Final = "charge_for_later"
REASON_CHARGE_FOR_END: Final = "charge_for_end"
REASON_HOLD_FOR_LATER: Final = "hold_for_later"
REASON_HOLD_FOR_END: Final = "hold_for_end"
REASON_COVER_HOUSE: Final = "cover_house"
REASON_STORE_SUN: Final = "store_sun"
REASON_IDLE: Final = "idle"
REASON_SELL_SUN: Final = "sell_sun_keep_room"
REASON_EXPORT_DEAR: Final = "export_dear"
REASON_OVER_CAP: Final = "over_cap"
REASON_GRID_CHARGE_CAPPED: Final = "grid_charge_capped"
REASON_CURTAILED: Final = "curtailed"
REASON_AT_FLOOR: Final = "at_floor"
REASON_AT_CEILING: Final = "at_ceiling"
REASON_KEPT_RUNNING: Final = "kept_running"
REASON_SHAVE_PEAK: Final = "shave_peak"
REASON_CODES: Final = (
    REASON_CHARGE_FOR_LATER,
    REASON_CHARGE_FOR_END,
    REASON_HOLD_FOR_LATER,
    REASON_HOLD_FOR_END,
    REASON_COVER_HOUSE,
    REASON_STORE_SUN,
    REASON_IDLE,
    REASON_SELL_SUN,
    REASON_EXPORT_DEAR,
    REASON_OVER_CAP,
    REASON_GRID_CHARGE_CAPPED,
    REASON_CURTAILED,
    REASON_AT_FLOOR,
    REASON_AT_CEILING,
    REASON_KEPT_RUNNING,
    REASON_SHAVE_PEAK,
)

# What a quarter hour's battery really did (`actual_action`).
DID_GRID_CHARGE: Final = "grid_charge"
DID_STORE_SUN: Final = "store_sun"
DID_DISCHARGE: Final = "discharge"
DID_EXPORT_DISCHARGE: Final = "export_discharge"
DID_IDLE: Final = "idle"


def _finite(value: Any) -> bool:
    return not isinstance(value, bool) and isinstance(value, (int, float)) and math.isfinite(value)


# ------------------------------------------------------------------------------------------------ inputs


def battery_params(facts: BatteryFacts) -> tuple[BatteryParams | None, str | None, tuple[str, ...]]:
    """The battery as the plan sees it, or why it cannot be planned; with what was assumed (the round trip only
    until it is learnt)."""
    if facts.battery_entity_id is None:
        return None, NO_BATTERY, ()
    if facts.soc_pct is None:
        return None, NO_SOC, ()
    if not _finite(facts.capacity_kwh) or (facts.capacity_kwh or 0) <= 0:
        return None, NO_CAPACITY, ()
    if not _finite(facts.rated_charge_kw) or not _finite(facts.rated_discharge_kw):
        return None, NO_RATED_POWER, ()
    if (facts.rated_charge_kw or 0) <= 0 and (facts.rated_discharge_kw or 0) <= 0:
        return None, NO_RATED_POWER, ()
    # The round trip learnt from the battery's own meters (`round_trip.py`), else the assumed one.
    learned = facts.round_trip_efficiency if _finite(facts.round_trip_efficiency) else None
    if learned is not None and not 0 < learned <= 1:
        learned = None
    sun = _sun_round_trip(facts)
    params = BatteryParams(
        usable_kwh=float(facts.capacity_kwh),  # type: ignore[arg-type]
        max_charge_kw=max(0.0, float(facts.rated_charge_kw)),  # type: ignore[arg-type]
        max_discharge_kw=max(0.0, float(facts.rated_discharge_kw)),  # type: ignore[arg-type]
        min_soc_pct=ASSUMED_MIN_SOC_PCT,
        round_trip_efficiency=DEFAULT_ROUND_TRIP_EFFICIENCY if learned is None else learned,
        sun_round_trip_efficiency=sun,
        discharge_loss=_discharge_loss(facts) if sun is not None else 0.0,
    )
    return params, None, (EST_MIN_SOC, EST_ROUND_TRIP) if learned is None else (EST_MIN_SOC,)


def _sun_round_trip(facts: BatteryFacts) -> float | None:
    """The sun's own round trip over a DC bus (`BatteryFacts.sun_round_trip_efficiency`), where it is a believable one."""
    value = facts.sun_round_trip_efficiency
    return float(value) if _finite(value) and 0 < value <= 1 else None  # type: ignore[operator]


def _discharge_loss(facts: BatteryFacts) -> float:
    """The inverter's loss on the battery's way out (`BatteryFacts.discharge_loss`), where it is a believable one."""
    value = facts.discharge_loss
    return float(value) if _finite(value) and 0 <= value < 0.5 else 0.0


@dataclass(frozen=True, slots=True)
class PriceSlot:
    """One price interval as the plan prices it: buy with every fee, sell by `sell_prices` (minor per kWh). A sell price
    that is not known is 0 with `sell_known` off: what the sums and the plans count an exported kWh at, never what is
    shown (`shown_sell`)."""

    start: datetime
    end: datetime
    buy: float
    sell: float
    sell_known: bool = True

    @property
    def shown_sell(self) -> float | None:
        """The sell price as a person sees it, `None` where it is not known."""
        return self.sell if self.sell_known else None


def price_slots(
    points: Iterable[tuple[datetime, datetime, float]],
    fiscal: FiscalChoice,
    export: ExportRates | None = None,
) -> list[PriceSlot]:
    """`(start, end, the area's price in major per kWh)` rows as plan prices (`plan.buy_prices`, `sell_prices`), in
    order."""
    rows = sorted(points, key=lambda row: row[0])
    buys = buy_prices([row[2] for row in rows], [row[0] for row in rows], fiscal)
    return [
        PriceSlot(row[0], row[1], buy, 0.0 if sell is None else sell, sell is not None)
        for row, buy, sell in zip(rows, buys, sell_prices(rows, fiscal, export))
    ]


def sell_prices(
    rows: Iterable[tuple[datetime, datetime, float]], fiscal: FiscalChoice, export: ExportRates | None = None
) -> list[float | None]:
    """What an exported kWh earns in each `(start, end, the area's price in major per kWh)` row, `None` where it is
    not known (`FiscalChoice.sell_minor_per_kwh`), with the supplier's own export rates where they cover the row
    ([export], `pricing/export_rates.py`)."""
    return [
        fiscal.sell_minor_per_kwh(price, None if export is None else export.over(start, end))
        for start, end, price in rows
    ]


def import_cap_kw(
    main_fuse_a: float | None, margin_a: float | None, volts_between_phases: float, target_kw: float | None,
    phases: int = 3,
) -> float | None:
    """The most the plan may import (kW): the main fuse less its safety margin as three-phase power, or as the one
    phase's on a single-phase site (`phases` 1), and the import target's held level where one is set (the lower of
    the two); `None` when neither is known. A fuse that is given but unusable (0, negative, not a finite number)
    fails closed: 0 kW."""
    caps: list[float] = []
    if _finite(main_fuse_a) and (main_fuse_a or 0) > 0:
        amps = max(0.0, float(main_fuse_a) - (float(margin_a) if _finite(margin_a) else 0.0))  # type: ignore[arg-type]
        caps.append(power_kw(amps, 1 if phases == 1 else 3, volts_between_phases))
    elif main_fuse_a is not None:
        caps.append(0.0)
    if _finite(target_kw) and (target_kw or 0) > 0:
        from ..site.import_target import held_level_kw  # noqa: PLC0415 - pure, kept beside its only use

        caps.append(held_level_kw(float(target_kw)))  # type: ignore[arg-type]
    return min(caps) if caps else None


@dataclass(frozen=True, slots=True)
class ChargeRoom:
    """What the fuse guard lets a grid charge fill (`charge_import_cap_kw`): `cap_kw` the fuse less the site's safety
    margin and the guard's charge margin (`BatteryControl.charge_margin_a`) as three-phase power (one phase's on a
    single-phase site), `house_share` the tightest phase's share of the house's own current (1/3 balanced, never
    less), `basis` where that share comes from (the diagnostics')."""

    cap_kw: float | None
    house_share: float = 1.0 / 3.0
    basis: str = "balanced"


def charge_import_cap_kw(slot_cap_kw: float | None, room: ChargeRoom | None, house_kw: float) -> float | None:
    """The most the site may import while the battery grid-charges in a slot (kW, `PlanSlot.charge_import_cap_kw`).

    The live clamp sizes a balanced charge by the least headroom on a phase, three times over
    (`executor/fuse.py`): the grid's draw with the charge stays under three times the tightest phase's room. In
    three-phase terms that is `room.cap_kw` less the house's load beyond a balanced share on its tightest phase,
    `house_kw (3 share - 1)` (0 for a balanced house): the house counted as if every phase carried what its most
    loaded phase does. The cars and the sun are taken as balanced (a car's charger follows the fuse itself, the
    plant's output follows its phases). Never above the slot's own import cap (`slot_cap_kw`, which holds the import
    target's held level too); never below 0. `None` without a room (no fuse known): only `import_cap_kw` bounds the
    slot, as before."""
    if room is None or room.cap_kw is None or not _finite(room.cap_kw):
        return None
    share = room.house_share if _finite(room.house_share) else 1.0 / 3.0
    share = min(max(share, 1.0 / 3.0), 1.0)
    cap = float(room.cap_kw) - max(house_kw, 0.0) * (3.0 * share - 1.0)
    if slot_cap_kw is not None and _finite(slot_cap_kw):
        cap = min(cap, float(slot_cap_kw))
    return max(cap, 0.0)


def car_kw_in(start: datetime, end: datetime, windows: Iterable[tuple[datetime, datetime, float]]) -> float:
    """The cars' planned charge over `[start, end)` (kW, the mean): each window's power for its share of the slot."""
    span = (end - start).total_seconds()
    if span <= 0:
        return 0.0
    total = 0.0
    for first, last, kw in windows:
        overlap = (min(end, last) - max(start, first)).total_seconds()
        if overlap > 0 and _finite(kw) and kw > 0:
            total += kw * overlap / span
    return total


def build_slots(
    now: datetime,
    prices: Sequence[PriceSlot],
    house_by_hour: Mapping[datetime, float],
    solar_wh_by_hour: Mapping[datetime, float] | None,
    car_windows: Sequence[tuple[datetime, datetime, float]],
    cap_kw: float | None,
    tz: str,
    *,
    hour_caps: Mapping[datetime, float] | None = None,
    ceilings: Mapping[datetime, tuple[float, float] | tuple[float, float, date | None]] | None = None,
    grid_charge_cap_kw: float | None = None,
    export_cap_kw: float | None = None,
    charge_room: ChargeRoom | None = None,
) -> tuple[tuple[PlanSlot, ...], tuple[str, ...]]:
    """The plan's slots from now (see the module) and what was assumed. `house_by_hour` is keyed by the local hour's
    start (UTC), `solar_wh_by_hour` by the UTC hour's start; an hour the solar forecast does not hold has no sun.

    `hour_caps` (kW, keyed by the local hour's start) lowers `cap_kw` hour by hour: the hard cap H_h where the import
    target and the power level hold that hour (`plan_runtime.site_hour_caps`). `ceilings` gives an hour its soft
    ceiling under the demand charge: `(S_h kW, λ_h minor per kW[, the day its peak counts toward])`, the ceiling never
    above the hour's hard cap (`PlanSlot.soft_cap_kw`, `peak_price`, `peak_day`: the hour's local day where the
    ceiling does not say). Without either, the slots are exactly those of the scalar cap.

    `grid_charge_cap_kw`: the most a grid charge may be planned at, every slot (the HA-down cap control obeys, shared
    through `BatteryControl.plan_grid_charge_cap`); `None` is no bound.

    `export_cap_kw`: the most the site may export, every slot (a single-phase site's one phase at its fuse,
    `plan_runtime.site_export_cap_kw`): a sale is planned within it and sun beyond it is not sold; `None` is no
    bound. A slot whose sell price is below zero exports nothing either way (`export_curtail.curtail_slots`).

    `charge_room`: what the fuse guard lets a grid charge fill, every slot (`charge_import_cap_kw`, with the slot's
    own house load); `None` leaves the charge bound by `cap_kw` alone."""
    estimates: list[str] = []
    if solar_wh_by_hour is None:
        estimates.append(EST_NO_SOLAR)
    slots: list[PlanSlot] = []
    for price in prices:
        if price.end <= now:
            continue
        start = max(price.start, now)
        if (price.end - start).total_seconds() < MIN_SLOT_S:
            continue
        house = house_by_hour.get(hour_start(start, tz))
        if house is None or not _finite(house):
            if slots:
                estimates.append(EST_HORIZON_CUT)
            break
        if slots and slots[-1].end != start:
            break
        utc_hour = start.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        wh = None if solar_wh_by_hour is None else solar_wh_by_hour.get(utc_hour)
        local_hour = hour_start(start, tz)
        slot_cap = cap_kw
        hour_cap = None if hour_caps is None else hour_caps.get(local_hour)
        if hour_cap is not None and _finite(hour_cap):
            slot_cap = float(hour_cap) if slot_cap is None else min(slot_cap, float(hour_cap))
        ceiling = None if ceilings is None else ceilings.get(local_hour)
        soft_kw: float | None = None
        peak_price = 0.0
        peak_day: date | None = None
        if ceiling is not None and _finite(ceiling[0]) and _finite(ceiling[1]) and ceiling[1] > 0:
            soft_kw = max(0.0, float(ceiling[0]))
            soft_kw = soft_kw if slot_cap is None else min(soft_kw, slot_cap)
            peak_price = float(ceiling[1])
            counted = ceiling[2] if len(ceiling) > 2 else None
            zone = time_zones.require_zone(tz)
            peak_day = counted if isinstance(counted, date) else local_hour.astimezone(zone).date()
        slots.append(
            PlanSlot(
                start=start,
                end=price.end,
                buy=price.buy,
                sell=price.sell,
                sell_known=price.sell_known,
                house_kw=max(0.0, float(house)),
                solar_kw=max(0.0, float(wh) / 1000.0) if _finite(wh) else 0.0,
                car_kw=car_kw_in(start, price.end, car_windows),
                import_cap_kw=slot_cap,
                export_cap_kw=export_cap_kw,
                grid_charge_cap_kw=grid_charge_cap_kw,
                soft_cap_kw=soft_kw,
                peak_price=peak_price,
                peak_day=peak_day,
                charge_import_cap_kw=charge_import_cap_kw(slot_cap, charge_room, max(0.0, float(house))),
            )
        )
        if len(slots) >= MAX_SLOTS:
            break
    if any(not slot.sell_known for slot in slots):
        estimates.append(EST_SELL_UNKNOWN)
    return curtail_slots(slots), tuple(estimates)


def keep_min_gain(kept_cost: float, horizon_h: float, least_minor: float = KEEP_MIN_MINOR) -> float:
    """The gain a new plan needs to change the running slot's action (minor units): `least_minor` (the area's
    currency's, `plan_model.keep_min_minor`; `KEEP_MIN_MINOR` in SEK), or `KEEP_DAY_SHARE` of a day's cost at the
    plan's pace, whichever is larger."""
    day_cost = abs(kept_cost) * 24.0 / horizon_h if horizon_h > 0 else 0.0
    return max(least_minor, KEEP_DAY_SHARE * day_cost)


# ------------------------------------------------------------------------------------------------ the plan kept


@dataclass(frozen=True, slots=True)
class PlannedSlot:
    """A slot of the plan in force, as the shell keeps it between plans (and across a restart)."""

    start: datetime
    end: datetime
    action: str
    battery_kw: float
    soc_end_pct: float

    def as_row(self) -> list[Any]:
        return [self.start.isoformat(), self.end.isoformat(), self.action, round(self.battery_kw, 3), round(self.soc_end_pct, 2)]

    @classmethod
    def from_row(cls, raw: Any) -> PlannedSlot | None:
        if not isinstance(raw, list) or len(raw) != 5:
            return None
        start, end = parse_aware_datetime(raw[0]), parse_aware_datetime(raw[1])
        if start is None or end is None or end <= start or raw[2] not in ACTIONS:
            return None
        if not (_finite(raw[3]) and _finite(raw[4])):
            return None
        return cls(start, end, raw[2], float(raw[3]), float(raw[4]))


def planned_slots(decisions: Iterable[SlotDecision]) -> tuple[PlannedSlot, ...]:
    return tuple(PlannedSlot(d.start, d.end, d.action, d.battery_kw, d.soc_end_pct) for d in decisions)


def slot_at(slots: Sequence[PlannedSlot], moment: datetime) -> PlannedSlot | None:
    for slot in slots:
        if slot.start <= moment < slot.end:
            return slot
    return None


def slot_or_tail(
    slots: Sequence[PlannedSlot], moment: datetime, running: PlannedSlot | None
) -> PlannedSlot | None:
    """The slot to run at `moment`: the plan's (`slot_at`), else `running` (the slot run before, maybe of the plan
    before) through the end of its own slot where the plan starts within `MIN_SLOT_S`. A plan made in a quarter hour's
    last minute leaves that minute out (`build_slots`); without this the control handed the battery back for it and
    took it again only after its re-arm, minutes into the next quarter hour. A plan that is empty or starts later
    keeps nothing."""
    slot = slot_at(slots, moment)
    if slot is not None or running is None or not slots:
        return slot
    first = slots[0].start
    if running.start <= moment < running.end and moment < first and (first - moment).total_seconds() <= MIN_SLOT_S:
        return running if running.end <= first else replace(running, end=first)
    return None


def expected_soc_at(slots: Sequence[PlannedSlot], soc_at_plan: float, moment: datetime) -> float | None:
    """The SoC the plan expects at `moment` (%), straight between its slots' ends; `None` outside the plan."""
    before = soc_at_plan
    for slot in slots:
        if slot.start <= moment < slot.end:
            share = (moment - slot.start).total_seconds() / (slot.end - slot.start).total_seconds()
            return before + (slot.soc_end_pct - before) * share
        before = slot.soc_end_pct
    return None


def charge_short(bucket: Bucket | None) -> bool:
    """Whether a quarter hour that ran a grid charge (`Bucket.ran_action`) delivered less than the plan's power
    (`Bucket.ran_kw` over the quarter hour) by more than `CHARGE_SHORT_SHARE` of it and `CHARGE_SHORT_KWH`: the
    battery's charge on the AC side, scaled to the whole quarter hour. A quarter hour measured too little says
    nothing."""
    if bucket is None or bucket.ran_action != ACTION_GRID_CHARGE or bucket.ran_kw is None or not bucket.covered:
        return False
    planned = max(float(bucket.ran_kw), 0.0) * BUCKET.total_seconds() / 3600.0
    delivered = max(bucket.scaled(bucket.battery_ac), 0.0)
    short = planned - delivered
    return short > CHARGE_SHORT_KWH and short > CHARGE_SHORT_SHARE * planned


def soc_by_hour_end(decisions: Iterable[SlotDecision], tz: str) -> dict[datetime, float]:
    """The planned SoC at each local hour's end, keyed by the hour's start (the forecast log's shape): the SoC of the
    slot that ends the hour."""
    out: dict[datetime, float] = {}
    for decision in decisions:
        if hour_start(decision.end, tz) == decision.end:
            out[hour_start(decision.end - timedelta(seconds=1), tz)] = decision.soc_end_pct
    return out


@dataclass(slots=True)
class TriggerMemory:
    """What the last plan was made from, to tell when to plan again."""

    planned_at: datetime | None = None
    prices_key: Any = None
    forecast_key: Any = None
    hour: datetime | None = None
    inputs_key: Any = None
    soc_replan_at: datetime | None = None


def replan_trigger(
    memory: TriggerMemory,
    now: datetime,
    *,
    prices_key: Any,
    forecast_key: Any,
    hour: datetime,
    inputs_key: Any,
    soc_now: float | None,
    expected_soc: float | None,
    charge_short: bool = False,
) -> str | None:
    """Why to plan again now, or `None` (see the module). `charge_short`: the quarter hour that ended was a grid
    charge short of its plan (`charge_short`)."""
    if memory.planned_at is None:
        return TRIGGER_START
    if prices_key != memory.prices_key:
        return TRIGGER_PRICES
    if forecast_key != memory.forecast_key:
        return TRIGGER_FORECAST
    if hour != memory.hour:
        return TRIGGER_HOUR
    if inputs_key != memory.inputs_key:
        return TRIGGER_INPUTS
    if charge_short:
        return TRIGGER_CHARGE_SHORT
    if (
        soc_now is not None
        and expected_soc is not None
        and abs(soc_now - expected_soc) > SOC_DEVIATION_PCT
        and (memory.soc_replan_at is None or (now - memory.soc_replan_at).total_seconds() >= SOC_REPLAN_MIN_S)
    ):
        return TRIGGER_SOC
    return None


# ------------------------------------------------------------------------------------------------ reasons


def _reason(code: str, **params: Any) -> dict[str, Any]:
    return {"code": code, "params": {key: (round(value, 2) if isinstance(value, float) else value) for key, value in params.items()}}


def explain(plan: BatteryPlan, slots: Sequence[PlanSlot]) -> list[list[dict[str, Any]]]:
    """Each slot's reasons as `[{code, params}]` (see the module): why the action, then what bounds it."""
    decisions = plan.plan.decisions
    battery = plan.battery
    out: list[list[dict[str, Any]]] = []
    for index, (decision, slot) in enumerate(zip(decisions, slots)):
        reasons: list[dict[str, Any]] = []
        if index == 0 and plan.kept:
            reasons.append(_reason(REASON_KEPT_RUNNING, gain=float(plan.keep_gain or 0.0)))
        if decision.action in (ACTION_GRID_CHARGE, ACTION_HOLD):
            later = next(
                (j for j in range(index + 1, len(decisions)) if decisions[j].battery_kw < -IDLE_KW / 10), None
            )
            charge = decision.action == ACTION_GRID_CHARGE
            if later is None:
                code = REASON_CHARGE_FOR_END if charge else REASON_HOLD_FOR_END
                reasons.append(_reason(code, price=slot.buy, end_value=plan.end_value, kw=decision.battery_kw))
            else:
                code = REASON_CHARGE_FOR_LATER if charge else REASON_HOLD_FOR_LATER
                reasons.append(
                    _reason(
                        code,
                        price=slot.buy,
                        later_price=slots[later].buy,
                        later_start=slots[later].start.isoformat(),
                        kw=decision.battery_kw,
                    )
                )
        elif decision.action == ACTION_DISCHARGE_HOUSE:
            if decision.battery_kw < 0:
                reasons.append(_reason(REASON_COVER_HOUSE, price=slot.buy, kw=-decision.battery_kw))
            reasons.append(_reason(REASON_SELL_SUN, sell=slot.sell if slot.sell_known else None))
        elif decision.action == ACTION_EXPORT_DISCHARGE:
            reasons.append(_reason(REASON_EXPORT_DEAR, sell=slot.sell, kw=-decision.battery_kw))
        elif decision.action == ACTION_SHAVE:
            reasons.append(
                _reason(
                    REASON_SHAVE_PEAK,
                    ceiling_kw=float(slot.soft_cap_kw or 0.0),
                    peak_price=slot.peak_price,
                    kw=-decision.battery_kw,
                )
            )
        elif decision.battery_kw < -1e-6:
            reasons.append(_reason(REASON_COVER_HOUSE, price=slot.buy, kw=-decision.battery_kw))
        elif decision.battery_kw > 1e-6:
            reasons.append(_reason(REASON_STORE_SUN, kw=decision.battery_kw))
        else:
            reasons.append(_reason(REASON_IDLE))
        if decision.over_cap:
            reasons.append(_reason(REASON_OVER_CAP, cap_kw=float(slot.import_cap_kw or 0.0)))
        if (
            decision.action == ACTION_GRID_CHARGE
            and slot.grid_charge_cap_kw is not None
            and slot.grid_charge_cap_kw > max(0.0, -slot.net_kw) + IDLE_KW / 10
            and decision.battery_kw >= slot.grid_charge_cap_kw - IDLE_KW / 10
            and slot.grid_charge_cap_kw < battery.max_charge_kw - IDLE_KW / 10
        ):
            # Charged as much from the grid as the fuse allows (what control would run), not as much as it wanted.
            reasons.append(_reason(REASON_GRID_CHARGE_CAPPED, cap_kw=slot.grid_charge_cap_kw))
        if decision.curtailed_kwh > 0:
            reasons.append(_reason(REASON_CURTAILED, kwh=decision.curtailed_kwh))
        if decision.soc_end_pct <= battery.min_soc_pct + 0.1:
            reasons.append(_reason(REASON_AT_FLOOR, soc_pct=battery.min_soc_pct))
        elif decision.soc_end_pct >= battery.max_soc_pct - 0.1:
            reasons.append(_reason(REASON_AT_CEILING, soc_pct=battery.max_soc_pct))
        out.append(reasons)
    return out


def plan_view(plan: BatteryPlan, slots: Sequence[PlanSlot]) -> dict[str, Any]:
    """The plan for the diagnostics: the totals, and per slot the plan's and the baseline's figures and the reasons."""
    out = plan.as_dict()
    reasons = explain(plan, slots)
    for row, base, slot, why in zip(out["slots"], plan.baseline.decisions, slots, reasons):
        row["buy"] = round(slot.buy, 2)
        row["sell"] = round(slot.sell, 2) if slot.sell_known else None
        row["house_kw"] = round(slot.house_kw, 3)
        if slot.solar_kw:
            row["solar_kw"] = round(slot.solar_kw, 3)
        if slot.car_kw:
            row["car_kw"] = round(slot.car_kw, 3)
        row["baseline_cost"] = round(base.cost, 2)
        row["baseline_soc_end_pct"] = round(base.soc_end_pct, 1)
        row["reasons"] = why
    return out


# ------------------------------------------------------------------------------------------------ actuals


def bucket_start(moment: datetime) -> datetime:
    """The UTC quarter hour `moment` falls in (every zone's offset is whole quarter hours)."""
    moment = moment.astimezone(timezone.utc)
    return moment.replace(minute=moment.minute - moment.minute % 15, second=0, microsecond=0)


@dataclass(slots=True)
class Bucket:
    """One quarter hour: what the meters said, its prices and cap, and what the plan said about it.

    Energies in kWh over the time measured (`covered_s`); the battery's signed `+` charging, as read (`battery_kwh`,
    at the battery on a DC-side reading: the SoC's and the round trip's side) and on the AC side (`battery_ac_kwh`,
    `conversion_loss.py`: the meter's side, which the house, the review and the perfect plan count; `None` in a
    quarter hour from before it, which then counts as read). `first_*` is the first plan that covered it, `ran_*` the
    plan in force when it began (what would have been written). `asked_kw` is what SpotNav's control really asked of
    the battery through the whole quarter hour (kW, + a grid charge, - a sale): the lowest rate it had standing, the
    BMS' present charge limit where that was lower, or where it commanded nothing the house's deficit that a battery
    left to itself was asked to cover (`plan_runtime.house_deficit_kw`, -); 0 when it did not ask the same way
    throughout, `None` in a quarter hour from before it. A battery that stays clearly under it has shown its own limit
    (`learned.py`)."""

    start: datetime
    buy: float | None = None
    sell: float | None = None
    cap_kw: float | None = None
    import_kwh: float = 0.0
    export_kwh: float = 0.0
    car_kwh: float = 0.0
    battery_kwh: float = 0.0
    covered_s: float = 0.0
    soc_start: float | None = None
    soc_end: float | None = None
    first_action: str | None = None
    first_soc: float | None = None
    ran_action: str | None = None
    ran_kw: float | None = None
    ran_soc: float | None = None
    #: The same per mode planned beside it: `{mode: (action, kW)}`.
    ran_modes: dict[str, tuple[str, float]] = field(default_factory=dict)
    battery_ac_kwh: float | None = None
    asked_kw: float | None = None

    @property
    def end(self) -> datetime:
        return self.start + BUCKET

    @property
    def sell_counted(self) -> float:
        """What an exported kWh is counted at: its sell price, 0 where that is not known (priced, with no `sell`)."""
        return 0.0 if self.sell is None else self.sell

    @property
    def battery_ac(self) -> float:
        """The battery's energy on the AC side (kWh over the time measured, + charging; see the class)."""
        return self.battery_kwh if self.battery_ac_kwh is None else self.battery_ac_kwh

    def fill_ac(self, loss: tuple[float, float]) -> None:
        """A quarter hour from before the AC side: its battery energy turned with [loss] (`conversion_loss.ac_kw`)."""
        if self.battery_ac_kwh is None:
            hours = self.covered_s / 3600.0
            grid = self.import_kwh / hours if hours > 0 else None
            self.battery_ac_kwh = ac_kw(self.battery_kwh / hours, loss, grid) * hours if hours > 0 else 0.0

    @property
    def covered(self) -> bool:
        return self.covered_s >= MIN_COVERED_SHARE * BUCKET.total_seconds()

    def scaled(self, kwh: float) -> float:
        """A kWh over the time measured, as over the whole quarter hour."""
        return kwh * BUCKET.total_seconds() / self.covered_s if self.covered_s > 0 else 0.0

    @property
    def net_house_kw(self) -> float | None:
        """The house less the sun (kW): the grid less the cars and the battery (on the AC side)."""
        if not self.covered:
            return None
        hours = self.covered_s / 3600.0
        return (self.import_kwh - self.export_kwh - self.car_kwh - self.battery_ac) / hours

    def actual_action(self) -> str | None:
        """What the battery really did, in the plan's words where they fit."""
        if not self.covered:
            return None
        hours = self.covered_s / 3600.0
        battery_kw = self.battery_kwh / hours
        import_kw = self.import_kwh / hours
        export_kw = self.export_kwh / hours
        if battery_kw > IDLE_KW:
            return DID_GRID_CHARGE if import_kw > IDLE_KW and export_kw < IDLE_KW else DID_STORE_SUN
        if battery_kw < -IDLE_KW:
            return DID_EXPORT_DISCHARGE if export_kw > IDLE_KW else DID_DISCHARGE
        return DID_IDLE

    def as_row(self) -> list[Any]:
        def r(value: float | None, digits: int = 4) -> float | None:
            return None if value is None else round(value, digits)

        return [
            self.start.isoformat(),
            r(self.buy, 3),
            r(self.sell, 3),
            r(self.cap_kw, 3),
            r(self.import_kwh),
            r(self.export_kwh),
            r(self.car_kwh),
            r(self.battery_kwh),
            round(self.covered_s, 1),
            r(self.soc_start, 2),
            r(self.soc_end, 2),
            self.first_action,
            r(self.first_soc, 2),
            self.ran_action,
            r(self.ran_kw, 3),
            r(self.ran_soc, 2),
            {mode: [action, round(kw, 3)] for mode, (action, kw) in sorted(self.ran_modes.items())} or None,
            r(self.battery_ac_kwh),
            r(self.asked_kw, 3),
        ]

    @classmethod
    def from_row(cls, raw: Any) -> Bucket | None:
        # 18 fields with an action at 16: a row from before the modes, whose export variant is dropped; 17: a row from
        # before the AC side; 19: with what the control asked (`asked_kw`).
        if not isinstance(raw, list) or len(raw) not in (17, 18, 19):
            return None
        asked = raw[18] if len(raw) == 19 else None
        if asked is not None and not _finite(asked):
            return None
        old = len(raw) == 18 and isinstance(raw[16], str)
        battery_ac = None if len(raw) == 17 or old else raw[17]
        if battery_ac is not None and not _finite(battery_ac):
            return None
        start = parse_aware_datetime(raw[0])
        if start is None:
            return None
        numbers = [raw[i] for i in (1, 2, 3, 9, 10, 12, 14, 15)]
        if any(value is not None and not _finite(value) for value in numbers):
            return None
        energies = [raw[i] for i in (4, 5, 6, 7, 8)]
        if not all(_finite(value) for value in energies) or raw[8] < 0:
            return None
        actions = (raw[11], raw[13])
        if any(action is not None and action not in ACTIONS for action in actions):
            return None
        ran_modes: dict[str, tuple[str, float]] = {}
        if not old and raw[16] is not None:
            if not isinstance(raw[16], Mapping):
                return None
            for mode, pair in raw[16].items():
                if mode not in REVIEWED or not isinstance(pair, list) or len(pair) != 2:
                    return None
                if pair[0] not in ACTIONS or not _finite(pair[1]):
                    return None
                ran_modes[mode] = (pair[0], float(pair[1]))
        return cls(
            start=start.astimezone(timezone.utc),
            buy=raw[1],
            sell=raw[2],
            cap_kw=raw[3],
            import_kwh=float(raw[4]),
            export_kwh=float(raw[5]),
            car_kwh=float(raw[6]),
            battery_kwh=float(raw[7]),
            covered_s=float(raw[8]),
            soc_start=raw[9],
            soc_end=raw[10],
            first_action=raw[11],
            first_soc=raw[12],
            ran_action=raw[13],
            ran_kw=raw[14],
            ran_soc=raw[15],
            ran_modes=ran_modes,
            battery_ac_kwh=None if battery_ac is None else float(battery_ac),
            asked_kw=None if asked is None else float(asked),
        )

    def view(self) -> dict[str, Any]:
        """The quarter hour for the diagnostics: the plan's action beside what the battery did."""
        hours = self.covered_s / 3600.0
        return {
            "start": self.start.isoformat(),
            "planned": self.ran_action,
            "planned_by_mode": {mode: action for mode, (action, _kw) in sorted(self.ran_modes.items())},
            "planned_soc_pct": None if self.ran_soc is None else round(self.ran_soc, 1),
            "first_planned": self.first_action,
            "actual": self.actual_action(),
            "battery_kw": round(self.battery_kwh / hours, 3) if self.covered else None,
            "grid_kw": round((self.import_kwh - self.export_kwh) / hours, 3) if self.covered else None,
            "soc_pct": None if self.soc_end is None else round(self.soc_end, 1),
        }


@dataclass(slots=True)
class _Sample:
    at: datetime
    grid_kw: float | None
    car_kw: float | None
    battery_kw: float | None
    battery_ac_kw: float | None = None
    asked_kw: float | None = None


@dataclass(slots=True)
class PlanActuals:
    """The quarter hours measured, the first action planned for those to come, and the plan's own house rows."""

    buckets: dict[datetime, Bucket] = field(default_factory=dict)
    #: The first plan's action and SoC for each quarter hour still to come.
    firsts: dict[datetime, tuple[str, float]] = field(default_factory=dict)
    #: `{local hour start (UTC): the site's mean kW net of the battery and the cars}`.
    rows: dict[datetime, float] = field(default_factory=dict)
    last: _Sample | None = None
    #: The quarter hours whose modes ran their best plans (`plan_runtime`'s best plans: each mode planned under the
    #: best grid charge rule its plant's brand can reach); a quarter hour opened before them, or with the plan in force
    #: standing in for a mode the CPU budget left out, is not among them.
    best: set[datetime] = field(default_factory=set)
    #: Each quarter hour's action per planning mode as the night's review planned the day again closed loop
    #: (`review_replay.py`), for the facit's runs of the modes; `{start: {mode: (action, kW)}}`.
    replayed: dict[datetime, dict[str, tuple[str, float]]] = field(default_factory=dict)

    def note_first(self, slots: Sequence[PlannedSlot], soc_at_plan: float) -> None:
        """Keep each future quarter hour's first planned action and the SoC planned at its end (straight between
        the slots' ends)."""
        for slot in slots:
            moment = bucket_start(slot.start)
            if moment < slot.start:
                moment += BUCKET
            while moment < slot.end:
                if moment not in self.firsts and moment not in self.buckets:
                    soc = expected_soc_at(slots, soc_at_plan, moment + BUCKET - timedelta(microseconds=1))
                    self.firsts[moment] = (slot.action, slot.soc_end_pct if soc is None else soc)
                moment += BUCKET

    def open(
        self,
        start: datetime,
        *,
        price: PriceSlot | None,
        cap_kw: float | None,
        ran: PlannedSlot | None,
        ran_modes: Mapping[str, PlannedSlot | None] | None = None,
    ) -> Bucket:
        """The quarter hour starting at `start`, opened with the prices and the plan in force when it began."""
        bucket = self.buckets.get(start)
        if bucket is not None:
            return bucket
        bucket = Bucket(start=start, cap_kw=cap_kw)
        if price is not None:
            bucket.buy, bucket.sell = price.buy, price.shown_sell
        first = self.firsts.pop(start, None)
        if first is not None:
            bucket.first_action, bucket.first_soc = first
        if ran is not None:
            bucket.ran_action = ran.action
            bucket.ran_kw = ran.battery_kw
            bucket.ran_soc = ran.soc_end_pct
        for mode, slot in (ran_modes or {}).items():
            if slot is not None:
                bucket.ran_modes[mode] = (slot.action, slot.battery_kw)
        self.buckets[start] = bucket
        return bucket

    def observe(
        self,
        now: datetime,
        grid_kw: float | None,
        car_kw: float | None,
        battery_kw: float | None,
        soc: float | None,
        battery_ac_kw: float | None = None,
        asked_kw: float | None = None,
    ) -> None:
        """A reading: the last one's power counts until now in its quarter hour (a gap over `MAX_GAP_S` counts
        nothing); the SoC marks the quarter hour's start and end. [battery_ac_kw] is the battery's power on the AC side
        (`conversion_loss.ac_kw`), the reading as it is where not given. [asked_kw] is what SpotNav's control asks of
        the battery now (`Bucket.asked_kw`), `None` when it asks nothing."""
        last = self.last
        if last is not None:
            gap = (now - last.at).total_seconds()
            bucket = self.buckets.get(bucket_start(last.at))
            if (
                bucket is not None
                and 0 < gap <= MAX_GAP_S
                and last.grid_kw is not None
                and last.car_kw is not None
                and last.battery_kw is not None
            ):
                hours = gap / 3600.0
                if last.grid_kw >= 0:
                    bucket.import_kwh += last.grid_kw * hours
                else:
                    bucket.export_kwh -= last.grid_kw * hours
                bucket.car_kwh += max(0.0, last.car_kw) * hours
                if bucket.battery_ac_kwh is None:
                    bucket.battery_ac_kwh = bucket.battery_kwh  # a quarter hour begun before the AC side
                bucket.battery_kwh += last.battery_kw * hours
                ac = last.battery_kw if last.battery_ac_kw is None else last.battery_ac_kw
                bucket.battery_ac_kwh += ac * hours
                asked, standing = last.asked_kw, bucket.asked_kw
                if asked is None or (standing is None and bucket.covered_s > 0) or (standing or asked) * asked <= 0:
                    bucket.asked_kw = 0.0  # nothing asked, or not the same way, for a part of it
                elif standing is None or abs(asked) < abs(standing):
                    bucket.asked_kw = asked
                bucket.covered_s += gap
        bucket = self.buckets.get(bucket_start(now))
        if bucket is not None and soc is not None and _finite(soc):
            if bucket.soc_start is None:
                bucket.soc_start = soc
            bucket.soc_end = soc
        self.last = _Sample(now, grid_kw, car_kw, battery_kw, battery_ac_kw, asked_kw)

    def close_hours(self, now: datetime, tz: str) -> list[datetime]:
        """Turn every local hour that has ended and whose quarter hours are measured into a house row; the hours
        added."""
        current = hour_start(now, tz)
        by_hour: dict[datetime, list[Bucket]] = {}
        for bucket in self.buckets.values():
            start = hour_start(bucket.start, tz)
            if start < current and start not in self.rows:
                by_hour.setdefault(start, []).append(bucket)
        added: list[datetime] = []
        for start, buckets in sorted(by_hour.items()):
            covered = [bucket for bucket in buckets if bucket.covered]
            if len(covered) * 2 < len(buckets) or not covered:
                continue
            kwh = sum(b.import_kwh - b.export_kwh - b.car_kwh - b.battery_ac for b in covered)
            hours = sum(b.covered_s for b in covered) / 3600.0
            self.rows[start] = kwh / hours
            added.append(start)
        return added

    def prune(self, now: datetime) -> None:
        oldest = now - timedelta(days=BUCKET_DAYS)
        self.buckets = {start: b for start, b in self.buckets.items() if start >= oldest}
        self.best = {start for start in self.best if start >= oldest}
        self.replayed = {start: chosen for start, chosen in self.replayed.items() if start >= oldest}
        current = bucket_start(now)
        self.firsts = {start: first for start, first in self.firsts.items() if start >= current}
        oldest_row = now - timedelta(days=ROWS_DAYS)
        self.rows = {start: kw for start, kw in self.rows.items() if start >= oldest_row}

    def soc_at_hour_end(self, hour: datetime, tz: str) -> float | None:
        """The SoC read at the end of the local hour starting at `hour` (its last quarter hour's last reading)."""
        end = hour + timedelta(hours=1)
        last = self.buckets.get(end - BUCKET)
        if last is None or hour_start(last.start, tz) != hour:
            return None
        return last.soc_end

    def as_dict(self) -> dict[str, Any]:
        return {
            "buckets": [bucket.as_row() for _start, bucket in sorted(self.buckets.items())],
            "firsts": [[start.isoformat(), action, round(soc, 2)] for start, (action, soc) in sorted(self.firsts.items())],
            "rows": [[start.isoformat(), round(kw, 4)] for start, kw in sorted(self.rows.items())],
            "best": [start.isoformat() for start in sorted(self.best) if start in self.buckets],
            "replayed": [
                [start.isoformat(), {name: [action, round(kw, 3)] for name, (action, kw) in sorted(chosen.items())}]
                for start, chosen in sorted(self.replayed.items())
            ],
        }

    @classmethod
    def from_dict(cls, raw: Any, now: datetime) -> PlanActuals:
        actuals = cls()
        if not isinstance(raw, Mapping):
            return actuals
        for row in _list(raw.get("buckets")):
            bucket = Bucket.from_row(row)
            if bucket is not None:
                actuals.buckets[bucket.start] = bucket
        for row in _list(raw.get("firsts")):
            if isinstance(row, list) and len(row) == 3 and row[1] in ACTIONS and _finite(row[2]):
                start = parse_aware_datetime(row[0])
                if start is not None:
                    actuals.firsts[start.astimezone(timezone.utc)] = (row[1], float(row[2]))
        for row in _list(raw.get("rows")):
            if isinstance(row, list) and len(row) == 2 and _finite(row[1]):
                start = parse_aware_datetime(row[0])
                if start is not None:
                    actuals.rows[start.astimezone(timezone.utc)] = float(row[1])
        # A record from before the best plans has none.
        for row in _list(raw.get("best")):
            start = parse_aware_datetime(row) if isinstance(row, str) else None
            if start is not None:
                actuals.best.add(start.astimezone(timezone.utc))
        # A record from before the closed-loop review has none.
        for row in _list(raw.get("replayed")):
            parsed = _replayed_row(row)
            if parsed is not None:
                actuals.replayed[parsed[0]] = parsed[1]
        actuals.prune(now)
        return actuals


# ------------------------------------------------------------------------------------------------ the review


@dataclass(frozen=True, slots=True)
class Run:
    """One way the day could have gone: what it cost (minor units) and where it left the battery."""

    cost: float
    end_soc_pct: float


@dataclass(frozen=True, slots=True)
class DayReview:
    """One local day side by side (see the module): what really happened, the plan's actions (the site's mode) on the
    same measured load and sun, each mode planned beside it that ran the whole day (`modes`), and plain
    self-consumption. Each run's `net` charges it the change of its stored energy at `end_value`; the savings are
    against self-consumption's net, so a positive figure is money saved."""

    day: date
    reviewed_at: datetime
    quarters: int
    covered: int
    unplanned: int
    start_soc_pct: float
    end_value: float
    usable_kwh: float
    actual: Run
    plan: Run
    self_consumption: Run
    modes: dict[str, Run] = field(default_factory=dict)
    soc_mae: float | None = None
    #: The site's mode the day was planned in (the last one in force).
    mode: str | None = None
    #: What the site exported in quarter hours with a sell price below zero (kWh) and what it cost (minor units):
    #: what the export-limit rule (`export_curtail.py`) would have saved. Apart from the runs above.
    curtail_kwh: float = 0.0
    curtail_saving: float = 0.0
    #: What the covered quarter hours would have cost with no battery (minor units; `review_baselines.py`); `None` in
    #: a review from before it.
    no_battery_cost: float | None = None
    #: What the sun gave over the `sun_quarters` quarter hours that had a production figure (minor units). `None`
    #: quarters: not asked for yet (the production comes from the statistics a little later); 0: no figure.
    sun_gave: float = 0.0
    sun_quarters: int | None = None
    #: The day against its perfect plan in hindsight (`hindsight.py`); `None` until it is worked out (the night after,
    #: again once the next day's prices are known) and in a review from before it.
    facit: Facit | None = None
    #: The battery's cells over the day, where the battery reports their temperature (`hindsight.cell_temperature`).
    cell_temperature: CellTemperature | None = None
    #: What each run's day peak adds to the month's demand charge (minor units; `demand_plan.day_demand_cost`), keyed
    #: `actual`, `plan`, `self_consumption` and each mode reviewed; `None` without a priced part that month.
    demand: Mapping[str, float] | None = None
    #: How the battery was counted on the AC side (`Bucket.battery_ac`; 2026-11-24 on): `BATTERY_AC_MEASURED` from the
    #: quarter hours measured, `BATTERY_AC_STATISTICS` rebuilt from the recorder (`review_rebuild.py`); `None` in a
    #: review from before it, which counted the battery as read (on a DC-side reading the inverter's loss in the house).
    battery_ac: str | None = None
    #: What the modes' runs were planned under (`modes_basis`): `MODES_BEST` every planned quarter hour under the best
    #: grid charge rule the plant's brand can reach, `MODES_MIXED` some of them; `None` the cap the site had then (every
    #: review from before the best plans). The plan's own run (`plan`) is always the plan in force.
    modes_basis: str | None = None
    #: Whether the modes' runs (and the plan's) were planned again closed loop, each from its own simulated battery
    #: (`review_replay.py`: a battery that did not follow the plans); false: each quarter hour's recorded first action.
    replanned: bool = False

    def net(self, run: Run) -> float:
        return run.cost - (run.end_soc_pct - self.start_soc_pct) / 100 * self.usable_kwh * self.end_value

    @property
    def saving(self) -> float:
        """The plan against self-consumption: the one figure to show."""
        return self.net(self.self_consumption) - self.net(self.plan)

    @property
    def mode_savings(self) -> dict[str, float]:
        """Each mode planned beside the plan, against self-consumption."""
        base = self.net(self.self_consumption)
        return {mode: base - self.net(run) for mode, run in self.modes.items()}

    @property
    def actual_saving(self) -> float:
        """What the battery's own way (its optimiser, or plain self-consumption) earned against the same baseline."""
        return self.net(self.self_consumption) - self.net(self.actual)

    @property
    def battery_saving(self) -> float | None:
        """What the day really cost against the same day with no battery (positive: money the battery saved): the
        figure to hold up against the battery's own app. `None` for a review from before it."""
        return None if self.no_battery_cost is None else self.no_battery_cost - self.actual.cost

    @property
    def sun_value(self) -> float | None:
        """What the sun gave, `None` while its production is not known."""
        return self.sun_gave if self.sun_quarters else None

    @property
    def against_nothing(self) -> float | None:
        """The sun and the battery together against neither, over a day whose every covered quarter hour has the sun's
        production; `None` otherwise."""
        battery, sun = self.battery_saving, self.sun_value
        return None if battery is None or sun is None or self.sun_quarters != self.covered else battery + sun

    @property
    def bill_savings(self) -> dict[str, float] | None:
        """Each run against self-consumption on the full bill: its net plus its demand cost; `None` without one."""
        demand = self.demand
        if demand is None:
            return None
        runs = {"actual": self.actual, "plan": self.plan, **self.modes}
        base = self.net(self.self_consumption) + demand.get("self_consumption", 0.0)
        return {name: base - (self.net(run) + demand.get(name, 0.0)) for name, run in runs.items()}

    def with_sun(self, usable: Iterable[Bucket], sun_kwh: Mapping[datetime, float]) -> DayReview:
        """This review with what the sun gave over [usable] (the day's covered quarter hours) from [sun_kwh] (per UTC
        quarter hour)."""
        gave, quarters = sun_gave(usable, sun_kwh)
        return replace(self, sun_gave=gave, sun_quarters=quarters)

    def as_dict(self) -> dict[str, Any]:
        def run(item: Run | None) -> dict[str, Any] | None:
            if item is None:
                return None
            return {"cost": round(item.cost, 3), "end_soc_pct": round(item.end_soc_pct, 4), "net": round(self.net(item), 2)}

        return {
            "date": self.day.isoformat(),
            "reviewed_at": self.reviewed_at.isoformat(),
            "quarters": self.quarters,
            "covered": self.covered,
            "unplanned": self.unplanned,
            "start_soc_pct": round(self.start_soc_pct, 4),
            "end_value": round(self.end_value, 2),
            "usable_kwh": self.usable_kwh,
            "actual": run(self.actual),
            "mode": self.mode,
            "plan": run(self.plan),
            "modes": {mode: run(item) for mode, item in sorted(self.modes.items())},
            "self_consumption": run(self.self_consumption),
            "saving": round(self.saving, 2),
            "mode_savings": {mode: round(value, 2) for mode, value in sorted(self.mode_savings.items())},
            "actual_saving": round(self.actual_saving, 2),
            "soc_mae": None if self.soc_mae is None else round(self.soc_mae, 2),
            "curtail": {"kwh": round(self.curtail_kwh, 3), "saving": round(self.curtail_saving, 2)},
            "baselines": {
                "no_battery_cost": None if self.no_battery_cost is None else round(self.no_battery_cost, 3),
                "sun_gave": round(self.sun_gave, 3),
                "sun_quarters": self.sun_quarters,
            },
            "facit": None if self.facit is None else self.facit.as_dict(),
            "cell_temperature": None if self.cell_temperature is None else self.cell_temperature.as_dict(),
            "battery_ac": self.battery_ac,
            # Only where set, so a review from before it reads as before.
            **({"modes_basis": self.modes_basis} if self.modes_basis is not None else {}),
            **({"replanned": True} if self.replanned else {}),
            **self._demand_dict(),
        }

    def _demand_dict(self) -> dict[str, Any]:
        """`demand` in the review's dict: only where a part was priced, so a review without one reads as before."""
        if self.demand is None:
            return {}
        return {
            "demand": {
                "cost": {name: round(value, 2) for name, value in sorted(self.demand.items())},
                "bill_savings": {name: round(value, 2) for name, value in sorted((self.bill_savings or {}).items())},
            }
        }

    @classmethod
    def from_dict(cls, raw: Any) -> DayReview | None:
        if not isinstance(raw, Mapping):
            return None

        def run(item: Any) -> Run:
            return Run(float(item["cost"]), float(item["end_soc_pct"]))

        try:
            reviewed_at = datetime.fromisoformat(raw["reviewed_at"])
            if reviewed_at.tzinfo is None:
                return None
            return cls(
                day=date.fromisoformat(raw["date"]),
                reviewed_at=reviewed_at,
                quarters=int(raw["quarters"]),
                covered=int(raw["covered"]),
                unplanned=int(raw["unplanned"]),
                start_soc_pct=float(raw["start_soc_pct"]),
                end_value=float(raw["end_value"]),
                usable_kwh=float(raw["usable_kwh"]),
                actual=run(raw["actual"]),
                plan=run(raw["plan"]),
                self_consumption=run(raw["self_consumption"]),
                # A review from before the modes kept an export variant (`plan_export`): not a mode, dropped.
                modes={mode: run(item) for mode, item in (raw.get("modes") or {}).items() if mode in REVIEWED},
                soc_mae=None if raw.get("soc_mae") is None else float(raw["soc_mae"]),
                mode=raw.get("mode") if raw.get("mode") in MODES else None,
                **_curtail_from(raw.get("curtail")),
                **_baselines_from(raw.get("baselines")),
                facit=Facit.from_dict(raw.get("facit")),
                cell_temperature=CellTemperature.from_dict(raw.get("cell_temperature")),
                demand=_demand_from(raw.get("demand")),
                battery_ac=raw.get("battery_ac") if raw.get("battery_ac") in BATTERY_AC else None,
                modes_basis=raw.get("modes_basis") if raw.get("modes_basis") in MODES_BASES else None,
                replanned=raw.get("replanned") is True,
            )
        except (AttributeError, KeyError, TypeError, ValueError):
            return None


def _replayed_row(raw: Any) -> tuple[datetime, dict[str, tuple[str, float]]] | None:
    """A stored row of `PlanActuals.replayed`; `None` where it is malformed."""
    if not isinstance(raw, list) or len(raw) != 2 or not isinstance(raw[0], str) or not isinstance(raw[1], Mapping):
        return None
    start = parse_aware_datetime(raw[0])
    if start is None:
        return None
    chosen: dict[str, tuple[str, float]] = {}
    for name, pair in raw[1].items():
        if name not in MODES or not isinstance(pair, list) or len(pair) != 2 or pair[0] not in ACTIONS:
            return None
        if not _finite(pair[1]):
            return None
        chosen[name] = (pair[0], float(pair[1]))
    return start.astimezone(timezone.utc), chosen


def _list(value: Any) -> list[Any]:
    """A stored list, or none when the record holds something else there."""
    return value if isinstance(value, list) else []


def _demand_from(raw: Any) -> dict[str, float] | None:
    """A stored review's demand costs; a review from before them, or without a priced part, has none."""
    cost = raw.get("cost") if isinstance(raw, Mapping) else None
    if not isinstance(cost, Mapping):
        return None
    return {str(name): float(value) for name, value in cost.items() if _finite(value)}


def _curtail_from(raw: Any) -> dict[str, float]:
    """A stored review's curtail figures; a review from before the rule has none."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, float] = {}
    for key, name in (("kwh", "curtail_kwh"), ("saving", "curtail_saving")):
        value = raw.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value >= 0:
            out[name] = float(value)
    return out


def _baselines_from(raw: Any) -> dict[str, Any]:
    """A stored review's baseline figures; a review from before them has none."""
    if not isinstance(raw, Mapping):
        return {}
    out: dict[str, Any] = {}
    cost, gave, quarters = raw.get("no_battery_cost"), raw.get("sun_gave"), raw.get("sun_quarters")
    if _finite(cost):
        out["no_battery_cost"] = float(cost)
    if _finite(gave) and isinstance(quarters, int) and not isinstance(quarters, bool) and quarters >= 0:
        out["sun_gave"], out["sun_quarters"] = float(gave), quarters
    return out


def review_totals(reviews: Sequence[DayReview]) -> dict[str, Any]:
    """The reviewed days summed (the running total over what is kept, `REVIEW_DAYS`): the nets of each run and the
    savings against self-consumption. Each mode's saving sums only the days it ran (`days`), beside the plan's on
    those same days (`saving_same_days_plan`)."""
    modes: dict[str, dict[str, Any]] = {}
    for mode in REVIEWED:
        ran = [review for review in reviews if mode in review.modes]
        if ran:
            modes[mode] = {
                "days": len(ran),
                "saving": round(sum(review.mode_savings[mode] for review in ran), 2),
                "saving_same_days_plan": round(sum(review.saving for review in ran), 2),
            }
    return {
        "days": len(reviews),
        "first": None if not reviews else reviews[0].day.isoformat(),
        "last": None if not reviews else reviews[-1].day.isoformat(),
        "actual_net": round(sum(review.net(review.actual) for review in reviews), 2),
        "plan_net": round(sum(review.net(review.plan) for review in reviews), 2),
        "self_consumption_net": round(sum(review.net(review.self_consumption) for review in reviews), 2),
        "saving": round(sum(review.saving for review in reviews), 2),
        "actual_saving": round(sum(review.actual_saving for review in reviews), 2),
        "battery_saving": round(sum(review.battery_saving or 0.0 for review in reviews), 2),
        "sun_gave": round(sum(review.sun_value or 0.0 for review in reviews), 2),
        "modes": modes,
        "curtail": {
            "kwh": round(sum(review.curtail_kwh for review in reviews), 3),
            "saving": round(sum(review.curtail_saving for review in reviews), 2),
        },
        **_demand_totals(reviews),
    }


def _demand_totals(reviews: Sequence[DayReview]) -> dict[str, Any]:
    """The days with a demand cost summed: each run's cost and its saving on the full bill; nothing without one."""
    priced = [review for review in reviews if review.demand is not None]
    if not priced:
        return {}
    cost: dict[str, float] = {}
    savings: dict[str, float] = {}
    for review in priced:
        for name, value in (review.demand or {}).items():
            cost[name] = cost.get(name, 0.0) + value
        for name, value in (review.bill_savings or {}).items():
            savings[name] = savings.get(name, 0.0) + value
    return {
        "demand": {
            "days": len(priced),
            "cost": {name: round(value, 2) for name, value in sorted(cost.items())},
            "bill_savings": {name: round(value, 2) for name, value in sorted(savings.items())},
        }
    }


def _actual_slot(bucket: Bucket) -> PlanSlot:
    return measured_slot(bucket)


class _Sim:
    """One simulated battery run over the measured quarter hours."""

    def __init__(self, battery: BatteryParams, start_kwh: float) -> None:
        self.battery = battery
        self.kwh = start_kwh
        self.cost = 0.0
        self.grid: list[tuple[datetime, float]] = []

    def step(self, slot: PlanSlot, action: str, charge_kw: float) -> None:
        power = action_power(slot, self.battery, self.kwh, action, charge_kw)
        ran = run_slot(slot, self.battery, self.kwh, action, power)
        self.cost += ran.cost
        self.kwh = ran.soc_end_pct / 100 * self.battery.usable_kwh
        self.grid.append((slot.start, ran.grid_kw))

    def run(self) -> Run:
        return Run(self.cost, self.kwh / self.battery.usable_kwh * 100)


def modes_basis(buckets: Iterable[Bucket], best: Collection[datetime], day: date, tz: str) -> str | None:
    """What a day's modes were planned under (`DayReview.modes_basis`): the day's planned quarter hours (measured,
    priced, with the plan in force) against [best] (`PlanActuals.best`)."""
    zone = time_zones.require_zone(tz)
    planned = [
        b.start for b in buckets
        if b.start.astimezone(zone).date() == day and b.covered and b.buy is not None and b.ran_action is not None
    ]
    under = sum(1 for start in planned if start in best)
    if not planned or under == 0:
        return None
    return MODES_BEST if under == len(planned) else MODES_MIXED


def review_day(
    day: date,
    buckets: Iterable[Bucket],
    battery: BatteryParams,
    tz: str,
    now: datetime,
    modes: Iterable[str] = (),
    mode: str | None = None,
    demand: DemandBasis | None = None,
    wear: float = 0.0,
    replayed: Mapping[datetime, Mapping[str, tuple[str, float]]] | None = None,
    recorded_plan: bool = False,
) -> DayReview | None:
    """The day's runs over its measured quarter hours (see the module); `None` when no quarter hour was measured
    with its prices or no SoC was read. [battery] is the battery at its own floor, which every run keeps; [modes] the
    planning modes to review beside the plan, and [mode] the site's. A mode is reviewed when it ran in every planned
    quarter hour. [demand] (`demand_plan.demand_basis`) adds each run's demand cost where a part is priced. [wear]
    (minor per kWh, the site's true wear) is the charge's part of what a refill costs in the day's end value.
    [replayed] (`review_replay.py`: the day planned again closed loop, `{start: {mode: (action, kW)}}`) takes the place
    of the recorded actions for the plan (the site's [mode]) and every planning mode in it; the variants keep theirs.
    The review is then `replanned`. [recorded_plan] keeps the recorded actions for the plan also then: a day on which
    don't add was the plan in force (`noadd_held`), whose plan is not the site's mode replayed."""
    zone = time_zones.require_zone(tz)
    buckets = list(buckets)
    rows = sorted(
        (bucket for bucket in buckets if bucket.start.astimezone(zone).date() == day), key=lambda bucket: bucket.start
    )
    usable = [bucket for bucket in rows if bucket.covered and bucket.buy is not None]
    socs = [bucket for bucket in rows if bucket.soc_start is not None]
    if not usable or not socs:
        return None
    start_soc = float(socs[0].soc_start)  # type: ignore[arg-type]
    end_soc = float(next(b.soc_end for b in reversed(rows) if b.soc_end is not None))  # type: ignore[arg-type]
    # The day stands in for the next (`plan.end_worth`): its median less the round trip, at most the refill of the day
    # and of the days before it that the quarter hours kept still price (`plan.REFILL_DAYS` in all).
    day_end = datetime.combine(day + timedelta(days=1), datetime.min.time(), zone)
    priced: list[list[tuple[float, float]]] = [[] for _ in range(REFILL_DAYS)]
    for bucket in buckets:
        back = int((day_end - bucket.end).total_seconds() // 86400)
        if bucket.buy is not None and _finite(bucket.buy) and 0 <= back < REFILL_DAYS:
            priced[back].append((float(bucket.buy), (bucket.end - bucket.start).total_seconds() / 3600.0))
    # The refill sized as the live plan sizes it (`hindsight.day_refill`): the day's own need, not a whole battery.
    refill = day_refill(usable, battery)
    end_value = end_worth(
        statistics.median(float(b.buy) for b in usable),  # type: ignore[arg-type]
        priced,
        battery,
        wear,
        refill.charge_kw,
        refill.need_kwh,
    )
    start_kwh = min(battery.max_kwh, max(battery.min_kwh, battery.usable_kwh * start_soc / 100))
    planned = [b for b in usable if b.ran_action is not None]
    replanned = replayed is not None and all(b.start in replayed for b in usable)
    chosen = replayed if replanned and replayed is not None else {}
    again = {name for name in modes if any(name in item for item in chosen.values())}
    reviewed = [
        name for name in modes
        if (name in again and all(name in chosen[b.start] for b in usable))
        or (name not in again and planned and all(name in b.ran_modes for b in planned))
    ]

    actual_cost = 0.0
    plan = _Sim(battery, start_kwh)
    base = _Sim(battery, start_kwh)
    sims = {name: _Sim(battery, start_kwh) for name in reviewed}
    unplanned = 0
    errors: list[float] = []
    curtail_kwh = curtail_saving = 0.0
    actual_grid: list[tuple[datetime, float]] = []
    for bucket in usable:  # no run counts a quarter hour the meters lost; the sims' battery idles through it
        if curtails(bucket.sell):
            exported = bucket.scaled(bucket.export_kwh)
            curtail_kwh += exported
            curtail_saving += would_save(exported, float(bucket.sell))  # type: ignore[arg-type]
        actual_cost += bucket.scaled(bucket.import_kwh) * (bucket.buy or 0.0) - bucket.scaled(bucket.export_kwh) * bucket.sell_counted
        actual_grid.append((bucket.start, (bucket.scaled(bucket.import_kwh) - bucket.scaled(bucket.export_kwh)) / (BUCKET.total_seconds() / 3600)))
        slot = _actual_slot(bucket)
        if bucket.ran_action is None:
            unplanned += 1
        if replanned and not recorded_plan:
            action, kw = chosen[bucket.start].get(mode or "", (ACTION_SELF_CONSUME, 0.0))
            plan.step(slot, action, kw)
        else:
            plan.step(slot, bucket.ran_action or ACTION_SELF_CONSUME, bucket.ran_kw or 0.0)
        for name, sim in sims.items():
            source = chosen[bucket.start] if name in again else bucket.ran_modes
            action, kw = source.get(name, (ACTION_SELF_CONSUME, 0.0))
            sim.step(slot, action, kw)
        base.step(slot, ACTION_SELF_CONSUME, 0.0)
        if bucket.ran_soc is not None and bucket.soc_end is not None:
            errors.append(abs(bucket.soc_end - bucket.ran_soc))
    demand_cost: dict[str, float] | None = None
    if demand is not None and demand.priced:
        demand_cost = {
            "actual": day_demand_cost(demand, actual_grid),
            "plan": day_demand_cost(demand, plan.grid),
            "self_consumption": day_demand_cost(demand, base.grid),
            **{name: day_demand_cost(demand, sim.grid) for name, sim in sims.items()},
        }
    return DayReview(
        day=day,
        reviewed_at=now,
        quarters=len(rows),
        covered=len(usable),
        unplanned=unplanned,
        start_soc_pct=start_soc,
        end_value=end_value,
        usable_kwh=battery.usable_kwh,
        actual=Run(actual_cost, end_soc),
        plan=plan.run(),
        self_consumption=base.run(),
        modes={name: sim.run() for name, sim in sims.items()},
        soc_mae=sum(errors) / len(errors) if errors else None,
        mode=mode,
        curtail_kwh=curtail_kwh,
        curtail_saving=curtail_saving,
        no_battery_cost=no_battery_cost(usable),
        demand=demand_cost,
        battery_ac=BATTERY_AC_MEASURED,
        replanned=replanned,
    )


def noadd_held(buckets: Iterable[Bucket], day: date, tz: str) -> bool:
    """Whether don't add was the plan in force on [day] (`VARIANT_NOADD`): in some quarter hour the action recorded
    as run is don't add's and not the plan without the demand charge's (`VARIANT_UNPRICED`). Where the two agree
    everywhere it made no difference, and the day reads as not held."""

    def same(one: tuple[str, float], other: tuple[str, float]) -> bool:
        return one[0] == other[0] and abs(one[1] - other[1]) <= 0.01

    for bucket in usable_buckets(buckets, day, tz):
        noadd = bucket.ran_modes.get(VARIANT_NOADD)
        unpriced = bucket.ran_modes.get(VARIANT_UNPRICED)
        if bucket.ran_action is None or noadd is None or unpriced is None:
            continue
        ran = (bucket.ran_action, bucket.ran_kw or 0.0)
        if same(ran, noadd) and not same(ran, unpriced):
            return True
    return False


def usable_buckets(buckets: Iterable[Bucket], day: date, tz: str) -> list[Bucket]:
    """The day's quarter hours a review counts (measured, with their prices), oldest first."""
    zone = time_zones.require_zone(tz)
    rows = (bucket for bucket in buckets if bucket.start.astimezone(zone).date() == day)
    return sorted(
        (b for b in rows if b.covered and b.buy is not None), key=lambda bucket: bucket.start
    )


def day_quarters(day: date, tz: str) -> int:
    """How many quarter hours the local [day] has (96; 92 and 100 on the days the clock changes)."""
    zone = time_zones.require_zone(tz)
    start = datetime(day.year, day.month, day.day, tzinfo=zone).astimezone(timezone.utc)
    end_day = day + timedelta(days=1)
    end = datetime(end_day.year, end_day.month, end_day.day, tzinfo=zone).astimezone(timezone.utc)
    return int((end - start) / BUCKET)


def days_to_review(buckets: Iterable[Bucket], reviewed: Iterable[date], now: datetime, tz: str) -> list[date]:
    """The local days before today that have quarter hours and no review yet, oldest first."""
    zone = time_zones.require_zone(tz)
    today = now.astimezone(zone).date()
    days = {bucket.start.astimezone(zone).date() for bucket in buckets}
    return sorted(day for day in days - set(reviewed) if day < today)
